#!/usr/bin/env python3
"""Tests for _geom.py, and for the width measured by power_paths.py.

    python3 scripts/build/test_geom.py  (no KiCad needed)
"""

from __future__ import annotations

import math
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _geom as g  # noqa: E402
import power_paths  # noqa: E402
from power_paths import narrowest  # noqa: E402

failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


R = (50.0, 30.0, 60.0, 40.0)
FULL = [(1, 1), (99, 1), (99, 79), (1, 79)]
CARVED = [(1, 1), (99, 1), (99, 79), (1, 79), (1, 30), (50, 30), (50, 40),
          (60, 40), (60, 30), (1, 30)]
INNER = (R[0] + 1e-3, R[1] + 1e-3, R[2] - 1e-3, R[3] - 1e-3)


def rect(x1, y1, x2, y2):
    return [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]


def turned(turn):
    """What turns an outline by so many degrees."""
    c, s = math.cos(math.radians(turn)), math.sin(math.radians(turn))
    return lambda ring: [(x * c - y * s, x * s + y * c) for x, y in ring]


def hole_tests() -> None:
    def hole(name, x, y, d, x2=None, y2=None):
        return name, (x, y), (x if x2 is None else x2, y if y2 is None else y2), d / 2

    a, b = hole("A", 10, 10, 1.0), hole("B", 11.4, 10, 0.4)
    got = g.close_holes([a, b], 0.75)
    check("two holes are measured wall to wall", len(got) == 1 and abs(got[0][0] - 0.7) < 1e-9
          and {got[0][1], got[0][2]} == {"A", "B"}, str(got))
    check("a pair at the limit or over it is not close", not g.close_holes([a, b], 0.7 - 1e-9))
    over = g.close_holes([a, hole("C", 10.2, 10.1, 0.4)], 0.2)
    check("a hole inside another comes out negative", len(over) == 1 and over[0][0] < 0, str(over))
    # a wide hole that starts further right than its neighbour, and a neighbour
    # far away in between: the sweep must not stop at the first
    row = [hole("big", 20, 10, 8.0), hole("far", 17, 40, 0.3), hole("near", 24.3, 10, 0.3)]
    check("a pair is found past a hole that lies between them in x",
          [{n, m} for _d, n, m, _at in g.close_holes(row, 0.2)] == [{"big", "near"}],
          str(g.close_holes(row, 0.2)))
    slot = hole("slot", 0, 0, 1.0, 10, 0)
    got = g.close_holes([slot, hole("mid", 5, 0.9, 0.4)], 0.25)
    check("a slot is measured along its whole length, not at its ends",
          len(got) == 1 and abs(got[0][0] - 0.2) < 1e-9, str(got))
    check("... written right to left too",
          len(g.close_holes([hole("slot", 10, 0, 1.0, 0, 0), hole("mid", 5, 0.9, 0.4)], 0.25)) == 1)
    got = g.close_holes([hole(n, x, 0, 0.4) for n, x in (("a", 0), ("b", 0.55), ("c", 1.0))], 0.2)
    check("the nearest pair comes first", [{n, m} for _d, n, m, _at in got] == [{"b", "c"}, {"a", "b"}], str(got))

    check("distance of two segments that cross is 0", g.seg_seg_dist((0, 0), (10, 10), (0, 10), (10, 0)) == 0)
    check("... of two in one line, end to end", abs(g.seg_seg_dist((0, 0), (1, 0), (3, 0), (9, 0)) - 2) < 1e-9)
    check("... of two points", abs(g.seg_seg_dist((0, 0), (0, 0), (3, 4), (3, 4)) - 5) < 1e-9)


