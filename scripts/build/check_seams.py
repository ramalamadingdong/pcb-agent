#!/usr/bin/env python3
"""Does any net hang together only where two shapes touch without overlapping?

WHY
---
KiCad and its DRC call two shapes that share an edge connected. The gerbers
carry them as two objects whose edges coincide, and the format does not
promise that they stay joined: the specification (2024.05, "Objects that
touch or overlap marginally can become separated under perturbation") tells
the writer to overlap solidly wherever current is meant to flow. A reader
that rounds the wrong way images a hairline gap.

The usual source is two pours of one net on one layer with different
priorities. The filler gives the shared ground to the higher one and cuts the
other back to exactly its outline: no area in common, whatever the drawing
said. Draw them as one polygon.

HOW
---
Every copper object (pad, track, via, each piece of fill) is shrunk by half a
micron on its own, and connectivity is worked out again from what still
overlaps, through vias and plated holes from layer to layer. A net whose pads
were in one piece before and are in several after hangs on a seam. Shrinking
the joined copper instead would hide it: joined, the seam is gone.

Reads the fill as stored, so run it on a board that is filled. Writes nothing.

board.toml schema
-----------------
::

    [[seams.accept]]
    net    = "SHIELD"
    reason = "carries no current; the two areas are joined by the screw as well"

Exit 0, or 1 when a net hangs on a seam or an accept entry matched nothing.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _lib  # noqa: E402

NAME = "check_seams"
SHRINK_NM = 500


def log(*a) -> None:
    print(*a, file=sys.stderr)


def _pieces(b, pcbnew, items: list, zones: list, shrink: int) -> list[set[str]]:
    """The pads of one net, grouped by what still hangs together."""
    err = pcbnew.FromMM(0.002)
    layers = [ly for ly in b.GetEnabledLayers().CuStack()]
    parent: dict = {}

    def find(a):
        parent.setdefault(a, a)
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    outlines = {}
    for ly in layers:
        joined = pcbnew.SHAPE_POLY_SET()
        for it, _label, _pos in items:
            if not it.IsOnLayer(ly):
                continue
            one = pcbnew.SHAPE_POLY_SET()
            it.TransformShapeToPolygon(one, ly, 0, err, pcbnew.ERROR_INSIDE)
            if shrink:
                one.Inflate(-shrink, pcbnew.CORNER_STRATEGY_ALLOW_ACUTE_CORNERS, err)
            joined.Append(one)
        for z in zones:
            if not z.IsOnLayer(ly):
                continue
            one = pcbnew.SHAPE_POLY_SET(z.GetFilledPolysList(ly))
            if shrink:
                one.Inflate(-shrink, pcbnew.CORNER_STRATEGY_ALLOW_ACUTE_CORNERS, err)
            joined.Append(one)
        joined.Simplify()
        outlines[ly] = joined
    pads: dict = {}
    for k, (it, label, pos) in enumerate(items):
        if label is None and it.Type() != pcbnew.PCB_VIA_T:
            continue                                     # a track joins one layer only
        through = label is None or it.GetAttribute() == pcbnew.PAD_ATTRIB_PTH
        for ly in layers:
            if not it.IsOnLayer(ly):
                continue
            for i in range(outlines[ly].OutlineCount()):
                # a point of the item's own copper; a ring pad's centre is not one
                if outlines[ly].Contains(pos[ly], i, 0):
                    parent[find((ly, i))] = find(("item", k))
                    break
            if not through:
                break
        if label is not None:
            pads[k] = label
    groups: dict = {}
    for k, label in pads.items():
        groups.setdefault(find(("item", k)), set()).add(label)
    return sorted(groups.values(), key=lambda g: (-len(g), sorted(g)))


def _own_points(it, layers, pcbnew) -> dict:
    """{layer: a point well inside the item's copper there}."""
    out = {}
    for ly in layers:
        if not it.IsOnLayer(ly):
            continue
        pt = it.GetPosition()
        if it.Type() == pcbnew.PCB_PAD_T:
            poly = pcbnew.SHAPE_POLY_SET()
            it.TransformShapeToPolygon(poly, ly, 0, pcbnew.FromMM(0.002), pcbnew.ERROR_INSIDE)
            step = pcbnew.FromMM(0.02)
            # drawn or offset copper: shrink until little is left, take a corner of that
            if poly.OutlineCount() and not poly.Contains(pt, -1, 0):
                while True:
                    less = pcbnew.SHAPE_POLY_SET(poly)
                    less.Inflate(-step, pcbnew.CORNER_STRATEGY_ALLOW_ACUTE_CORNERS, pcbnew.FromMM(0.002))
                    if not less.OutlineCount():
                        break
                    poly = less
                pt = pcbnew.VECTOR2I(poly.Outline(0).CPoint(0))
        out[ly] = pt
    return out


def seams(board_path: str | Path) -> dict[str, list[list[str]]]:
    """{net: [pads of each piece]} for every net that falls apart when each
    of its shapes is shrunk, and did not before."""
    import pcbnew
    b = pcbnew.LoadBoard(str(board_path))
    if b is None:
        _lib.fail(f"pcbnew could not load {board_path}")
    layers = [ly for ly in b.GetEnabledLayers().CuStack()]
    items: dict[str, list] = {}
    for fp in b.GetFootprints():
        for p in fp.Pads():
            if p.GetNetCode() > 0 and any(p.IsOnLayer(ly) for ly in layers):
                items.setdefault(p.GetNetname(), []).append(
                    (p, f"{fp.GetReference()}.{p.GetNumber()}", _own_points(p, layers, pcbnew)))
    for t in b.GetTracks():
        if t.GetNetCode() > 0:
            items.setdefault(t.GetNetname(), []).append((t, None, _own_points(t, layers, pcbnew)))
    zones: dict[str, list] = {}
    for z in b.Zones():
        if not z.GetIsRuleArea() and z.GetNetCode() > 0:
            zones.setdefault(z.GetNetname(), []).append(z)
    out = {}
    for net, its in sorted(items.items()):
        if sum(1 for _i, label, _p in its if label) < 2:
            continue
        after = _pieces(b, pcbnew, its, zones.get(net, []), SHRINK_NM)
        if len(after) < 2:
            continue
        before = _pieces(b, pcbnew, its, zones.get(net, []), 0)
        if len(after) > len(before):
            out[net] = [sorted(g) for g in after]
    return out


def main() -> int:
    ap = _lib.pass_parser(NAME)
    args = ap.parse_args()
    board = Path(args.board)
    if not board.exists():
        _lib.fail(f"{board} not found")
    cfg = _lib.load_config(args.config)
    accept: dict[str, str] = {}
    for i, e in enumerate((cfg.get("seams") or {}).get("accept") or [], 1):
        if not e.get("net") or not str(e.get("reason") or "").strip():
            _lib.fail(f"[[seams.accept]] #{i} needs net and reason")
        accept[str(e["net"])] = str(e["reason"])
    found = seams(board)
    fails = []
    for net, parts in found.items():
        small = parts[-1]
        text = (f"{net} is joined only where shapes touch without overlapping: "
                f"{len(parts)} pieces once each shape is 0.5 um smaller, the smallest with "
                f"{', '.join(small[:6])}{' ...' if len(small) > 6 else ''}")
        if net in accept:
            log(f"  accepted: {text} -- {accept[net]}")
        else:
            fails.append(text)
    fails += [f"[[seams.accept]] {net} matched nothing: remove the stale entry"
              for net in sorted(set(accept) - set(found))]
    for f in fails:
        log(f"  FAIL  seams: {f}")
    if fails and set(found) - set(accept):
        log("  Two pours of one net on one layer with different priorities do this. Draw them "
            "as one polygon, or lay a track or a pad across the edge.")
    if not fails:
        log("  PASS  seams: every net still holds with each shape 0.5 um smaller")
    _lib.emit(NAME, board=str(board), ok=not fails, failures=fails,
              seams=found, accepted=sorted(set(accept) & set(found)))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
