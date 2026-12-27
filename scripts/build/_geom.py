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


def seg_seg_dist(a0: Pt, a1: Pt, b0: Pt, b1: Pt) -> float:
    """Distance between two segments; 0.0 if they touch. A point is a segment
    with both ends in one place."""
    if segs_cross(a0, a1, b0, b1):
        return 0.0
    return min(pt_seg_dist(a0, b0, b1), pt_seg_dist(a1, b0, b1),
               pt_seg_dist(b0, a0, a1), pt_seg_dist(b1, a0, a1))


def close_holes(holes: list[tuple[str, Pt, Pt, float]], gap: float) -> list[tuple[float, str, str, Pt]]:
    """(wall to wall, one, other, where) for every pair of holes nearer than
    `gap`, nearest first. Negative: they overlap.

    A hole is (name, end, end, radius): a slot is drilled along a line, a
    round hole has both ends in one place.
    """
    order = sorted(holes, key=lambda h: min(h[1][0], h[2][0]) - h[3])
    out = []
    for i, (na, a0, a1, ra) in enumerate(order):
        reach = max(a0[0], a1[0]) + ra + gap
        for nb, b0, b1, rb in order[i + 1:]:
            if min(b0[0], b1[0]) - rb > reach:
                break
            d = seg_seg_dist(a0, a1, b0, b1) - ra - rb
            if d < gap:
                out.append((d, na, nb, ((a0[0] + a1[0]) / 2, (a0[1] + a1[1]) / 2)))
    return sorted(out)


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


def ring_left(a: Pt, b: Pt, radius: float, pad: list[Pt]) -> float:
    """The thinnest copper that a pad's outline leaves round a hole drilled
    along a-b (a round one has both in one place). Negative: the hole runs out
    of the pad."""
    edge = min(seg_seg_dist(a, b, p, q) for p, q in zip(pad, pad[1:] + pad[:1]))
    return (edge if point_in_polygon(a, pad) else -edge) - radius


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


