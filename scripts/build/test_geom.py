#!/usr/bin/env python3
"""Tests for _geom.py, for the width measured by power_paths.py, and for the
triangles that it measures with (_triangles.py).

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
from _triangles import COPPER, KEEP, Triangles  # noqa: E402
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


def circle(x, y, r, n=24):
    return [(x + r * math.cos(math.tau * k / n), y + r * math.sin(math.tau * k / n)) for k in range(n)]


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
    check("a strip of copper reads its width, whichever way it runs", set(reads.values()) == {1.0}, str(reads))

    ends = [("F", [rect(0, 0, 2, 10)])], [("F", [rect(28, 0, 30, 10)])]

    def across(want, *shapes, joints=(), **more):
        return narrowest({"F": list(shapes), **more}, list(joints), *ends, want)

    left, right = rect(0, 0, 14, 10), rect(16, 0, 30, 10)
    neck = [(0, 0), (14.8, 0), (14.8, 7), (15.2, 7), (15.2, 0), (30, 0), (30, 10), (15.2, 10),
            (15.2, 7.4), (14.8, 7.4), (14.8, 10), (0, 10)]
    check("a whole plate has what is asked for", across(3.0, rect(0, 0, 30, 10)) == (3.0, []))
    mm, at = across(3.0, neck)
    check("a plate pinched to 0.4 mm has 0.4", abs(mm - 0.4) < 1e-6, str(mm))
    check("... and the place is named", len(at) == 1 and math.dist(at[0][1:], (15, 7.2)) < 0.5, str(at))
    mm, at = across(7.0, [(0, 0), (14, 0), (14, 2), (16, 2), (16, 0), (30, 0), (30, 10), (16, 10), (16, 7), (14, 7),
                          (14, 10), (0, 10)])
    check("... a wide one by its middle", abs(mm - 5) < 1e-6 and len(at) == 1 and 14 <= at[0][1] <= 16
          and abs(at[0][2] - 4.5) < 0.01, f"{mm} {at}")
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
        check(f"{n} via(s) of 0.3 mm carry {n} times pi x 0.3", abs(mm / (n * math.pi * 0.3) - 1) < 1e-4, str(mm))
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
        check(f"vias share the copper round them: {name}", all(0.995 < r < 1.005 for r in got), f"{got} of {true:.2f} mm")
        check("... and that much is enough", crowd(true, spots)[0] >= power_paths.ENOUGH * true)
    true = 4.0 + math.pi * 0.2
    got = [round(crowd(1.25 * true, square(3, 0.5), turn, 0.2)[0] / true, 3) for turn in (0, 25)]
    check("... also where they are holes of 0.2 mm", all(0.995 < r < 1.005 for r in got), f"{got} of {true:.2f} mm")
    mm, at = crowd(6.0, square(3, 0.5))
    check("... and the place is named", power_paths.places(at) == "(0.5, 0.5) on F, all round the 9 holes there", str(at))
    mm, at = crowd(3.1, square(1, 1) + [(0, 0.7), (0, 1.4)])
    check("vias that are too few are named, each of them", [p[0] for p in at] == ["in the hole"] * 3 and abs(mm - 3 * round_) < 0.01,
          f"{mm} {at}")
    sheet, spot = rect(-20, -12, 20, 12), rect(-0.5, -1, 0.5, 1)
    mm, at = narrowest({"F": [sheet]}, [], [("F", [spot])], [("F", [rect(12, -8, 15, 8)])], 7.0)
    check("a pad in the middle of a wide sheet has the copper all round it", abs(mm - 6) < 1e-6
          and power_paths.places(at) == "(0.0, 0.0) on F, all round the pad there", f"{mm} {at}")

    # Twelve strips of 0.2 mm between two bars, as copper comes out between two rows of holes.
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
              all((r >= power_paths.ENOUGH * want) == enough and abs(r / 2.4 - 1) < 0.005 for r in got.values()), str(got))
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
        rings = [circle(*h) for h in holes]
        whole, one, other, *rings = (turned(turn)(ring) for ring in (
            rect(0, 0, 13, wide), rect(0.1, 0.1, 1.5, wide - 0.1), rect(11.5, 0.1, 12.9, wide - 0.1), *rings))
        mm, _at = narrowest({"F": [whole, *rings]}, [], [("F", [one])], [("F", [other])], 1.3 * true)
        reads.append(round(mm / true, 3))
    # (A hole of 24 corners is a hair smaller than the circle that they lie on.)
    check("a plate full of holes reads what its shortest chain of gaps is", all(0.995 < r < 1.025 for r in reads), str(reads))
    thread = [(0, 0), (14, 0), (14, 5), (16, 5), (16, 0), (30, 0), (30, 10), (16, 10), (16, 5.1), (14, 5.1),
              (14, 10), (0, 10)]
    check("a thread of 0.1 mm is a way, if a thin one", abs(across(3.0, thread)[0] - 0.1) < 1e-6, str(across(3.0, thread)))

    # Two planes, and vias from the one to the other.
    plane, pads = [rect(0, 0, 44, 30)], ([("F", [rect(15, 11, 18, 14)])], [("B", [rect(26, 16, 29, 19)])])
    edge = [(2 + 4 * i, 2, 0.3, ["F", "B"]) for i in range(11)]
    got = [narrowest({"F": plane, "B": plane}, vias, *pads, 7.0)[0] for vias in (edge, edge[:6])]
    check("vias far off, along the edge of two planes, count as well", got[0] == 7.0 and abs(got[1] - 6 * round_) < 0.001, str(got))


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
        check(f"{name}: read as wide as it is", all(0.995 < r < 1.005 for r in got), f"{got} of {true:.2f} mm")
    # Four vias round a pad of 1 x 1 mm, that reach into it by a hair or not quite. No
    # more leaves the pad than it is round, plus the hair, whether they lead on or not.
    got, at = {}, []
    for away, true in ((0.7529, 4.0), (0.73, 4.024)):
        for behind in ([rect(-4, -4, 9, 7)], [rect(-1, -1, 1, 1)]):
            got[away, len(got)], at = reads(true, [rect(-4, -4, 9, 7)], [(0, away), (0, -away), (away, 0), (-away, 0)],
                                            rect(-0.5, -0.5, 0.5, 0.5), rect(7, -4, 8, 6), behind=behind, drill=0.5)
    check("vias right beside a pad add nothing to what can leave it", all(0.993 < r < 1.005 for some in got.values() for r in some)
          and at[0][0] == "on F, all round the pad there", f"{got} {at}")


def thin_tests() -> None:
    """Many thin ways side by side, and small pads: a little too much for each is a lot for all."""
    def ribs(widths, first, pitch=0.65, slant=0.0, long=1.0):
        """Two plates and what joins them, the lowest so far from the plates' lower edge."""
        y, high, rings = 0.0001, first + pitch * (len(widths) - 1) + widths[-1] + slant + 0.5, []
        for k, wide in enumerate(widths):
            low = first + k * pitch
            rings.append([(4, y), (4 + long, y + slant * (k > 0)), (4 + long, low + slant), (4, low)])
            y = low + wide
        rings.append([(4, y), (4 + long, y + slant), (4 + long, high - 0.0001), (4, high - 0.0001)])
        return ({"F": [rect(0, 0, 8 + long, high), *rings]}, [], [("F", [rect(0.3, 0.3, 3.2, high - 0.3)])],
                [("F", [rect(4.8 + long, 0.3, 7.7 + long, high - 0.3)])])

    long, got = math.hypot(1, 0.3), []
    for widths, first, pitch, slant, want, true in (
            ([0.15] * 14, 0.575, 0.65, 0.0, 2.6, 2.1), ([0.27] * 10, 0.579, 0.65, 0.0, 3.1, 2.7), ([0.5] * 2, 1.0, 1.0, 0.3, 1.2, 1 / long),
            ([0.3] * 4, 1.0, 1.0, 0.3, 1.5, 1.2 / long), ([0.5, 0.5, *[0.07] * 4], 1.0, 1.0, 0.3, 1.4, 1.28 / long)):
        got.append(round(narrowest(*ribs(widths, first, pitch, slant), want)[0] / true, 3))
    check("thin ways, level and slanted, read what they are", got == [1.0] * 5, str(got))

    # A strip of 3.84 mm that is 3.66 mm wide for one of its millimetres.
    strip = [(0, 0), (3, 0), (3, 1), (4.5, 1), (4.5, 1.09), (5.5, 1.09), (5.5, 1), (7, 1), (7, 0), (10, 0), (10, 5.84),
             (7, 5.84), (7, 4.84), (5.5, 4.84), (5.5, 4.75), (4.5, 4.75), (4.5, 4.84), (3, 4.84), (3, 5.84), (0, 5.84)]
    mm, at = narrowest({"F": [strip]}, [], [("F", [rect(0.3, 0.3, 1.5, 5.54)])], [("F", [rect(8.5, 0.3, 9.7, 5.54)])], 4.0)
    check("a strip that is a little narrower for a bit reads what it is there", abs(mm - 3.66) < 1e-6 and 4.4 < at[0][1] < 5.6,
          f"{mm} {at}")

    # Round pads as the end of a path.
    got = []
    for drill, spots, want in ((0.55, [(3, 3.18)], 1.88), (0.31, [(3, 3.18), (3.75, 3.18), (4.5, 3.18)], 3.4)):
        pads = [circle(x, y, drill / 2, 48) for x, y in spots]
        true = sum(math.dist(a, b) for pad in pads for a, b in zip(pad, pad[1:] + pad[:1]))
        got.append(round(narrowest({"F": [rect(0, 0, 11, 6)]}, [], [("F", [rect(9.5, 0.3, 10.7, 5.7)])],
                                   [("F", [pad]) for pad in pads], want)[0] / true, 3))
    check("small round pads have the copper round them, and no more", all(0.995 < r < 1.005 for r in got), str(got))


