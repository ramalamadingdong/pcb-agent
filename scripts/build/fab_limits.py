#!/usr/bin/env python3
"""The routed board against the fab's PUBLISHED limits. A gate.

DRC checks the board against the rules in its own project file, and those
rules came from this pipeline: a minimum via the project says is fine and the
fab cannot drill passes DRC every time. This holds the board to numbers the
pipeline did not write -- the fab's capability table -- and says so when a
size is legal but in a range the fab charges extra for.

The numbers are JLCPCB's published table, the row for this board's layer count
and copper weight (_rules.fab_limits, with the page and the day it was read).
Two layers have wider limits than four. Override any of them in [fab.limits],
and write down in `source` where yours came from; docs/settings.md has the list.

Measured on the board: vias, holes and the walls between them, tracks, rings,
slots, silkscreen, and pads with a clearance of their own. Taken from the
project beside it, and from the rules in its .kicad_dru: the clearances DRC
works with. DRC finds every place that is closer than they say, so the question
left is whether they say enough.

For a board the fab also assembles ([fab.jlc] bom_csv) four more are measured.
They are the fab's design ADVICE, not limits, so they only ever give a note:

    mark_edge_rec_mm   = 3.85    # fiducial centre to board edge: the rail hides it
    mark_clear_rec_mm  = 3.0     # nothing drawn this close to a fiducial's centre
    smt_to_pin_rec_mm  = 5.0     # solder-side SMT part to a through pin: closer
                                 # than this it cannot be wave soldered
    vcut_to_cap_rec_mm = 5.0     # ceramic capacitor to a V-cut edge

From the fab's SMT design pages (in Chinese), read 2026-12-26:
jlc-smt.com/technology/detail/62691.html (marks), 62703.html (V-cut),
62761.html (pins). Set one to 0 to leave it out.

A real, explained exception goes in the ledger, as everywhere else:

    [[fab.limits.accept]]
    check  = "pth_ring"          # the check name printed in the FAIL line
    match  = "J3."               # text the failure must contain
    reason = "previous order: built as drawn with this ring"

`match` is read as whole words: "J3.1" is not J3.11, and "J3." is all of J3. A
pad, a pair of holes and a rule are a failure each. The vias of one size are
one failure, and so are the tracks of one net and width: it gives their number
and the first place, and an entry that has the number in it ("12 via(s)") stops
covering them when there is one more. An entry that matches nothing fails.
Writes nothing to the board.
"""

from __future__ import annotations

import json
import math
import re
import sys
from pathlib import Path

import pcbnew

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _geom  # noqa: E402
import _lib  # noqa: E402
import _rules  # noqa: E402
import drc_sample  # noqa: E402

EPS = 1e-6
# KiCad draws the curve of a pad as a polygon up to this far inside it.
CURVE_MM = 0.005


def log(*a) -> None:
    print(*a, file=sys.stderr)


def _some(names, n: int = 8) -> str:
    names = sorted(set(names))
    return ", ".join(names[:n]) + (f" (+{len(names) - n} more)" if len(names) > n else "")