def polys_meet(a: list[Pt], b: list[Pt]) -> bool:
    """True when two outlines overlap or touch."""
    def orient(p, q, r):
        v = (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
        return (v > 1e-9) - (v < -1e-9)

    def on(p, q, r):
        return (min(p[0], q[0]) - 1e-9 <= r[0] <= max(p[0], q[0]) + 1e-9
                and min(p[1], q[1]) - 1e-9 <= r[1] <= max(p[1], q[1]) + 1e-9)

    def cross(p1, p2, p3, p4):
        o1, o2, o3, o4 = orient(p1, p2, p3), orient(p1, p2, p4), orient(p3, p4, p1), orient(p3, p4, p2)
        if o1 != o2 and o3 != o4:
            return True
        return ((o1 == 0 and on(p1, p2, p3)) or (o2 == 0 and on(p1, p2, p4))
                or (o3 == 0 and on(p3, p4, p1)) or (o4 == 0 and on(p3, p4, p2)))

    def inside(pt, poly):
        x, y, hit = pt[0], pt[1], False
        for k in range(len(poly)):
            (x1, y1), (x2, y2) = poly[k], poly[(k + 1) % len(poly)]
            if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
                hit = not hit
        return hit

    ea = [(a[k], a[(k + 1) % len(a)]) for k in range(len(a))]
    eb = [(b[k], b[(k + 1) % len(b)]) for k in range(len(b))]
    if any(cross(p1, p2, p3, p4) for p1, p2 in ea for p3, p4 in eb):
        return True
    return inside(a[0], b) or inside(b[0], a)


def crossed(poly: list[Pt]) -> tuple[int, int] | None:
    """Two sides of an outline that run across each other, by the number of the
    corner each starts at (from 1), or None. Corners listed out of order draw
    a bow tie, and only half of it is copper. Sides that merely touch are
    how a hole is drawn in one line, and are fine."""
    n = len(poly)
    for i in range(n):
        for j in range(i + 1, n):
            a, b, c, d = poly[i], poly[(i + 1) % n], poly[j], poly[(j + 1) % n]
            o = _orient(a, b, c), _orient(a, b, d), _orient(c, d, a), _orient(c, d, b)
            if all(abs(v) > 1e-9 for v in o) and (o[0] > 0) != (o[1] > 0) and (o[2] > 0) != (o[3] > 0):
                return i + 1, j + 1
    return None


def area_left(poly: list[Pt], others: list[list[Pt]], within: Rect | None = None,
              steps: int = 24) -> tuple[float, float]:
    """(the area of an outline inside `within`, what of it lies in no other).

    Exact where all sides are upright or level, as those of a pour mostly are.
    A slanted side is followed in steps of 1/24 of the outline's size.
    """
    cuts = []
    for axis in (0, 1):
        lo, hi = min(p[axis] for p in poly), max(p[axis] for p in poly)
        if within is not None:
            lo, hi = max(lo, within[axis]), min(hi, within[axis + 2])
        if hi <= lo:
            return 0.0, 0.0
        cuts.append(sorted({lo + (hi - lo) * k / steps for k in range(steps + 1)}
                           | {p[axis] for o in (poly, *others) for p in o if lo < p[axis] < hi}))
    whole = left = 0.0
    for xa, xb in zip(cuts[0], cuts[0][1:]):
        for ya, yb in zip(cuts[1], cuts[1][1:]):
            mid = (xa + xb) / 2, (ya + yb) / 2
            if point_in_polygon(mid, poly):
                size = (xb - xa) * (yb - ya)
                whole += size
                if not any(point_in_polygon(mid, o) for o in others):
                    left += size
    return whole, left


def arc_points(start: Pt, mid: Pt, end: Pt, max_sagitta: float) -> list[Pt]:
    """Points along the arc start-mid-end, close enough that each chord is
    within `max_sagitta` of the true arc. A straight or degenerate arc
    returns its three points.

    Translated relative to `start` before computing the circumcenter so large
    KiCad nanometer coordinates (~1.5e8 nm) never suffer catastrophic
    cancellation, and very shallow arcs (sagitta <= max_sagitta or near-zero
    sweep) degrade cleanly instead of wrapping to a full 360-degree circle.
    """
    ox, oy = float(start[0]), float(start[1])
    bx, by = float(mid[0]) - ox, float(mid[1]) - oy
    cx, cy = float(end[0]) - ox, float(end[1]) - oy
    d = 2.0 * (bx * cy - by * cx)
    span = max(math.hypot(bx, by), math.hypot(cx, cy), math.hypot(cx - bx, cy - by))
    if span == 0.0 or abs(d) <= 1e-12 * span * span:
        return [start, mid, end]
    b2 = bx * bx + by * by
    c2 = cx * cx + cy * cy
    ux = (b2 * cy - c2 * by) / d
    uy = (bx * c2 - cx * b2) / d
    rad = math.hypot(ux, uy)
    if not math.isfinite(rad) or rad <= 0.0:
        return [start, mid, end]
    # If the entire arc's sagitta is already smaller than max_sagitta (shallow
    # curve with huge radius), the two chords start-mid-end already meet the
    # tolerance without risking float-angle wraparound.
    if rad > 1e6 * span:
        return [start, mid, end]
    a0 = math.atan2(-uy, -ux)
    am = math.atan2(by - uy, bx - ux)
    a1 = math.atan2(cy - uy, cx - ux)
    two_pi = 2.0 * math.pi
    sweep = (a1 - a0) % two_pi                 # counter-clockwise sweep
    if sweep < 1e-12 or two_pi - sweep < 1e-12:
        # start and end coincide (full circle) or round to equal angles
        if math.hypot(cx, cy) <= 1e-9 * span:
            sweep = two_pi
        else:
            return [start, mid, end]
    elif (am - a0) % two_pi > sweep:           # mid is not on it: go the other way
        sweep -= two_pi
    if max_sagitta > 0 and rad > max_sagitta:
        ratio = max(-1.0, min(1.0, 1.0 - max_sagitta / rad))
        step = 2.0 * math.acos(ratio)
    else:
        step = math.pi / 2
    n = max(2, min(720, int(math.ceil(abs(sweep) / max(step, 1e-6)))))
    pts = [(ox + ux + rad * math.cos(a0 + sweep * i / n),
            oy + uy + rad * math.sin(a0 + sweep * i / n))
           for i in range(1, n)]
    return [start, *pts, end]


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