def width_tests() -> None:
    def bar(width, turn):
        """A bar six times as long as it is wide, and a pad across each end of it."""
        return [turned(turn)(rect(a * width, -width / 2, b * width, width / 2)) for a, b in ((-3, 3), (-3, -2.5), (2.5, 3))]

    reads = {}
    for width in (0.5, 1.0, 2.5):
        for turn in (0, 20, 45, 77, 90):
            whole, one, other = bar(width, turn)
            mm, _at = narrowest({"F": [whole]}, [], [("F", [one])], [("F", [other])], 2 * width)
            reads[width, turn] = round(mm / width, 2)
    check("a strip of copper reads its width, whichever way it runs",
          all(0.99 <= r <= 1.01 for r in reads.values()), str(reads))

    ends = [("F", [rect(0, 0, 2, 10)])], [("F", [rect(28, 0, 30, 10)])]

    def across(want, *shapes, joints=(), **more):
        return narrowest({"F": list(shapes), **more}, list(joints), *ends, want)

    left, right = rect(0, 0, 14, 10), rect(16, 0, 30, 10)
    neck = [(0, 0), (14.8, 0), (14.8, 7), (15.2, 7), (15.2, 0), (30, 0), (30, 10), (15.2, 10),
            (15.2, 7.4), (14.8, 7.4), (14.8, 10), (0, 10)]
    check("a whole plate has what is asked for", across(3.0, rect(0, 0, 30, 10)) == (3.0, []))
    mm, at = across(3.0, neck)
    check("a plate pinched to 0.4 mm has 0.4", 0.395 < mm < 0.405, str(mm))
    check("... and the place is named", len(at) == 1 and math.dist(at[0][1:], (15, 7.2)) < 0.5, str(at))
    mm, at = across(7.0, [(0, 0), (14, 0), (14, 2), (16, 2), (16, 0), (30, 0), (30, 10), (16, 10), (16, 7), (14, 7),
                          (14, 10), (0, 10)])
    check("... a wide one by its middle", abs(mm - 5) < 0.05 and len(at) == 1 and 12 < at[0][1] < 16
          and abs(at[0][2] - 4.5) < 0.5, f"{mm} {at}")
    check("a gap of 0.1 mm across it leaves nothing",
          across(3.0, rect(0, 0, 14.95, 10), rect(15.05, 0, 30, 10))[0] == 0)
    slit = [(0, 0), (30, 0), (30, 10), (15, 10), (15, 4), (15, 10), (0, 10)]
    check("a cut of no width, as KiCad draws its holes, is no gap", across(8.0, slit)[0] == 8.0)
    holed = [(0, 0), (30, 0), (30, 10), (15, 10), (15, 6), (16, 5), (15, 4), (14, 5), (15, 6), (15, 10), (0, 10)]
    got = [round(across(13.0, ring)[0], 2) for ring in (slit, holed)]
    check("... and no edge where the narrowest place ends", got == [10.0, 8.0], str(got))
    # The two halves on the front are joined over the back only, by a pair of
    # vias for each millimetre asked for.
    way = {"B": [rect(10, 0, 20, 10)]}
    for n in (1, 3):
        vias = [(x, 2.0 + 2 * k, 0.3, ["F", "B"]) for k in range(n) for x in (12.0, 18.0)]
        mm, _at = across(6.0, left, right, joints=vias, **way)
        check(f"{n} via(s) of 0.3 mm carry {n} times pi x 0.3", 0.85 < mm / (n * math.pi * 0.3) < 1.15, str(mm))
    check("and without a via nothing gets across", across(6.0, left, right, **way)[0] == 0)

    # A plate on each side that reaches past the vias on all sides, and vias that
    # share the copper round them: twice the way from the first to the last of a
    # row, or the outline of a square of them, and once round a hole.
    def crowd(want, spots, turn=0.0, drill=0.3):
        put = turned(turn)
        return narrowest({"F": [put(rect(-11, -6, 7, 6))], "B": [put(rect(-7, -6, 11, 6))]},
                         [(*put([p])[0], drill, ["F", "B"]) for p in spots],
                         [("F", [put(rect(-10.8, -5.8, -10, 5.8))])], [("B", [put(rect(10, -5.8, 10.8, 5.8))])], want)

    def square(n, pitch, x0=0.0):
        return [(x0 + pitch * i, pitch * j) for i in range(n) for j in range(n)]
    round_ = math.pi * 0.3
    for name, spots, true in (
            ("four in a square", square(2, 0.5), 2.0 + round_),
            ("nine in a square", square(3, 0.5), 4.0 + round_),
            ("five in a row that nearly touch", [(0.32 * k, 0) for k in range(5)], 2 * 4 * 0.32 + round_),
            ("four in a square, and four more elsewhere", square(2, 0.5, -3) + square(2, 0.5, 2.5), 2 * (2.0 + round_)),
            ("four that are far apart", square(2, 1.2), 4 * round_)):
        got = [round(crowd(more * true, spots, turn)[0] / true, 3) for turn, more in ((0, 1.3), (25, 1.15))]
        check(f"vias share the copper round them: {name}", all(0.99 < r < 1.02 for r in got), f"{got} of {true:.2f} mm")
        check("... and that much is enough", crowd(true, spots)[0] >= power_paths.ENOUGH * true)
    true = 4.0 + math.pi * 0.2              # smaller than the grid's step, which must not matter
    got = [round(crowd(1.25 * true, square(3, 0.5), turn, 0.2)[0] / true, 3) for turn in (0, 25)]
    check("... also where they are holes of 0.2 mm", all(0.99 < r < 1.02 for r in got), f"{got} of {true:.2f} mm")
    mm, at = crowd(6.0, square(3, 0.5))
    check("... and the place is named", power_paths.places(at) == "(0.5, 0.5) on F, all round the 9 holes there", str(at))
    mm, at = crowd(3.1, square(1, 1) + [(0, 0.7), (0, 1.4)])
    check("vias that are too few are named, each of them", [p[0] for p in at] == ["in the hole"] * 3 and abs(mm - 3 * round_) < 0.01,
          f"{mm} {at}")
    # A path that has too few vias must not send it to a finer grid: that takes
    # twenty times as long and says the same.
    grids, real = [], power_paths._on_grid
    power_paths._on_grid = lambda *a: grids.append(a[-1]) or real(*a)
    crowd(3.1, square(1, 1) + [(0, 0.7), (0, 1.4)])
    power_paths._on_grid = real
    check("... and one look is enough for that", len(grids) == 1, str(grids))
    sheet, spot = rect(-20, -12, 20, 12), rect(-0.5, -1, 0.5, 1)
    mm, at = narrowest({"F": [sheet]}, [], [("F", [spot])], [("F", [rect(12, -8, 15, 8)])], 7.0)
    check("a pad in the middle of a wide sheet has the copper all round it", abs(mm - 6) < 0.05
          and power_paths.places(at) == "(0.0, 0.0) on F, all round the pad there", f"{mm} {at}")

    # Twelve strips of 0.2 mm between two bars, as copper comes out between two
    # rows of holes. Each reads a little narrow, and all twelve would.
    def comb(turn: float) -> tuple[list, list, list]:
        return tuple([turned(turn)(ring) for ring in rings] for rings in (
            [rect(-1.5, 0, 3.5, 4.6), *(rect(0, 0.2 + 0.4 * k, 2, 0.4 + 0.4 * k) for k in range(11))],
            [rect(-1.5, 0, -0.7, 4.6)], [rect(2.7, 0, 3.5, 4.6)]))

    for share, enough in ((1.0, True), (0.7, False), (0.3, False)):
        got = {}
        for turn in (0, 5, 20, 35, 55, 80):
            whole, one, other = comb(turn)
            want = 2.4 / share
            got[turn] = narrowest({"F": whole}, [], [("F", one)], [("F", other)], want)[0]
        check(f"twelve thin strips with {share:.0%} of the width asked for are {'' if enough else 'not '}enough, "
              f"whichever way they run, and read about what they are",
              all((r >= power_paths.ENOUGH * want) == enough and 0.97 < r / 2.4 < 1.03 for r in got.values()), str(got))
    # Plates full of holes. What is narrowest there is the shortest chain of gaps
    # from the one side to the other, by way of the holes.
    some, reads = random.Random(4), []
    for _ in range(8):
        wide, turn = some.uniform(3, 7), some.uniform(0, 180)
        holes = []
        for _hole in range(30):
            x, y, r = some.uniform(4, 9), some.uniform(0, wide), some.choice((0.3, 0.5, 0.8))
            if r + 0.2 < y < wide - r - 0.2 and all(math.dist((x, y), h[:2]) > r + h[2] + 0.2 for h in holes):
                holes.append((x, y, r))
        chain = {h: h[1] - h[2] for h in holes}
        left, true = set(holes), wide
        while left:
            h = min(left, key=chain.get)
            left.discard(h)
            true = min(true, chain[h] + wide - h[1] - h[2])
            chain.update({o: min(chain[o], chain[h] + math.dist(h[:2], o[:2]) - h[2] - o[2]) for o in left})
        rings = [[(x + r * math.cos(k / 24 * math.tau), y + r * math.sin(k / 24 * math.tau)) for k in range(24)]
                 for x, y, r in holes]
        whole, one, other, *rings = (turned(turn)(ring) for ring in (
            rect(0, 0, 13, wide), rect(0.1, 0.1, 1.5, wide - 0.1), rect(11.5, 0.1, 12.9, wide - 0.1), *rings))
        mm, _at = narrowest({"F": [whole, *rings]}, [], [("F", [one])], [("F", [other])], 1.3 * true)
        reads.append(round(mm / true, 3))
    check("a plate full of holes reads what its shortest chain of gaps is", all(0.98 < r < 1.08 for r in reads), str(reads))
    lame = []
    for step in (0.15, 0.1, 0.05):          # many points lie on the edge of a strip
        grid = power_paths.Grid({"F": comb(0)[0]}, step)
        lame += [grid.at(n) for n in grid.within("F", lambda _x, _y: True, (-2, -1, 4, 5))
                 for t in grid.sides(n) if -t not in grid.sides(n + t)]
    check("a way from one point to the next is one back too", not lame, str(lame[:3]))
    thread = [(0, 0), (14, 0), (14, 5), (16, 5), (16, 0), (30, 0), (30, 10), (16, 10), (16, 5.1), (14, 5.1),
              (14, 10), (0, 10)]
    check("a thread of 0.1 mm is a way, if a thin one", 0.05 < across(3.0, thread)[0] < 0.2, str(across(3.0, thread)))

    # A plane is looked at where it is narrow: here between the two rows of
    # holes across it, and around its pads. The holes elsewhere lead nowhere.
    holes = [rect(x, y, x + 0.8, y + 0.8) for x in range(20, 100, 10) for y in range(5, 80, 10)]
    row = [rect(60, y, 60.8, y + 1.0) for y in (k * 1.5 for k in range(54))]
    pads = [("F", [rect(2, 38, 4, 42)])], [("F", [rect(116, 38, 118, 42)])]
    plate = [rect(0, 0, 120, 81), *(r for r in holes if r[0][0] != 60), *row]
    mm, _at, _strips, points = power_paths._on_grid({"F": plate}, [], *pads, 3.0, 0.15)
    whole = len(power_paths.Grid({"F": plate}, 0.15).known)
    check("a wide plane has what is asked for, and most of it is never walked through",
          mm == 3.0 and points < whole / 8, f"{mm} mm, {points} points of {whole}")
    most, power_paths.TOO_MANY = power_paths.TOO_MANY, points - 1
    try:
        narrowest({"F": plate}, [], *pads, 3.0)
        said = ""
    except ValueError as exc:
        said = str(exc)
    power_paths.TOO_MANY = most
    check("... and where that is too much, it says so and does not start", "nearer to each other" in said, said)
    # Two such planes, and vias from the one to the other.
    plane, pads = [rect(0, 0, 44, 30)], ([("F", [rect(15, 11, 18, 14)])], [("B", [rect(26, 16, 29, 19)])])

    def planes(spots):
        return power_paths._on_grid({"F": plane, "B": plane}, [(x, y, 0.3, ["F", "B"]) for x, y in spots], *pads, 7.0, 0.15)
    edge = [(2 + 4 * i, 2) for i in range(11)]
    everywhere, along, few = planes([(x, y + 4 * j) for x, y in edge for j in range(7)]), planes(edge), planes(edge[:6])
    check("vias along the edges of two planes are not walked to where the others are enough",
          everywhere[0] == 7.0 and everywhere[3] < along[3] / 3, f"{everywhere} {along}")
    check("... and count where there are no others", along[0] == 7.0 and abs(few[0] - 6 * round_) < 0.01, f"{along} {few}")
    # Between these notches the copper is as wide as asked for, and a cut through
    # it may run where the rooms on both sides only touch at a corner.
    grid = power_paths.Grid({"F": [[(0, 0), (11, 0), (11, 5), (12, 5), (12, 0), (22, 0), (22, 12), (9.22, 12), (9.22, 6.88),
                                    (8.22, 6.88), (8.22, 12), (0, 12)]]}, 0.15)
    rooms = power_paths.Rooms(grid, 1.5, [], [])
    apart = [grid.at(n) for n in grid.within("F", lambda _x, _y: True, (0, 0, 22, 12)) for t in grid.sides(n)
             if None not in (rooms.room(n), rooms.room(n + t)) and rooms.room(n) != rooms.room(n + t)]
    check("two points side by side are in the same room, if both are in one", not apart, str(apart))


