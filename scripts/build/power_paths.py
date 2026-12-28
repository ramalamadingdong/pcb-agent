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
through. That finds a place. How wide it is, is measured there on the copper
itself, with a string that is pulled tight: from edge to edge, round the pads
and the vias that it must not slip over, or all round some in the middle of it.
Vias near each other share the copper around them, so four of them in a square
can carry less than four times one.

A grid counts copper too narrow, by up to a seventh with the direction it runs
in, and more where it is thin. So the first place that is found need not be the
narrowest. It is given the width that was measured, and more is sent, until so
much gets through that no narrower place can be left. A way thinner than the
grid's step can be missed: where there is not enough, and such ways may be the
reason, it looks once more with a finer grid.

Most of a plane is wider than what was asked for, all around, and nothing can
be stuck there. Such copper is taken for one room with doors, and only what is
narrower is walked through: else a plane of a large board is millions of points.
So is what lies around the pads, and around vias that take more, together, than
there is copper round them. Vias in copper that leads nowhere else, along the
edge of a plane, are left out at first: mostly there is enough without them.

It counts width, not amperes. An inner layer counts like an outer one, though
its copper is often half as thick: ask for twice the width there. A plated hole
counts as copper: its barrel carries about as much as what was drilled away.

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
from bisect import bisect_left, bisect_right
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
ROUNDS = 1000               # the most places that are measured in one look: far more than there ever were