def assembly_notes(b, L: dict) -> list[str]:
    """The fab's assembly advice, measured. See the module docstring."""
    MM, FM = pcbnew.ToMM, pcbnew.FromMM
    notes: list[str] = []
    outline = pcbnew.SHAPE_POLY_SET()
    b.GetBoardPolygonOutlines(outline, True)
    rings = [outline.Outline(i) for i in range(outline.OutlineCount())]

    def to_edge(pt) -> float:
        return min((MM(int(r.Distance(pt, True))) for r in rings), default=math.inf)

    fid_props = {getattr(pcbnew, n) for n in ("PAD_PROP_FIDUCIAL_GLBL", "PAD_PROP_FIDUCIAL_LOCAL")
                 if hasattr(pcbnew, n)}
    marks, parts = [], []
    for fp in b.GetFootprints():
        fid = next((p for p in fp.Pads() if p.GetProperty() in fid_props), None)
        if fid is not None:
            marks.append((fp, fid))
        else:
            parts.append(fp)

    near = [f"{fp.GetReference()} {to_edge(p.GetPosition()):.2f} mm" for fp, p in marks
            if to_edge(p.GetPosition()) < L["mark_edge_rec_mm"] - 1e-3]
    if near:
        notes.append(f"fiducial(s) under {L['mark_edge_rec_mm']} mm from the board edge, where "
                     f"the machine's rail can cover them: {_some(near)}")

    r = FM(L["mark_clear_rec_mm"])
    crowded = []
    for fp, p in marks if r else []:
        front = p.IsOnLayer(pcbnew.F_Cu)
        cu, silk = (pcbnew.F_Cu, pcbnew.F_SilkS) if front else (pcbnew.B_Cu, pcbnew.B_SilkS)
        disc = pcbnew.SHAPE_CIRCLE(p.GetPosition(), int(r))
        hits = set()
        for t in b.GetTracks():
            if t.IsOnLayer(cu) and t.GetEffectiveShape(cu).Collide(disc, 0):
                hits.add("tracks or vias")
        for other in b.GetFootprints():
            if other.GetReference() == fp.GetReference():
                continue
            if any(q.IsOnLayer(cu) and q.GetEffectiveShape(cu).Collide(disc, 0) for q in other.Pads()):
                hits.add(f"pads of {other.GetReference()}")
            if any(g.GetLayer() == silk and g.GetEffectiveShape(silk).Collide(disc, 0)
                   for g in other.GraphicalItems()):
                hits.add("silkscreen")
        if hits:
            crowded.append(f"{fp.GetReference()} ({', '.join(sorted(hits))})")
    if crowded:
        notes.append(f"something within {L['mark_clear_rec_mm']} mm of a fiducial's centre, which "
                     f"the camera can mistake for it: {_some(crowded, 6)}")

    r = FM(L["smt_to_pin_rec_mm"])
    if r:
        pins = [(fp, p) for fp in parts for p in fp.Pads()
                if p.GetAttribute() == pcbnew.PAD_ATTRIB_PTH and p.GetNumber()]
        by_hand: dict[str, set] = {}
        for fp in parts:
            smd = [q for q in fp.Pads() if q.GetAttribute() == pcbnew.PAD_ATTRIB_SMD and q.GetNumber()]
            if not smd:
                continue
            cu = pcbnew.B_Cu if fp.IsFlipped() else pcbnew.F_Cu
            for tht, pin in pins:
                # a pin is soldered on the side away from its part
                if tht.IsFlipped() == fp.IsFlipped() or tht.GetReference() == fp.GetReference():
                    continue
                if any(q.IsOnLayer(cu) and q.GetEffectiveShape(cu).Collide(
                        pcbnew.SHAPE_CIRCLE(pin.GetPosition(), int(r)), 0) for q in smd):
                    by_hand.setdefault(tht.GetReference(), set()).add(fp.GetReference())
        if by_hand:
            notes.append(f"through-hole part(s) with SMT parts within {L['smt_to_pin_rec_mm']} mm of "
                         "a pin on the solder side, so they cannot be wave soldered: "
                         + _some([f"{t} ({_some(s, 3)})" for t, s in by_hand.items()], 6))

    lim = L["vcut_to_cap_rec_mm"]
    if lim:
        caps = []
        for fp in parts:
            smd = [q for q in fp.Pads() if q.GetAttribute() == pcbnew.PAD_ATTRIB_SMD]
            if re.fullmatch(r"C\d+", fp.GetReference()) and smd \
                    and min(to_edge(q.GetPosition()) for q in smd) < lim:
                caps.append(fp.GetReference())
        if caps:
            notes.append(f"capacitor(s) within {lim} mm of the board edge: {_some(caps)}. Snapping a "
                         "V-cut there can crack a ceramic one: ask for mouse-bites, or a rail on "
                         "another edge")
    return notes


def hole_of(pad) -> tuple[tuple, tuple, float] | None:
    """(end, end, radius) of a pad's hole on KiCad's page: a slot along its
    length, a round one with both ends in one place. None without a hole."""
    d, c = pad.GetDrillSize(), pad.GetPosition()
    if d.x <= 0 or d.y <= 0:
        return None
    half = abs(d.x - d.y) / 2
    ang = pad.GetOrientation().AsRadians() + (0.0 if d.x >= d.y else math.pi / 2)
    ux, uy = half * math.cos(ang), -half * math.sin(ang)       # the page runs Y down
    return (c.x - ux, c.y - uy), (c.x + ux, c.y + uy), min(d.x, d.y) / 2