def walk_tests() -> None:
    """What must not hide the narrowest place: other narrow places before it, and
    holes that lead nowhere."""
    # Ten strips of 1.6 mm in all, and behind them a neck.
    got = []
    for y0 in (0.42, 0.44, 0.47):
        whole = [(0, 0), (4, 0), (4, y0), (4.6, y0), (4.6, 0), (9, 0), (9, 1), (9.5, 1), (9.5, 0), (14, 0), (14, 6), (9.5, 6),
                 (9.5, 2), (9, 2), (9, 6), (4.6, 6), (4.6, y0 + 4.3), (4, y0 + 4.3), (4, 6), (0, 6)]
        slots = [rect(4, y0 + 0.46 * k - 0.3, 4.6, y0 + 0.46 * k) for k in range(1, 10)]
        got.append(round(narrowest({"F": [whole, *slots]}, [], [("F", [rect(0.5, 0.5, 3, 5.5)])],
                                   [("F", [rect(10.5, 0.5, 13.5, 5.5)])], 1.6)[0], 3))
    check("ten strips of 0.16 mm side by side do not hide a neck of 1.0 mm behind them", got == [1.0] * 3, str(got))
    # A level neck of 0.40 mm, and an upright one of 0.48 mm.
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
    pour = [rect(-5.7, -5.7, 5.7, 5.7), *(circle(x, y, 0.45, 16) for x, y in (
        (1.27 * i - 4.445, 1.27 * j - 4.445) for i in range(8) for j in range(8)) if max(abs(x), abs(y)) > 1)]
    got = [round(narrowest({"F": [front], "B": pour}, [(0, 0, 1.3, ["F", "B"])], [("F", [rect(-7, -1, -5, 1)])],
                           [("F", [rect(5, -1, 7, 1)])], want)[0], 3) for want in (1.84, 2.08)]
    check("a hole into a pour that ends there is no way round, however much there is of it", got == [1.6] * 2, str(got))

    # A neck of 1 mm, and vias beside it that lead nowhere, or round it.
    neck = [(0, 0), (9, 0), (9, 3), (9.5, 3), (9.5, 0), (20, 0), (20, 8), (9.5, 8), (9.5, 4), (9, 4), (9, 8), (0, 8)]
    ends = [("F", [rect(0.5, 1, 1.5, 7)])], [("F", [rect(18.5, 1, 19.5, 7)])]
    before, after = ([(x + k, 0.6, 0.3, ["F", "B"]) for k in range(4)] for x in (3, 12))
    got = {name: round(narrowest({"F": [neck], "B": back}, vias, *ends, 2.0)[0], 3) for name, back, vias in (
        ("no", [], []), ("dead", [rect(2, 0, 8, 2)], before), ("round", [rect(2, 0, 16, 2)], before + after))}
    check("vias beside a neck are a way round it, but not where they lead nowhere", got == {"no": 1.0, "dead": 1.0, "round": 2.0}, str(got))

    # A pad that is hardly there.
    thin = ("F", [rect(3, 4.33, 4, 4.338)])
    got = [round(narrowest({"F": [rect(0, 0, 20, 8)]}, [], one, other, 3.0)[0], 6) for one, other in (([thin], ends[1]), (ends[0], [thin]))]
    check("a pad of 0.008 mm has the copper round it, on either end", got == [2.016] * 2, str(got))
    # The wall of the hole is 0.15 mm from the pad, and its copper 0.1 mm.
    pad, over = rect(-1, -1, 1, 1), rect(1.1, -1, 2.5, 1)
    got = [narrowest({"F": [pad, *more], "B": [rect(-1, -1, 9, 1)]}, [(x, 0, 0.6, ["F", "B"])], [("F", [pad])],
                     [("B", [rect(8, -1, 9, 1)])], 1.5)[0] for x, more in ((1.45, [over]), (1.25, []))]
    check("a hole that a pad does not reach takes nothing from it, one that it does takes what it is round in there",
          [round(mm, 2) for mm in got] == [0, 0.35], str(got))
    # A strap of 0.4 x 1 mm between two pads, and in it a hole that reaches into both.
    strap, ends = {"F": [rect(0, 0, 2.4, 1)], "B": [rect(0.8, 0, 1.6, 1)]}, [[("F", [rect(x, 0, x + 1, 1)])] for x in (0, 1.4)]
    got = [narrowest(strap, joints, *ends, 10.0)[0] for joints in ([], [(1.2, 0.5, 0.6, ["F", "B"])])]
    # The same two pads side by side, and over each other by less than KiCad can draw.
    got += [narrowest(strap, [], *([("F", [rect(x, 0, x + 1, 1)])] for x in (0, far)), 10.0)[0] for far in (1, 1 - 1e-6)]
    check("a hole that lies in a pad of either group does not make one of them", [round(mm, 4) for mm in got] == [1.0] * 4, str(got))


