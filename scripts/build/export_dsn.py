#!/usr/bin/env python3
"""Export a Specctra DSN for Freerouting.

Three things happen here that `ExportSpecctraDSN` will not do for you, and
each is the difference between a routed board and a broken one:

  * Every layer declared a plane in board.toml `[layers] planes` is rewritten
    from `(type signal)` to `(type power)`. pcbnew exports every copper layer
    as signal, and freerouting will happily route on a plane you declared
    solid — the board-side rule areas are the DRC backstop, this is what
    actually stops the autorouter.
  * Every pad carrying a footprint-local clearance override gets an explicit
    keepout injected, because Specctra's clearance model is per-netclass with
    NO per-pad overrides, so ExportSpecctraDSN silently drops them and the
    router is never told to keep off those pads.
  * The rule areas are written as the board's own list has them. pcbnew writes
    one that keeps out only pours as a keepout for tracks as well, and a
    part's own area a second time, as the library has it.

Nothing here knows a net name, a refdes or a board dimension.

board.toml keys consumed:
  [layers] planes          layers to mark (type power); "In1_Cu" -> "In1.Cu"
  [layers] copper          all copper layers (default: from [build] layers)
                           keepouts are injected on copper minus planes

Environment: DSN_KO_STYLE (see below).

Deviation from the source pass: a declared plane layer that is not found in
the exported DSN is a hard failure here, not a warning. It means the router
is about to route on a layer the gerber checker will fail — the same class of
defect the plane declaration exists to prevent.

Not ported:
  * the hardcoded layer names and the per-revision commentary naming which
    inner layer was the RF reference and which the supply plane — that list is
    now `[layers] planes`.
  * a stale "sanity-anchor the convention against a known pad" comment on a
    helper that anchored nothing.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pcbnew

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _rules  # noqa: E402
from _lib import (assert_net_table, copper_layers, emit, fail, kicad_layer as dsn_layer,  # noqa: E402
                  load_config, pass_parser, plane_layers)

# DSN_KO_STYLE: which keepout constructs to inject for clearance-override
# pads.  "plain" = keepout only (safe for both 1.9.0 and 2.x; 1.9.0's parser
# hung on via_keepout in testing); "full" = keepout + via_keepout (2.x);
# "none" = skip injection entirely (diagnostic only).
KO_STYLE = os.environ.get("DSN_KO_STYLE", "plain")



def _end_of_sexp(text: str, start: int) -> int:
    """Index of the closing ')' matching text[start] == '(', respecting quotes."""
    depth = 0
    in_str = False
    esc = False
    i = start
    n = len(text)
    while i < n:
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return i
        i += 1
    return n - 1


def _quote_dsn(tok: str) -> str:
    if any(ch.isspace() or ch in '()"' for ch in tok):
        return '"' + tok.replace('"', '\\"') + '"'
    return tok


def log(*a) -> None:
    print(*a, file=sys.stderr)


def pad_local_clearance(pad):
    """The pad's own clearance override, or None/0 when unset.

    pcbnew returns None when unset (std::optional), and the accessor's
    signature moved between KiCad versions.
    """
    try:
        return pad.GetLocalClearance()
    except TypeError:
        return pad.GetLocalClearance(None)


def footprint_local_clearance(fp):
    """The FOOTPRINT's clearance override, or None/0 when unset.

    Not the same thing as a pad override, and not reachable through one: KiCad
    resolves a footprint-level `(clearance ...)` for every pad in it without
    writing it onto the pads, so pad_local_clearance() returns None for all of
    them and the DSN never hears about it.

    Stock library footprints carry these. `Package_SO:TI_SO-PowerPAD-8` ships
    `(clearance 0.2)`, which is why the TPS54360B's own COMP and EN escapes came
    back as ten DRC clearance errors at 0.16-0.19 mm: every one of them cleared
    the 0.15 mm board rule the router was given and violated the 0.2 mm rule
    KiCad actually enforces there.
    """
    try:
        return fp.GetLocalClearance()
    except TypeError:
        return fp.GetLocalClearance(None)


def main() -> int:
    ap = pass_parser("export_dsn")
    ap.add_argument("--out", required=True, help="path of the .dsn to write")
    args = ap.parse_args()

    cfg = load_config(args.config)
    copper = copper_layers(cfg)
    planes = plane_layers(cfg)
    routable = [n for n in copper if n not in planes]
    if not routable:
        fail("every copper layer is declared a plane — nothing left to route on")

    # An empty net table exports a DSN the router reads as "nets to route: 0";
    # it then does nothing and reports success. Catch it before the slow step.
    n_nets = assert_net_table(args.board)

    b = pcbnew.LoadBoard(args.board)
    if b is None:
        fail(f"pcbnew could not load {args.board} (KiCad major mismatch?)")
    n_tracks, n_fps = len(b.GetTracks()), len(b.GetFootprints())
    log("loaded:", b.GetFileName())
    log("tracks:", n_tracks, "footprints:", n_fps, "nets:", b.GetNetCount())

    # ---- surface pours: keep them OUT of the DSN ---------------------------
    # ExportSpecctraDSN writes every zone as a Specctra (plane ...), and
    # freerouting treats a plane as fixed copper the other nets must clear.
    # A ground flood on a routable layer therefore walls off that whole
    # layer and the router runs out of room (measured: 16 nets unfinished
    # on a 2-signal-layer board whose F.Cu carried the GND flood). Surface
    # pours don't need router awareness — the post-route fill re-carves
    # them around whatever copper exists — so remove them from the
    # IN-MEMORY board only (never saved). Pours on declared plane layers
    # stay: they are the (plane) semantics the router must respect.
    # Nets that own copper the router does not lay. Collected BEFORE the
    # surface pours are withheld below, or the set comes back short.
    pour_nets = {z.GetNetname() for z in b.Zones()
                 if not z.GetIsRuleArea() and z.GetNetname()}
    pour_nets |= {p.get("net") for p in (cfg.get("route", {}).get("pours") or [])}
    pour_nets |= {z.get("net") for z in
                  ((cfg.get("zones") or {}).get("pour") or [])}
    pour_nets.discard(None)

    # ---- rule areas: tell the router what the board's list says -------------
    # KiCad writes an area that keeps out neither tracks nor vias (only pours,
    # say) as a keepout of the full kind, and the router stays out of it for
    # nothing. And it writes a part's own area into the component as the
    # library has it, although add_keepouts.py has laid it on the board's list,
    # and although it may be on a layer that this board does not have. All are
    # withheld IN MEMORY only. Read here: after the first Remove pcbnew hands out
    # raw pointers.
    def corners(z) -> frozenset:
        o = z.Outline()
        rim = [o.COutline(i) for i in range(o.OutlineCount())]
        return frozenset((c.CPoint(k).x, c.CPoint(k).y) for c in rim for k in range(c.PointCount()))

    def lets_routes_in(z) -> bool:
        return not (z.GetDoNotAllowTracks() or z.GetDoNotAllowVias())

    plane_ids = {b.GetLayerID(dsn_layer(n)) for n in planes}
    plane_ids.discard(-1)
    all_cu_ids = {b.GetLayerID(dsn_layer(n)) for n in copper}
    all_cu_ids.discard(-1)
    areas = [z for z in b.Zones() if z.GetIsRuleArea()]
    listed = {corners(z) for z in areas}
    passable = [z for z in areas if lets_routes_in(z)]
    own = [(fp, z) for fp in b.GetFootprints() for z in fp.Zones()
           if z.GetIsRuleArea() and (lets_routes_in(z) or corners(z) in listed
                                     or not any(z.IsOnLayer(ly) for ly in all_cu_ids))]
    surface_pours = [
        z for z in b.Zones()
        if not z.GetIsRuleArea()
        and not any(z.IsOnLayer(l) for l in plane_ids)
    ]
    for z in surface_pours:
        b.Remove(z)
    if surface_pours:
        log(f"withheld {len(surface_pours)} surface pour(s) from the DSN "
            "(re-poured after routing)")

    for z in passable:
        b.Remove(z)
    for fp, z in own:
        fp.Remove(z)
    if own or passable:
        log(f"withheld from the DSN: {len(passable)} area(s) of the board that keep neither tracks nor vias "
            f"out, {len(own)} of the parts' own that do not either, that the board's list has or that are on "
            f"no layer of this board")

    # ---- full-board no_tracks keepouts on plane layers: keep out of DSN -----
    # A full-board no-tracks rule area on a layer already listed in [layers]
    # planes is exported by KiCad as a full-board (wire_keepout ...) on that
    # layer. Those layers are already rewritten to (type power) below, and a
    # full-board wire_keepout on a power layer hangs Freerouting 1.9.0. Strip
    # plane layers from full-board no-tracks rule areas IN MEMORY only (the
    # board file on disk keeps them intact as the KiCad DRC backstop).
    plane_ko_withheld = 0
    board_bb = b.GetBoardEdgesBoundingBox()
    bw, bh = board_bb.GetWidth(), board_bb.GetHeight()
    if plane_ids and bw > 0 and bh > 0:
        for z in list(b.Zones()):
            if not z.GetIsRuleArea():
                continue
            if not z.GetDoNotAllowTracks() or z.GetDoNotAllowVias():
                continue
            zbb = z.GetBoundingBox()
            if zbb.GetWidth() < 0.9 * bw or zbb.GetHeight() < 0.9 * bh:
                continue
            hit_planes = [l for l in plane_ids if z.IsOnLayer(l)]
            if not hit_planes:
                continue
            lset = z.GetLayerSet()
            for l in hit_planes:
                lset.RemoveLayer(l)
            if not any(lset.Contains(l) for l in all_cu_ids):
                b.Remove(z)
            else:
                z.SetLayerSet(lset)
            plane_ko_withheld += 1
        if plane_ko_withheld:
            log(f"withheld {plane_ko_withheld} full-board no_tracks keepout(s) on "
                "plane layer(s) from the DSN (already marked (type power); "
                "full-board wire_keepout hangs Freerouting 1.9.0)")

    ok = pcbnew.ExportSpecctraDSN(b, args.out)
    log("ExportSpecctraDSN ->", ok)
    if not ok:
        fail(f"ExportSpecctraDSN failed writing {args.out}")

    text = Path(args.out).read_text(encoding="utf-8")

    # Parse DSN unit once so every geometric adjustment scales properly.
    um = re.search(r"\(unit\s+(\w+)\)", text)
    uname = um.group(1) if um else "um"
    try:
        uscale = {"um": 1000.0, "mm": 1.0,
                  "mil": 1 / 0.0254, "inch": 1 / 25.4}[uname]
    except KeyError:
        fail(f"{args.out}: unknown DSN unit '{uname}' — refusing to guess")
    rules = _rules.load_or_fail(cfg)
    # router margin over the DRC minimum ([route] router_margin_mm, 10 um)
    margin_units = rules.router_margin_mm * uscale

    # ---- class names: no commas ---------------------------------------------
    # KiCad 10 exports composite netclass names like "Power,Default". A comma
    # inside an unquoted Specctra token splits it, so freerouting 1.9.0 never
    # binds those nets to their class and routes them at the DEFAULT width —
    # exactly the thin-power failure the gerber checker then flags.
    def _fix_class(m: "re.Match[str]") -> str:
        return "(class " + m.group(1).replace(",", "_")

    text, n_cls = re.subn(r"\(class\s+([^\s()]+)", _fix_class, text)

    # ---- router margin over the DRC constraint ------------------------------
    # The netclass clearance IS KiCad's DRC minimum. A router given exactly
    # that number routes gaps at exactly that number, and micrometre
    # rounding through the DSN/SES round-trip lands a hair under — every
    # such squeeze becomes a DRC clearance violation. Give the router
    # +0.01 mm so routed gaps clear the constraint with margin.
    # Leave `(clearance N (type smd_smd))` untouched: that is the pad-to-pad
    # gap on fine-pitch packages that the router cannot change.
    def _bump_clearance(m):
        return f"(clearance {float(m.group(1)) + margin_units:.1f})"

    text, n_clr = re.subn(r"\(clearance\s+([\d.]+)\s*\)", _bump_clearance, text)
    if n_clr:
        log(f"bumped {n_clr} untyped DSN clearance rule(s) by 10 um (router margin)")

    # ---- floor the clearance at the strictest footprint-local rule ----------
    # Specctra's clearance model is per-netclass with no per-object override, so
    # a footprint-local clearance cannot be expressed as such. The keepout trick
    # used below for pads is wrong here: those pads have to stay REACHABLE, and
    # walling them off is what left a net unroutable when a fiducial ring
    # landed on a connector. Raising the general rule to the strictest local clearance on
    # the board is the only expression the format has.
    #
    # Only UNTYPED rules are floored. `(clearance N (type smd_smd))` is the
    # pad-to-pad gap, which the router cannot change and which fine-pitch
    # escapes need left alone.
    # FOOTPRINT-level overrides only. A PAD-level override is already handled,
    # and handled better, by the keepout injection below: that walls off the one
    # pad instead of slowing the whole board down. Taking the max over both is a
    # measured mistake -- the fiducials carry a 0.6 mm PAD clearance, which
    # floored every rule on the board to 0.61 mm, and freerouting came back with
    # 296 segments instead of 1166 and 46 unconnected instead of 9.
    #
    # A footprint whose pads carry their own overrides is skipped entirely, for
    # the same reason: the keepouts already cover it.
    strict = {}          # netname -> (clearance_dsn_units, ref that demands it)
    for fp in b.GetFootprints():
        if any(pad_local_clearance(p) for p in fp.Pads()):
            continue
        value = footprint_local_clearance(fp)
        if not value:
            continue
        want = (value / 1e6) * uscale + margin_units  # same 10 um router margin
        for p in fp.Pads():
            nm = p.GetNetname()
            # A net that owns a pour is fed by copper the router does not lay,
            # and it reaches the whole board -- widening it widens everything.
            if not nm or nm in pour_nets:
                continue
            if want > strict.get(nm, (0, None))[0]:
                strict[nm] = (want, fp.GetReference())

    if strict:
        want_u = max(v for v, _r in strict.values())
        names = sorted(strict)
        pat = re.compile(r"\((class\s+\S+)((?:\s+(?:\"[^\"]*\"|[^\s()\"]+))*)",
                         re.S)
        moved = []

        def _strip(m):
            head, body = m.group(1), m.group(2)
            kept = []
            for tok in body.split():
                if tok.strip('"') in strict:
                    moved.append(tok.strip('"'))
                    continue
                kept.append(tok)
            return "(" + head + ("\n      " + " ".join(kept) if kept else "")

        text = pat.sub(_strip, text, count=0)
        if moved:
            uv = re.search(r"\(circuit\s*\(use_via\s+([^\s)]+)\s*\)\s*\)", text)
            circuit = (f"\n      (circuit (use_via {uv.group(1)}))"
                       if uv else "")
            w = max(rules.width_mm(n) for n in names) * uscale
            w_str = f"{w:.1f}" if uscale < 10 else f"{w:.0f}"
            block = ("    (class local_clearance\n      "
                     + " ".join(_quote_dsn(n) for n in names)
                     + circuit
                     + f"\n      (rule (width {w_str}) (clearance "
                     + f"{want_u:.1f}))\n    )\n")
            ni = text.find("(network")
            i = _end_of_sexp(text, ni)
            text = text[:i] + block + "  " + text[i:]
            demanders = sorted({r for _v, r in strict.values()})
            log(f"moved {len(moved)} net(s) into DSN class 'local_clearance' at "
                f"{want_u:.1f} {uname} for {demanders}: their footprint carries a "
                f"local clearance Specctra cannot express per-object. The "
                f"general rule is left alone -- flooring it costs fine-pitch "
                f"escapes elsewhere on the board.")
            log(f"  nets: {', '.join(names)}")

    if n_cls:
        log(f"sanitised {n_cls} class name(s) (commas -> _)")

    # ---- plane layers: (type signal) -> (type power) ------------------------
    # pcbnew exports every copper layer as (type signal); freerouting will not
    # route on a (type power) layer, so rewrite each declaration.  The
    # board-side rule areas are the DRC backstop; this is what actually stops
    # the autorouter.
    marked = []
    for lname in planes:
        dl = dsn_layer(lname)
        text, n = re.subn(
            r'(\(layer\s+' + re.escape(dl) + r'\s*\(type\s+)signal(\))',
            r"\1power\2",
            text,
        )
        if n:
            log(f"patched DSN: {dl} marked (type power) [{n} instance(s)]")
            marked.append(dl)
        else:
            m = re.search(r'\(layer\s+' + re.escape(dl) + r'[\s\S]{0,120}', text)
            ctx = m.group(0)[:150] if m else f"no {dl} layer block found"
            fail(f"{dl} declared a plane in {args.config} but no "
                 f"(layer {dl} (type signal)) found in {args.out} — freerouting "
                 f"would route on it.\n  context: {ctx}")

    # ---- board edge: inset the routable boundary ----------------------------
    # KiCad enforces `min_copper_edge_clearance` (0.5 mm by default on every
    # KiCad 10 board) but the DSN carries NO edge rule -- the boundary is just a
    # polygon, and freerouting keeps only its own copper clearance from it. On
    # one board that put a signal run 0.37 mm from the edge against a 0.5 mm
    # constraint: three DRC errors from one track.
    #
    # There is nowhere in Specctra to say "keep 0.5 from the outline", so the
    # boundary handed to the router is shrunk instead. The inset is the full
    # edge clearance rather than the difference from the copper clearance: what
    # a router keeps from a boundary is not a documented number, and over-
    # reserving a fraction of a millimetre of board rim costs nothing.
    #
    # CHECK PAD REACH before raising this. Every pad must stay inside the inset
    # boundary or the router cannot reach it: measure the pad nearest the edge
    # on your board first (0.95 mm away leaves 0.45 mm of margin at 0.5 mm).
    edge_mm = rules.edge_clearance_mm
    if not edge_mm:
        log("NOTE: [route] edge_clearance_mm is unset, so the DSN carries no "
            "edge rule at all and the router will lay copper right up to its "
            "own clearance from the outline. KiCad's default DRC constraint is "
            "0.5 mm -- set the key to match it.")
    else:
        m = re.search(r"(\(boundary\s*\(path\s+\S+\s+\d+\s+)([-\d.\s]+?)(\))",
                      text, re.S)
        if not m:
            fail(f"{args.out}: [route] edge_clearance_mm is set but no "
                 f"(boundary (path ...)) was found to inset")
        nums = [float(v) for v in m.group(2).split()]
        pts = list(zip(nums[0::2], nums[1::2]))
        xs = sorted({p[0] for p in pts})
        ys = sorted({p[1] for p in pts})
        # Coordinates are in the DSN's own unit; parse it rather than assume.
        um = re.search(r"\(unit\s+(\w+)\)", text)
        uname = um.group(1) if um else "um"
        try:
            uscale = {"um": 1000.0, "mm": 1.0,
                      "mil": 1 / 0.0254, "inch": 1 / 25.4}[uname]
        except KeyError:
            fail(f"{args.out}: unknown DSN unit '{uname}' — refusing to guess")
        d = edge_mm * uscale
        if len(xs) == 2 and len(ys) == 2:
            # Axis-aligned rectangle: pull each side toward the interior.
            def _inset(v, lo, hi, delta):
                return v + delta if v == lo else v - delta
            new = [(_inset(x, xs[0], xs[1], d), _inset(y, ys[0], ys[1], d))
                   for x, y in pts]
            body = "  ".join(f"{x:.0f} {y:.0f}" for x, y in new)
            text = text[:m.start(2)] + body + text[m.end(2):]
            log(f"inset the DSN boundary by {edge_mm:.3f} mm "
                f"({(xs[1] - xs[0]) / uscale:.1f} x {(ys[1] - ys[0]) / uscale:.1f} "
                f"-> {(xs[1] - xs[0] - 2 * d) / uscale:.1f} x "
                f"{(ys[1] - ys[0] - 2 * d) / uscale:.1f} mm) so routed copper "
                f"meets the board's edge-clearance constraint")
        else:
            # Not a rectangle. Shrinking a general polygon correctly needs a
            # real offset, and a wrong one either leaks copper to the edge or
            # eats the board. Say so instead of guessing.
            log(f"WARNING: outline is not an axis-aligned rectangle "
                f"({len(pts)} points, {len(xs)} distinct x, {len(ys)} distinct "
                f"y) — boundary NOT inset. Copper may land within "
                f"{edge_mm:.3f} mm of the edge and DRC will flag it.")

    # ---- clearance-override pads: explicit keepouts -------------------------
    # Specctra's clearance model is per-netclass with NO per-object overrides, so
    # ExportSpecctraDSN silently drops footprint-local pad clearances and the
    # router is never told to keep off those pads (mounting-hole and fiducial
    # rings are the usual carriers). Only fence un-netted pads (p.GetNetCode()
    # <= 0), and only on the routable layers that pad actually touches (so an
    # F.Cu fiducial does not ban B.Cu routing underneath it).
    routable_ids = {n: b.GetLayerID(dsn_layer(n)) for n in routable}
    kos = []
    for fp in b.GetFootprints():
        for p in fp.Pads():
            if p.GetNetCode() > 0:
                continue
            # The shared ring (_rules.pad_ring) plus the router margin. The
            # finishers strip what is inside the ring itself, so anything the
            # router lays outside this fence survives them.
            ring = _rules.pad_ring(p)
            if ring is None:
                continue
            c = pcbnew.VECTOR2I(ring[0], ring[1])
            r_mm = ring[2] / 1e6 + rules.router_margin_mm
            if p.GetAttribute() in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH):
                pad_layers = list(routable)
            else:
                pad_layers = [n for n, lid in routable_ids.items() if lid >= 0 and p.IsOnLayer(lid)]
            if pad_layers:
                kos.append((fp.GetReference(), c.x / 1e6, c.y / 1e6, r_mm, pad_layers))

    inject = []
    if kos:
        def dsn_xy(x_mm, y_mm):
            return x_mm * uscale, -y_mm * uscale

        for idx, (ref, x_mm, y_mm, r_mm, pad_layers) in enumerate(kos):
            dx, dy = dsn_xy(x_mm, y_mm)
            d = 2 * r_mm * uscale
            for lname in pad_layers:
                layer = dsn_layer(lname)
                if KO_STYLE in ("full", "plain"):
                    inject.append(
                        f'    (keepout "ko_{ref}_{idx}_{layer}" (circle {layer} {d:.0f} {dx:.0f} {dy:.0f}))')
                if KO_STYLE == "full":
                    inject.append(
                        f'    (via_keepout "vko_{ref}_{idx}_{layer}" (circle {layer} {d:.0f} {dx:.0f} {dy:.0f}))')

        # insert before the close of the (structure ...) block
        si = text.find("(structure")
        if not inject:
            log(f"keepout injection skipped (DSN_KO_STYLE={KO_STYLE})")
        elif si < 0:
            fail(f"{args.out}: no (structure) block found — keepouts NOT injected")
        else:
            i = _end_of_sexp(text, si)
            text = text[:i] + "\n" + "\n".join(inject) + "\n  " + text[i:]
            log(f"injected {len(inject)} keepout shapes for {len(kos)} "
                f"clearance-override pad(s): {[k[0] for k in kos]}")
    else:
        log("no un-netted pads with local clearance overrides found (no keepouts injected)")

    Path(args.out).write_text(text, encoding="utf-8")

    emit(
        "export_dsn",
        board=args.board,
        dsn=args.out,
        nets=n_nets,
        tracks=n_tracks,
        footprints=n_fps,
        planes_marked=marked,
        plane_keepouts_withheld=plane_ko_withheld,
        routable_layers=[dsn_layer(n) for n in routable],
        ko_style=KO_STYLE,
        clearance_pads=[k[0] for k in kos],
        keepout_shapes=len(inject),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
