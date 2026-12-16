#!/usr/bin/env python3
"""Where will this placement not route? An estimate, before the router runs.

Two faults on one dense board were placement faults that were found by
running the router and watching it fail: a corner cluster of fifteen test
pads that would not route, and fiducials standing in routing corridors. This
pass looks for that kind of thing on the pre-route board, in seconds.

The method is the plain global-routing estimate:

  * The board is cut into `cell_mm` squares.
  * CAPACITY of a cell: on each routable layer, the share of the cell that is
    not pad, keepout, existing track or board-edge margin, times how many
    tracks fit across a cell (`cell / (track width + clearance)`).
  * DEMAND of a cell: every link still to be routed (the ratsnest, measured
    by pcbnew, pour nets left out) is laid along both L-shaped routes between
    its ends, half a track each. A cell's demand is the tracks passing it.
  * utilisation = demand / capacity.

It is an ESTIMATE. A real router detours, shares vias and uses 45 degrees;
this does none of that. Read it as a map of where to look, not a verdict:
a cell over 100 % asks for more tracks than fit through it on straight
routes, and a group of them round one part is the classic sign of parts set
too close. It is a warning by default. `fail_over` turns it into a gate for
a board whose history has shown what number it cannot route above.

    [route.routability]
    cell_mm   = 2.5
    warn_over = 0.8     # listed as "tight"
    hot_over  = 1.0     # listed as "over"
    fail_over = 0       # 0 = never fail; e.g. 1.5 to refuse to route

board.toml keys consumed:
  [layers] copper, planes
  [route] track_width_mm, clearance_mm, edge_clearance_mm
  [[zones.pour]] / [[route.pours]] net   (served by a pour: no demand)
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

DEFAULTS = {"cell_mm": 2.5, "warn_over": 0.8, "hot_over": 1.0, "fail_over": 0.0}
SUB_MM = 0.25           # raster the obstacles are sampled on
SHADES = " .:-=+*#%@"


def log(*a) -> None:
    print(*a, file=sys.stderr)


# ---------------------------------------------------------------------------
# The estimate itself: plain Python, no pcbnew, so it can be tested anywhere.
# Coordinates are mm from the board's top-left corner, Y down (KiCad's way).
# ---------------------------------------------------------------------------

def l_cells(x0, y0, x1, y1, cell):
    """The cells of the two L-shaped routes between two points, as
    (cell, weight) with weight 0.5 per route. A cell both routes share (the
    ends, or all of a straight link) gets the full track."""
    def cx(v):
        return int(v // cell)

    def run(a, b, fixed, horizontal):
        lo, hi = sorted((cx(a), cx(b)))
        f = cx(fixed)
        return [((i, f) if horizontal else (f, i)) for i in range(lo, hi + 1)]

    out: dict = {}
    for first_h in (True, False):
        if first_h:
            cells = run(x0, x1, y0, True) + run(y0, y1, x1, False)
        else:
            cells = run(y0, y1, x0, False) + run(x0, x1, y1, True)
        for c in set(cells):
            out[c] = out.get(c, 0.0) + 0.5
    return out


def estimate(width, height, blocked, links, *, cell, pitch):
    """blocked: one list of (x0, y0, x1, y1) rectangles per routable layer.
    links: (x0, y0, x1, y1, net). Returns {(cx, cy): {...}} for every cell."""
    nx, ny = max(1, math.ceil(width / cell)), max(1, math.ceil(height / cell))
    sub = max(1, round(cell / SUB_MM))
    step = cell / sub
    sx, sy = nx * sub, ny * sub
    free_share = [[0.0] * nx for _ in range(ny)]
    for rects in blocked:
        grid = bytearray(sx * sy)
        for x0, y0, x1, y1 in rects:
            # a sample is blocked when its centre is inside the rectangle
            i0 = max(0, math.ceil(x0 / step - 0.5))
            i1 = min(sx - 1, math.floor(x1 / step - 0.5))
            j0 = max(0, math.ceil(y0 / step - 0.5))
            j1 = min(sy - 1, math.floor(y1 / step - 0.5))
            for j in range(j0, j1 + 1):
                if i1 >= i0:
                    grid[j * sx + i0: j * sx + i1 + 1] = b"\x01" * (i1 - i0 + 1)
        for cy in range(ny):
            for cx in range(nx):
                used = 0
                for j in range(cy * sub, (cy + 1) * sub):
                    used += sum(grid[j * sx + cx * sub: j * sx + (cx + 1) * sub])
                free_share[cy][cx] += 1.0 - used / (sub * sub)

    demand: dict = {}
    nets: dict = {}
    for x0, y0, x1, y1, net in links:
        for c, w in l_cells(x0, y0, x1, y1, cell).items():
            if 0 <= c[0] < nx and 0 <= c[1] < ny:
                demand[c] = demand.get(c, 0.0) + w
                nets.setdefault(c, {})
                nets[c][net] = nets[c].get(net, 0.0) + w

    out = {}
    per_layer = cell / pitch
    for cy in range(ny):
        for cx in range(nx):
            cap = free_share[cy][cx] * per_layer
            d = demand.get((cx, cy), 0.0)
            # A cell with tracks to carry and nowhere to put them is the
            # worst case, not a division by zero.
            util = d / cap if cap > 1e-9 else (math.inf if d > 0 else 0.0)
            out[(cx, cy)] = {"demand": d, "capacity": cap, "util": util,
                             "nets": nets.get((cx, cy), {})}
    return out, nx, ny


def heat_map(cells, nx, ny) -> list[str]:
    rows = []
    for cy in range(ny):
        row = ""
        for cx in range(nx):
            u = cells[(cx, cy)]["util"]
            if cells[(cx, cy)]["demand"] == 0:
                row += " "
            else:
                row += SHADES[min(len(SHADES) - 1, int(min(u, 1.49) / 1.5 * len(SHADES)))]
        rows.append(row)
    return rows


def regions(hot: set) -> list[list]:
    """Hot cells that touch (8-neighbours) are one place to look, not many."""
    left, out = set(hot), []
    while left:
        stack = [left.pop()]
        group = list(stack)
        while stack:
            cx, cy = stack.pop()
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    n = (cx + dx, cy + dy)
                    if n in left:
                        left.discard(n)
                        stack.append(n)
                        group.append(n)
        out.append(sorted(group))
    return out


# ---------------------------------------------------------------------------

def main() -> int:
    import pcbnew
    from _lib import board_frame, emit, fail, load_config, pass_parser, unrouted_nets
    import _rules

    ap = pass_parser("routability")
    ap.add_argument("--out", default=None, help="also write the JSON line to this file")
    ap.add_argument("--quiet", action="store_true", help="no heat map on stderr")
    args = ap.parse_args()
    cfg = load_config(args.config)
    route = cfg.get("route") or {}
    R = dict(DEFAULTS)
    R.update({k: v for k, v in (route.get("routability") or {}).items() if k in DEFAULTS})
    cell = float(R["cell_mm"])
    if cell < 4 * SUB_MM:
        fail(f"[route.routability] cell_mm = {cell} is too small (min {4 * SUB_MM})")
    rules = _rules.load_or_fail(cfg)
    track = float(route.get("track_width_mm", 0.2))
    pitch = track + rules.clearance_mm
    infl = rules.clearance_mm + track / 2          # keep-clear for a track CENTRE
    edge = max(rules.edge_clearance_mm, 0.0) + track / 2

    b = pcbnew.LoadBoard(str(args.board))
    if b is None:
        fail(f"pcbnew could not load {args.board}")

    def lname(n):
        return n.replace("_Cu", ".Cu").replace("_", ".")

    lay = cfg.get("layers") or {}
    copper = list(lay.get("copper") or ["F_Cu", "In1_Cu", "In2_Cu", "B_Cu"])
    planes = set(lay.get("planes") or [])
    routable = [n for n in copper if n not in planes]
    ids = {n: b.GetLayerID(lname(n)) for n in routable}
    if any(i < 0 for i in ids.values()) or not routable:
        fail(f"[layers] copper/planes leave no routable layer on this board: {routable}")

    bb = b.GetBoardEdgesBoundingBox()
    ox, oy = pcbnew.ToMM(bb.GetLeft()), pcbnew.ToMM(bb.GetTop())
    W, H = pcbnew.ToMM(bb.GetWidth()), pcbnew.ToMM(bb.GetHeight())
    if W <= 0 or H <= 0:
        fail("board edge bounding box is degenerate — is Edge.Cuts drawn?")

    def mmx(v):
        return pcbnew.ToMM(v) - ox

    def mmy(v):
        return pcbnew.ToMM(v) - oy

    blocked = {n: [] for n in routable}
    for n in routable:        # the board-edge margin
        blocked[n] += [(0, 0, W, edge), (0, H - edge, W, H), (0, 0, edge, H), (W - edge, 0, W, H)]
    pad_refs = []             # (x, y, ref) for naming what stands in a hot cell
    for fp in b.GetFootprints():
        for p in fp.Pads():
            pb = p.GetBoundingBox()
            extra = pcbnew.ToMM(_rules.local_clearance_iu(p)) if p.GetNetCode() <= 0 else 0.0
            r = (mmx(pb.GetLeft()) - infl - extra, mmy(pb.GetTop()) - infl - extra,
                 mmx(pb.GetRight()) + infl + extra, mmy(pb.GetBottom()) + infl + extra)
            through = p.GetAttribute() in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH)
            ls = p.GetLayerSet()
            for n in routable:
                if through or ls.Contains(ids[n]):
                    blocked[n].append(r)
            pad_refs.append((mmx(p.GetPosition().x), mmy(p.GetPosition().y), fp.GetReference()))
    for z in b.Zones():
        if z.GetIsRuleArea() and z.GetDoNotAllowTracks():
            zb = z.GetBoundingBox()
            r = (mmx(zb.GetLeft()), mmy(zb.GetTop()), mmx(zb.GetRight()), mmy(zb.GetBottom()))
            for n in routable:
                if z.GetLayerSet().Contains(ids[n]):
                    blocked[n].append(r)
    for t in b.GetTracks():
        if t.Type() == pcbnew.PCB_VIA_T:
            p = t.GetPosition()
            try:
                rad = pcbnew.ToMM(t.GetWidth(ids[routable[0]])) / 2
            except TypeError:
                rad = pcbnew.ToMM(t.GetWidth()) / 2
            r = (mmx(p.x) - rad - infl, mmy(p.y) - rad - infl,
                 mmx(p.x) + rad + infl, mmy(p.y) + rad + infl)
            for n in routable:
                blocked[n].append(r)
            continue
        # A track is blocked as a row of small boxes along it, so a diagonal
        # does not block its whole bounding box.
        s, e = t.GetStart(), t.GetEnd()
        hw = pcbnew.ToMM(t.GetWidth()) / 2 + infl
        length = math.hypot(pcbnew.ToMM(e.x - s.x), pcbnew.ToMM(e.y - s.y))
        steps = max(1, int(length / SUB_MM))
        for n in routable:
            if t.GetLayer() != ids[n]:
                continue
            for q in range(steps + 1):
                x = mmx(s.x + (e.x - s.x) * q // steps)
                y = mmy(s.y + (e.y - s.y) * q // steps)
                blocked[n].append((x - hw, y - hw, x + hw, y + hw))

    # ---- the links still to route: pcbnew's own ratsnest, pours left out ----
    pour = {p["net"] for p in (route.get("pours") or []) if p.get("net")}
    pour |= {z["net"] for z in ((cfg.get("zones") or {}).get("pour") or []) if z.get("net")}
    pour |= {z.GetNetname() for z in b.Zones() if not z.GetIsRuleArea()}
    un = unrouted_nets(args.board, clusters=True)
    links = []
    for net, islands in (un.get("clusters") or {}).items():
        if net in pour:
            continue
        # minimum spanning tree over the islands, by their nearest pads
        done, todo = [islands[0]], list(islands[1:])
        while todo:
            best = None
            for k, isl in enumerate(todo):
                for d_isl in done:
                    for (_r1, _p1, xa, ya) in isl:
                        for (_r2, _p2, xb, yb) in d_isl:
                            d = math.hypot(xa - xb, ya - yb)
                            if best is None or d < best[0]:
                                best = (d, k, xa, ya, xb, yb)
            _d, k, xa, ya, xb, yb = best
            links.append((xa - ox, ya - oy, xb - ox, yb - oy, net))
            done.append(todo.pop(k))

    cells, nx, ny = estimate(W, H, [blocked[n] for n in routable], links, cell=cell, pitch=pitch)

    frame = board_frame(b)

    def cfg_xy(cx, cy):
        """Cell centre in board.toml's frame (bottom-left origin, Y up)."""
        kx, ky = ox + (cx + 0.5) * cell, oy + (cy + 0.5) * cell
        return round(kx - frame[0], 1), round(frame[1] - ky, 1)

    warn, hot_t, fail_t = float(R["warn_over"]), float(R["hot_over"]), float(R["fail_over"])
    # A cell with no room and under two tracks of demand is a wall the L-shaped
    # guess happened to cross (a mounting hole, a keepout): a real route goes
    # round it. It says nothing about congestion, so it is not listed.
    def wall(v):
        return v["capacity"] < 0.5 and v["demand"] < 2.0

    hot = {c for c, v in cells.items() if v["util"] > hot_t and not wall(v)}
    tight = {c for c, v in cells.items() if warn < v["util"] <= hot_t}
    found = []
    for group in regions(hot):
        worst = max(group, key=lambda c: cells[c]["util"])
        x0 = min(c[0] for c in group) * cell
        x1 = (max(c[0] for c in group) + 1) * cell
        y0 = min(c[1] for c in group) * cell
        y1 = (max(c[1] for c in group) + 1) * cell
        refs = sorted({r for x, y, r in pad_refs if x0 <= x <= x1 and y0 <= y <= y1})
        netw: dict = {}
        for c in group:
            for n, w in cells[c]["nets"].items():
                netw[n] = netw.get(n, 0.0) + w
        u = cells[worst]["util"]
        found.append({
            "at": cfg_xy(*worst),
            "cells": len(group),
            "size_mm": [round(x1 - x0, 1), round(y1 - y0, 1)],
            "worst_util": None if math.isinf(u) else round(u, 2),
            "demand": round(cells[worst]["demand"], 1),
            "capacity": round(cells[worst]["capacity"], 1),
            "refs": refs,
            "nets": [n for n, _w in sorted(netw.items(), key=lambda t: -t[1])],
        })
    found.sort(key=lambda f: (-(f["worst_util"] if f["worst_util"] is not None else 1e9),
                              -f["cells"]))

    used = [v for v in cells.values() if v["demand"] > 0]
    total_d = sum(v["demand"] for v in used)
    total_c = sum(v["capacity"] for v in cells.values())
    finite = [v["util"] for v in used if not math.isinf(v["util"]) and not wall(v)]
    peak = max(finite, default=0.0)
    blocked_cells = sum(1 for v in used if math.isinf(v["util"]) and not wall(v))

    log(f"routability: {len(links)} link(s) to route on {len(routable)} layer(s) "
        f"({', '.join(routable)}), {cell} mm cells, {pitch:.2f} mm track pitch")
    if not args.quiet:
        log("  demand / capacity per cell (blank = nothing to route there, @ = over):")
        for row in heat_map(cells, nx, ny):
            log("   |" + row + "|")
    log(f"  whole board: {total_d:.0f} track-cells wanted of {total_c:.0f} available "
        f"({100 * total_d / total_c if total_c else 0:.0f} %); peak cell {100 * peak:.0f} %"
        + (f"; {blocked_cells} cell(s) with links and no room at all" if blocked_cells else ""))
    log(f"  {len(hot)} cell(s) over {100 * hot_t:.0f} % in {len(found)} place(s), "
        f"{len(tight)} more over {100 * warn:.0f} %")
    for f in found[:8]:
        wu = "no room" if f["worst_util"] is None else f"{100 * f['worst_util']:.0f} %"
        log(f"  OVER  ({f['at'][0]}, {f['at'][1]}) mm  {wu}: {f['demand']} tracks wanted, "
            f"{f['capacity']} fit; {f['size_mm'][0]} x {f['size_mm'][1]} mm around "
            f"{', '.join(f['refs'][:8]) or 'no part'}"
            + (f" (+{len(f['refs']) - 8})" if len(f["refs"]) > 8 else "")
            + f"; nets {', '.join(f['nets'][:6])}"
            + (f" (+{len(f['nets']) - 6})" if len(f["nets"]) > 6 else ""))
    if found:
        log("  An estimate from straight L-shaped routes: where to look, not a verdict. "
            "Parts in an OVER area usually want more room between them.")

    over_gate = bool(fail_t) and (peak > fail_t or blocked_cells > 0)
    report = dict(
        board=str(args.board), links=len(links), layers=routable, cell_mm=cell,
        board_util=round(total_d / total_c, 3) if total_c else 0.0,
        peak_util=round(peak, 2), cells_over=len(hot), cells_tight=len(tight),
        cells_no_room=blocked_cells, places=found, fail_over=fail_t, failed=over_gate,
    )
    emit("routability", **report)
    if args.out:
        import json
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps({"pass": "routability", **report}), encoding="utf-8")
    if over_gate:
        log(f"routability: FAIL -- peak {100 * peak:.0f} % is over [route.routability] "
            f"fail_over = {100 * fail_t:.0f} %")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
