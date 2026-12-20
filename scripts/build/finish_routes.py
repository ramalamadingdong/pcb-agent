#!/usr/bin/env python3
"""A* completion router for the airwires the autorouter leaves behind.

Declaring an inner layer a plane costs a routing layer, so freerouting
exhausts its pass budget with a tail of signal nets unrouted — and the
L/Z-link fallback in post_route_fix.py produces working but ugly half-board
detours.  This pass routes every remaining multi-cluster signal net properly:

  * A* over a `[route.completion] grid_mm` grid on each link layer in turn
    (the back layer first, then any routable inner — both nearly empty on a
    board that bans routing on its planes).  Plane layers are never touched.
  * Obstacles: all same-layer copper (inflated by clearance + half-width),
    through-via barrels, through-hole pads, the board's own no-track rule
    areas, the `[[keepouts]]` boxes from board.toml, the clearance-override
    pad rings, and a board-edge margin.
  * Entry: an existing via/segment of the cluster on the target layer when
    available, else a new via ring-searched next to the cluster with a short
    front-layer stub.
  * Width: `[route] power_track_width_mm` for nets matching
    `[nets.power] patterns`, `[route] track_width_mm` otherwise.  A turn
    penalty keeps paths Manhattan-clean.

  * Rip-up: a net with no free path may displace router-laid traces
    (`[route.completion] rip_up`, `rip_max_victims`). The traces come out,
    the stuck net goes in, the displaced nets are routed again; if one
    cannot be, the attempt is rolled back exactly. Never displaced: locked
    tracks, pour and fixed nets, and anything on the `--protect` board
    (the state before the autorouter ran). A net takes part in one rip-up
    per run, so the pass terminates.
  * `--only NET,... --front-first` is the pre-route mode route.py's retry
    ladder uses: those nets alone, on the board before the autorouter.

Run AFTER the router import, BEFORE or AFTER post_route_fix.py — the two are
complementary (this one routes signals properly, that one owns pour
stitching and is the one whose clustering handles T-junctions).  Idempotent
in effect: a net already in one physical cluster is skipped, so a re-run on a
finished board changes nothing.

Exits 1 when nets remain unfinished, with their names in the JSON line —
"nothing left to route" and "gave up on four nets" must not look alike to a
caller.

board.toml keys consumed:
  [layers] copper, planes, front, back
  [nets.power] patterns             fnmatch patterns -> wide track width
  [[keepouts]] name,x1,y1,x2,y2,layers,allow_tracks,allow_vias
                                    the add_keepouts.py schema, absolute mm
  [[zones.pour]] net                pour nets, skipped (post_route_fix owns
  [[route.pours]] net               them) — as is every net that owns a
                                    filled zone on the board itself
  [route] via_size_mm, via_drill_mm, track_width_mm, power_track_width_mm
  [route] fixed_nets                nets owned by a pre-route pass — never
                                    touched here: a thin stub bridged onto a
                                    matched RF trunk wrecks the matching
  [route.completion] grid_mm, clearance_mm, edge_margin_mm, max_pops,
                     total_budget_s, rounds, skip_nets

Not ported:
  * the retirement banner and the revision-history commentary the source
    carried at the top of the file.
  * the antenna-band constant and the module-keepout box, both written as
    board-relative literals, and the RF net names in the skip set.  Declare
    those regions as `[[keepouts]]` and those nets in `[route] fixed_nets`.
  * the geometry-matched fiducial/mounting-hole ring constants (1.0 mm pad ->
    0.6 mm ring, NPTH > 2.5 mm -> 1.9 mm ring).  Rings now come from the
    pads' own clearance overrides — the source noted it matched geometry
    "rather than read from the API (GetLocalClearance signatures vary)", and
    the signature variance is handled with a two-line shim instead.
  * a per-net time budget that the source assigned and never compared
    against; the whole-pass budget is the one that was live.

Generalized beyond the source, deliberately: the board's own no-track/no-via
rule areas are obstacles here.  The source only knew the two keepout regions
it had hardcoded, and a rule that exists in KiCad but never reaches the
router is the exact defect class this pipeline exists to prevent.
"""

from __future__ import annotations

import heapq
import math
import sys
import time
from collections import defaultdict
from fnmatch import fnmatch
from pathlib import Path

import pcbnew

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _critical  # noqa: E402
import _rules  # noqa: E402
from _lib import board_frame, copper_layers, count_segments, emit, fail, load_config, pass_parser, to_kicad_xy  # noqa: E402


ROUTE_DEFAULTS = {
    "via_size_mm": 0.6,
    "via_drill_mm": 0.3,
    "track_width_mm": 0.2,
    "power_track_width_mm": 0.3,
}
COMPLETION_DEFAULTS = {
    "grid_mm": 0.25,
    "edge_margin_mm": 0.5,
    "max_pops": 30000,        # A* node-expansion cap: unreachable goals fail fast
    "total_budget_s": 360.0,  # whole-pass wall clock
    "rounds": 6,              # least link attempts per net (a net in N pieces gets N-1)
    "multi_layer": True,      # last search: all routable layers at once, vias allowed mid-route
    "via_cost": 20,           # what a via costs that search, in grid cells
    "escape_max_mm": 6.0,     # longest straight stub out of a pin row to reach free board
    "rip_up": True,           # a net with no free path may displace others
    "rip_max_victims": 2,     # ... at most this many nets per link
    "rip_tries": 4,           # ... and this many different sets of nets to move, per link
    "rip_cost": 12,           # grid cells a crossing costs: detour before ripping
    "use_front": True,        # last resort: route a stuck net on the front layer
}


def log(*a) -> None:
    print(*a, file=sys.stderr)


def layer_name(name: str) -> str:
    """Accept the gerber spelling the checker uses (``In1_Cu``) as well as
    KiCad's own (``In1.Cu``).  board.toml is read by both."""
    return name.replace("_Cu", ".Cu").replace("_", ".")


def merged(defaults: dict, section: dict) -> dict:
    p = dict(defaults)
    p.update({k: v for k, v in section.items() if k in defaults})
    return p


