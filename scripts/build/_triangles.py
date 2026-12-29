"""A drawing cut into triangles whose corners are those of its outlines, and
what runs through them. For power_paths.py.

Any straight line between two corners can be made a side of the triangles.

Points are whole numbers, KiCad's nanometres. So there is an exact answer to
which side of a line a point is on, and no copper is too thin for that, or too
crowded.
"""

from __future__ import annotations

import copy
import math
import random

KEEP = 1                    # a mark: this side stays, whatever is added
COPPER = 2                  # a mark: the edge of the copper. More than that are the caller's
NEAR = sorted(((dx, dy) for dx in range(-3, 4) for dy in range(-3, 4)), key=lambda d: (d[0] ** 2 + d[1] ** 2, d))


class Triangles:
    """Triangle t has the sides 3t, 3t + 1 and 3t + 2, and they run round it to the
    left. Side h begins at the point `start[h]`. `back[h]` is the same side seen from
    the triangle beyond it, where it runs the other way."""

    def __init__(self, points):
        points = list(dict.fromkeys(points))
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        wide = max(max(xs) - min(xs), max(ys) - min(ys), 1)
        x, y, far = (min(xs) + max(xs)) // 2, (min(ys) + max(ys)) // 2, 4 * wide
        # One triangle around them all. Its corners, the points 0 to 2, belong to no outline.
        self.x, self.y = [x - far, x + far, x], [y - far, y - far, y + far]
        self.start, self.back = [0, 1, 2], [-1, -1, -1]
        self.mark = [0, 0, 0]               # of each side: which outlines run along it, a bit for each
        self.kind = [0]                     # of each triangle: which outlines it is inside of
        self.at = [0, 1, 2]                 # of each point: a side that begins there
        self.flow: list[int] = []           # of each side, once there is any: what runs out of its triangle there
        self.limit: list[int] = []          # ...and what can: a part of its length, or nothing if it is shut
        self.part = 1.0
        self.number: dict[tuple[int, int], int] = {}
        self.last = 0
        # A few all over the drawing first, then twice as many, and so on. Each is near the one before.
        random.Random(1).shuffle(points)
        row = int(wide / math.sqrt(len(points))) + 1
        for _n, _row, _x, p in sorted(((i + 1).bit_length(), p[1] // row, p[0] if p[1] // row % 2 else -p[0], p)
                                      for i, p in enumerate(points)):
            self.add(*p)

    def copy(self) -> Triangles:
        """The same once more, to draw on."""
        new = copy.copy(self)
        for name, value in vars(self).items():
            if isinstance(value, (list, dict)):
                setattr(new, name, value.copy())
        return new

    def add(self, px: int, py: int) -> int:
        """The number of the point that is here, a new one if there was none."""
        p = self.number.get((px, py))
        if p is None:
            x, y, t = self.x, self.y, self._find(px, py)
            for h, to in ((t, t + 1), (t + 1, t + 2), (t + 2, t)):
                a, b = self.start[h], self.start[to]
                if (x[b] - x[a]) * (py - y[a]) == (y[b] - y[a]) * (px - x[a]):
                    return self._put(px, py, t, h)
            return self._put(px, py, t)
        return p

    def split(self, h: int, px: int, py: int) -> int | None:
        """A new corner on a side: here, which is on it but for the rounding, or as near
        as it can be with nothing turned over. None if there is no room for one."""
        x, y, start, g = self.x, self.y, self.start, self.back[h]
        round_ = [start[h], start[g - 1 if g % 3 else g + 2], start[g], start[h - 1 if h % 3 else h + 2]]
        for dx, dy in NEAR:
            qx, qy = px + dx, py + dy
            if all((x[b] - x[a]) * (qy - y[a]) > (y[b] - y[a]) * (qx - x[a]) for a, b in zip(round_, round_[1:] + round_[:1])):
                return self._put(qx, qy, h - h % 3, h)
        return None

    def _put(self, px: int, py: int, t: int, on: int | None = None) -> int:
        """A new point in the triangle that begins with side t, or `on` a side of it."""
        x, y, start, back, mark = self.x, self.y, self.start, self.back, self.mark
        p = self.number[px, py] = len(x)
        x.append(px)
        y.append(py)
        # a b c becomes a b p, b c p and c a p.
        n, (a, b, c) = len(start), start[t:t + 3]
        if self.flow:
            self._share_out(p, t, (a, b, c), on)
        start[t + 2] = p
        start += (b, c, p, c, a, p)
        old, beyond = mark[t + 1:t + 3], back[t + 1:t + 3]
        back[t + 1:t + 3] = n + 2, n + 4
        back += (beyond[0], n + 5, t + 1, beyond[1], t + 2, n + 1)
        mark[t + 1:t + 3] = 0, 0
        mark += (old[0], 0, 0, old[1], 0, 0)
        for far, h in zip(beyond, (n, n + 3)):
            if far >= 0:
                back[far] = h
        self.kind += [self.kind[t // 3]] * 2
        self.at.append(t + 2)
        self.at[c] = n + 1
        todo = [t, n, n + 3]
        if on is not None:                  # one of the three is flat
            h = todo[on - t]
            g, m = back[h], mark[h]
            self.kind[h // 3] = self.kind[g // 3]
            mark[h] = mark[g] = 0
            self.flip(h)
            for half in (h - 1 if h % 3 else h + 2, g):
                mark[half] = mark[back[half]] = m
            todo.append(g - 1 if g % 3 else g + 2)
        while todo:                         # no point inside the circle round another triangle
            h = todo.pop()
            g = back[h]
            if g < 0 or mark[h]:
                continue
            g2 = g - 1 if g % 3 else g + 2
            a, b, d = start[h], start[g], start[g2]
            ax, ay, bx, by, dx, dy = x[a] - px, y[a] - py, x[b] - px, y[b] - py, x[d] - px, y[d] - py
            aw, bw, dw = ax * ax + ay * ay, bx * bx + by * by, dx * dx + dy * dy
            if ax * (by * dw - bw * dy) - ay * (bx * dw - bw * dx) + aw * (bx * dy - by * dx) < 0:
                self.flip(h)
                todo += (h, g2)
        self.last = self.at[p]
        return p

    def _share_out(self, p: int, t: int, corners: tuple[int, int, int], on: int | None) -> None:
        """What runs across the three new sides from a point to the corners around it, and what can."""
        flow, limit = self.flow, self.limit
        level = [0, flow[t], flow[t] + flow[t + 1]]         # what runs out between the first corner and each
        ends = (on - t, (on - t + 1) % 3) if on is not None else (0, 1, 2)
        here = sum(level[i] for i in ends) // len(ends)
        out = [here - some for some in level]
        can = [self.length(q, p) if self.kind[t // 3] == COPPER and not (on is not None and i in ends and not limit[on])
               else 0 for i, q in enumerate(corners)]
        flow += (flow[t + 1], out[2], -out[1], flow[t + 2], out[0], -out[2])
        flow[t + 1:t + 3] = out[1], -out[0]
        limit += (limit[t + 1], can[2], can[1], limit[t + 2], can[0], can[2])
        limit[t + 1:t + 3] = can[1], can[0]

    def length(self, a: int, b: int) -> int:
        """How much can run across the side between two points: a part of its length."""
        x, y = self.x, self.y
        return max(1, round(self.part * math.dist((x[a], y[a]), (x[b], y[b]))))

    def _find(self, px: int, py: int) -> int:
        """The first side of the triangle that this point is in, or on the edge of."""
        x, y, start, back = self.x, self.y, self.start, self.back
        h, steps = self.last, 0
        while True:
            t = h - h % 3
            steps += 1
            for i in ((0, 1, 2), (1, 2, 0), (2, 0, 1))[steps % 3]:         # by turns, or it might go round for ever
                a, b = start[t + i], start[t + (i + 1) % 3]
                if (x[b] - x[a]) * (py - y[a]) < (y[b] - y[a]) * (px - x[a]):
                    h = back[t + i]
                    break
            else:
                return t

    def flip(self, h: int) -> None:
        """Turn a side round: from now on it joins the two corners that were opposite to it."""
        start, back, mark, flow, limit = self.start, self.back, self.mark, self.flow, self.limit
        g = back[h]
        h1, h2 = (h + 1, h - 1) if h % 3 == 1 else (h + 1, h + 2) if h % 3 == 0 else (h - 2, h - 1)
        g1, g2 = (g + 1, g - 1) if g % 3 == 1 else (g + 1, g + 2) if g % 3 == 0 else (g - 2, g - 1)
        self.at[start[h]], self.at[start[g]] = h, g
        start[h1], start[g1] = start[g2], start[h2]
        if flow:
            flow[h], flow[g], shut = flow[g1], flow[h1], not limit[h]
            flow[g1] = flow[h] + flow[h2]
            flow[h1] = -flow[g1]
            limit[h], limit[g] = limit[g1], limit[h1]
            limit[h1] = limit[g1] = 0 if shut else self.length(start[h1], start[g1])
        for here, there in ((h, g1), (g, h1)):
            far = back[here] = back[there]
            mark[here] = mark[there]
            if far >= 0:
                back[far] = here
        back[h1], back[g1] = g1, h1
        mark[h1] = mark[g1] = 0

    def side(self, a: int, b: int) -> int | None:
        """The side from one point to another, if there is one."""
        start, back = self.start, self.back
        if a < 3:                           # nothing goes all round these
            h = self.side(b, a)
            return None if h is None else back[h]
        h = first = self.at[a]
        while True:
            if start[h + 1 if h % 3 < 2 else h - 2] == b:
                return h
            h = back[h - 1 if h % 3 else h + 2]
            if h == first:
                return None

    def join(self, a: int, b: int, mark: int) -> bool:
        """Make the line from one point to another a side, or several, one after the
        other, with this mark. A line that has a mark and is crossed gets a corner
        there. Twice the same outline along a side is none. Once something runs through
        the triangles, what each of them is inside of stays. False if that is in the way."""
        x, y, start, back = self.x, self.y, self.start, self.back
        todo = [(a, b, mark)]
        while todo:
            a, b, m = todo.pop()
            if a == b or not m:
                continue
            ax, ay = x[a], y[a]
            dx, dy = x[b] - ax, y[b] - ay
            h = self.at[a]
            while True:                     # round a, to the triangle that b is in or behind
                q, r = start[h + 1 if h % 3 < 2 else h - 2], start[h - 1 if h % 3 else h + 2]
                if q == b:
                    self._set(h, m)
                    break
                qx, qy = x[q] - ax, y[q] - ay
                left = dx * qy - dy * qx
                if left == 0 and dx * qx + dy * qy > 0:
                    todo += ((q, b, m), (a, q, m))
                    break
                if left < 0 and dx * (y[r] - ay) - dy * (x[r] - ax) > 0:
                    if not self._cross(a, b, m, h + 1 if h % 3 < 2 else h - 2, todo):
                        return False
                    break
                h = back[h - 1 if h % 3 else h + 2]
        return True

    def _set(self, h: int, m: int) -> None:
        self.mark[h] = self.mark[self.back[h]] = self.mark[h] | m if m == KEEP else self.mark[h] ^ m

    def _cross(self, a: int, b: int, m: int, h: int, todo: list[tuple[int, int, int]]) -> bool:
        """Clear the way from a to b, over side h first. Or say what is `todo` instead.
        False if neither can be."""
        x, y, start, back, mark = self.x, self.y, self.start, self.back, self.mark
        ax, ay = x[a], y[a]
        dx, dy = x[b] - ax, y[b] - ay
        over = []
        while True:
            u, v = start[h], start[back[h]]
            if mark[h]:
                ux, uy = x[v] - x[u], y[v] - y[u]
                up, down = (x[u] - ax) * uy - (y[u] - ay) * ux, dx * uy - dy * ux
                here = ax + _round(dx * up, down), ay + _round(dy * up, down)
                n = self.number.get(here)
                if not self.flow:
                    old, mark[h], mark[back[h]] = mark[h], 0, 0
                    n = self.add(*here)
                    todo += ((u, n, old), (n, v, old))
                elif n not in (u, v):
                    n = self.split(h, *here) if mark[h] == KEEP else None
                    if n is None:
                        return False
                todo += ((n, b, m), (a, n, m))
                return True
            over.append((u, v))
            g = back[h]
            g1, g2 = (g + 1, g - 1) if g % 3 == 1 else (g + 1, g + 2) if g % 3 == 0 else (g - 2, g - 1)
            s = start[g2]
            if s == b:
                break
            left = dx * (y[s] - ay) - dy * (x[s] - ax)
            if left == 0:
                todo += ((s, b, m), (a, s, m))
                return True
            h = g1 if left > 0 else g2
        # The nearest first. One that cannot be turned round yet can be after others were.
        while over:
            u, v = over.pop(0)
            h = self.side(u, v)
            g = back[h]
            r, s = start[h - 1 if h % 3 else h + 2], start[g - 1 if g % 3 else g + 2]
            rx, ry = x[s] - x[r], y[s] - y[r]
            if (rx * (y[u] - y[r]) - ry * (x[u] - x[r])) * (rx * (y[v] - y[r]) - ry * (x[v] - x[r])) >= 0:
                over.append((u, v))
                continue
            self.flip(h)
            sides = [dx * (y[p] - ay) - dy * (x[p] - ax) for p in (r, s)]
            if sides[0] * sides[1] < 0:
                over.append((r, s) if sides[0] < 0 else (s, r))
        self._set(self.side(a, b), m)
        return True

    def fill(self) -> None:
        """Find out what each triangle is inside of: every outline that has to be
        crossed to get there."""
        back, mark = self.back, self.mark
        kind: list = [None] * (len(self.start) // 3)
        todo = [self.at[0] // 3]
        kind[todo[0]] = 0
        while todo:
            t = todo.pop()
            for h in (3 * t, 3 * t + 1, 3 * t + 2):
                there = back[h] // 3
                if there >= 0 and kind[there] is None:
                    kind[there] = kind[t] ^ mark[h]
                    todo.append(there)
        self.kind = kind


def _round(a: int, b: int) -> int:
    """a / b as the nearest whole number."""
    return (2 * a + b) // (2 * b) if b > 0 else (-2 * a - b) // (-2 * b)
