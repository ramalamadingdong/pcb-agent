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
through. That finds the place. How wide it is, is measured there on the copper
itself, from edge to edge.

A grid is a little wider in some directions than in others. So where two places
are narrow, the wider of them may be taken, by up to a seventh. And it can miss a
way thinner than its step: where there is not enough, and such ways may be the
reason, it looks once more with a finer grid.

Most of a plane is wider than what was asked for, all around, and nothing can
be stuck there. Such copper is taken for one room with doors, and only what is
narrower is walked through: else a plane of a large board is millions of points.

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

import functools
import itertools
import math
import sys
from bisect import bisect_right
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _lib  # noqa: E402
import _rules  # noqa: E402
import _schema  # noqa: E402

NAME = "power_paths"
ENOUGH = 0.95               # of the width asked for: what this measures is that good
# Millimetres of copper that one side of the grid's triangles stands for, as a
# part of its length. It is the first or the last of these with the direction.
PER_SIDE = (math.sqrt(3) / 4, 1 / 2.155, 1 / 2)
FINE_MM = 0.05              # the grid's step, and how often a longer side is looked at: it jumps no gap
COARSE_MM = 0.15            # half a thermal spoke: a wider grid takes thin strips for wide ones
MANY = 150_000              # the most points for a second, closer look
TOO_MANY = 3_000_000        # minutes, and most of a gigabyte

Pt = tuple[float, float]
Span = tuple[float, float]
Box = tuple[float, float, float, float]


def log(*a) -> None:
    print(*a, file=sys.stderr)


class Grid:
    """The points of a triangular grid that lie on copper, and their sides."""

    def __init__(self, copper: dict[str, list[list[Pt]]], step: float):
        self.layers = [ly for ly, rings in copper.items() if rings]
        pts = [p for ly in self.layers for ring in copper[ly] for p in ring]
        self.x0, self.y0 = min(p[0] for p in pts), min(p[1] for p in pts)
        self.step, self.row = step, step * math.sqrt(3) / 2
        self.parts = max(1, math.ceil(step / FINE_MM - 1e-6))
        self.cols = int((max(p[0] for p in pts) - self.x0) / step) + 3
        self.rows = int((max(p[1] for p in pts) - self.y0) / self.row) + 2
        self.lines = [self._scan(copper[ly]) for ly in self.layers]
        self.size = len(self.layers) * self.rows * self.cols
        self.known = bytearray(self.size)       # a bit for each side of a point that is on copper
        self.done = bytearray(len(self.layers) * self.rows)     # 1: the sides within this row are known, 2: and those down
        # What to add to a point's number for each of its sides, by the row it is in.
        turns = [[-1, 1, *(down * self.cols + d for down in (-1, 1) for d in (odd - 1, odd))] for odd in (0, 1)]
        self.reach = [[tuple(t for i, t in enumerate(of) if bits >> i & 1) for bits in range(64)] for of in turns]

    def _scan(self, rings: list[list[Pt]]) -> list[list[float]]:
        """Where each line of the grid, and parts - 1 more between two of them,
        enters and leaves the copper."""
        h = self.row / self.parts
        first = self.y0 + self.row / 2
        lines: list[list[float]] = [[] for _ in range(self.rows * self.parts)]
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

    def within(self, layer: str, inside, box: Box) -> list[int]:
        """The grid's points on this layer's copper for which inside(x, y) holds."""
        if layer not in self.layers:
            return []
        k = self.layers.index(layer)
        out = []
        for r in range(max(0, int((box[1] - self.y0) / self.row) - 1),
                       min(self.rows, int((box[3] - self.y0) / self.row) + 2)):
            line, y = self.lines[k][r * self.parts], self.y0 + (r + 0.5) * self.row
            for c in range(max(0, int((box[0] - self.x0) / self.step) - 1),
                           min(self.cols, int((box[2] - self.x0) / self.step) + 2)):
                x = self.x0 + (c + r % 2 / 2) * self.step
                if bisect_right(line, x) % 2 and inside(x, y):
                    out.append((k * self.rows + r) * self.cols + c)
        return out

    def sides(self, node: int) -> tuple[int, ...]:
        """The way to each neighbour that can be reached without leaving the
        copper: what to add to the number of this point."""
        row = node // self.cols
        if self.done[row] != 3:
            if row % self.rows:
                self._down(row - 1)
            self._down(row)
            self._across(row)
        return self.reach[row % self.rows % 2][self.known[node]]

    def _columns(self, row: int, way: int = 0, part: int = 0) -> list[tuple[int, int]]:
        """From where to where the points of this row are on copper; or the places
        that lie `part` parts of a row further down on the side that starts there
        and goes down to the left (`way` -1) or to the right (1)."""
        layer, r = divmod(row, self.rows)

        def x(c: int) -> float:
            return self.x0 + (c + r % 2 / 2) * self.step + way * self.step / 2 * part / self.parts

        def first(edge: float) -> int:
            """The first column that is not left of it, to the last bit of a number."""
            c = int((edge - x(0)) / self.step)
            while x(c) >= edge:
                c -= 1
            while x(c) < edge:
                c += 1
            return c
        line = self.lines[layer][r * self.parts + part]
        return [(max(0, first(a)), min(self.cols, first(b)) - 1) for a, b in zip(line[::2], line[1::2])]

    def _set(self, row: int, c0: int, c1: int, bit: int) -> None:
        if c0 <= c1:
            at = slice(row * self.cols + c0, row * self.cols + c1 + 1)
            self.known[at] = self.known[at].translate(_WITH[bit])

    def _across(self, row: int) -> None:
        """The sides from left to right in this row."""
        if not self.done[row] & 1:
            self.done[row] |= 1
            for c0, c1 in self._columns(row):
                self._set(row, c0, c1 - 1, 1)
                self._set(row, c0 + 1, c1, 0)

    def _down(self, row: int) -> None:
        """The sides between this row and the next. Each is looked at once, for
        both its ends: a point can lie on the edge of the copper, and the two
        must not come to different answers."""
        if self.done[row] & 2:
            return
        self.done[row] |= 2
        if (row + 1) % self.rows == 0:
            return
        odd = row % self.rows % 2
        below = self._columns(row + 1)
        for i, way in enumerate((-1, 1)):
            to = i - 1 + odd                # from a point's column to that of the one below it on this side
            spans = _meet_columns(self._columns(row), [(max(0, a - to), b - to) for a, b in below])
            for part in range(1, self.parts):
                spans = _meet_columns(spans, self._columns(row, way, part))
            for c0, c1 in spans:
                self._set(row, c0, c1, 4 + i)
                self._set(row + 1, c0 + to, c1 + to, 3 - i)