def main() -> int:
    # A crash inside pcbnew kills the interpreter with no traceback. This
    # prints the Python stack at the moment of the fault, so "exit -11" in a
    # route log comes with the line that was running.
    import faulthandler
    faulthandler.enable()
    ap = pass_parser("finish_routes")
    ap.add_argument("--only", default="",
                    help="comma-separated nets: complete just these (pre-route mode)")
    ap.add_argument("--front-first", action="store_true",
                    help="try the front layer before the link layers (pre-route "
                         "mode: an empty board, so no via is needed)")
    ap.add_argument("--lock", action="store_true",
                    help="lock every track and via this run lays (the critical "
                         "pre-route: later passes leave locked copper alone)")
    ap.add_argument("--protect", default=None,
                    help="a board whose copper is never ripped up (the state "
                         "before the autorouter ran: fanout, pre-routes)")
    args = ap.parse_args()
    cfg = load_config(args.config)
    route_cfg = cfg.get("route", {})
    P = merged(ROUTE_DEFAULTS, route_cfg)
    C = merged(COMPLETION_DEFAULTS, route_cfg.get("completion", {}))

    GRID = float(C["grid_mm"])
    # One rule set (_rules): CLEAR is what copper this pass ADDS keeps, and
    # is never under the DRC rule. What it REMOVES is judged against the rule
    # itself (RULE), not against CLEAR -- see step 0b.
    rules = _rules.load_or_fail(cfg)
    CLEAR = rules.completion_clearance_mm
    RULE = pcbnew.FromMM(rules.clearance_mm)
    EDGE_MARGIN = float(C["edge_margin_mm"])
    VIA_D, VIA_DR = float(P["via_size_mm"]), float(P["via_drill_mm"])
    W_SIG, W_PWR = float(P["track_width_mm"]), float(P["power_track_width_mm"])
    MAX_POPS = int(C["max_pops"])
    RIP_UP = bool(C["rip_up"])
    RIP_MAX = int(C["rip_max_victims"])
    RIP_COST = int(C["rip_cost"])
    RIP_TRIES = max(1, int(C["rip_tries"]))
    USE_FRONT = bool(C["use_front"])
    only = {n.strip() for n in args.only.split(",") if n.strip()}
    # Critical classes ([[route.critical]]): a net in one is laid at the
    # class's width and only on the class's layers, here as everywhere.
    try:
        CRIT = _critical.load(cfg, _critical.net_names(args.netlist))
    except _critical.CriticalError as exc:
        fail(str(exc))
    TOTAL_BUDGET_S = float(C["total_budget_s"])

    power_patterns = list(cfg.get("nets", {}).get("power", {}).get("patterns") or [])
    # Skipped: pour nets (post_route_fix owns those — a pour-net cluster is
    # served by the plane, not by a track), and nets a pre-route pass owns (a
    # thin stub bridged onto a matched RF trunk wrecks the matching).  The
    # pour list is filled in from the board itself below.
    skip = {p["net"] for p in (route_cfg.get("pours") or []) if p.get("net")}
    skip |= {z["net"] for z in (cfg.get("zones", {}).get("pour") or []) if z.get("net")}
    skip |= set(route_cfg.get("fixed_nets") or [])
    skip |= set(route_cfg.get("completion", {}).get("skip_nets") or [])

    def mm(v):
        return pcbnew.FromMM(v)

    def _seg_box_dist(ax, ay, bx, by, x1, y1, x2, y2):
        """Minimum distance from segment AB to the axis-aligned box; 0 if they
        touch or cross. Exact: for a segment and a convex box the minimum is at
        a box corner or a segment end unless the two intersect."""
        def pt_seg(px, py):
            dx, dy = bx - ax, by - ay
            ll = dx * dx + dy * dy
            tt = 0 if ll == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / ll))
            return math.hypot(px - (ax + tt * dx), py - (ay + tt * dy))

        def pt_box(px, py):
            return math.hypot(max(x1 - px, 0, px - x2), max(y1 - py, 0, py - y2))

        def inside(px, py):
            return x1 <= px <= x2 and y1 <= py <= y2

        if inside(ax, ay) or inside(bx, by):
            return 0.0
        # segment crossing an edge of the box: cheap Liang-Barsky clip test
        dx, dy = bx - ax, by - ay
        t0, t1 = 0.0, 1.0
        for p, q in ((-dx, ax - x1), (dx, x2 - ax), (-dy, ay - y1), (dy, y2 - ay)):
            if p == 0:
                if q < 0:
                    break
                continue
            r = q / p
            if p < 0:
                t0 = max(t0, r)
            else:
                t1 = min(t1, r)
            if t0 > t1:
                break
        else:
            return 0.0
        return min(pt_seg(x1, y1), pt_seg(x2, y1), pt_seg(x1, y2), pt_seg(x2, y2),
                   pt_box(ax, ay), pt_box(bx, by))

    def tm(v):
        return pcbnew.ToMM(int(v))

    pcb_path = Path(args.board)
    segs_before = count_segments(pcb_path)
    b = pcbnew.LoadBoard(str(pcb_path))
    if b is None:
        fail(f"pcbnew could not load {pcb_path} (KiCad major mismatch?)")

    lay_cfg = cfg.get("layers", {})
    copper_names = copper_layers(cfg)
    plane_names = list(lay_cfg.get("planes") or [])
    front_name = lay_cfg.get("front", "F_Cu")
    back_name = lay_cfg.get("back", "B_Cu")

    def lid(name):
        i = b.GetLayerID(layer_name(name))
        if i < 0:
            fail(f"layer {layer_name(name)} is not on this board")
        return i

    ids = {n: lid(n) for n in copper_names}
    if front_name not in copper_names or back_name not in copper_names:
        fail(f"[layers] front/back must be in [layers] copper={copper_names}")
    fcu, bcu = ids[front_name], ids[back_name]
    all_cu = [ids[n] for n in copper_names]
    routable = [n for n in copper_names if n not in plane_names]
    if front_name not in routable:
        fail(f"[layers] front={front_name} is declared a plane")
    link_order = ([back_name] if back_name in routable and back_name != front_name else [])
    link_order += [n for n in routable if n not in (front_name, back_name)]
    link_layers = [(ids[n], layer_name(n)) for n in link_order]
    if not link_layers:
        fail("no link layer available — every layer but the front is a plane")

    bb = b.GetBoardEdgesBoundingBox()
    ox, oy = bb.GetLeft(), bb.GetTop()
    W, H = tm(bb.GetWidth()), tm(bb.GetHeight())
    nx, ny = int(W / GRID), int(H / GRID)
    if nx < 3 or ny < 3:
        fail("board edge bounding box is degenerate — is Edge.Cuts drawn?")

    def to_cell(x, y):
        return (min(nx - 1, max(0, int(tm(x - ox) / GRID))),
                min(ny - 1, max(0, int(tm(y - oy) / GRID))))

    def to_abs(cx, cy):
        return (ox + mm((cx + 0.5) * GRID), oy + mm((cy + 0.5) * GRID))

    def is_power(name: str) -> bool:
        return any(fnmatch(name, p) for p in power_patterns)

    def net_w(name: str) -> float:
        c = CRIT.class_of(name)
        if c is not None and c.width_mm:
            return c.width_mm
        return W_PWR if is_power(name) else W_SIG

    _crit_layers: dict[str, list] = {}

    def net_layers(name: str, layers: list) -> list:
        """`layers`, or the class's own layers for a critical net that names them."""
        c = CRIT.class_of(name)
        if c is None or not c.layers:
            return layers
        if c.name not in _crit_layers:
            got = []
            for raw in c.layers:
                lid = b.GetLayerID(layer_name(raw))
                if lid < 0:
                    fail(f"[[route.critical]] {c.name!r}: layer {raw!r} is not on this board")
                got.append((lid, layer_name(raw)))
            _crit_layers[c.name] = got
        return _crit_layers[c.name]

    def via_radius(v):
        # KiCad 10: PCB_VIA.GetWidth() without a layer argument asserts and
        # returns garbage (padstacks made the width per-layer).
        try:
            return v.GetWidth(fcu) // 2
        except TypeError:
            return v.GetWidth() // 2

    # ---- exclusion boxes: the board's own rule areas + board.toml keepouts --
    # (left, right, top, bottom, notracks, novias, layer ids, outline)
    # `outline` is the rule area's own polygon, or None for a rectangle.
    # The box alone was used once: an L-shaped or notched area then closed
    # its whole bounding rectangle, and a pin standing in the notch (open
    # board by every rule) could not be left at all.
    boxes = []
    for z in b.Zones():
        if z.GetIsRuleArea() and (z.GetDoNotAllowTracks() or z.GetDoNotAllowVias()):
            lset = z.GetLayerSet()
            zb = z.GetBoundingBox()
            outline = pcbnew.SHAPE_POLY_SET(z.Outline())
            rect = (outline.OutlineCount() == 1 and outline.HoleCount(0) == 0
                    and abs(outline.Outline(0).Area() - zb.GetWidth() * zb.GetHeight())
                    < 1e-6 * max(1.0, zb.GetWidth() * zb.GetHeight()))
            boxes.append((zb.GetLeft(), zb.GetRight(), zb.GetTop(), zb.GetBottom(),
                          bool(z.GetDoNotAllowTracks()), bool(z.GetDoNotAllowVias()),
                          {l for l in all_cu if lset.Contains(l)},
                          None if rect else outline))

    def area_hits_seg(box, x0, y0, x1, y1, hw):
        """Does a track of half-width hw touch this no-track area?"""
        left, right, top, bottom = box[:4]
        if _seg_box_dist(x0, y0, x1, y1, left, top, right, bottom) - hw >= 0:
            return False
        outline = box[7]
        if outline is None:
            return True
        # walked in steps well under the narrowest thing a rule is about
        n = max(1, int(math.hypot(x1 - x0, y1 - y0) / mm(0.05)) + 1)
        return any(outline.Contains(pcbnew.VECTOR2I(int(x0 + (x1 - x0) * k / n),
                                                    int(y0 + (y1 - y0) * k / n)), -1, int(hw))
                   for k in range(n + 1))

    def area_hits_disc(box, x, y, r):
        left, right, top, bottom = box[:4]
        if not (left - r < x < right + r and top - r < y < bottom + r):
            return False
        return box[7] is None or box[7].Contains(pcbnew.VECTOR2I(int(x), int(y)), -1, int(r))

    _area_cells = {}

    def area_cells(box):
        """The grid cells whose centre is in the area."""
        key = id(box)
        if key not in _area_cells:
            cx0, cy0 = to_cell(box[0], box[2])
            cx1, cy1 = to_cell(box[1], box[3])
            cells = []
            for cy in range(max(0, cy0), min(ny - 1, cy1) + 1):
                for cx in range(max(0, cx0), min(nx - 1, cx1) + 1):
                    if box[7] is None or box[7].Contains(pcbnew.VECTOR2I(*to_abs(cx, cy)), -1,
                                                         int(mm(GRID) / 2)):
                        cells.append(cy * nx + cx)
            _area_cells[key] = cells
        return _area_cells[key]
    # The same `[[keepouts]]` schema add_keepouts.py materialises into rule
    # areas, read again so this pass is correct on a board where that pass has
    # not run — and honouring the same `allow_tracks` / `allow_vias` opt-outs,
    # so a keepout that only bans pours does not silently ban routing too.
    ids_by_layer_name = {layer_name(n): i for n, i in ids.items()}
    ko_frame = board_frame(b)
    for ko in cfg.get("keepouts", []):
        try:
            x1, y1, x2, y2 = (float(ko["x1"]), float(ko["y1"]),
                              float(ko["x2"]), float(ko["y2"]))
        except (KeyError, TypeError, ValueError):
            fail(f"[[keepouts]] {ko.get('name', '?')}: needs x1,y1,x2,y2 in mm")
        # config is board-frame (bottom-left, Y-up) — see _lib.board_frame
        x1, y1 = to_kicad_xy(ko_frame, x1, y1)
        x2, y2 = to_kicad_xy(ko_frame, x2, y2)
        names = ko.get("layers") or list(ids_by_layer_name)
        lys = {ids_by_layer_name[layer_name(n)] for n in names
               if layer_name(n) in ids_by_layer_name}
        notracks = not bool(ko.get("allow_tracks", False))
        novias = not bool(ko.get("allow_vias", False))
        if not (notracks or novias):
            continue
        boxes.append((mm(min(x1, x2)), mm(max(x1, x2)), mm(min(y1, y2)), mm(max(y1, y2)),
                      notracks, novias, lys, None))

    # ---- collect copper ------------------------------------------------------
    # extra = the pad's own clearance override, which the router cannot see in
    # the DSN (Specctra's clearance model is per-netclass) — the same pads
    # export_dsn.py fences off with injected keepouts.
    pads = []      # (x, y, hx, hy, net, layers:set, extra)
    pad_labels = []   # "REF.pad", parallel to pads, for the graze log
    pad_objs = []     # the PAD itself, parallel to pads, for exact-shape checks
    for fp in b.GetFootprints():
        for p in fp.Pads():
            pos = p.GetPosition()
            sz = p.GetSize()
            if p.GetAttribute() in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH):
                lay = set(all_cu)
            else:
                ls = p.GetLayerSet()
                lay = {l for l in all_cu if ls.Contains(l)}
            extra = 0
            if p.GetNetCode() <= 0:
                try:
                    lc = p.GetLocalClearance()
                except TypeError:
                    lc = p.GetLocalClearance(None)
                extra = int(lc or 0)
            # GetSize() is the UNROTATED pad. A rectangular pad on a part at
            # 90/270 has its long axis the other way, and applying the box in
            # the wrong axis is how via_site_ok cleared a via sitting ON C38
            # pad 2 (rot 90) and another ON J8 pad 5 (rot 270): five shorts,
            # five mask bridges and three hole-clearance errors from two
            # escape vias. post_route_fix already swaps the axes; this is the
            # same rule, one pass along.
            #
            # And GetSize() is the ANCHOR of a custom-shaped pad, not its
            # copper: the JST-GH mounting-peg pads are drawn from primitives,
            # so a 2.0mm entry_site stub was cleared against a box far smaller
            # than the peg and landed 0.021mm from it. The bounding box is the
            # copper for every shape, rotated or not, so use that. It is
            # conservative on a 45-degree pad; that is the right direction.
            #
            # The bounding box ALONE. A first version took max(bbox, GetSize())
            # per axis as a belt-and-braces guard, and that put the rotation bug
            # straight back in the other axis: a rotated MSOP pad's sz.x is its
            # unrotated 1.5mm length, so the box came out 3.0mm wide for a pad
            # 0.35mm wide, and every track legitimately passing the pad row
            # read as inside it by up to 0.35mm. Measured: 89 segments stripped,
            # 62 nets unconnected.
            bb = p.GetBoundingBox()
            hx = bb.GetWidth() // 2
            hy = bb.GetHeight() // 2
            cx, cy = bb.GetCenter().x, bb.GetCenter().y
            pads.append((cx, cy, hx + mm(0.1), hy + mm(0.1),
                         p.GetNetCode(), lay, extra))
            pad_labels.append(f"{fp.GetReference()}.{p.GetPadName()}")
            pad_objs.append(p)

    # ---- step 0: strip router copper violating those invisible rings ---------
    # The ring is _rules.pad_ring: pad half extent + its clearance, the same
    # circle export_dsn fences the router out of. It used to be built from
    # the +0.1 mm padded box above, so this pass stripped a ring 0.1 mm wider
    # than the router had been told about -- legal router copper, and one net
    # lost per run for every fiducial beside a routing corridor.
    ringed = []
    for i, p in enumerate(pad_objs):
        ring = _rules.pad_ring(p)
        if ring is not None:
            ringed.append((ring[0], ring[1], ring[2], pads[i][5], 0))
    kill = []
    for t in b.GetTracks():
        if t.Type() == pcbnew.PCB_VIA_T:
            p = t.GetPosition()
            r = via_radius(t)
            for x, y, pr, lay, extra in ringed:
                if math.hypot(p.x - x, p.y - y) < pr + extra + r:
                    kill.append(t)
                    break
        else:
            s, e = t.GetStart(), t.GetEnd()
            hw = t.GetWidth() // 2
            for x, y, pr, lay, extra in ringed:
                if t.GetLayer() not in lay:
                    continue
                dx, dy = e.x - s.x, e.y - s.y
                ll = dx * dx + dy * dy
                tt = 0 if ll == 0 else max(0, min(1, ((x - s.x) * dx + (y - s.y) * dy) / ll))
                d = math.hypot(x - (s.x + tt * dx), y - (s.y + tt * dy))
                if d < pr + extra + hw:
                    kill.append(t)
                    break
    n_ring = len(kill)

    # ---- step 0b: strip router segments that graze a foreign via -------------
    # Freerouting lays the odd track 20-90 um closer to a PRE-PLACED via (a
    # fanout escape, a stitching via) than its own rule, and which net it
    # picks moves run to run: a bus line, then a supply, then an enable. A nudge
    # tool cannot fix it -- the shortfall exceeds the nudge budget and the
    # via is fixed by design -- but this pass can: the segment goes, the net
    # falls into the completion set below, and the A* re-lays it through
    # path_ok at the real clearance. Deterministic, and it uses copper this
    # pass already knows how to place. Collected BEFORE any Remove(), like the
    # ring strip above: the wrappers go stale after the first one.
    via_snap = []
    seg_snap = []
    for t in b.GetTracks():
        if t.Type() == pcbnew.PCB_VIA_T:
            p = t.GetPosition()
            via_snap.append((p.x, p.y, via_radius(t), t.GetNetCode(),
                             _rules.own_clearance_iu(t, fcu, RULE)))
        elif id(t) not in {id(k) for k in kill}:
            s, e = t.GetStart(), t.GetEnd()
            seg_snap.append((t, s.x, s.y, e.x, e.y, t.GetWidth() // 2,
                             t.GetNetCode(),
                             _rules.own_clearance_iu(t, t.GetLayer(), RULE)))
    # Foreign PADS too, the same way: the next run's grazes were two tracks
    # against pads of other nets, both under 0.15 mm.
    # `pads` carries a +0.1 mm pad here already, so the threshold is lowered
    # by that much -- comparing the padded box against the rule would strip
    # legitimate copper at 0.2 mm.
    #
    # THE THRESHOLD IS THE DRC RULE, NOT THIS PASS'S OWN CLEARANCE. DRC holds
    # a pair to the larger of the two items' clearances (pcbnew's
    # GetOwnClearance: netclass or local override). This used to compare
    # against CLEAR, the margin for copper this pass adds: with the router at
    # 0.127 mm and CLEAR at 0.13 it stripped segments the router had placed
    # legally, then could not re-route five of the nets it had cut.
    pad_snap = [(px, py, hx - mm(0.1), hy - mm(0.1), pnet, lay, pad_labels[i], pad_objs[i])
                for i, (px, py, hx, hy, pnet, lay, _extra) in enumerate(pads)
                if pnet > 0]
    grazed = []
    detail = []      # (d_mm, description) for the worst few, so a wrong
                     # geometry model names itself instead of hiding in a count
    worst_rule = RULE
    for t, x0, y0, x1, y1, hw, nc, seg_clr in seg_snap:
        dx, dy = x1 - x0, y1 - y0
        ll = dx * dx + dy * dy
        hit = None
        for vx, vy, vr, vnc, via_clr in via_snap:
            if vnc == nc:
                continue
            tt = 0 if ll == 0 else max(0, min(1, ((vx - x0) * dx + (vy - y0) * dy) / ll))
            d = math.hypot(vx - (x0 + tt * dx), vy - (y0 + tt * dy)) - hw - vr
            if d < _rules.strip_clearance_iu(seg_clr, via_clr):
                hit = d
                worst_rule = max(seg_clr, via_clr)
                detail.append((tm(d), f"{b.FindNet(nc).GetNetname()} seg on "
                               f"{b.GetLayerName(t.GetLayer())} vs via "
                               f"[{b.FindNet(vnc).GetNetname()}]"))
                break
        if hit is None:
            lay_t = t.GetLayer()
            for px, py, hx, hy, pnet, lay, label, pad_obj in pad_snap:
                if pnet == nc or lay_t not in lay:
                    continue
                # Exact segment-to-box distance. The first version projected
                # the pad CENTRE onto the segment and took a Chebyshev
                # distance from there, which is fine head-on and wrong by up
                # to a factor of two on a 45-degree approach: 74 power tracks
                # at a legal 0.15+ mm from 0402 GND pads read as 0.05 mm and
                # were stripped. Between a segment and an axis-aligned box the
                # minimum is attained at a corner of the box or an end of the
                # segment, unless they intersect, so that is what is measured.
                d = _seg_box_dist(x0, y0, x1, y1, px - hx, py - hy, px + hx, py + hy) - hw
                pair = _rules.strip_clearance_iu(
                    seg_clr, _rules.own_clearance_iu(pad_obj, lay_t, RULE))
                if d >= pair:
                    continue
                # The box is a PREFILTER. A roundrect pad has no corner where
                # its box does, and on a diagonal approach that is worth
                # r*(sqrt(2)-1): C13.2 measured 0.074 mm to the box corner and
                # 0.159 mm to the copper, which is why DRC passes it and a box
                # test does not. Confirm against pcbnew's own effective shape
                # -- the geometry DRC uses -- so this pass and DRC agree by
                # construction. Only the few box-hits pay for the SWIG call.
                seg_shape = pcbnew.SHAPE_SEGMENT(pcbnew.VECTOR2I(int(x0), int(y0)),
                                                 pcbnew.VECTOR2I(int(x1), int(y1)),
                                                 int(2 * hw))
                if not pad_obj.GetEffectiveShape(lay_t).Collide(seg_shape, int(pair)):
                    continue
                hit = d
                worst_rule = pair
                detail.append((tm(d), f"{b.FindNet(nc).GetNetname()} seg on "
                               f"{b.GetLayerName(lay_t)} {tm(x0):.2f},{tm(y0):.2f}->"
                               f"{tm(x1):.2f},{tm(y1):.2f} w{tm(2 * hw):.2f} vs pad "
                               f"{label} [{b.FindNet(pnet).GetNetname()}] box "
                               f"{tm(2 * hx):.2f}x{tm(2 * hy):.2f} at {tm(px):.2f},{tm(py):.2f}"))
                break
        if hit is not None:
            grazed.append((t, tm(hit)))
    kill += [t for t, _d in grazed]

    # Locked copper is somebody's decision and is never removed, here as in
    # every other pass. A locked track or via that sits too close stays, and
    # DRC reports it: an error to fix where the copper was laid, not a track
    # that vanishes and comes back somewhere else.
    ring_ids = {id(t) for t in kill[:n_ring]}
    spared_locked = [t for t in kill if t.IsLocked()]
    if spared_locked:
        kill = [t for t in kill if not t.IsLocked()]
        grazed = [(t, d) for t, d in grazed if not t.IsLocked()]
        n_ring = sum(1 for t in kill if id(t) in ring_ids)
        log(f"  {len(spared_locked)} LOCKED item(s) too close to a foreign via or pad were "
            f"left in place (nets {sorted({t.GetNetname() for t in spared_locked})}); "
            f"DRC will report them")

    # Recorded before removal: these nets were connected until THIS pass cut
    # them, so completing them is repair, not redundancy (route.py checks).
    stripped_nets = sorted({t.GetNetname() for t in kill} - {""})
    for t in kill:
        b.Remove(t)
    if n_ring:
        log(f"  stripped {n_ring} router item(s) inside clearance-override pad rings")
    if grazed:
        log(f"  stripped {len(grazed)} router segment(s) grazing a foreign via/pad "
            f"(worst {min(d for _t, d in grazed):.3f} mm, under the DRC rule of "
            f"{tm(worst_rule):.3f} mm); "
            f"their nets re-enter the completion set")
        for d, desc in sorted(detail)[:6]:
            log(f"      {d:+.3f} mm  {desc}")

    vias = []      # (x, y, r, net)
    segs = []      # (x0, y0, x1, y1, halfw, net, layer)
    via_objs = []  # the PCB_VIA, parallel to vias
    seg_objs = []  # the PCB_TRACK, parallel to segs
    locked = set() # id() of tracks KiCad has locked: never ripped
    for t in b.GetTracks():
        if t.Type() == pcbnew.PCB_VIA_T:
            p = t.GetPosition()
            vias.append((p.x, p.y, via_radius(t), t.GetNetCode()))
            via_objs.append(t)
        else:
            s, e = t.GetStart(), t.GetEnd()
            segs.append((s.x, s.y, e.x, e.y, t.GetWidth() // 2,
                         t.GetNetCode(), t.GetLayer()))
            seg_objs.append(t)
            if t.IsLocked():
                locked.add(len(segs) - 1)

    # Copper that was on the board before the autorouter ran is somebody's
    # deliberate work (fanout escapes, a pre-route pass, a learned pre-route
    # from the retry ladder). Rip-up may only displace what the router laid.
    def seg_key(x0, y0, x1, y1, layer):
        a, c = (int(x0), int(y0)), (int(x1), int(y1))
        return (layer, min(a, c), max(a, c))

    protected = set()
    if args.protect:
        pb = pcbnew.LoadBoard(str(args.protect))
        if pb is None:
            fail(f"pcbnew could not load --protect {args.protect}")
        for t in pb.GetTracks():
            if t.Type() != pcbnew.PCB_VIA_T:
                s, e = t.GetStart(), t.GetEnd()
                protected.add(seg_key(s.x, s.y, e.x, e.y, t.GetLayer()))

    # ---- obstacle grids per routable layer ----------------------------------
    # grid[cy*nx+cx] = netcode+2 of sole owner, 1 = hard obstacle, 0 = free
    def blank():
        g = [0] * (nx * ny)
        # board edge margin
        m = int(EDGE_MARGIN / GRID) + 1
        for cy in range(ny):
            for cx in range(nx):
                if cx < m or cy < m or cx >= nx - m or cy >= ny - m:
                    g[cy * nx + cx] = 1
        return g

    def mark_disc(g, x, y, r_mm, code):
        cx0, cy0 = to_cell(x - mm(r_mm), y - mm(r_mm))
        cx1, cy1 = to_cell(x + mm(r_mm), y + mm(r_mm))
        for cy in range(cy0, cy1 + 1):
            for cx in range(cx0, cx1 + 1):
                ax, ay = to_abs(cx, cy)
                if math.hypot(tm(ax - x), tm(ay - y)) <= r_mm:
                    i = cy * nx + cx
                    if g[i] != code:
                        g[i] = 1 if g[i] else code

    def mark_rect(g, x, y, hx, hy, infl_mm, code):
        cx0, cy0 = to_cell(x - hx - mm(infl_mm), y - hy - mm(infl_mm))
        cx1, cy1 = to_cell(x + hx + mm(infl_mm), y + hy + mm(infl_mm))
        for cy in range(cy0, cy1 + 1):
            for cx in range(cx0, cx1 + 1):
                i = cy * nx + cx
                if g[i] != code:
                    g[i] = 1 if g[i] else code

    def mark_seg(g, x0, y0, x1, y1, r_mm, code):
        steps = max(1, int(math.hypot(tm(x1 - x0), tm(y1 - y0)) / (GRID * 0.5)))
        for q in range(steps + 1):
            x = x0 + (x1 - x0) * q // steps
            y = y0 + (y1 - y0) * q // steps
            mark_disc(g, x, y, r_mm, code)

    def mark_rect_exact(g, x, y, hx, hy, infl_mm, code):
        r = mm(infl_mm)
        cx0, cy0 = to_cell(x - hx - r, y - hy - r)
        cx1, cy1 = to_cell(x + hx + r, y + hy + r)
        for cy in range(max(0, cy0), min(ny - 1, cy1) + 1):
            for cx in range(max(0, cx0), min(nx - 1, cx1) + 1):
                ax, ay = to_abs(cx, cy)
                if math.hypot(max(abs(ax - x) - hx, 0), max(abs(ay - y) - hy, 0)) <= r:
                    i = cy * nx + cx
                    if g[i] != code:
                        g[i] = 1 if g[i] else code

    def build_grid(layer, trace_half_mm, with_segs=True, tight=False):
        g = blank()
        if tight:
            # The exact need and no more: a cell is blocked only where a
            # track centred on it would break the rule. What the search finds
            # on this grid is NOT trusted -- every segment is then checked
            # against the real copper (track_ok) before it is laid.
            infl = trace_half_mm + CLEAR
            for box in boxes:
                if not box[4] or layer not in box[6]:
                    continue
                for i_ in area_cells(box):
                    g[i_] = 1
            for x, y, hx, hy, net, lay, extra in pads:
                if layer in lay:
                    mark_rect_exact(g, x, y, hx - mm(0.1), hy - mm(0.1), infl + tm(extra),
                                    net + 2 if not extra else 1)
            for x, y, r, net in vias:
                mark_disc(g, x, y, tm(r) + infl, net + 2)
            if with_segs:
                for x0, y0, x1, y1, hw, net, lay in segs:
                    if lay == layer:
                        mark_seg(g, x0, y0, x1, y1, tm(hw) + infl, net + 2)
            return g
        # Plus half a cell. The A* walks cell CENTRES, and an obstacle is
        # marked only where a centre falls inside it, so a path can hug a
        # via by up to half a cell -- GRID/2 = 0.125 mm at the default 0.25
        # -- closer than the inflated radius says. Measured: a completion
        # link on In2 landed 0.1275 mm from a fixed fanout via against a
        # 0.15 mm rule, the last DRC error on the board. Every other check
        # in this pass is exact; the grid is the one place quantisation can
        # leak, so it carries the margin.
        infl = trace_half_mm + CLEAR + GRID * 0.5
        for box in boxes:
            if not box[4] or layer not in box[6]:
                continue
            for i_ in area_cells(box):
                g[i_] = 1
        for x, y, hx, hy, net, lay, extra in pads:
            if layer in lay:
                mark_rect(g, x, y, hx, hy, infl + tm(extra), net + 2 if not extra else 1)
        for x, y, r, net in vias:
            mark_disc(g, x, y, tm(r) + infl, net + 2)
        if with_segs:
            for x0, y0, x1, y1, hw, net, lay in segs:
                if lay == layer:
                    mark_seg(g, x0, y0, x1, y1, tm(hw) + infl, net + 2)
        return g

    def seg_cells(layer, trace_half_mm, tight=False):
        """cell -> indices of the segments on `layer` whose keep-clear zone
        (for a new trace of this half width) covers it. The rip-up search
        reads this to know WHOSE copper a path would have to cross."""
        infl = trace_half_mm + CLEAR + (0 if tight else GRID * 0.5)
        own = defaultdict(set)
        for idx, (x0, y0, x1, y1, hw, _net, lay) in enumerate(segs):
            if lay != layer:
                continue
            r_mm = tm(hw) + infl
            steps = max(1, int(math.hypot(tm(x1 - x0), tm(y1 - y0)) / (GRID * 0.5)))
            for q in range(steps + 1):
                x = x0 + (x1 - x0) * q // steps
                y = y0 + (y1 - y0) * q // steps
                cx0, cy0 = to_cell(x - mm(r_mm), y - mm(r_mm))
                cx1, cy1 = to_cell(x + mm(r_mm), y + mm(r_mm))
                for cy in range(cy0, cy1 + 1):
                    for cx in range(cx0, cx1 + 1):
                        ax, ay = to_abs(cx, cy)
                        if math.hypot(tm(ax - x), tm(ay - y)) <= r_mm:
                            own[cy * nx + cx].add(idx)
        return own

    # ---- clustering (loose union-find, generous tolerance) -------------------
    def clusters_for(nc):
        items = []   # [x, y, kind, layers, radius]
        for x, y, hx, hy, net, lay, extra in pads:
            if net == nc:
                items.append([x, y, "pad", lay, max(hx, hy)])
        for x, y, r, net in vias:
            if net == nc:
                items.append([x, y, "via", set(all_cu), r])
        seg_ends = []
        for x0, y0, x1, y1, hw, net, lay in segs:
            if net == nc:
                seg_ends.append(len(items))
                items.append([x0, y0, "seg", {lay}, hw])
                items.append([x1, y1, "seg", {lay}, hw])
        n = len(items)
        par = list(range(n))

        def find(i):
            while par[i] != i:
                par[i] = par[par[i]]
                i = par[i]
            return i

        # A segment's two ends are one piece of copper. Without this union
        # a single track from pad A to pad B clusters as {A, near end} and
        # {B, far end}: every routed net with a segment longer than its own
        # width looked broken. Measured on the example (2026-09-30): pcbnew
        # counted 0 missing links before this pass, and it still found 26
        # nets "needing completion", laid 98 redundant links (292 segments,
        # 92 of them exact duplicates that cleanup_pass then deleted), and
        # reported 14 nets as NO PATH FOUND.
        for i in seg_ends:
            ri, rj = find(i), find(i + 1)
            if ri != rj:
                par[ri] = rj

        for i in range(n):
            for j in range(i + 1, n):
                a, c = items[i], items[j]
                if a[3] & c[3] or a[2] == "via" or c[2] == "via":
                    tol = a[4] + c[4] + mm(0.05)
                    if math.hypot(a[0] - c[0], a[1] - c[1]) <= tol:
                        ri, rj = find(i), find(j)
                        if ri != rj:
                            par[ri] = rj
        # T-junctions: a track end (or a via) landing on the BODY of another
        # track of the net, away from both its ends, is connected copper. The
        # endpoint test above cannot see it, and a net read as broken here gets
        # a redundant link -- or, as a rip-up victim, is "re-routed" for nothing.
        for k in seg_ends:
            x0, y0, x1, y1 = items[k][0], items[k][1], items[k + 1][0], items[k + 1][1]
            lay, hw = items[k][3], items[k][4]
            dx, dy = x1 - x0, y1 - y0
            ll = dx * dx + dy * dy
            if ll == 0:
                continue
            for j in range(n):
                if j == k or j == k + 1 or items[j][2] == "pad":
                    continue
                if items[j][2] == "seg" and not (items[j][3] & lay):
                    continue
                px, py = items[j][0], items[j][1]
                tt = max(0.0, min(1.0, ((px - x0) * dx + (py - y0) * dy) / ll))
                if math.hypot(px - (x0 + tt * dx), py - (y0 + tt * dy)) <= hw + mm(0.01):
                    ri, rj = find(j), find(k)
                    if ri != rj:
                        par[ri] = rj
        cl = defaultdict(list)
        for i in range(n):
            cl[find(i)].append(items[i])
        return list(cl.values())

    # ---- primitive emitters (update obstacle sources too) --------------------
    def add_via(x, y, net):
        v = pcbnew.PCB_VIA(b)
        v.SetPosition(pcbnew.VECTOR2I(int(x), int(y)))
        v.SetWidth(mm(VIA_D))
        v.SetDrill(mm(VIA_DR))
        v.SetViaType(pcbnew.VIATYPE_THROUGH)
        v.SetLayerPair(fcu, bcu)
        v.SetNet(net)
        if args.lock:
            v.SetLocked(True)
        b.Add(v)
        vias.append((int(x), int(y), mm(VIA_D) // 2, net.GetNetCode()))
        via_objs.append(v)
        if journal is not None:
            journal.append(("via", v))

    def add_track(x0, y0, x1, y1, net, layer, w_mm):
        t = pcbnew.PCB_TRACK(b)
        t.SetStart(pcbnew.VECTOR2I(int(x0), int(y0)))
        t.SetEnd(pcbnew.VECTOR2I(int(x1), int(y1)))
        t.SetWidth(mm(w_mm))
        t.SetLayer(layer)
        t.SetNet(net)
        if args.lock:
            t.SetLocked(True)
        b.Add(t)
        segs.append((int(x0), int(y0), int(x1), int(y1), mm(w_mm) // 2,
                     net.GetNetCode(), layer))
        seg_objs.append(t)
        if journal is not None:
            journal.append(("seg", t))

    # ---- rip-up bookkeeping --------------------------------------------------
    # Everything a rip-up attempt adds or removes goes in the journal, so an
    # attempt that cannot put its victims back is undone exactly: the board
    # is never left worse than the plain completion pass would have left it.
    journal = None
    # Every item taken off the board is kept referenced here until the pass
    # ends. A wrapper pcbnew has handed back is OWNED by Python once the item
    # is removed, and dropping the last reference frees the C++ object while
    # the board may still hold pointers into it. A segfault right after a
    # second undone rip-up on a large board (no traceback) is
    # consistent with that; nothing here needs the memory back.
    graveyard = []

    def remove_segs(idxs):
        nonlocal segs, seg_objs, locked
        idxs = set(idxs)
        for i in sorted(idxs):
            graveyard.append(seg_objs[i])
            b.Remove(seg_objs[i])
            if journal is not None:
                journal.append(("rm", segs[i]))
        keep = [i for i in range(len(segs)) if i not in idxs]
        remap = {old: new for new, old in enumerate(keep)}
        locked = {remap[i] for i in locked if i in remap}
        segs = [segs[i] for i in keep]
        seg_objs = [seg_objs[i] for i in keep]
        grids.clear()

    def rollback(mark):
        nonlocal journal, segs, seg_objs, vias, via_objs
        log_j, journal = journal, None
        for kind, what in reversed(log_j[mark:]):
            if kind == "seg":
                i = next(k for k in range(len(seg_objs) - 1, -1, -1) if seg_objs[k] is what)
                graveyard.append(what)
                b.Remove(what)
                del segs[i], seg_objs[i]
            elif kind == "via":
                i = next(k for k in range(len(via_objs) - 1, -1, -1) if via_objs[k] is what)
                graveyard.append(what)
                b.Remove(what)
                del vias[i], via_objs[i]
            else:
                x0, y0, x1, y1, hw, nc_, layer = what
                add_track(x0, y0, x1, y1, net_by_code[nc_], layer, tm(hw * 2))
        del log_j[mark:]
        journal = log_j
        grids.clear()

    # The pads the via-in-pad gate protects, by the gate's own test
    # (_rules). This pass had its own, for front-side pads only: a net ending
    # on a bottom-side land got its via in the middle of that land, passed
    # every check here, and failed the gate when the whole route was done.
    vip_pads = _rules.protected_pads(b, rules)

    def via_site_ok(x, y, nc, hits=None):
        """`hits`: as in track_ok. A track in the via's way, on any layer,
        that may be ripped up is put in it and does not fail the site."""
        r = mm(VIA_D) / 2
        if any(_rules.via_on_pad(pd, x, y, int(r)) for pd in vip_pads):
            return False
        if not (mm(EDGE_MARGIN + 0.3) < x - ox < mm(W - EDGE_MARGIN - 0.3) and
                mm(EDGE_MARGIN + 0.3) < y - oy < mm(H - EDGE_MARGIN - 0.3)):
            return False
        # a through via punches every layer, so any no-via box excludes it
        for box in boxes:
            if box[5] and area_hits_disc(box, x, y, r):
                return False
        disc = None
        for i, (px, py, hx, hy, net, lay, extra) in enumerate(pads):
            d = max(abs(x - px) - hx, abs(y - py) - hy)
            if net == nc and not extra:
                if fcu in lay and d < r - mm(0.05):
                    return False
                continue
            if d - r < mm(CLEAR) + extra:
                if extra:
                    return False
                # The box is the pad's padded bounding rectangle: a quick
                # no, not the answer. Beside a pad's corner it refused sites
                # that clear the copper by three times the rule, and a pad
                # shut in on its own layer then had "no via fits". The pad's
                # real shape decides, as it does for a track (track_ok).
                if disc is None:
                    disc = pcbnew.SHAPE_SEGMENT(pcbnew.VECTOR2I(int(x), int(y)),
                                                pcbnew.VECTOR2I(int(x), int(y)), int(2 * r))
                if any(pad_objs[i].GetEffectiveShape(l).Collide(disc, int(mm(CLEAR)))
                       for l in lay):
                    return False
        for vx, vy, vr, net in vias:
            d = math.hypot(x - vx, y - vy)
            if d - r - vr < (0 if net == nc else mm(CLEAR)):
                return False
        for k, (x0, y0, x1, y1, hw, net, lay) in enumerate(segs):
            if net == nc:
                continue
            # coarse point-seg distance
            dx, dy = x1 - x0, y1 - y0
            ll = dx * dx + dy * dy
            tt = 0 if ll == 0 else max(0, min(1, ((x - x0) * dx + (y - y0) * dy) / ll))
            d = math.hypot(x - (x0 + tt * dx), y - (y0 + tt * dy))
            if d - r - hw < mm(CLEAR):
                if hits is not None and rippable(k):
                    hits.add(k)
                    continue
                return False
        return True

    def stub_ok(x0, y0, x1, y1, nc, stub_hw=None, stub_layer=None):
        # stub_hw: the stub's real half-width (not shadowed by foreign segs).
        # Checks pads (via pcbnew effective shape), foreign vias, foreign segs,
        # and no-track keepout rule areas on stub_layer.
        if stub_hw is None:
            stub_hw = mm(0.1)
        if stub_layer is None:
            stub_layer = fcu
        for box in boxes:
            if box[4] and stub_layer in box[6] and area_hits_seg(box, x0, y0, x1, y1, stub_hw):
                return False
        seg_shape = None
        for i, (px, py, hx, hy, net, lay, extra) in enumerate(pads):
            if (net == nc and not extra) or stub_layer not in lay:
                continue
            d = _seg_box_dist(x0, y0, x1, y1, px - hx, py - hy, px + hx, py + hy)
            if d - stub_hw >= mm(CLEAR) + extra:
                continue
            if extra:
                return False          # clearance-override ring: the box IS the rule
            if seg_shape is None:
                seg_shape = pcbnew.SHAPE_SEGMENT(pcbnew.VECTOR2I(int(x0), int(y0)),
                                                 pcbnew.VECTOR2I(int(x1), int(y1)),
                                                 int(2 * stub_hw))
            if pad_objs[i].GetEffectiveShape(stub_layer).Collide(seg_shape, int(mm(CLEAR))):
                return False
        for vx, vy, vr, net in vias:
            if net == nc:
                continue
            dx, dy = x1 - x0, y1 - y0
            ll = dx * dx + dy * dy
            tt = 0 if ll == 0 else max(0.0, min(1.0, ((vx - x0) * dx + (vy - y0) * dy) / ll))
            d = math.hypot(vx - (x0 + tt * dx), vy - (y0 + tt * dy))
            if d - stub_hw - vr < mm(CLEAR):
                return False
        for x0s, y0s, x1s, y1s, seg_hw, net, lay in segs:
            if net == nc or lay != stub_layer:
                continue
            # coarse seg-seg distance via sampling
            for q in range(5):
                sx = x0 + (x1 - x0) * q // 4
                sy = y0 + (y1 - y0) * q // 4
                dx, dy = x1s - x0s, y1s - y0s
                ll = dx * dx + dy * dy
                tt = 0 if ll == 0 else max(0, min(1, ((sx - x0s) * dx + (sy - y0s) * dy) / ll))
                d = math.hypot(sx - (x0s + tt * dx), sy - (y0s + tt * dy))
                if d - stub_hw - seg_hw < mm(CLEAR):
                    return False
        return True

    def _seg_seg_dist(ax, ay, bx, by, cx, cy, dx, dy):
        def orient(px, py, qx, qy, rx, ry):
            v = (qx - px) * (ry - py) - (qy - py) * (rx - px)
            return (v > 0) - (v < 0)

        def pt_seg(px, py, x0, y0, x1, y1):
            ex, ey = x1 - x0, y1 - y0
            ll = ex * ex + ey * ey
            tt = 0 if ll == 0 else max(0.0, min(1.0, ((px - x0) * ex + (py - y0) * ey) / ll))
            return math.hypot(px - (x0 + tt * ex), py - (y0 + tt * ey))
        if (orient(ax, ay, bx, by, cx, cy) != orient(ax, ay, bx, by, dx, dy)
                and orient(cx, cy, dx, dy, ax, ay) != orient(cx, cy, dx, dy, bx, by)):
            return 0.0
        return min(pt_seg(ax, ay, cx, cy, dx, dy), pt_seg(bx, by, cx, cy, dx, dy),
                   pt_seg(cx, cy, ax, ay, bx, by), pt_seg(dx, dy, ax, ay, bx, by))

    def track_ok(x0, y0, x1, y1, nc, hw, layer, hits=None):
        """Exact: may a track of half-width hw run here? Pads by their real
        shape, vias and tracks by true distance, no-track areas, the edge.

        `hits`: a set. A track in the way that may be ripped up is put in it
        and does not fail the check; anything else still does."""
        for x, y in ((x0, y0), (x1, y1)):
            if not (mm(EDGE_MARGIN) + hw <= x - ox <= mm(W - EDGE_MARGIN) - hw and
                    mm(EDGE_MARGIN) + hw <= y - oy <= mm(H - EDGE_MARGIN) - hw):
                return False
        for box in boxes:
            if box[4] and layer in box[6] and area_hits_seg(box, x0, y0, x1, y1, hw):
                return False
        seg_shape = None
        for i, (px, py, hx, hy, net, lay, extra) in enumerate(pads):
            if (net == nc and not extra) or layer not in lay:
                continue
            d = _seg_box_dist(x0, y0, x1, y1, px - hx, py - hy, px + hx, py + hy)
            if d - hw >= mm(CLEAR) + extra:
                continue
            if extra:
                return False
            if seg_shape is None:
                seg_shape = pcbnew.SHAPE_SEGMENT(pcbnew.VECTOR2I(int(x0), int(y0)),
                                                 pcbnew.VECTOR2I(int(x1), int(y1)),
                                                 int(2 * hw))
            if pad_objs[i].GetEffectiveShape(layer).Collide(seg_shape, int(mm(CLEAR))):
                return False
        ex, ey = x1 - x0, y1 - y0
        ll = ex * ex + ey * ey
        for vx, vy, vr, net in vias:
            if net == nc:
                continue
            tt = 0 if ll == 0 else max(0.0, min(1.0, ((vx - x0) * ex + (vy - y0) * ey) / ll))
            if math.hypot(vx - (x0 + tt * ex), vy - (y0 + tt * ey)) - hw - vr < mm(CLEAR):
                return False
        lo_x, hi_x = min(x0, x1), max(x0, x1)
        lo_y, hi_y = min(y0, y1), max(y0, y1)
        for k, (sx0, sy0, sx1, sy1, shw, net, lay) in enumerate(segs):
            if net == nc or lay != layer:
                continue
            reach = hw + shw + mm(CLEAR)
            if (max(sx0, sx1) < lo_x - reach or min(sx0, sx1) > hi_x + reach or
                    max(sy0, sy1) < lo_y - reach or min(sy0, sy1) > hi_y + reach):
                continue
            if _seg_seg_dist(x0, y0, x1, y1, sx0, sy0, sx1, sy1) < reach:
                if hits is not None and rippable(k):
                    hits.add(k)
                    continue
                return False
        return True

    def entry_site(cluster, nc, layer, stub_hw=None, toward=None):
        """(x, y, new_via?, stub_info) giving this cluster presence on `layer`.

        `toward`: the point the link is heading for. The cluster's copper
        nearest to it is tried first -- without it the FIRST item was used,
        wherever on the board it happened to be, and a link between two
        clusters 5 mm apart could start 60 mm away."""
        if toward is not None:
            cluster = sorted(cluster, key=lambda it: math.hypot(it[0] - toward[0],
                                                                it[1] - toward[1]))
        for x, y, kind, lay, r in cluster:
            if kind == "via" or (kind in ("seg", "pad") and layer in lay):
                return (x, y, False, None)
        anchors = [(x, y, lay) for x, y, kind, lay, r in cluster if kind == "pad"] or \
                  [(x, y, lay) for x, y, kind, lay, r in cluster]
        for ax, ay, alay in anchors:
            slayer = fcu if fcu in alay else (bcu if bcu in alay else next(iter(alay), fcu))
            for ring in (0.55, 0.8, 1.1, 1.5, 2.0):
                for q in range(12):
                    x = ax + mm(ring) * math.cos(2 * math.pi * q / 12)
                    y = ay + mm(ring) * math.sin(2 * math.pi * q / 12)
                    if via_site_ok(x, y, nc) and stub_ok(ax, ay, x, y, nc, stub_hw, slayer):
                        return (int(x), int(y), True, (ax, ay, slayer))
        return None

    # A pin in a fine-pitch row has no via site on any ring round it: its
    # neighbours' tracks leave the row straight for millimetres, and every
    # point within 2 mm is inside their clearance. Reported from a large
    # board: 32 of 33 open nets ended on ONE pin of a 0.4 or 0.5 mm pitch
    # part with open board just beyond the row, and all were NO PATH FOUND
    # before the search began. So walk a straight stub out of the pad along
    # its long axis, exactly checked piece by piece, until there is room: for
    # a via when the link runs on another layer, or for the search to start
    # when it runs on the pad's own layer.
    pad_at = {(p[0], p[1]): i for i, p in enumerate(pads)}
    ESC_MAX = float(C.get("escape_max_mm", 6.0))
    ESC_STEP = 0.25
    # rings round a shut-in surface pad on which a via is tried (via_doors)
    VIA_DOOR_MIN, VIA_DOOR_MAX, VIA_DOOR_STEP = 0.45, float(C.get("via_door_max_mm", 2.0)), 0.15

    def escape_dirs(i):
        px, py, hx, hy = pads[i][:4]
        fpos = pad_objs[i].GetParentFootprint().GetBoundingBox(False).GetCenter()
        ox_, oy_ = px - fpos.x, py - fpos.y
        if hx > hy * 1.2:
            dirs = [(1, 0), (-1, 0)]
        elif hy > hx * 1.2:
            dirs = [(0, 1), (0, -1)]
        else:
            dirs = [(1, 0), (-1, 0), (0, 1), (0, -1)]
        # away from the part first: the other way is under the body
        return sorted(dirs, key=lambda d: -(d[0] * ox_ + d[1] * oy_))

    def escape_site(cluster, nc, layer, stub_hw, toward, g):
        """An entry (x, y, new_via?, stub) at the end of a straight stub out
        of one of the cluster's pads, or None."""
        code = nc + 2
        anchors = [it for it in cluster if it[2] == "pad" and (it[0], it[1]) in pad_at]
        if toward is not None:
            anchors.sort(key=lambda it: math.hypot(it[0] - toward[0], it[1] - toward[1]))
        for ax, ay, _k, alay, _r in anchors[:2]:
            i = pad_at[(ax, ay)]
            if pads[i][4] != nc:
                continue
            slayer = fcu if fcu in alay else (bcu if bcu in alay else next(iter(alay), fcu))
            same = layer in alay
            reach = max(pads[i][2], pads[i][3])
            for dx, dy in escape_dirs(i):
                lx, ly = ax, ay
                d = tm(reach)
                while d <= tm(reach) + ESC_MAX:
                    x, y = int(ax + dx * mm(d)), int(ay + dy * mm(d))
                    if not stub_ok(lx, ly, x, y, nc, stub_hw, slayer):
                        break
                    lx, ly = x, y
                    cx, cy = to_cell(x, y)
                    if not (0 < cx < nx - 1 and 0 < cy < ny - 1):
                        break
                    if same:
                        v = g[cy * nx + cx]
                        if (v == 0 or v == code) and any(
                                g[(cy + b_) * nx + cx + a_] in (0, code)
                                for a_, b_ in ((1, 0), (-1, 0), (0, 1), (0, -1))
                                if (a_, b_) != (-dx, -dy)):
                            return (x, y, False, (ax, ay, slayer))
                    elif via_site_ok(x, y, nc):
                        return (x, y, True, (ax, ay, slayer))
                    d += ESC_STEP
        return None

    def entries(cluster, nc, layer, stub_hw, toward, g):
        """The ways into a cluster, plain one first."""
        e = entry_site(cluster, nc, layer, stub_hw, toward)
        if e:
            yield e
        x = escape_site(cluster, nc, layer, stub_hw, toward, g)
        if x and (not e or (x[0], x[1]) != (e[0], e[1])):
            yield x

    # ---- A* ------------------------------------------------------------------
    # A track lying wholly inside a pad of its own net adds no copper, so it
    # cannot break a clearance the pad does not already keep. The grid does
    # not know that: every obstacle is inflated by the trace, the rule and
    # half a cell, and beside a small part that swallows the neighbouring
    # pad whole. Measured on a dense board at the default grid: the start or
    # the goal of 20 of 28 open links sat in a cell marked blocked, so the
    # search ended before its first step. These cells are always walkable.
    core_cache = {}

    def pad_core(nc, layer, w):
        key = (nc, layer, w)
        if key in core_cache:
            return core_cache[key]
        hw = mm(w) / 2 * 0.95
        offs = [(0, 0), (hw, 0), (-hw, 0), (0, hw), (0, -hw)] + \
               [(sx * hw * 0.7, sy * hw * 0.7) for sx in (1, -1) for sy in (1, -1)]
        core = set()
        for i, (px, py, hx, hy, net, lay, extra) in enumerate(pads):
            if net != nc or extra or layer not in lay:
                continue
            cx0, cy0 = to_cell(px - hx, py - hy)
            cx1, cy1 = to_cell(px + hx, py + hy)
            for cy in range(max(1, cy0), min(ny - 1, cy1 + 1)):
                for cx in range(max(1, cx0), min(nx - 1, cx1 + 1)):
                    ax, ay = to_abs(cx, cy)
                    if all(pad_objs[i].HitTest(pcbnew.VECTOR2I(int(ax + a_), int(ay + b_)))
                           for a_, b_ in offs):
                        core.add(cy * nx + cx)
        core_cache[key] = core
        return core

    def astar(g, start, goal, nc, soft=None, want_cells=False, core=(), bad=()):
        """`soft`: cell -> True where the only thing in the way is copper
        that may be ripped up. Such a cell costs RIP_COST extra, so a path
        that detours a little is preferred to one that displaces a net."""
        code = nc + 2
        s = to_cell(*start)
        t = to_cell(*goal)

        def free(cx, cy):
            i = cy * nx + cx
            v = g[i]
            return (v == 0 or v == code or i in core) and i not in bad
        if soft is not None:
            def free(cx, cy):          # noqa: F811
                i = cy * nx + cx
                v = g[i]
                return i in core or ((v == 0 or v == code) and soft.get(i, 0) >= 0)

        openh = [(0, 0, s, None)]
        came = {}
        gc = {s: 0}
        DIRS = ((1, 0), (-1, 0), (0, 1), (0, -1))
        found = False
        pops = 0
        while openh:
            pops += 1
            if pops > MAX_POPS:      # unreachable/hemmed-in goal: give up fast
                return None
            f, cost, cur, prev_dir = heapq.heappop(openh)
            if cur == t:
                found = True
                break
            if cost > gc.get(cur, 1e18):
                continue
            for d in DIRS:
                nxt = (cur[0] + d[0], cur[1] + d[1])
                if not (0 <= nxt[0] < nx and 0 <= nxt[1] < ny):
                    continue
                # never cross foreign copper — via_site_ok guarantees the
                # endpoints sit on free/own cells, so no end-zone override
                if not free(*nxt):
                    continue
                ncst = cost + 1 + (2 if prev_dir and d != prev_dir else 0)
                if soft is not None:
                    sv = soft.get(nxt[1] * nx + nxt[0], 0)
                    if sv > 0:
                        ncst += RIP_COST * sv
                if ncst < gc.get(nxt, 1e18):
                    gc[nxt] = ncst
                    came[nxt] = (cur, d)
                    h = abs(nxt[0] - t[0]) + abs(nxt[1] - t[1])
                    heapq.heappush(openh, (ncst + h, ncst, nxt, d))
        if not found:
            return None
        path = [t]
        cur = t
        while cur != s:
            cur = came[cur][0]
            path.append(cur)
        path.reverse()
        # collinear merge
        pts = [path[0]]
        for i in range(1, len(path) - 1):
            a, c, d = path[i - 1], path[i], path[i + 1]
            if (c[0] - a[0], c[1] - a[1]) != (d[0] - c[0], d[1] - c[1]):
                pts.append(c)
        pts.append(path[-1])
        return (pts, path) if want_cells else pts

    # ---- main loop -----------------------------------------------------------
    grids = {}   # (layer, width) -> obstacle grid, rebuilt lazily after emits
    dirty = set()

    def get_grid(layer, w, tight=False):
        key = (layer, w, tight)
        if key not in grids or key in dirty:
            grids[key] = build_grid(layer, w / 2, tight=tight)
            dirty.discard(key)
        return grids[key]

    # The board is the authority on what is poured: any net owning a filled
    # zone is plane-served, whatever board.toml does or does not say.
    skip |= {z.GetNetname() for z in b.Zones() if not z.GetIsRuleArea()}
    skip.discard("")

    # Net objects are looked up ONCE, here. After tracks have been removed
    # from the board, pcbnew's FindNet can hand back a bare SwigPyObject with
    # no methods (measured on a real board: the first rolled-back rip-up
    # crashed the pass on the next lookup).
    net_by_code = {}
    net_name = {}
    todo = []
    for net_i in range(b.GetNetCount()):
        net = b.FindNet(net_i)
        if net is None:
            continue
        name = net.GetNetname()
        net_by_code[net.GetNetCode()] = net
        net_name[net.GetNetCode()] = name
        if not name or name in skip or name.startswith("unconnected"):
            continue
        if only and name not in only:
            continue
        cl = clusters_for(net.GetNetCode())
        if len(cl) > 1:
            todo.append((name, net, cl))
    log(f"nets needing completion: {len(todo)}")
    if only - {name for name, _n, _c in todo}:
        log(f"  --only: nothing to do for {sorted(only - {n for n, _x, _c in todo})}")

    front_layer = (fcu, layer_name(front_name))
    if args.front_first:
        normal_layers = [front_layer] + link_layers
    else:
        normal_layers = list(link_layers)
    # The front is the densest layer, so the plain pass leaves it to the
    # autorouter. A net that would otherwise be reported unfinished has
    # nothing to lose by trying it.
    wide_layers = normal_layers + ([front_layer] if USE_FRONT and front_layer
                                   not in normal_layers else [])

    routed = 0
    pass_t0 = time.monotonic()

    def out_of_time():
        return time.monotonic() - pass_t0 > TOTAL_BUDGET_S

    def emit_link(name, net, nc, w, layer, lname, e1, e2, pts, note=""):
        nonlocal routed
        apts = [to_abs(cx, cy) for cx, cy in pts]
        apts[0] = (e1[0], e1[1])
        apts[-1] = (e2[0], e2[1])
        for e in (e1, e2):
            if e[2]:
                add_via(e[0], e[1], net)
            if e[3]:
                add_track(e[3][0], e[3][1], e[0], e[1], net, e[3][2], w)
        for q in range(len(apts) - 1):
            add_track(*apts[q], *apts[q + 1], net, layer, w)
        length = sum(math.hypot(tm(apts[q + 1][0] - apts[q][0]),
                                tm(apts[q + 1][1] - apts[q][1]))
                     for q in range(len(apts) - 1))
        log(f"  {name}: {lname} {length:.1f}mm ({len(apts) - 1} segs, w={w}){note}")
        grids.clear()
        routed += 1

    def nearest_pair(ca, cb):
        best = None
        for a in ca:
            for c in cb:
                d = math.hypot(a[0] - c[0], a[1] - c[1])
                if best is None or d < best[0]:
                    best = (d, (a[0], a[1]), (c[0], c[1]))
        return best

    def pick_pair(cl):
        """The smallest cluster and the cluster nearest to it: the shortest
        link that makes progress, not a link to the biggest island."""
        cl = sorted(cl, key=len)
        minor = cl[0]
        target = min(cl[1:], key=lambda c: nearest_pair(minor, c)[0])
        return minor, target

    def pairs(cl):
        """The links worth trying, best first: the nearest two clusters from
        their nearest copper, then the smallest cluster to the largest from
        whatever copper comes first. The second is what this pass always
        did, and it is kept because the nearest copper is often the most
        boxed in: on identical router output for one dense board the nearest
        choice alone finished nets the old one could not, and failed on
        others the old one finished. Trying both loses neither."""
        minor, target = pick_pair(cl)
        yield minor, target, True
        big = sorted(cl, key=len, reverse=True)
        yield big[-1], big[0], False

    why = {}          # net name -> the verified search's reason, the exact one
    why_layer = defaultdict(dict)     # net name -> layer -> the plain search's reason

    def end_label(cluster, toward):
        best = None
        for it in cluster:
            if it[2] == "pad" and (it[0], it[1]) in pad_at:
                d = 0 if toward is None else math.hypot(it[0] - toward[0], it[1] - toward[1])
                if best is None or d < best[0]:
                    best = (d, pad_labels[pad_at[(it[0], it[1])]])
        return best[1] if best else "a track end"

    # The plain grid keeps a margin of half a cell plus a pad allowance, about
    # double what the rule needs at the default pitch. Beside small parts
    # that closes every way out of a pad: measured on a dense board, all 28
    # open nets failed there. The last search below runs on a tight grid
    # (the exact rule, no margin) and CHECKS what it finds against the real
    # copper; a segment that fails has its cells struck out and the search
    # runs again. On that board it finished 5 of the 28 with no DRC error,
    # and named the pad that was closed in for 20 of the rest.
    MULTI = bool(C.get("multi_layer", True))
    TIGHT_TRIES = 12
    POCKET_CAP = 4000

    # A short link with one foreign track across it has no path on any single
    # layer: it has to go down, pass under, and come back up. This search
    # walks all the routable layers at once and may change layer wherever a
    # via is legal (checked exactly, on every copper layer). Nothing it
    # finds is laid before track_ok passes it.
    VIA_COST = int(C.get("via_cost", 20))

    def multi_link(name, net, w, minor, main_c, rip=False, layers=None):
        """`rip`: tracks the router laid may be crossed, at a cost; the ones
        the chosen path really touches are taken out, the path is laid, and
        their nets are routed again. All or nothing, as in rip_link."""
        nonlocal routed, journal
        nc = net.GetNetCode()
        code = nc + 2
        hw = mm(w) / 2
        _d, pa, pb = nearest_pair(minor, main_c)
        lay_ids = [l for l, _n in (layers or wide_layers)]
        lnames = dict(layers or wide_layers)
        # A through via stands on every layer. In a rip-up search the
        # tracks under it, on whichever layer, may be moved like the ones a
        # track would cross: without that a pad whose only way out is down
        # stayed shut in by inner-layer tracks nobody was allowed to touch.
        VSOFT = []
        if rip:
            VG = [build_grid(l, VIA_D / 2, with_segs=False, tight=True) for l in all_cu]
            for l in all_cu:
                s_ = {}
                for i, idxs in seg_cells(l, VIA_D / 2, tight=True).items():
                    foreign = [k for k in idxs if segs[k][5] != nc]
                    if foreign:
                        s_[i] = (max(rip_weight(segs[k][5]) for k in foreign)
                                 if all(rippable(k) for k in foreign) else -1)
                VSOFT.append(s_)
        else:
            VG = [get_grid(l, VIA_D, tight=True) for l in all_cu]
        cores = {l: pad_core(nc, l, w) for l in lay_ids}
        REACH = max(2, int(round(0.75 / GRID)))
        SOFT = {}
        if rip:
            G = {l: build_grid(l, w / 2, with_segs=False, tight=True) for l in lay_ids}
            for l in lay_ids:
                s_ = {}
                for i, idxs in seg_cells(l, w / 2, tight=True).items():
                    foreign = [k for k in idxs if segs[k][5] != nc]
                    if foreign:
                        s_[i] = (max(rip_weight(segs[k][5]) for k in foreign)
                                 if all(rippable(k) for k in foreign) else -1)
                SOFT[l] = s_
        else:
            G = {l: get_grid(l, w, tight=True) for l in lay_ids}

        def ok(l, i):
            v = G[l][i]
            if i in cores[l]:
                return True
            if not (v == 0 or v == code):
                return False
            return not rip or SOFT[l].get(i, 0) >= 0

        def toll(l, i):
            return RIP_COST * max(0, SOFT[l].get(i, 0)) if rip else 0

        def probe():
            return set() if rip else None

        def doors(cluster, toward):
            """(cell, layer) -> the exact point of the cluster's copper it is
            joined to by one straight, exactly checked track. A pad smaller
            than a grid cell has no cell of its own to start from; this is
            how the search gets on and off the grid at such a pad."""
            out = {}
            near = sorted(cluster, key=lambda it: math.hypot(it[0] - toward[0], it[1] - toward[1]))
            for x, y, kind, lay, _r in near[:4]:
                c0 = to_cell(x, y)
                for l in lay_ids:
                    if kind != "via" and l not in lay:
                        continue
                    g = G[l]
                    for dy in range(-REACH, REACH + 1):
                        for dx in range(-REACH, REACH + 1):
                            cx, cy = c0[0] + dx, c0[1] + dy
                            if not (0 < cx < nx - 1 and 0 < cy < ny - 1) or ((cx, cy), l) in out:
                                continue
                            i = cy * nx + cx
                            if not ok(l, i):
                                continue
                            ax, ay = to_abs(cx, cy)
                            if (ax, ay) == (x, y) or track_ok(x, y, ax, ay, nc, hw, l, probe()):
                                out[((cx, cy), l)] = ((x, y),)
            # ... and from points along a straight stub out of a pad: the lane
            # between a pin's neighbours is legal but rarely on a grid line.
            for x, y, kind, lay, _r in near[:6]:
                if kind != "pad" or (x, y) not in pad_at or pads[pad_at[(x, y)]][4] != nc:
                    continue
                pi = pad_at[(x, y)]
                for l in lay_ids:
                    if l not in lay:
                        continue
                    g = G[l]
                    for dx_, dy_ in escape_dirs(pi):
                        lx, ly = x, y
                        d = ESC_STEP
                        while d <= ESC_MAX:
                            px, py = int(x + dx_ * mm(d)), int(y + dy_ * mm(d))
                            if not track_ok(lx, ly, px, py, nc, hw, l, probe()):
                                break
                            lx, ly = px, py
                            c0 = to_cell(px, py)
                            for ddy in (-1, 0, 1):
                                for ddx in (-1, 0, 1):
                                    cx, cy = c0[0] + ddx, c0[1] + ddy
                                    if not (0 < cx < nx - 1 and 0 < cy < ny - 1) or ((cx, cy), l) in out:
                                        continue
                                    i = cy * nx + cx
                                    if not ok(l, i):
                                        continue
                                    ax, ay = to_abs(cx, cy)
                                    if (ax, ay) == (px, py) or track_ok(px, py, ax, ay, nc, hw, l,
                                                                        probe()):
                                        out[((cx, cy), l)] = ((x, y), (px, py))
                            d += ESC_STEP
            return out

        def via_doors(cluster, toward, by_via):
            """Doors reached through a new via beside a surface pad.

            The search steps between layers only at grid cells, and beside a
            small pad hemmed in on its own layer the one place a via fits is
            rarely on a cell: the pad was then reported walled in, "no via
            fits", with a legal site a few tenths of a millimetre off the
            grid. Here the sites are tried where they are: rings round the
            pad, each via and its stub from the pad checked exactly, and the
            search started on the other layers from the cells next to it.

            Returns (cell, layer) -> chain as doors() does, and fills
            `by_via` with (cell, layer) -> (the pad's layer, the via site).
            Asked for only when the plain doors are missing or lead nowhere,
            so it never replaces a way out that needs no via.
            """
            out = {}
            near = sorted(cluster, key=lambda it: math.hypot(it[0] - toward[0], it[1] - toward[1]))
            for x, y, kind, lay, _r in near[:4]:
                if kind != "pad" or (x, y) not in pad_at or pads[pad_at[(x, y)]][4] != nc:
                    continue
                own = [l for l in all_cu if l in lay]
                if len(own) != 1:
                    continue                      # a through pad is on every layer already
                sl = own[0]
                found = 0
                ring = VIA_DOOR_MIN
                while ring <= VIA_DOOR_MAX and found < 3:
                    for q in range(24):
                        sx = int(x + mm(ring) * math.cos(2 * math.pi * q / 24))
                        sy = int(y + mm(ring) * math.sin(2 * math.pi * q / 24))
                        if not via_site_ok(sx, sy, nc, probe()) or \
                                not track_ok(x, y, sx, sy, nc, hw, sl, probe()):
                            continue
                        c0 = to_cell(sx, sy)
                        got = False
                        for l in lay_ids:
                            if l == sl:
                                continue
                            for ddy in (-1, 0, 1):
                                for ddx in (-1, 0, 1):
                                    cx, cy = c0[0] + ddx, c0[1] + ddy
                                    if not (0 < cx < nx - 1 and 0 < cy < ny - 1) \
                                            or ((cx, cy), l) in out or not ok(l, cy * nx + cx):
                                        continue
                                    ax, ay = to_abs(cx, cy)
                                    if (ax, ay) == (sx, sy) or track_ok(sx, sy, ax, ay, nc, hw, l,
                                                                        probe()):
                                        out[((cx, cy), l)] = ((x, y), (sx, sy))
                                        by_via[((cx, cy), l)] = (sl, (sx, sy))
                                        got = True
                        found += got
                    ring += VIA_DOOR_STEP
            return out

        start_via, goal_via = {}, {}
        start_at, goal_at = doors(minor, pb), doors(main_c, pa)
        def can_via(i):
            return (all(vg[i] == 0 or vg[i] == code for vg in VG)
                    and all(s_.get(i, 0) >= 0 for s_ in VSOFT))

        def via_toll(i):
            return RIP_COST * sum(max(0, s_.get(i, 0)) for s_ in VSOFT)

        def walled_in(door_map):
            """The cells reachable from these doors, if fewer than the cap:
            the end sits in a pocket closed by other nets' copper, and no
            search will get out of it."""
            seen = {(c[0], c[1], l) for (c, l) in door_map}
            work = list(seen)
            while work:
                if len(seen) > POCKET_CAP:
                    return None
                cx, cy, l = work.pop()
                g = G[l]
                for d in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nx_, ny_ = cx + d[0], cy + d[1]
                    if not (0 <= nx_ < nx and 0 <= ny_ < ny):
                        continue
                    i = ny_ * nx + nx_
                    if (nx_, ny_, l) in seen or not ok(l, i):
                        continue
                    seen.add((nx_, ny_, l))
                    work.append((nx_, ny_, l))
                i = cy * nx + cx
                if any(i in cores[x] for x in lay_ids) or not can_via(i):
                    continue
                for l2 in lay_ids:
                    if (cx, cy, l2) not in seen and ok(l2, i):
                        seen.add((cx, cy, l2))
                        work.append((cx, cy, l2))
            return seen
        def shut_in(door_map, other):
            """The pocket a set of doors is closed in, if none of it reaches
            the other end's doors; else None."""
            pocket = walled_in(door_map)
            if pocket is not None and not any((c[0], c[1], l) in pocket for (c, l) in other):
                return pocket
            return None

        # An end with no door, or whose doors open on a closed pocket, is
        # tried again through a via beside its pad.
        if not start_at:
            start_at = via_doors(minor, pb, start_via)
        if not goal_at:
            goal_at = via_doors(main_c, pa, goal_via)
        if rip:
            # The last resort already: offer the via beside each end next to
            # its plain doors (at the price of a via), since a pocket that
            # rip-up could open is not "shut in" and would never ask for it.
            for door_map, vmap, cluster, toward in ((start_at, start_via, minor, pb),
                                                    (goal_at, goal_via, main_c, pa)):
                if vmap:
                    continue
                more_via = {}
                for k, v in via_doors(cluster, toward, more_via).items():
                    if k not in door_map:
                        door_map[k] = v
                        vmap[k] = more_via[k]
        if not start_at or not goal_at:
            if not rip:
                why[name] = "no room to leave " + end_label(minor if not start_at else main_c,
                                                            pb if not start_at else pa)
            return False
        for side in ("goal", "start"):
            door_map, other = (goal_at, start_at) if side == "goal" else (start_at, goal_at)
            cluster, toward = (main_c, pa) if side == "goal" else (minor, pb)
            pocket = shut_in(door_map, other)
            if pocket is not None and not (goal_via if side == "goal" else start_via):
                extra_via = {}
                extra = via_doors(cluster, toward, extra_via)
                if extra and shut_in(extra, other) is None:
                    if side == "goal":
                        goal_at, goal_via = extra, extra_via
                    else:
                        start_at, start_via = extra, extra_via
                    pocket = None
            if pocket is not None:
                if not rip:
                    why[name] = (f"{end_label(cluster, toward)} is walled in by other nets' copper "
                                 f"({len(pocket) * GRID * GRID:.1f} mm2 free round it, no via fits)")
                return False
        gxs = [k[0][0] for k in goal_at]
        gys = [k[0][1] for k in goal_at]
        tx, ty = sum(gxs) // len(gxs), sum(gys) // len(gys)
        slack = max(max(gxs) - min(gxs), max(gys) - min(gys))

        bad = set()
        for _try in range(TIGHT_TRIES):
            if out_of_time():
                return False
            openh, gc, came = [], {}, {}
            for ((cx, cy), l), chain_ in start_at.items():
                if (cy * nx + cx, l) in bad:
                    continue
                ax, ay = to_abs(cx, cy)
                c0 = int(sum(math.hypot(tm(q1[0] - q0[0]), tm(q1[1] - q0[1])) for q0, q1 in
                             zip(chain_ + ((ax, ay),), (chain_ + ((ax, ay),))[1:])) / GRID) + 1
                if ((cx, cy), l) in start_via:
                    c0 += VIA_COST
                gc[(cx, cy, l)] = c0
                heapq.heappush(openh, (c0, c0, (cx, cy, l), None))
            end = None
            pops = 0
            while openh:
                pops += 1
                if pops > MAX_POPS * 3:
                    break
                _f, cost, cur, pd = heapq.heappop(openh)
                cx, cy, l = cur
                if ((cx, cy), l) in goal_at:
                    end = cur
                    break
                if cost > gc.get(cur, 1e18):
                    continue
                g = G[l]
                for d in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nx_, ny_ = cx + d[0], cy + d[1]
                    if not (0 <= nx_ < nx and 0 <= ny_ < ny):
                        continue
                    i = ny_ * nx + nx_
                    if not ok(l, i) or (i, l) in bad:
                        continue
                    nxt = (nx_, ny_, l)
                    ncst = cost + 1 + (2 if pd and d != pd else 0) + toll(l, i)
                    if ncst < gc.get(nxt, 1e18):
                        gc[nxt] = ncst
                        came[nxt] = cur
                        h = max(0, abs(nx_ - tx) + abs(ny_ - ty) - slack)
                        heapq.heappush(openh, (ncst + h, ncst, nxt, d))
                if cur in came and came[cur][2] != l:
                    continue                  # no via stacked on a via
                i = cy * nx + cx
                if (i, "via") in bad or any(i in cores[x] for x in lay_ids) or not can_via(i):
                    continue                  # never a via in the net's own pad
                for l2 in lay_ids:
                    if l2 == l or (i, l2) in bad:
                        continue
                    if not ok(l2, i):
                        continue
                    nxt = (cx, cy, l2)
                    ncst = cost + VIA_COST + toll(l2, i) + via_toll(i)
                    if ncst < gc.get(nxt, 1e18):
                        gc[nxt] = ncst
                        came[nxt] = cur
                        h = max(0, abs(cx - tx) + abs(cy - ty) - slack)
                        heapq.heappush(openh, (ncst + h, ncst, nxt, None))
            if end is None:
                if not rip:
                    why[name] = ("blocked between " + end_label(minor, pb) + " and "
                                 + end_label(main_c, pa))
                return False
            path = [end]
            while path[-1] in came:
                path.append(came[path[-1]])
            path.reverse()
            runs = [[path[0]]]
            for p in path[1:]:
                if p[2] != runs[-1][-1][2]:
                    runs.append([p])
                else:
                    runs[-1].append(p)
            # (from, to, layer, the cells to strike out if it is illegal)
            want = []
            first, last = path[0], path[-1]
            vias_at = []
            k0 = ((first[0], first[1]), first[2])
            ch = start_at[k0] + (to_abs(first[0], first[1]),)
            for n_, (q0, q1) in enumerate(zip(ch, ch[1:])):
                # the piece from the pad to a door's via is on the pad's layer
                want.append((q0, q1, start_via[k0][0] if k0 in start_via and n_ == 0
                             else first[2], [first]))
            if k0 in start_via:
                vias_at.append((start_via[k0][1], first))
            for ri, run in enumerate(runs):
                l = run[0][2]
                if ri > 0:
                    vias_at.append((to_abs(run[0][0], run[0][1]), run[0]))
                corners = [0]
                for q in range(1, len(run) - 1):
                    a_, c_, d_ = run[q - 1], run[q], run[q + 1]
                    if (c_[0] - a_[0], c_[1] - a_[1]) != (d_[0] - c_[0], d_[1] - c_[1]):
                        corners.append(q)
                if len(run) > 1:
                    corners.append(len(run) - 1)
                for q in range(len(corners) - 1):
                    a_, c_ = run[corners[q]], run[corners[q + 1]]
                    want.append((to_abs(a_[0], a_[1]), to_abs(c_[0], c_[1]), l,
                                 run[corners[q]:corners[q + 1] + 1]))
            k1 = ((last[0], last[1]), last[2])
            ch = (to_abs(last[0], last[1]),) + goal_at[k1][::-1]
            for n_, (q0, q1) in enumerate(zip(ch, ch[1:])):
                want.append((q0, q1, goal_via[k1][0] if k1 in goal_via and n_ == len(ch) - 2
                             else last[2], [last]))
            if k1 in goal_via:
                vias_at.append((goal_via[k1][1], last))
            door_sites = {start_via[k0][1]: first} if k0 in start_via else {}
            if k1 in goal_via:
                door_sites[goal_via[k1][1]] = last
            want = [s_ for s_ in want if s_[0] != s_[1]]
            struck = False
            hits = probe()
            for p0, p1, l, cells in want:
                if not track_ok(*p0, *p1, nc, hw, l, hits):
                    for c_ in cells:
                        bad.add((c_[1] * nx + c_[0], l))
                    struck = True
                    break
            if not struck:
                for q, ((vx, vy), c_) in enumerate(vias_at):
                    clash = any(math.hypot(vx - v2[0][0], vy - v2[0][1]) < mm(VIA_D) + mm(CLEAR)
                                for v2 in vias_at[q + 1:])
                    if clash or not via_site_ok(vx, vy, nc, hits):
                        # a door's via is the door: strike the door, not the
                        # cell's right to a via
                        bad.add((c_[1] * nx + c_[0],
                                 c_[2] if (vx, vy) in door_sites else "via"))
                        struck = True
                        break
            if struck:
                continue
            victims, vnames = [], []
            routed0 = routed        # an undone rip-up takes its links off the count too
            if hits:
                victims = sorted({segs[k][5] for k in hits})
                vnames = [net_name[v] for v in victims]
                if len(victims) > RIP_MAX:
                    log(f"  {name}: needs {len(victims)} nets moved (limit {RIP_MAX}), not tried")
                    return False
                journal = []
                remove_segs(chain(hits))
                if not (all(track_ok(*p0, *p1, nc, hw, l) for p0, p1, l, _c in want)
                        and all(via_site_ok(vx, vy, nc) for (vx, vy), _c in vias_at)):
                    rollback(0)
                    journal = None
                    return False
            for (vx, vy), _c in vias_at:
                add_via(vx, vy, net)
            for p0, p1, l, _cells in want:
                add_track(*p0, *p1, net, l, w)
            routed += 1
            grids.clear()
            if victims:
                failed_on = next((vn for v, vn in zip(victims, vnames)
                                  if not recomplete(vn, net_by_code[v])), None)
                if failed_on:
                    rollback(0)
                    journal = None
                    routed = routed0
                    rip_avoid.add(victims[vnames.index(failed_on)])
                    log(f"  {name}: rip-up undone ({failed_on} could not be re-routed)")
                    return False
                journal = None
                no_rip.update(victims)
                no_rip.add(nc)
                rip_log.append({"net": name, "layer": "/".join(dict.fromkeys(
                    lnames[l] for _a, _b, l, _c in want)), "moved": vnames})
                log(f"  {name}: routed by moving {vnames}")
            length = sum(math.hypot(tm(p1[0] - p0[0]), tm(p1[1] - p0[1])) for p0, p1, _l, _c in want)
            log(f"  {name}: {'/'.join(dict.fromkeys(lnames[l] for _a, _b, l, _c in want))} "
                f"{length:.1f}mm ({len(want)} segs, {len(vias_at)} via(s), w={w}) (verified search)")
            return True
        return False

    def link_hard(name, net, w, layers, minor, main_c, aim=True):
        """One link between two clusters through free space only."""
        nc = net.GetNetCode()
        pa = pb = None
        if aim:
            _d, pa, pb = nearest_pair(minor, main_c)
        for layer, lname in layers:
            g = get_grid(layer, w)
            ins1 = list(entries(minor, nc, layer, mm(w) / 2, pb, g))
            ins2 = list(entries(main_c, nc, layer, mm(w) / 2, pa, g))
            if not ins1 or not ins2:
                why_layer[name][lname] = "no way out of " + end_label(
                    main_c if ins1 else minor, pa if ins1 else pb)
                continue
            for e1 in ins1:
                for e2 in ins2:
                    pts = astar(g, (e1[0], e1[1]), (e2[0], e2[1]), nc,
                                core=pad_core(nc, layer, w))
                    if pts is None:
                        continue
                    note = " (escape stub)" if (e1[3] and not e1[2]) or (e2[3] and not e2[2]) else ""
                    emit_link(name, net, nc, w, layer, lname, e1, e2, pts, note)
                    return True
            why_layer[name][lname] = ("blocked between " + end_label(minor, pb) + " and "
                                      + end_label(main_c, pa))
        return False

    def rounds_for(nc):
        """Link attempts for one net. A round that goes on has made one
        link, so a net in N pieces needs N-1 of them: a fixed count ended a
        many-pad net with free paths still open and blamed the last link
        tried."""
        return max(int(C["rounds"]), len(clusters_for(nc)) - 1)

    def complete_hard(name, net, layers):
        """Link clusters until the net is one piece. True when it is."""
        nc = net.GetNetCode()
        w = net_w(name)
        for _round in range(rounds_for(nc)):
            cl = clusters_for(nc)
            if len(cl) <= 1:
                return True
            if not any(link_hard(name, net, w, layers, a, c, aim)
                       for a, c, aim in pairs(cl)):
                return False
        return len(clusters_for(nc)) <= 1

    # ---- rip-up and re-route -------------------------------------------------
    # A net with no free path is usually one trace away from having one. Find
    # the cheapest path that crosses router-laid traces, take those traces
    # out, route the stuck net, then route the displaced nets again. All or
    # nothing: if any displaced net cannot be put back, the attempt is undone.
    no_rip = set()        # net codes that already took part in a rip-up
    # Nets that were moved for the link in hand and could not be put back.
    # The next search for the same link goes round them, so one bad choice
    # of what to move does not end the attempt: the wall round a pad is
    # usually two or three tracks, and only some of them have another way.
    rip_avoid = set()
    rip_log = []

    # A two-pad net is put back with one link; a net with many pads has many
    # ways to fail. On a large board the victims that could not be put
    # back were a 17-pad supply and 3-pad clocks, so crossing a net costs
    # more the more pads it has, and the search prefers small victims.
    pads_of = defaultdict(int)
    for _x, _y, _hx, _hy, pn, _lay, _extra in pads:
        pads_of[pn] += 1

    def rip_weight(nc_):
        n = pads_of.get(nc_, 2)
        return 1 if n <= 2 else 2 if n <= 4 else 4

    def rippable(idx):
        x0, y0, x1, y1, _hw, nc_, lay = segs[idx]
        if idx in locked or nc_ in no_rip or nc_ in rip_avoid:
            return False
        if seg_key(x0, y0, x1, y1, lay) in protected:
            return False
        nm = net_name.get(nc_, "") if nc_ > 0 else ""
        return bool(nm) and nm not in skip

    def chain(idxs):
        """Grow a set of segments along the trace until each end reaches a
        via, a pad or a junction, so no stub is left dangling."""
        def pkey(x, y):
            return (int(x) // 100, int(y) // 100)
        ends = defaultdict(list)
        for i, (x0, y0, x1, y1, _hw, nc_, lay) in enumerate(segs):
            ends[(nc_, lay, pkey(x0, y0))].append(i)
            ends[(nc_, lay, pkey(x1, y1))].append(i)

        def anchored(x, y, nc_, lay):
            for vx, vy, vr, vn in vias:
                if vn == nc_ and math.hypot(x - vx, y - vy) <= vr:
                    return True
            for px, py, hx, hy, pn, play, _extra in pads:
                if pn == nc_ and lay in play and abs(x - px) <= hx and abs(y - py) <= hy:
                    return True
            return False

        out = set(idxs)
        work = list(idxs)
        while work:
            i = work.pop()
            x0, y0, x1, y1, _hw, nc_, lay = segs[i]
            for x, y in ((x0, y0), (x1, y1)):
                others = [j for j in ends[(nc_, lay, pkey(x, y))] if j != i]
                if len(others) != 1 or anchored(x, y, nc_, lay):
                    continue
                j = others[0]
                if j not in out and rippable(j):
                    out.add(j)
                    work.append(j)
        return out

    def recomplete(vname, vnet):
        """Put a displaced net back: every search except another rip-up."""
        vc = vnet.GetNetCode()
        vw = net_w(vname)
        for _round in range(rounds_for(vc)):
            cl = clusters_for(vc)
            if len(cl) <= 1:
                return True
            if any(link_hard(vname, vnet, vw, wide_layers, a, c, aim) for a, c, aim in pairs(cl)):
                continue
            if MULTI and any(multi_link(vname, vnet, vw, a, c) for a, c, _aim in pairs(cl)):
                continue
            return False
        return len(clusters_for(vc)) <= 1

    def rip_link(name, net, w, minor, main_c, aim=True):
        nonlocal journal, routed
        nc = net.GetNetCode()
        pa = pb = None
        if aim:
            _d, pa, pb = nearest_pair(minor, main_c)
        for layer, lname in wide_layers:
            if out_of_time():
                return False
            e1 = entry_site(minor, nc, layer, mm(w) / 2, toward=pb)
            e2 = entry_site(main_c, nc, layer, mm(w) / 2, toward=pa)
            if not e1 or not e2:
                continue
            base = build_grid(layer, w / 2, with_segs=False)
            owners = seg_cells(layer, w / 2)
            soft = {}
            for i, idxs in owners.items():
                foreign = [k for k in idxs if segs[k][5] != nc]
                if foreign:
                    soft[i] = (max(rip_weight(segs[k][5]) for k in foreign)
                               if all(rippable(k) for k in foreign) else -1)
            got = astar(base, (e1[0], e1[1]), (e2[0], e2[1]), nc, soft=soft,
                        want_cells=True, core=pad_core(nc, layer, w))
            if got is None:
                continue
            pts, cells = got
            hit = set()
            for cx, cy in cells:
                i = cy * nx + cx
                if soft.get(i, 0) > 0:
                    hit |= {k for k in owners[i] if segs[k][5] != nc}
            victims = sorted({segs[k][5] for k in hit})
            if len(victims) > RIP_MAX:
                log(f"  {name}: {lname} needs {len(victims)} nets moved "
                    f"(limit {RIP_MAX}), not tried")
                continue
            vnames = [net_name[v] for v in victims]
            journal = []
            routed0 = routed
            if hit:
                remove_segs(chain(hit))
            ok = link_hard(name, net, w, [(layer, lname)], minor, main_c, aim)
            failed_on = None
            if ok:
                for v, vname in zip(victims, vnames):
                    if not recomplete(vname, net_by_code[v]):
                        ok, failed_on = False, vname
                        break
            if ok:
                journal = None
                no_rip.update(victims)
                no_rip.add(nc)
                if victims:
                    rip_log.append({"net": name, "layer": lname, "moved": vnames})
                    log(f"  {name}: routed on {lname} by moving {vnames}")
                return True
            rollback(0)
            journal = None
            routed = routed0
            if failed_on:
                rip_avoid.add(victims[vnames.index(failed_on)])
            log(f"  {name}: {lname} rip-up undone ("
                + (f"{failed_on} could not be re-routed" if failed_on
                   else "path closed after the rip") + ")")
        return False

    def complete(name, net):
        nc = net.GetNetCode()
        w = net_w(name)
        nl, wl = net_layers(name, normal_layers), net_layers(name, wide_layers)
        if complete_hard(name, net, nl):
            return True
        if args.front_first:
            # pre-route mode: an empty board, so nothing to rip -- but a pin
            # between its neighbours' pads still needs the exact search.
            for _round in range(rounds_for(nc)):
                cl = clusters_for(nc)
                if len(cl) <= 1:
                    return True
                if not (MULTI and any(multi_link(name, net, w, a, c, layers=wl)
                                      for a, c, _aim in pairs(cl))):
                    return False
            return len(clusters_for(nc)) <= 1
        for _round in range(rounds_for(nc)):
            cl = clusters_for(nc)
            if len(cl) <= 1:
                return True
            if any(link_hard(name, net, w, wl, a, c, aim)
                   for a, c, aim in pairs(cl)):
                continue
            if MULTI and any(multi_link(name, net, w, a, c, layers=wl) for a, c, _aim in pairs(cl)):
                continue
            if not RIP_UP:
                return False
            # Each failed try names a net that could not be put back; the
            # next one leaves that net where it is and moves something else.
            rip_avoid.clear()
            moved = False
            for _try in range(RIP_TRIES):
                known = len(rip_avoid)
                if (MULTI and any(multi_link(name, net, w, a, c, rip=True, layers=wl)
                                  for a, c, _aim in pairs(cl))) or \
                        any(rip_link(name, net, w, a, c, aim) for a, c, aim in pairs(cl)):
                    moved = True
                    break
                if len(rip_avoid) == known or out_of_time():
                    break
            rip_avoid.clear()
            if not moved:
                return False
        return len(clusters_for(nc)) <= 1

    def run_pass(order):
        left = []
        for name, net, _cl in order:
            if out_of_time():
                left.append(name)
                log(f"  {name}: SKIPPED (pass time budget exhausted)")
                continue
            if not complete(name, net):
                left.append(name)
                reason = why.get(name) or "; ".join(f"{l}: {r}" for l, r in why_layer[name].items())
                log(f"  {name}: NO PATH FOUND" + (f" ({reason})" if reason else ""))
        return left

    order = sorted(todo, key=lambda x: len(x[2]))
    if args.front_first:
        # Pre-route mode lays nets one after another on an empty board, and
        # the order decides who gets the room: a net routed early can close
        # in its neighbour's pin. Nothing here is ripped, so when a net is
        # left over, take the whole pass back and lay the left-over nets
        # FIRST. Keep the second order only if it leaves fewer open.
        journal = []
        unfixed = run_pass(order)
        if unfixed and len(unfixed) < len(order) and not out_of_time():
            first = set(unfixed)
            log(f"  {len(unfixed)} net(s) left open; trying again with them first")
            rollback(0)
            routed = 0
            why.clear()
            why_layer.clear()
            again = run_pass([o for o in order if o[0] in first]
                             + [o for o in order if o[0] not in first])
            if len(again) < len(unfixed):
                unfixed = again
            else:
                log("  no better; back to the first order")
                rollback(0)
                routed = 0
                why.clear()
                why_layer.clear()
                unfixed = run_pass(order)
        journal = None
    else:
        unfixed = run_pass(order)

    pcbnew.ZONE_FILLER(b).Fill(b.Zones())
    pcbnew.SaveBoard(str(pcb_path), b)
    log(f"saved; unfixed: {sorted(set(unfixed)) if unfixed else 'none'}")

    emit(
        "finish_routes",
        board=str(pcb_path),
        nets_needing_completion=len(todo),
        links_routed=routed,
        ripped=rip_log,
        pour_nets=sorted(skip),
        stripped_ring_items=len(kill),
        locked_too_close=len(spared_locked),
        stripped_nets=stripped_nets,
        nets_worked=sorted({name for name, _net, _cl in todo}),
        unfixed=sorted(set(unfixed)),
        segments_before=segs_before,
        segments_after=count_segments(pcb_path),
    )
    return 2 if unfixed else 0


if __name__ == "__main__":
    raise SystemExit(main())