def ring_mm(pad, layers) -> float:
    """The thinnest copper round a plated hole, on the layer where it is
    thinnest and with the hole where it sits in the pad."""
    a, z, r = hole_of(pad)
    hole, worst = pad.GetDrillSize(), math.inf
    for layer in layers:
        if not pad.FlashLayer(layer):
            continue
        shape = pad.GetEffectivePolygon(layer)
        outlines = [[(q.x, q.y) for q in map(ln.CPoint, range(ln.PointCount()))]
                    for ln in map(shape.Outline, range(shape.OutlineCount()))]
        ring = max((_geom.ring_left(a, z, r, o) for o in outlines), default=-r) + pcbnew.FromMM(CURVE_MM)
        if pad.GetShape(layer) != pcbnew.PAD_SHAPE_CUSTOM:      # there the size is not the pad's
            size = pad.GetSize(layer)
            ring = min(ring, (size.x - hole.x) / 2, (size.y - hole.y) / 2)
        worst = min(worst, ring)
    return pcbnew.ToMM(int(worst)) if worst < math.inf else -pcbnew.ToMM(int(r))


def drilled(b, frame) -> list[tuple]:
    """Every hole in the board as (name, end, end, radius), in board
    coordinates: vias, plated and unplated pads."""
    MM = pcbnew.ToMM

    def at(x, y):
        return (MM(int(x)) - frame[0], frame[1] - MM(int(y)))

    out = []
    for t in b.GetTracks():
        if t.GetClass() == "PCB_VIA":
            p = at(t.GetPosition().x, t.GetPosition().y)
            out.append((f"a {t.GetNetname() or 'no-net'} via", p, p, MM(t.GetDrillValue()) / 2))
    for fp in b.GetFootprints():
        for p in fp.Pads():
            hole = hole_of(p)
            if hole:
                a, z, r = hole
                out.append((f"{fp.GetReference()}.{p.GetNumber() or 'hole'}", at(*a), at(*z), MM(int(r))))
    return out


def project_rules(board: Path) -> tuple[dict[str, float], dict]:
    """(net class -> clearance, the board's own minimums) from the project
    file, which is what DRC judges the board by."""
    pro = board.with_suffix(".kicad_pro")
    if not pro.exists():
        _lib.fail(f"{pro} is missing: DRC works with KiCad's defaults and not this board's rules")
    doc = json.loads(pro.read_text(encoding="utf-8"))
    classes = (doc.get("net_settings") or {}).get("classes") or []
    rules = ((doc.get("board") or {}).get("design_settings") or {}).get("rules") or {}
    return ({str(c.get("name")): float(c["clearance"]) for c in classes
             if isinstance(c, dict) and c.get("clearance") is not None}, rules)


