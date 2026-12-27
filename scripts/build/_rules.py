"""The one rule set. Read by the router export, every finisher, and the gates.

A build has three kinds of pass that touch copper: the router (told its rules
through the DSN), the finishers that run after it (post_route_fix,
finish_routes, cleanup_pass, board hooks), and the gates that judge the
result (DRC, validate_gerbers). Each used to carry its own copy of "the
clearance", "the ring around a fiducial" and "may a via sit in this pad", and
the copies drifted:

  * the completion pass stripped router segments at ITS clearance (0.13 mm)
    while the router had been told the board's (0.127 mm). Every stripped
    segment was legal; five nets could not be re-routed.
  * the ring it stripped around a fiducial was 0.1 mm larger than the ring
    the router was fenced out of, so a fiducial beside a routing corridor
    cost one net per run.
  * the plane-bonding pass put 71 vias in solderable pads that the gerber
    gate then rejected.

So the numbers live here, and a pass asks for them:

    rules = _rules.load(cfg)            # pure: no pcbnew, safe in any pass
    rules.clearance_mm                  # what DRC enforces
    rules.router_clearance_mm           # what the router is told (rule + margin)
    rules.completion_clearance_mm       # what new completion copper keeps
    rules.via_in_pad_allowed(ref, pad)  # the one via-in-pad policy

Two principles, both enforced in `load`:

  * A pass that ADDS copper may hold itself to more than the rule, never
    less. A clearance for one pass ([route.completion], [fanout], [direct],
    [route] astar_clearance_mm) under `[route] clearance_mm` is refused: it
    would lay copper DRC rejects. So is a router edge clearance under the
    one DRC holds the board to.
  * A pass that REMOVES copper removes only what the gate would fail. It
    measures against the rule itself (`strip_clearance_iu`, the pad ring from
    `pad_ring`), never against its own stricter placement margin.

The fab's own limits are here too (`fab_limits`): the copper rule may not be
finer than what the fab can make, and the settings check, the project file and
the fab-limits gate have to mean the same numbers by that.

The settings and their defaults are in _schema.py: [route],
[route.completion], [fanout], [direct], [nets.power], [rules], [fab.limits].
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from fnmatch import fnmatch

import _boardtext
import _geom
import _schema

# How far above the rule new completion copper sits when nobody says. The
# same 10 um the router gets: enough that a micrometre of rounding through a
# board save does not turn a legal gap into a DRC error.
COMPLETION_MARGIN_MM = 0.01
ASTAR_MARGIN_MM = 0.03
# A gap this far under the rule is rounding, not a violation.
STRIP_TOLERANCE_MM = 0.0005
# Copper to the board edge in every new KiCad project. DRC enforces it on a
# board whose settings never mention an edge.
KICAD_EDGE_MM = 0.5


class RuleError(ValueError):
    """board.toml asks for rules that contradict each other."""


def pad_matches(ref: str | None, pad_num: str | None, patterns) -> bool:
    """Match a pad against 'Ref.Pad' or 'Ref' glob patterns (case-sensitive).

    `U1.*` is every pad of U1, one without a number too. validate_gerbers.py
    has a copy, because it also ships alone; test_rules.py holds the two
    together.
    """
    if not ref:
        return False
    for raw in patterns or ():
        pat = str(raw).strip()
        if pat and fnmatch(f"{ref}.{pad_num or ''}" if "." in pat else ref, pat):
            return True
    return False


def net_matches(net: str | None, patterns) -> bool:
    """Is this net named by one of these patterns? The whole name, `*` for any
    run and `?` for one character, upper and lower case alike.

    The one meaning of a net pattern. Four passes used fnmatch, which tells
    cases apart and reads [0] as a set of characters: a net was pinned to the
    power class and then finished at the signal width. validate_gerbers.py
    has a copy, because it also ships alone; test_rules.py holds the two
    together.
    """
    if not net:
        return False
    return any(re.fullmatch(re.escape(str(p)).replace(r"\*", ".*").replace(r"\?", "."),
                            net, re.I) for p in patterns or ())


@dataclass(frozen=True)
class Rules:
    clearance_mm: float
    router_margin_mm: float
    completion_clearance_mm: float
    astar_clearance_mm: float
    edge_clearance_mm: float
    via_size_mm: float
    via_drill_mm: float
    track_width_mm: float
    # What the finishing passes lay on a [nets.power] net.
    power_width_mm: float
    fanout_clearance_mm: float
    direct_clearance_mm: float
    # What DRC holds copper to at the board edge.
    drc_edge_mm: float
    forbid_via_in_pad: bool
    allow_via_in_pad: tuple[str, ...] = ()
    no_via_pads: tuple[str, ...] = ()
    thermal_pads: frozenset = field(default_factory=frozenset)
    # (size, drill) of the smaller via a finisher may fall back to where the
    # normal one does not fit, or None. Declared, never assumed: it has to be
    # a size the fab drills, and sync_project_rules lowers the DRC minimum to it.
    small_via_mm: tuple[float, float] | None = None
    power_patterns: tuple[str, ...] = ()
    # What DRC holds every track to, 0 when [rules] does not say.
    track_min_mm: float = 0.0
    # What the check of the gerbers holds a power net to (check_power_widths).
    power_min_mm: float = 0.0
    # [[nets.power.accept]]: (net or pattern, layer or "", the width it may go
    # down to). The check lets that copper through, so a pass may lay it.
    power_accept: tuple[tuple[str, str, float], ...] = ()
    plane_fed: tuple[str, ...] = ()
    stub_max_mm: float = 0.0

    @property
    def router_clearance_mm(self) -> float:
        return self.clearance_mm + self.router_margin_mm

    def is_power(self, net: str | None) -> bool:
        return net_matches(net, self.power_patterns)

    def width_mm(self, net: str | None) -> float:
        """Track width of a net that no critical class has claimed."""
        return self.power_width_mm if self.is_power(net) else self.track_width_mm

    def least_width_mm(self, net: str | None, length_mm: float = math.inf,
                       layer: str | None = None) -> float:
        """The narrowest track of this length that the checks let through.
        For a signal, DRC's minimum ([rules] min_track_width_mm, else 0). For a
        power net [nets.power] min_width_mm, less where [[nets.power.accept]]
        says so, and like a signal for a stub up to stub_max_mm on a net that a
        plane feeds.

        For a pass that lays copper narrower than width_mm(). The stubs that
        tie a pad to its plane were 0.25 mm on every net, and a board whose
        power nets have a 0.30 mm minimum was refused after the export for
        copper no hand had drawn. An entry for one layer counts only for a
        pass that says which layer it means.
        """
        if not self.is_power(net) or (length_mm <= self.stub_max_mm + 1e-6
                                      and net_matches(net, self.plane_fed)):
            return self.track_min_mm
        return max(self.track_min_mm, min(
            (mm for pat, on, mm in self.power_accept if net_matches(net, [pat])
             and (not on or (layer is not None and _layer(on) == _layer(layer)))),
            default=self.power_min_mm))

    def link_widths_mm(self, net: str | None) -> tuple[float, ...]:
        """Widths to try, in that order, for a link the router left open:
        width_mm(), and for a power net with a min_width_mm two steps down to
        it. A 1.0 mm class whose last pad sits behind a 0.7 mm gap was left
        open at 1.0 on a board that allows 0.3.
        """
        usual, least = self.width_mm(net), self.least_width_mm(net)
        if not (self.is_power(net) and self.power_min_mm and 0 < least < usual - 1e-6):
            return (usual,)
        between = round(math.sqrt(usual * least), 2)
        return tuple(dict.fromkeys(w for w in (usual, between, least) if least <= w <= usual))

    def via_in_pad_allowed(self, ref: str | None, pad: str | None) -> bool:
        """May a via's copper sit inside this SMD pad's mask opening?

        `no_via_pads` wins over everything (a WSON exposed pad that must stay
        solid). Otherwise a pad is open to vias when the policy is off, when
        `allow_via_in_pad` names it, or when `[[fanout.thermal_vias]]` put a
        via field in it on purpose.
        """
        if pad_matches(ref, pad, self.no_via_pads):
            return False
        if not self.forbid_via_in_pad:
            return True
        if pad_matches(ref, pad, self.allow_via_in_pad):
            return True
        return (str(ref), str(pad)) in self.thermal_pads

    def as_dict(self) -> dict:
        return {
            "clearance_mm": self.clearance_mm,
            "router_clearance_mm": round(self.router_clearance_mm, 4),
            "completion_clearance_mm": self.completion_clearance_mm,
            "astar_clearance_mm": self.astar_clearance_mm,
            "edge_clearance_mm": self.edge_clearance_mm,
            "via_mm": [self.via_size_mm, self.via_drill_mm],
            "forbid_via_in_pad": self.forbid_via_in_pad,
        }


def load(cfg: dict) -> Rules:
    """The rule set for this board. Raises RuleError when it contradicts itself."""
    route = _schema.settings(cfg, "route")
    power = _schema.settings(cfg, "nets.power")
    clearance = float(route["clearance_mm"])
    margin = float(route["router_margin_mm"])
    problems = []
    if clearance <= 0:
        problems.append(f"[route] clearance_mm = {clearance} must be positive")
    if margin < 0:
        problems.append(f"[route] router_margin_mm = {margin} must not be negative")

    # The clearances one pass keeps for itself: more than the rule, or the rule.
    own = {}
    for path, key, extra in (("route.completion", "clearance_mm", COMPLETION_MARGIN_MM),
                             ("route", "astar_clearance_mm", ASTAR_MARGIN_MM),
                             ("fanout", "clearance_mm", 0.0),
                             ("direct", "clearance_mm", 0.0)):
        given = _schema.table(cfg, path).get(key)
        value = own[path, key] = float(clearance + extra if given is None else given)
        if value < clearance - 1e-9:
            problems.append(
                f"[{path}] {key} = {value} is under [route] clearance_mm = {clearance}: "
                f"that pass would lay copper closer than DRC allows. A pass that "
                f"adds copper may keep more than the rule, never less")

    edge = float(route["edge_clearance_mm"])
    drc_edge = _schema.settings(cfg, "rules").get("min_copper_edge_clearance_mm")
    drc_edge = max(KICAD_EDGE_MM, edge) if drc_edge is None else float(drc_edge)
    if 0 < edge < drc_edge - 1e-9:
        problems.append(
            f"[route] edge_clearance_mm = {edge} lets the router closer to the board edge "
            f"than DRC accepts ({drc_edge}). Raise it, or set [rules] "
            f"min_copper_edge_clearance_mm if the board really may go to {edge}")

    small = None
    if route.get("small_via_size_mm") is not None or route.get("small_via_drill_mm") is not None:
        try:
            small = (float(route["small_via_size_mm"]), float(route["small_via_drill_mm"]))
        except KeyError:
            problems.append("[route] small_via_size_mm and small_via_drill_mm go together")
        else:
            if not 0 < small[1] < small[0]:
                problems.append(f"[route] small via {small[0]}/{small[1]} mm: the drill "
                                f"must be smaller than the via")

    track = float(route["track_width_mm"])
    wide = route.get("power_track_width_mm")
    if wide is None:
        wide = power.get("class_width_mm", track)
    least = power.get("min_width_mm")
    if least is not None:
        for where, value in (("[route] power_track_width_mm", route.get("power_track_width_mm")),
                             ("[nets.power] class_width_mm", power.get("class_width_mm"))):
            if value is not None and value < least - 1e-9:
                problems.append(f"{where} = {value} is under [nets.power] min_width_mm = {least}: "
                                f"every track laid at it fails the check of the gerbers")
    if problems:
        raise RuleError("; ".join(problems))
    thermal = frozenset(
        (str(tv.get("ref", "")), str(tv.get("pad", "")))
        for tv in ((cfg.get("fanout") or {}).get("thermal_vias") or [])
        if isinstance(tv, dict) and tv.get("ref") and tv.get("pad") is not None)
    return Rules(
        clearance_mm=clearance,
        router_margin_mm=margin,
        completion_clearance_mm=own["route.completion", "clearance_mm"],
        astar_clearance_mm=own["route", "astar_clearance_mm"],
        fanout_clearance_mm=own["fanout", "clearance_mm"],
        direct_clearance_mm=own["direct", "clearance_mm"],
        edge_clearance_mm=edge,
        drc_edge_mm=drc_edge,
        via_size_mm=float(route["via_size_mm"]),
        via_drill_mm=float(route["via_drill_mm"]),
        track_width_mm=track,
        power_width_mm=float(wide),
        power_patterns=tuple(str(x) for x in power.get("patterns") or ()),
        track_min_mm=float(_schema.settings(cfg, "rules").get("min_track_width_mm") or 0.0),
        power_min_mm=float(least or 0.0),
        power_accept=tuple((str(a["net"]), str(a.get("layer") or ""), float(a["min_width_mm"]))
                           for a in power.get("accept") or ()),
        plane_fed=tuple(str(x) for x in power.get("plane_fed") or ()),
        stub_max_mm=float(power["stub_max_mm"]),
        forbid_via_in_pad=bool(route["forbid_via_in_pad"]),
        allow_via_in_pad=tuple(str(x) for x in (route.get("allow_via_in_pad") or [])),
        no_via_pads=tuple(str(x) for x in (route.get("no_via_pads") or [])),
        thermal_pads=thermal,
        small_via_mm=small,
    )


def load_or_fail(cfg: dict) -> Rules:
    """`load`, with a contradiction reported the way a pass reports failure."""
    from _lib import fail

    try:
        return load(cfg)
    except RuleError as exc:
        fail(f"board.toml rules: {exc}")


# ---- pours --------------------------------------------------------------------

NOTHING_MM2 = 1e-3          # less copper than this is none


def board_box(cfg: dict) -> tuple[float, float, float, float] | None:
    """The board in its own frame (mm, origin at the bottom-left corner, Y up):
    [frame] outline_bbox, else the size `make build` starts from."""
    box = _schema.table(cfg, "frame").get("outline_bbox")
    if box:
        (x1, x2), (y1, y2) = sorted((box[0], box[2])), sorted((box[1], box[3]))
        return float(x1), float(y1), float(x2), float(y2)
    build = _schema.table(cfg, "build")
    if build.get("width_mm") and build.get("height_mm"):
        return 0.0, 0.0, float(build["width_mm"]), float(build["height_mm"])
    return None


def pour_outline(p: dict) -> list[tuple[float, float]] | None:
    """A pour's corners in board-frame mm, from `bbox` or `polygon`. None: it
    covers its whole layer."""
    if "polygon" in p:
        return [(float(x), float(y)) for x, y in p["polygon"]]
    if "bbox" not in p:
        return None
    x1, y1, x2, y2 = (float(v) for v in p["bbox"])
    x1, x2 = sorted((x1, x2))
    y1, y2 = sorted((y1, y2))
    return [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]


def _layer(name) -> str:
    return str(name).strip().replace("_", ".")


def pour_overlaps(pours: list[dict], same_net: bool = True,
                  same_priority: bool = True) -> list[tuple[int, int]]:
    """Pairs of [[zones.pour]] entries (0-based) on one layer whose outlines
    overlap, measured on KiCad 10. Two of one net count when they only touch.

    One net, one priority: DRC reports the pair as `zones_intersect`.
    One net, two priorities: DRC says nothing, but the filler cuts the lower
    one back to exactly the higher one's outline. The two fills then share an
    edge and no area, which the gerber format does not promise to keep joined
    (see check_seams.py).
    Two nets, one priority: KiCad breaks the tie by the ids of the zones,
    which are drawn at random, so a supply pour is there in one build and
    gone in the next, and the net is still joined by the router's thin track.
    Where such a pair only shares a side, both are always there, and what is
    drawn at random is which of them gives up the gap.
    """
    def meet(a, b) -> bool:
        if a is None or b is None:
            return True
        if same_net:
            return _geom.polys_meet(a, b)
        whole, left = _geom.area_left(a, [b])
        return whole - left > NOTHING_MM2

    out = []
    for i, p in enumerate(pours):
        for j in range(i + 1, len(pours)):
            q = pours[j]
            if _layer(p["layer"]) != _layer(q["layer"]) or (p["net"] == q["net"]) != same_net:
                continue
            if (int(p.get("priority") or 0) == int(q.get("priority") or 0)) != same_priority:
                continue
            if meet(pour_outline(p), pour_outline(q)):
                out.append((i, j))
    return out


def off_board(box: tuple[float, float, float, float]) -> str:
    """How to say that a place is not on the board."""
    return (f"off the board, which goes from ({box[0]:g}, {box[1]:g}) to ({box[2]:g}, {box[3]:g}) "
            f"mm. Places are measured from its bottom-left corner with Y up, and KiCad's cursor "
            f"shows the page's own")


def _no_pour(outline: list[tuple[float, float]] | None, board) -> str | None:
    """Why this outline can hold no copper, or half of what it looks like."""
    if outline is None:
        return None
    sides = _geom.crossed(outline)
    if sides:
        return (f"its sides after corner {sides[0]} and corner {sides[1]} cross. Give the corners in "
                f"order, round the shape")
    if _geom.area_left(outline, [])[0] <= NOTHING_MM2:
        return "it has no width or no height, so it is no area at all"
    if board and _geom.area_left(outline, [], board)[0] <= NOTHING_MM2:
        return "it is " + off_board(board)
    return None


def _covered_by(i: int, pours: list[dict], board) -> list[int]:
    """The pours of other nets that lie over all of pour i and win by
    priority. [] when some of it is left."""
    def outline(p: dict):
        if not board:
            return pour_outline(p)
        x1, y1, x2, y2 = board
        return pour_outline(p) or [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]

    p, mine = pours[i], outline(pours[i])
    over = [j for j, q in enumerate(pours) if q["net"] != p["net"]
            and _layer(q["layer"]) == _layer(p["layer"])
            and int(q.get("priority") or 0) > int(p.get("priority") or 0)]
    whole = [j for j in over if outline(pours[j]) is None]      # a whole layer, of a size not known
    if whole or mine is None:
        return whole
    theirs = [outline(pours[j]) for j in over]
    size, left = _geom.area_left(mine, theirs, board)
    if left > NOTHING_MM2:
        return []
    return [j for j, o in zip(over, theirs) if size - _geom.area_left(mine, [o], board)[1] > NOTHING_MM2]


def pour_faults(pours: list[dict], copper: list[str],
                board: tuple[float, float, float, float] | None = None) -> tuple[list[str], list[str]]:
    """(what is wrong, what is worth a warning) in [[zones.pour]].

    `board` is the board_box: with it, a pour that comes out empty is found
    before there is a board. One typed in the page's millimetres, one with no
    height and one under a pour of another net that wins over it all filled to
    nothing, and every gate was green, because the router's track still joins
    the net the pour was for.
    """
    bad: list[str] = []

    def name(i: int) -> str:
        return f"[[zones.pour]] #{i + 1} ({pours[i]['net']} on {pours[i]['layer']})"

    for i, p in enumerate(pours):
        if _layer(p["layer"]) not in [_layer(c) for c in copper]:
            bad.append(f"{name(i)}: this board has no such layer, it has {', '.join(copper)}")
        if "polygon" in p and "bbox" in p:
            bad.append(f"{name(i)} has both bbox and polygon; give one")
        elif "polygon" in p and len(p["polygon"]) < 3:
            bad.append(f"{name(i)}: a polygon needs 3 or more [x, y] corners in board-frame mm")
        else:
            why = _no_pour(pour_outline(p), board)
            if why:
                bad.append(f"{name(i)}: {why}")
        if p.get("keep_tracks_out") and not ("bbox" in p or "polygon" in p):
            bad.append(f"{name(i)}: keep_tracks_out needs a bbox or polygon. On a full-layer "
                       f"pour, declare the layer in [layers] planes instead")
    if bad:
        return bad, []
    for i in range(len(pours)):
        over = _covered_by(i, pours, board)
        if over:
            bad.append(f"{name(i)}: nothing is left of it, because " + " and ".join(map(name, over))
                       + (" cover it at a higher priority" if len(over) > 1 else
                          " covers it at a higher priority")
                       + ". Of two that overlap, the smaller one needs the higher number")
    if bad:
        return bad, []
    for i, j in pour_overlaps(pours):
        bad.append(f"{name(i)} and #{j + 1} are the same net at the same priority and their "
                   f"outlines overlap or touch: DRC reports the pair as zones_intersect. Draw "
                   f"them as one polygon")
    for i, j in pour_overlaps(pours, same_net=False):
        bad.append(f"{name(i)} and {name(j)} cover the same area at the same priority, so which "
                   f"of them survives is decided at random, build by build. Give the one that "
                   f"must win a higher priority")
    warn = [f"{name(i)} and #{j + 1} are the same net and meet, at different priorities. Their "
            f"fills will touch along an edge and not overlap, which is not a sure connection in "
            f"a gerber. Draw them as one polygon (`make check` fails if a net depends on it)"
            for i, j in pour_overlaps(pours, same_priority=False)]
    return bad, warn


# ---- the fab ------------------------------------------------------------------

FAB_SOURCE = "jlcpcb.com/capabilities/pcb-capabilities, read 2026-12-27"
# Outer copper weight, oz -> (two layers, more than two): narrowest track and
# gap, smallest ring round a component hole, the ring the fab recommends.
# None: not offered. The table gives no ring above 2 oz; it is not less there.
_FAB_ROWS = {
    1.0: ((0.10, 0.18, 0.25), (0.09, 0.15, 0.20)),
    2.0: ((0.16, 0.254, 0.254), (0.15, 0.254, 0.254)),
    2.5: ((0.20, 0.254, 0.254), None),
    3.5: ((0.25, 0.254, 0.254), None),
    4.5: ((0.30, 0.254, 0.254), None),
}
_FAB_SLOT_MM = (0.50, 0.35)             # narrowest plated slot, the same two columns


def fab_limits(cfg: dict, layers: int) -> dict:
    """[fab.limits], with the fab's row for this board where it says nothing."""
    L = _schema.settings(cfg, "fab.limits")
    col = 1 if layers > 2 else 0
    oz = float(L["copper_oz"])
    row = next((_FAB_ROWS[w][col] for w in sorted(_FAB_ROWS) if w >= oz - 1e-9), None)
    keys = ("track_min_mm", "pth_ring_min_mm", "pth_ring_rec_mm")
    if row is None and any(k not in L for k in keys):
        raise RuleError(f"[fab.limits] copper_oz = {oz:g}: the fab's table has no such row for "
                        f"{layers} layers. Write its numbers here: "
                        + ", ".join(k for k in keys if k not in L))
    for k, v in zip(keys, row or ()):
        L.setdefault(k, v)
    L.setdefault("space_min_mm", L["track_min_mm"])
    L.setdefault("plated_slot_min_mm", _FAB_SLOT_MM[col])
    L.setdefault("source", f"{FAB_SOURCE} ({layers} layers, {oz:g} oz)")
    return L


