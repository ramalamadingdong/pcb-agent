#!/usr/bin/env python3
"""Tests for _geom.py.  python3 scripts/build/test_geom.py  (no KiCad needed)"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _geom as g  # noqa: E402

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


def main() -> int:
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

    a = g.worst_collinear_deviation([(0, 0), (1, 0.5), (50, 0)])
    b = g.worst_collinear_deviation([(0, 0), (50, 0), (1, 0.5)])
    check("collinearity is order-independent", abs(a - b) < 1e-9, f"{a} vs {b}")
    check("near-collinear triple is ~0.5", abs(a - 0.5) < 0.01, str(a))

    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
