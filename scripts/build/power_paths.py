#!/usr/bin/env python3
"""Is there enough copper all the way from a supply to what it feeds?

WHY
---
The gerber check holds every track of a power net to a width. A pour has none.
A keepout, another net's track or a via that moved can pinch the sheet that
feeds the whole board down to a thread, and nothing says so: the net is still
in one piece, DRC is clean, and every track is wide enough.

This measures the copper where board.toml says a current has to get through:
from one group of pads to another, on all layers and along all parallel ways
together, at the place where there is least of it.

HOW
---
The narrowest place is where the most that can flow gets stuck. The net's
copper is covered with a grid of triangles. Each side of a triangle carries
one unit, a via as much as a track as wide as its barrel is round (pi x
drill), and units are sent from the one group to the other until no more get
through. A grid is a little wider in some directions than in others, so the
width reads within about a tenth, and a path only fails below 88 % of what was
asked.

It counts width, not amperes. An inner layer counts like an outer one, though
its copper is often half as thick: ask for twice the width there.

Reads the fill as stored, so run it on a board that is filled. Writes nothing.

board.toml schema
-----------------
::

    [[nets.power.path]]
    net = "VIN"
    from = ["J1.1"]                 # Ref.Pad, or Ref for all its pads on the net
    to = ["U1.4", "U1.5"]           # the current splits over these
    min_width_mm = 2.0

Exit 0, or 1 when a path is narrower than it says. With no path declared
nothing is measured, which is a SKIP.
"""

from __future__ import annotations

import math
import sys
from bisect import bisect_right
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _lib  # noqa: E402
import _rules  # noqa: E402
import _schema  # noqa: E402

NAME = "power_paths"
ENOUGH = 0.88               # of the width asked for: see HOW
# Millimetres of copper that one side of the grid's triangles stands for, as a
# part of its length. It is 1/2.31 to 1/2 with the direction; this is between.
PER_SIDE = 1 / 2.155
PARTS = 3                   # a side is looked at every 0.05 mm, so that it jumps no gap

Pt = tuple[float, float]


def log(*a) -> None:
    print(*a, file=sys.stderr)


class Grid:
    """The points of a triangular grid that lie on copper, and their sides."""

    def __init__(self, copper: dict[str, list[list[Pt]]], step: float):
        self.layers = [ly for ly, rings in copper.items() if rings]
        pts = [p for ly in self.layers for ring in copper[ly] for p in ring]
        self.x0, self.y0 = min(p[0] for p in pts), min(p[1] for p in pts)
        self.step, self.row = step, step * math.sqrt(3) / 2
        self.cols = int((max(p[0] for p in pts) - self.x0) / step) + 3
        self.rows = int((max(p[1] for p in pts) - self.y0) / self.row) + 2
        self.lines = [self._scan(copper[ly]) for ly in self.layers]
        self.size = len(self.layers) * self.rows * self.cols

    def _scan(self, rings: list[list[Pt]]) -> list[list[float]]:
        """Where each line of the grid, and PARTS - 1 more between two of them,
        enters and leaves the copper."""
        h = self.row / PARTS
        first = self.y0 + self.row / 2
        lines: list[list[float]] = [[] for _ in range(self.rows * PARTS)]
        for ring in rings:
            for (ax, ay), (bx, by) in zip(ring, ring[1:] + ring[:1]):
                if ay == by:
                    continue
                if ay > by:
                    ax, ay, bx, by = bx, by, ax, ay
                for t in range(max(0, math.ceil((ay - first) / h)), len(lines)):
                    y = first + t * h
                    if y >= by:
                        break
                    lines[t].append(ax + (y - ay) * (bx - ax) / (by - ay))
        for line in lines:
            line.sort()
            for i in range(len(line) - 1, 0, -1):       # a slit of no width is no gap
                if i < len(line) and line[i] - line[i - 1] < 1e-6:
                    del line[i - 1:i + 1]
        return lines

    def at(self, node: int) -> tuple[str, float, float]:
        k, rest = divmod(node, self.rows * self.cols)
        r, c = divmod(rest, self.cols)
        return self.layers[k], self.x0 + (c + r % 2 / 2) * self.step, self.y0 + (r + 0.5) * self.row

    def within(self, layer: str, inside, box: tuple[float, float, float, float]) -> list[int]:
        """The grid's points on this layer's copper for which inside(x, y) holds."""
        if layer not in self.layers:
            return []
        k = self.layers.index(layer)
        out = []
        for r in range(max(0, int((box[1] - self.y0) / self.row) - 1),
                       min(self.rows, int((box[3] - self.y0) / self.row) + 2)):
            line, y = self.lines[k][r * PARTS], self.y0 + (r + 0.5) * self.row
            for c in range(max(0, int((box[0] - self.x0) / self.step) - 1),
                           min(self.cols, int((box[2] - self.x0) / self.step) + 2)):
                x = self.x0 + (c + r % 2 / 2) * self.step
                if bisect_right(line, x) % 2 and inside(x, y):
                    out.append((k * self.rows + r) * self.cols + c)
        return out

    def sides(self, node: int) -> list[int]:
        """The neighbours that can be reached without leaving the copper."""
        k, rest = divmod(node, self.rows * self.cols)
        r, c = divmod(rest, self.cols)
        x = self.x0 + (c + r % 2 / 2) * self.step
        lines, t = self.lines[k], r * PARTS
        out = []
        here = bisect_right(lines[t], x)
        for d in (-1, 1):
            if 0 <= c + d < self.cols and bisect_right(lines[t], x + d * self.step) == here:
                out.append(node + d)
        for down in (-1, 1):
            if not 0 <= r + down < self.rows:
                continue
            for d in (-1, 1):
                to = c + (d + 1) // 2 - (1 - r % 2)
                if 0 <= to < self.cols and all(
                        bisect_right(lines[t + down * q], x + d * self.step / 2 * q / PARTS) % 2
                        for q in range(1, PARTS + 1)):
                    out.append(node + down * self.cols + to - c)
        return out