def slant_tests() -> None:
    """The narrowest place runs from corner to corner, whatever way that is, past straight ones that are wider."""
    # A strip with a tooth on either edge, the one a little higher. It is 3 mm from either straight across.
    reads = {}
    for lean, share, turn in ((l, s, t) for l in (0, 10, 25, 30, 45) for s in (0.7, 0.88, 0.94) for t in (0, 17)):
        put, x, y = turned(turn), 3 * share * math.cos(math.radians(lean)), 3 * share * math.sin(math.radians(lean))
        left, right = x - 3.0, 3.0
        strip = [(left, -6), (right, -6), (right, y), (x, y), (x, y + 0.3), (right, y + 0.3), (right, 8), (left, 8), (left, 0), (0, 0), (0, -0.3),
                 (left, -0.3)]
        reads[lean, share, turn] = round(narrowest({"F": [put(strip)]}, [], [("F", [put(rect(left + 0.1, -5.9, right - 0.1, -5))])],
                                                   [("F", [put(rect(left + 0.1, 7, right - 0.1, 7.9))])], 3.0)[0] / 3 / share, 3)
    check("from tip to tip of two teeth, one a little higher than the other", set(reads.values()) == {1.0},
          str({k: v for k, v in reads.items() if v != 1.0}))

    # The clearances of two pads reach into a pour, their corners rounded as KiCad fills. Across it 3.64 mm are left.
    def tooth(x, y1, y2, deep, r=0.2):
        side = 1 if deep > 0 else -1
        corner = [(math.sin(k / 10 * math.pi), math.cos(k / 10 * math.pi)) for k in range(6)]
        return [(x, y1), *((x + deep - side * r * (1 - a), y1 + r * (1 - b)) for a, b in corner),
                *((x + deep - side * r * (1 - a), y2 - r * (1 - b)) for b, a in corner), (x, y2)]
    pour = [(0, 0), (4.75, 0), *tooth(4.75, 6.5, 8.0, -1.11), (4.75, 14), (0, 14), *reversed(tooth(0, 3.62, 5.12, 0.90))]
    got = [narrowest({"F": [turned(turn)(pour)]}, [], [("F", [turned(turn)(rect(0.2, 0.2, 4.55, 1))])],
                     [("F", [turned(turn)(rect(0.2, 13, 4.55, 13.8))])], 3.81)[0] for turn in (0, 10, 60)]
    # Between the middles of the two round corners, less a radius for either.
    true = math.dist((0.7, 4.92), (3.84, 6.7)) - 0.4
    check("... and of two clearances with round corners", all(abs(mm / true - 1) < 0.005 for mm in got), f"{got} of {true:.3f}")

    # A hole touches the corner of a pad, exactly or but for a micrometre. A cut goes through between them, or as good as.
    round_ = math.pi / (24 * math.sin(math.pi / 12))
    pads = [("F", [rect(0, 0, 1.347, 1.278)]), ("F", [rect(-0.764, 1.696, 0.206, 2.130)])]
    got = [narrowest({"F": [rect(-6, -6, 8, 9)], "B": [rect(-6, -6, 14, 9)]},
                     [(1.347 + 1.2 * round_ + gap, 1.278, 1.2, ["F", "B"]), (6.5, -4, 0.6, ["F", "B"]), (6.5, 7, 0.6, ["F", "B"])],
                     pads, [("B", [rect(12, -5, 13.5, 8)])], 30.0)[0] for gap in (0, 0.001)]
    check("a hole that touches a pad in one point parts the copper there", abs(got[0] / got[1] - 1) < 0.002, str(got))


