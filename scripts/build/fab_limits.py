#!/usr/bin/env python3
"""The routed board against the fab's PUBLISHED limits. A gate.

DRC checks the board against the rules in its own project file, and those
rules came from this pipeline: a minimum via the project says is fine and the
fab cannot drill passes DRC every time. This holds the board to numbers the
pipeline did not write -- the fab's capability table -- and says so when a
size is legal but in a range the fab charges extra for.

The defaults are JLCPCB's multilayer, 1 oz rows as published at
https://jlcpcb.com/capabilities/pcb-capabilities (read 2026-12-14). They are
data, not code: override any of them, and record where the number came from.

    [fab.limits]
    source            = "jlcpcb.com/capabilities/pcb-capabilities, 2026-12-14"
    via_hole_min_mm   = 0.15     # below this: FAIL
    via_dia_min_mm    = 0.25
    via_hole_free_mm  = 0.20     # below this: a note, the extra-cost range
    via_dia_free_mm   = 0.45
    via_ring_min_mm   = 0.05     # (diameter - hole) / 2
    track_min_mm      = 0.09
    pth_ring_min_mm   = 0.15
    pth_ring_rec_mm   = 0.20     # under this: a note
    npth_min_mm       = 0.50
    plated_slot_min_mm = 0.50
    hole_to_hole_min_mm = 0.20   # via drill wall to via drill wall
    silk_line_min_mm  = 0.15     # under this: a note
    silk_text_min_mm  = 1.0      # under this: a note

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

An entry that matches nothing fails. Writes nothing to the board.
"""

from __future__ import annotations

import math
import re
import sys
from pathlib import Path

import pcbnew

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _lib  # noqa: E402

DEFAULTS = {
    "via_hole_min_mm": 0.15, "via_dia_min_mm": 0.25,
    "via_hole_free_mm": 0.20, "via_dia_free_mm": 0.45,
    "via_ring_min_mm": 0.05,
    "track_min_mm": 0.09,
    "pth_ring_min_mm": 0.15, "pth_ring_rec_mm": 0.20,
    "npth_min_mm": 0.50,
    "plated_slot_min_mm": 0.50,
    "hole_to_hole_min_mm": 0.20,
    "silk_line_min_mm": 0.15, "silk_text_min_mm": 1.0,
    "mark_edge_rec_mm": 3.85, "mark_clear_rec_mm": 3.0,
    "smt_to_pin_rec_mm": 5.0, "vcut_to_cap_rec_mm": 5.0,
}
DEFAULT_SOURCE = "jlcpcb.com/capabilities/pcb-capabilities (multilayer, 1 oz), read 2026-12-14"
EPS = 1e-6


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