def in_rings(rings: list[list[Pt]]):
    """A test for `inside these outlines`, even-odd."""
    def inside(x: float, y: float) -> bool:
        odd = False
        for ring in rings:
            for (ax, ay), (bx, by) in zip(ring, ring[1:] + ring[:1]):
                if (ay > y) != (by > y) and x < ax + (y - ay) * (bx - ax) / (by - ay):
                    odd = not odd
        return odd
    return inside


def box_of(rings: list[list[Pt]]) -> tuple[float, float, float, float]:
    xs, ys = [p[0] for r in rings for p in r], [p[1] for r in rings for p in r]
    return min(xs), min(ys), max(xs), max(ys)


def narrowest(copper: dict[str, list[list[Pt]]], joints: list[tuple[float, float, float, list[str]]],
              start: list[tuple[str, list[list[Pt]]]], end: list[tuple[str, list[list[Pt]]]],
              want: float) -> tuple[float, list[tuple[str, float, float]]]:
    """(mm of copper at the narrowest place between two groups of pads, one
    point of it in each strip that is left). Looks no further than `want`:
    more than that reads as `want`.

    copper: {layer: outlines and holes}, all shapes of the net joined.
    joints: (x, y, drill, layers) of each via and plated hole.
    start, end: (layer, outlines) of each pad's copper.
    """
    small = min(min(x2 - x1, y2 - y1) for x1, y1, x2, y2 in (box_of(rings) for _ly, rings in start + end))
    # At most 0.15, half a thermal spoke: a wider grid takes thin strips for wide ones.
    step = max(0.05, min(0.15, want / 12, small / 1.5))
    unit = step * PER_SIDE
    grid = Grid(copper, step)
    # node -> [(another node, units that fit, sides that is long)]. A joint's
    # own nodes, one a layer, come after the grid's.
    links: dict[int, list[tuple[int, int, int]]] = {}
    where: dict[int, tuple[str, float, float]] = {}
    free = grid.size
    for x, y, drill, layers in joints:
        r = max(drill / 2, step)
        carries = max(1, round(math.pi * drill / unit))
        before = None
        for layer in layers:
            pts = grid.within(layer, lambda px, py: math.hypot(px - x, py - y) <= r,
                              (x - r, y - r, x + r, y + r))
            if not pts:
                continue
            me, free = free, free + 1
            where[me] = ("", x, y)
            links[me] = [(p, 1 << 30, math.ceil(r / step)) for p in pts]
            for p in pts:
                links.setdefault(p, []).append((me, 1 << 30, math.ceil(r / step)))
            if before is not None:
                links[me].append((before, carries, 1))
                links[before].append((me, carries, 1))
            before = me
    sources = {n for layer, rings in start for n in grid.within(layer, in_rings(rings), box_of(rings))}
    sinks = {n for layer, rings in end for n in grid.within(layer, in_rings(rings), box_of(rings))}
    if not sources or not sinks:
        raise ValueError("a pad is too small for the grid this measures with")
    near: dict[int, list[tuple[int, int, int]]] = {}
    ahead: dict[int, int] = {}
    flow: dict[tuple[int, int], int] = {}
    goals = [box_of(rings) for _layer, rings in end]

    def ways(n: int) -> list[tuple[int, int, int]]:
        if n not in near:
            near[n] = ([(m, 1, 1) for m in grid.sides(n)] if n < grid.size else []) + links.get(n, [])
        return near[n]

    def left(n: int) -> int:
        """The sides from here to the end if everything were copper."""
        if n not in ahead:
            _layer, x, y = where[n] if n >= grid.size else grid.at(n)
            best = math.inf
            for x1, y1, x2, y2 in goals:
                rows = max(y1 - y, 0.0, y - y2) / grid.row
                best = min(best, max(rows, max(x1 - x, 0.0, x - x2) / step + rows / 2))
            ahead[n] = int(best)
        return ahead[n]

    def levels() -> tuple[dict[int, int], bool]:
        """How far each point is from the start, by ways that still have room.
        Points nearer to the end go first (A*), and it stops at the end: on a
        whole plane only the part between the two is looked at. Without a way
        through it has been everywhere that can be reached."""
        dist = dict.fromkeys(sources, 0)
        waiting: dict[int, list[tuple[int, int]]] = {}
        for n in sources:
            waiting.setdefault(left(n), []).append((n, 0))
        found = False
        while waiting and not found:
            total = min(waiting)
            for n, d in waiting[total]:             # it grows while this runs
                if dist[n] != d:
                    continue
                found = found or n in sinks
                for m, room, long in ways(n):
                    if room > flow.get((n, m), 0) and d + long < dist.get(m, 1 << 30):
                        dist[m] = d + long
                        waiting.setdefault(d + long + left(m), []).append((m, d + long))
            del waiting[total]
        return dist, found

    need = math.ceil(want / unit)
    sent = 0
    while sent < need:
        dist, through = levels()
        if not through:
            break
        tried: dict[int, int] = {}
        for s in sources:
            path = [s]
            while path and sent < need:
                n = path[-1]
                if n in sinks:
                    for a, b in zip(path, path[1:]):
                        flow[a, b] = flow.get((a, b), 0) + 1
                        flow[b, a] = -flow[a, b]
                    sent += 1
                    path = [s]
                    continue
                k = tried.get(n, 0)
                options = ways(n)
                while k < len(options) and not (
                        dist.get(options[k][0]) == dist[n] + options[k][2]
                        and options[k][1] > flow.get((n, options[k][0]), 0)):
                    k += 1
                tried[n] = k
                if k < len(options):
                    path.append(options[k][0])
                else:
                    path.pop()
                    if path:
                        tried[path[-1]] += 1
    if sent >= need:
        return want, []
    # What could be reached ends at the narrowest place. A strip is as much as
    # one step wider than the points on it: half a step each, on the average.
    strips = _strips({where[n] if n >= grid.size else grid.at(n)
                      for n in dist for m, _room, _long in ways(n) if m not in dist}, 1.8 * step)
    wide = sent * unit + sum(step / 2 for s in strips if s[0][0]) if sent else 0.0
    return min(want, wide), [s[len(s) // 2] for s in strips]


def _strips(points: set[tuple[str, float, float]], reach: float) -> list[list[tuple[str, float, float]]]:
    """These points in groups, each point near another one of its group."""
    out, rest = [], sorted(points)
    while rest:
        group = [rest.pop()]
        for p in group:
            near = [q for q in rest if q[0] == p[0] and math.hypot(q[1] - p[1], q[2] - p[2]) <= reach]
            group += near
            rest = [q for q in rest if q not in near]
        out.append(sorted(group))
    return sorted(out)


# --------------------------------------------------------------------------
# off the board
# --------------------------------------------------------------------------


def copper_of(b, net: str) -> tuple[dict, list, dict]:
    """({layer: outlines}, joints, {(ref, pad): [(layer, outlines)]}) of a net."""
    import pcbnew
    err = pcbnew.FromMM(0.002)
    mm = pcbnew.ToMM
    frame = _lib.board_frame(b)
    code = b.FindNet(net).GetNetCode()

    def outlines(poly) -> list[list[Pt]]:
        rings = []
        for i in range(poly.OutlineCount()):
            for ring in (poly.Outline(i), *(poly.Hole(i, h) for h in range(poly.HoleCount(i)))):
                rings.append([(mm(ring.CPoint(k).x) - frame[0], frame[1] - mm(ring.CPoint(k).y))
                              for k in range(ring.PointCount())])
        return rings

    pads = [(fp.GetReference(), p) for fp in b.GetFootprints() for p in fp.Pads()
            if p.GetNetCode() == code]
    tracks = [t for t in b.GetTracks() if t.GetNetCode() == code]
    layers = list(b.GetEnabledLayers().CuStack())
    copper: dict[str, list] = {}
    own: dict[tuple[str, str], list] = {}
    for ly in layers:
        name = b.GetLayerName(ly)
        joined = pcbnew.SHAPE_POLY_SET()
        for item in tracks:
            if item.IsOnLayer(ly):
                item.TransformShapeToPolygon(joined, ly, 0, err, pcbnew.ERROR_INSIDE)
        for ref, p in pads:
            if p.IsOnLayer(ly):
                one = pcbnew.SHAPE_POLY_SET()
                p.TransformShapeToPolygon(one, ly, 0, err, pcbnew.ERROR_INSIDE)
                own.setdefault((ref, p.GetNumber()), []).append((name, outlines(one)))
                joined.Append(one)
        for z in b.Zones():
            if not z.GetIsRuleArea() and z.GetNetCode() == code and z.IsOnLayer(ly):
                joined.Append(z.GetFilledPolysList(ly))
        joined.Simplify()
        copper[name] = outlines(joined)
    joints = []
    for item in [t for t in tracks if t.Type() == pcbnew.PCB_VIA_T] + [
            p for _ref, p in pads if p.GetAttribute() == pcbnew.PAD_ATTRIB_PTH]:
        c = item.GetPosition()
        via = item.Type() == pcbnew.PCB_VIA_T
        drill = mm(item.GetDrillValue()) if via else mm(min(item.GetDrillSize().x, item.GetDrillSize().y))
        joints.append((mm(c.x) - frame[0], frame[1] - mm(c.y), drill,
                       [b.GetLayerName(ly) for ly in layers if item.IsOnLayer(ly)]))
    return copper, joints, own


def measure(board_path: str | Path, paths: list[dict]) -> list[dict]:
    """Each [[nets.power.path]] with what was found: {net, from, to, want, width, at, fault}."""
    import pcbnew
    b = pcbnew.LoadBoard(str(board_path))
    if b is None:
        _lib.fail(f"pcbnew could not load {board_path}")
    out = []
    for e in paths:
        row = {"net": str(e["net"]), "from": list(e["from"]), "to": list(e["to"]),
               "want": float(e["min_width_mm"]), "width": 0.0, "at": [], "fault": ""}
        out.append(row)
        if b.FindNet(row["net"]) is None:
            row["fault"] = f"the board has no net {row['net']}"
            continue
        copper, joints, own = copper_of(b, row["net"])
        ends = []
        for key in ("from", "to"):
            mine = [shape for (ref, pad), shapes in own.items()
                    if _rules.pad_matches(ref, pad, row[key]) for shape in shapes]
            if not mine:
                row["fault"] = f"no pad of {', '.join(row[key])} is on {row['net']}"
            ends.append(mine)
        if not row["fault"]:
            try:
                row["width"], row["at"] = narrowest(copper, joints, *ends, row["want"])
            except ValueError as exc:
                row["fault"] = str(exc)
    return out


def places(at: list[tuple[str, float, float]]) -> str:
    return ", ".join(f"({x:.1f}, {y:.1f}) {f'on {layer}' if layer else 'in the hole'}"
                     for layer, x, y in at[:4]) + (f" and {len(at) - 4} more" if len(at) > 4 else "")


def main() -> int:
    args = _lib.pass_parser(NAME).parse_args()
    board = Path(args.board)
    if not board.exists():
        _lib.fail(f"{board} not found")
    cfg = _lib.load_config(args.config)
    paths = _schema.table(cfg, "nets.power").get("path") or []
    if not paths:
        log("  SKIP  power paths: no [[nets.power.path]], so how much copper there is between a "
            "supply and what it feeds was not measured")
        _lib.emit(NAME, board=str(board), ok=True, failures=[], paths=[])
        return 0
    fails = []
    found = measure(board, paths)
    for r in found:
        what = f"{r['net']} from {', '.join(r['from'])} to {', '.join(r['to'])}"
        if r["fault"]:
            fails.append(f"{what}: {r['fault']}")
        elif r["width"] < ENOUGH * r["want"]:
            fails.append(f"{what}: {r['width']:.1f} mm of copper at the narrowest place, "
                         f"{places(r['at'])}, and {r['want']:g} was asked for" if r["width"] else
                         f"{what}: no copper joins them")
        else:
            log(f"  PASS  power paths: {what} has {r['want']:g} mm of copper or more all the way")
    for f in fails:
        log(f"  FAIL  power paths: {f}")
    _lib.emit(NAME, board=str(board), ok=not fails, failures=fails, paths=found)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