def finer_than_fab(classes: dict[str, float], rules: dict, L: dict,
                   own: list[dict] | tuple = ()) -> list[tuple[str, str]]:
    """(check, message) for each rule that lets through what the fab cannot make.

    DRC judges a board by the rules in its own project, so 0.015 written for
    0.15 was a board with every gate green. `classes` is the clearance of
    each net class, `rules` holds KiCad's names for the board's own minimums,
    `own` is what own_rules read from its .kicad_dru.
    """
    out = [("spacing", f"net class {name}: clearance {mm:g} mm (minimum {L['space_min_mm']:g})")
           for name, mm in classes.items() if mm < L["space_min_mm"] - 1e-6]
    floor = float(rules.get("min_clearance") or 0.0)        # 0: KiCad's word for none
    if 0 < floor < L["space_min_mm"] - 1e-6:
        out.append(("spacing", f"DRC lets a pad with a clearance of its own go down to {floor:g} mm "
                               f"(minimum {L['space_min_mm']:g})"))
    for check, key, limit, what in (
            ("edge", "min_copper_edge_clearance", "copper_to_edge_min_mm", "copper to the board edge"),
            ("hole_clearance", "min_hole_clearance", "hole_to_copper_min_mm", "copper to a hole"),
            ("hole_to_hole", "min_hole_to_hole", "hole_to_hole_min_mm", "a hole to the next one")):
        mm = rules.get(key)
        if mm is not None and float(mm) < L[limit] - 1e-6:
            out.append((check, f"DRC allows {what} at {float(mm):g} mm (minimum {L[limit]:g})"))
    for rule in own:
        for kind, check, limit in (("clearance", "spacing", "space_min_mm"),
                                   ("edge_clearance", "edge", "copper_to_edge_min_mm"),
                                   ("hole_clearance", "hole_clearance", "hole_to_copper_min_mm"),
                                   ("hole_to_hole", "hole_to_hole", "hole_to_hole_min_mm")):
            mm = rule["min"].get(kind, math.inf)
            where = f"rule {rule['name']!r} of the board's .kicad_dru"
            if mm is None:
                out.append((check, f"{where} asks for a {kind} that this check cannot read. Write it as "
                                   f"one number with its unit, (min 0.15mm)"))
            elif mm < L[limit] - 1e-6:
                out.append((check, f"{where} allows {kind} {mm:g} mm (minimum {L[limit]:g})"))
    return out


