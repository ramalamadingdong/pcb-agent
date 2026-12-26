"""The placement model: what a placement costs the router, and what is legal.

Shared by score_placement.py (judge a board) and autoplace.py (propose a
better one). Pure Python over _boardtext, so a placement is judged in
milliseconds, with no build, export or route.

The score is a PROXY. It is not a route. What it measures:

  ratsnest_mm   For every net the router has to draw: the length of the
                shortest tree joining its pads (the ratsnest KiCad shows).
                Lower is less copper and fewer places to get stuck.
  crossings     Ratsnest links of different nets that cross. Two links that
                cross cannot both be routed on one layer: each crossing is a
                via, or a detour round the end of the other net.
  bypass_mm     For each bypass capacitor (both pads on plane nets): how far
                its supply pad is from the nearest IC pin on that supply.
                The plane connects them at any distance, which is exactly
                why nothing else in the score would keep a cap by its chip.

  cost = ratsnest_mm + crossing_mm * crossings + bypass_weight * bypass_mm

Nets fed by a full-layer pour (a [[zones.pour]] with no bbox) are planes:
their pads drop a via wherever they are, so they add nothing to the ratsnest.

Positions are KiCad page mm (Y down) throughout; rotation is KiCad degrees.
"""

from __future__ import annotations

import math
import re
import sys
from dataclasses import dataclass, field

from _boardtext import Board, Part, local_to_page

Pose = tuple[float, float, float]            # x, y, rot
Rect = tuple[float, float, float, float]

DEFAULTS = {
    "crossing_mm": 4.0,        # what one crossing is charged, in mm of ratsnest
    "bypass_weight": 1.0,
    "courtyard_gap_mm": 0.2,   # room left between courtyards, for a track
    "edge_clearance_mm": 0.3,  # same key tuck_in.py reads
}


def settings(cfg: dict) -> dict:
    out = dict(DEFAULTS)
    for key, val in (cfg.get("placement") or {}).items():
        if key == "keepout":       # [[placement.keepout]], read by reserved_areas
            continue
        if key in out:
            out[key] = float(val)
        else:
            print(f"WARNING: unknown [placement] key {key!r} ignored", file=sys.stderr)
    return out


def plane_nets(cfg: dict) -> set[str]:
    """Nets a full-layer pour carries. A pour with a bbox is local copper,
    and its net still has to be brought to it, so it is not a plane."""
    return {str(p["net"]) for p in ((cfg.get("zones") or {}).get("pour") or [])
            if p.get("net") and not p.get("bbox") and not p.get("polygon")}


def _keepout_specs(board: Board, cfg: dict) -> list[tuple[Rect, set[str] | None]]:
    """Keepout rectangles that ban component pads, with the outer sides they apply to.

    Honours `allow_pads = true` (not a placement ban) and `layers`: an inner-layer-only
    keepout (e.g., a plane-layer no-tracks box on In1_Cu/In2_Cu) does not ban SMD
    footprints; a single-outer-layer keepout only bans parts on that side (and THT).
    """
    out: list[tuple[Rect, set[str] | None]] = []
    for ko in cfg.get("keepouts") or []:
        if not all(k in ko for k in ("x1", "y1", "x2", "y2")):
            continue
        if bool(ko.get("allow_pads", False)):
            continue
        raw_layers = ko.get("layers")
        if raw_layers:
            norm = {str(l).strip().replace("_", ".") for l in raw_layers}
            sides: set[str] | None = set()
            if "F.Cu" in norm:
                sides.add("F")
            if "B.Cu" in norm:
                sides.add("B")
            if not sides:
                # Inner-layer-only keepout: does not ban surface footprints
                continue
        else:
            sides = None  # all copper layers
        ax, ay = board.to_page(float(ko["x1"]), float(ko["y1"]))
        bx, by = board.to_page(float(ko["x2"]), float(ko["y2"]))
        out.append(((min(ax, bx), min(ay, by), max(ax, bx), max(ay, by)), sides))
    return out


