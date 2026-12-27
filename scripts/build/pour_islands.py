#!/usr/bin/env python3
"""
Count the islands every pour falls into, layer by layer, and say what sits
on the small ones.

WHY
---
The autorouter cannot see a pour on a layer it may route on: it lays tracks
straight across, and the fill that follows is cut into pieces. Each piece is
still the right net, each can still be bonded to the plane by a via, DRC is
clean and the unconnected count may be zero, so nothing reports it. What it
costs is not connectivity but the path: a rail that was one sheet is now a
string of patches joined through vias, and the current of a part on a small
patch goes through however many of those vias the patch happens to have.

This pass measures that on the filled board: for every net that has a zone,
on every layer, the separate pieces of fill, their areas, and for each piece
other than the largest the pads and vias on it. A piece with neither is
floating copper.

It reads the fill as stored, so run it on a board the route (or `zones.py`)
has filled. It changes nothing.

board.toml schema
-----------------
::

    [route.islands]                 # optional; without it this only reports
    max_plane_islands = 1           # fail when a [layers] planes layer holds
                                    # more pieces of one net than this
    max_islands = 6                 # fail when any layer holds more pieces
                                    # of one net than this
    min_area_mm2 = 0.5              # pieces smaller than this are counted
                                    # as slivers, not islands (default 0.5)
    fail_floating = false           # fail on a piece with no pad and no via

Exit 0 unless a configured limit is exceeded, or the board has pours and none
of them is filled (2): its gerbers would have no planes.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _lib  # noqa: E402
import _schema  # noqa: E402

NAME = "pour_islands"


def log(*a) -> None:
    print(*a, file=sys.stderr)


def measure(board_path: str | Path, min_area_mm2: float = 0.5) -> dict:
    """{net: {layer: {"islands": [...], "slivers": n}}}, largest island first.

    An island: {"area_mm2", "at": [x, y], "pads": [ref.pad], "vias": n},
    where vias counts the net's vias and through-hole pads on the piece:
    the ways it is joined to the other layers.
    A pad is given to the piece its centre is in or within its own half-size
    of (a thermal relief leaves the centre just outside the fill).
    """
    import pcbnew
    b = pcbnew.LoadBoard(str(board_path))
    pads: dict[int, list] = {}
    for fp in b.GetFootprints():
        for p in fp.Pads():
            if p.GetNetCode() > 0:
                bb = p.GetBoundingBox()
                pads.setdefault(p.GetNetCode(), []).append(
                    (p.GetPosition(), max(bb.GetWidth(), bb.GetHeight()) // 2,
                     p.GetLayerSet(), f"{fp.GetReference()}.{p.GetNumber()}",
                     p.GetAttribute() == pcbnew.PAD_ATTRIB_PTH))
    vias: dict[int, list] = {}
    for t in b.GetTracks():
        if t.Type() == pcbnew.PCB_VIA_T and t.GetNetCode() > 0:
            vias.setdefault(t.GetNetCode(), []).append(t)

    # Two zones of one net that overlap or touch on a layer are one piece of
    # copper, so their fills are joined before anything is counted: taken
    # zone by zone, the second read as an island with no pad on it.
    merged: dict[tuple, object] = {}
    for z in b.Zones():
        if z.GetIsRuleArea() or z.GetNetCode() <= 0:
            continue
        for layer in z.GetLayerSet().CuStack():
            key = (z.GetNetCode(), z.GetNetname(), layer)
            fill = z.GetFilledPolysList(layer)
            if key not in merged:
                merged[key] = pcbnew.SHAPE_POLY_SET(fill)
            else:
                merged[key].BooleanAdd(fill)

    out: dict[str, dict] = {}
    for (nc, net, layer), poly in merged.items():
        poly.Simplify()
        slot = out.setdefault(net, {}).setdefault(
            b.GetLayerName(layer).replace(".", "_"), {"islands": [], "slivers": 0})
        for i in range(poly.OutlineCount()):
            area = poly.Outline(i).Area() / 1e12
            for h in range(poly.HoleCount(i)):
                area -= poly.Hole(i, h).Area() / 1e12
            if area < min_area_mm2:
                slot["slivers"] += 1
                continue
            box = poly.Outline(i).BBox()
            here = [(name, pth) for pos, half, lset, name, pth in pads.get(nc, [])
                    if lset.Contains(layer) and box.Contains(pos)
                    and poly.Contains(pos, i, int(half))]
            on = sorted(name for name, _pth in here)
            nv = sum(1 for v in vias.get(nc, [])
                     if v.IsOnLayer(layer) and box.Contains(v.GetPosition())
                     and poly.Contains(v.GetPosition(), i, v.GetWidth(layer) // 2))
            # a through-hole pad joins the layers as a via does
            nv += sum(1 for _name, pth in here if pth)
            c = box.GetCenter()
            slot["islands"].append({"area_mm2": round(area, 2),
                                    "at": [round(pcbnew.ToMM(c.x), 2), round(pcbnew.ToMM(c.y), 2)],
                                    "pads": on, "vias": nv})
    for layers in out.values():
        for slot in layers.values():
            slot["islands"].sort(key=lambda s: -s["area_mm2"])
    return out


def judge(found: dict, cfg: dict) -> tuple[list[str], dict]:
    """(failures, summary). No [route.islands] limit, no failure."""
    lim = (cfg.get("route") or {}).get("islands") or {}
    planes = set(_lib.plane_layers(cfg))
    fails: list[str] = []
    summary: dict[str, dict] = {}
    for net, layers in sorted(found.items()):
        for layer, slot in sorted(layers.items()):
            isl = slot["islands"]
            n = len(isl)
            floating = [s for s in isl if not s["pads"] and not s["vias"]]
            one_via = [s for s in isl[1:] if s["pads"] and s["vias"] <= 1]
            summary.setdefault(net, {})[layer] = {
                "islands": n, "slivers": slot["slivers"], "floating": len(floating),
                "largest_mm2": isl[0]["area_mm2"] if isl else 0.0,
                "minor_with_pads": sum(1 for s in isl[1:] if s["pads"]),
                "minor_joined_at_one_point_or_none": len(one_via)}
            cap = lim.get("max_plane_islands") if layer in planes else None
            if cap is not None and n > int(cap):
                fails.append(f"{net} on plane layer {layer}: {n} pieces, limit {cap}")
            if lim.get("max_islands") is not None and n > int(lim["max_islands"]):
                fails.append(f"{net} on {layer}: {n} pieces, limit {lim['max_islands']}")
            if lim.get("fail_floating") and floating:
                fails.append(f"{net} on {layer}: {len(floating)} piece(s) with no pad and no "
                             f"via, first at {floating[0]['at']}")
    return fails, summary


def main() -> int:
    ap = _lib.pass_parser(NAME)
    args = ap.parse_args()
    board = Path(args.board)
    if not board.exists():
        _lib.fail(f"{board} not found")
    cfg = _lib.load_config(args.config)
    lim = (cfg.get("route") or {}).get("islands") or {}
    found = measure(board, float(_schema.settings(cfg, "route.islands")["min_area_mm2"]))
    fails, summary = judge(found, cfg)

    filled = any(slot["islands"] or slot["slivers"]
                 for layers in found.values() for slot in layers.values())
    if found and not filled:
        fails.append("the board has pours and none of them is filled: it plots with no planes, and "
                     "there is nothing here to measure. `make export` fills them, or zones.py")
    for net, layers in sorted(found.items()):
        for layer, slot in sorted(layers.items()):
            isl = slot["islands"]
            if len(isl) <= 1:
                continue
            log(f"{net} on {layer}: {len(isl)} pieces (largest {isl[0]['area_mm2']} mm2"
                + (f", {slot['slivers']} sliver(s)" if slot["slivers"] else "") + ")")
            for s in isl[1:]:
                what = (f"pads {', '.join(s['pads'][:8])}" + (" ..." if len(s["pads"]) > 8 else "")
                        if s["pads"] else "no pad")
                log(f"    {s['area_mm2']:>8} mm2 at {s['at']}: {what}; {s['vias']} via(s) or through pad(s)"
                    + ("   FLOATING" if not s["pads"] and not s["vias"] else
                       "   joined to the other layers at one point or none" if s["pads"] and s["vias"] <= 1 else ""))
    for f in fails:
        log(f"  FAIL {f}")
    split = sum(1 for layers in summary.values() for s in layers.values() if s["islands"] > 1)
    log(f"pour islands: {split} net/layer pour(s) in more than one piece"
        + ("" if lim else "  (report only: no [route.islands] limit set)"))
    _lib.emit(NAME, board=str(board), ok=not fails, failures=fails, filled=filled,
              limits=dict(lim), summary=summary, islands=found)
    return 2 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
