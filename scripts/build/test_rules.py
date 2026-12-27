#!/usr/bin/env python3
"""Tests for the shared rule set (_rules.py), the config overrides the retry
ladder travels in (_lib), and the ladder itself (route.py).

    python3 scripts/build/test_rules.py     (no KiCad needed)
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import _lib  # noqa: E402
import _rules  # noqa: E402
import route  # noqa: E402
import validate_gerbers  # noqa: E402

failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def raises(cfg: dict) -> str | None:
    try:
        _rules.load(cfg)
    except _rules.RuleError as exc:
        return str(exc)
    return None


def dies(fn) -> str | None:
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            fn()
    except SystemExit:
        return err.getvalue() or "exit"
    return None


def pattern_tests() -> None:
    """One meaning of a net pattern, in the passes and in the checker."""
    nets = ["VIN", "vin", "+3V3", "+5V", "PVDD_A", "PVDD_B", "D0", "D[0]", "A.B", "AxB", "", None]
    for pats, want in ((["VIN"], {"VIN", "vin"}), (["pvdd_?"], {"PVDD_A", "PVDD_B"}),
                       (["+*V*"], {"+3V3", "+5V"}), (["D[0]"], {"D[0]"}), (["A.B"], {"A.B"}),
                       (["PVDD"], set()), ([], set())):
        got = {n for n in nets if _rules.net_matches(n, pats)}
        check(f"net pattern {pats}: the whole name, any case, no set of characters", got == want, str(got))
        check(f"net pattern {pats}: the checker's copy says the same",
              {n for n in nets if validate_gerbers.net_matches(n, pats)} == got)

    pads = [("U1", "1"), ("U1", "10"), ("U1", ""), ("U1", None), ("U10", "1"), ("u1", "1"), (None, "1")]
    for pats, want in ((["U1"], pads[:4]), (["U1.*"], pads[:4]), (["U1.1"], pads[:1]), (["U1."], pads[2:4]),
                       (["U?"], pads[:4]), (["U*.1"], [pads[0], pads[4]]), ([" U1.1 ", ""], pads[:1]),
                       ([], [])):
        for who in (_rules, validate_gerbers):
            got = [p for p in pads if who.pad_matches(*p, pats)]
            check(f"pad pattern {pats} in {who.__name__}: a part, or its pads with or without a number",
                  got == want, str(got))


def spacing_tests() -> None:
    """What a pass keeps for itself is held against what DRC enforces."""
    for path, key in (("route", "astar_clearance_mm"), ("route.completion", "clearance_mm"),
                      ("fanout", "clearance_mm"), ("direct", "clearance_mm")):
        def cfg(value):
            out = {"route": {"clearance_mm": 0.2}}
            t = out
            for part in path.split("."):
                t = t.setdefault(part, {})
            t[key] = value
            return out
        why = raises(cfg(0.18))
        check(f"[{path}] {key} under the rule is refused", bool(why) and f"[{path}] {key}" in why, str(why))
        check(f"[{path}] {key} at the rule is accepted", raises(cfg(0.2)) is None)
    r = _rules.load({"route": {"clearance_mm": 0.2}})
    check("fanout and direct tracks keep the rule when nobody says more",
          r.fanout_clearance_mm == 0.2 and r.direct_clearance_mm == 0.2)

    why = raises({"route": {"edge_clearance_mm": 0.3}})
    check("a router let nearer the board edge than DRC allows is refused",
          bool(why) and "min_copper_edge_clearance_mm" in why, str(why))
    r = _rules.load({"route": {"edge_clearance_mm": 0.3}, "rules": {"min_copper_edge_clearance_mm": 0.3}})
    check("the same distance, declared for DRC too, is accepted", r.drc_edge_mm == 0.3)
    check("DRC's edge distance: KiCad's own when nobody says, the router's when that is more",
          _rules.load({}).drc_edge_mm == 0.5
          and _rules.load({"route": {"edge_clearance_mm": 0.8}}).drc_edge_mm == 0.8)

    power = {"patterns": ["VIN", "+*V*"], "class_width_mm": 0.5}
    r = _rules.load({"nets": {"power": power}})
    check("a power net is finished at the width of its class, a signal at the track width",
          r.width_mm("vin") == 0.5 and r.width_mm("+3V3") == 0.5 and r.width_mm("SDA") == r.track_width_mm)
    r = _rules.load({"route": {"power_track_width_mm": 0.4}, "nets": {"power": power}})
    check("[route] power_track_width_mm goes before the class width", r.width_mm("VIN") == 0.4)
    why = raises({"route": {"power_track_width_mm": 0.3}, "nets": {"power": {**power, "min_width_mm": 0.4}}})
    check("a power track thinner than the gerber check allows is refused",
          bool(why) and "min_width_mm" in why, str(why))
    fed = {**power, "min_width_mm": 0.4, "plane_fed": ["VIN"]}
    r = _rules.load({"nets": {"power": fed}})
    check("the least width of a track: nothing for a signal, the minimum for a power net",
          r.least_width_mm("SDA") == 0 and r.least_width_mm("+3V3") == 0.4 and r.least_width_mm("+3V3", 1) == 0.4)
    check("... and a short stub on a net a plane feeds may be thinner, a long one not",
          r.least_width_mm("VIN", 3.0) == 0 and r.least_width_mm("VIN", 3.2) == 0.4 and r.least_width_mm("VIN") == 0.4)
    r = _rules.load({"nets": {"power": {**fed, "accept": [
        {"net": "+3V*", "min_width_mm": 0.2, "reason": "r"},
        {"net": "+5V", "layer": "F_Cu", "min_width_mm": 0.25, "reason": "r"}]}}})
    check("thin copper the ledger lets through may be laid, on the layer it names",
          [r.least_width_mm("+3V3"), r.least_width_mm("+3V3", layer="B.Cu"), r.least_width_mm("+5V", layer="F.Cu"),
           r.least_width_mm("+5V", layer="B.Cu"), r.least_width_mm("+5V")] == [0.2, 0.2, 0.25, 0.4, 0.4])
    r = _rules.load({"rules": {"min_track_width_mm": 0.22}, "nets": {"power": {**fed, "accept": [
        {"net": "+3V3", "min_width_mm": 0.2, "reason": "r"}]}}})
    check("no track is thinner than DRC lets it be, a stub and an accepted width included",
          [r.least_width_mm("SDA"), r.least_width_mm("VIN", 1), r.least_width_mm("VIN"), r.least_width_mm("+3V3")]
          == [0.22, 0.22, 0.4, 0.22])
    wide = {"patterns": ["VIN"], "class_width_mm": 1.0}
    r = _rules.load({"nets": {"power": {**wide, "min_width_mm": 0.3}}})
    check("a late power link is tried at the class width, then down to the minimum",
          r.link_widths_mm("VIN") == (1.0, 0.55, 0.3), str(r.link_widths_mm("VIN")))
    check("... a signal at its one width, and so a power net with no minimum",
          r.link_widths_mm("SDA") == (r.track_width_mm,)
          and _rules.load({"nets": {"power": wide}}).link_widths_mm("VIN") == (1.0,))
    why = raises({"nets": {"power": {**power, "class_width_mm": 0.3, "min_width_mm": 0.4}}})
    check("a power class thinner than the gerber check allows is refused",
          bool(why) and "class_width_mm" in why, str(why))


def pour_tests() -> None:
    copper = ["F.Cu", "B.Cu"]

    def pour(net="GND", box=(0, 0, 10, 10), layer="F_Cu", **more):
        return {"net": net, "layer": layer, **({"bbox": list(box)} if box else {}), **more}

    def faults(*pours):
        return _rules.pour_faults(list(pours), copper)

    check("two pours apart are fine", faults(pour(), pour("VIN", (20, 0, 30, 10))) == ([], []))
    bad, _ = faults(pour(), pour("VIN", (5, 5, 15, 15)))
    check("two nets in one place at one priority are refused",
          len(bad) == 1 and "decided at random" in bad[0], str(bad))
    check("... a corner given last to first is the same box",
          len(faults(pour(), pour("VIN", (15, 15, 5, 5)))[0]) == 1)
    check("... and a pour without an outline covers its whole layer",
          len(faults(pour(), pour("VIN", None))[0]) == 1)
    check("two nets in one place, one with a higher priority, are fine",
          faults(pour(), pour("VIN", (5, 5, 15, 15), priority=1)) == ([], []))
    check("two nets in one place on two layers are fine",
          faults(pour(), pour("VIN", (5, 5, 15, 15), layer="B.Cu")) == ([], []))
    check("two nets whose pours only share a side or a corner are fine",
          faults(pour(), pour("VIN", (10, 0, 20, 10)), pour("VCC", (10, 10, 20, 20))) == ([], []))
    ell = [[0, 0], [30, 0], [30, 30], [20, 30], [20, 10], [0, 10]]
    check("... also round the corner of an L",
          faults(pour(box=None, polygon=ell), pour("VIN", (0, 10, 20, 30))) == ([], []))
    bad, _ = faults(pour(), pour("VIN", (0, 0, 10, 10)))
    check("... but one and the same outline is one place", len(bad) == 1 and "at random" in bad[0], str(bad))
    bad, _ = faults(pour(layer="F_Cu"), pour("VIN", (5, 5, 15, 15), layer="F.Cu"))
    check("a layer spelt two ways is one layer", len(bad) == 1 and "at random" in bad[0], str(bad))
    bad, _ = faults(pour(), pour(box=(10, 0, 20, 10)))
    check("one net in two pours that touch is refused: one polygon",
          len(bad) == 1 and "one polygon" in bad[0], str(bad))
    bad, warn = faults(pour(), pour(box=(10, 0, 20, 10), priority=1))
    check("... at two priorities it is a warning", not bad and len(warn) == 1, f"{bad} {warn}")
    ring = [[-5, -5], [15, -5], [15, 15], [-5, 15]]
    check("a pour that lies wholly inside another is found, whichever is written first",
          all(len(faults(*p)[0]) == 1 for p in
              ([pour(), pour("VIN", None, polygon=ring)], [pour("VIN", None, polygon=ring), pour()])))
    for name, entry, want in (
            ("a layer the board does not have", pour(layer="In1_Cu"), "no such layer"),
            ("both a box and a polygon", pour(polygon=ring), "both bbox and polygon"),
            ("a polygon of two corners", pour(box=None, polygon=ring[:2]), "3 or more"),
            ("no height", pour(box=(5, 5, 17, 5)), "no area at all"),
            ("three corners in one line", pour(box=None, polygon=[[0, 0], [5, 5], [9, 9]]), "no area at all"),
            ("corners in a cross", pour(box=None, polygon=[[0, 0], [10, 10], [10, 0], [0, 10]]), "cross"),
            ("keep_tracks_out with no outline", pour(box=None, keep_tracks_out=True), "keep_tracks_out")):
        bad, _ = faults(entry)
        check(f"a pour with {name} is refused", len(bad) == 1 and want in bad[0], str(bad))
    slit = [[0, 0], [10, 0], [10, 10], [0, 10], [0, 5], [3, 5], [3, 7], [6, 7], [6, 3], [3, 3], [3, 5], [0, 5]]
    check("a hole drawn in one line with its outline is no cross",
          faults(pour(box=None, polygon=slit)) == ([], []), str(faults(pour(box=None, polygon=slit))))

    # What fills to nothing, on a board of 50 x 40 mm.
    def on_board(*pours):
        return _rules.pour_faults(list(pours), copper, (0.0, 0.0, 50.0, 40.0))

    bad, _ = on_board(pour(box=None), pour("VIN", (120, 60, 140, 80), priority=1))
    check("a pour typed in the page's millimetres is refused", len(bad) == 1 and "(VIN on F_Cu)" in bad[0]
          and "off the board" in bad[0], str(bad))
    check("... one that hangs over the edge is not",
          on_board(pour("VIN", (-5, 10, 12, 60))) == ([], []))
    bad, _ = on_board(pour(box=None, priority=1), pour("VIN", (5, 5, 17, 10)))
    check("a pour under another net's that wins over all of it is refused",
          len(bad) == 1 and "#2 (VIN on F_Cu)" in bad[0] and "nothing is left" in bad[0], str(bad))
    check("... also when the size of the board is not known",
          len(faults(pour(box=None, priority=1), pour("VIN", (5, 5, 17, 10)))[0]) == 1)
    two = pour(box=(0, 0, 12, 40), priority=1), pour("5V", (12, 0, 50, 40), priority=2)
    bad, _ = on_board(*two, pour("VIN", (5, 5, 17, 10)))
    check("... and when it takes two to cover it", len(bad) == 1 and "#1" in bad[0] and "#2 (5V" in bad[0], str(bad))
    check("a strip that is left is a pour",
          on_board(pour(box=(0, 0, 50, 39.5), priority=1), pour("VIN", None)) == ([], []))
    check("a pour of the same net on top leaves its copper there",
          on_board(pour(box=None, priority=1), pour(box=(5, 5, 17, 10)))[0] == [])


def fab_tests() -> None:
    def lim(layers, **given):
        return _rules.fab_limits({"fab": {"limits": given}}, layers)

    L = lim(2)
    check("fab limits, 1 oz on two layers: the fab's row",
          (L["track_min_mm"], L["space_min_mm"], L["pth_ring_min_mm"], L["pth_ring_rec_mm"],
           L["plated_slot_min_mm"]) == (0.10, 0.10, 0.18, 0.25, 0.50), str(L))
    L = lim(4)
    check("... on four layers", (L["track_min_mm"], L["pth_ring_min_mm"], L["plated_slot_min_mm"])
          == (0.09, 0.15, 0.35), str(L))
    check("2 oz copper needs wider tracks", lim(2, copper_oz=2)["track_min_mm"] == 0.16
          and lim(4, copper_oz=2)["track_min_mm"] == 0.15)
    check("a weight between two rows takes the heavier row", lim(2, copper_oz=1.5)["track_min_mm"] == 0.16)
    check("a number written in board.toml goes before the row",
          lim(2, track_min_mm=0.127)["track_min_mm"] == 0.127)
    for layers, oz in ((4, 3.5), (2, 6)):
        try:
            why = str(lim(layers, copper_oz=oz))
        except _rules.RuleError as exc:
            why = f"refused: {exc}"
        check(f"{oz} oz on {layers} layers is not offered, and that is said",
              why.startswith("refused") and "no such row" in why, why)
    own = dict(track_min_mm=0.3, pth_ring_min_mm=0.3, pth_ring_rec_mm=0.3)
    check("... unless board.toml gives the numbers", lim(4, copper_oz=3.5, **own)["space_min_mm"] == 0.3)

    L = lim(2)
    check("rules the fab can make say nothing",
          _rules.finer_than_fab({"Default": 0.15}, {"min_hole_clearance": 0.25,
                                                    "min_copper_edge_clearance": 0.5}, L) == [])
    out = _rules.finer_than_fab({"Default": 0.15, "Power": 0.015}, {}, L)
    check("a net class finer than the fab makes is named",
          len(out) == 1 and out[0][0] == "spacing" and "Power" in out[0][1], str(out))
    for floor, want in ((0.05, ["spacing"]), (0.0, []), (L["space_min_mm"], [])):
        out = [c for c, _m in _rules.finer_than_fab({}, {"min_clearance": floor}, L)]
        check(f"a floor of {floor:g} mm under a pad's own clearance is "
              + ("refused" if want else "let through"), out == want, str(out))
    own = _rules.own_rules("""(version 1)
        # (rule "a comment" (constraint clearance (min 0.01mm)))
        (rule "near (the chip)" (condition "A.Name == '(x)'") (constraint clearance (min 2mil)))
        (rule wide (constraint clearance (min 0.3mm)) (constraint track_width (min 0.2mm) (opt 0.3mm)))
        (rule quiet (severity ignore) (constraint edge_clearance (min 0mm)))""")
    check("a board's own rule file is read as KiCad reads it",
          [(r["name"], r["ignore"]) for r in own]
          == [("near (the chip)", False), ("wide", False), ("quiet", True)]
          and abs(own[0]["min"]["clearance"] - 0.0508) < 1e-9
          and own[1]["min"] == {"clearance": 0.3, "track_width": 0.2}, str(own))
    # Each of these was tried in KiCad 10: it takes the first five, and drops the file for the sixth.
    for written, mm in (("(min 0.05 mm)", 0.05), ('(min "0.05mm")', 0.05), ("(min .05mm) (opt 1mm)", 0.05),
                        ("(min 1mm) (min 0.05mm)", 0.05), ("(min 0.04mm + 0.01mm)", None), ("(min 0.05)", None)):
        rule = _rules.own_rules(f'(version 1)\n(rule "r" (constraint clearance {written}))')
        said = [m for _c, m in _rules.finer_than_fab({}, {}, L, rule)]
        check(f"{written}: {'too fine, and said' if mm else 'cannot be read here, and said'}",
              rule[0]["min"] == {"clearance": mm} and len(said) == 1
              and ("0.05 mm" if mm else "cannot read") in said[0], f"{rule} {said}")
    for written in ("(opt 0.05mm)", ""):
        rule = _rules.own_rules(f'(version 1)\n(rule "r" (constraint clearance {written}))')
        check(f"a rule with {written or 'nothing'} has no minimum to judge",
              rule[0]["min"] == {} and _rules.finer_than_fab({}, {}, L, rule) == [], str(rule))
    rule = _rules.own_rules('(version 1)\n(rule "s" (constraint min_resolved_spokes 0))')
    check("a count of spokes is read too", rule[0]["min"] == {"min_resolved_spokes": 0.0}, str(rule))
    rule = _rules.own_rules('(version 1)\n(rule "s" (constraint solder_mask_expansion (opt 0.3mm)) (constraint clearance (min 1mm))'
                            ' (constraint solder_paste_rel_margin (opt -0.1)))\n(rule "t" (constraint clearance (min 1mm)))')
    check("a rule that sets the openings of mask or stencil is told by what it sets",
          [r["openings"] for r in rule] == [["solder_mask_expansion", "solder_paste_rel_margin"], []], str(rule))
    out = _rules.finer_than_fab({}, {}, L, own)
    check("a rule of the board's own that is finer than the fab can make is named",
          [c for c, _m in out] == ["spacing", "edge"] and "near (the chip)" in out[0][1], str(out))
    out = _rules.finer_than_fab({}, {"min_hole_to_hole": 0.1}, L)
    check("so is a hole spacing DRC would pass and a drill would not",
          [c for c, _m in out] == ["hole_to_hole"], str(out))
    out = _rules.finer_than_fab({}, {"min_hole_clearance": 0.05, "min_copper_edge_clearance": 0.1}, L)
    check("so are an edge and a hole rule under the fab's",
          sorted(c for c, _m in out) == ["edge", "hole_clearance"], str(out))
    cfg = {"fab": {"limits": {"accept": [{"check": "spacing", "match": "Power", "reason": "r"},
                                         {"check": "edge", "match": "", "reason": "r"}]}}}
    check("an accepted limit is found by its check and its words",
          _rules.limit_accept(cfg, "spacing", "net class Power: ...") is not None
          and _rules.limit_accept(cfg, "spacing", "net class Default: ...") is None)
    check("an accept with no words covers nothing", _rules.limit_accept(cfg, "edge", "anything") is None)
    check("... nor does its check stand for another", _rules.limit_accept(cfg, "track", "net class Power") is None)

    def covers(match: str, msg: str) -> bool:
        return _rules.limit_accept({"fab": {"limits": {"accept": [
            {"check": "c", "match": match, "reason": "r"}]}}}, "c", msg) is not None
    ring = "J3.{} annular ring 0.150 mm (minimum 0.18)"
    check("an accepted J3.1 is not J3.11, nor is J1 the J of J11 or 0.1 the 0.15 of a ring",
          covers("J3.1", ring.format(1)) and not covers("J3.1", ring.format(11))
          and not covers("J1", "J11.1 annular ring") and not covers("0.1", ring.format(1))
          and not covers("3.1", ring.format(1)))
    check("... J3 and `J3.` are all of its pins, and signs at either end are words too",
          all(covers(m, ring.format(n)) for m in ("J3", "J3.", "(minimum 0.18)") for n in (1, 11)))


def island_limits() -> None:
    import pour_islands

    def piece(*pads: str, vias: int = 0) -> dict:
        return {"area_mm2": 5.0, "at": [1, 1], "pads": list(pads), "vias": vias}

    found = {"GND": {"In1_Cu": {"islands": [piece("U1.1", vias=9), piece(vias=1), piece("C1.2")], "slivers": 0},
                     "F_Cu": {"islands": [piece("U1.1"), piece()], "slivers": 4}}}

    def judged(**limits) -> list[str]:
        fails, _summary = pour_islands.judge(found, {
            "build": {"layers": 4}, "layers": {"planes": ["In1.Cu"]}, "route": {"islands": limits}})
        return [f.split(":")[0] for f in fails]
    plane, outer = "GND on plane layer In1_Cu", "GND on F_Cu"
    check("a plane in more pieces than max_plane_islands fails, and no other layer does",
          judged(max_plane_islands=2) == [plane] and judged(max_plane_islands=1) == [plane]
          and judged(max_plane_islands=3) == [])
    check("max_islands counts on every layer",
          judged(max_islands=1) == [outer, "GND on In1_Cu"] and judged(max_islands=2) == ["GND on In1_Cu"]
          and judged(max_islands=3) == [])
    check("a floating piece has neither a pad nor a via", judged(fail_floating=True) == [outer]
          and judged() == [])


def main() -> int:
    pattern_tests()
    spacing_tests()
    pour_tests()
    island_limits()
    fab_tests()

    r = _rules.load({})
    check("defaults: rule 0.15, router told rule + 10 um",
          r.clearance_mm == 0.15 and abs(r.router_clearance_mm - 0.16) < 1e-9)
    check("defaults: completion and A* sit at or above the rule",
          r.completion_clearance_mm >= r.clearance_mm and r.astar_clearance_mm >= r.clearance_mm)

    # A real case: router at 0.127, completion at 0.13. Legal -- a finisher
    # may keep MORE than the rule -- and the strip threshold is the rule.
    r = _rules.load({"route": {"clearance_mm": 0.127, "completion": {"clearance_mm": 0.13}}})
    check("completion above the rule is accepted", r.completion_clearance_mm == 0.13)
    check("completion defaults follow a changed rule",
          abs(_rules.load({"route": {"clearance_mm": 0.127}}).completion_clearance_mm - 0.137) < 1e-9)
    why = raises({"route": {"clearance_mm": 0.2, "completion": {"clearance_mm": 0.16}}})
    check("completion under the rule is refused", bool(why) and "never less" in why, str(why))
    why = raises({"route": {"clearance_mm": 0.2, "astar_clearance_mm": 0.18}})
    check("A* clearance under the rule is refused", bool(why))
    check("a non-positive rule is refused", bool(raises({"route": {"clearance_mm": 0}})))

    # via-in-pad: one policy
    r = _rules.load({"route": {"allow_via_in_pad": ["U1.9", "TP*"], "no_via_pads": ["U5.EP", "TP3"]},
                     "fanout": {"thermal_vias": [{"ref": "U4", "pad": "25"}]}})
    check("via in an ordinary pad is forbidden by default", not r.via_in_pad_allowed("R1", "1"))
    check("allow_via_in_pad Ref.Pad", r.via_in_pad_allowed("U1", "9") and not r.via_in_pad_allowed("U1", "8"))
    check("allow_via_in_pad Ref glob", r.via_in_pad_allowed("TP12", "1"))
    check("a pattern without a dot names parts: U*5 is U15, not pad 5 of U1",
          _rules.pad_matches("U15", "1", ["U*5"]) and not _rules.pad_matches("U1", "5", ["U*5"]))
    check("no_via_pads wins over allow", not r.via_in_pad_allowed("TP3", "1"))
    check("a [[fanout.thermal_vias]] pad is open to vias", r.via_in_pad_allowed("U4", "25"))
    r = _rules.load({"route": {"forbid_via_in_pad": False, "no_via_pads": ["U5.EP"]}})
    check("policy off: allowed, except no_via_pads",
          r.via_in_pad_allowed("R1", "1") and not r.via_in_pad_allowed("U5", "EP"))

    r = _rules.load({"route": {"small_via_size_mm": 0.45, "small_via_drill_mm": 0.2}})
    check("a small fallback via is declared, never assumed",
          r.small_via_mm == (0.45, 0.2) and _rules.load({}).small_via_mm is None)
    check("half a small via is refused", bool(raises({"route": {"small_via_size_mm": 0.45}})))
    doc: dict = {}
    _lib.sync_project_rules(doc, {"route": {"via_size_mm": 0.6, "via_drill_mm": 0.3,
                                            "small_via_size_mm": 0.45, "small_via_drill_mm": 0.2}})
    check("the project's DRC minimum follows the small via",
          doc["board"]["design_settings"]["rules"]["min_via_diameter"] == 0.45
          and doc["board"]["design_settings"]["rules"]["min_through_hole_diameter"] == 0.2)
    for asked, want in (({}, 0.2), ({"rules": {"min_hole_to_hole_mm": 0.3}}, 0.3)):
        doc = {}
        _lib.sync_project_rules(doc, {"build": {"layers": 4}, **asked})
        check(f"the project's hole spacing is {'[rules]' if asked else 'the fab'}'s",
              doc["board"]["design_settings"]["rules"]["min_hole_to_hole"] == want)

    # the finishers ask _rules, not their own tables
    here = Path(__file__).resolve().parent
    for name in ("finish_routes.py", "post_route_fix.py", "export_dsn.py"):
        src = (here / name).read_text(encoding="utf-8")
        check(f"{name} reads the shared rule set", "_rules.load_or_fail(cfg)" in src)
        check(f"{name} takes the pad ring from _rules", "_rules.pad_ring(" in src)
    fin = (here / "finish_routes.py").read_text(encoding="utf-8")
    check("finish_routes strips against the DRC rule, not its own clearance",
          "strip_clearance_iu" in fin and "if d < mm(CLEAR):\n                hit = d" not in fin)

    # config overrides
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "board.toml"
        p.write_text('[route]\nedge_clearance_mm = 0.4\nvia_size_mm = 0.6\n', encoding="utf-8")
        os.environ.pop(_lib.OVERRIDE_ENV, None)
        check("no override: board.toml as written",
              _lib.load_config(p)["route"]["edge_clearance_mm"] == 0.4)
        os.environ[_lib.OVERRIDE_ENV] = json.dumps({"route": {"edge_clearance_mm": 0.44}})
        cfg = _lib.load_config(p)
        check("override replaces one key and keeps the table's others",
              cfg["route"]["edge_clearance_mm"] == 0.44 and cfg["route"]["via_size_mm"] == 0.6)
        os.environ[_lib.OVERRIDE_ENV] = "{not json"
        check("a malformed override fails loudly", bool(dies(lambda: _lib.load_config(p))))
        os.environ.pop(_lib.OVERRIDE_ENV, None)

    # the retry ladder
    lad = route.retry_ladder({"route": {"edge_clearance_mm": 0.4}})
    check("ladder: first rung is board.toml as written", lad[0] == {})
    check("ladder: default is four attempts, each a wider edge margin",
          [x.get("edge_clearance_mm") for x in lad] == [None, 0.42, 0.44, 0.46], str(lad))
    check("ladder: no edge margin declared -> one attempt",
          route.retry_ladder({"route": {}}) == [{}])
    check("ladder: attempts = 1 switches it off",
          route.retry_ladder({"route": {"edge_clearance_mm": 0.4, "retry": {"attempts": 1}}}) == [{}])
    lad = route.retry_ladder({"route": {"edge_clearance_mm": 0.4,
                                        "retry": {"edge_clearance_mm": [0.4, 0.45, 0.5]}}})
    check("ladder: explicit rungs", [x.get("edge_clearance_mm") for x in lad] == [None, 0.45, 0.5])
    check("ladder: a rung that relaxes the rule is refused",
          bool(dies(lambda: route.retry_ladder(
              {"route": {"edge_clearance_mm": 0.4, "retry": {"edge_clearance_mm": [0.3]}}}))))

    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