def string_tests() -> None:
    """How wide the narrowest place is where it bends: round vias and pads, near
    an edge or a cut-out. It is as long as a string that is pulled tight there."""
    plate, back, far, round_ = rect(0, 0, 9, 7), rect(-4, -4, 9, 7), rect(6, 4, 8, 6), math.pi * 0.3

    def reads(true, front, vias, start, end, behind=(), drill=0.3, turns=(0, 25), ask=(1.0, 1.3)):
        """What is read, as a part of what is true, for copper that is turned and more asked for."""
        got = []
        for turn, more in ((t, m) for t in turns for m in ask):
            put = turned(turn)
            mm, at = narrowest({"F": [put(r) for r in front], "B": [put(r) for r in behind]},
                               [(*put([v])[0], drill, ["F", "B"]) for v in vias], [("F", [put(start)])],
                               [("B" if behind and end is far else "F", [put(end)])], more * true)
            got.append(round(mm / true, 3))
        return got, at

    def group(n, pitch, gap):
        return [(gap + 0.15 + i * pitch, gap + 0.15 + j * pitch) for i in range(n) for j in range(n)]
    neck = [(-8, -6), (-0.25, -6), (-0.25, -1), (0.25, -1), (0.25, -6), (8, -6),
            (8, 6), (0.25, 6), (0.25, 1), (-0.25, 1), (-0.25, 6), (-8, 6)]
    for name, true, *what, more in (
            ("four vias in the corner of a plate", 2 * 0.8 + 2 * 0.45 + round_ / 4, [plate], group(2, 0.8, 0.3), far, far,
             {"behind": [back]}),
            ("nine vias in the corner of a plate", 2 * 1.2 + 2 * 0.55 + round_ / 4, [plate], group(3, 0.6, 0.4), far, far,
             {"behind": [back]}),
            ("five vias along the edge of a plate", 2.0 + 2 * 0.4 + round_ / 2, [plate], [(2 + 0.5 * k, 0.4) for k in range(5)],
             far, far, {"behind": [back]}),
            ("five vias along a slot", 2.0 + 2 * 0.4 + round_ / 2, [plate, rect(1, 2, 5, 2.6)],
             [(2 + 0.5 * k, 3.0) for k in range(5)], far, far, {"behind": [back]}),
            # up from the slot, round the first and the last of them, and back to the slot's corner
            ("three vias beside the end of a slot", 0.4 + round_ / 4 + 1.0 + 0.2741 + 0.3742, [plate, rect(1, 2, 3.05, 2.6)],
             [(2 + 0.5 * k, 3.0) for k in range(3)], far, far, {"behind": [back]}),
            ("a pad in the corner of a plate", 0.3 + 3.0 + 1.0 + 0.3, [plate], [], rect(0.3, 0.3, 3.3, 1.3), far, {}),
            ("a neck with a plated hole in it that leads nowhere", 2.0, [neck], [(0, 0)], rect(-8, -6, -7, 6), rect(7, -6, 8, 6),
             {"behind": [rect(-2, -2, 2, 2)], "drill": 1.8, "turns": (0, 20, 45, 70), "ask": (1.3,)})):
        got, _at = reads(true, *what, **more)
        check(f"{name}: read as wide as it is", all(0.99 < r < 1.01 for r in got), f"{got} of {true:.2f} mm")
    # Four vias that reach into the pad by a hair. They take from it, and there
    # is less copper around the four of them on the back than around the pad.
    true = 4 * math.hypot(0.73, 0.73) + math.pi * 0.5
    got, at = reads(true, [rect(-4, -4, 4, 4)], [(0, 0.73), (0, -0.73), (0.73, 0), (-0.73, 0)], rect(-0.5, -0.5, 0.5, 0.5), far,
                    behind=[rect(-4, -4, 9, 7)], drill=0.5)
    check("vias that a pad only just reaches take from it straight", all(0.99 < r < 1.01 for r in got)
          and power_paths.places(at) in [f"({x}, {y}) on B, all round the 4 holes there" for x in ("0.0", "-0.0")
                                         for y in ("0.0", "-0.0")], f"{got} {at}")
    thin = {}
    for step in (0.15, 0.1):
        for turn in (0, 10, 30, 45, 77):
            put = turned(turn)
            strip = [(-2, 0), (0, 0), (0, 0.6), (2, 0.6), (2, 0), (4, 0), (4, 2), (2, 2), (2, 0.8), (0, 0.8), (0, 2), (-2, 2)]
            thin[step, turn] = round(power_paths._on_grid(
                {"F": [put(strip)]}, [], [("F", [put(rect(-1.8, 0.2, -1, 1.8))])], [("F", [put(rect(3, 0.2, 3.8, 1.8))])],
                1.5, step)[0] / 0.2, 3)
    check("a strip that is hardly wider than the grid's step reads its width", all(0.99 < r < 1.01 for r in thin.values()),
          str(thin))

    def pulled(path, pins, closed=False):
        end = 0 if closed else power_paths.FIXED
        line = power_paths._pulled([(*path[0], end), *((*p, 0) for p in path[1:-1]), (*path[-1], end)], sorted(pins), closed)
        return round(power_paths._long(line + line[:closed]), 3)
    # The pins: x, y, and on which side of the string, 1 left and -1 right.
    path, around = [(0, 0), (3, -2), (7, 2), (10, 0)], [(-1, -1), (1.5, -1), (2, 2), (2.5, -1), (5, -1), (5, 5), (-1, 5)]
    got = [pulled(path, [(3, -1, 1), (7, 1, -1), (5, 5, 1), (5, -5, -1)]), pulled(path, [(3, -3, -1), (7, 3, 1)]),
           pulled(around, [(0, 0, 1), (4, 0, 1), (4, 4, 1), (0, 4, 1), (2, 1, -1)], True)]
    want = [round(2 * math.hypot(3, 1) + math.hypot(4, 2), 3), 10.0, round(2 * math.hypot(2, 1) + 12, 3)]
    check("a string pulled tight lies on the pins that hold it, and on no others", got == want, f"{got}, not {want}")


