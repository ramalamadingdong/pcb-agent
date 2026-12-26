#!/usr/bin/env python3
"""Copper pours, then the fill.

Adds one copper pour per ``[[zones.pour]]`` entry in board.toml and then
fills every zone on the board (kct settles the pad connections, pcbnew
writes the stored copper).

board.toml
----------
::

    [[zones.pour]]
    net              = "GND"        # required
    layer            = "In1.Cu"     # required
    clearance_mm     = 0.25         # required
    min_thickness_mm = 0.15         # required
    # optional:
    priority          = 0           # higher fills later
    thermal_gap_mm    = 0.3
    thermal_bridge_mm = 0.4
    bbox              = [10.0, 10.0, 40.0, 30.0]   # island pour, board frame mm
    # ... or any outline, so an L-shaped supply path is ONE zone and not two
    # rectangles that have to overlap (board frame mm, 3 or more corners):
    polygon           = [[10, 10], [40, 10], [40, 18], [22, 18], [22, 30], [10, 30]]
    # Bounded pours only: keep every TRACK off this layer inside the outline,
    # so the router cannot cut the pour in two. Vias, pads and the pour
    # itself are untouched. It is a rule area on the board (the router and
    # the completion pass both read it), not a [[keepouts]] entry, so the
    # copper-in-keepout checks do not fail the pads the pour is there to feed.
    keep_tracks_out   = true

Layer names accept either the KiCad spelling (``In1.Cu``) or the gerber
spelling the checker uses (``In1_Cu``); both normalise to ``In1.Cu``.

Order
-----
Pours go down BEFORE the fanout, the fiducials and the keepouts, because
each of those has something the pour must honour — the fanout's vias, the
fiducial pad's clearance ring, the keepout rule areas.  Anything that adds
copper after a pour leaves that pour stale, so run this pass again with
``--fill-only`` once the copper-adding passes have finished.  That is the
same two-step the hand-written build did: pour early, refill last.

Idempotence
-----------
Strips every non-rule-area zone before adding, so a re-run rebuilds rather
than stacking a second pour on every layer.  Rule areas (the keepouts
``add_keepouts.py`` writes) are left alone — they are zones too, and
deleting them here would silently un-ban the antenna band.

Not ported
----------
``stitch_planes.py`` from the source pipeline is **not** cross-layer plane
stitching despite the name: it drops one escape via + stub next to four
named resistor pads that the router had left stranded, using the same
geometry as ``fanout.py`` with a 32-point radial search instead of an edge
normal.  It is a hand-list of four refdes on one board with no generic
rule behind it, so there is nothing to port — declare those pads as
``[[fanout.thermal_vias]]`` entries if you need the same effect.

Usage:
    python3 zones.py --board board.kicad_pcb --config board.toml
    python3 zones.py --board board.kicad_pcb --fill-only
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pcbnew

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _lib  # noqa: E402

PASS = "zones"

# The kct CLI. Override with KCT=... when it is behind a launcher, e.g.
# KCT="uv run --project /opt/kicad-tools kct".
KCT = os.environ.get("KCT", "kct")


def layer_name(name: str) -> str:
    """Accept the gerber spelling the checker uses (``In1_Cu``) as well as
    KiCad's own (``In1.Cu``).  board.toml is read by both."""
    return name.replace("_Cu", ".Cu").replace("_", ".")


def run_kct(args: list[str]) -> str:
    cmd = shlex.split(KCT, posix=(os.name != "nt")) + args
    proc = subprocess.run(cmd, capture_output=True, text=True)
    out = (proc.stdout or "") + (proc.stderr or "")
    for line in out.splitlines():
        print(f"    kct: {line}", file=sys.stderr)
    if proc.returncode != 0:
        _lib.fail(
            f"{' '.join(cmd)} exited {proc.returncode} — "
            "is kct on PATH? override with the KCT environment variable"
        )
    return out


GUARD_PREFIX = "POUR_NOTRACK_"


def pour_outline(p: dict) -> list[tuple[float, float]]:
    """A bounded pour's corners in board-frame mm, from `bbox` or `polygon`."""
    if "polygon" in p:
        return [(float(x), float(y)) for x, y in p["polygon"]]
    x1, y1, x2, y2 = (float(v) for v in p["bbox"])
    x1, x2 = sorted((x1, x2))
    y1, y2 = sorted((y1, y2))
    return [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]