def reserved_areas(board: Board, cfg: dict) -> list[tuple[Rect, set[str] | None, str]]:
    """Where the placer may not put a FREE part: (page rect, sides, why).

    These are not `[[keepouts]]`. A keepout is a rule about copper: it is
    drawn into the board and every pad in it fails the checks, including the
    pads of a part you put there on purpose. This is only about where the
    placer may put the parts it is free to move:

      [[placement.keepout]]
      name = "J3 plug access"
      x1 = 0.0   y1 = 10.0   x2 = 12.0   y2 = 30.0     # board frame, mm
      side = "front"            # "front", "back" or "both" (default)

    Nothing is written to the board, and a part you anchor inside one is
    yours to answer for. Fiducials are reserved automatically: they are added
    to the board AFTER placement (add_fiducials.py), so the placer cannot
    see them, and a part under a fiducial's clearance ring was only found by
    DRC. The reserved square is the mask opening plus the ring.
    """
    out: list[tuple[Rect, set[str] | None, str]] = []
    for i, ko in enumerate((cfg.get("placement") or {}).get("keepout") or []):
        name = str(ko.get("name", f"#{i + 1}"))
        try:
            ax, ay = board.to_page(float(ko["x1"]), float(ko["y1"]))
            bx, by = board.to_page(float(ko["x2"]), float(ko["y2"]))
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"[[placement.keepout]] {name}: needs x1, y1, x2, y2 in mm")
        side = str(ko.get("side", "both")).lower()
        if side not in ("front", "back", "both"):
            raise ValueError(f"[[placement.keepout]] {name}: side must be "
                             f"\"front\", \"back\" or \"both\", not {side!r}")
        sides = None if side == "both" else {"F" if side == "front" else "B"}
        out.append(((min(ax, bx), min(ay, by), max(ax, bx), max(ay, by)), sides,
                    f"placement keepout '{name}'"))
    fd = cfg.get("fiducials") or {}
    half = float(fd.get("mask_dia_mm", 2.0)) / 2.0 + float(fd.get("clearance_mm", 0.6))
    fside = str(fd.get("side", "")).lower()
    fsides = {"F"} if fside in ("front", "f", "f.cu", "f_cu", "top") else \
             {"B"} if fside in ("back", "b", "b.cu", "b_cu", "bottom") else None
    for key, on, label in (("positions", fsides, "fiducial"),
                           ("bottom_positions", {"B"}, "bottom fiducial")):
        for k, pos in enumerate(fd.get(key) or []):
            if not isinstance(pos, (list, tuple)) or len(pos) != 2:
                continue
            x, y = board.to_page(float(pos[0]), float(pos[1]))
            out.append(((x - half, y - half, x + half, y + half), on,
                        f"{label} {k + 1}'s clearance ring"))
    return out


def copper_edge_clearance(cfg: dict) -> float:
    """How far PADS must stay from the board edge: the DRC rule, not the
    courtyard margin. `[placement] edge_clearance_mm` (0.3 by default) keeps
    courtyards in; KiCad's copper-to-edge rule is usually wider (0.5), and a
    part whose pads reach its courtyard was placed legally and failed DRC."""
    rules = cfg.get("rules") or {}
    for key in ("min_copper_edge_clearance_mm", "min_copper_edge_clearance"):
        if rules.get(key) is not None:
            return float(rules[key])
    return float((cfg.get("route") or {}).get("edge_clearance_mm") or 0.0)


def pad_extent(part: Part) -> tuple[float, float, float, float] | None:
    """Footprint-local box round all the part's pads, None when it has none."""
    if not part.pads:
        return None
    return (min(p.x - p.w / 2 for p in part.pads), min(p.y - p.h / 2 for p in part.pads),
            max(p.x + p.w / 2 for p in part.pads), max(p.y + p.h / 2 for p in part.pads))


def local_rect_on_page(pose: Pose, box) -> Rect:
    x1, y1, x2, y2 = box
    pts = [local_to_page(pose[0], pose[1], pose[2], lx, ly)
           for lx, ly in ((x1, y1), (x2, y1), (x2, y2), (x1, y2))]
    return (min(p[0] for p in pts), min(p[1] for p in pts),
            max(p[0] for p in pts), max(p[1] for p in pts))