# What a byte is with one of its bits set.
_WITH = [bytes(n | 1 << bit for n in range(256)) for bit in range(6)]


def _meet_columns(a: list[tuple[int, int]], b: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """What two lists of columns, each from and to, have in common."""
    out, i, j = [], 0, 0
    while i < len(a) and j < len(b):
        low, high = max(a[i][0], b[j][0]), min(a[i][1], b[j][1])
        if low <= high:
            out.append((low, high))
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return out


class Rooms:
    """The copper of a grid that has `want` of copper around it on every side.

    A cut through such a place is longer than `want`, so it is not the
    narrowest one: whatever gets in at one end of a room gets out at another.
    Not so next to the pads that are measured between. A cut may go around a pad.

    The copper is looked at in blocks of a few rows, as spans from left to
    right. What is in no room is in parts. A part with one door, and with no
    pad and no hole in it, leads nowhere, and that is most of them: the copper
    around each hole in a plane.
    """

    def __init__(self, grid: Grid, want: float, pads: list[tuple[str, Box]], holes: list[tuple[str, Box]]):
        self.grid = grid
        # A step more than half: from a point in a room every side is on copper.
        half = want / 2 + grid.step
        self.tall = tall = max(1, int(want / 8 / grid.row))
        self.blocks = -(-grid.rows // tall)
        around = math.ceil(half / (tall * grid.row))
        self.wide: list[list[tuple[float, float, int]]] = []    # by layer and block: from, to, which room
        self.thin: list[list[tuple[float, float, int]]] = []    # ...and which part
        self.same: list[int] = []                               # of the rooms' and parts' numbers, one tree each
        for k, layer in enumerate(grid.layers):
            solid, some = [], []
            for i in range(self.blocks):
                lines = [list(zip(ln[::2], ln[1::2])) for ln in
                         grid.lines[k][i * tall * grid.parts:(i + 1) * tall * grid.parts + 1]]
                solid.append(functools.reduce(_meet, lines))
                some.append(_joined([span for spans in lines for span in spans], grid.step))
            for i in range(self.blocks):
                spans: list[Span] = []
                if around <= i < self.blocks - around:
                    spans = [(a + half, b - half) for a, b in
                             functools.reduce(_meet, solid[i - around:i + around + 1]) if b - a > 2 * half]
                y0, y1 = grid.y0 + (i * tall + 0.5) * grid.row, grid.y0 + ((i + 1) * tall - 0.5) * grid.row
                for name, (x1, py1, x2, py2) in pads if spans else ():
                    if name == layer and py1 - half <= y1 and py2 + half >= y0:
                        spans = _without(spans, [(x1 - half, x2 + half)])
                self.wide.append([(a, b, self._new()) for a, b in spans])
                self.thin.append([(a, b, self._new()) for a, b in _without(some[i], spans)])
        doors: dict[int, set[int]] = {}
        for i, (wide, thin) in enumerate(zip(self.wide, self.thin)):
            pairs = [_over(thin, wide, grid.step)]
            if (i + 1) % self.blocks:
                for a, b in itertools.chain(_over(wide, self.wide[i + 1]), _over(thin, self.thin[i + 1], grid.step)):
                    self.same[self.of(a)] = self.of(b)
                pairs += [_over(thin, self.wide[i + 1], grid.step), _over(self.thin[i + 1], wide, grid.step)]
            for part, room in itertools.chain(*pairs):
                doors.setdefault(part, set()).add(room)
        rooms: dict[int, set[int]] = {}
        for part, to in doors.items():
            rooms.setdefault(self.of(part), set()).update(self.of(r) for r in to)
        self.used = {part for part, to in rooms.items() if len(to) > 1}
        for layer, box in pads + holes:
            for i in self._rows(layer, box):
                self.used |= {self.of(n) for a, b, n in self.thin[i]
                              if a <= box[2] + grid.step and b >= box[0] - grid.step}
        self.points = int(sum(b - a for spans in self.thin for a, b, n in spans if self.of(n) in self.used)
                          * tall / grid.step)

    def _rows(self, layer: str, box: Box) -> range:
        """The blocks of this layer that a box is in."""
        grid = self.grid
        if layer not in grid.layers:
            return range(0)
        k, high = grid.layers.index(layer) * self.blocks, self.tall * grid.row
        return range(k + max(0, int((box[1] - grid.y0) / high - 0.5)),
                     k + min(self.blocks, int((box[3] - grid.y0) / high + 0.5) + 1))

    def _new(self) -> int:
        self.same.append(len(self.same))
        return len(self.same) - 1

    def of(self, n: int) -> int:
        while self.same[n] != n:
            self.same[n] = self.same[self.same[n]]
            n = self.same[n]
        return n

    def room(self, node: int) -> int | None:
        """The room that a point of the grid is in."""
        grid = self.grid
        k, rest = divmod(node, grid.rows * grid.cols)
        r, c = divmod(rest, grid.cols)
        spans = self.wide[k * self.blocks + r // self.tall]
        if not spans:
            return None
        x = grid.x0 + (c + r % 2 / 2) * grid.step
        i = bisect_right(spans, (x, math.inf, 0)) - 1
        return self.of(spans[i][2]) if i >= 0 and x <= spans[i][1] else None

    def doors(self) -> dict[int, dict[int, int]]:
        """{room: {point beside it: by how many sides}}, for the parts in use."""
        grid, tall = self.grid, self.tall
        out: dict[int, dict[int, int]] = {}
        for i, thin in enumerate(self.thin):
            k, block = divmod(i, self.blocks)
            spans = [(a, b) for a, b, n in thin if self.of(n) in self.used]
            if not spans:
                continue
            for r in range(block * tall, min((block + 1) * tall, grid.rows)):
                beside = [self.wide[i]]
                if r == block * tall and block:
                    beside.append(self.wide[i - 1])
                if r == (block + 1) * tall - 1 and block + 1 < self.blocks:
                    beside.append(self.wide[i + 1])
                base, left = (k * grid.rows + r) * grid.cols, grid.x0 + r % 2 / 2 * grid.step
                near = set()
                for a, b in spans:
                    for wide in beside:
                        j = max(0, bisect_right(wide, (a, 0.0, 0)) - 1)
                        while j < len(wide) and wide[j][0] <= b + grid.step:
                            lo, hi = max(a, wide[j][0] - grid.step), min(b, wide[j][1] + grid.step)
                            near.update(range(max(0, math.ceil((lo - left) / grid.step)),
                                              min(grid.cols - 1, int((hi - left) / grid.step)) + 1))
                            j += 1
                for c in near:
                    n = base + c
                    if self.room(n) is not None:
                        continue
                    for turn in grid.sides(n):
                        room = self.room(n + turn)
                        if room is not None:
                            at = out.setdefault(room, {})
                            at[n] = at.get(n, 0) + 1
        return out


def _meet(a: list[Span], b: list[Span]) -> list[Span]:
    """What two lists of spans have in common."""
    out, i, j = [], 0, 0
    while i < len(a) and j < len(b):
        low, high = max(a[i][0], b[j][0]), min(a[i][1], b[j][1])
        if low < high:
            out.append((low, high))
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return out


def _joined(spans: list[Span], slack: float) -> list[Span]:
    """All of them as one list, those with no more than `slack` between as one."""
    out: list[Span] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1] + slack:
            out[-1] = (out[-1][0], max(b, out[-1][1]))
        else:
            out.append((a, b))
    return out


def _without(spans: list[Span], holes: list[Span]) -> list[Span]:
    for x1, x2 in holes:
        spans = [s for a, b in spans for s in ((a, min(b, x1)), (max(a, x2), b)) if s[0] < s[1]]
    return spans


def _over(a: list[tuple[float, float, int]], b: list[tuple[float, float, int]], slack: float = 0.0):
    """The numbers of each two spans, one of each list, that lie over each
    other, or beside each other with no more than `slack` between."""
    start = 0
    for low, high, n in a:
        while start < len(b) and b[start][1] < low - slack:
            start += 1
        j = start
        while j < len(b) and b[j][0] <= high + slack:
            yield n, b[j][2]
            j += 1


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
    step = max(FINE_MM, min(COARSE_MM, want / 12, small / 1.5))
    wide, at, points = _on_grid(copper, joints, start, end, want, step)
    # A thin way reads too narrow, by less than a step, and many of them side by
    # side by as many steps, or it is not seen at all. Where that decides, or is
    # much of what was read, look closer.
    closer = max(FINE_MM, step * math.sqrt(points / MANY))
    more = 0.8 * step * sum(1 for layer, _x, _y in at if layer)
    if closer < 0.8 * step and wide < ENOUGH * want and (
            not wide or wide + more >= ENOUGH * want or more > wide / 5):
        wide, at, _points = _on_grid(copper, joints, start, end, want, closer)
    return wide, at


def _on_grid(copper, joints, start, end, want: float, step: float
             ) -> tuple[float, list[tuple[str, float, float]], int]:
    """What narrowest() gives, on a grid of this step, and how many points of it
    are in no room."""
    grid = Grid(copper, step)
    rooms = Rooms(grid, want, [(ly, box_of(rings)) for ly, rings in start + end],
                  [(ly, (x - r, y - r, x + r, y + r)) for x, y, drill, layers in joints
                   for r in [max(drill / 2, step)] for ly in layers])
    if rooms.points > TOO_MANY:
        raise ValueError(f"{rooms.points / 1e6:.0f} million points of copper that is narrower than what is asked "
                         f"for are more than this can walk through. Name pads that are nearer to each other, "
                         f"or ask for less")
    least, unit, most = (step * p for p in PER_SIDE)
    # node -> [(another node, units that fit, sides that is long)]. After the
    # grid's own nodes come the rooms, and then the joints, one node a layer.
    links: dict[int, list[tuple[int, int, int]]] = {}
    beside: set[int] = set()                # the points at the rooms' doors
    for room, points in rooms.doors().items():
        for p, sides in points.items():
            links.setdefault(grid.size + room, []).append((p, sides, 1))
            links.setdefault(p, []).append((grid.size + room, sides, 1))
        beside.update(points)
    where: dict[int, tuple[str, float, float]] = {}
    round_: dict[int, float] = {}           # a joint's node: the way round its barrel
    free = grid.size + len(rooms.same)

    def node(p: int) -> int:
        """The room that this point is in, or the point."""
        room = rooms.room(p)
        return p if room is None else grid.size + room

    for x, y, drill, layers in joints:
        r = max(drill / 2, step)
        carries = max(1, round(math.pi * drill / unit))
        before = None
        for layer in layers:
            pts = sorted({node(p) for p in grid.within(layer, lambda px, py: math.hypot(px - x, py - y) <= r,
                                                       (x - r, y - r, x + r, y + r))})
            if not pts:
                continue
            me, free = free, free + 1
            where[me], round_[me] = ("", x, y), math.pi * drill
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
    flow: dict[int, dict[int, int]] = {}

    def ways(n: int) -> list[tuple[int, int, int]]:
        if n >= grid.size:
            return links.get(n, [])
        if n in links:
            return [(n + t, 1, 1) for t in grid.sides(n)
                    if n not in beside or rooms.room(n + t) is None] + links[n]
        return [(n + t, 1, 1) for t in grid.sides(n)]

    # How far each point is from the end. A joint is as long as it is wide.
    ahead = dict.fromkeys(sinks, 0)
    waiting = {0: list(sinks)}
    while waiting:
        d = min(waiting)
        for n in waiting.pop(d):
            if ahead[n] == d:                       # else there was a shorter way to it
                for m, _room, long in ways(n):
                    if d + long < ahead.get(m, 1 << 30):
                        ahead[m] = d + long
                        waiting.setdefault(d + long, []).append(m)
    sources &= ahead.keys()
    if not sources:
        return 0.0, [], rooms.points

    need = math.ceil(want / least) + 1      # so many get through no place that is narrower than `want`
    sent = 0

    def send() -> set[int]:
        """Send what gets through, one unit after the other, each towards the end
        as long as there is room and round the others where there is not. What it
        returns are the points from which there was no way on: with nothing sent,
        that is all that can be reached at all."""
        nonlocal sent
        seen: set[int] = set()              # on the way that is looked for, or no way on from there
        rest: dict[int, list[tuple[int, int, int]]] = {}    # what was not tried yet from a point, the best last
        for s in sorted(sources, key=lambda n: ahead[n]):
            if s in seen:
                continue
            seen.add(s)
            path = [s]
            while path and sent < need:
                n = path[-1]
                if n in sinks:
                    for a, b in zip(path, path[1:]):
                        on, back = flow.setdefault(a, {}), flow.setdefault(b, {})
                        on[b] = on.get(b, 0) + 1
                        back[a] = -on[b]
                    sent += 1
                    seen.difference_update(path[1:])
                    path = path[:1]
                    continue
                if n not in rest:
                    rest[n] = sorted(((ahead[m], m, room) for m, room, _long in ways(n)), reverse=True)
                left, had = rest[n], flow.get(n)
                while left and (left[-1][1] in seen or had is not None and left[-1][2] <= had.get(left[-1][1], 0)):
                    left.pop()
                if left:
                    seen.add(left[-1][1])
                    path.append(left[-1][1])
                else:
                    del rest[n]
                    path.pop()
        return seen

    while sent < need:
        had = sent
        stuck = send()
        if sent == had:
            break
    if sent >= need:
        return want, [], rooms.points
    if not sent:
        return 0.0, [], rooms.points
    # What could be reached ends at the narrowest place: {where: by how many sides}.
    # A room has no place of its own, the point at its door has.
    ends: dict[tuple[str, float, float], int] = {}
    wide = 0.0
    for n in stuck:
        for m, sides, _long in ways(n):
            if m in stuck:
                continue
            if n in round_ or m in round_:
                wide += round_[n if n in round_ else m]
                ends[where[n if n in round_ else m]] = 0
                continue
            (layer, x1, y1), (_ly, x2, y2) = (grid.at(m if p >= grid.size else p) for p, m in ((n, m), (m, n)))
            at = layer, (x1 + x2) / 2, (y1 + y2) / 2
            ends[at] = ends.get(at, 0) + sides
    middles = []
    for strip in _strips(set(ends), 1.8 * step):
        first = max(strip, key=lambda p: math.dist(p[1:], strip[0][1:]))
        last = max(strip, key=lambda p: math.dist(p[1:], first[1:]))
        middles.append(min(strip, key=lambda p: max(math.dist(p[1:], first[1:]), math.dist(p[1:], last[1:]))))
        crossed = sum(ends[p] for p in strip)
        if crossed:
            # The grid is out by less than two sides at each end. What is no
            # straight line from edge to edge, all round a pad for one, is as
            # wide as the grid says: half a step more than its points.
            low, high = (crossed - 4) * least, (crossed + 4) * most
            across = [w for w in _across(copper[first[0]], first[1:], last[1:], step, high) if low <= w <= high]
            wide += min(across, default=crossed * unit + step / 2)
    return min(want, wide), middles, rooms.points


def _across(rings: list[list[Pt]], first: Pt, last: Pt, step: float, reach: float) -> list[float]:
    """How far it is over the copper from edge to edge, at a narrow place that the
    grid found between these two points of it, each less than a step or two from
    the edge there. Measured in two ways, for either can miss:

    - the shortest straight line through the middle. In a way that is as wide as
      it is long, and in one of a step or two, that is all there is to it;
    - the shortest line between the two edges, looked for from those two points
      on. The middle can lie beside it, in the wide copper where the way begins."""
    mx, my = (first[0] + last[0]) / 2, (first[1] + last[1]) / 2
    edges = [((ax - mx, ay - my), (bx - mx, by - my)) for ring in rings
             for (ax, ay), (bx, by) in zip(ring, ring[1:] + ring[:1])
             if min(ax, bx) - mx <= reach and max(ax, bx) - mx >= -reach
             and min(ay, by) - my <= reach and max(ay, by) - my >= -reach]

    def through(deg: float) -> float:
        c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
        ahead = back = math.inf
        for (ax, ay), (bx, by) in edges:
            p, q = ay * c - ax * s, by * c - bx * s         # how far each end is beside the line
            if (p > 0) != (q > 0):
                t = (ax * c + ay * s) + p / (p - q) * ((bx - ax) * c + (by - ay) * s)
                if t >= 0:
                    ahead = min(ahead, t)
                else:
                    back = min(back, -t)
        return ahead + back
    turn = 0.0
    for spread, by in ((90, 6), (6, 1), (1, 0.2)):
        turn = min((turn + k * by for k in range(-round(spread / by), round(spread / by) + 1)), key=through)

    def nearest(to: Pt, beside: Pt) -> Pt | None:
        """The point of an edge that is nearest to `to`, no further than two steps from `beside`."""
        found = None
        for (ax, ay), (bx, by) in edges:
            dx, dy = bx - ax, by - ay
            long = dx * dx + dy * dy
            if not long:
                continue
            # The part of this edge that is near enough, as from where to where along it.
            t0 = ((beside[0] - ax) * dx + (beside[1] - ay) * dy) / long
            off = math.hypot(ax + t0 * dx - beside[0], ay + t0 * dy - beside[1])
            if off >= 2 * step:
                continue
            half = math.sqrt((4 * step * step - off * off) / long)
            low, high = max(0.0, t0 - half), min(1.0, t0 + half)
            if low <= high:
                t = min(high, max(low, ((to[0] - ax) * dx + (to[1] - ay) * dy) / long))
                p = ax + t * dx, ay + t * dy
                if found is None or math.dist(p, to) < math.dist(found, to):
                    found = p
        return found
    ends = [(p[0] - mx, p[1] - my) for p in (first, last)]
    a, b = (nearest(p, p) for p in ends)
    between = math.inf
    if a and b and math.dist(*ends) > 2 * step:
        while math.dist(a, b) < between - 1e-6:
            between = math.dist(a, b)
            b = nearest(a, b)
            a = nearest(b, a)
    return [through(turn), between]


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
            ends.append([pin for pin in own if _rules.pad_matches(*pin, row[key])])
            if not ends[-1]:
                row["fault"] = f"no pad of {', '.join(row[key])} is on {row['net']}"
        both = [".".join(pin) for pin in ends[0] if pin in ends[1]]
        if both:
            row["fault"] = f"{', '.join(both[:4])} is in `from` and in `to`: nothing lies between a pad and itself"
        if not row["fault"]:
            try:
                row["width"], row["at"] = narrowest(
                    copper, joints, *([shape for pin in pins for shape in own[pin]] for pins in ends), row["want"])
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
            fails.append(f"{what}: {r['width']:.2f} mm of copper at the narrowest place, "
                         f"{places(r['at'])}, and {r['want']:g} was asked for" if r["width"] else
                         f"{what}: no copper joins them")
        elif r["width"] < r["want"]:
            log(f"  PASS  power paths: {what} has {r['width']:.2f} mm of copper at the narrowest place, "
                f"{places(r['at'])}. {r['want']:g} was asked for, and {ENOUGH:.0%} of it is taken for enough")
        else:
            log(f"  PASS  power paths: {what} has {r['want']:g} mm of copper or more all the way")
    for f in fails:
        log(f"  FAIL  power paths: {f}")
    _lib.emit(NAME, board=str(board), ok=not fails, failures=fails, paths=found)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