def walk_tests() -> None:
    """What must not hide the narrowest place: other narrow places before it, and
    holes that lead nowhere. And how often the copper is walked through for that."""
    circle = [(math.cos(math.tau * k / 16), math.sin(math.tau * k / 16)) for k in range(16)]

    # A grid counts thin ways too narrow, and more so than a wide one. So it is
    # stuck at the ten strips of 1.6 mm in all, or not, by where they lie on it.
    got = []
    for y0 in (0.42, 0.44, 0.47):
        whole = [(0, 0), (4, 0), (4, y0), (4.6, y0), (4.6, 0), (9, 0), (9, 1), (9.5, 1), (9.5, 0), (14, 0), (14, 6), (9.5, 6),
                 (9.5, 2), (9, 2), (9, 6), (4.6, 6), (4.6, y0 + 4.3), (4, y0 + 4.3), (4, 6), (0, 6)]
        slots = [rect(4, y0 + 0.46 * k - 0.3, 4.6, y0 + 0.46 * k) for k in range(1, 10)]
        got.append(round(narrowest({"F": [whole, *slots]}, [], [("F", [rect(0.5, 0.5, 3, 5.5)])],
                                   [("F", [rect(10.5, 0.5, 13.5, 5.5)])], 1.6)[0], 3))
    check("ten strips of 0.16 mm side by side do not hide a neck of 1.0 mm behind them", got == [1.0] * 3, str(got))
    # A level neck of 0.40 mm, and an upright one of 0.48 mm that a grid takes for
    # the narrower one.
    got = []
    for y0, x0 in ((1.013, 6.017), (1.052, 6.068)):
        whole = [(0, 0), (4, 0), (4, y0), (5, y0), (5, 0), (9, 0), (9, 4), (x0 + 0.48, 4), (x0 + 0.48, 5), (9, 5), (9, 9),
                 (5, 9), (5, 5), (x0, 5), (x0, 4), (5, 4), (5, y0 + 0.4), (4, y0 + 0.4), (4, 4), (0, 4)]
        got.append(round(narrowest({"F": [whole]}, [], [("F", [rect(0.5, 0.5, 3, 3)])], [("F", [rect(6.5, 6, 8.5, 8.5)])],
                                   0.5)[0], 3))
    check("... nor a neck of 0.48 mm one of 0.40 mm", got == [0.4] * 2, str(got))

    # Two slots point at a plated hole, with 1.6 mm from tip to tip. On the back it
    # goes to a pour full of others' clearances that ends there: no way round.
    front = [(-8, -4), (-0.1, -4), (-0.1, -0.8), (0.1, -0.8), (0.1, -4), (8, -4), (8, 4), (0.1, 4), (0.1, 0.8), (-0.1, 0.8),
             (-0.1, 4), (-8, 4)]
    pour = [rect(-5.7, -5.7, 5.7, 5.7), *([(x + 0.45 * c, y + 0.45 * s) for c, s in circle] for x, y in (
        (1.27 * i - 4.445, 1.27 * j - 4.445) for i in range(8) for j in range(8)) if max(abs(x), abs(y)) > 1)]
    got = [round(narrowest({"F": [front], "B": pour}, [(0, 0, 1.3, ["F", "B"])], [("F", [rect(-7, -1, -5, 1)])],
                           [("F", [rect(5, -1, 7, 1)])], want)[0], 3) for want in (1.84, 2.08)]
    check("a hole into a pour that ends there is no way round, however much there is of it", got == [1.6] * 2, str(got))

    # A neck of 1 mm, and vias beside it that lead nowhere, or round it.
    neck = [(0, 0), (9, 0), (9, 3), (9.5, 3), (9.5, 0), (20, 0), (20, 8), (9.5, 8), (9.5, 4), (9, 4), (9, 8), (0, 8)]
    ends = [("F", [rect(0.5, 1, 1.5, 7)])], [("F", [rect(18.5, 1, 19.5, 7)])]
    before, after = ([(x + k, 0.6, 0.3, ["F", "B"]) for k in range(4)] for x in (3, 12))
    made, real = [], power_paths.Walk.__init__
    power_paths.Walk.__init__ = lambda self, *a, **k: made.append(1) or real(self, *a, **k)
    got = {}
    for name, back, vias in (("no", [], []), ("dead", [rect(2, 0, 8, 2)], before), ("round", [rect(2, 0, 16, 2)], before + after)):
        made.clear()
        got[name] = round(narrowest({"F": [neck], "B": back}, vias, *ends, 2.0)[0], 2), len(made)
    power_paths.Walk.__init__ = real
    check("copper that is too narrow is walked through once, and again only where vias lead round the place",
          got == {"no": (1.0, 1), "dead": (1.0, 1), "round": (2.0, 2)}, str(got))
    most, power_paths.ROUNDS = power_paths.ROUNDS, 1
    said = ""
    try:
        narrowest({"F": [neck]}, [], *ends, 2.0)
    except ValueError as exc:
        said = str(exc)
    power_paths.ROUNDS = most
    check("... and it gives up at some point, which is no pass", "not certain which is the narrowest, 1.00 mm" in said, said)

    # Between two lines of the grid, 0.05 mm apart, there is room for this pad.
    y = 100 * 0.05 * math.sqrt(3) / 2
    thin, said = ("F", [rect(3, y - 0.004, 4, y + 0.004)]), []
    for one, other in (([thin], ends[1]), (ends[0], [thin]), (ends[0], ends[1])):
        try:
            said.append(narrowest({"F": [rect(0, 0, 20, 8)]}, [], one, other, 2.0)[0])
        except ValueError as exc:
            said.append(str(exc))
    check("a pad that no point of the grid lies on is named, on either end",
          said == ["a pad is too small for the grid this measures with"] * 2 + [2.0], str(said))
    # The wall of the hole is 0.15 mm from the pad, and its copper 0.1 mm.
    pad, over = rect(-1, -1, 1, 1), rect(1.1, -1, 2.5, 1)
    got = [narrowest({"F": [pad, *more], "B": [rect(-1, -1, 9, 1)]}, [(x, 0, 0.6, ["F", "B"])], [("F", [pad])],
                     [("B", [rect(8, -1, 9, 1)])], 1.5)[0] for x, more in ((1.45, [over]), (1.25, []))]
    check("a hole that a pad does not reach takes nothing from it, one that it does takes from it", got == [0, 1.5], str(got))

    # Every side of the grid from copper that is walked through into a room is a
    # door, also where it is as long as the way to the room to the last bit but one.
    shut, sides = [], 0
    for w, h, x, y, step, want in ((3.1, 3.5, 1.3, 1.6, 0.1, 0.9), (3.2, 3.5, 1.3, 1.5, 0.15, 0.7), (3.3, 3.5, 1.5, 1.3, 0.1, 0.6)):
        grid = power_paths.Grid({"F": [rect(0, 0, w, h), rect(x, y, x + 0.5, y + 0.5)]}, step)
        rooms = power_paths.Rooms(grid, want, [("F", (0.5, 0.5, 1, 1)), ("F", (w - 1, h - 1, w - 0.5, h - 0.5))], [])
        doors = {(n, room): many for room, at in rooms.doors().items() for n, many in at.items()}
        for n in grid.within("F", lambda _x, _y: True, (0, 0, w, h)):
            into = [rooms.room(n + t) for t in grid.sides(n)] if rooms.room(n) is None and rooms.in_use(n) else []
            sides += len(into) - into.count(None)
            shut += [grid.at(n) for room in set(into) - {None} if doors.get((n, room)) != into.count(room)]
    check("every way into a room is a door", sides > 100 and not shut, f"{sides} sides, no door at {shut[:3]}")