def main() -> int:
    args = _lib.pass_parser("fab_limits").parse_args()
    cfg = _lib.load_config(args.config)
    lim_cfg = (cfg.get("fab") or {}).get("limits") or {}
    unknown = sorted(set(lim_cfg) - set(DEFAULTS) - {"source", "accept"})
    if unknown:
        _lib.fail(f"[fab.limits] unknown key(s) {unknown}; known: {sorted(DEFAULTS)}")
    L = {**DEFAULTS, **{k: float(v) for k, v in lim_cfg.items() if k in DEFAULTS}}
    source = str(lim_cfg.get("source") or DEFAULT_SOURCE)
    accepts = []
    for e in lim_cfg.get("accept") or []:
        if not (e.get("check") and e.get("match") and str(e.get("reason") or "").strip()):
            _lib.fail("[[fab.limits.accept]] needs check, match and a reason")
        accepts.append({"check": str(e["check"]), "match": str(e["match"]),
                        "reason": str(e["reason"]), "used": False})

    b = pcbnew.LoadBoard(args.board)
    if b is None:
        _lib.fail(f"pcbnew could not load {args.board}")
    MM = pcbnew.ToMM
    f_cu = b.GetLayerID("F.Cu")
    fails: list[tuple[str, str]] = []
    notes: list[str] = []

    vias = [t for t in b.GetTracks() if t.GetClass() == "PCB_VIA"]
    sizes: dict[tuple[float, float], int] = {}
    for v in vias:
        try:
            d = MM(v.GetWidth(f_cu))
        except TypeError:
            d = MM(v.GetWidth())
        key = (round(d, 3), round(MM(v.GetDrillValue()), 3))
        sizes[key] = sizes.get(key, 0) + 1
    for (d, h), n in sorted(sizes.items()):
        if (h < L["via_hole_min_mm"] - EPS or d < L["via_dia_min_mm"] - EPS
                or (d - h) / 2 < L["via_ring_min_mm"] - EPS):
            fails.append(("via", f"{n} via(s) {d}/{h} mm are below the fab's minimum "
                                 f"({L['via_dia_min_mm']}/{L['via_hole_min_mm']} mm)"))
        elif h < L["via_hole_free_mm"] - EPS or d < L["via_dia_free_mm"] - EPS:
            notes.append(f"{n} via(s) {d}/{h} mm are in the fab's extra-cost range "
                         f"(standard from {L['via_dia_free_mm']}/{L['via_hole_free_mm']} mm)")

    worst = None
    pts = [(MM(v.GetPosition().x), MM(v.GetPosition().y), MM(v.GetDrillValue()) / 2)
           for v in vias]
    for i in range(len(pts)):
        for j in range(i + 1, len(pts)):
            g = math.hypot(pts[i][0] - pts[j][0], pts[i][1] - pts[j][1]) - pts[i][2] - pts[j][2]
            if 0 <= g and (worst is None or g < worst):      # g < 0: the same hole twice
                worst = g
    if worst is not None and worst < L["hole_to_hole_min_mm"] - EPS:
        fails.append(("hole_to_hole", f"via holes {worst:.3f} mm apart "
                                      f"(minimum {L['hole_to_hole_min_mm']})"))

    widths = [MM(t.GetWidth()) for t in b.GetTracks() if t.GetClass() != "PCB_VIA"]
    wmin = min(widths) if widths else None
    if wmin is not None and wmin < L["track_min_mm"] - EPS:
        fails.append(("track", f"narrowest track {wmin:.3f} mm (minimum {L['track_min_mm']})"))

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
            try:
                sz = p.GetSize(f_cu)
            except TypeError:
                sz = p.GetSize()
            ring = min((MM(sz.x) - dx) / 2, (MM(sz.y) - dy) / 2)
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
        hit = next((a for a in accepts if a["check"] == check and a["match"] in msg), None)
        if hit:
            hit["used"] = True
            accepted.append(f"{check}: {msg} -- {hit['reason']}")
        else:
            hard.append(f"{check}: {msg}")
    for a in accepts:
        if not a["used"]:
            hard.append(f"[[fab.limits.accept]] {a['check']} / {a['match']!r} matched "
                        f"nothing -- remove the stale entry")

    log(f"fab limits from: {source}")
    log("vias: " + (", ".join(f"{n} x {d}/{h}" for (d, h), n in sorted(sizes.items())) or "none"))
    if worst is not None:
        log(f"closest via hole to via hole: {worst:.3f} mm")
    if wmin is not None:
        log(f"narrowest track: {wmin:.3f} mm")
    for n_ in notes:
        log(f"note: {n_}")
    for a_ in accepted:
        log(f"accepted: {a_}")
    for h_ in hard:
        log(f"FAIL  {h_}")
    log(f"fab_limits: {len(hard)} failure(s), {len(accepted)} accepted, {len(notes)} note(s)")
    _lib.emit("fab_limits", source=source, failures=hard, accepted=accepted, notes=notes,
              vias={f"{d}/{h}": n for (d, h), n in sorted(sizes.items())},
              narrowest_track_mm=wmin, closest_holes_mm=worst)
    return 1 if hard else 0


if __name__ == "__main__":
    raise SystemExit(main())