def stray_holes(part: Part) -> list[tuple[float, float, float, float]]:
    """Through pads (plated or not) that reach outside the part's own
    courtyard, as footprint-local boxes. A through part's courtyard already
    blocks both sides of the board; a mounting peg drawn outside it is a
    hole nothing was guarding, and a part on the other side was placed on
    top of one (a bottom-side connector's NPTH peg, 2026-12-16)."""
    cx1, cy1, cx2, cy2 = part.courtyard
    out = []
    for p in part.pads:
        if not p.through:
            continue
        box = (p.x - p.w / 2, p.y - p.h / 2, p.x + p.w / 2, p.y + p.h / 2)
        if box[0] < cx1 - 1e-6 or box[1] < cy1 - 1e-6 or box[2] > cx2 + 1e-6 or box[3] > cy2 + 1e-6:
            out.append(box)
    return out


def keepout_rects(board: Board, cfg: dict) -> list[Rect]:
    return [r for r, _sides in _keepout_specs(board, cfg)]


def courtyard_rect(part: Part, pose: Pose) -> Rect:
    """The courtyard's bounding box on the page for a part at `pose`."""
    x1, y1, x2, y2 = part.courtyard
    pts = [local_to_page(pose[0], pose[1], pose[2], lx, ly)
           for lx, ly in ((x1, y1), (x2, y1), (x2, y2), (x1, y2))]
    return (min(p[0] for p in pts), min(p[1] for p in pts),
            max(p[0] for p in pts), max(p[1] for p in pts))


def rects_overlap(a: Rect, b: Rect, gap: float = 0.0) -> bool:
    return (a[0] < b[2] + gap and b[0] < a[2] + gap
            and a[1] < b[3] + gap and b[1] < a[3] + gap)


def _mst(pts: list[tuple[float, float]]) -> list[tuple[int, int, float]]:
    """Prim. (i, j, length) for each link of the shortest tree over pts."""
    n = len(pts)
    if n < 2:
        return []
    best = [math.inf] * n
    link = [0] * n
    done = [False] * n
    done[0] = True
    for j in range(1, n):
        best[j] = math.dist(pts[0], pts[j])
    out = []
    for _ in range(n - 1):
        k = min((j for j in range(n) if not done[j]), key=best.__getitem__)
        out.append((link[k], k, best[k]))
        done[k] = True
        for j in range(n):
            if not done[j]:
                d = math.dist(pts[k], pts[j])
                if d < best[j]:
                    best[j] = d
                    link[j] = k
    return out


