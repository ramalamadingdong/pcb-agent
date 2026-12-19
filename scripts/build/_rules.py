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
    less. `[route.completion] clearance_mm` or `[route] astar_clearance_mm`
    under `[route] clearance_mm` is refused: it would lay copper DRC rejects.
  * A pass that REMOVES copper removes only what the gate would fail. It
    measures against the rule itself (`strip_clearance_iu`, the pad ring from
    `pad_ring`), never against its own stricter placement margin.

board.toml keys consumed:
  [route] clearance_mm (default 0.15), router_margin_mm (0.01),
          astar_clearance_mm, edge_clearance_mm, via_size_mm, via_drill_mm,
          small_via_size_mm, small_via_drill_mm,
          forbid_via_in_pad (true), allow_via_in_pad, no_via_pads
  [route.completion] clearance_mm
  [[fanout.thermal_vias]] ref, pad     pads whose via field is deliberate
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from fnmatch import fnmatch

DEFAULT_CLEARANCE_MM = 0.15
DEFAULT_ROUTER_MARGIN_MM = 0.01
# How far above the rule new completion copper sits when nobody says. The
# same 10 um the router gets: enough that a micrometre of rounding through a
# board save does not turn a legal gap into a DRC error.
DEFAULT_COMPLETION_MARGIN_MM = 0.01
DEFAULT_ASTAR_MARGIN_MM = 0.03
# A gap this far under the rule is rounding, not a violation.
STRIP_TOLERANCE_MM = 0.0005


class RuleError(ValueError):
    """board.toml asks for rules that contradict each other."""


def pad_matches(ref: str | None, pad_num: str | None, patterns) -> bool:
    """Match a pad against 'Ref.Pad' or 'Ref' glob patterns (case-sensitive)."""
    if not ref:
        return False
    full = f"{ref}.{pad_num}" if pad_num is not None else None
    for raw in patterns or ():
        pat = str(raw).strip()
        if not pat:
            continue
        if "." in pat:
            if full is not None and fnmatch(full, pat):
                return True
        elif fnmatch(ref, pat):
            return True
    return False


@dataclass(frozen=True)
class Rules:
    clearance_mm: float
    router_margin_mm: float
    completion_clearance_mm: float
    astar_clearance_mm: float
    edge_clearance_mm: float
    via_size_mm: float
    via_drill_mm: float
    forbid_via_in_pad: bool
    allow_via_in_pad: tuple[str, ...] = ()
    no_via_pads: tuple[str, ...] = ()
    thermal_pads: frozenset = field(default_factory=frozenset)
    # (size, drill) of the smaller via a finisher may fall back to where the
    # normal one does not fit, or None. Declared, never assumed: it has to be
    # a size the fab drills, and sync_project_rules lowers the DRC minimum to it.
    small_via_mm: tuple[float, float] | None = None

    @property
    def router_clearance_mm(self) -> float:
        return self.clearance_mm + self.router_margin_mm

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
    route = cfg.get("route") or {}
    comp = route.get("completion") or {}
    clearance = float(route.get("clearance_mm", DEFAULT_CLEARANCE_MM))
    margin = float(route.get("router_margin_mm", DEFAULT_ROUTER_MARGIN_MM))
    completion = float(comp.get("clearance_mm", clearance + DEFAULT_COMPLETION_MARGIN_MM))
    astar = float(route.get("astar_clearance_mm", clearance + DEFAULT_ASTAR_MARGIN_MM))
    problems = []
    if clearance <= 0:
        problems.append(f"[route] clearance_mm = {clearance} must be positive")
    if margin < 0:
        problems.append(f"[route] router_margin_mm = {margin} must not be negative")
    for where, value in (("[route.completion] clearance_mm", completion),
                         ("[route] astar_clearance_mm", astar)):
        if value < clearance - 1e-9:
            problems.append(
                f"{where} = {value} is under [route] clearance_mm = {clearance}: "
                f"that pass would lay copper closer than DRC allows. A pass that "
                f"adds copper may keep more than the rule, never less")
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
    if problems:
        raise RuleError("; ".join(problems))
    thermal = frozenset(
        (str(tv.get("ref", "")), str(tv.get("pad", "")))
        for tv in ((cfg.get("fanout") or {}).get("thermal_vias") or [])
        if isinstance(tv, dict) and tv.get("ref") and tv.get("pad") is not None)
    return Rules(
        clearance_mm=clearance,
        router_margin_mm=margin,
        completion_clearance_mm=completion,
        astar_clearance_mm=astar,
        edge_clearance_mm=float(route.get("edge_clearance_mm") or 0.0),
        via_size_mm=float(route.get("via_size_mm", 0.6)),
        via_drill_mm=float(route.get("via_drill_mm", 0.3)),
        forbid_via_in_pad=bool(route.get("forbid_via_in_pad", True)),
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