def layer_tests() -> None:
    """What a hole joins on more than two layers, and how long it takes."""
    # From the front and from the back to a plate between them, through one hole. Its barrel is
    # 0.942 mm round, above that plate and below it, and so is the copper that it all has to go through there.
    ends = rect(0, 0, 10, 4)
    copper = {"F": [ends], "In1": [rect(0, 0, 30, 4)], "B": [ends]}
    got = [round(narrowest(copper, [(8, 2, 0.3, ["F", "In1", "B"]), *more], [("F", [rect(0.5, 0.5, 1.5, 3.5)]), ("B", [rect(0.5, 0.5, 1.5, 3.5)])],
                           [("In1", [rect(28, 0.5, 29, 3.5)])], 3.0)[0] / math.pi / 0.3, 3) for more in ([], [(5, 2, 0.3, ["F", "In1", "B"])])]
    check("a hole gives a layer no more than the copper round it there, from above and below together", got == [1.0, 2.0], str(got))

    # A hatched pour, as KiCad fills one: strips of 0.3 mm with 0.7 between them, and a pad of 2 mm on either side.
    size, line, step = 19.3, 0.3, 1.0
    pads = [rect(1, 8.65, 3, 10.65), rect(16.3, 8.65, 18.3, 10.65)]
    holes = [rect(x, y, x + 0.7, y + 0.7) for x, y in ((line + step * i, line + step * j) for i in range(19) for j in range(19))]
    holes = [h for h in holes if not any(h[0][0] < p[1][0] + 0.05 and h[1][0] > p[0][0] - 0.05 and h[0][1] < p[2][1] + 0.05
                                         and h[2][1] > p[0][1] - 0.05 for p in pads)]
    looks, real = [], power_paths.Net.overrun
    power_paths.Net.overrun = lambda self, *a: looks.append(1) or real(self, *a)
    mm = [narrowest({"F": [turned(turn)(r) for r in (rect(0, 0, size, size), *holes)]}, [],
                    *([("F", [turned(turn)(pad)])] for pad in pads), 3.6)[0] for turn in (0, 30)]
    power_paths.Net.overrun = real
    check("a hatched pour is measured in few looks, and turned as well", all(abs(w - 3.249) < 0.002 for w in mm) and len(looks) < 60,
          f"{mm}, {len(looks)} looks")

    # What it cannot be sure of is no pass.
    most, power_paths.ROUNDS, said = power_paths.ROUNDS, 1, ""
    try:
        narrowest({"F": [rect(0, 0, 20, 8), *(circle(6 + 1.1 * i, 0.9 + 1.2 * j, 0.45) for i in range(8) for j in range(6))]}, [],
                  [("F", [rect(0.5, 1, 1.5, 7)])], [("F", [rect(18.5, 1, 19.5, 7)])], 4.0)
    except ValueError as exc:
        said = str(exc)
    power_paths.ROUNDS = most
    check("it gives up at some point, which is no pass", "not certain which is the narrowest place" in said, said)