def _cross(a, b, c, d) -> bool:
    """Proper crossing: the segments pass through each other. Sharing an end
    or just touching does not count (links of one pad's two nets meet there)."""
    def o(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    return o(a, b, c) * o(a, b, d) < 0 and o(c, d, a) * o(c, d, b) < 0


@dataclass
class Model:
    board: Board
    cfg: dict
    opts: dict
    planes: set[str]
    keepouts: list[Rect]
    keepout_sides: list[set[str] | None] = field(default_factory=list)
    # placement-only: (page rect, sides, why) a FREE part's courtyard must avoid
    reserved: list[tuple[Rect, set[str] | None, str]] = field(default_factory=list)
    copper_edge_mm: float = 0.0
    # net -> [(ref, pad index)] for every net the router must draw
    nets: dict[str, list[tuple[str, int]]] = field(default_factory=dict)
    # ref -> nets it has a pad on (routed nets only)
    nets_of: dict[str, list[str]] = field(default_factory=dict)
    # (cap ref, pad index of its supply pad, supply net)
    bypass: list[tuple[str, int, str]] = field(default_factory=list)
    # supply net -> [(ref, pad index)] of the IC pins it feeds
    supply_pins: dict[str, list[tuple[str, int]]] = field(default_factory=dict)

    @classmethod
    def build(cls, board: Board, cfg: dict) -> "Model":
        ko_specs = _keepout_specs(board, cfg)
        m = cls(board=board, cfg=cfg, opts=settings(cfg), planes=plane_nets(cfg),
                keepouts=[r for r, _ in ko_specs],
                keepout_sides=[s for _, s in ko_specs],
                reserved=reserved_areas(board, cfg),
                copper_edge_mm=copper_edge_clearance(cfg))
        all_nets: dict[str, list[tuple[str, int]]] = {}
        for ref, part in board.parts.items():
            for i, pad in enumerate(part.pads):
                if pad.net and not pad.net.startswith("unconnected-"):
                    all_nets.setdefault(pad.net, []).append((ref, i))
        for net, pins in sorted(all_nets.items()):
            # Single-part multi-pad nets need no inter-part routing and would
            # add spurious crossing counts.
            if net not in m.planes and len({r for r, _ in pins}) > 1:
                m.nets[net] = pins
                for ref, _ in pins:
                    if net not in m.nets_of.setdefault(ref, []):
                        m.nets_of[ref].append(net)
        # Ground is the plane net with the most pads (deterministic tie-break:
        # prefer "GND", then alphabetical); a bypass cap sits between it and
        # another plane net.
        plane_sizes = {n: len(all_nets.get(n, [])) for n in sorted(m.planes)}
        ground = (max(plane_sizes, key=lambda n: (plane_sizes[n], n.upper() == "GND", n))
                  if plane_sizes else None)
        for ref, part in sorted(board.parts.items()):
            netted = [(i, p.net) for i, p in enumerate(part.pads) if p.net]
            if (re.match(r"^C\d", ref) and len(netted) == 2 and ground
                    and {n for _, n in netted} <= m.planes
                    and ground in {n for _, n in netted}):
                for i, net in netted:
                    if net != ground:
                        m.bypass.append((ref, i, net))
        for _ref, _i, net in m.bypass:
            if net not in m.supply_pins:
                pins = all_nets.get(net, [])
                # The chip the cap serves; failing that, whatever else is on
                # the rail that is not another cap or a connector (a buck's
                # output caps belong at its inductor).
                m.supply_pins[net] = (
                    [(r, i) for r, i in pins if re.match(r"^(?:U|Q|IC)\d", r)]
                    or [(r, i) for r, i in pins if not re.match(r"^(?:C|J|P|H|CN|USB)\d", r)])
        return m

    # ---- geometry ---------------------------------------------------------

    def poses(self) -> dict[str, Pose]:
        return {r: (p.x, p.y, p.rot) for r, p in self.board.parts.items()}

    def pad_xy(self, poses: dict[str, Pose], ref: str, i: int) -> tuple[float, float]:
        x, y, rot = poses[ref]
        pad = self.board.parts[ref].pads[i]
        return local_to_page(x, y, rot, pad.x, pad.y)

    def net_links(self, poses: dict[str, Pose], net: str) -> list[tuple]:
        """[(point a, point b, length)] of the net's ratsnest."""
        pts = [self.pad_xy(poses, r, i) for r, i in self.nets[net]]
        return [(pts[a], pts[b], d) for a, b, d in _mst(pts)]

    def bypass_mm(self, poses: dict[str, Pose]) -> float:
        total = 0.0
        for ref, i, net in self.bypass:
            pins = [p for p in self.supply_pins.get(net, []) if p[0] != ref]
            if pins:
                here = self.pad_xy(poses, ref, i)
                total += min(math.dist(here, self.pad_xy(poses, r, j)) for r, j in pins)
        return total

    # ---- the score --------------------------------------------------------

    def score(self, poses: dict[str, Pose] | None = None, links: dict | None = None) -> dict:
        poses = poses or self.poses()
        links = links if links is not None else {n: self.net_links(poses, n) for n in self.nets}
        flat = [(n, a, b) for n, ls in links.items() for a, b, _ in ls]
        per_net_x = dict.fromkeys(links, 0)
        crossings = 0
        for i in range(len(flat)):
            n1, a, b = flat[i]
            for j in range(i + 1, len(flat)):
                n2, c, d = flat[j]
                if n1 != n2 and _cross(a, b, c, d):
                    crossings += 1
                    per_net_x[n1] += 1
                    per_net_x[n2] += 1
        ratsnest = sum(d for ls in links.values() for _, _, d in ls)
        bypass = self.bypass_mm(poses)
        cost = (ratsnest + self.opts["crossing_mm"] * crossings
                + self.opts["bypass_weight"] * bypass)
        return {
            "cost": round(cost, 2),
            "cost_raw": cost,
            "ratsnest_mm": round(ratsnest, 2),
            "crossings": crossings,
            "bypass_mm": round(bypass, 2),
            "nets": len(links),
            "links": len(flat),
            "per_net": {n: {"pads": len(self.nets[n]),
                            "ratsnest_mm": round(sum(d for _, _, d in ls), 2),
                            "crossings": per_net_x[n]} for n, ls in links.items()},
        }

    # ---- legality ---------------------------------------------------------

    def blocks(self, a: Part, b: Part) -> bool:
        """Do these two compete for the same board surface?"""
        return a.back == b.back or a.through or b.through

    def in_keepout(self, part: Part, rect: Rect) -> bool:
        """True if `part`'s courtyard hits a keepout that applies to its layer(s)."""
        part_sides = {"F", "B"} if part.through else ({"B"} if part.back else {"F"})
        for i, k in enumerate(self.keepouts):
            ksides = self.keepout_sides[i] if i < len(self.keepout_sides) else None
            if ksides is not None and not (part_sides & ksides):
                continue
            if rects_overlap(rect, k):
                return True
        return False

    def free_part_problem(self, ref: str, pose: Pose, poses: dict[str, Pose],
                          court: Rect | None = None) -> str | None:
        """What stops a part the placer may MOVE from sitting at `pose`, beyond
        courtyards and `[[keepouts]]`: a reserved area, pads too near the edge
        for the copper rule, or another part's hole outside its courtyard.
        None when nothing does."""
        part = self.board.parts[ref]
        c = court or courtyard_rect(part, pose)
        sides = {"F", "B"} if part.through else ({"B"} if part.back else {"F"})
        for rect, rsides, why in self.reserved:
            if (rsides is None or sides & rsides) and rects_overlap(c, rect):
                return f"courtyard in {why}"
        if self.copper_edge_mm > 0:
            box = self._pad_box(ref)
            if box is not None:
                r = local_rect_on_page(pose, box)
                o, e = self.board.outline, self.copper_edge_mm - 1e-9
                if r[0] < o[0] + e or r[1] < o[1] + e or r[2] > o[2] - e or r[3] > o[3] - e:
                    return (f"pads within {self.copper_edge_mm} mm of the board edge "
                            f"(the copper-to-edge rule)")
        for other, boxes in self._stray().items():
            if other == ref or other not in poses:
                continue
            for box in boxes:
                if rects_overlap(c, local_rect_on_page(poses[other], box)):
                    return f"courtyard over a hole of {other}"
        return None

    def _pad_box(self, ref: str):
        cache = self.__dict__.setdefault("_pad_boxes", {})
        if ref not in cache:
            cache[ref] = pad_extent(self.board.parts[ref])
        return cache[ref]

    def _stray(self) -> dict:
        if "_stray_holes" not in self.__dict__:
            self.__dict__["_stray_holes"] = {
                r: h for r, p in self.board.parts.items() if (h := stray_holes(p))}
        return self.__dict__["_stray_holes"]

    def problems(self, poses: dict[str, Pose], refs: list[str] | None = None) -> list[str]:
        """Why this placement cannot be built, for the parts in `refs`
        (default: all). Overlaps are reported once per pair."""
        parts = self.board.parts
        gap = self.opts["courtyard_gap_mm"]
        edge = self.opts["edge_clearance_mm"]
        ox1, oy1, ox2, oy2 = self.board.outline
        rects = {r: courtyard_rect(parts[r], poses[r]) for r in parts}
        out = []
        check = sorted(set(refs) if refs is not None else parts)
        seen = set()
        for r in check:
            c = rects[r]
            if c[0] < ox1 + edge - 1e-9 or c[1] < oy1 + edge - 1e-9 \
               or c[2] > ox2 - edge + 1e-9 or c[3] > oy2 - edge + 1e-9:
                out.append(f"{r}: courtyard within {edge} mm of the board edge, or past it")
            if self.in_keepout(parts[r], c):
                out.append(f"{r}: courtyard in a keepout")
            # Reserved areas and the like bind the parts being placed, not a
            # part someone anchored: with no `refs` every part is being
            # judged, anchored ones included, so they are not applied.
            if refs is not None:
                why = self.free_part_problem(r, poses[r], poses, c)
                if why:
                    out.append(f"{r}: {why}")
            for o in sorted(parts):
                if o == r or (o, r) in seen:
                    continue
                if self.blocks(parts[r], parts[o]) and rects_overlap(c, rects[o], gap - 1e-9):
                    seen.add((r, o))
                    out.append(f"{r} / {o}: courtyards closer than {gap} mm")
        return out