def outline_tests() -> None:
    box = [(0, 0), (10, 0), (10, 10), (0, 10)]

    def at(dx, dy, size=10):
        return [(x * size / 10 + dx, y * size / 10 + dy) for x, y in box]

    ell = [(0, 0), (20, 0), (20, 20), (10, 20), (10, 10), (0, 10)]
    for name, other, want in (
            ("that overlap", at(5, 5), True), ("that share an edge", at(10, 0), True),
            ("that share a corner", at(10, 10), True), ("that share part of an edge", at(10, 5), True),
            ("one inside the other", at(2, 2, 3), True), ("that are one and the same", at(0, 0), True),
            ("side by side, 0.01 apart", at(10.01, 0), False), ("corner to corner, apart", at(10.01, 10.01), False)):
        check(f"two outlines {name}: {'they meet' if want else 'they do not'}",
              g.polys_meet(box, other) is want and g.polys_meet(other, box) is want)
    check("an outline in the notch of an L does not meet it", not g.polys_meet(ell, at(1, 11, 5)))
    near = lambda got, want: all(abs(a - b) < 1e-6 for a, b in zip(got, want))  # noqa: E731
    check("the area of an L, and what a box leaves of it", near(g.area_left(ell, []), (300, 300))
          and near(g.area_left(ell, [at(10, 0)]), (300, 200))
          and near(g.area_left(ell, [at(-1, -1, 30), box]), (300, 0)), str(g.area_left(ell, [at(10, 0)])))
    check("... two that overlap are not counted twice", near(g.area_left(box, [at(5, 0), at(5, 5)]), (100, 50)))
    check("... only what is inside the board", near(g.area_left(at(5, 5), [], (0, 0, 10, 8)), (15, 15))
          and g.area_left(at(20, 0), [], (0, 0, 10, 10)) == (0.0, 0.0))
    whole, left = g.area_left([(0, 0), (10, 0), (0, 10)], [])
    check("... with a slanted side, near enough", abs(whole - 50) < 2.5 and left == whole, str(whole))
    check("sides that cross are found by their corners",
          g.crossed([(0, 0), (10, 10), (10, 0), (0, 10)]) == (1, 3) and g.crossed(ell) is None)
    check("a slanted edge that only touches a corner meets it",
          g.polys_meet(box, [(10, 10), (17.3, 2.7), (17.3, 17.3)]))


