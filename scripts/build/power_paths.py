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
Whatever cuts the one group off from the other is as long as the copper it goes
through. The shortest such cut is the narrowest place. It is made of straight
lines: from edge to edge, round the corners of pads and holes that it must not
go through, or all round them.

So the copper of each layer is cut into triangles whose corners are its own. A
current flows from triangle to triangle, and no more gets through a side than it
is long, or through a hole than its barrel is round (pi x drill). The most that
gets from the one group to the other shows two things:

- Where it is stuck, it is stuck at a real cut, made of sides of the triangles.
  There is no more copper than that.
- If nowhere more of it runs between two corners, or a corner and an edge, than
  the straight line between them is long, then no cut is shorter than what gets
  through. There is no less copper than that.

If more does run across such a line, the line is made a side of the triangles,
and what is too much there is led another way. In the end both hold, and that is
the width, to half a per cent (OVER). Vias near each other share the copper
around them, so four of them in a square can carry less than four times one.
A pad lets out as much as it is round, and a via in it takes no more than goes
down its barrel, or gets into it.

The way ends where a part is soldered. Many a footprint has vias in its thermal
pad, or between the pieces of one: they are not the end of the way but the part
of it that leads down to a plane, like any others. Only where they have a number
of their own, and the path names that, does it end at them.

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

import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _lib  # noqa: E402
import _rules  # noqa: E402
import _schema  # noqa: E402
from _triangles import COPPER, KEEP, Triangles  # noqa: E402

NAME = "power_paths"
ENOUGH = 0.95               # of the width asked for: a rounded corner of a pour is no reason to stop
NM = 1_000_000              # in a millimetre. All is measured in whole ones here
OVER = 1.005                # so much more than a line is long may run across it: less is rounding
SLACK = 0.01                # radians: so far from square to an edge still counts as square
ROUNDS = 200                # far more than it ever took
STEPS = (0.4, 0.65, 0.85, 1.0)      # how much of each side is open at first, and then, until all is through
SOURCE, SINK = -1, -2       # the nodes of the pads at the start, and at the end
CORNERS = 12                # of a hole, on a circle a little wider than it is: as long as it is round
PIN_MM = 0.5                # no pin goes into a round hole that is thinner: it is a via, though a footprint has it as a pad

Pt = tuple[float, float]


def log(*a) -> None:
    print(*a, file=sys.stderr)


def _middle(ring: list[Pt]) -> Pt:
    return sum(p[0] for p in ring) / len(ring), sum(p[1] for p in ring) / len(ring)


def _within(ring: list[Pt], x: float, y: float) -> bool:
    """Whether a point is inside of this outline."""
    return sum((ay > y) != (by > y) and x < ax + (y - ay) * (bx - ax) / (by - ay)
               for (ax, ay), (bx, by) in zip(ring, ring[1:] + ring[:1])) % 2 == 1


def _towards(angle: float) -> Pt:
    return math.cos(angle), math.sin(angle)


def _long(line: list[Pt]) -> float:
    return sum(math.dist(p, q) for p, q in zip(line, line[1:]))


class Drawing:
    """The copper of a net and its holes in triangles, one layer beside the other. It is
    cut once, for all that is measured on that net."""

    def __init__(self, copper: dict[str, list[list[Pt]]], joints: list[tuple], pads: list[tuple[str, list[list[Pt]]]]):
        """`pads`: all that will be named, so that there is room for them."""
        self.joints = joints
        self.layers = [layer for layer, rings in copper.items() if rings]
        # The holes: (its node, layer, outlines). A hole on each of its layers is one of the `spots`.
        self.spots = [(j, layer) for j, joint in enumerate(joints) for layer in joint[3]]
        self.holes = []
        r = math.pi / (2 * CORNERS * math.sin(math.pi / CORNERS))       # for a drill of 1
        around = [(r * math.cos(math.tau * k / CORNERS), r * math.sin(math.tau * k / CORNERS)) for k in range(CORNERS)]
        for i, (j, layer) in enumerate(self.spots):
            x, y, drill, _layers = joints[j]
            self.holes.append((SINK - 1 - i, layer, [[(x + dx * drill, y + dy * drill) for dx, dy in around]]))
        xs = [x for rings in [*copper.values(), *(rings for _node, _layer, rings in self.holes), *(rings for _layer, rings in pads)]
              for ring in rings for x, _y in ring]
        self.left, self.over = min(xs) - 1, max(xs) - min(xs) + 2
        drawn = [(COPPER, self.put(layer, ring)) for layer in self.layers for ring in copper[layer]]
        drawn += [(COPPER << i, self.put(layer, rings[0])) for i, (_node, layer, rings) in enumerate(self.holes, 1)
                  if layer in self.layers]
        self.mesh = Triangles([p for _mark, ring in drawn for p in ring])
        for mark, ring in drawn:
            draw(self.mesh, ring, mark)

    def put(self, layer: str, ring: list[Pt]) -> list[tuple[int, int]]:
        """This outline where its layer lies in the drawing."""
        right = self.layers.index(layer) * self.over
        return [(round((x + right) * NM), round(y * NM)) for x, y in ring]