Pt = tuple[float, float]
Span = tuple[float, float]
Box = tuple[float, float, float, float]
Edge = tuple[float, float, float, float]            # of the copper: from, to
Corner = tuple[float, float, int]                   # of a string: x, y, and on which side of it is what holds it there
FIXED = 2                   # no side: an end of a string, on an edge
SIDE = 64                   # units that a side of the grid lets through: so one can get a little more than another
TINY = 1e-9                 # mm2, of a triangle that is none
# The corners round a hole that a string is laid on: as long as the circle.
ROUND = [(1.00286 * math.cos(math.tau * k / 24), 1.00286 * math.sin(math.tau * k / 24)) for k in range(24)]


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
        # ...the same, one after the other round the point.
        self.round = [[of[i] for i in (1, 5, 4, 0, 2, 3)] for of in turns]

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
                for t in range(max(0, int((ay - first) / h)), len(lines)):
                    y = first + t * h
                    if y >= by:
                        break
                    if y >= ay:         # to the last bit as the edge before this one ends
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

    def third(self, a: int, b: int, way: int) -> int:
        """The point that makes a triangle with these two neighbours, to the left
        (1) or to the right (-1) of the way from a to b."""
        around = self.round[a // self.cols % self.rows % 2]
        return a + around[(around.index(b - a) + way) % 6]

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
                for a, b in itertools.chain(_over(wide, self.wide[i + 1], grid.step),
                                            _over(thin, self.thin[i + 1], grid.step)):
                    self.same[self.of(a)] = self.of(b)
                pairs += [_over(thin, self.wide[i + 1], grid.step), _over(self.thin[i + 1], wide, grid.step)]
            for part, room in itertools.chain(*pairs):
                doors.setdefault(part, set()).add(room)
        rooms: dict[int, set[int]] = {}
        for part, to in doors.items():
            rooms.setdefault(self.of(part), set()).update(self.of(r) for r in to)
        self.hangs = rooms                      # {part: the rooms it has a door to}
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

    def part(self, node: int) -> int | None:
        """The part that a point is in, or None where it is in a room."""
        grid = self.grid
        k, rest = divmod(node, grid.rows * grid.cols)
        r, c = divmod(rest, grid.cols)
        x = grid.x0 + (c + r % 2 / 2) * grid.step
        spans = self.thin[k * self.blocks + r // self.tall]
        i = bisect_right(spans, (x, math.inf, 0)) - 1
        return self.of(spans[i][2]) if i >= 0 and x <= spans[i][1] and self.room(node) is None else None

    def in_use(self, node: int) -> bool:
        """Whether a point is in a room, or in a part that is walked through."""
        return self.room(node) is not None or self.part(node) in self.used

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
                            near.update(range(max(0, math.ceil((lo - left) / grid.step - 1e-6)),
                                              min(grid.cols - 1, int((hi - left) / grid.step + 1e-6)) + 1))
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


def _over(a: list[tuple[float, float, int]], b: list[tuple[float, float, int]], slack: float):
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
    """(mm of copper at the narrowest place between two groups of pads, each part
    of that place: where it is in words, and x, y). Looks no further than `want`:
    more than that reads as `want`.

    copper: {layer: outlines and holes}, all shapes of the net joined.
    joints: (x, y, drill, layers) of each via and plated hole.
    start, end: (layer, outlines) of each pad's copper.
    """
    small = min(min(x2 - x1, y2 - y1) for x1, y1, x2, y2 in (box_of(rings) for _ly, rings in start + end))
    step = max(FINE_MM, min(COARSE_MM, want / 12, small / 1.5))
    crowds: list[tuple[str, Box]] = []
    wide, at, strips, points = _on_grid(copper, joints, start, end, want, step, crowds)
    # A way that is thinner than a step can be missed, and among many thin ones
    # as many. Where that decides, or is much of what was read, look closer.
    closer = max(FINE_MM, step * math.sqrt(points / MANY))
    more = 0.8 * step * strips
    if closer < 0.8 * step and wide < ENOUGH * want and (
            not wide or wide + more >= ENOUGH * want or more > wide / 5):
        wide, at, _strips, _points = _on_grid(copper, joints, start, end, want, closer, crowds)
    return wide, at


def _on_grid(copper, joints, start, end, want: float, step: float, crowds: list[tuple[str, Box]] | None = None
             ) -> tuple[float, list[tuple[str, float, float]], int, int]:
    """What narrowest() gives, on a grid of this step; how many parts of the
    place were measured on that grid; and how many points of it are in no room.
    `crowds` are the crowds of holes that are known: what is found is added."""
    crowds = [] if crowds is None else crowds
    grid = Grid(copper, step)
    outlines = {layer: Outlines(rings) for layer, rings in copper.items()}
    # Where enough gets through without the vias in copper that leads nowhere
    # else, as along the edge of a plane, it does with them.
    for every in (False, True):
        best, found = (want, [], 0), True
        while found:
            walk = Walk(grid, outlines, joints, start, end, want, crowds, every)
            best, found = walk.narrowest(best)
            crowds += found
        if not walk.more_ways:
            break
    return (*best, walk.rooms.points)


class Walk:
    """The most that gets from the one group of pads to the other, on a grid.

    The nodes are the grid's own points, then the rooms, and then the joints, one
    for each layer that a joint is on."""

    def __init__(self, grid: Grid, outlines: dict[str, Outlines], joints, start, end, want: float,
                 crowds: list[tuple[str, Box]], every: bool = True):
        self.grid, self.outlines, self.want, step = grid, outlines, want, grid.step
        self.least, self.unit, self.most = (step * p for p in PER_SIDE)
        self.pads, self.starts = start + end, len(start)
        self.apart = [(ly, box_of(rings)) for ly, rings in self.pads] + crowds
        self.rooms = rooms = Rooms(grid, want, self.apart, [
            (ly, (x - r, y - r, x + r, y + r)) for x, y, drill, layers in joints if every
            for r in [max(drill / 2, step)] for ly in layers])
        if rooms.points > TOO_MANY:
            raise ValueError(f"{rooms.points / 1e6:.0f} million points of copper that is narrower than what is asked "
                             f"for are more than this can walk through. Name pads that are nearer to each other, "
                             f"or ask for less")
        # node -> [(another node, units that fit, sides that is long)], and by how much a way was widened
        self.links: dict[int, list[tuple[int, int, int]]] = {}
        self.wider: dict[int, dict[int, int]] = {}
        self.beside: set[int] = set()           # the points at the rooms' doors
        for room, points in rooms.doors().items():
            for p, sides in points.items():
                self._link(grid.size + room, p, sides * SIDE, 1)
            self.beside.update(points)
        self.joints: dict[int, tuple[str, float, float, float]] = {}    # node -> layer, x, y, drill
        self.left_out: list[list[int]] = []     # the points of a hole that is not on all its layers here
        self.more_ways = False                  # whether these can make a difference
        free = grid.size + len(rooms.same)
        for x, y, drill, layers in joints:
            r = max(drill / 2, step)
            spots = [(layer, on) for layer in layers for on in [grid.within(
                layer, lambda px, py: math.hypot(px - x, py - y) <= r, (x - r, y - r, x + r, y + r))] if on]
            there = [spot for spot in spots if every or all(map(rooms.in_use, spot[1]))]
            for k, (layer, on) in enumerate(there):
                self.joints[free] = layer, x, y, drill
                for p in sorted({self._node(p) for p in on}):
                    self._link(free, p, 1 << 30, math.ceil(r / step))
                if k:
                    self._link(free - 1, free, self._carries(drill), 1)
                free += 1
            if len(there) < len(spots):
                self.left_out.append([p for _layer, on in spots for p in on])
        self.on = [set(grid.within(layer, in_rings(rings), box_of(rings))) for layer, rings in self.pads]
        self.sources, self.sinks = set().union(*self.on[:len(start)]), set().union(*self.on[len(start):])
        if not self.sources or not self.sinks:
            raise ValueError("a pad is too small for the grid this measures with")
        # A hole that a pad reaches takes from it straight, also where no point of the grid is in both.
        for (layer, rings), on in zip(self.pads, self.on):
            edges, inside = Outlines(rings).edges, in_rings(rings)
            for n, (ly, x, y, drill) in self.joints.items() if on else ():
                if ly == layer and (inside(x, y) or _nearest(edges, (x, y))[0] <= drill / 2):
                    self._link(n, min(on, key=lambda p: math.dist(grid.at(p)[1:], (x, y))), 1 << 30, 1)
        idle = self._idle()
        for n in {m for n in idle for m, _room, _long in self.links[n]}:
            self.links[n] = [way for way in self.links[n] if way[0] not in idle]
        for n in idle:
            del self.links[n], self.joints[n]
        self.flow: dict[int, dict[int, int]] = {}
        self.sent = 0
        self.stuck: set[int] | None = None      # all that can be reached, where no more gets through

    def _node(self, p: int) -> int:
        """The room that this point is in, or the point."""
        room = self.rooms.room(p) if p < self.grid.size else None
        return p if room is None else self.grid.size + room

    def _link(self, a: int, b: int, room: int, long: int) -> None:
        self.links.setdefault(a, []).append((b, room, long))
        self.links.setdefault(b, []).append((a, room, long))

    def _carries(self, drill: float) -> int:
        return max(1, round(math.pi * drill / self.unit * SIDE))

    def _idle(self) -> set[int]:
        """The holes that take nothing anywhere: from the rest of its layer such a
        one leads to nothing but copper that ends there, to no pad and by no other
        way back. It is copper like the rest."""
        # What touches what: the pads (0), the pieces of copper of each layer (less than 0), the holes.
        touch: dict[int, set[int]] = {0: set()}
        piece: dict[int, int] = {}
        for who in (0, *self.joints):
            for p in self.sources | self.sinks if not who else [m for m, _room, _long in self.links[who]]:
                if p not in self.joints and p not in piece:
                    piece[p] = new = -1 - len(touch)
                    todo = [p]
                    while todo:
                        for m, _room, _long in self.ways(todo.pop()):
                            if m not in piece and m not in self.joints:
                                piece[m] = new
                                todo.append(m)
                other = p if p in self.joints else piece[p]
                touch.setdefault(who, set()).add(other)
                touch.setdefault(other, set()).add(who)
        # Depth first from the pads: which of them hang on a single link.
        idle: set[int] = set()
        first, back = {0: 0}, {0: 0}            # when each was found, and the first that it leads back to
        path = [(0, 0, iter(touch[0]))]
        while path:
            n, before, rest = path[-1]
            m = next(rest, None)
            if m is None:
                path.pop()
                back[before] = min(back[before], back[n])
                if back[n] > first[before] and before < 0 < n:
                    idle.add(n)
            elif m not in first:
                first[m] = back[m] = len(first)
                path.append((m, n, iter(touch[m])))
            elif m != before:
                back[n] = min(back[n], first[m])
        return idle

    def ways(self, n: int) -> list[tuple[int, int, int]]:
        if n >= self.grid.size:
            out = self.links.get(n, [])
        elif n in self.links:
            out = [(n + t, SIDE, 1) for t in self.grid.sides(n)
                   if n not in self.beside or self.rooms.room(n + t) is None] + self.links[n]
        else:
            out = [(n + t, SIDE, 1) for t in self.grid.sides(n)]
        wider = self.wider.get(n)
        return [(m, room + wider.get(m, 0), long) for m, room, long in out] if wider else out

    def narrowest(self, best: tuple) -> tuple[tuple, list[tuple[str, Box]]]:
        """The narrowest place, if it is narrower than the `best` that is known:
        (mm of copper there, its parts, how many of these go from edge to edge).
        And the crowds of holes that have to be walked round to find it.

        Where it is stuck need not be the narrowest place: a grid counts thin ways
        too narrow. So that place is measured and gets the room that it really has,
        and more is sent, until so much gets through that no narrower one is left."""
        for _round in range(ROUNDS):
            goal = math.ceil(best[0] / self.least * SIDE) + SIDE        # so many get through no place that is narrower
            self.stuck = None
            while self.sent < goal and self.stuck is None:
                ahead = self._ahead()
                if self.sources & ahead.keys():
                    self._send(ahead, goal)
                else:
                    self.stuck = self._reached()
            found = self._crowds()
            if found or self.stuck is None:
                return best, found
            place, barrels, lines = self._place()
            if place[0] < best[0]:
                best, self.more_ways = place, self._leads_across()
            if self.more_ways or not barrels + lines:       # nothing joins them
                return best, []
            self._widen(barrels, lines)
        raise ValueError(f"after {ROUNDS} places it is not certain which is the narrowest, {best[0]:.2f} mm so far. "
                         f"Name pads that are nearer to each other")

    def _ahead(self) -> dict[int, int]:
        """How far each point is from the end, by the ways that have room left.
        A joint is as long as it is wide."""
        ahead = dict.fromkeys(self.sinks, 0)
        waiting = {0: list(self.sinks)}
        while waiting:
            d = min(waiting)
            for n in waiting.pop(d):
                if ahead[n] == d:                       # else there was a shorter way to it
                    had = self.flow.get(n)
                    for m, room, long in self.ways(n):
                        if d + long < ahead.get(m, 1 << 30) and (had is None or room > -had.get(m, 0)):
                            ahead[m] = d + long
                            waiting.setdefault(d + long, []).append(m)
        return ahead

    def _send(self, ahead: dict[int, int], goal: int) -> None:
        """Send what gets through, along one way after the other, each towards the
        end as long as there is room and round the others where there is not."""
        flow, sinks = self.flow, self.sinks
        seen: set[int] = set()              # on the way that is looked for, or no way on from there
        rest: dict[int, list[tuple[int, int, int]]] = {}    # what was not tried yet from a point, the best last
        for s in sorted(self.sources & ahead.keys(), key=lambda n: ahead[n]):
            if s in seen:
                continue
            seen.add(s)
            path = [s]
            while path and self.sent < goal:
                n = path[-1]
                if n in sinks:
                    room = [rest[a][-1][2] - flow.get(a, {}).get(b, 0) for a, b in zip(path, path[1:])]
                    much = min([goal - self.sent, *room])
                    for a, b in zip(path, path[1:]):
                        on, back = flow.setdefault(a, {}), flow.setdefault(b, {})
                        on[b] = on.get(b, 0) + much
                        back[a] = -on[b]
                    self.sent += much
                    on = room.index(much) + 1 if much in room else 1        # as far as it is not full
                    seen.difference_update(path[on:])
                    path = path[:on]
                    continue
                if n not in rest:
                    rest[n] = sorted(((ahead[m], m, room) for m, room, _long in self.ways(n) if m in ahead),
                                     reverse=True)
                left, had = rest[n], flow.get(n)
                while left and (left[-1][1] in seen or had is not None and left[-1][2] <= had.get(left[-1][1], 0)):
                    left.pop()
                if left:
                    seen.add(left[-1][1])
                    path.append(left[-1][1])
                else:
                    del rest[n]
                    path.pop()

    def _reached(self) -> set[int]:
        """What can be reached from the start by the ways that have room left."""
        seen, todo = set(self.sources), list(self.sources)
        while todo:
            n = todo.pop()
            had = self.flow.get(n, {})
            for m, room, _long in self.ways(n):
                if m not in seen and room > had.get(m, 0):
                    seen.add(m)
                    todo.append(m)
        return seen

    def _leads_across(self) -> bool:
        """Whether the holes that were left out can bring more from what was
        reached to what was not. If not, they need not be walked to."""
        rooms, stuck, size = self.rooms, self.stuck, self.grid.size
        group: dict[int, int] = {}              # the parts of copper that such holes join, one tree each

        def of(n: int) -> int:
            while group.setdefault(n, n) != n:
                n = group[n]
            return n
        sides: list[tuple[int, bool]] = []      # (part, whether something it leads to was reached)
        for i, points in enumerate(self.left_out):
            me = -1 - i
            for p in points:
                part = rooms.part(p)
                if part is None or part in rooms.used:
                    sides.append((me, self._node(p) in stuck))
                else:
                    if part not in group:
                        sides += [(part, size + room in stuck) for room in rooms.hangs.get(part, ())]
                    group[of(part)] = of(me)
        both = {(of(n), reached) for n, reached in sides}
        return any((n, not reached) in both for n, reached in both)

    def _crowds(self) -> list[tuple[str, Box]]:
        """Holes that take more from a layer than there is copper round them all.

        In a room each of them finds all it can carry. But the outline round a
        crowd of them is shorter than those of all its holes, and narrow in the
        same way as that of a pad: what is near it has to be walked through. No
        such outline is shorter than twice the way between the two that are
        furthest apart, and once round a hole."""
        out: list[tuple[str, Box]] = []
        by_layer: dict[str, list[tuple[float, float, float, float]]] = {}
        for me, (layer, x, y, drill) in self.joints.items():
            taken = abs(sum(f for m, f in self.flow.get(me, {}).items() if m not in self.joints))
            if taken:
                by_layer.setdefault(layer, []).append(
                    (x, y, drill, math.pi * drill * min(1.0, taken / self._carries(drill))))
        near = max(0.0, self.want / 2 - self.grid.step)     # so far around these it is walked through, and more
        for layer, holes in by_layer.items():
            for a, b in itertools.combinations(holes, 2):
                far = math.dist(a[:2], b[:2]) + 1e-9
                if 2 * far >= self.want:
                    continue
                crowd = [h for h in holes if math.dist(h[:2], a[:2]) <= far and math.dist(h[:2], b[:2]) <= far]
                least = 2 * far + math.pi * min(h[2] for h in crowd)
                if least >= min(self.want, sum(h[3] for h in crowd)):
                    continue
                box = box_of([[(x + s * drill / 2, y + s * drill / 2) for x, y, drill, _taken in crowd
                               for s in (-1, 1)]])
                if not any(ly == layer and x1 - near <= box[0] and y1 - near <= box[1]
                           and x2 + near >= box[2] and y2 + near >= box[3]
                           for ly, (x1, y1, x2, y2) in self.apart + out):
                    out.append((layer, box))
        return out

    def _place(self) -> tuple[tuple, list, list]:
        """The place where it is stuck: (mm of copper there, its parts, how many
        of these go from edge to edge). And the holes in it, as (their nodes on two
        layers, drill), and its lines, as (the sides of the grid that it crosses,
        how long it is, the holes that would do instead of it)."""
        grid, stuck, joints = self.grid, self.stuck, self.joints
        # What could be reached ends at the narrowest place.
        wide, parts, strips, lines = 0.0, [], 0, []
        barrels = [(n, m, joints[n][3]) for n in joints if n in stuck
                   for m, _room, _long in self.links[n] if m in joints and m not in stuck]
        for sides, closed in self._lines(self._cut()):
            layer = grid.at(sides[0][0])[0]
            string = self._string(layer, sides, closed)
            long = _long(string + string[:closed])
            if not closed:
                lines.append((sides, long, []))
                strips += 1
                wide += long
                parts.append((f"on {layer}", *_half_way(string)))
                continue
            # What it goes all round: a hole, a crowd of them, a pad.
            line = [((xa + xb) / 2, (ya + yb) / 2) for a, b in sides
                    for (_la, xa, ya), (_lb, xb, yb) in [(grid.at(a), grid.at(b))]]
            within = in_rings([line])
            here = sum(ax * by - bx * ay for (ax, ay), (bx, by) in zip(line, line[1:] + line[:1])) > 0
            holes = [n for n, (ly, x, y, _drill) in joints.items()
                     if ly == layer and (n in stuck) == here and within(x, y)]
            pads = [on for i, ((ly, _rings), on) in enumerate(zip(self.pads, self.on))
                    if on and ly == layer and (i < self.starts) == here and within(*grid.at(min(on))[1:])]
            # As good a place is where these barrels go on to the other layers.
            on = [(n, m, joints[n][3]) for n in holes for m, _room, _long in self.links[n]
                  if m in joints and (m in stuck) == here]
            if pads or sum(math.pi * drill for _n, _m, drill in on) > 1.01 * long:
                on = []
            lines.append((sides, long, on))
            if on:
                continue
            wide += long
            x1, y1, x2, y2 = box_of([string])
            what = " and ".join(word if n == 1 else f"{n} {word}s"
                                for n, word in ((len(pads), "pad"), (len(holes), "hole")) if n)
            parts.append((f"on {layer}, all round the {what or 'copper'} there", (x1 + x2) / 2, (y1 + y2) / 2))
        for n, _m, drill in barrels + [hole for _sides, _long, on in lines for hole in on]:
            _layer, x, y, _drill = joints[n]
            wide += math.pi * drill
            parts.append(("in the hole", x, y))
        return (min(self.want, wide), sorted(parts), strips), barrels, lines

    def _widen(self, barrels: list, lines: list) -> None:
        """Let as much through the place where it is stuck as it really has, and
        next to each of its lines too: else it is stuck again one step further
        along the same strip."""
        per_mm = SIDE / self.least
        share = SIDE / (len(lines) + len(barrels))          # the goal is so much more than what gets through
        for some, more in [(barrels, share), *((on, share / len(on)) for _sides, _long, on in lines if on)]:
            for n, m, drill in some:
                self._give([(n, m)], (math.pi * drill * per_mm + more) / self._carries(drill))
        for sides, long, _on in lines:
            for ahead in (True, False):
                if self._widen_on(sides, long, share, ahead, over=False):       # there was a hole in the way
                    self._widen_on(sides, long, share, ahead, over=True)

    def _widen_on(self, sides, long: float, share: float, ahead: bool, over: bool) -> bool:
        """Move a line of the cut on, away from what was reached (`ahead`) or back
        into it, and give each line that it comes to what that one has: as far as
        the grid counts less there than the first line has, and at least as far as
        a slanted way across the strip goes. Holes in the way hold it, or it is
        moved `over` them. Whether there were any."""
        grid, per_mm = self.grid, SIDE / self.least
        enough = long * per_mm + share
        near = math.ceil(0.3 * long / grid.row)
        strip = [(sides, long, enough / len(sides) / SIDE)]         # the lines, how long, and what each is to be given
        passed: set[int] = set()
        cut, all_, moved, holes = sides, long, 0, False
        while True:
            front, cut, met = self._next(cut, passed, ahead, over)
            holes = holes or met
            some = self._lines(cut)
            if (not cut or self._has(cut) >= enough and (moved >= near or abs(all_ - long) > 0.05 * long)
                    or any(self._goes_on(line) for line, closed in some if not closed)):    # it met another line
                break
            all_, moved = 0.0, moved + 1
            for line, closed in some:
                if closed and len(some) == 1 and not self.joints.keys() & passed:
                    long_ = long                # it goes round the same things
                else:
                    string = self._string(grid.at(line[0][0])[0], line, closed, passed)
                    long_ = _long(string + string[:closed])
                all_ += long_
                strip.append((line, long_, (long_ * per_mm + share / len(some)) / len(line) / SIDE))
            along = [(p, p + t) for p in front for t in grid.sides(p) if t > 0 and p + t in front]
            strip.append((along, *strip[-1][1:]))
        for k, (some, long_, _much) in enumerate(strip):
            self._give(some, max(much for _some, other, much in strip[max(0, k - 2 * near):k + 2 * near + 1]
                                 if abs(other - long_) <= 0.05 * long_))
        return holes

    def _has(self, sides) -> int:
        """How much these sides let through."""
        ways = {(self._node(a), self._node(b)) for a, b in sides}
        return len(sides) * SIDE + sum(self.wider.get(a, {}).get(b, 0) for a, b in ways)

    def _give(self, sides, much: float) -> None:
        """Let these ways let through so many times as much as at first."""
        for side in sides:
            a, b = map(self._node, side)
            room = next(r for m, r, _long in self.links[a] if m == b) if max(a, b) >= self.grid.size else SIDE
            more = math.ceil((much - 1) * room)
            if more > self.wider.get(a, {}).get(b, 0):
                self.wider.setdefault(a, {})[b] = more
                self.wider.setdefault(b, {})[a] = more

    def _was_reached(self, n: int, passed: set[int]) -> bool:
        """Whether a point or a hole is on the side of the start, seen from a line
        of the cut that was moved over what was `passed`."""
        return (self._node(n) in self.stuck) != (n in passed)

    def _next(self, cut, passed: set[int], ahead: bool, over: bool) -> tuple[set[int], set[tuple[int, int]], bool]:
        """The points behind these sides, away from what was reached (`ahead`) or
        back into it, and the line that is moved over them: it stays where a pad
        or a room begins, and a hole, if it is not to go `over` them. Nothing where
        it can move nowhere. And whether there was a hole."""
        stop, size, met = self.sinks if ahead else self.sources, self.grid.size, False
        front: set[int] = set()
        todo = [b if ahead else a for a, b in cut]
        while todo:
            p = todo.pop()
            if p in front or p in stop or self._node(p) >= size:
                continue
            holes = [n for n, _room, _long in self.links.get(p, ()) if n in self.joints]
            met = met or bool(holes)
            if over or not holes:
                front.add(p)
                for n in holes:                 # as a whole
                    if n not in passed:
                        passed.add(n)
                        todo += [m for m, _room, _long in self.links[n] if m < size]
        if not front:
            return front, set(), met
        passed |= front
        return front, {(a, b) for a, b in cut if (b if ahead else a) not in front} | {
            (p, p + t) if ahead else (p + t, p) for p in front for t in self.grid.sides(p)
            if self._was_reached(p + t, passed) != ahead}, met

    def _cut(self) -> set[tuple[int, int]]:
        """The sides of the grid from a point that was reached to one that was not."""
        grid, joints = self.grid, self.joints
        cut: set[tuple[int, int]] = set()
        for n in self.stuck:
            for m, _sides, _long in self.ways(n) if n not in joints else ():
                if m in self.stuck or m in joints:
                    continue
                if n < grid.size and m < grid.size:
                    cut.add((n, m))
                else:                       # a room has no place of its own, the point at its door has
                    point, room = min(n, m), max(n, m) - grid.size
                    into = [point + t for t in grid.sides(point) if self.rooms.room(point + t) == room]
                    cut.update((point, p) if point == n else (p, point) for p in into)
        return cut

    def _lines(self, cut: set[tuple[int, int]]) -> list[tuple[list[tuple[int, int]], bool]]:
        """The lines that a cut runs along: the sides of the grid that each of
        them crosses, one after the other, as (a point that was reached, one that
        was not), and whether it closes on itself. On its left is what was
        reached."""
        grid = self.grid

        def beyond(side: tuple[int, int], way: int) -> tuple[int, int] | None:
            t = grid.third(*side, way)
            return next((s for s in ((t, side[1]), (side[0], t)) if s in cut), None)
        out, seen = [], set()
        for side in sorted(cut):
            if side not in seen:
                first, before = side, beyond(side, -1)
                while before not in (None, side):
                    first, before = before, beyond(before, -1)
                line, after = [first], beyond(first, 1)
                while after not in (None, first):
                    line.append(after)
                    after = beyond(after, 1)
                seen.update(line)
                out.append((line, after == first))
        return out

    def _goes_on(self, line: list[tuple[int, int]]) -> bool:
        """Whether there is copper on where this line of the grid's sides ends."""
        ends = [(n, m, self.grid.third(n, m, way)) for (n, m), way in ((line[0], -1), (line[-1], 1))]
        return any(t - n in self.grid.sides(n) and t - m in self.grid.sides(m) for n, m, t in ends)

    @functools.cached_property
    def _solid(self) -> list[tuple[str, Box, int, dict[Pt, Pt], set[int]]]:
        """What a line must not be pulled over, the pads and the holes: the layer,
        the box round it, the node of a hole, for a pad 0 or -1 as it is at the
        start or the end, its corners, each with a point in there that is on the
        right side of the line for sure, and the grid's points in there."""
        grid, out = self.grid, []
        for i, ((layer, rings), on) in enumerate(zip(self.pads, self.on)):
            at = [grid.at(n)[1:] for n in on]
            if at:
                out.append((layer, box_of(rings), 0 if i < self.starts else -1,
                            {p: min(at, key=lambda q: math.dist(p, q)) for ring in rings for p in ring}, on))
        for n, (layer, x, y, drill) in self.joints.items():
            r = max(drill / 2, grid.step)
            corners = {(x + c * drill / 2, y + s * drill / 2): (x, y) for c, s in ROUND}
            out.append((layer, box_of([list(corners)]), n, corners,
                        set(grid.within(layer, lambda px, py: math.hypot(px - x, py - y) <= r,
                                        (x - r, y - r, x + r, y + r)))))
        return out

    def _string(self, layer: str, sides, closed: bool, passed: set[int] = frozenset()) -> list[Pt]:
        """The corners of a string that is laid along a line of the cut and pulled
        tight: what was reached and what was not stay on their sides of it, and
        its ends slide along the edges of the copper. All that gets through has
        to cross any such line, so it is no shorter than the narrowest place."""
        grid = self.grid
        where = [(grid.at(a)[1:], grid.at(b)[1:]) for a, b in sides]
        x1, y1, x2, y2 = box_of([list(pair) for pair in where])
        far = (len(sides) + 4) * self.most          # as long as that line is
        x1, y1, x2, y2 = box = x1 - far, y1 - far, x2 + far, y2 + far
        pins: dict[Corner, Pt] = {}
        held: dict[int, int] = {}
        for ly, (xa, ya, xb, yb), who, corners, on in self._solid:
            if ly == layer and xa <= x2 and xb >= x1 and ya <= y2 and yb >= y1:
                side = 1 if (self._was_reached(who, passed) if who > 0 else who == 0) else -1
                near = {(*p, side): at for p, at in corners.items() if x1 <= p[0] <= x2 and y1 <= p[1] <= y2}
                pins.update(near)
                held.update(dict.fromkeys(on, side) if near else {})
        path: list[Corner] = []
        for (a, b), ((xa, ya), (xb, yb)) in zip(sides, where):      # half way, or outside of what it goes round
            left, right = held.get(a) == 1, held.get(b) == -1
            t = 0.5 if left == right else 1.0 if left else 0.0
            path.append((xa + t * (xb - xa), ya + t * (yb - ya), 0))
        ends = []
        if not closed:
            edges = self.outlines[layer].within(box)
            (one, first), (other, last) = self._way_out(sides[0], -1, edges), self._way_out(sides[-1], 1, edges)
            path, ends = [(*one, FIXED), *path, (*other, FIXED)], [first, last]
        path = _round_pins(path, pins, closed)
        return [p[:2] for p in _tight(path, sorted(pins), self.outlines[layer], ends, 2 * grid.step)]

    def _way_out(self, side: tuple[int, int], way: int, edges: list[Edge]) -> tuple[Pt, Edge]:
        """Where a line runs out of copper, beyond the last side that it crosses:
        the point, and the edge that it is on."""
        grid = self.grid
        third = grid.third(*side, way)
        (xa, ya), (xb, yb) = (grid.at(n)[1:] for n in side)
        s = way * math.sqrt(3) / 2
        to = xa + (xb - xa) / 2 - s * (yb - ya), ya + (yb - ya) / 2 + s * (xb - xa)
        found = []
        for n, (x, y) in zip(side, ((xa, ya), (xb, yb))):
            if third - n not in grid.sides(n):
                dx, dy = to[0] - x, to[1] - y       # a hair longer: either end of it may lie on the edge
                x, y = x - dx / 1000, y - dy / 1000
                met = _meets((x, y), (to[0] + dx / 1000, to[1] + dy / 1000), edges)
                if met:
                    t, i = met[0]
                    at, edge = (x + t * 1.002 * dx, y + t * 1.002 * dy), edges[i]
                else:                               # it only touches a corner, or runs along the edge
                    _far, at, edge = _nearest(edges, ((x + to[0]) / 2, (y + to[1]) / 2))
                found.append((math.dist(at, ((xa + xb) / 2, (ya + yb) / 2)), at, edge))
        return min(found)[1:]


# --------------------------------------------------------------------------
# a string pulled tight
# --------------------------------------------------------------------------


class Outlines:
    """The edges of the copper of a layer, and which one comes after which."""

    def __init__(self, rings: list[list[Pt]]):
        edges = [(*a, *b) for ring in rings for a, b in zip(ring, ring[1:] + ring[:1]) if a != b]
        both = set(edges)               # there and back is a cut of no width, as KiCad draws its holes
        self.edges: list[Edge] = [e for e in edges if (*e[2:], *e[:2]) not in both]
        self.after = {e[:2]: e for e in self.edges}
        self.before = {e[2:]: e for e in self.edges}
        self.rows: dict[int, list[int]] = {}        # which edges are at this height, by the millimetre
        for i, e in enumerate(self.edges):
            for y in range(math.floor(min(e[1], e[3])), math.floor(max(e[1], e[3])) + 1):
                self.rows.setdefault(y, []).append(i)

    def within(self, box: Box) -> list[Edge]:
        """The edges that can reach into this box."""
        x1, y1, x2, y2 = box
        some = {i for y in range(math.floor(y1), math.floor(y2) + 1) for i in self.rows.get(y, ())}
        return [e for i in sorted(some) for e in [self.edges[i]] if min(e[0], e[2]) <= x2 and max(e[0], e[2]) >= x1
                and min(e[1], e[3]) <= y2 and max(e[1], e[3]) >= y1]

    def along(self, at: Pt, edge: Edge, to: Pt, reach: float, stops: set[Pt]) -> tuple[list[Pt], Edge]:
        """From a point on an edge to the one nearest to `to`, of those that are no
        further than `reach` along the outline and not beyond a stop: the points
        passed, from the first to that one, and the edge that it is on."""
        best = math.dist(at, to), [at], edge
        for back in (False, True):
            on, here, left, passed = edge, at, reach, [at]
            while on and left > 0:
                corner = on[:2] if back else on[2:]
                long = math.dist(here, corner)
                t = left / long if long > left else 1.0
                p = _foot(to, here, (here[0] + t * (corner[0] - here[0]), here[1] + t * (corner[1] - here[1])))
                best = min(best, (math.dist(p, to), [*passed, p], on))
                left, here = left - long, corner
                passed = [*passed, corner]
                on = None if corner in stops else (self.before if back else self.after).get(corner)
        return best[1:]


def _bend(a, b, c) -> float:
    """More than 0 where the way a, b, c turns left at b, less where it turns right."""
    return (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0])


def _pulled(path: list[Corner], pins: list[Corner], closed: bool) -> list[Corner]:
    """The shortest line that has the pins on the same sides as this one has.

    Each corner is let go that no pin holds: the line goes on straight there, or
    round the pins between."""
    path, xs = list(path), [p[0] for p in pins]
    i = kept = 0
    while kept < len(path) and len(path) > 2:
        i %= len(path)
        a, b, c = path[i - 1], path[i], path[(i + 1) % len(path)]
        bend = _bend(a, b, c)
        if b[2] == FIXED or abs(bend) > 1e-12 and b[2] * bend > 0:
            kept, i = kept + 1, i + 1
            continue
        way = 1 if bend > 0 else -1
        some = pins[bisect_left(xs, min(a[0], b[0], c[0]) - TINY):bisect_right(xs, max(a[0], b[0], c[0]) + TINY)]
        between = [q for q in some if q[2] == way and way * _bend(c, a, q) > TINY
                   and way * _bend(a, b, q) > -TINY and way * _bend(b, c, q) > -TINY]
        new, at = [], a
        while between:
            best = c
            for q in between:
                turn = way * _bend(at, best, q)
                if turn < -TINY or turn < TINY and math.dist(at[:2], q[:2]) > math.dist(at[:2], best[:2]):
                    best = q
            if best is c:
                break
            new.append(best)
            between.remove(best)
            at = best
        path[i:i + 1] = new
        i, kept = i - 1 if i else len(path) - 1, 0
    return path


def _round_pins(path: list[Corner], pins: dict[Corner, Pt], closed: bool) -> list[Corner]:
    """The same line, led round the pins that it leaves on the wrong side: the
    points of a grid can miss a corner of a pad, by less than a step. There the
    way to the pin, from inside of what it is a corner of, crosses the line."""
    legs = [(*p[:2], *q[:2]) for p, q in zip(path, path[1:] + path[:closed])]
    x1, y1, x2, y2 = box_of([[p[:2] for p in path]])
    more: dict[int, list] = {}
    for q, at in pins.items():
        if x1 <= max(at[0], q[0]) and min(at[0], q[0]) <= x2 and y1 <= max(at[1], q[1]) and min(at[1], q[1]) <= y2:
            crossed = _meets(at, q, legs)
            if len(crossed) % 2:
                i = crossed[-1][1]
                ax, ay, bx, by = legs[i]
                more.setdefault(i, []).append(((q[0] - ax) * (bx - ax) + (q[1] - ay) * (by - ay), q))
    return [p for i, corner in enumerate(path) for p in (corner, *(q for _t, q in sorted(more.get(i, ()))))]


def _tight(path: list[Corner], pins: list[Corner], outlines: Outlines, ends: list[Edge], reach: float) -> list[Corner]:
    """This line pulled tight between the pins. With no `ends` it is a loop, else
    these are the edges that it ends on, and as long as that makes it shorter each
    end slides along the outline, by up to `reach` at a time."""
    path, stops, shorter = _pulled(path, pins, not ends), {p[:2] for p in pins}, bool(ends)
    while shorter:
        shorter = False
        for first in (True, False):
            end, beside = (path[0], path[1]) if first else (path[-1], path[-2])
            way, edge = outlines.along(end[:2], ends[not first], beside[:2], reach, stops)
            new = [(*way[-1], FIXED), *((*p, 0) for p in way[-2::-1])]
            new = _pulled(new + path[1:] if first else path[:-1] + new[::-1], pins, False)
            if _long(new) < _long(path) - 1e-6:
                path, ends[not first], shorter = new, edge, True
    return path


def _foot(p, a, b) -> Pt:
    """The point on the way from a to b that is nearest to p."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    long = dx * dx + dy * dy
    t = min(1.0, max(0.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / long)) if long else 0.0
    return a[0] + t * dx, a[1] + t * dy


def _nearest(edges: list[Edge], p: Pt) -> tuple[float, Pt, Edge]:
    """How far away the nearest of these edges is, the point there, and the edge."""
    return min((math.dist(p, at), at, e) for e in edges for at in [_foot(p, e[:2], e[2:])])


def _meets(p, q, edges: list[Edge]) -> list[tuple[float, int]]:
    """Where the way from p to q crosses an edge: how much of the way it is to
    there, and which of the edges, the nearest first."""
    dx, dy = q[0] - p[0], q[1] - p[1]
    out = []
    for i, (ax, ay, bx, by) in enumerate(edges):
        u, v = (ax - p[0]) * dy - (ay - p[1]) * dx, (bx - p[0]) * dy - (by - p[1]) * dx
        if (u > 0) != (v > 0):
            k = u / (u - v)
            t = ((ax + k * (bx - ax) - p[0]) * dx + (ay + k * (by - ay) - p[1]) * dy) / (dx * dx + dy * dy)
            if 0 <= t <= 1:
                out.append((t, i))
    return sorted(out)


def _long(line) -> float:
    return sum(math.dist(p[:2], q[:2]) for p, q in zip(line, line[1:]))


def _half_way(line: list[Pt]) -> Pt:
    left = _long(line) / 2
    for p, q in zip(line, line[1:]):
        d = math.dist(p, q)
        if d and d >= left:
            return p[0] + (q[0] - p[0]) * left / d, p[1] + (q[1] - p[1]) * left / d
        left -= d
    return line[-1]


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
    return ", ".join(f"({x:.1f}, {y:.1f}) {where}" for where, x, y in at[:4]) + (
        f" and {len(at) - 4} more" if len(at) > 4 else "")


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