def drawing_tests() -> None:
    """What nothing can come through is left out of the drawing, which then does for all the ways on a net."""
    # Pads on the front, holes through all three layers, a plane between them with a wide gap in it, rings on the back.
    # Two pads are named. One has a hole of its own, another two, and a third leads on to a hole beyond the plane.
    pieces = [[rect(x, 0, wide, 5)] for x, wide in ((0, 6), (20, 26), (40, 46), (60, 70), (76, 92))]
    plane = [rect(-1, -4, 83, 9), rect(10, -2, 15, 7.5)]
    holes = [(x, 2.5, 1.5, ["F", "In1", "B"]) for x in (4, 22, 43, 62, 68, 78, 90)]
    rings = [[circle(x, y, 1.1)] for x, y, _drill, _layers in holes]
    copper = {"F": pieces, "In1": [plane, rings[-1]], "B": rings}
    ends = [("F", [rect(0.5, 0.5, 2, 4.5)])], [("F", [rect(24, 0.5, 25.5, 4.5)])]
    kept, joints = power_paths.without_dead_ends(copper, holes, [*ends[0], *ends[1]])
    check("the ring of a via where nothing else is, a pad with one via, and what hangs on that are not drawn",
          kept == {"F": [pieces[0][0], pieces[1][0], pieces[3][0]], "In1": plane, "B": []}
          and joints == [(x, 2.5, 1.5, ["F", "In1"]) for x in (4, 22, 62, 68)], f"{ {k: len(v) for k, v in kept.items()} } {joints}")
    named = [*ends, [("F", [rect(41, 0.5, 42, 4.5)])]]
    flat = {layer: [ring for rings in some for ring in rings] for layer, some in copper.items()}
    ways = [(a, b, want) for a, b in ((0, 1), (0, 2), (1, 0), (2, 1), (0, 1)) for want in (4.0, 20.0)]
    alone = [round(narrowest(flat, holes, named[a], named[b], want)[0], 2) for a, b, want in ways]
    drawing = power_paths.Drawing(*power_paths.without_dead_ends(copper, holes, [pad for some in named for pad in some]),
                                  [pad for some in named for pad in some])
    got = [round(power_paths.between(drawing, named[a], named[b], want)[0], 2) for a, b, want in ways]
    check("... and one drawing does for all ways on a net, one after the other", got == alone and 0 < min(got) < max(got), f"{got} {alone}")