_UNIT_MM = {"mm": 1.0, "um": 0.001, "in": 25.4, "mil": 0.0254, "mils": 0.0254}


# Constraints by which a rule sets how large the openings in mask and stencil are.
# KiCad's plot follows them. Its report is silent: a size is nothing one can break.
OPENINGS = ("solder_mask_expansion", "solder_paste_abs_margin", "solder_paste_rel_margin")


def own_rules(text: str) -> list[dict]:
    """The rules of a .kicad_dru, which KiCad puts above the project's own:
    {name, ignore: it switches a check off, min: {constraint: mm}, openings: the
    OPENINGS it sets}.

    KiCad takes a sum too, `(min 0.1mm + 0.05mm)`. What cannot be read here is
    None. `min_resolved_spokes` is a plain count, without the word min.
    """
    text = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    out = []
    for rule in _boardtext.kids(_boardtext.parse_sexp(f"({text})"), "rule"):
        low: dict[str, float | None] = {}
        for c in _boardtext.kids(rule, "constraint"):
            kind = str(c[1])
            for m in _boardtext.kids(c, "min"):
                n = re.fullmatch(r"([-+]?(?:\d+\.?\d*|\.\d+))\s*([a-z]+)", " ".join(map(str, m[1:])).strip())
                low[kind] = float(n[1]) * _UNIT_MM[n[2]] if n and n[2] in _UNIT_MM else None
            if kind == "min_resolved_spokes":
                n = re.fullmatch(r"\d+", str(c[2]) if len(c) > 2 else "")
                low[kind] = float(n[0]) if n else None
        out.append({"name": str(rule[1]), "ignore": ["severity", "ignore"] in rule, "min": low, "openings": [
            str(c[1]) for c in _boardtext.kids(rule, "constraint") if str(c[1]) in OPENINGS]})
    return out


