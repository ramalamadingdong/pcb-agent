"""Plane geometry for the board-level checkers. Pure Python, no pcbnew.

Kept apart from the passes that import pcbnew so it can be tested on any
machine (test_geom.py). Units are whatever the caller uses, consistently:
check_placement passes KiCad internal units (nm). A rectangle is
(x1, y1, x2, y2) with x1 <= x2 and y1 <= y2.
"""

from __future__ import annotations

import math

Pt = tuple[float, float]
Rect = tuple[float, float, float, float]


def _orient(a: Pt, b: Pt, c: Pt) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _on(a: Pt, b: Pt, c: Pt) -> bool:
    return (min(a[0], b[0]) <= c[0] <= max(a[0], b[0])
            and min(a[1], b[1]) <= c[1] <= max(a[1], b[1]))


def segs_cross(p1: Pt, p2: Pt, p3: Pt, p4: Pt) -> bool:
    d1, d2 = _orient(p3, p4, p1), _orient(p3, p4, p2)
    d3, d4 = _orient(p1, p2, p3), _orient(p1, p2, p4)
    if d1 and d2 and d3 and d4 and ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0)):
        return True
    return ((d1 == 0 and _on(p3, p4, p1)) or (d2 == 0 and _on(p3, p4, p2))
            or (d3 == 0 and _on(p1, p2, p3)) or (d4 == 0 and _on(p1, p2, p4)))


def pt_seg_dist(p: Pt, a: Pt, b: Pt) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    l2 = dx * dx + dy * dy
    t = 0.0 if l2 == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / l2))
    return math.hypot(p[0] - (a[0] + t * dx), p[1] - (a[1] + t * dy))


def seg_rect_distance(a: Pt, b: Pt, r: Rect) -> float:
    """Exact distance from segment a-b to a rectangle; 0.0 if they touch."""
    if (r[0] <= a[0] <= r[2] and r[1] <= a[1] <= r[3]) or \
       (r[0] <= b[0] <= r[2] and r[1] <= b[1] <= r[3]):
        return 0.0
    corners = [(r[0], r[1]), (r[2], r[1]), (r[2], r[3]), (r[0], r[3])]
    edges = list(zip(corners, corners[1:] + corners[:1]))
    if any(segs_cross(a, b, c, d) for c, d in edges):
        return 0.0
    best = min(pt_seg_dist(c, a, b) for c in corners)
    for c, d in edges:
        best = min(best, pt_seg_dist(a, c, d), pt_seg_dist(b, c, d))
    return best


def track_hits_rect(a: Pt, b: Pt, width: float, r: Rect) -> bool:
    """A track is copper `width` wide, not its centreline."""
    d = seg_rect_distance(a, b, r)
    return d == 0.0 or d < width / 2.0


def point_in_polygon(p: Pt, poly: list[Pt]) -> bool:
    """Even-odd rule, so a fractured contour (a hole joined to the outside by
    a zero-width slit, which is how KiCad stores a zone fill) reads right."""
    x, y = p
    inside = False
    n = len(poly)
    for i in range(n):
        xa, ya = poly[i]
        xb, yb = poly[(i + 1) % n]
        if (ya > y) != (yb > y) and x < xa + (y - ya) * (xb - xa) / (yb - ya):
            inside = not inside
    return inside


def polygon_hits_rect(poly: list[Pt], r: Rect, holes: list[list[Pt]] | None = None) -> bool:
    """True if a filled polygon puts copper inside the rectangle.

    Three ways in: a vertex inside the rectangle, an edge crossing it, or the
    rectangle lying wholly inside the copper. Testing vertices alone misses
    the last two, and the last is the one that matters: a pour flooded
    straight across a keepout has all its vertices out at the board edge.
    """
    if len(poly) < 3:
        return False
    rings = [poly] + list(holes or [])
    for ring in rings:
        n = len(ring)
        for i in range(n):
            a, b = ring[i], ring[(i + 1) % n]
            if seg_rect_distance(a, b, r) == 0.0:
                return True
    c = ((r[0] + r[2]) / 2.0, (r[1] + r[3]) / 2.0)
    if not point_in_polygon(c, poly):
        return False
    return not any(point_in_polygon(c, h) for h in (holes or []) if len(h) >= 3)


def arc_points(start: Pt, mid: Pt, end: Pt, max_sagitta: float) -> list[Pt]:
    """Points along the arc start-mid-end, close enough that each chord is
    within `max_sagitta` of the true arc. A straight or degenerate arc
    returns its three points."""
    ax, ay = start
    bx, by = mid
    cx, cy = end
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if d == 0:
        return [start, mid, end]
    ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay)
          + (cx * cx + cy * cy) * (ay - by)) / d
    uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx)
          + (cx * cx + cy * cy) * (bx - ax)) / d
    rad = math.hypot(ax - ux, ay - uy)
    a0 = math.atan2(ay - uy, ax - ux)
    am = math.atan2(by - uy, bx - ux)
    a1 = math.atan2(cy - uy, cx - ux)
    two_pi = 2.0 * math.pi
    sweep = (a1 - a0) % two_pi                 # counter-clockwise sweep
    if (am - a0) % two_pi > sweep:             # mid is not on it: go the other way
        sweep -= two_pi
    step = 2.0 * math.acos(max(-1.0, min(1.0, 1.0 - max_sagitta / rad))) if rad > max_sagitta else math.pi / 2
    n = max(2, min(720, int(math.ceil(abs(sweep) / max(step, 1e-6)))))
    return [(ux + rad * math.cos(a0 + sweep * i / n), uy + rad * math.sin(a0 + sweep * i / n))
            for i in range(n + 1)]


def worst_collinear_deviation(pts: list[Pt]) -> float:
    """Over every triple, its smallest altitude: twice the area over the
    LONGEST side. (Dividing by the side between whichever two points are
    listed first makes the answer depend on the order of the list.)"""
    worst = 0.0
    for i in range(len(pts)):
        for j in range(i + 1, len(pts)):
            for k in range(j + 1, len(pts)):
                a, b, c = pts[i], pts[j], pts[k]
                area2 = abs(_orient(a, b, c))
                base = max(math.dist(a, b), math.dist(b, c), math.dist(a, c))
                worst = max(worst, area2 / base if base else 0.0)
    return worst