def main() -> int:
    args = _lib.pass_parser("fab_limits").parse_args()
    cfg = _lib.load_config(args.config)
    b = pcbnew.LoadBoard(args.board)
    if b is None:
        _lib.fail(f"pcbnew could not load {args.board}")
    try:
        L = _rules.fab_limits(cfg, b.GetCopperLayerCount())
    except _rules.RuleError as exc:
        _lib.fail(str(exc))
    source = str(L["source"])
    accepts = list(L.get("accept") or [])
    used: set[int] = set()

    MM = pcbnew.ToMM
    f_cu = b.GetLayerID("F.Cu")
    frame = _lib.board_frame(b)
    classes, rules = project_rules(Path(args.board))
    fails: list[tuple[str, str]] = _rules.finer_than_fab(
        classes, rules, L, drc_sample.own_rules(Path(args.board)))
    notes: list[str] = []

    def at(item) -> str:
        c = item.GetPosition()
        return f"({MM(c.x) - frame[0]:.2f}, {frame[1] - MM(c.y):.2f})"

    # DRC takes the clearance that a pad or its part sets for itself in place
    # of the class's, down to the board's own minimum. Without one, to nothing.
    if not float(rules.get("min_clearance") or 0.0):
        own: dict[tuple[str, float], int] = {}
        for fp in b.GetFootprints():
            for p in fp.Pads():
                gap = p.GetClearanceOverrides(None)
                if gap is not None and p.IsOnCopperLayer() and MM(gap) < L["space_min_mm"] - EPS:
                    key = (fp.GetReference(), round(MM(gap), 4))
                    own[key] = own.get(key, 0) + 1
        for (ref, gap), n in sorted(own.items()):
            fails.append(("spacing", f"{ref}: {n} pad(s) with a clearance of their own of {gap:g} mm "
                                     f"(minimum {L['space_min_mm']:g})"))

    vias = [t for t in b.GetTracks() if t.GetClass() == "PCB_VIA"]
    sizes: dict[tuple[float, float], int] = {}
    first: dict[tuple[float, float], str] = {}
    for v in vias:
        try:
            d = MM(v.GetWidth(f_cu))
        except TypeError:
            d = MM(v.GetWidth())
        key = (round(d, 3), round(MM(v.GetDrillValue()), 3))
        sizes[key] = sizes.get(key, 0) + 1
        first.setdefault(key, at(v))
    for (d, h), n in sorted(sizes.items()):
        small = [f"{what} {mm:g} mm (minimum {L[limit]:g})" for what, mm, limit in (
            ("diameter", d, "via_dia_min_mm"), ("hole", h, "via_hole_min_mm"),
            ("ring", round((d - h) / 2, 4), "via_ring_min_mm")) if mm < L[limit] - EPS]
        if small:
            fails.append(("via", f"{n} via(s) {d}/{h} mm are below the fab's minimum: "
                                 f"{', '.join(small)}, the first at {first[d, h]}"))
        elif h < L["via_hole_free_mm"] - EPS or d < L["via_dia_free_mm"] - EPS:
            notes.append(f"{n} via(s) {d}/{h} mm are in the fab's extra-cost range "
                         f"(standard from {L['via_dia_free_mm']}/{L['via_hole_free_mm']} mm)")

    # Two holes that run into each other break the drill, and DRC gives that
    # only a warning.
    holes = drilled(b, frame)
    for gap, one, other, (x, y) in _geom.close_holes(holes, L["hole_to_hole_min_mm"] - EPS):
        how = f"{gap:.3f} mm apart" if gap >= 0 else f"overlap by {-gap:.3f} mm"
        fails.append(("hole_to_hole", f"holes of {one} and {other} at ({x:.2f}, {y:.2f}): {how} "
                                      f"(minimum {L['hole_to_hole_min_mm']})"))

    # The strip of board that is left beside a hole. Milling is off by up to
    # 0.2 mm, so a thin one can be gone on the finished board.
    outline = pcbnew.SHAPE_POLY_SET()
    b.GetBoardPolygonOutlines(outline, True)
    rings = [ring for i in range(outline.OutlineCount())
             for ring in (outline.Outline(i), *(outline.Hole(i, h) for h in range(outline.HoleCount(i))))]
    edges = []
    for ring in rings:
        pts = [(MM(ring.CPoint(k).x) - frame[0], frame[1] - MM(ring.CPoint(k).y))
               for k in range(ring.PointCount())]
        edges += zip(pts, pts[1:] + pts[:1])
    thin = []
    for name, p, q, r in holes:
        strip = min((_geom.seg_seg_dist(p, q, *e) for e in edges), default=math.inf) - r
        if strip < L["hole_to_edge_rec_mm"] - 1e-3:
            thin.append(f"{name} {strip:.2f} mm" if strip > 0 else f"{name}, which the edge cuts")
    if thin:
        notes.append(f"hole(s) under {L['hole_to_edge_rec_mm']} mm from the board edge, wall to edge: "
                     f"{_some(thin)}. Milling can take a strip that thin away")

    widths: dict[tuple[str, float], list] = {}
    for t in b.GetTracks():
        if t.GetClass() != "PCB_VIA":
            widths.setdefault((t.GetNetname(), round(MM(t.GetWidth()), 4)), []).append(t)
    wmin = min((w for _n, w in widths), default=None)
    for (net, w), items in sorted(widths.items()):
        if w < L["track_min_mm"] - EPS:
            fails.append(("track", f"net {net or 'none'}: {len(items)} track(s) {w} mm wide, the "
                                   f"first at {at(items[0])} (minimum {L['track_min_mm']})"))

    copper = list(b.GetEnabledLayers().CuStack())
    for fp in b.GetFootprints():
        for p in fp.Pads():
            a = p.GetAttribute()
            if a in (pcbnew.PAD_ATTRIB_SMD, pcbnew.PAD_ATTRIB_CONN):
                continue
            dx, dy = MM(p.GetDrillSize().x), MM(p.GetDrillSize().y)
            name = f"{fp.GetReference()}.{p.GetNumber() or '-'}"
            if a == pcbnew.PAD_ATTRIB_NPTH:
                if min(dx, dy) < L["npth_min_mm"] - EPS:
                    fails.append(("npth", f"{name} NPTH {min(dx, dy)} mm "
                                          f"(minimum {L['npth_min_mm']})"))
                continue
            ring = ring_mm(p, copper)
            if dx != dy and min(dx, dy) < L["plated_slot_min_mm"] - EPS:
                fails.append(("plated_slot", f"{name} plated slot {min(dx, dy)} mm wide "
                                             f"(minimum {L['plated_slot_min_mm']})"))
            if ring < L["pth_ring_min_mm"] - EPS:
                fails.append(("pth_ring", f"{name} annular ring {ring:.3f} mm "
                                          f"(minimum {L['pth_ring_min_mm']})"))
            elif ring < L["pth_ring_rec_mm"] - EPS:
                notes.append(f"{name} annular ring {ring:.3f} mm: above the "
                             f"{L['pth_ring_min_mm']} minimum, under the "
                             f"{L['pth_ring_rec_mm']} recommended")

    silk = (pcbnew.F_SilkS, pcbnew.B_SilkS)
    thin, small = 0, {}

    def silk_items():
        yield from b.GetDrawings()
        for fp in b.GetFootprints():
            yield from fp.GraphicalItems()
            for fld in fp.GetFields():
                if fld.IsVisible():
                    yield fld

    for it in silk_items():
        if it.GetLayer() not in silk:
            continue
        if hasattr(it, "GetTextHeight"):
            if MM(it.GetTextThickness()) < L["silk_line_min_mm"] - EPS:
                thin += 1
            h = round(MM(it.GetTextHeight()), 2)
            if h < L["silk_text_min_mm"] - EPS:
                small[h] = small.get(h, 0) + 1
        elif hasattr(it, "GetWidth") and 0 < MM(it.GetWidth()) < L["silk_line_min_mm"] - EPS:
            thin += 1
    if thin:
        notes.append(f"{thin} silk line(s)/text stroke(s) thinner than "
                     f"{L['silk_line_min_mm']} mm: the fab may thicken or drop them")
    if small:
        notes.append(f"silk text under {L['silk_text_min_mm']} mm: "
                     + ", ".join(f"{n} at {h} mm" for h, n in sorted(small.items())))

    if ((cfg.get("fab") or {}).get("jlc") or {}).get("bom_csv"):
        notes += assembly_notes(b, L)

    hard, accepted = [], []
    for check, msg in fails:
        hit = _rules.limit_accept(cfg, check, msg)
        if hit is not None:
            used.add(next(i for i, a in enumerate(accepts) if a is hit))
            accepted.append(f"{check}: {msg} -- {hit['reason']}")
        else:
            hard.append(f"{check}: {msg}")
    for i, a in enumerate(accepts):
        if i not in used:
            hard.append(f"[[fab.limits.accept]] {a['check']} / {a['match']!r} matched "
                        f"nothing -- remove the stale entry")

    log(f"fab limits from: {source}")
    log("vias: " + (", ".join(f"{n} x {d}/{h}" for (d, h), n in sorted(sizes.items())) or "none"))
    near = _geom.close_holes(holes, 1.0)
    worst = near[0][0] if near else None
    if near:
        log(f"closest holes: {worst:.3f} mm, {near[0][1]} and {near[0][2]}")
    if wmin is not None:
        log(f"narrowest track: {wmin:.3f} mm")
    for n_ in notes:
        log(f"note: {n_}")
    for a_ in accepted:
        log(f"accepted: {a_}")
    for h_ in hard[:40]:
        log(f"FAIL  {h_}")
    if len(hard) > 40:
        log(f"FAIL  ... and {len(hard) - 40} more")
    log(f"fab_limits: {len(hard)} failure(s), {len(accepted)} accepted, {len(notes)} note(s)")
    _lib.emit("fab_limits", source=source, failures=hard, accepted=accepted, notes=notes,
              vias={f"{d}/{h}": n for (d, h), n in sorted(sizes.items())},
              narrowest_track_mm=wmin, closest_holes_mm=worst)
    return 1 if hard else 0


if __name__ == "__main__":
    raise SystemExit(main())