def main() -> int:
    hole_tests()
    width_tests()
    string_tests()
    walk_tests()
    outline_tests()

    check("pour covering the rect hits it (no vertex inside)", g.polygon_hits_rect(FULL, INNER))
    check("fractured pour carved round the rect does not", not g.polygon_hits_rect(CARVED, INNER))
    check("pour with the rect as an explicit hole does not",
          not g.polygon_hits_rect(FULL, INNER, holes=[[(50, 30), (60, 30), (60, 40), (50, 40)]]))
    check("pour with a hole elsewhere still hits",
          g.polygon_hits_rect(FULL, INNER, holes=[[(5, 5), (8, 5), (8, 8), (5, 8)]]))
    check("pour edge cutting a corner of the rect hits",
          g.polygon_hits_rect([(40, 20), (55, 20), (55, 35), (40, 35)], INNER))
    check("pour beside the rect does not", not g.polygon_hits_rect([(1, 1), (40, 1), (40, 79), (1, 79)], INNER))

    check("0.30 track, centreline 0.10 outside, hits", g.track_hits_rect((40, 29.9), (70, 29.9), 0.30, R))
    check("0.30 track, centreline 0.20 outside, misses", not g.track_hits_rect((40, 29.8), (70, 29.8), 0.30, R))
    check("track crossing the rect hits", g.track_hits_rect((45, 25), (65, 45), 0.2, R))
    check("track ending short of the rect misses", not g.track_hits_rect((40, 35), (49.0, 35), 0.2, R))
    d = g.seg_rect_distance((40, 20), (48, 28), R)
    check("diagonal distance to the corner", abs(d - 2 * 2 ** 0.5) < 1e-9, str(d))

    # Arc from (45,29) to (65,29) bulging UP through (55,33): chord is outside
    # the rect, the arc is inside it.
    check("chord of the arc misses", not g.track_hits_rect((45, 29), (65, 29), 0.2, R))
    pts = g.arc_points((45, 29), (55, 33), (65, 29), 0.01)
    check("arc itself hits", any(g.track_hits_rect(pts[i], pts[i + 1], 0.2, R) for i in range(len(pts) - 1)))
    check("arc ends where it should", abs(pts[-1][0] - 65) < 1e-6 and abs(pts[-1][1] - 29) < 1e-6, str(pts[-1]))
    check("arc passes through its midpoint", min(g.pt_seg_dist((55, 33), pts[i], pts[i + 1]) for i in range(len(pts) - 1)) < 0.011)
    pts = g.arc_points((45, 29), (55, 25), (65, 29), 0.01)
    check("arc bulging the other way misses",
          not any(g.track_hits_rect(pts[i], pts[i + 1], 0.2, R) for i in range(len(pts) - 1)))
    check("collinear 'arc' degrades to its points", g.arc_points((0, 0), (1, 0), (2, 0), 0.01) == [(0, 0), (1, 0), (2, 0)])

    # KiCad nm-scale shallow arc at large coordinates: must not wrap into a full
    # circle or suffer catastrophic cancellation.
    nm_pts = g.arc_points((150_000_000, 90_000_000), (150_500_000, 90_000_001),
                          (151_000_000, 90_000_000), 10_000)
    check("nm-scale shallow arc stays bounded and short",
          len(nm_pts) <= 10 and all(89_999_000 <= y <= 90_001_000 for _, y in nm_pts),
          f"len={len(nm_pts)}")

    # Major arc (>180 deg) going around the left side of the unit circle.
    maj = g.arc_points((0.70710678, 0.70710678), (-1.0, 0.0), (0.70710678, -0.70710678), 0.01)
    check("major arc (>180 deg) passes through (-1, 0) and stays on unit circle",
          min(g.pt_seg_dist((-1.0, 0.0), maj[i], maj[i + 1]) for i in range(len(maj) - 1)) < 0.011
          and all(abs((x * x + y * y) ** 0.5 - 1.0) < 1e-4 for x, y in maj),
          f"n={len(maj)}")

    # Arc crossing the -pi/+pi branch cut on the negative X axis.
    wrap = g.arc_points((-0.99, 0.141067), (-1.0, 0.0), (-0.99, -0.141067), 0.005)
    check("arc across -pi/+pi branch cut does not wrap the long way",
          len(wrap) < 30 and all(x < -0.98 for x, _ in wrap),
          f"n={len(wrap)}, max_x={max(x for x, _ in wrap):.3f}")

    pad = [(0, 0), (4, 0), (4, 2), (0, 2)]
    got = [round(g.ring_left(a, b, r, pad), 6) for a, b, r in (
        ((2, 1), (2, 1), 0.6), ((3.2, 1), (3.2, 1), 0.6), ((1, 1), (3, 1), 0.6), ((3.5, 1), (3.5, 1), 0.6),
        ((5, 1), (5, 1), 0.6), ((2, 1), (6, 1), 0.6))]
    check("ring round a hole: centred, off centre, a slot, over the edge, outside, a slot out of it",
          got == [0.4, 0.2, 0.4, -0.1, -1.6, -0.6], str(got))

    a = g.worst_collinear_deviation([(0, 0), (1, 0.5), (50, 0)])
    b = g.worst_collinear_deviation([(0, 0), (50, 0), (1, 0.5)])
    check("collinearity is order-independent", abs(a - b) < 1e-9, f"{a} vs {b}")
    check("near-collinear triple is ~0.5", abs(a - 0.5) < 0.01, str(a))

    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