def draw(mesh: Triangles, ring: list[tuple[int, int]], mark: int) -> None:
    for a, b in zip(ring, ring[1:] + ring[:1]):
        mesh.join(mesh.number[a], mesh.number[b], mark)


class Net:
    """What runs through a drawing from some pads to others. A triangle is a node of the
    network, under its own number. What no cut goes through is one node, less than 0,
    however many triangles it has: the pads at the start, those at the end, and a hole
    that leads somewhere, on each of its layers. A hole in a pad is not one with it: no
    more gets from the pad into the hole than the hole is round in there."""

    def __init__(self, drawing: Drawing, start, end, want: float):
        self.want, self.sent, self.step = round(want * NM), 0, 0
        self.drawing, self.joints, self.layers, self.spots = drawing, drawing.joints, drawing.layers, drawing.spots
        pads = [(SOURCE, *pad) for pad in start] + [(SINK, *pad) for pad in end]
        self.solid = drawing.holes + pads
        self.mesh = mesh = drawing.mesh.copy()
        for i, (_node, layer, rings) in enumerate(pads, len(drawing.holes) + 1):
            for ring in rings if layer in self.layers else ():
                ring = drawing.put(layer, ring)
                for p in ring:
                    mesh.add(*p)
                draw(mesh, ring, COPPER << i)
        mesh.fill()
        self._join_nodes()
        self.long: list[float] = []         # of each side that something can run over, while no side changes
        self.rim: set[int] = set()          # the corners at the edge of the copper, or of what is solid: the same
        self.moved: set[int] = set()        # sides that more or less runs over since the lines were looked at
        mesh.flow = [0] * len(mesh.start)
        self._open()
        # The sides that lead out of each node that is less than 0.
        self.exits: dict[int, list[int]] = {node: [] for node in range(SINK - len(self.spots), 0)}
        for h, most in enumerate(mesh.limit):
            if most and self.node[h // 3] < 0:
                self.exits[self.node[h // 3]].append(h)

    def _inside(self, kind: int) -> list[int]:
        """The nodes of the pads and holes that a triangle of this kind lies in, if it is copper."""
        some = bin(kind // COPPER // 2)[:1:-1] if kind & COPPER else ""
        return [self.solid[i][0] for i, one in enumerate(some) if one == "1"]

    def _join_nodes(self) -> None:
        """Which node each triangle is, and the barrels between the layers."""
        mesh, spots = self.mesh, self.spots
        idle = {SINK - 1 - i for i, hole in enumerate(self._idle()) if hole}
        self.holes = [one for one in self.solid if one[0] < SINK and one[0] not in idle]
        off = sum(COPPER << i for i, one in enumerate(self.solid, 1) if one[0] in idle)
        mesh.kind = [kind & ~off if kind & COPPER else 0 for kind in mesh.kind]
        mesh.mark = [mark & ~off for mark in mesh.mark]
        # Holes that lie over each other are one. What lies in a hole and in a pad is the
        # hole's, and what lies in a pad of either group is the first one's: between the
        # two, as anywhere, there is as much as they are long where they meet.
        same = {node: node for node in range(SINK - len(spots), 0)}

        def of(n: int) -> int:
            while same[n] != n:
                n = same[n]
            return n
        inside = {kind: self._inside(kind) for kind in set(mesh.kind)}
        for some in inside.values():
            holes = [n for n in some if n < SINK]
            for n in holes[1:]:
                same[of(n)] = of(holes[0])
        node = {kind: of(some[0]) if some and some[0] < SINK else max(some, default=0) for kind, some in inside.items()}
        self.node = [t if kind == COPPER else node[kind] for t, kind in enumerate(mesh.kind)]
        # A barrel is a side of its own that joins two such nodes, of two triangles that are nowhere.
        self.barrels: list[tuple[int, int]] = []            # its side, the hole
        for i, (one, other) in enumerate(zip(spots, spots[1:])):
            if one[0] == other[0]:
                h = len(mesh.start)
                mesh.start += [0] * 6
                mesh.back += [h + 3, h + 1, h + 2, h, h + 4, h + 5]
                mesh.mark += [KEEP] * 6
                mesh.kind += [0, 0]
                self.node += [of(SINK - 1 - i), of(SINK - 2 - i)]
                self.barrels.append((h, one[0]))

    def _open(self) -> None:
        """Let more through every side: the next of the STEPS."""
        mesh, node, long = self.mesh, self.node, self.long
        if not long:
            x, y, start, kind = mesh.x, mesh.y, mesh.start, mesh.kind
            long += [0.0] * len(start)
            for h, g in enumerate(mesh.back):
                if g > h and kind[h // 3] and kind[g // 3] and node[h // 3] != node[g // 3]:
                    a, b = start[h], start[g]
                    long[h] = long[g] = math.dist((x[a], y[a]), (x[b], y[b]))
            for h, j in self.barrels:
                long[h] = long[h + 3] = math.pi * self.joints[j][2] * NM
        mesh.part = part = STEPS[self.step]
        self.step += 1
        mesh.limit = [max(1, round(part * mm)) if mm else 0 for mm in long]

    def _idle(self) -> list[bool]:
        """Of each hole on each layer, whether it takes nothing anywhere: all that such a one
        leads to, on its other layers, is copper that ends there. It is copper like the rest."""
        # What touches what: the pads (0), the pieces of copper (-1 and down), a hole on
        # one of its layers (1 and up), and behind those the barrel that joins them.
        touch: dict[int, set[int]] = {0: set()}

        def meet(a: int, b: int) -> None:
            touch.setdefault(a, set()).add(b)
            touch.setdefault(b, set()).add(a)
        back, kinds, pieces = self.mesh.back, self.mesh.kind, 0
        barrel = len(self.spots) + 1
        for i, (j, _layer) in enumerate(self.spots, 1):
            meet(i, barrel + j)
        inside = {kind: self._inside(kind) for kind in set(kinds)}
        in_pad = {kind: any(n >= SINK for n in some) for kind, some in inside.items()}
        holes = {kind: [SINK - n for n in some if n < SINK] for kind, some in inside.items()}
        seen = [not kind & COPPER for kind in kinds]
        for first, kind in enumerate(kinds):
            if in_pad[kind]:
                for hole in holes[kind]:
                    meet(0, hole)
            elif not seen[first]:
                pieces -= 1
                seen[first], todo = True, [first]
                for t in todo:
                    for hole in holes[kinds[t]]:
                        meet(pieces, hole)
                    for h in (3 * t, 3 * t + 1, 3 * t + 2):
                        there = back[h] // 3
                        if in_pad[kinds[there]]:
                            meet(pieces, 0)
                        elif not seen[there]:
                            seen[there] = True
                            todo.append(there)
        # Depth first from the pads: which barrels hang on a single link.
        idle: set[int] = set()
        found, leads = {0: 0}, {0: 0}           # when each was found, and the first that it leads back to
        path = [(0, 0, iter(touch[0]))]
        while path:
            n, before, rest = path[-1]
            m = next(rest, None)
            if m is None:
                path.pop()
                leads[before] = min(leads[before], leads[n])
                if n >= barrel and leads[n] > found[before]:
                    idle.add(n)
            elif m not in found:
                found[m] = leads[m] = len(found)
                path.append((m, n, iter(touch[m])))
            elif m != before:
                leads[n] = min(leads[n], found[m])
        return [barrel + j in idle for j, _layer in self.spots]

    def send(self) -> None:
        """Send what was asked for from the start to the end, or as much as gets through.
        It takes the shortest way first, and would crowd there. So the sides are not
        open all the way at first: it spreads out as far as there is room to."""
        while self.sent < self.want:
            gives, takes = {SOURCE: self.want - self.sent}, {SINK: self.want - self.sent}
            self._push(gives, takes)
            self.sent = self.want - sum(gives.values())
            if gives and self.step == len(STEPS):
                return
            if gives:
                self._open()

    def lead_round(self) -> None:
        """Take what is too much away from the sides that more runs over than can, and
        send it another way. What finds none goes back to where it came from."""
        mesh, node = self.mesh, self.node
        gives: dict[int, int] = {}
        takes: dict[int, int] = {}
        for h, (some, most) in enumerate(zip(mesh.flow, mesh.limit)):
            if some > most:
                g = mesh.back[h]
                mesh.flow[h], mesh.flow[g] = most, -most
                gives[node[h // 3]] = gives.get(node[h // 3], 0) + some - most
                takes[node[g // 3]] = takes.get(node[g // 3], 0) + some - most
                self.moved.add(h)
        self._push(gives, takes)
        much = sum(gives.values())
        self._push(gives, {SOURCE: much})
        self._push({SINK: much}, takes)
        self.sent -= much

    def _push(self, gives: dict[int, int], takes: dict[int, int]) -> None:
        """Send from the nodes that have too much to those that have too little, along one
        way after the other, each towards the end as long as there is room, and round
        what is full. What there is no room for is left in these two."""
        flow, limit, back, node, exits = self.mesh.flow, self.mesh.limit, self.mesh.back, self.node, self.exits
        size = len(node) + len(exits)           # those less than 0 are the last ones
        while gives and takes:
            far = [-1] * size                   # from where it is wanted, by the ways that have room left
            for n in takes:
                far[n] = 0
            todo, last = [*takes], 0
            for i, n in enumerate(todo):
                if last and i > last:
                    break
                for h in (3 * n, 3 * n + 1, 3 * n + 2) if n >= 0 else exits[n]:
                    g = back[h]
                    m = node[g // 3]
                    if far[m] < 0 and flow[g] < limit[g]:
                        far[m] = far[n] + 1
                        todo.append(m)
                        if m in gives:
                            last = 2 * i + 100  # and a bit further, for ways round
            near = [n for n in gives if far[n] >= 0]
            if not near:
                return
            seen = bytearray(size)              # on the way that is looked for, or no way on from there
            rest: dict[int, list[int]] = {}     # what was not tried yet from a node, the best last
            for first in near:
                path, n, seen[first] = [], first, 1
                while True:
                    if n in takes:
                        some = min(gives[first], takes[n], *[limit[h] - flow[h] for h in path])
                        for h in path:
                            flow[h] += some
                            flow[back[h]] -= some
                        self.moved.update(path)
                        for what, m in ((gives, first), (takes, n)):
                            what[m] -= some
                            if not what[m]:
                                del what[m]
                        full = 0 if first not in gives else next(
                            (i for i, h in enumerate(path) if flow[h] == limit[h]), len(path))
                        for h in path[full:]:
                            seen[node[back[h] // 3]] = 0
                        if first not in gives:
                            seen[first] = 0
                            break
                        if full < len(path):
                            n = node[path[full] // 3]
                            del path[full:]
                    ways = rest.get(n)
                    if ways is None:
                        ways = rest[n] = sorted([(-far[m], h) for h in ((3 * n, 3 * n + 1, 3 * n + 2) if n >= 0 else exits[n])
                                                 for m in [node[back[h] // 3]] if far[m] >= 0 and limit[h]])
                    while ways and (flow[ways[-1][1]] >= limit[ways[-1][1]] or seen[node[back[ways[-1][1]] // 3]]):
                        ways.pop()
                    if ways:
                        path.append(ways[-1][1])
                        n = node[back[path[-1]] // 3]
                        seen[n] = 1
                    elif path:
                        n = node[path.pop() // 3]
                    else:
                        break

    def overrun(self, reach: int, again: set[int] | None) -> list[tuple]:
        """The lines, no longer than `reach`, that more runs across than they are long,
        the worst first: (how many times as much, from which corner, to which), or straight
        to an edge (..., (the ends of that side, and the point on it)). `again`: only
        where that changed since the last look, and from these corners.

        Only lines that can be in a shortest cut: no end of such a one can be moved
        along an edge to make it shorter, and it goes past a pad or a hole, not away
        from it."""
        out: list[tuple] = []
        views: dict[int, list] = {}
        for p, more in self._near(reach, again):
            out += [(much, p, to) for much, to in self._across(p, more, reach, views)]
        self.moved.clear()
        return sorted(out, key=lambda one: -one[0])

    def _near(self, reach: int, again: set[int] | None) -> list[tuple[int, float]]:
        """The corners that such a line can begin at, and what can run across it at most
        that is more than it is long: what more runs through the triangles near there
        than they are wide."""
        mesh = self.mesh
        x, y, start, flow = mesh.x, mesh.y, mesh.start, mesh.flow
        cell = max(reach // 2, int(math.sqrt((max(x) - min(x)) / 8 * (max(y) - min(y)) / 8 / len(mesh.kind)))) + 1
        full: dict[tuple[int, int], float] = {}
        changed: set[tuple[int, int]] = set()
        if not self.rim:
            for h, g in enumerate(mesh.back):
                if mesh.kind[h // 3] == COPPER != mesh.kind[g // 3]:
                    self.rim.update((start[h], start[g]))

        def cells(a: int, b: int, c: int):
            xs, ys = (x[a], x[b], x[c]), (y[a], y[b], y[c])
            for i in range((min(xs) - reach) // cell, (max(xs) + reach) // cell + 1):
                for j in range((min(ys) - reach) // cell, (max(ys) + reach) // cell + 1):
                    yield i, j
        for t, kind in enumerate(mesh.kind):
            h = 3 * t
            one, other = flow[h], -flow[h + 2]
            if kind != COPPER or not one and not other:
                continue
            a, b, c = start[h:h + 3]
            bx, by, cx, cy = x[b] - x[a], y[b] - y[a], x[c] - x[a], y[c] - y[a]
            dense = math.hypot(one * cy - other * by, one * cx - other * bx) / (bx * cy - by * cx)
            if dense > OVER:
                more = max(abs(one), abs(other), abs(one - other)) * (1 - OVER / dense)
                for at in cells(a, b, c):
                    full[at] = full.get(at, 0) + more
        if again is not None:
            for t in {h // 3 for h in self.moved} | {mesh.back[h] // 3 for h in self.moved}:
                if mesh.kind[t] == COPPER:
                    changed.update(cells(*start[3 * t:3 * t + 3]))
        return [(p, full[at]) for p in self.rim for at in [(x[p] // cell, y[p] // cell)]
                if at in full and (again is None or at in changed or p in again)]

    def _views(self, p: int) -> list[tuple[float, list[tuple[float, float]], list[tuple[int, float, float]]]]:
        """Which way such lines can lead from a corner. For each piece of copper that has
        it: the direction of its edge on the right, between what angles from there, and
        the triangles at the corner, each with the angles that it is between."""
        mesh = self.mesh
        x, y, start, back, kind = mesh.x, mesh.y, mesh.start, mesh.back, mesh.kind
        h, round_ = mesh.at[p], []
        while not round_ or h != round_[0]:
            round_.append(h)
            h = back[h - 1 if h % 3 else h + 2]
        out = []
        for i, h in enumerate(round_):
            if kind[h // 3] != COPPER or kind[round_[i - 1] // 3] == COPPER:
                continue
            some, angle, right = [], 0.0, kind[round_[i - 1] // 3]
            while kind[h // 3] == COPPER:
                u, v = start[h + 1 if h % 3 < 2 else h - 2], start[h - 1 if h % 3 else h + 2]
                ux, uy, vx, vy = x[u] - x[p], y[u] - y[p], x[v] - x[p], y[v] - y[p]
                wide = math.atan2(ux * vy - uy * vx, ux * vx + uy * vy)
                some.append((h, angle, angle + wide))
                angle += wide
                i += 1
                h = round_[i % len(round_)]
            left, u = kind[h // 3], start[some[0][0] + 1 if some[0][0] % 3 < 2 else some[0][0] - 2]
            quarter = math.pi / 2 - SLACK
            rest = {g // 3 for g in round_} - {one[0] // 3 for one in some}
            if any(kind[t] == COPPER for t in rest) or (
                    right and left and len({self.node[t] if kind[t] else 0 for t in rest}) > 1):
                between = [(0.0, angle)]        # things that touch here only: it may go through between them, from anywhere
            elif right and left:                # past the corner of a pad or a hole, on either side
                past = angle - 2 * quarter
                between = [(0.0, past), (angle - past, angle)] if angle > math.pi else []
            else:
                between = [(0.0 if right else quarter, angle if left else angle - quarter)]
            out.append((math.atan2(y[u] - y[p], x[u] - x[p]), [(a, b) for a, b in between if a <= b], some))
        return out

    def _across(self, p: int, more: float, reach: int, views: dict[int, list]) -> list[tuple]:
        """Such lines from this corner. What can be seen from it that way is gone through,
        from triangle to triangle: what runs between it and each other corner is what
        runs across the sides that lead there."""
        mesh = self.mesh
        x, y, start, back, kind, flow = mesh.x, mesh.y, mesh.start, mesh.back, mesh.kind, mesh.flow
        px, py, out = x[p], y[p], []
        if p not in views:
            views[p] = self._views(p)
        # A side, what it has on its right and on its left, seen from here, and between what it is seen.
        todo = []
        for right, between, some in views[p]:
            for a, b in between:
                for h, first, last in some:
                    if first <= b and last >= a:
                        h1, h2 = (h + 1, h - 1) if h % 3 == 1 else (h + 1, h + 2) if h % 3 == 0 else (h - 2, h - 1)
                        u, v = start[h1], start[h2]
                        ends = x[u] - px, y[u] - py, x[v] - px, y[v] - py
                        todo.append((h1, flow[h], *ends, *(ends[:2] if first >= a else _towards(right + a)),
                                     *(ends[2:] if last <= b else _towards(right + b))))
        while todo:
            side, much, ux, uy, vx, vy, rx, ry, lx, ly = todo.pop()
            g = back[side]
            dx, dy = vx - ux, vy - uy
            long = dx * dx + dy * dy
            t = -(ux * dx + uy * dy) / long
            fx, fy = (ux, uy) if t <= 0 else (vx, vy) if t >= 1 else (ux + t * dx, uy + t * dy)
            away = fx * fx + fy * fy
            # Not past where nothing can be left of what more runs somewhere than it is wide.
            if away >= reach * reach or max(abs(much), abs(much + flow[side])) + more <= OVER * math.sqrt(away):
                continue
            there = kind[g // 3]
            if there != COPPER:
                if not there and much * much > away * OVER * OVER and rx * fy >= ry * fx and lx * fy <= ly * fx and (
                        min(t, 1 - t) * math.sqrt(long) > 100):           # else the corner there is as near
                    out.append((abs(much) / math.sqrt(away), (start[side], start[g], round(px + fx), round(py + fy))))
                continue
            g1, g2 = (g + 1, g - 1) if g % 3 == 1 else (g + 1, g + 2) if g % 3 == 0 else (g - 2, g - 1)
            w = start[g2]
            wx, wy, to_w = x[w] - px, y[w] - py, much + flow[g1]
            from_right, from_left = rx * wy - ry * wx, lx * wy - ly * wx
            if from_right >= 0 >= from_left:
                away = wx * wx + wy * wy
                if to_w * to_w > away * OVER * OVER and away < reach * reach:
                    if w not in views:
                        views[w] = self._views(w)
                    if any(a - SLACK <= (math.atan2(-wy, -wx) - right) % math.tau <= b + SLACK
                           for right, between, _some in views[w] for a, b in between):
                        out.append((abs(to_w) / math.sqrt(away), w))
            if from_right > 0:
                todo.append((g1, much, ux, uy, wx, wy, rx, ry, *((wx, wy) if from_left < 0 else (lx, ly))))
            if from_left < 0:
                todo.append((g2, to_w, wx, wy, vx, vy, *((wx, wy) if from_right > 0 else (rx, ry)), lx, ly))
        return out

    def keep(self, lines: list[tuple]) -> int:
        """Make sides of the worst of these lines. Another that is close to such a one
        says the same. How many it was."""
        mesh, kept = self.mesh, []
        x, y = mesh.x, mesh.y
        for _much, p, to in lines:
            one, other = (x[p], y[p]), (x[to], y[to]) if isinstance(to, int) else to[2:]
            near = math.dist(one, other) / 2
            if any(min(math.dist(one, a) + math.dist(other, b), math.dist(one, b) + math.dist(other, a)) < near
                   for a, b in kept):
                continue
            if not isinstance(to, int):
                h = mesh.side(*to[:2])          # none if something else was made there just now: next time, then
                to = None if h is None else mesh.split(h, *to[2:])
            if to is not None and mesh.join(p, to, KEEP):
                kept.append((one, other))
        self.node += range(len(self.node), len(mesh.kind))
        self.long, self.rim = [], set()
        return len(kept)

    def place(self) -> list[tuple[str, float, float]]:
        """Where nothing more gets through: each part of that place, the longest first,
        where it is in words, and x, y."""
        mesh, node = self.mesh, self.node
        start, flow, limit = mesh.start, mesh.flow, mesh.limit
        seen, todo = {SOURCE}, [SOURCE]
        for n in todo:
            for h in (3 * n, 3 * n + 1, 3 * n + 2) if n >= 0 else self.exits[n]:
                m = node[mesh.back[h] // 3]
                if flow[h] < limit[h] and m not in seen:
                    seen.add(m)
                    todo.append(m)
        parts = [(-math.pi * self.joints[j][2], "in the hole", *self.joints[j][:2]) for h, j in self.barrels
                 if (node[h // 3] in seen) != (node[h // 3 + 1] in seen)]
        edge, cut = set(), {}                   # the corners on the copper's edge, and the cut's sides, by where they begin
        for h, g in enumerate(mesh.back):
            if g >= 0 and mesh.kind[h // 3]:
                if not mesh.kind[g // 3]:
                    edge.update((start[h], start[g]))
                elif node[h // 3] in seen and node[g // 3] not in seen:
                    cut.setdefault(start[h], []).append(start[g])
        for a in [*(a for a in cut if a in edge for _ in list(cut[a])), *cut]:      # first what begins at an edge
            while cut.get(a):
                line = [a]
                while cut.get(line[-1]) and (len(line) == 1 or line[-1] not in edge):
                    line.append(cut[line[-1]].pop())
                line = [(mesh.x[p] / NM, mesh.y[p] / NM) for p in line]
                parts.append((-_long(line), *self._named(line)))
        return [part[1:] for part in sorted(parts)]

    def _named(self, line: list[Pt]) -> tuple[str, float, float]:
        """A line of the narrowest place in words, and where its middle is."""
        k = int((line[0][0] - self.drawing.left) // self.drawing.over)
        line = [(x - k * self.drawing.over, y) for x, y in line]
        if line[0] != line[-1]:
            left = _long(line) / 2
            for (ax, ay), (bx, by) in zip(line, line[1:]):
                d = math.dist((ax, ay), (bx, by))
                if d >= left:
                    return f"on {self.layers[k]}", ax + (bx - ax) * left / d, ay + (by - ay) * left / d
                left -= d
        xs, ys = [p[0] for p in line], [p[1] for p in line]
        what = []
        for word, some in (("pad", [one for one in self.solid if one[0] >= SINK]), ("hole", self.holes)):
            n = sum(_within(line, *_middle(rings[0])) for _node, layer, rings in some if layer == self.layers[k])
            what += [word if n == 1 else f"{n} {word}s"] if n else []
        return (f"on {self.layers[k]}, all round the {' and '.join(what) or 'copper'} there",
                (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)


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
    return between(Drawing(copper, joints, [*start, *end]), start, end, want)


def between(drawing: Drawing, start: list[tuple], end: list[tuple], want: float) -> tuple[float, list[tuple]]:
    """What narrowest() says, on a net that is drawn already."""
    net = Net(drawing, start, end, want)
    reach, again = net.want // 8 + 1, None      # most lines that are missing are short: those first
    for _round in range(ROUNDS):
        net.send()
        lines = net.overrun(reach, again)
        while not lines and reach < net.want:
            reach = min(3 * reach, net.want)
            lines = net.overrun(reach, None)
        if not lines:
            return (want, []) if net.sent == net.want else (net.sent / NM, net.place())
        if not net.keep(lines):
            break
        again = {p for _much, p, _to in lines}
        net.lead_round()
    raise ValueError(f"it is not certain which is the narrowest place, {net.sent / NM:.2f} mm so far. "
                     f"Name pads that are nearer to each other")


# --------------------------------------------------------------------------
# off the board
# --------------------------------------------------------------------------


def without_dead_ends(copper: dict[str, list[list[list[Pt]]]], joints: list[tuple], pads: list[tuple]
                      ) -> tuple[dict[str, list[list[Pt]]], list[tuple]]:
    """(copper, joints) for a Drawing, from the pieces of copper on each layer, an outline
    with its holes each. Without what no current can come through: a piece that only one
    hole leads to and none of these pads lies on, as the ring of a via on a layer where
    nothing else is, and then a hole that leads to one piece only."""
    def box(ring: list[Pt]) -> tuple[float, float, float, float]:
        xs, ys = [p[0] for p in ring], [p[1] for p in ring]
        return min(xs), min(ys), max(xs), max(ys)

    def meet(a: tuple, b: tuple) -> bool:           # the boxes: rather once too often
        return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]
    named = [(layer, box(ring)) for layer, rings in pads for ring in rings]
    holes = [(x - drill / 2, y - drill / 2, x + drill / 2, y + drill / 2) for x, y, drill, _layers in joints]
    pieces = [(layer, rings, box(rings[0])) for layer, some in copper.items() for rings in some]
    leads = [{j for j, hole in enumerate(holes) if layer in joints[j][3] and meet(around, hole)}
             for layer, _rings, around in pieces]   # the holes that each piece has
    stays = [any(on == layer and meet(around, pad) for on, pad in named) for layer, _rings, around in pieces]
    on: list[set[int]] = [set() for _ in joints]    # the pieces that each hole leads to
    for i, some in enumerate(leads):
        for j in some:
            on[j].add(i)
    todo = [i for i, some in enumerate(leads) if len(some) < 2 and not stays[i]]
    gone = set(todo)
    while todo:
        i = todo.pop()
        for j in leads[i]:
            on[j].discard(i)
            if len(on[j]) == 1:                     # it leads from there to nowhere now
                (last,) = on[j]
                leads[last].discard(j)
                if len(leads[last]) < 2 and not stays[last] and last not in gone:
                    gone.add(last)
                    todo.append(last)
    kept: dict[str, list[list[Pt]]] = {layer: [] for layer in copper}
    for i, (layer, rings, _around) in enumerate(pieces):
        if i not in gone:
            kept[layer] += rings
    return kept, [(x, y, drill, [layer for layer in layers if any(pieces[i][0] == layer for i in some)])
                  for (x, y, drill, layers), some in zip(joints, on) if len(some) > 1]


def _thin(pad) -> bool:
    """Whether the hole of this pad is a via's, and no pin's."""
    import pcbnew
    bore = pad.GetDrillSize()
    return bore.x == bore.y and pcbnew.ToMM(bore.x) < PIN_MM


def depths(pads: list) -> list[int]:
    """How far down from the part each of its pads on one net is. 0: it is soldered, a pin
    or a flat pad on the part's own side, and the current leaves the part by it. 1: a hole
    in such a pad, or a thin one between the pieces of it, whatever its number is. It is
    the way down from there. A thin hole with a number of its own that touches no such
    pad is a pin: some connectors have them. 2: the copper on the other side that the
    holes lead to."""
    import pcbnew
    side, other = pcbnew.F_Cu, pcbnew.B_Cu
    if pads and pads[0].GetParentFootprint().IsFlipped():
        side, other = other, side
    hole = [p.GetAttribute() == pcbnew.PAD_ATTRIB_PTH for p in pads]
    flat = [p for p, h in zip(pads, hole) if not h and p.IsOnLayer(side)]

    def holds(pad, layer: int, at) -> bool:
        shape = pcbnew.SHAPE_POLY_SET()
        pad.TransformShapeToPolygon(shape, layer, 0, pcbnew.FromMM(0.002), pcbnew.ERROR_INSIDE)
        return shape.Contains(at)

    def touch(p, q) -> bool:
        return p.GetEffectiveShape(side).Collide(q.GetEffectiveShape(side), 0)

    def way_down(p) -> bool:
        return any(holds(q, side, p.GetPosition()) or _thin(p) and (q.GetNumber() == p.GetNumber() or touch(p, q))
                   for q in flat)
    via = [h and way_down(p) for p, h in zip(pads, hole)]
    down = [p.GetPosition() for p, v in zip(pads, via) if v]
    return [int(v) if h else 0 if p.IsOnLayer(side) or not any(holds(p, other, at) for at in down) else 2
            for p, h, v in zip(pads, hole, via)]


def named(pads, names: list[str]) -> list[tuple[str, str, int]]:
    """Which of these pads, (part, number, depth) each, a path means. `U1` is what is
    soldered of it, and not the vias in there. `U1.10` is them, if that is their number."""
    out: list[tuple[str, str, int]] = []
    for name in names:
        some = [pad for pad in pads if _rules.pad_matches(*pad[:2], [name])]
        out += [pad for pad in some if pad not in out
                and pad[2] == min(depth for ref, _number, depth in some if ref == pad[0])]
    return out


def copper_of(b, net: str) -> tuple[dict, list, dict]:
    """({layer: its pieces of copper, an outline and its holes each}, joints,
    {(ref, pad, its depth): [(layer, outlines) where a way can end at it]}) of a net."""
    import pcbnew
    err = pcbnew.FromMM(0.002)
    mm = pcbnew.ToMM
    frame = _lib.board_frame(b)
    code = b.FindNet(net).GetNetCode()

    def pieces(poly) -> list[list[list[Pt]]]:
        return [[[(mm(ring.CPoint(k).x) - frame[0], frame[1] - mm(ring.CPoint(k).y)) for k in range(ring.PointCount())]
                 for ring in (poly.Outline(i), *(poly.Hole(i, h) for h in range(poly.HoleCount(i))))]
                for i in range(poly.OutlineCount())]

    layers = list(b.GetEnabledLayers().CuStack())
    pads = []                   # (part, pad, how far down from the part it is, the layers where a way can end at it)
    for fp in b.GetFootprints():
        some = [p for p in fp.Pads() if p.GetNetCode() == code]
        side = [pcbnew.B_Cu if fp.IsFlipped() else pcbnew.F_Cu]
        pads += [(fp.GetReference(), p, depth, side if depth == 1 and _thin(p) else layers)
                 for p, depth in zip(some, depths(some))]
    tracks = [t for t in b.GetTracks() if t.GetNetCode() == code]
    copper: dict[str, list] = {}
    own: dict[tuple[str, str, int], list] = {}
    for ly in layers:
        name = b.GetLayerName(ly)
        joined = pcbnew.SHAPE_POLY_SET()
        for item in tracks:
            if item.IsOnLayer(ly):
                item.TransformShapeToPolygon(joined, ly, 0, err, pcbnew.ERROR_INSIDE)
        for ref, p, depth, where in pads:
            if p.IsOnLayer(ly):
                one = pcbnew.SHAPE_POLY_SET()
                p.TransformShapeToPolygon(one, ly, 0, err, pcbnew.ERROR_INSIDE)
                one.Simplify()
                if ly in where:
                    own.setdefault((ref, p.GetNumber(), depth), []).append(
                        (name, [ring for rings in pieces(one) for ring in rings]))
                joined.Append(one)
        for z in b.Zones():
            if not z.GetIsRuleArea() and z.GetNetCode() == code and z.IsOnLayer(ly):
                joined.Append(z.GetFilledPolysList(ly))
        joined.Simplify()
        copper[name] = pieces(joined)
    joints = []
    for item in [t for t in tracks if t.Type() == pcbnew.PCB_VIA_T] + [
            p for _ref, p, *_ in pads if p.GetAttribute() == pcbnew.PAD_ATTRIB_PTH]:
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
    out = [{"net": str(e["net"]), "from": list(e["from"]), "to": list(e["to"]),
            "want": float(e["min_width_mm"]), "width": 0.0, "at": [], "fault": ""} for e in paths]
    for net in dict.fromkeys(row["net"] for row in out):
        mine = [row for row in out if row["net"] == net]
        if b.FindNet(net) is None:
            for row in mine:
                row["fault"] = f"the board has no net {net}"
            continue
        copper, joints, own = copper_of(b, net)
        todo = []
        for row in mine:
            ends = []
            for key in ("from", "to"):
                ends.append(named(own, row[key]))
                if not ends[-1]:
                    row["fault"] = f"no pad of {', '.join(row[key])} is on {net}"
            both = [f"{ref}.{number}" for ref, number, depth in ends[0] if (ref, number, depth) in ends[1]]
            if both:
                row["fault"] = f"{', '.join(both[:4])} is in `from` and in `to`: nothing lies between a pad and itself"
            if not row["fault"]:
                todo.append((row, *([shape for pin in pins for shape in own[pin]] for pins in ends)))
        if not todo:
            continue
        pads = [shape for _row, *ends in todo for shapes in ends for shape in shapes]
        drawing = Drawing(*without_dead_ends(copper, joints, pads), pads)
        for row, start, end in todo:
            try:
                row["width"], row["at"] = between(drawing, start, end, row["want"])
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