def triangle_tests() -> None:
    """The triangles hold, whatever lines are drawn into them."""
    def faults(m: Triangles) -> list[str]:
        out, area = [], 0
        for t in range(0, len(m.start), 3):
            a, b, c = m.start[t:t + 3]
            turn = (m.x[b] - m.x[a]) * (m.y[c] - m.y[a]) - (m.y[b] - m.y[a]) * (m.x[c] - m.x[a])
            area += turn
            out += [f"triangle {t} is turned over"] if turn <= 0 else []
        whole = (m.x[1] - m.x[0]) * (m.y[2] - m.y[0]) - (m.y[1] - m.y[0]) * (m.x[2] - m.x[0])
        out += [] if area == whole else ["they do not cover all of it once"]
        for h, there in enumerate(m.back):
            if there >= 0 and (m.back[there] != h or m.start[there] != m.start[h + 1 if h % 3 < 2 else h - 2] or m.mark[there] != m.mark[h]
                               or m.flow and (m.flow[there] != -m.flow[h] or m.limit[there] != m.limit[h])):
                out.append(f"side {h} is not the one behind it")
        return out + [f"point {p} has no side" for p, h in enumerate(m.at) if m.start[h] != p]

    bad = []
    for seed in range(120):
        some = random.Random(seed)
        span = some.choice((3, 6, 20, 1000, 10 ** 8))       # many in one line, or none
        points = [(some.randint(0, span), some.randint(0, span)) for _ in range(some.randint(3, 40))]
        m = Triangles(points)
        for _ in range(some.randint(0, 25)):
            m.join(m.number[some.choice(points)], m.number[some.choice(points)], 2 << some.randint(0, 3))
        bad += [(seed, f) for f in faults(m)[:1]]
    check("any points and any lines between them, that cross and lie on each other", not bad, str(bad[:3]))

    # Two outlines that cross, and a hole in the one: what is inside of which.
    rings = {COPPER: [rect(0, 0, 1000, 800), rect(100, 100, 300, 300)], COPPER << 1: [[(500, -200), (1300, 300), (600, 1100)]]}

    def lies_in(ring, x, y):
        return sum((ay > y) != (by > y) and x < ax + (y - ay) * (bx - ax) / (by - ay) for (ax, ay), (bx, by) in zip(ring, ring[1:] + ring[:1]))
    m = Triangles([p for some in rings.values() for ring in some for p in ring])
    for mark, some in rings.items():
        for ring in some:
            for a, b in zip(ring, ring[1:] + ring[:1]):
                m.join(m.number[a], m.number[b], mark)
    m.fill()
    wrong = []
    for t, kind in enumerate(m.kind):
        x, y = (sum(axis[p] for p in m.start[3 * t:3 * t + 3]) / 3 for axis in (m.x, m.y))
        if kind != sum(mark for mark, some in rings.items() if sum(lies_in(ring, x, y) for ring in some) % 2):
            wrong.append((round(x), round(y), kind))
    check("... and each knows which outlines it is inside of", not faults(m) and not wrong and set(m.kind) == {0, 2, 4, 6}, str(wrong[:3]))

    # Once something runs through them, what is copper stays, and what runs there goes along with every change.
    def after(h: int) -> int:
        return h + 1 if h % 3 < 2 else h - 2

    def inner(h: int) -> bool:
        return m.kind[h // 3] == m.kind[m.back[h] // 3] == COPPER and m.back[h] >= 0

    def by_kind() -> dict[int, int]:
        out = dict.fromkeys(m.kind, 0)
        for t, kind in enumerate(m.kind):
            a, b, c = m.start[3 * t:3 * t + 3]
            out[kind] += (m.x[b] - m.x[a]) * (m.y[c] - m.y[a]) - (m.y[b] - m.y[a]) * (m.x[c] - m.x[a])
        return out
    some, corners = random.Random(3), range(3, len(m.x))
    level = [some.randint(-50, 50) for _ in m.x]        # what runs out over a side is the step from its one end to the other
    m.limit = [m.length(a, m.start[after(h)]) if inner(h) else 0 for h, a in enumerate(m.start)]
    m.flow = [level[m.start[after(h)]] - level[a] for h, a in enumerate(m.start)]
    was, drawn = by_kind(), 0
    for _ in range(300):
        drawn += m.join(some.choice(corners), some.choice(corners), KEEP)
    now, lost = by_kind(), [t for t in range(len(m.kind)) if sum(m.flow[3 * t:3 * t + 3])]
    odd = [h for h, a in enumerate(m.start) if m.limit[h] != (m.length(a, m.start[after(h)]) if inner(h) else 0)]
    check("lines that are added later leave the copper as it is, and those that would cross its edge are refused", not faults(m)
          and 0 < drawn < 300 and all(abs(now[kind] - was[kind]) <= 3000 for kind in was), f"{drawn} drawn, {was} {now} {faults(m)[:3]}")
    check("... and as much runs into each triangle as out of it, over sides that let through what they are long", not lost and not odd,
          f"{lost[:3]} {odd[:3]}")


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
    thin_tests()
    walk_tests()
    slant_tests()
    layer_tests()
    drawing_tests()
    triangle_tests()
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