def _says(msg: str, text: str) -> bool:
    """Is `text` in the message as words of its own? J3.1 is not in "J3.11",
    nor 0.1 in "0.15", and `J3.` is every pin of J3."""
    ends = (r"(?<!\w)" if text[:1].isalnum() else "", r"(?!\w)" if text[-1:].isalnum() else "")
    return bool(text) and re.search(ends[0] + re.escape(text) + ends[1], msg) is not None


def limit_accept(cfg: dict, check: str, msg: str) -> dict | None:
    """The [[fab.limits.accept]] entry that covers this message, if any."""
    for e in _schema.table(cfg, "fab.limits").get("accept") or []:
        if str(e.get("check")) == check and _says(msg, str(e.get("match") or "").strip()):
            return e
    return None


# ---- pcbnew-side helpers ------------------------------------------------------
# Kept in functions so the pure half above imports without KiCad.

def local_clearance_iu(pad) -> int:
    """A pad's own clearance override in KiCad units, 0 when unset.

    pcbnew returns None when unset (std::optional), and the accessor's
    signature moved between KiCad versions.
    """
    try:
        lc = pad.GetLocalClearance()
    except TypeError:
        lc = pad.GetLocalClearance(None)
    return int(lc or 0)


def pad_ring(pad) -> tuple[int, int, int] | None:
    """(x, y, radius) of the copper-free ring a clearance-override pad demands.

    Only an un-netted pad with a local clearance has one: a fiducial, a
    mounting hole. The radius is the pad's half extent plus its clearance --
    nothing added. export_dsn fences the router out of exactly this circle
    (plus the router margin) and the finishers strip exactly what is inside
    it, so copper the router laid legally is never removed.
    """
    if pad.GetNetCode() > 0:
        return None
    lc = local_clearance_iu(pad)
    if not lc:
        return None
    bb = pad.GetBoundingBox()
    c = bb.GetCenter()
    return int(c.x), int(c.y), int(max(bb.GetWidth(), bb.GetHeight()) // 2 + lc)


def own_clearance_iu(item, layer, fallback_iu: int) -> int:
    """The clearance DRC holds this item to on this layer (its netclass, or
    a local override), measured by pcbnew."""
    try:
        v = int(item.GetOwnClearance(layer))
    except Exception:           # noqa: BLE001 -- accessor varies by KiCad major
        return fallback_iu
    return v if v > 0 else fallback_iu


def strip_clearance_iu(a_iu: int, b_iu: int) -> int:
    """The gap under which a finisher may REMOVE copper between two items.

    DRC applies the larger of the two items' clearances; anything at or above
    that (less rounding) passes the gate and stays.
    """
    import pcbnew

    return max(a_iu, b_iu) - pcbnew.FromMM(STRIP_TOLERANCE_MM)


def protected_pads(board, rules: Rules) -> list[tuple]:
    """The SMD pads a via may not touch: (ref, number, x1, y1, x2, y2, shape,
    grow), for every pad with a mask opening that the policy does not open
    to vias. The box is the pad's bounding box grown by its mask expansion
    (a quick first test); `shape` is the pad's real copper outline, to be
    grown by `grow`.

    The box alone was the test once. A pad that is not a rectangle (a ring,
    an L, a rotated oval) does not fill its box, and a via standing in the
    empty corner, clear of the copper by every rule, was called in the pad.
    """
    import pcbnew

    board_exp = int(getattr(board.GetDesignSettings(), "m_SolderMaskExpansion", 0) or 0)
    f_mask, b_mask = board.GetLayerID("F.Mask"), board.GetLayerID("B.Mask")
    f_cu, b_cu = board.GetLayerID("F.Cu"), board.GetLayerID("B.Cu")
    pads = []
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        for p in fp.Pads():
            if p.GetAttribute() != pcbnew.PAD_ATTRIB_SMD:
                continue
            ls = p.GetLayerSet()
            if not ((f_mask >= 0 and ls.Contains(f_mask)) or (b_mask >= 0 and ls.Contains(b_mask))):
                continue        # under mask: nothing is soldered here
            if rules.via_in_pad_allowed(ref, p.GetNumber()):
                continue
            try:
                m = p.GetLocalSolderMaskMargin()
            except TypeError:
                m = None
            exp = max(0, board_exp if m is None else int(m))
            bb = p.GetBoundingBox()
            layer = f_cu if ls.Contains(f_cu) else b_cu
            shape = pcbnew.SHAPE_POLY_SET()
            p.TransformShapeToPolygon(shape, layer, 0, pcbnew.FromMM(0.005), pcbnew.ERROR_OUTSIDE)
            pads.append((ref, p.GetNumber(), bb.GetLeft() - exp, bb.GetTop() - exp,
                         bb.GetRight() + exp, bb.GetBottom() + exp, shape, exp))
    return pads


def via_on_pad(pad: tuple, x: int, y: int, rad: int) -> str | None:
    """How a via of radius `rad` at (x, y) meets one protected_pads() entry:
    "centre in pad", "ring overlaps pad", or None when it is clear of it."""
    import pcbnew

    _ref, _num, x1, y1, x2, y2, shape, grow = pad
    if math.hypot(max(x1 - x, 0, x - x2), max(y1 - y, 0, y - y2)) >= rad:
        return None
    pt = pcbnew.VECTOR2I(int(x), int(y))
    if shape.OutlineCount() == 0:
        return "ring overlaps pad"          # no outline to test: the box stands
    if shape.Contains(pt, -1, int(grow)):
        return "centre in pad"
    if shape.Contains(pt, -1, int(grow + rad)):
        return "ring overlaps pad"
    return None


def vias_in_pads(board, rules: Rules) -> list[dict]:
    """Every via whose copper overlaps an SMD pad's mask opening that the
    policy does not open to vias. The board-side twin of
    validate_gerbers.check_vias_in_pads: this one can name the pad.

    A through via is on both outer layers, so pads on either side count, and
    the test is the via's copper against the opening, not its centre.
    """
    import pcbnew

    f_cu = board.GetLayerID("F.Cu")
    pads = protected_pads(board, rules)
    out = []
    for t in board.GetTracks():
        if t.GetClass() != "PCB_VIA":
            continue
        pos = t.GetPosition()
        try:
            rad = t.GetWidth(f_cu) // 2
        except TypeError:
            rad = t.GetWidth() // 2
        for pad in pads:
            how = via_on_pad(pad, pos.x, pos.y, rad)
            if how:
                out.append({"ref": pad[0], "pad": pad[1], "net": t.GetNetname(),
                            "x": round(pcbnew.ToMM(pos.x), 3),
                            "y": round(pcbnew.ToMM(pos.y), 3),
                            "how": how})
    return out