def _polys_meet(a: list, b: list) -> bool:
    """True when two outlines overlap or touch."""
    def orient(p, q, r):
        v = (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
        return (v > 1e-9) - (v < -1e-9)

    def on(p, q, r):
        return (min(p[0], q[0]) - 1e-9 <= r[0] <= max(p[0], q[0]) + 1e-9
                and min(p[1], q[1]) - 1e-9 <= r[1] <= max(p[1], q[1]) + 1e-9)

    def cross(p1, p2, p3, p4):
        o1, o2, o3, o4 = orient(p1, p2, p3), orient(p1, p2, p4), orient(p3, p4, p1), orient(p3, p4, p2)
        if o1 != o2 and o3 != o4:
            return True
        return ((o1 == 0 and on(p1, p2, p3)) or (o2 == 0 and on(p1, p2, p4))
                or (o3 == 0 and on(p3, p4, p1)) or (o4 == 0 and on(p3, p4, p2)))

    def inside(pt, poly):
        x, y, hit = pt[0], pt[1], False
        for k in range(len(poly)):
            (x1, y1), (x2, y2) = poly[k], poly[(k + 1) % len(poly)]
            if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
                hit = not hit
        return hit

    ea = [(a[k], a[(k + 1) % len(a)]) for k in range(len(a))]
    eb = [(b[k], b[(k + 1) % len(b)]) for k in range(len(b))]
    if any(cross(p1, p2, p3, p4) for p1, p2 in ea for p3, p4 in eb):
        return True
    return inside(a[0], b) or inside(b[0], a)


def same_net_overlaps(pours: list[dict], same_priority: bool = True) -> list[tuple[int, int]]:
    """Pairs of [[zones.pour]] entries (0-based) of one net on one layer whose
    outlines overlap or touch. A pour with no bbox or polygon is the whole
    layer. Neither kind is a sound joint, measured on KiCad 10:

    At the SAME priority DRC reports the pair as `zones_intersect`.
    At DIFFERENT priorities DRC says nothing, but the filler cuts the lower
    one back to exactly the higher one's outline. The two fills then share an
    edge and no area, which the gerber format does not promise to keep joined
    (see check_seams.py).
    """
    out = []
    for i, p in enumerate(pours):
        for j in range(i + 1, len(pours)):
            q = pours[j]
            if p["net"] != q["net"] or layer_name(p["layer"]) != layer_name(q["layer"]):
                continue
            if (int(p.get("priority", 0)) == int(q.get("priority", 0))) != same_priority:
                continue
            bounded = [x for x in (p, q) if "bbox" in x or "polygon" in x]
            if len(bounded) < 2 or _polys_meet(pour_outline(p), pour_outline(q)):
                out.append((i, j))
    return out


def strip_pours(board_path: Path, bbox_pours: list[dict]) -> tuple[int, list[str]]:
    """Remove every copper pour (keeping rule areas), then create the
    bounded (bbox) pours — all in ONE pcbnew session.

    Rule areas are zones as far as pcbnew is concerned, and they belong to
    add_keepouts.py.  Removing them here would quietly delete the antenna
    band and every plane no-routing area on the next zones run.

    The bbox pours happen here rather than in a later step because a
    second pcbnew.LoadBoard in the same process can hand back a bare
    SwigPyObject with no BOARD methods (stale SWIG wrappers — the same
    trap the cleanup pass documents). One load, one save. They go through
    pcbnew at all because the pinned kct's `zones add` advertises --bbox
    in its subparser but its top-level CLI rejects it.
    """
    b = pcbnew.LoadBoard(str(board_path))
    if b is None:
        _lib.fail(f"pcbnew could not load {board_path}")
    # ... except the no-track areas this pass itself lays under a pour
    # (keep_tracks_out): those are rebuilt with their pour.
    doomed = [z for z in b.Zones()
              if not z.GetIsRuleArea() or z.GetZoneName().startswith(GUARD_PREFIX)]
    for z in doomed:
        b.Remove(z)

    created: list[str] = []
    if bbox_pours:
        # config is board-frame (bottom-left, Y-up) — see _lib.board_frame
        frame = _lib.board_frame(b)
        FM = pcbnew.FromMM
        for p in bbox_pours:
            net = str(p["net"])
            layer = layer_name(str(p["layer"]))
            corners = [_lib.to_kicad_xy(frame, x, y) for x, y in pour_outline(p)]
            netinfo = b.FindNet(net)
            if netinfo is None:
                _lib.fail(f"[[zones.pour]] bbox: net {net!r} is not on the board")
            lid = b.GetLayerID(layer)
            if lid < 0:
                _lib.fail(f"[[zones.pour]] bbox: unknown layer {layer!r}")
            z = pcbnew.ZONE(b)
            z.SetLayer(lid)
            z.SetLocalClearance(FM(float(p["clearance_mm"])))
            z.SetMinThickness(FM(float(p["min_thickness_mm"])))
            if "priority" in p:
                z.SetAssignedPriority(int(p["priority"]))
            if "thermal_gap_mm" in p and hasattr(z, "SetThermalReliefGap"):
                z.SetThermalReliefGap(FM(float(p["thermal_gap_mm"])))
            if "thermal_bridge_mm" in p and hasattr(z, "SetThermalReliefSpokeWidth"):
                z.SetThermalReliefSpokeWidth(FM(float(p["thermal_bridge_mm"])))
            z.SetZoneName(f"POUR_{net}_{layer}")
            sps = z.Outline()
            sps.NewOutline()
            for px, py in corners:
                sps.Append(FM(px), FM(py))
            b.Add(z)
            # Net AFTER Add: adding a zone to the board resets its net to 0
            # (a net-less pour is dead copper the verification below flags).
            z.SetNetCode(netinfo.GetNetCode())
            if z.GetNetname() != net:
                _lib.fail(f"bbox pour net assignment failed: got {z.GetNetname()!r}, wanted {net!r}")
            created.append(f"{net}@{layer}")
            if p.get("keep_tracks_out"):
                g = pcbnew.ZONE(b)
                g.SetIsRuleArea(True)
                g.SetLayer(lid)
                g.SetDoNotAllowTracks(True)
                g.SetDoNotAllowVias(False)
                g.SetDoNotAllowPads(False)
                g.SetDoNotAllowFootprints(False)
                for setter in ("SetDoNotAllowZoneFills", "SetDoNotAllowCopperPour"):
                    if hasattr(g, setter):
                        getattr(g, setter)(False)
                g.SetZoneName(f"{GUARD_PREFIX}{net}_{layer}")
                gs = g.Outline()
                gs.NewOutline()
                for px, py in corners:
                    gs.Append(FM(px), FM(py))
                b.Add(g)
                created.append(f"no-track area under {net}@{layer}")

    if doomed or created:
        pcbnew.SaveBoard(str(board_path), b)
    return len(doomed), created


def main() -> int:
    ap = _lib.pass_parser(PASS)
    ap.add_argument(
        "--fill-only",
        action="store_true",
        help="skip the pour add/strip, just refill (run this after fanout/silk)",
    )
    ap.add_argument(
        "--no-fill",
        action="store_true",
        help="add the pours but leave them unfilled",
    )
    args = ap.parse_args()

    board = Path(args.board)
    if not board.exists():
        _lib.fail(f"{board}: no such board")

    cfg = _lib.load_config(args.config)
    pours = cfg.get("zones", {}).get("pour", [])

    stripped = 0
    added: list[dict] = []

    if not args.fill_only:
        if not pours:
            print(f"  {args.config}: no [[zones.pour]] entries — skipping copper pours", file=sys.stderr)
            _lib.emit(PASS, board=str(board), stripped=0, pours_added=[],
                      pour_zones=0, rule_areas=0, filled=False, filled_area_mm2=0.0,
                      skipped="no [[zones.pour]] entries")
            return 0

        # Validate every pour up front, split bounded from full-board.
        for i, p in enumerate(pours):
            missing = [
                k
                for k in ("net", "layer", "clearance_mm", "min_thickness_mm")
                if k not in p
            ]
            if missing:
                _lib.fail(
                    f"{args.config}: [[zones.pour]] #{i + 1} is missing "
                    + ", ".join(missing)
                )
            if "bbox" in p and len([float(v) for v in p["bbox"]]) != 4:
                _lib.fail(
                    f"{args.config}: [[zones.pour]] #{i + 1} bbox needs "
                    "4 values [minx, miny, maxx, maxy]"
                )
            if "polygon" in p:
                pts = p["polygon"]
                if "bbox" in p:
                    _lib.fail(f"{args.config}: [[zones.pour]] #{i + 1} has both bbox "
                              "and polygon; give one")
                if (not isinstance(pts, list) or len(pts) < 3
                        or any(not isinstance(q, (list, tuple)) or len(q) != 2 for q in pts)):
                    _lib.fail(f"{args.config}: [[zones.pour]] #{i + 1} polygon needs 3 or "
                              "more [x, y] corners in board-frame mm")
            if p.get("keep_tracks_out") and not ("bbox" in p or "polygon" in p):
                _lib.fail(f"{args.config}: [[zones.pour]] #{i + 1} keep_tracks_out needs a "
                          "bbox or polygon: on a full-layer pour, declare the layer in "
                          "[layers] planes instead")
        meet = same_net_overlaps(pours)
        if meet:
            i, j = meet[0]
            _lib.fail(f"{args.config}: [[zones.pour]] #{i + 1} and #{j + 1} are the same net "
                      f"({pours[i]['net']}) on {pours[i]['layer']} at the same priority and "
                      f"their outlines overlap or touch"
                      + (f" ({len(meet)} such pairs)" if len(meet) > 1 else "")
                      + ": DRC reports each pair as zones_intersect. Draw them as one polygon")
        for i, j in same_net_overlaps(pours, same_priority=False):
            print(f"  WARNING: [[zones.pour]] #{i + 1} and #{j + 1} are the same net "
                  f"({pours[i]['net']}) on {pours[i]['layer']} and meet, at different "
                  f"priorities. Their fills will touch along an edge and not overlap, which "
                  f"is not a sure connection in a gerber. Draw them as one polygon "
                  f"(`make check` fails if a net depends on it)", file=sys.stderr)
        bbox_pours = [p for p in pours if "bbox" in p or "polygon" in p]
        kct_pours = [p for p in pours if "bbox" not in p and "polygon" not in p]

        stripped, created = strip_pours(board, bbox_pours)
        if stripped:
            print(f"  stripped {stripped} existing pour(s)", file=sys.stderr)
        for name in created:
            print(f"  pour: {name} (bbox, via pcbnew)", file=sys.stderr)
        if stripped or created:
            _lib.assert_net_table(board)
        added += [{"net": p["net"], "layer": layer_name(str(p["layer"]))}
                  for p in bbox_pours]

        for p in kct_pours:
            net = str(p["net"])
            layer = layer_name(str(p["layer"]))
            cmd = [
                "zones",
                "add",
                str(board),
                "-o",
                str(board),
                "--net",
                net,
                "--layer",
                layer,
                "--clearance",
                str(float(p["clearance_mm"])),
                "--min-thickness",
                str(float(p["min_thickness_mm"])),
            ]
            if "priority" in p:
                cmd += ["--priority", str(int(p["priority"]))]
            if "thermal_gap_mm" in p:
                cmd += ["--thermal-gap", str(float(p["thermal_gap_mm"]))]
            if "thermal_bridge_mm" in p:
                cmd += ["--thermal-bridge", str(float(p["thermal_bridge_mm"]))]
            print(f"  pour: {net} on {layer}", file=sys.stderr)
            run_kct(cmd)
            # A pour add rewrites the board.  Check the net table every time:
            # a pour on a net the board does not carry is a config typo, and
            # a stripped net table makes the router a silent no-op later.
            _lib.assert_net_table(board)
            added.append({"net": net, "layer": layer})

    filled = False
    refill = {}
    if not args.no_fill:
        # Fill with the kct filler rather than leaning on
        # `kicad-cli pcb drc --refill-zones`: that refill starves connector
        # GND thermals to one spoke and invents phantom `starved_thermal`
        # errors, so DRC then reports faults the board does not have.
        # Never add --save-board to a kicad-cli call here either — it wipes
        # the net table, and the router afterwards reports "nets to route: 0"
        # and does nothing, silently.
        # kct refuses -o pointing at the input (SameFileError): fill to a
        # sibling temp file and swap it in.
        tmp = board.with_suffix(".fill.kicad_pcb")
        tmp.unlink(missing_ok=True)
        try:
            run_kct(["zones", "fill", str(board), "-o", str(tmp)])
            if not tmp.exists() or tmp.stat().st_size == 0:
                _lib.fail(f"kct zones fill wrote nothing at {tmp}")
            tmp.replace(board)
        finally:
            tmp.unlink(missing_ok=True)
        _lib.assert_net_table(board)
        # ...then let pcbnew's own filler write the copper that is stored.
        # kct's fill ends with an edit of its own to the stored polygons: it
        # cuts an antipad round every foreign pad and via, slits each hole
        # out to the pour's edge, and drops any piece left with nothing of
        # its net on it. On a plane crossed by a row of vias, the strip
        # between two neighbouring slits is such a piece, so the stored pour
        # is missing bands that run from the via row to its edge. Every
        # later pass refills with pcbnew and never sees them; a check that
        # reads this board would. What kct settles about pad connections is
        # stored on the pads and survives the refill. Fresh interpreter, for
        # the reason given below.
        refill_src = (
            "import json, sys, pcbnew\n"
            "b = pcbnew.LoadBoard(sys.argv[1])\n"
            "def area():\n"
            "    return sum(z.GetFilledArea() for z in b.Zones() if not z.GetIsRuleArea()) / 1e12\n"
            "for z in b.Zones():\n"
            "    if not z.GetIsRuleArea():\n"
            "        z.CalculateFilledArea()\n"
            "before = area()\n"
            "pcbnew.ZONE_FILLER(b).Fill(b.Zones())\n"
            "for z in b.Zones():\n"
            "    if not z.GetIsRuleArea():\n"
            "        z.CalculateFilledArea()\n"
            "after = area()\n"
            "pcbnew.SaveBoard(sys.argv[1], b)\n"
            "print(json.dumps({'kct': before, 'pcbnew': after}))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", refill_src, str(board)],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            _lib.fail(f"pcbnew refill subprocess failed: {proc.stderr.strip()[-300:]}")
        refill = json.loads(proc.stdout.strip().splitlines()[-1])
        print(f"  refilled with pcbnew: {refill['kct']:.1f} -> {refill['pcbnew']:.1f} mm2",
              file=sys.stderr)
        _lib.assert_net_table(board)
        filled = True

    # Verify in a FRESH interpreter: a second pcbnew.LoadBoard in a process
    # that already added/removed zones hands back a bare SwigPyObject with
    # no BOARD methods (stale SWIG wrappers). A subprocess sees clean state.
    verify_src = (
        "import json, sys, pcbnew\n"
        "b = pcbnew.LoadBoard(sys.argv[1])\n"
        "out = []\n"
        "for z in b.Zones():\n"
        "    if z.GetIsRuleArea():\n"
        "        out.append({'rule_area': True})\n"
        "        continue\n"
        "    out.append({'rule_area': False, 'net': z.GetNetname(),\n"
        "                'layer': b.GetLayerName(z.GetLayer()),\n"
        "                'filled': bool(z.IsFilled()),\n"
        "                'area_mm2': z.GetFilledArea() / 1e12})\n"
        "print(json.dumps(out))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", verify_src, str(board)],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        _lib.fail(f"zone verification subprocess failed: {proc.stderr.strip()[-300:]}")
    info = json.loads(proc.stdout.strip().splitlines()[-1])
    pour_zones = [z for z in info if not z["rule_area"]]
    unfilled = [z for z in pour_zones if not z["filled"]]
    for z in pour_zones:
        print(
            f"  {(z['net'] or '<no net>'):<8} {z['layer']:<8} "
            f"filled={z['filled']} area={z['area_mm2']:.1f} mm2",
            file=sys.stderr,
        )
    if filled and unfilled:
        _lib.fail(
            f"{len(unfilled)} zone(s) did not fill — an unfilled pour is not "
            "copper, and every downstream check will read the board as if it were"
        )

    _lib.emit(
        PASS,
        board=str(board),
        stripped=stripped,
        pours_added=added,
        pour_zones=len(pour_zones),
        rule_areas=len(info) - len(pour_zones),
        filled=filled,
        filler="pcbnew" if filled else None,
        kct_fill_area_mm2=round(refill["kct"], 1) if filled else None,
        filled_area_mm2=round(sum(z["area_mm2"] for z in pour_zones), 1),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
