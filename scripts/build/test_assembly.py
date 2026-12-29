#!/usr/bin/env python3
"""Tests for the assembly stage: placement corrections (_assembly.py), the
comparison with the fab's own parts (_fabpart.py), the check that judges it
(assembly_check.py) and the package gate that reads its verdict
(validate_gerbers.check_assembly).

    python3 scripts/build/test_assembly.py     (no KiCad, no network)

The parts, their numbers and the fab's answers about them are made up here.
"""

from __future__ import annotations

import contextlib
import csv
import datetime
import hashlib
import io
import itertools
import json
import math
import os
import re
import sys
import tempfile
import time
import tomllib
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import _assembly as a  # noqa: E402
import _fabpart as fp  # noqa: E402
import _lib  # noqa: E402
import _values  # noqa: E402
import assembly_check as ac  # noqa: E402
import export_fab  # noqa: E402
import validate_gerbers as vg  # noqa: E402
from _boardtext import Board, Pad, Part, parse_sexp  # noqa: E402
from _boardtext import _part as part_of  # noqa: E402

failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def refused(cfg: dict, td: str) -> str | None:
    try:
        a.load_corrections(cfg, td)
    except a.AssemblyConfigError as exc:
        return str(exc)
    return None


def pads(*rows):
    return [{"num": n, "x": x, "y": y, "w": w, "h": h} for n, x, y, w, h in rows]


def gate(cfg: dict, pkg_root: Path, cfg_dir: Path) -> tuple[str, str]:
    rep = vg.Report()
    vg.check_assembly(vg.FabPackage(root=pkg_root, config_dir=cfg_dir), cfg, rep)
    return rep.results[-1].status, rep.results[-1].detail


def sizes() -> None:
    """Pad sizes against the fab's footprint."""
    fab = pads(("1", -1, 0, 1.0, 2.0), ("2", 1, 0, 1.0, 2.0))
    check("pads drawn a little differently from the fab's are fine",
          fp.land_sizes(pads(("1", -1, 0, 0.9, 1.6), ("2", 1, 0, 1.3, 2.4)), fab) == [])
    half = fp.land_sizes(pads(("1", -1, 0, 0.5, 1.0), ("2", 1, 0, 1.0, 2.0)), fab)
    check("a pad at half length and width is named", len(half) == 1 and "pad 1" in half[0], str(half))
    check("a pad at twice length and width is named",
          len(fp.land_sizes(pads(("1", -1, 0, 2.0, 4.0)), fab)) == 1)
    check("sizes are compared after the quarter turn between the two footprints",
          fp.land_sizes(pads(("1", 0, -1, 2.0, 1.0), ("2", 0, 1, 2.0, 1.0)), fp.turned(fab, 90)) == [])
    check("a custom pad, whose size is only its anchor's, is not compared",
          fp.land_sizes([dict(pads(("1", -1, 0, 0.1, 0.1))[0], custom=True)], fab) == [])
    slot = [dict(fab[0], hole=(1.0, 2.0))]
    check("a slot takes a pin as thick and as long as the fab's, give or take a tenth",
          fp.pin_holes([dict(fab[0], hole=(0.95, 1.8))], slot) == []
          and "1.00 x 2.00" in fp.pin_holes([dict(fab[0], hole=(0.7, 2.0))], slot)[0]
          and "1.00 x 2.00" in fp.pin_holes([dict(fab[0], hole=(1.0, 1.5))], slot)[0])
    check("a hole of 0.3 mm is a via under a thermal pad, not a pin's", fp.pin_holes(fab, [dict(fab[0], hole=(0.3, 0.3))]) == [])
    names = {"R_0603_1608Metric": "0603", "C0402": "0402", "LED0603-RD": "0603", "Lib:R_0805_2012Metric": "0805",
             "0201": "0201", "C_1808_4520Metric": "1808", "CAP-SMD_L3.2-W1.6-0603": None, "SOT-23-3": None, "R06031": None}
    check("a chip size is read where a name begins with it", {n: fp.chip_size(n) for n in names} == names,
          {n: fp.chip_size(n) for n in names})
    bodies = {"R_0603_1608Metric": (1.6, 0.8), "Crystal_SMD_3225-4Pin_3.2x2.5mm": (3.2, 2.5), "L_6.3x6.3_H3": (6.3, 6.3),
              "QFN-16-1EP_3x4mm_P0.5mm_EP1.75x1.75mm": (4.0, 3.0), "CP_EIA-3528-21_Kemet-B": (3.5, 2.8),
              "CASE-B_3528": (3.5, 2.8), "IND-SMD_L6.0-W5.5_X1": (6.0, 5.5), "C_Rect_L7.2mm_W2.5mm_P5.00mm": (7.2, 2.5),
              "CP_Elec_6.3x7.7": None, "PinHeader_1x02_P2.54mm": None, "QFN-16-1EP_EP1.75x1.75mm": None, "SOT-23": None}
    check("the size of a body is read from both libraries' names, and a thermal pad's, a can's or a row of pins is none",
          {n: fp.body_size(n) for n in bodies} == bodies, {n: fp.body_size(n) for n in bodies if fp.body_size(n) != bodies[n]})
    pairs = {("SOIC-8_3.9x4.9mm_P1.27mm", "SOP-8_L5.0-W4.0-P1.27-LS6.0-BL"): None,
             ("Crystal_SMD_2520-4Pin_2.5x2.0mm", "SMD-4P_L3.2-W2.5-BL"): "3.2 x 2.5 mm",
             ("CP_EIA-6032-28_Kemet-C", "CASE-B_3528"): "3.5 x 2.8 mm", ("C_1808_4520Metric", "C1206"): "1206 part",
             ("LED_0402_1005Metric", "LED-SMD_L1.6-W0.8-R-RD"): "1.6 x 0.8 mm", ("SOT-23", "SOT-23-3_L2.9-W1.3"): None}
    said = {p: fp.another_size(*p) for p in pairs}
    check("... and another one is another part", all((said[p] is None) if w is None else w in (said[p] or "")
                                                     for p, w in pairs.items()), said)
    check("a number several pads share is not compared",
          fp.land_sizes(pads(("1", -1, 0, 0.1, 0.1), ("1", -1, 1, 0.1, 0.1)), fab) == [])


def corrections() -> None:
    """The sources of a correction, and which one wins."""
    with tempfile.TemporaryDirectory() as td:
        (Path(td) / "off.json").write_text(json.dumps(
            {"U4": {"rot": 270, "dx": 0, "dy": 0}, "J3": {"rot": 270, "dx": -0.762, "dy": 0},
             "J1": {"rot": 0, "dx": 0, "dy": 1.27}, "Q1": {"rot": 180, "dx": 0.1, "dy": 0}}))
        cfg = {"fab": {"jlc": {
            "rot180": ["Q1", "Q2"], "corrections_file": "off.json",
            "correction": [{"ref": "J3", "rotation": 90, "dx": 0.5, "reason": "by hand"}],
            "proven": [{"ref": "J1", "lcsc": "C1", "rotation": 0, "reason": "previous order, built unshifted"}]}}}
        c = a.load_corrections(cfg, td)
        check("rot180 is shorthand for +180", c["Q2"].rot == 180 and c["Q2"].source == "rot180")
        check("the measured file outranks rot180", c["Q1"].source == "file" and c["Q1"].dx == 0.1)
        check("any angle: +270 from the file", c["U4"].rot == 270)
        check("a hand correction outranks the file", c["J3"].rot == 90 and c["J3"].dx == 0.5)
        check("proven outranks everything and keeps its reason",
              c["J1"].proven and c["J1"].is_identity and "previous order" in c["J1"].reason)
        turns = {"fab": {"jlc": {k: [{"ref": f"U{r}", "lcsc": "C1", "rotation": r, "reason": "r"} for r in (270, 450)]
                                 for k in ("proven", "correction")}}}
        got = [a.load_corrections({"fab": {"jlc": {k: turns["fab"]["jlc"][k]}}}, td) for k in ("proven", "correction")]
        check("a turn is one turn, however often it goes round", [(c["U270"].rot, c["U450"].rot) for c in got] == [(270, 90)] * 2, got)
        why = refused({"fab": {"jlc": {"proven": [{"ref": "J1", "lcsc": "C1"}]}}}, td)
        check("proven without a reason is refused", bool(why) and "reason" in why, str(why))
        why = refused({"fab": {"jlc": {"proven": [{"ref": "J1", "reason": "x"}]}}}, td)
        check("... and so is one that does not say which part number was built", "which part number" in (why or ""), why)
        why = refused({"fab": {"jlc": {"proven": [{"ref": "J1", "lcsc": "C1", "reason": r} for r in "xy"]}}}, td)
        check("a duplicate proven entry is refused", "twice" in (why or ""), why)
        lines = [{"lcsc": "C1", "refs": ["J1", "J2"]}, {"lcsc": "", "refs": ["J3"]}]
        built = {"fab": {"jlc": {"proven": [{"ref": r, "lcsc": n} for r, n in
                                            (("J1", "C1"), ("J2", "C2"), ("J3", "C3"), ("J9", "C1"))]}}}
        why = a.wrong_evidence(built, lines)
        check("a built board says nothing of a part that has another number now", sorted(why) == ["J2", "J3"]
              and "is about C2, and the BOM has C1" in why["J2"] and "no number" in why["J3"], why)
        check("no corrections file yet is not an error",
              a.load_corrections({"fab": {"jlc": {"corrections_file": "nope.json"}}}, td) == {})
        (Path(td) / "slip.json").write_text('{"U4": {"rotation": 270}}')
        why = refused({"fab": {"jlc": {"corrections_file": "slip.json"}}}, td)
        check("a row of the file that says it in other words is refused", "U4" in (why or "") and "rotation" in why, why)


def turns_with_the_part() -> None:
    """The offset is in the footprint's own frame."""
    x, y, r = a.apply(10.0, 20.0, 0.0, a.Correction(rot=270, dx=1.0, dy=0.0))
    check("rot 0: offset along +x, rotation added", (round(x, 6), round(y, 6), r) == (11.0, 20.0, 270.0))
    x, y, r = a.apply(10.0, 20.0, 90.0, a.Correction(rot=270, dx=1.0, dy=0.0))
    check("rot 90: the same offset now points along +y, angles wrap",
          (round(x, 6), round(y, 6), r) == (10.0, 21.0, 0.0))
    got = [tuple(round(v, 6) for v in a.apply(10.0, 20.0, rot, a.Correction(dx=0.0, dy=1.0))) for rot in (0.0, 90.0, 180.0)]
    check("... and one across the part points along +y, then -x, then -y", got == [(10, 21, 0), (9, 20, 90), (10, 19, 180)], got)


def no_connects() -> None:
    """No-connect pads in the IPC-D-356 file."""
    def rec(net, ref, pin):
        return f"327{net:<14}   {ref:<6}-{pin:<4}       A01X+001000Y+001000X0100Y0100R000S2"
    text = "\n".join(["P  CODE 00", rec("unconnected-(U", "U2", "7"), rec("GND", "U2", "8"),
                      rec("unconnected-(U", "U2", "9"), rec("SDA", "U5", "3")]) + "\n"
    out, n = a.mark_no_connects(text, {("U2", "7"), ("U5", "3")})
    lines = out.splitlines()
    check("an NC pad on KiCad's unconnected-() net becomes N/C",
          n == 1 and lines[1][3:17].strip() == "N/C")
    check("columns after the net field do not move", lines[1][20:26].strip() == "U2"
          and lines[1][27:31].strip() == "7" and len(lines[1]) == len(text.splitlines()[1]))
    check("an unconnected pad the netlist does NOT list as NC is left alone",
          lines[3][3:17].strip().startswith("unconnected-"))
    check("an NC pad wired to a real net is left for the netlist gate to fail",
          lines[4][3:17].strip() == "SDA")

    # KiCad keeps the LAST 14 characters of a long name, upper-cased, and adds
    # #1 when two cut names collide (records from a real 120-pin plug).
    text = "\n".join([rec("PPLY_NET-PAD1)", "J1", "1"), rec("1P8-PAD94)#1", "J10", "94"),
                      rec("PPLY_NET-PAD1)", "J1", "11"), rec("LONG_SUPPLY_NE", "J1", "2")]) + "\n"
    out, n = a.mark_no_connects(text, {("J1", "1"), ("J10", "94"), ("J1", "11"), ("J1", "2")})
    lines = out.splitlines()
    check("a long unconnected-() name cut to its tail is still recognised",
          lines[0][3:17].strip() == "N/C" and lines[1][3:17].strip() == "N/C")
    check("the tail must name THIS pin: Pad1 is not pad 11, and a real net is not touched",
          n == 2 and lines[2][3:17].strip() == "PPLY_NET-PAD1)"
          and lines[3][3:17].strip() == "LONG_SUPPLY_NE")
    # A name longer than the field may stand in the head of the file, under a short one.
    head = ["P  NNAME1  unconnected-(U3-A_LONG_NAME-Pad4)", "P  NNAME2  A_SUPPLY_WITH_A_LONG_NAME", "P  NNAME3"]
    text = "\n".join([*head, rec("NNAME1", "U3", "4"), rec("NNAME2", "U3", "5"), rec("NNAME3", "U3", "6"),
                      "378" + rec("NNAME1", "U3", "4")[3:], "327NNAME1", "999"]) + "\n"
    out, n = a.mark_no_connects(text, {("U3", "4"), ("U3", "5"), ("U3", "6")})
    lines, was = out.splitlines(), text.splitlines()
    check("a long name is read from the head of the file, and only a pad's own record is changed",
          n == 1 and lines[3][3:17].strip() == "N/C" and lines[:3] + lines[4:] == was[:3] + was[4:], out)
    out, n = a.mark_no_connects("\n".join([rec("NNEC-PADSHLD1)", "HEADER", "SHLD"),
                                           rec("GND", "HEADER", "2")]) + "\n", {("HEADER12", "SHLD1")})
    check("a part or pin name longer than its field is found by what the file keeps", n == 1, out)


def lying() -> None:
    """The quarter turn and the origin that land the fab's footprint on ours."""
    # SOT-23, KiCad: pins 1,2 on the left (x<0), 3 on the right. JLC's `-BR`
    # footprint is the same part drawn turned 180 degrees.
    k = pads(("1", -1.0, 0.95, 0.8, 0.6), ("2", -1.0, -0.95, 0.8, 0.6), ("3", 1.0, 0.0, 0.8, 0.6))
    e = pads(("1", 1.0, -0.95, 0.8, 0.6), ("2", 1.0, 0.95, 0.8, 0.6), ("3", -1.0, 0.0, 0.8, 0.6))
    al = fp.align(k, e)
    check("a footprint drawn turned 180 needs +180", al["theta"] == 180 and al["err"] < 1e-6, str(al))
    # SO-8 drawn pin 1 bottom-left: a quarter turn, which rot180 could not express
    k = pads(*[(str(i + 1), -2.7, 1.905 - 1.27 * i, 1.5, 0.6) for i in range(4)],
             *[(str(i + 5), 2.7, -1.905 + 1.27 * i, 1.5, 0.6) for i in range(4)])
    e = [dict(p, x=p["y"], y=-p["x"], w=p["h"], h=p["w"]) for p in k]     # turned -90
    al = fp.align(k, e)
    check("a footprint drawn a quarter turn round needs +90/+270, not +180",
          al["theta"] == 90 and al["err"] < 1e-6, str(al))
    # same orientation, origin 0.76 mm along x
    e = [dict(p, x=p["x"] + 0.76) for p in k]
    al = fp.align(k, e)
    check("an origin offset is measured", al["theta"] == 0 and abs(al["origin"][0] + 0.76) < 1e-6, str(al))

    # the same part on the bottom, seen from the top: x negated. Unmirrored, no
    # turn fits; the old code returned the best bad fit as a correction.
    b = [dict(p, x=-p["x"] + 0.3) for p in k]
    flat, al = fp.align(b, k), fp.align(b, k, mirror=True)
    check("a bottom-side part fits the mirrored library footprint, and only that",
          al["err"] < 1e-6 and abs(al["origin"][0] - 0.3) < 1e-6 and flat["err"] > 1.0, f"{al} {flat}")

    # Seen from below, the angle is 180 - KiCad's + the turn needed on top.
    turned = [dict(p, x=p["y"], y=-p["x"], w=p["h"], h=p["w"]) for p in k]
    flipped = [dict(p, y=-p["y"]) for p in k]          # KiCad turns a part over about its x axis
    on_top = fp.align(k, turned)["theta"]
    check("the preview angle of a bottom part follows the exporters' rule at any angle",
          on_top == 90 and all(
              abs(ac.preview_angle_below(r, fp.align(flipped, turned, mirror=True)["theta"])
                  - (180 - r + on_top) % 360) < 1e-9 for r in (0, 30, 90, 180, 275)))

    # A slide switch: three pads and two pegs. The library's pads are longer on
    # one side, which moves their centres 0.3 mm; the pegs have not moved.
    sw = pads(("1", -2.5, 1.0, 0.7, 1.4), ("2", 0.5, 1.0, 0.7, 1.4), ("3", 2.5, 1.0, 0.7, 1.4))
    lib = [dict(p, y=p["y"] + 0.3, h=p["h"] + 0.6) for p in sw]
    pegs = [(-1.5, -0.5, 0.9), (1.5, -0.5, 0.9)]
    al = fp.align(sw, lib, pegs, pegs)
    check("locating holes decide the position over pads of another length",
          math.hypot(*al["origin"]) < 1e-9 and not al["loose"] and abs(al["hole_shift"] - 0.3) < 1e-9, str(al))
    check("without holes on both sides the pads decide, as before",
          abs(fp.align(sw, lib, pegs, [])["origin"][1] + 0.3) < 1e-9)
    check("pegs that cannot meet their holes are measured",
          ["0.40 mm" in said for said in fp.align(sw, lib, pegs, [(-1.9, -0.5, 0.9), (1.9, -0.5, 0.9)])["loose"]]
          == [True, True])
    # One peg says nothing about a shift by itself: the pads would follow it anywhere.
    al = fp.align(sw, sw, pegs[:1], [(-1.5, -1.3, 0.9)])
    check("one peg off its hole is a fault, and does not take the part off its pads",
          al["loose"] and al["hole_shift"] == 0 and al["origin"] == (0, 0), str(al))
    check("a peg thicker than the hole is a fault, and so is one without a hole",
          "0.60 mm" in fp.align(sw, sw, [(-1.5, -0.5, 0.6)], pegs[:1])["loose"][0]
          and "ours none" in fp.align(sw, sw, [], pegs[:1])["loose"][0])
    check("a peg may stand in a plated hole",
          not fp.align([*sw, dict(pads(("MP", -1.5, -0.5, 1.6, 1.6))[0], hole=(0.9, 0.9))], sw, [], pegs[:1])["loose"])

    # Two rows of pins alike from both ends, a thick peg at one and a thin one at the other.
    two = pads(*[(str(i + 1), i - 1.5, 1.0, 0.5, 0.9) for i in range(4)],
               *[(str(i + 5), i - 1.5, -1.0, 0.5, 0.9) for i in range(4)])
    ends = [(-2.5, 0.0, 1.2), (2.5, 0.0, 0.8)]
    other = [dict(p, x=-p["x"], y=-p["y"], num=str(9 - int(p["num"]))) for p in two]
    check("the sizes of the pegs tell two turns apart that the pads do not",
          sorted(fp.align(two, other, by_place=True)["at"]) == [0, 180]
          and list(fp.align(two, other, ends, ends, by_place=True)["at"]) == [0]
          and list(fp.align(two, other, ends, [(-x, y, d) for x, y, d in ends], by_place=True)["at"]) == [180])
    # A push button: two numbers, each on two pads, so the numbers fit both ways too.
    key = pads(("1", -3, 2, 1, 1), ("1", 3, 2, 1, 1), ("2", -3, -2, 1, 1), ("2", 3, -2, 1, 1))
    key_180 = [dict(p, x=-p["x"], y=-p["y"]) for p in key]
    al = fp.align(key, key_180, ends, [(-x, y, d) for x, y, d in ends])
    check("... and two that the numbers do not", al["by"] == "number" and list(al["at"]) == [180] and not al["loose"], str(al))

    # A part with one pin more than the land: every number of ours is there and in place.
    al = fp.align(sw, [*sw, *pads(("4", 4.5, 1.0, 0.7, 1.4))])
    check("a pin of the part that stands on bare board does not fit", al["missed"] == ["its 4 is on no pad of ours"], str(al))
    row = pads(*[(str(i + 1), 2.5 * i, 0.0, 1.7, 1.7) for i in range(3)])
    for p in row:
        p["hole"] = (1.0, 1.0)
    near = [dict(p, x=p["x"] * 0.8) for p in row]
    check("pins at 2.0 mm do not go in holes at 2.5, though the pads overlap",
          any("middle of our hole" in said for said in fp.align(row, near)["missed"]), str(fp.align(row, near)["missed"]))
    check("a hole that is clearly too thin for the fab's pin is named, a slightly thinner one is not",
          len(fp.pin_holes(row, [dict(p, hole=(1.3, 1.3)) for p in row])) == 3
          and not fp.pin_holes(row, [dict(p, hole=(1.15, 1.15)) for p in row])
          and "no hole" in fp.pin_holes(pads(("1", 0, 0, 1, 1)), [dict(row[0])])[0])
    side = pads(("1", -1.0, 0, 1.2, 1.7), ("2", 1.0, 0, 1.2, 1.7))
    away = fp.align(side, [dict(p, x=-p["x"], y=-p["y"]) for p in side], kbody=(-3, -1.5, 3, 6), ebody=(-3, -1.5, 3, 6))
    check("a side-entry part numbered from the other end fits and points the other way",
          away["fits"] and away["away"] and away["theta"] == 180, str(away))

    # Four long pads, nearly on the corners of a square, which a library drew the other way about.
    ours = pads(*[(str(i), x, y, 1.6, 0.5) for i, (x, y) in enumerate(((-1, 1.05), (1, 1.05), (-1, -1.05), (1, -1.05)))])
    theirs = [dict(p, num="", x=p["x"] * 1.05, y=p["y"] / 1.05) for p in ours]
    al = fp.align(ours, theirs)
    check("a turn that lays the pads across ours is not it, however near their middles are",
          al["fits"] and list(al["at"]) == [0, 180] and al["mean"] > 0.05, str(al))
    check("a pad of ours that is left without one of theirs does not fit by place",
          fp.align(row, row[::2], by_place=True)["missed"] == ["our 2 has none of its pads"])
    bodies = [(-1.1, -1, 1.3, 1), (-1.3, -1, 1.1, 1)]
    check("a body in the middle of its pads points nowhere, a little to one side or to the other",
          not fp.points_away(two, bodies[0], two, bodies[1], 0, (0, 0)) and fp.points_away(
              two, (-1.1, -1, 3.1, 1), two, (-3.1, -1, 1.1, 1), 0, (0, 0)))
    # A pad that is drawn: its size in the file is that of the anchor, 0.2 mm, and
    # its copper is 1.4 x 2.0 about a point 0.5 to the right.
    poly = " ".join(f"(xy {x} {y})" for x, y in ((-0.2, -1), (1.2, -1), (1.2, 1), (-0.2, 1)))
    part = part_of(parse_sexp(
        '(footprint "L:X" (layer "F.Cu") (at 0 0) (property "Reference" "L1") (pad "1" smd custom (at -2 0) (size 0.2 0.2) '
        f'(layers "F.Cu") (options (anchor circle)) (primitives (gr_poly (pts {poly}) (width 0) (fill yes)))) '
        '(pad "2" smd rect (at 1.5 0) (size 1.4 2.0) (layers "F.Cu")))'))
    coil = ac.board_pads(part)
    check("a pad drawn as a polygon is measured by its copper", [round(coil[0][k], 6) for k in "xywh"] == [-1.5, 0, 1.4, 2.0], coil)
    check("... so a part whose pads lie there fits, and one of twice the size does not",
          fp.align(coil, pads(("1", -1.5, 0, 1.4, 2), ("2", 1.5, 0, 1.4, 2)))["fits"]
          and not fp.align(coil, pads(("1", -3, 0, 2, 5), ("2", 3, 0, 2, 5)))["fits"])
    # A thermal pad of 3 x 3 mm: one at the fab's, 2 x 2 pieces of ours, with the cross between them on its middle.
    legs = pads(*[(str(i + 1), -2.4, 0.75 - 0.5 * i, 0.8, 0.3) for i in range(4)],
                *[(str(i + 5), 2.4, -0.75 + 0.5 * i, 0.8, 0.3) for i in range(4)])
    pieces = pads(*[("9", x, y, 1.3, 1.3) for x in (-0.8, 0.8) for y in (-0.8, 0.8)])
    al = fp.align([*legs, *pieces], [*legs, *pads(("9", 0, 0, 3.0, 3.0))])
    check("a thermal pad that we draw in pieces is where the fab's is", al["fits"] and al["theta"] == 0, al["missed"])
    al = fp.align([*legs, *pads(("9", 0, 2.6, 1.3, 1.3), ("9", 0, -2.6, 1.3, 1.3))], [*legs, *pads(("9", 0, 0, 3.0, 3.0))])
    check("... and is not when they lie beside it", al["missed"] == ["its 9 is on no pad of ours"], al["missed"])
    crossed = fp.renumbered(sw, [dict(p, num={"1": "2", "2": "1"}.get(p["num"], p["num"])) for p in sw])
    check("a finding knows its pad, to be named by", [f.pin for f in al["missed"]] == ["9"]
          and [(str(f), f.pin) for f in crossed] == [("its 2 is on our 1", "1"), ("its 1 is on our 2", "2")]
          and fp.align(sw, sw, [], pegs[:1])["loose"][0].pin == "", crossed)


def limits() -> None:
    """Both sides of every limit: what still fits, and what does not any more."""
    def loose(ours: tuple, theirs: tuple) -> bool:
        return bool(fp.loose_pegs([], [ours], [theirs]))
    check("a peg may stand a tenth off a hole of its size, and by half of what the hole has over",
          [loose((0, 0, 1.0), (off, 0, d)) for off, d in ((0.09, 1.0), (0.12, 1.0), (0.19, 0.8), (0.22, 0.8))]
          == [False, True, False, True])
    check("a hole may be thinner than the fab's by a fifth, and by a quarter of a millimetre at most",
          [loose((0, 0, ours), (0, 0, theirs)) for ours, theirs in ((0.8, 1.0), (0.79, 1.0), (2.75, 3.0), (2.74, 3.0))]
          == [False, True, False, True])
    slot = [dict(pads(("1", 0, 0, 1.5, 2.5))[0], hole=(0.6, 1.5))]
    check("a slot of ours takes a peg that is no thicker than the slot is wide",
          [bool(fp.loose_pegs(slot, [], [(0, 0, d)])) for d in (0.6, 1.0)] == [False, True])
    pin = pads(("1", 0, 0, 1.8, 1.8), ("2", 5, 0, 1.8, 1.8))

    def bored(off: float, ours: float, theirs: float, long: float = 0) -> list:
        return fp.misfits([dict(p, hole=(ours, max(long, ours))) for p in pin],
                          [dict(p, x=p["x"] + off, hole=(theirs, theirs)) for p in pin])[1]
    check("a pin may stand 0.15 mm off the middle of its hole, and by half of what the hole has over",
          [len(bored(*row)) for row in ((0.14, 1.0, 1.0), (0.16, 1.0, 1.0), (0.24, 1.2, 1.0), (0.26, 1.2, 1.0), (0.16, 0.9, 1.0))]
          == [0, 2, 0, 2, 2])
    check("... a slot has room one way only, and which way is not known", len(bored(0.16, 1.0, 1.0, 2.0)) == 2)
    sizes = [(0.8, 1.0), (0.79, 1.0), (1.75, 2.0), (1.74, 2.0)]
    check("a pin's hole is held to the same fifth and quarter of a millimetre as a peg's",
          [len(fp.pin_holes([dict(pin[0], hole=(k, k))], [dict(pin[0], hole=(e, e))])) for k, e in sizes] == [0, 1, 0, 1])
    check("... and the length of a slot to the fifth",
          [fp.pin_holes([dict(pin[0], hole=(1.0, k))], [dict(pin[0], hole=(1.0, 2.0))]) for k in (1.6, 1.59)]
          == [[], ["pad 1 has a hole of 1.00 x 1.59 mm, JLC's one of 1.00 x 2.00 mm"]])
    land = pads(("1", 0, 0, 1.0, 1.0))
    check("half of the fab's copper is enough and two and a half times is not too much",
          [len(fp.land_sizes(pads(("1", 0, 0, w, 1.0)), land)) for w in (0.51, 0.49, 2.49, 2.51)] == [0, 1, 0, 1])

    def on(x: float, w: float = 1.0, y: float = 0.0) -> bool:
        return not any(fp.misfits(pads(("1", x, y, w, w)), land))
    check("two thirds of a pad on ours is enough", on(0.34) and not on(0.36))
    check("... and its middle has to be on ours, though ours is all under it", on(0.15, 0.4) and not on(0.25, 0.4)
          and on(0.0, 0.4, 0.15) and not on(0.0, 0.4, 0.25))
    check("one that a pad of no size stands for is on it", fp.misfits(land, [dict(land[0], w=0.0)]) == ([], []))
    small = pads(("1", 0.45, 0, 0.2, 0.2), ("1", 1, 0, 3, 3))
    check("of several pads of ours with its number the one that it is on counts, not the nearest",
          fp.misfits(small, pads(("1", 0, 0, 1, 1), ("1", 1, 0, 3, 3))) == ([], []))
    row = pads(("1", 0, 0, 1, 1), ("2", 2, 0, 1, 1))
    check("a pad is on another one of ours when it is on that as it has to be on its own, else it misses its own",
          [fp.misfits(row, [dict(row[0], x=x), row[1]]) for x in (1.8, 1.4)]
          == [(["its 1 is on our 2"], []), ([], ["pad 1 is 1.40 mm from ours, 0 % on it"])])
    heat, pieces = pads(("9", 0, 0, 4, 4)), pads(*(("9", x, y, 1.5, 1.5) for x in (-1, 1) for y in (-1, 1)))
    check("a thermal pad may be drawn in pieces, by us or by the fab, with numbers and without",
          all(not any(fp.misfits(a, b)) and fp.align(a, b, by_place=True)["fits"] for a, b in ((heat, pieces), (pieces, heat))))
    check("a pad of the fab's without a number has to lie on one of ours too",
          [fp.misfits(land, [land[0], *pads(("", x, 0, 0.5, 0.5))])[1] for x in (0.2, 3)]
          == [[], ["its pad without a number is on no pad of ours"]])
    check("pads in another order are named by both numbers", fp.renumbered(
        pads(("1", 0, 0, 1, 1), ("", 3, 0, 1, 1)), pads(("2", 0, 0, 1, 1), ("1", 3, 0, 1, 1), ("", 0, 0, 1, 1)))
          == ["its 2 is on our 1", "its 1 is on our pad without a number"])
    square = pads(("1", -1, 0, 1, 1), ("2", 1, 0, 1, 1))

    def away(ours: float, theirs: float) -> bool:
        return fp.points_away(square, (-1, ours - 1, 1, ours + 1), square, (-1, theirs - 1, 1, theirs + 1), 0, (0, 0))
    check("a body half a millimetre beside its pads points somewhere", away(0.55, -0.55) and not away(0.45, -0.55)
          and not away(0.55, -0.45) and not away(0.55, 0.55))

    def beside(land: list[dict], way: float) -> tuple:
        """The box of a body whose middle is 3 mm from that of its pads."""
        x, y = (m + 3 * f(math.radians(way)) for m, f in zip(fp._middle(land), (math.cos, math.sin)))
        return x - 1, y - 2, x + 1, y + 2
    ours, theirs = ([dict(p, x=p["x"] + x, y=p["y"] + y) for p in square] for x, y in ((5, -2), (-4, 1)))
    odd = []
    for way, its, th, below in itertools.product(range(0, 360, 30), range(0, 360, 30), (0, 90, 180, 270), (False, True)):
        seen = (180 - its if below else its) + th
        placed = fp.turned([dict(p, x=-p["x"]) if below else p for p in theirs], th, 2, 3)
        if fp.points_away(ours, beside(ours, way), placed, beside(theirs, its), th, (2, 3), below) != (
                abs((way - seen + 180) % 360 - 180) > 135):
            odd.append((way, its, th, below))
    check("... and away from ours when the two are more than 135 degrees apart, turned and seen from below too", not odd, odd[:5])
    check("... one that is not drawn points nowhere", not fp.points_away(square, None, square, (0, 0, 1, 5), 0, (0, 0))
          and not fp.points_away(square, (0, 0, 1, 5), square, None, 0, (0, 0)))
    bodies = {("QFN_3.0x3.0mm", "QFN_L3.2-W3.2"): False, ("QFN_3.0x3.0mm", "QFN_L3.5-W3.5"): True,
              ("LED_1.6x0.8mm", "LED_L1.8-W1.0"): False, ("LED_1.6x0.8mm", "LED_L1.9-W0.8"): True,
              ("L_10.0x10.0mm", "IND_L11.3-W10.0"): False, ("L_10.0x10.0mm", "IND_L11.5-W10.0"): True}
    check("two drawings of one body differ by a quarter of a millimetre, or by an eighth when it is large",
          {p: bool(fp.another_size(*p)) for p in bodies} == bodies, {p: fp.another_size(*p) for p in bodies})
    check("... and the message has both", fp.another_size("LED_1.6x0.8mm", "LED_L2.0-W1.2")
          == "a part of 2 x 1.2 mm, ours for 1.6 x 0.8 mm")
    check("a name that says no size is not another size", not any(fp.another_size(*p) for p in (
        ("Coil", "R0603"), ("R_0603_1608Metric", "RES-X"), ("SOT-23", "SOT-23_L2.9-W1.3"), ("QFN_3x3mm", "QFN-16"))))

    # The holes say where the part lies only when there are as many of them on both sides.
    pegs = [(-1.0, -1.0, 0.8), (1.0, -1.0, 0.8), (3.0, -1.0, 0.8)]
    moved = [dict(p, y=p["y"] + 0.1) for p in square]
    check("holes in another order are the same holes, and one more is another part",
          math.hypot(*fp.align(square, moved, pegs, pegs[::-1])["origin"]) < 1e-9
          and abs(fp.align(square, moved, pegs[:2], pegs)["origin"][1] + 0.1) < 1e-9)
    # Its pads are drawn a tenth to one side, its pegs are where the part has them.
    al = fp.align(square, [dict(p, x=p["x"] + 3.1, y=p["y"] + 7.1) for p in square], pegs,
                  [(x + 3, y + 7, d) for x, y, d in pegs])
    check("... and wherever the library has its origin, the pegs say where the part lies", math.dist(al["origin"], (-3, -7)) < 1e-9
          and not al["loose"] and abs(al["hole_shift"] - math.hypot(0.1, 0.1)) < 1e-9, al)
    shell = pads(("S", -3, 2, 1, 1), ("S", 3, 2, 1, 1))
    check("numbers that are there once say where the part lies, not those that several pads share",
          math.hypot(*fp.align([*square, *shell], [*square, *(dict(p, y=2.3) for p in shell)])["origin"]) < 1e-9)
    leads = [(str(i + 1), 2 * i - 3, -2, 0.3, 1) for i in range(4)]
    ours, theirs = pads(*leads, ("5", 0, 1, 4, 3)), pads(*leads, ("5", 0.95, 1, 2, 3))
    al = fp.align(ours, theirs)
    check("a thermal pad that the library draws off the middle does not take the leads off ours",
          al["fits"] and math.hypot(*al["origin"]) < 1e-9 and al["by"] == "number" and al["hole_shift"] == 0.0
          and abs(al["mean"] - (4 * 0.19 + 0.76) / 5) < 1e-9 and abs(al["err"] - 0.95) < 1e-9, al)
    twins = [dict(p, num="1") for p in square]
    check("... where there are none, those that as many pads share on both sides", fp.align(twins, twins)["by"] == "number")
    four = pads(*((str(i), *at, 0.5, 0.5) for i, at in enumerate(((-1, 1), (1, 1), (1, -1), (-1, -1)), 1)))
    skew = [[dict(p, x=p["x"] + off * (p["num"] == "1")) for p in four] for off in (0.018, 0.022)]
    check("two turns fit as well when their pads are off by the same to a hundredth of a millimetre",
          [sorted(fp.align(s, s, by_place=True)["at"]) for s in skew] == [[0, 90, 180, 270], [0]])
    check("the middle of pads is that of the box round them", fp._middle(pads(("1", -1, 0, 1, 1), ("2", 1, 0, 2, 3))) == (0.25, 0.0)
          and fp._middle(pads(("1", 0, -1, 1, 1), ("2", 0, 1, 3, 2))) == (0.0, 0.25))
    up = [dict(p, num="", x=p["x"] + 3, y=p["y"] + 7) for p in square]
    al = fp.align([dict(p, num="") for p in square], up)
    check("pads without numbers are laid middle on middle", al["by"] == "place" and al["mean"] < 1e-9
          and math.dist(al["origin"], (-3, -7)) < 1e-9, al)
    check("... and the body is where the pads are", list(fp.align(square, up, by_place=True, kbody=(-1, -1, 1, 5),
                                                                  ebody=(2, 2, 4, 8))["at"]) == [180])
    check("a pad of ours without a number needs none of theirs", fp.align(
        [*square, *pads(("", 0, 0, 0.3, 0.3))], square, by_place=True)["fits"])
    wide = [dict(p, x=p["x"] * 1.1) for p in square]
    check("how far off the pads are is the mean of all of them", abs(fp.align(square, wide)["mean"] - 0.1) < 1e-9)
    three = [*square, *pads(("3", 0, 4, 1, 1))]
    al = fp.align(three, [dict(p, y=p["y"] + 0.3 * (p["num"] == "3")) for p in three])
    check("... and the most is that of the worst", abs(al["err"] - 0.2) < 1e-9 and abs(al["mean"] - 0.4 / 3) < 1e-9, al)
    check("a pad of no size says nothing about sizes", fp.land_sizes(land, [dict(land[0], w=0.0)]) == [])
    check("a hole that is somewhere else is not the peg's", "ours none" in fp.loose_pegs([], [(3, 0, 1.0)], [(0, 0, 1.0)])[0])
    check("a pad of ours that has no number is called that",
          fp.misfits(pads(("", 0, 0, 1, 1), ("2", 9, 0, 1, 1)), pads(("2", 0, 0, 1, 1)))[0] == ["its 2 is on our pad without a number"])


def written() -> None:
    """What goes in the corrections file."""
    need = {r: {"rot": 180, "dx": 0.0, "dy": 0.0} for r in ("T1", "B1", "P1", "H1")}
    have = {"P1": a.Correction(source="proven"), "H1": a.Correction(source="correction")}
    check("the corrections file never gets a bottom-side, proven or hand-corrected part",
          list(ac.rows_to_write(need, have, {"B1"})) == ["T1"])
    corr = {"T1": a.Correction(rot=90, source="file"), "B1": a.Correction(rot=90, source="file"),
            "B2": a.Correction(rot=90, source="correction"), "B3": a.Correction(source="proven")}
    check("a bottom-side row already in the file is dropped by its readers; a person's entry stays",
          a.drop_measured_for_back(corr, {"B1", "B2", "B3"}) == ["B1"] and sorted(corr) == ["B2", "B3", "T1"])


def names() -> None:
    """Pin names, polarity and pad numbers."""
    check("pin names: token match", fp.names_agree("GPIO12/USB_D-", "GPIO12") is True)
    check("pin names: synonyms (GND/VSS)", fp.names_agree("GND", "VSS") is True)
    check("pin names: a bare number says nothing", fp.names_agree("VIN", "2") is None)
    check("pin names: a real disagreement", fp.names_agree("SDA", "SCL") is False)
    check("polarity: K/C/- are the cathode", {fp.polarity(x) for x in ("K", "C", "-")} == {"K"}
          and fp.polarity("A") == "A" and fp.polarity("1") is None)
    check("USB-C joined pads count as both numbers",
          fp.library_numbers([{"num": n} for n in ("A1B12", "7", "", "MP1_A2")]) == {"A1", "B12", "A1B12", "7", "MP1_A2"})
    same = [("IN+", "INP"), ("IN+", "IN1+"), ("D-", "USB_DM"), ("GPIO4", "IO4"), ("V-", "VEE"), ("VCC", "VDD"),
            ("PC13", "PC13-TAMPER"), ("SW", "PH/SW"), ("K", "CATHODE"), ("1IN+", "INA+"), ("EN", "EN/UVLO"),
            ("TD+", "TDP"), ("LX2-", "LX2N"), ("VREF-", "VREFM"), ("IN-A", "INA-"), ("IN-1", "1IN-"), ("EN", "ENABLE"),
            ("IN1", "IN1+"), ("VCCA", "VCC+"), ("D", "D+"), ("+", "OUT+"), ("K", "COM-"), ("A", "COM+"),
            ("+", "P"), ("-", "N"), ("RK", "R-"), ("GA", "G+"), ("BOOT", "BOOT0"), ("PA13", "PA13TAMPER"),
            ("3V3", "VDD3V3"), ("BOOT", "1BOOT"), ("G", "GATE"), ("S", "SOURCE"), ("D", "DRAIN"), ("EN", "CE"), ("SW", "LX"),
            ("BOOT", "BST"), ("FB", "VSENSE"), ("PG", "PGOOD"), ("IN", "VIN"), ("VO", "VOUT"), ("RESET#", "NRST"),
            ("INT", "ALERT"), ("LRCK", "WS"), ("OSC1", "XIN"), ("TXD0", "U0TXD"), ("1Y", "Y"), ("1A", "A1"), ("SHIELD", "GND"),
            ("1A", "A"), ("C", "1C"), ("SER", "DS"), ("SHCP", "SRCLK"), ("STCP", "RCLK"), ("SRCLR", "MR"), ("L", "SW"), ("BYP", "BP"),
            ("FLT", "FAULT"), ("WC", "WP"), ("INPUT", "VIN"), ("OUTPUT", "VO"), ("S", "STB"), ("XTAL_P", "XIN"), ("DATA", "DQ"),
            ("QH'", "Q7S"), ("A->B", "DIR")]
    other = [("IN+", "IN-"), ("GPIO1", "GPIO10"), ("OUT1", "OUT2"), ("1IN+", "2IN+"), ("AGND", "VIN"),
             ("G1", "S1"), ("D+", "D-"), ("VS", "VSS"), ("A", "K"), ("SCK", "SDI"),
             ("TD+", "TDN"), ("RD-", "RDP"), ("LX1+", "LX1N"), ("VREF+", "VREFN"), ("IN-A", "INA+"), ("D", "VDD"), ("E", "EN"),
             ("SW", "SWGND"), ("COMP", "IN+"), ("VIN1", "IN2"), ("TD+", "TDP-"), ("+", "N"), ("+", "SDA"),
             ("TD+", "RD+"), ("RK", "R+"), ("RK", "RA"), ("PA13", "PA130"), ("3V3", "13V3"), ("STBY", "OUT"), ("SRCLK", "SER"),
             ("QH", "Q7S"), ("QG'", "Q7S"),
             ("RO", "DI"), ("GPIO1", "GPIO11"), ("EN1", "EN2"), ("G", "GND"), ("S", "SW"), ("PG", "PGND"), ("FB", "COMP"),
             ("MOSI", "MISO"), ("DIN", "DOUT"), ("CS", "CLK")]
    check("pin names that are one pin in two libraries agree",
          all(fp.names_agree(x, y) and fp.names_agree(y, x) for x, y in same),
          str([w for w in same if not fp.names_agree(*w)]))
    check("... and names that differ by a sign, a number or a letter do not",
          not any(fp.names_agree(x, y) or fp.names_agree(y, x) for x, y in other),
          str([w for w in other if fp.names_agree(*w)]))

    def odd(ours: str, theirs: str, nets: str = "") -> tuple[list[str], str]:
        """What wrong_names says of pins 1, 2, 3..., and which of them it compared."""
        said, seen = fp.wrong_names(*({str(i): n for i, n in enumerate(names.split(), 1) if n != "."}
                                      for names in (ours, theirs, nets)))
        check(f"... a fault is about a pin that was compared: {ours}", {f.pin for f in said} <= set(seen), (said, seen))
        return list(said), " ".join(seen)
    check("two pins changed over are both named, with where the name went", odd("OUT FB VIN", "OUT VIN FB") == (
        ["2: ours 'FB', JLC 'VIN', with 'FB' on 3", "3: ours 'VIN', JLC 'FB', with 'VIN' on 2"], "1 2 3"), odd("OUT FB VIN", "OUT VIN FB"))
    check("... also two whose names would pass for each other", fp.names_agree("FB", "VFB") and
          len(odd("FB VFB", "VFB FB")[0]) == len(odd("VCC VDD", "VDD VCC")[0]) == 2)
    check("... and one whose name the fab has on another pin, in its own spelling or where we have none",
          [odd(*w)[0] for w in (("IN+ X", "IN INP"), ("FB", "VFB FB"))]
          == [["1: ours 'IN+', JLC 'IN', with 'INP' on 2", "2: ours 'X', JLC 'INP'"], ["1: ours 'FB', JLC 'VFB', with 'FB' on 2"]],
          odd("IN+ X", "IN INP"))
    check("names that are alike are no fault where nothing says that they changed places",
          [odd(*w) for w in (("FB OUT", "VFB VOUT"), ("GND . GND", "VSS . GND"))] == [([], "1 2"), ([], "1 3")])
    # A letter with a number may be what a pin does, or only where it is.
    check("two pins that a letter and a number name have changed places when each has the other's name",
          [len(odd(*w)[0]) for w in (("A0 A1 SDA", "A1 A0 SDA"), ("Y1 A1 B1", "A1 B1 Y1"), ("A1 K1 K2 A2", "K1 A1 A2 K2"))] == [2, 3, 4],
          odd("A0 A1 SDA", "A1 A0 SDA"))
    check("... are compared when they have the same", odd("A0 A1 SDA", "A0 A1 SDA") == ([], "1 2 3"))
    check("... and say nothing when the fab has no such name, or when it is that of the ball",
          odd("A0 VIN", "B3 VIN") == ([], "2") and fp.wrong_names({"A1": "A2", "A2": "OUT"}, {"A1": "A1", "A2": "A2"}) == ([], []),
          odd("A0 VIN", "B3 VIN"))
    check("the output on a pin that the fab's part has nothing on has changed places with it",
          odd("IN GND NC OUT", "IN GND OUT NC") == (["4: ours 'OUT', JLC 'NC', with 'OUT' on 3"], "1 2 4"), odd("IN GND NC OUT", "IN GND OUT NC"))
    check("... also one that has another word there", odd("IN GND NC VO", "IN GND OUT N.C.")[0] == ["4: ours 'VO', JLC 'N.C.', with 'OUT' on 3"])
    check("a pin that we use is wrong where the fab has none, and one that we leave open or only ground is not",
          [bool(odd("VIN BYP", "VIN NC", nets)[0]) for nets in ("VIN FILTER", "VIN NC", "")] == [True, False, False]
          and odd("VIN AGND", "VIN NC", "VIN GND")[0] == [])
    check("two pads that our board joins may have each other's names", [
        len(odd("GND EP", "VSS GND", nets)[0]) for nets in ("GND GND", "GND HEAT")] == [0, 1], odd("GND EP", "VSS GND", "GND GND"))
    # One library counts from 0 and the other from 1: a bus, a bank with its figure in front, and in the middle.
    rows = [("OE D0 D1 D2 D3 GND Q3 Q2 Q1 Q0", "OE D1 D2 D3 D4 GND Q4 Q3 Q2 Q1"), ("D0 D1 D2 D3 VCC", "1D 2D 3D 4D VCC"),
            ("1D 2D 3D 4D VCC", "D0 D1 D2 D3 VCC"), ("1A0 1A1 1A2 GND", "1A1 1A2 1A3 GND"), ("CH0 CH1 GND", "CH1 CH2 GND"),
            ("~{Y0} ~{Y1} ~{Y2} GND", "Y1# Y2# Y3# GND")]
    check("a row of pins that the fab counts from 1 and we from 0, or the other way round, is the same row",
          [odd(*w)[0] for w in rows] == [[]] * len(rows), [w for w in rows if odd(*w)[0]])
    check("... in which two that have changed places are found all the same, by the names that they have",
          odd("D0 D2 D1 D3 VCC", "1D 2D 3D 4D VCC")[0] == ["2: ours 'D2', JLC '2D', with '3D' on 3", "3: ours 'D1', JLC '3D', with '2D' on 2"],
          odd("D0 D2 D1 D3 VCC", "1D 2D 3D 4D VCC"))
    check("... and one that is a pin further on is another row, when both count from 0 or both from 1",
          [len(odd(*w)[0]) for w in (("CH0 CH1 CH2 GND", "GND CH0 CH1 CH2"), ("D1 D2 D3 GND", "D2 D3 D4 GND"))] == [4, 3],
          [odd(*w) for w in (("CH0 CH1 CH2 GND", "GND CH0 CH1 CH2"), ("D1 D2 D3 GND", "D2 D3 D4 GND"))])

    def moved(ours: str, theirs: str) -> set[bool]:
        """Is there one among the faults that says more than how a row is counted?"""
        return {f.moved for f in fp.wrong_names(*({str(i): n for i, n in enumerate(names.split())} for names in (ours, theirs)))[0]}
    bank, back = "1A0 1A1 1A2 1A3 1Y3 1Y2 1Y1 1Y0", "1A3 1A2 1A1 1A0 1Y0 1Y1 1Y2 1Y3"
    counted = [("A0 A1 A2 A3 B3 B2 B1 B0 GND", "A3 A2 A1 A0 B0 B1 B2 B3 GND"),
               (f"{bank} 2A0 2A1 2A2 2A3 2Y3 2Y2 2Y1 2Y0", f"{bank} 2A4 2A3 2A2 2A1 2Y1 2Y2 2Y3 2Y4")]
    check("a row of four that the fab counts from the other end, and the one that goes with it, have not changed places",
          [moved(*w) for w in counted] == [{False}] * 2, [moved(*w) for w in counted])
    swapped = [("A0 A1 A2 GND", "A1 A0 A2 GND"), ("I1 I2 I3 I4 GND", "I2 I1 I3 I4 GND"), ("Y0 Y1 Y2 X2 X1 X0", "Y2 Y1 Y0 X0 X1 X2"),
               ("OUT1 GND OUT2", "OUT2 GND OUT1"), ("G1 S1 G2 S2 G3", "G2 S2 G1 S1 G3"), ("PA0 PA1 PA2 PA3 PB0 PB1 PB2 PB3",
               "PA3 PA2 PA1 PA0 PB3 PB2 PB1 PB0"), ("Y0 Y1 Y2 Y3 X3 X2 X1 X0", "Y3 Y2 Y1 1Y X0 X1 X2 X3")]
    check("... and two pins of a row, a row of three, a pair, two transistors and the ports of a chip have",
          [True in moved(*w) for w in swapped] == [True] * len(swapped), [w for w in swapped if True not in moved(*w)])
    alone = [("Q0 Q1 Q2 Q3 SER CLK", "Q3 Q2 Q1 Q0 SER CLK"), ("I1 I2 I3 I4 O4 O3 O2 O1", "I4 I3 I2 I1 O4 O3 O2 O1"),
             (f"{bank} 2A0 2A1 2A2 2A3 2Y3 2Y2 2Y1 2Y0", f"{back} 2A0 2A1 2A2 2A3 2Y0 2Y1 2Y2 2Y3")]
    check("... and so have the inputs whose outputs are where they were, and a row that is alone",
          [True in moved(*w) for w in alone] == [True] * len(alone), [w for w in alone if True not in moved(*w)])
    ports = [("PA1 PA2 PA3 PA4 GND", "PA0 PA1 PA2 PA3 GND"), ("IO1 IO2 IO3 SDA", "IO0 IO1 IO2 SDA"), ("GPIO0 GPIO1 GND", "GPIO1 GPIO2 GND"),
             ("RB0 RB1 RB2 GND", "RB1 RB2 RB3 GND"), ("P1 P2 P3 GND", "P0 P1 P2 GND"), ("PIO0_1 PIO0_2 GND", "PIO0_0 PIO0_1 GND"),
             ("PTA1 PTA2 GND", "PTA0 PTA1 GND"), ("AN1 AN2 VREF", "AN0 AN1 VREF"), ("ADC1 ADC2 GND", "ADC0 ADC1 GND")]
    check("the ports of a chip have the numbers that its maker gave them: PA1 is never PA0",
          [len(odd(*w)[0]) for w in ports] == [4, 3, 2, 3, 2, 2, 2, 2, 2], [(w, odd(*w)[0]) for w in ports])
    arrays = [("IO1 GND IO2 IO3 VBUS IO4", "IO0 GND IO1 IO2 VBUS IO3"), ("I/O1 VN I/O2 NC VP", "IO0 VN IO1 NC VP"),
              ("IO1 IO2 IO3 IO4 GND PAD", "IO0 IO1 IO2 IO3 GND EPAD"), ("IO1 IO2 IO3 GND SHIELD", "IO0 IO1 IO2 GND SHIELD")]
    check("... and the lines of an array of diodes are all alike, whichever number they begin with",
          [odd(*w)[0] for w in arrays] == [[]] * len(arrays), [odd(*w)[0] for w in arrays])

    def crystal(ours: str, theirs: str) -> list[str]:
        return fp.wrong_names(*(dict(zip("1234", names.split())) for names in (ours, theirs)), crystal=True)[0]
    ends = [("X1 GND X2 GND", "X2 GND X1 GND"), ("XIN GND XOUT GND", "OSC2 GND OSC1 GND"), ("OSC_IN CASE OSC_OUT CASE", "X2 CASE X1 CASE")]
    check("a crystal goes on either way round, whatever its ends are called", not any(crystal(*w) for w in ends))
    check("... and not with an end on its case, which is said in the names that the two sides have",
          crystal("X1 GND X2 GND", "GND OSC1 GND OSC2")[:1] == ["1: ours 'X1', JLC 'GND', with 'OSC1' on 2"], crystal("X1 GND X2 GND", "GND OSC1 GND OSC2"))
    check("... a crystal, and not an oscillator", [bool(fp.CRYSTAL.search(t)) for t in (
        "Crystals", "Quartz Crystal", "Crystal Oscillators", "Oscillators", "Resistors")] == [True, True, False, False, False])
    unsure = [("EN", "SHDN"), ("~{SHDN}", "EN"), ("ENABLE", "STBY"), ("ILIM", "ISET"), ("EN/UVLO", "SHDN/UVLO")]
    check("two words that may be one pin the other way up say nothing of each other", [fp.names_agree(*w) for w in unsure[:4]] == [None] * 4
          and fp.names_agree(*unsure[4]) is True and odd("IN GND SHDN OUT", "IN GND EN OUT") == ([], "1 2 4")
          and fp.names_agree("SHDN", "OUT") is False, [fp.names_agree(*w) for w in unsure])

    def idle(ours: str, theirs: str, nets: str) -> list[str]:
        return fp.left_open(*(dict(zip("123456", names.split())) for names in (ours, theirs, nets)))
    check("a pin that is NC here and left open, and does something at the fab, is one to look at",
          idle("IN GND EN NC OUT", "IN GND EN FB OUT", "VIN GND EN NC OUT") == ["4: FB"])
    check("... and not one that is on a net, has a name here, or does nothing there either",
          [idle(*w) for w in (("NC", "FB", "GND"), ("FB", "FB", "NC"), ("NC NC NC NC", "N.C. DNC RSVD 4", "NC NC NC NC"))] == [[]] * 3)
    check("a name that nobody can read says nothing", all(fp.say_nothing([n]) for n in ("", "~", "7", "PIN7", "Pin 7", "NC", "N/C", "NC_2", "EP"))
          and not any(fp.say_nothing(["", n]) for n in ("A", "K1", "A0", "NCS", "EN")))
    check("a transistor's one letter is a name, beside another one", fp.names_agree("G1", "S1") is False
          and fp.names_agree("G1", "G1") is True and fp.names_agree("G1", "VIN") is fp.names_agree("VIN", "G1") is None)
    kinds = ["Schottky Barrier Diodes (SBD)", "Light Emitting Diodes (LED)", "Tantalum Capacitors", "Supercapacitors",
             "Aluminum Electrolytic Capacitors - SMD", "Polymer Aluminum Capacitors", "ESD Protection Devices", "Bridge Rectifiers",
             "Buzzers", "Batteries", "Phototransistors", "Ambient Light Sensors", "Infrared (IR) LEDs", "Niobium Oxide Capacitors",
             "Chip Resistor - Surface Mount", "Polymeric PTC Resettable Fuses", "Multilayer Ceramic Capacitors MLCC - SMD/SMT",
             "Wireless Charging Coils", "Photoresistors", "Ferrite Beads", "Crystals", "Gas Discharge Tube Arresters (GDT)", "Tactile Switches"]
    check("the kinds of part that work one way round only", [k for k in kinds if fp.POLARISED.search(k)] == kinds[:14],
          [k for k in kinds if fp.POLARISED.search(k)])
    check("... and those that go on either way", [k for k in kinds[14:] if not fp.NO_ENDS.search(k)] == [] and not any(
        rule.search(k) for k in ("Speakers", "Antennas", "Thyristor Surge Suppressors (TSS)", "") for rule in (fp.POLARISED, fp.NO_ENDS)),
        [k for k in kinds if fp.NO_ENDS.search(k)])
    check("the ends of a bridge or a buzzer by the words that their makers have for them", [fp.polarity(n) for n in (
        "V+", "V-", "POS", "NEG", "positive", "Negative", "VCC", "OUT+")] == ["A", "K"] * 3 + [None] * 2)
    check("the two ends of a part, from one name or from two, and not of a part with other names",
          fp.ends({"1": "K", "2": "A"}) == {"1": "K", "2": "A"} and fp.ends({"1": "+", "2": ""}) == {"1": "A", "2": "K"}
          and fp.ends({"1": "+", "2": "V-", "3": "-", "4": "OUT"}) is None and fp.ends({"1": "1", "2": "2"}) is None
          and fp.ends({"1": "A", "2": "GATE"}) is None and fp.ends({"1": "K", "2": "", "3": ""}) is None)
    beside = [("AC", "AC"), ("AC1", "AC2"), ("~", "~"), ("EPAD",), ("TP",), ("Thermal Pad",), ("TAB",), ("NC",)]
    check("... also with the inputs of a bridge or a thermal pad beside them",
          [fp.ends({"1": "K", "2": "A", **{str(i): n for i, n in enumerate(more, 3)}}) for more in beside]
          == [{"1": "K", "2": "A"}] * len(beside))
    square = pads(("1", -1, 1, 1, 1), ("2", 1, 1, 1, 1), ("3", 1, -1, 1, 1), ("4", -1, -1, 1, 1))
    ours, theirs = {"1": "+", "2": "", "3": "-", "4": ""}, {"1": "AC", "2": "+", "3": "AC", "4": "-"}
    k, e = fp.by_ends(square, fp.ends(ours), ours, square, fp.ends(theirs), theirs)
    check("the two inputs of a bridge have one name, for either may be the first",
          [q["num"] for q in k] == ["A", "AC", "K", "AC"] and [q["num"] for q in e] == ["AC", "A", "AC", "K"], (k, e))
    k, e = fp.by_ends(square, fp.ends(theirs), theirs, square, fp.ends(ours), ours)
    check("... whichever library says that they are", [[q["num"] for q in s] for s in (k, e)]
          == [["AC", "A", "AC", "K"], ["A", "AC", "K", "AC"]], (k, e))
    check("a pad more than ours keeps its number too, when nobody calls it an input", [q["num"] for q in fp.by_ends(
        square[:2], {"1": "A", "2": "K"}, {}, square[:3], {"1": "A", "2": "K"}, {"3": "NC"})[1]] == ["A", "K", "3"])
    check("... and two pads that nobody calls inputs keep their numbers",
          [q["num"] for q in fp.by_ends(square, fp.ends(ours), ours, square, fp.ends(ours), ours)[1]] == ["A", "2", "K", "4"]
          and [q["num"] for q in fp.by_ends(square, {"1": "A", "3": "K"}, {"2": "AC", "4": "TP"}, square, {}, {})[0]]
          == ["A", "2", "K", "4"])


def values() -> None:
    """What the fab's two services say a number is. How a BOM's line is read and
    held to it has tests of its own: test_values.py."""
    def sold(tag: str = "", value: str = "", about: str = "", **says: str) -> tuple:
        s = fp.sold_as({"tags": tag, "value": value, "about": about, "part": "LIB"},
                       {"type": tag, "part": "P1", "says": {k.replace("_", " "): v for k, v in says.items()}} if says else None)
        return s.unit, round(s.value, 15), s.volts, s.filed
    check("the parts service's word for the value of a part comes first, in its unit",
          sold("Chip Resistor - Surface Mount", "10R", Resistance="4.7kΩ", Voltage_Rating="75V") == ("ohm", 4700.0, 75.0, True)
          and sold("Power Inductors", Inductance="10uH", DC_Resistance="45mΩ") == ("H", 1e-05, 0.0, True)
          and sold("Multilayer Ceramic Capacitors", Capacitance="100nF", Voltage_Rating="16V") == ("F", 1e-07, 16.0, True))
    bead = {"Impedance @ Frequency": "600Ω@100MHz", "DC Resistance": "200mΩ"}
    s = fp.sold_as(None, {"type": "Ferrite Beads", "part": "B", "says": bead})
    check("a bead is its ohms, not the frequency they were measured at, nor its inductance", (s.unit, s.value) == ("ohm", 600.0)
          and fp.sold_as(None, {"type": "Ferrite Beads", "says": {**bead, "Inductance": "1uH"}}).value == 600.0, s)
    xtal = {"Frequency": "12MHz", "Load Capacitance": "20pF", "Equivalent Series Resistance(ESR)": "40Ω"}
    s = fp.sold_as({"tags": "Crystals"}, {"type": "Crystals", "part": "X", "says": xtal})
    check("a crystal is its frequency, not its load", (s.unit, s.value) == ("Hz", 12e6), s)
    s = fp.sold_as(None, {"part": "P1", "type": "Chip Resistors", "says": {"Resistance": "10kΩ"}})
    check("without the library the parts service says it", (s.number, s.unit, s.value, s.volts) == ("P1", "ohm", 1e4, 0.0), s)
    s = fp.sold_as({"tags": "Common Mode Chokes", "about": "90Ω@100MHz 50V 125V", "part": "L1"}, None)
    check("a choke that says only its ohms has no value, and that of a part filed under none is a hint",
          (s.number, s.unit, s.value, s.filed) == ("L1", "", 0.0, False)
          and sold("Modules", "4.7kΩ") == ("ohm", 4700.0, 0.0, False), s)
    check("of two voltages the higher one is what the part stands", s.volts == 125.0, s)
    check("without the parts service the library says it: the value, else the words about the part",
          sold("Resistors", "5.1kΩ")[:2] == ("ohm", 5100.0) and sold("Resistors", about="62.5mW 200 5.1kΩ 0402")[1] == 5100.0
          and sold("Capacitors", about="50V 1uF X7R ±10% 0805") == ("F", 1e-06, 50.0, True))
    kinds = {"Schottky Barrier Diodes (SBD)": "whole", "TVS": "whole", "DC-DC Converters": "tenths", "Voltage Reference": "tenths",
             "Voltage Regulators - Linear, Low Drop Out (LDO) Regulators": "tenths", "Microcontrollers (MCU/MPU/SOC)": ""}
    check("what kind of part says its volts in its number, and how", {
        k: fp.sold_as(None, {"type": k, "part": "P1"}).says_volts for k in kinds} == kinds)
    fed = [k for k in kinds if fp.sold_as(None, {"type": k, "part": "P1"}).fed]
    check("... and that volts beside the name of a converter may be what goes in", fed == ["DC-DC Converters"]
          and fp.sold_as({"tags": "Isolated Power Modules"}, {"says": {"Output Voltage": "12V"}}).fed, fed)

    said = {kind: _values.agrees("AC3020 2.0V", fp.sold_as({"tags": kind}, {"part": "AC3020AIDBZR", "says": {
        "Output Voltage": "2.048V", "Output Type": "Fixed"}}))[0] for kind in ("Voltage Reference", "Linear Voltage Regulators (LDO)")}
    check("... and that a reference is called by a round number, and a regulator is not", list(said.values()) == [True, False], said)

    def out(volts: str, **more: str) -> tuple:
        s = fp.sold_as(None, {"type": "Isolated Power Modules", "part": "P1", "says": {"Output Voltage": volts, **more}})
        return s.says_volts, s.gives
    gives = {"5V": 5.0, "-5V、5V": 5.0, "±12V": 12.0, "800mV": 0.8, "4.096V": 4.096, "1.25V~12V": 0.0, "3.3V、5V": 0.0, "-": None}
    check("the volts that come out of a part are the ones that the parts service lists, 0 for more than one",
          {text: out(text) for text in gives} == {text: ("tenths", v) for text, v in gives.items()}, {t: out(t) for t in gives})
    set_by = {"Output Type": "Fixed、Adjustable"}
    check("... and 0 where they are to be set", out("1.25V", **set_by) == ("tenths", 0.0) and out("1.25V", **{"Output Type": "Fixed"})[1] == 1.25
          and fp.sold_as(None, {"type": "DC-DC Converters", "says": {}}).gives is None)
    words = {"3.3V": "3.3 V out", "1.8V、3.3V": "1.8, 3.3 V out", "0.8V~5.5V": "volts to be set", "-": ""}
    check("... in words too: two that are fixed are not to be set", all(
        fp.sold_as(None, {"says": {"Output Voltage": text}}).out == said for text, said in words.items()), words)
    check("a part that is no resistor, capacitor, coil or crystal has no value",
          sold("LDO", about="3.3V 1A 1.1V@(800mA)")[0] == "" and fp.sold_as(None, None) == _values.Sold())
    check("... and the value of one filed under none of them counts when it can only be one thing",
          [sold("Modules", v)[:2] for v in ("10uH", "12V", "100n")] == [("H", 1e-05), ("", 0.0), ("", 0.0)],
          [sold("Modules", v) for v in ("10uH", "12V", "100n")])


def records() -> None:
    """Reading the library's own format."""
    lib = fp.parse_library_part({"result": {
        "dataStr": {"shape": ["P~show~0~3~400~280~90~g~0^^400~280^^M~#8^^0~403~293~270~D~end~~~#0^^0~399~289~270~3~start~~~#0^^x^^y"]},
        "packageDetail": {"dataStr": {"head": {"x": 4000, "y": 3000, "c_para": {"package": "SOT-23-BR"}},
                                      "shape": ["PAD~RECT~4004~3003~4~2~1~~1~0~pts~0~g~0~~Y~0~0~0.2~c"]}}}})
    check("library part: pad in mm, Y up, about the footprint origin",
          lib["name"] == "SOT-23-BR" and abs(lib["pads"][0]["x"] - 4 * 0.254) < 1e-9
          and abs(lib["pads"][0]["y"] + 3 * 0.254) < 1e-9)
    check("library part: symbol pin names by pad number", lib["names"] == {"3": "D"})
    check("library part: an unknown LCSC number is None, and so is one without a package",
          fp.parse_library_part({"result": None}) is None and fp.parse_library_part({"result": {"title": "X"}}) is None)
    bare = {"head": {"x": 0, "y": 0}}
    lib = fp.parse_library_part({"result": {"title": "T", "packageDetail": {"dataStr": bare}, "dataStr": {
        "head": {"c_para": {"name": "ACME", "Manufacturer Part": "ACME-1A", "Value": "10uF"}}}}})
    check("library part: the maker's number comes before the name and the title, and a drawing may be empty",
          (lib["part"], lib["value"], lib["pads"], lib["body"]) == ("ACME-1A", "10uF", [], None), lib)
    check("library part: ... then the name, then the title, and else it has none", [fp.parse_library_part({"result": {
        **more, "packageDetail": {"dataStr": bare}}})["part"] for more in (
            {"title": "T", "dataStr": {"head": {"c_para": {"name": "ACME"}}}}, {"title": "T"}, {})] == ["ACME", "T", ""])
    lib = fp.parse_library_part({"result": {"title": "T", "packageDetail": {"dataStr": {**bare, "shape": [
        "TEXT~L~4~3~4~2~1~x~1~0~y~0~g", "PAD~RECT~4~3", "PAD~RECT~4~3~4~2~1~~7~~~"]}}}})
    check("library part: only a whole line about a pad is a pad, and one whose hole is left out has none",
          [(p["num"], p["hole"]) for p in lib["pads"]] == [("7", None)] and lib["part"] == "T", lib)
    check("library part: what the record does not say is empty", (lib["value"], lib["about"], lib["tags"], lib["names"])
          == ("", "", "", {}), lib)

    # A slot turned a quarter, a pad drawn as a polygon off its own point, and lines on two layers.
    lib = fp.parse_library_part({"result": {"packageDetail": {"dataStr": {"head": {"x": 0, "y": 0}, "shape": [
        "PAD~OVAL~10~0~10~20~11~~1~2~~90~g1~10", "PAD~POLYGON~0~0~4~4~1~~2~0~10 10 20 10 20 30 10 30~0~g2",
        "TRACK~1~3~~-10 -20 10 20~g3", "TRACK~1~4~~-90 -90 90 90~g4", "HOLE~10~20~5~g5",
        "TRACK~1~3", "HOLE~1~1", "ARC~1~3~~M 40 40 A 9 9 0 0 1 50 50~~g6"]}}}})
    slot, poly = lib["pads"]
    mm = 0.254
    check("library part: a slot and its pad lie as the pad is turned", (slot["w"], slot["h"], *slot["hole"])
          == tuple(v * mm for v in (20, 10, 4, 10)), slot)
    check("library part: a drawn pad is where it is drawn, and as large", math.dist(
        [poly[k] for k in "xywh"], [v * mm for v in (15, -20, 10, 20)]) < 1e-9, poly)
    turns = fp.parse_library_part({"result": {"packageDetail": {"dataStr": {"head": {"x": 0, "y": 0}, "shape": [
        f"PAD~RECT~0~0~10~20~1~~{deg}~0~~{deg}~g" for deg in ("", 0, 90, 180, 270)]}}}})["pads"]
    check("library part: a pad that is turned a quarter lies the other way, from either side",
          [round(p["w"] / mm) for p in turns] == [10, 10, 20, 10, 20], turns)
    check("library part: the body is what is printed on the top, a hole has its diameter",
          lib["body"] == (-10 * mm, -20 * mm, 10 * mm, 20 * mm) and lib["holes"] == [(10 * mm, -20 * mm, 10 * mm)], lib)

    asked, was = [], fp.http_json
    fp.http_json = lambda url, payload=None: asked.append(url) or record("NOW", TWO)
    try:
        with tempfile.TemporaryDirectory() as td:
            kept = Path(td) / "C1.json"
            kept.write_text(json.dumps(record("KEPT", TWO)))
            young = fp.library_part("C1", Path(td))["name"], len(asked)
            os.utime(kept, (time.time() - 29.5 * 86400,) * 2)
            young = *young, fp.library_part("C1", Path(td))["name"], len(asked)
            os.utime(kept, (time.time() - 30.5 * 86400,) * 2)
            check("a kept record is used for a month, then read again, and offline whatever its age",
                  young == ("KEPT", 0) * 2 and fp.library_part("C1", Path(td), offline=True)["name"] == "KEPT"
                  and fp.library_part("C1", Path(td))["name"] == "NOW" and len(asked) == 1
                  and fp.library_part("C1", Path(td))["name"] == "NOW" and len(asked) == 1, asked)
        sold = [{"componentCode": code, "stockCount": n, "componentModelEn": f"P{n}", "componentTypeEn": "Resistors",
                 "componentPrices": [{"productPrice": n / 100}, {"productPrice": n / 200}][:2 * (n > 5)],
                 "attributes": [{"attribute_name_en": "Resistance", "attribute_value_name": "10kΩ"},
                                {"attribute_name_en": "Tolerance", "attribute_value_name": "1%"}]}
                for code, n in (("C10", 5), ("C1", 7))]
        fp.http_json = lambda url, payload=None: {"data": {"componentPageInfo": {"list": sold}}}
        got = fp.stock_of("C1")
        check("the parts service lists the part's relatives too: only its own number counts",
              got["stock"] == 7 and got["part"] == "P7" and got["type"] == "Resistors"
              and got["says"] == {"Resistance": "10kΩ", "Tolerance": "1%"} and fp.stock_of("C2") is None, got)
        check("the price is that of the smallest order, where one is given",
              (got["unit_usd"], fp.stock_of("C10")["unit_usd"]) == (0.07, None), got)
        sold = [{"componentCode": "C1", "componentLibraryType": "base", "preferredComponentFlag": True},
                {"componentCode": "C2", "componentLibraryType": "expand", "preferredComponentFlag": True}, {"componentCode": "C3"}]
        fp.http_json = lambda url, payload=None: {"data": {"componentPageInfo": {"list": sold}}}
        check("the class of a part, and nothing said of it is nothing", [fp.stock_of(c)["class"] for c in ("C1", "C2", "C3")]
              == ["basic", "preferred", "extended"] and fp.stock_of("C3") == {
                  "stock": 0, "class": "extended", "unit_usd": None, "part": "", "type": "", "says": {}}, fp.stock_of("C3"))
        fp.http_json = lambda url, payload=None: {"data": {"componentPageInfo": {"list": None}}}
        nothing = fp.stock_of("C1")
        fp.http_json = lambda url, payload=None: {"data": None}
        check("... and none at all is no part", nothing is None and fp.stock_of("C1") is None)
    finally:
        fp.http_json = was


def asking() -> None:
    """A service that refuses is not asked again at once; one that is away is."""
    waits, was, path = [], fp.time, os.environ["PATH"]
    with tempfile.TemporaryDirectory() as td:
        def curl(script: str, payload: dict | None = None) -> tuple[object, int]:
            """(what http_json gave, or what it said; how often it asked) with this for curl."""
            log = Path(td) / "log"
            log.unlink(missing_ok=True)
            (Path(td) / "curl").write_text(f"#!/bin/sh\necho x >> '{log}'\n{script}\n")
            (Path(td) / "curl").chmod(0o755)
            try:
                got: object = fp.http_json("https://fab.example/C1", payload)
            except OSError as exc:
                got = str(exc)
            return got, len(log.read_text().split())
        fp.time = types.SimpleNamespace(sleep=waits.append, time=time.time)
        os.environ["PATH"] = td
        try:
            got, n = curl('echo "curl: (22) The requested URL returned error: 403" >&2; exit 22')
            check("a service that refuses is asked once, and the message says to come back later",
                  n == 1 and "error: 403" in got and "again later" in got, (n, got))
            got, n = curl('echo "curl: (6) Could not resolve host: fab.example" >&2; exit 6')
            check("one that is not reached is asked four times, and the message says what curl said",
                  n == 4 and "resolve host" in got and len(set(waits)) == 4, (n, got, waits))
            got, n = curl(f"if [ -e '{td}/once' ]; then echo '{{\"a\": 403}}'; else : > '{td}/once'; exit 28; fi")
            check("one that answers the second time has answered", (got, n) == ({"a": 403}, 2), (got, n))
            says = 'for a in "$@"; do case "$a" in {*) echo "[\\"$2\\", $a]";; esac; done'
            check("a question goes out as JSON, and a page is only fetched",
                  curl(says, {"keyword": "C1"})[0][1:] == [{"keyword": "C1"}] and "Expecting value" in curl(says)[0], curl(says))
        finally:
            fp.time, os.environ["PATH"] = was, path


def verdict_is_about() -> None:
    """What ends a verdict, besides another BOM or CPL."""
    def judged(names: dict | None = None, **kw) -> str:
        pad = {"number": "1", "x": 0.0, "y": 0.0, "w": 1.0, "h": 2.0, "net": "A", "through": False}
        body = kw.pop("body", None)
        part = Part(ref="U1", footprint="X", x=kw.pop("at", 5.0), y=5.0, rot=kw.pop("rot", 0.0),
                    back=kw.pop("back", False), locked=False, courtyard=body or (0, 0, 0, 0), has_courtyard=bool(body),
                    pads=[Pad(**{**pad, **kw}), Pad(**{**pad, "number": "", "peg_mm": kw.get("peg_mm", 0.9)})])
        board = Board(path=Path("b"), parts={"U1": part}, outline=(0, 0, 10, 10), outline_is_rect=True)
        return ac.judged_sha(board, names or {("U1", "1"): ("A", "VIN")}, ["U1", "U2"])

    was = judged()
    check("moving or turning a part leaves its verdict: the CPL covers that",
          judged(at=7.0) == was and judged(rot=90.0) == was and judged(net="B") == was)
    changed = {"a pad's size": judged(w=0.9), "a pad's place": judged(x=0.1), "its number": judged(number="2"),
               "a peg": judged(peg_mm=1.1), "the side": judged(back=True), "a pin's hole": judged(hole=(0.8, 0.8)),
               "the body": judged(body=(-1.0, -1.0, 1.0, 3.0)),
               "a pin's name": judged({("U1", "1"): ("A", "VOUT")}),
               "whose name it is": judged({("U1", "1"): ac.Pin("A", "VIN", True)}),
               "a pin's row": judged({("U1", "1"): ("A", "VIN"), ("U1", "2"): ("NC", "")})}
    check("anything else the verdict rests on ends it", len({was, *changed.values()}) == len(changed) + 1,
          str([k for k, v in changed.items() if v == was]))


def package_gate() -> None:
    """validate_gerbers.check_assembly."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        pkg = root / "fab"
        (pkg / "jlcpcb").mkdir(parents=True)
        (root / "build").mkdir()
        bom, cpl = pkg / "jlcpcb" / "b_BOM.csv", pkg / "jlcpcb" / "b_CPL.csv"
        bom.write_text("Comment,Designator,Footprint,LCSC Part #\n")
        cpl.write_text("Designator,Comment,Footprint,Mid X,Mid Y,Rotation,Layer\n")
        cfg = {"fab": {"jlc": {"bom_csv": "bom.csv"}}}
        check("no [fab.jlc]: skipped", gate({}, pkg, root)[0] == vg.SKIP)
        st, why = gate(cfg, pkg, root)
        check("assembly files with no verdict FAIL", st == vg.FAIL and "make assembly" in why, why)

        def verdict(**kw):
            v = {"passed": True, "stock_checked": True, "boards": 5, "placements": 3,
                 "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                 "bom_sha256": hashlib.sha256(bom.read_bytes()).hexdigest(),
                 "cpl_sha256": hashlib.sha256(cpl.read_bytes()).hexdigest(),
                 "failures": [], "accepted": []}
            v.update(kw)
            (root / "build" / "assembly.json").write_text(json.dumps(v))

        verdict()
        st, why = gate(cfg, pkg, root)
        check("a passing verdict for these bytes passes", st == vg.PASS and "stock covers 5 board(s)" in why, why)
        verdict(short=["C25804 (10k): stock 7, 5 boards need 20"])
        st, why = gate(cfg, pkg, root)
        check("... and one with too few parts in stock says so, and does not say that the stock covers it",
              st == vg.PASS and "NOT ENOUGH IN STOCK: C25804 (10k): stock 7" in why and "covers" not in why, why)
        verdict(passed=False, failures=["U4 C1: CPL has +0 deg; JLC's footprint needs +270"])
        st, why = gate(cfg, pkg, root)
        check("a failed verdict FAILS and says why", st == vg.FAIL and "U4" in why, why)
        verdict(passed=False, needs_person=["U7 C2: bottom-side part, not judged. By the pads"])
        st, why = gate(cfg, pkg, root)
        check("a verdict with nothing wrong but a part to confirm FAILS, and says it is that",
              st == vg.FAIL and "nothing found wrong" in why and "U7" in why, why)
        verdict(passed=False, stock_checked=False)
        check("a verdict without the stock check FAILS", gate(cfg, pkg, root)[0] == vg.FAIL)
        verdict(checked_at=(datetime.datetime.now(datetime.timezone.utc)
                            - datetime.timedelta(days=45)).isoformat())
        st, why = gate(cfg, pkg, root)
        check("a stock check 45 days old FAILS", st == vg.FAIL and "days ago" in why, why)
        verdict()
        (pkg / "source.json").write_text(json.dumps({"assembly": "one"}))
        st, why = gate(cfg, pkg, root)
        check("a verdict that does not say which pads it judged FAILS a package that does",
              st == vg.FAIL and "pads" in why, why)
        verdict(judged_sha256="one")
        check("... and passes for the same pads", gate(cfg, pkg, root)[0] == vg.PASS)
        verdict(judged_sha256="two")
        check("... and FAILS for others", gate(cfg, pkg, root)[0] == vg.FAIL)
        def exported(**bom_of: str) -> tuple[str, str]:
            (pkg / "source.json").write_text(json.dumps({"assembly": "one", **({"bom": bom_of} if bom_of else {})}))
            return gate(cfg, pkg, root)
        verdict(judged_sha256="one")
        mine = root / "bom.csv"
        mine.write_text("Comment,Designator\n10k,R1\n")
        was = _lib.text_sha(mine)
        check("a package made from the BOM as it is now passes, and one that does not say from which",
              exported(name="bom.csv", sha256=was)[0] == vg.PASS and exported()[0] == vg.PASS)
        mine.write_bytes(mine.read_bytes().replace(b"\n", b"\r\n"))
        check("... other line ends are no change", exported(name="bom.csv", sha256=was)[0] == vg.PASS)
        mine.write_text("Comment,Designator\n4k7,R1\n")
        st, why = exported(name="bom.csv", sha256=was)
        check("a BOM edited since the export FAILS: the package still orders the old parts",
              st == vg.FAIL and "bom.csv has changed since the export" in why and "make export" in why, why)
        mine.unlink()
        st, why = exported(name="bom.csv", sha256=was)
        check("... and so does one that is gone", st == vg.FAIL and "is not there" in why, why)
        (pkg / "source.json").unlink()
        verdict()
        cpl.write_text(cpl.read_text() + "U1,x,SOIC,1,1,0,top\n")
        st, why = gate(cfg, pkg, root)
        check("a CPL re-exported since the check FAILS", st == vg.FAIL and "changed" in why, why)
        cfg["fab"]["jlc"]["library_check"] = False
        check("no setting switches the assembly gate off", gate(cfg, pkg, root)[0] == vg.FAIL)


# --------------------------------------------------------------------------
# the whole check, against a fab that answers from here
# --------------------------------------------------------------------------

def record(name: str, pads: list[tuple], pins: dict | None = None, holes=(), body: tuple | None = None,
           part: str = "ACME-1", value: str = "", tags: str = "Integrated Circuits", about: str = "") -> dict:
    """What the fab's library answers about a part with this footprint: pads
    (number, x, y, width, height[, drill]), unplated holes (x, y, diameter) and
    the box of its printed outline, mm, Y up. `pins` are its symbol's."""
    def u(v: float) -> str:
        return f"{v / 0.254:.6f}"

    def at(x: float, y: float, by: str = "~") -> str:
        return f"{4000 + x / 0.254:.6f}{by}{3000 - y / 0.254:.6f}"
    shape = [f"PAD~RECT~{at(x, y)}~{u(w)}~{u(h)}~1~~{n}~{u((drill or [0])[0] / 2)}~~0~g~0"
             for n, x, y, w, h, *drill in pads]
    shape += [f"HOLE~{at(x, y)}~{u(d / 2)}~g" for x, y, d in holes]
    if body:
        x1, y1, x2, y2 = body
        shape.append("TRACK~1~3~~" + " ".join(at(*c, " ") for c in ((x1, y1), (x2, y1), (x2, y2), (x1, y2))) + "~g")
    return {"result": {
        "title": part, "tags": [tags], "description": about or value,
        "dataStr": {"head": {"c_para": {"Manufacturer Part": part, "Value": value}},
                    "shape": [f"P~show^^^^^^0~0~0~0~{name}~end^^0~0~0~0~{n}~start" for n, name in (pins or {}).items()]},
        "packageDetail": {"dataStr": {"head": {"x": 4000, "y": 3000, "c_para": {"package": name}}, "shape": shape}}}}


class Line:
    """One part of the shop: ours, the fab's, and what the files say of it."""

    def __init__(self, ref: str, pads: list[tuple], theirs: dict | None = None, *, comment: str = "ACME-1",
                 names: str = "", holes=(), court: tuple | None = None, side: str = "F", rot: float = 0,
                 cpl: tuple = (0, 0, 0), stock: int | None = 1000, sells: str | dict = "", part: str = "ACME-1",
                 kind: str = "", footprint: str = "Lib:OURS", lcsc: str = "", nets: dict | None = None):
        self.ref, self.pads, self.comment, self.holes, self.court = ref, pads, comment, holes, court
        self.theirs = theirs or record("SAME", pads, holes=holes)
        self.names = names.split()          # by pad, in the order of `pads`
        self.back, self.rot, self.cpl = side == "B", rot, cpl
        self.stock, self.sells, self.part, self.kind, self.footprint = stock, sells, part, kind, footprint
        self.lcsc = lcsc or "C" + "".join(str(ord(c)) for c in ref)
        self.nets = {n: f"{ref}_{n}" for n, *_ in pads if n} | (nets or {})     # each pad its own, unless told

    def drawn(self, x: float, y: float) -> str:
        """As KiCad saves it: Y down, and mirrored in Y for a part on the back."""
        s, up = ("B", 1) if self.back else ("F", -1)
        out = [f'(footprint "{self.footprint}" (layer "{s}.Cu") (at {x} {y} {self.rot})',
               f'(property "Reference" "{self.ref}" (at 0 0 0) (layer "{s}.SilkS"))']
        for n, px, py, w, h, *drill in self.pads:
            out.append(f'(pad "{n}" ' + (f'thru_hole rect (at {px} {up * py} {self.rot}) (size {w} {h}) (drill {drill[0]}) '
                                        f'(layers "*.Cu" "*.Mask")' if drill else
                                        f'smd rect (at {px} {up * py} {self.rot}) (size {w} {h}) (layers "{s}.Cu")')
                       + (f' (net "{self.nets[n]}")' if n else "") + ")")
        out += [f'(pad "" np_thru_hole circle (at {hx} {up * hy}) (size {d} {d}) (drill {d}) (layers "*.Cu"))'
                for hx, hy, d in self.holes]
        if self.court:
            x1, y1, x2, y2 = self.court
            out.append(f'(fp_rect (start {x1} {up * y1}) (end {x2} {up * y2}) (layer "{s}.CrtYd"))')
        return " ".join(out) + ")"


def shop(td: Path, lines: list[Line], toml: str = "", *args: str, bom=None, cpl=None, raw=None, offsets: dict | None = None,
         schematic: str = "", more: dict[str, str] | None = None) -> tuple[int, dict, str]:
    """Run assembly_check on a board with these. (exit code, verdict, what it
    said). `bom`, `cpl` and `raw`, KiCad's own positions, edit the rows of those
    files first, `more` are other files of the board, by name."""
    root = Path(tempfile.mkdtemp(dir=td))
    for d in ("fab/jlcpcb", "build/easyeda"):
        (root / d).mkdir(parents=True)
    for name, text in (more or {}).items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    at = {ln.ref: (10.0 * (i + 1), 20.0) for i, ln in enumerate(lines)}
    (root / "t.kicad_pcb").write_text(
        '(kicad_pcb (layers (0 "F.Cu" signal) (2 "B.Cu" signal)) (gr_rect (start 0 0) (end 200 40) (layer "Edge.Cuts"))'
        + " ".join(ln.drawn(at[ln.ref][0], 40 - at[ln.ref][1]) for ln in lines) + ")", encoding="utf-8")
    if schematic:
        (root / "t.kicad_sch").write_text(schematic, encoding="utf-8")
    rows = ["Net,RefDes,Pin,PinName,Direct,Note"]
    for ln in lines:
        numbers = dict.fromkeys(q[0] for q in ln.pads if q[0])
        rows += [f"{ln.nets[n]},{ln.ref},{n},{ln.names[i] if i < len(ln.names) else ''},," for i, n in enumerate(numbers)]
    (root / "netlist.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    (root / "board.toml").write_text('[board]\nname = "t"\n[fab.jlc]\nbom_csv = "bom.csv"\n' + toml, encoding="utf-8")
    if offsets is not None:
        (root / "off.json").write_text(json.dumps(offsets))

    def table(path: str, head: str, rows: list[list], edit) -> None:
        rows = edit(rows) if edit else rows
        with open(root / path, "w", newline="", encoding="utf-8") as fh:
            csv.writer(fh).writerows([head.split(","), *rows])
    table("fab/jlcpcb/t_BOM.csv", "Comment,Designator,Footprint,LCSC Part #",
          [[ln.comment, ln.ref, ln.footprint, ln.lcsc] for ln in lines], bom)
    head = "Designator,Comment,Footprint,Mid X,Mid Y,Rotation,Layer"

    def placed(ln: Line, by: tuple) -> list:
        x, y, rot = a.apply(*at[ln.ref], ln.rot, a.Correction(*map(float, by)))
        return [ln.ref, ln.comment, ln.footprint, f"{x:.6f}", f"{y:.6f}", f"{rot:g}", "bottom" if ln.back else "top"]
    table("build/CPL.kicad.csv", head, [placed(ln, (0, 0, 0)) for ln in lines], raw)
    table("fab/jlcpcb/t_CPL.csv", head, [placed(ln, ln.cpl) for ln in lines], cpl)

    def answer(url: str, payload: dict | None = None) -> dict:
        lcsc = payload["keyword"] if payload else url.split("/")[-2]
        ln = next(x for x in lines if x.lcsc == lcsc)
        if payload is None:
            return ln.theirs
        says = ln.sells if isinstance(ln.sells, dict) else {"Resistance": ln.sells} if ln.sells else {}
        return {"data": {"componentPageInfo": {"list": [] if ln.stock is None else [{
            "componentCode": lcsc, "stockCount": ln.stock, "componentModelEn": ln.part,
            "componentTypeEn": ln.kind or ("Chip Resistor - Surface Mount" if ln.sells else "Integrated Circuits"),
            "attributes": [{"attribute_name_en": k, "attribute_value_name": v} for k, v in says.items()]}]}}}
    said, was, argv = io.StringIO(), fp.http_json, sys.argv
    fp.http_json = answer
    sys.argv = ["assembly_check.py", "--board", str(root / "t.kicad_pcb"), "--netlist", str(root / "netlist.csv"),
                "--config", str(root / "board.toml"), *args]
    try:
        with contextlib.redirect_stderr(said), contextlib.redirect_stdout(io.StringIO()):
            try:
                rc = ac.main()
            except SystemExit as exc:
                rc = int(exc.code or 0)
    finally:
        fp.http_json, sys.argv = was, argv
    verdict = root / "build" / "assembly.json"
    v = json.loads(verdict.read_text()) if verdict.exists() else {}
    if (root / "off.json").exists():
        v["file"] = json.loads((root / "off.json").read_text())
    return rc, v, said.getvalue()


TWO = [("1", -1.0, 0.0, 1.0, 1.0), ("2", 1.0, 0.0, 1.0, 1.0)]
ROW = [(str(i + 1), 1.27 * i - 1.905, 0.0, 0.6, 1.5) for i in range(4)]
SOT = [("1", -0.95, -1.0, 0.6, 0.9), ("2", 0.95, -1.0, 0.6, 0.9), ("3", 0.0, 1.0, 0.6, 0.9)]
CHIP = [*[(str(i + 1), -2.7, 1.905 - 1.27 * i, 1.5, 0.6) for i in range(4)],
        *[(str(i + 5), 2.7, -1.905 + 1.27 * i, 1.5, 0.6) for i in range(4)]]
PINS = dict(zip("12345678", ("IN-", "IN+", "GPIO1", "GND", "SDA", "SCL", "VCC", "OUT")))


def turned(pads: list[tuple], deg: int, dx: float = 0.0, dy: float = 0.0) -> list[tuple]:
    """The same footprint drawn `deg` round from ours, about an origin (dx, dy) off."""
    out = []
    for n, x, y, w, h, *drill in pads:
        x, y = fp.turn(x + dx, y + dy, deg)
        out.append((n, x, y, *((h, w) if deg % 180 else (w, h)), *drill))
    return out


def renamed(pads: list[tuple], numbers: str) -> list[tuple]:
    return [(n, *q[1:]) for n, q in zip(numbers.split(), pads)]


def pinned(pads: list[tuple], ours: str, theirs: str, tags: str = "Integrated Circuits", **kw) -> Line:
    """A part whose pins both sides name, ours and the fab's, in the order of the pads."""
    return Line("U1", pads, record("PKG", pads, dict(zip((p[0] for p in pads), theirs.split())), tags=tags), names=ours, **kw)


def accept(tag: str, line: Line, ref: bool = False) -> str:
    """The entry that a finding asks for: `[pin_name 3fa2c1]`, the text in the brackets."""
    kind, _, finding = tag.partition(" ")
    return (f'[[fab.jlc.accept]]\nkind = "{kind}"\nlcsc = "{line.lcsc}"\nreason = "looked at"\n'
            + (f'finding = "{finding}"\n' if finding else "") + (f'ref = "{line.ref}"\n' if ref else ""))


def tags(v: dict) -> list[str]:
    """What stands in brackets behind each thing that is wrong."""
    found = [re.search(r" \[([a-z_]+(?: [0-9a-f]{6})?)\](?:; |$)", f) for f in v["failures"]]
    return [m[1] if m else "" for m in found]


def proven(line: Line, rotation: float, *without: str, **other: str) -> str:
    """The entry for a part as a board had it that was built."""
    says = {"ref": line.ref, "lcsc": line.lcsc, "pads": ac.pads_code(part_of(parse_sexp(line.drawn(0, 0)))),
            "reason": "order 7, built", **other}
    return f"[[fab.jlc.proven]]\nrotation = {rotation}\n" + "".join(
        f'{k} = "{v}"\n' for k, v in says.items() if k not in without)


def right(td: Path) -> None:
    """What passes, or a gate that says no to everything would pass this test."""
    chip = Line("U1", CHIP, record("SO-8", turned(CHIP, 270), PINS), names=" ".join(PINS.values()), cpl=(90, 0, 0))
    led = Line("D1", TWO, record("LED", renamed(TWO, "2 1"), {"2": "A", "1": "K"}, tags="Light Emitting Diodes (LED)"),
               names="A K")
    res = Line("R1", TWO, comment="10k", sells="10kΩ", footprint="Resistor_SMD:R_0603_1608Metric",
               theirs=record("R0603", TWO, {"1": "1", "2": "2"}, tags="Resistors"))
    con = Line("J1", TWO, record("CONN", turned(TWO, 180), tags="Wire To Board Connector"), cpl=(180, 0, 0), names="+ -")
    # Clamps both ways. The library calls the ends of one A and K all the same.
    tvs = "ESD and Surge Protection Diodes"
    both = [Line("D2", TWO, record("SMB-BI", TWO, {"1": "K", "2": "A"}, tags=tvs), names="A1 A2"),
            Line("D3", TWO, record("SMB_L4.6-BI_1", TWO, tags=tvs), names="K A"),
            Line("D4", TWO, record("SOD-BI", TWO, {"1": "K", "2": "A"}, tags=tvs), names="IO GND"),
            Line("D5", TWO, record("SOD-BI", renamed(TWO, "2 1"), {"1": "A", "2": "K"}, tags=tvs), names="K A")]
    # A bridge: ours counts round, the library calls the plus 1 and the minus 2. An LED with a pad for its heat.
    legs = [("1", -2, 2, 1, 1), ("2", 2, 2, 1, 1), ("3", 2, -2, 1, 1), ("4", -2, -2, 1, 1)]
    diode = "Bridge Rectifiers, Diodes"
    more = [Line("D6", legs, record("MBS", renamed(legs, "1 3 2 4"), {"1": "+", "2": "-", "3": "AC", "4": "AC"}, tags=diode),
                 names="+ ~ - ~"),
            Line("D7", [*TWO, ("3", 0, 0, 0.6, 0.6)], record("LED3", [*TWO, ("3", 0, 0, 0.6, 0.6)],
                                                             {"1": "K", "2": "A", "3": "EPAD"}, tags="LED"), names="K A"),
            # The same eight leads, on a body that is 0.9 mm shorter.
            Line("U2", CHIP, record("SOIC-8_L5.3-W5.3-P1.27-LS8.0-BL", CHIP, PINS), names=" ".join(PINS.values()),
                 footprint="Package_SO:SOIC-8_5.3x6.2mm_P1.27mm")]
    # The words of one maker for the pins of the next one's part, and a thermal pad that is on the ground pin's net.
    words = [pinned(CHIP, "BOOT VIN EN SS FB COMP GND PH", "BST IN CE SOFTSTART VSENSE ITH VSS LX", lcsc="C60"),
             pinned(SOT, "G S D", "GATE SOURCE DRAIN", "MOSFETs", lcsc="C61"),
             pinned(SOT, "GND OUT EP", "VSS OUT GND", nets={"1": "GND", "3": "GND"}, lcsc="C62")]
    for line, ref in zip(words, ("U7", "Q7", "U8")):
        rc, v, said = shop(td, [line])
        check(f"another word for the same pin is no other pin: {' '.join(line.names)}", rc == 0 and not v["accepted"]
              and "compared on 1 of 1 part(s)" in v["notes"][-1], v.get("failures") or said[-600:])
    rc, v, said = shop(td, [chip, led, res, con, *both, *more])
    check("a board that is right passes", rc == 0 and v["passed"] and not v["failures"] and not v["accepted"],
          said[-900:])
    check("... and its report asks for nothing", not re.search(r"WRONG|WRITE=1|SHORT|brackets", said), said[-900:])
    check("... an LED by its anode and cathode, whatever their numbers",
          [r["by"] for r in v["rows"]] == ["number", "polarity", *["number"] * 5, *["polarity"] * 3, "number"], v["rows"])
    check("... and a part that goes either way round needs no names, which is said",
          sum("either way round" in n for n in v["notes"]) == 3, v["notes"])
    check("... and connectors, whose pins go by number, are not counted among the names compared",
          any("compared on 6 of 10 part(s)" in n and "The pins of J1 go by number" in n for n in v["notes"]), v["notes"])


# (what is wrong, the part, what an entry has to say that accepts it, words of the finding)
def faults() -> list[tuple[str, Line, str, str]]:
    so = record("SO-8", CHIP, PINS)

    def chip(**kw) -> Line:
        return Line("U1", CHIP, kw.pop("theirs", so), **{"names": " ".join(PINS.values()), **kw})

    def cap(says: str, comment: str) -> Line:
        kind = "Multilayer Ceramic Capacitors MLCC - SMD/SMT"
        return Line("C1", TWO, record("C0603", TWO, tags=kind, about=says), comment=comment, part="CC0603KRX7R7BB104",
                    kind=kind, footprint="C_0603_1608Metric")
    diode = "Schottky Barrier Diodes (SBD)"
    drilled = [(*q, 1.0) for q in TWO]
    both = [(str(i + 1), (-1.27, 1.27)[i % 2], 2.54 - 2.54 * (i // 2), 1.0, 1.0) for i in range(6)]     # 1 2, 3 4, 5 6
    uneven = [("1", -6.0, 0, 2, 2), ("2", -1.0, 0, 2, 2), ("3", 3.0, 0, 2, 2), ("4", 6.0, 0, 2, 2)]     # goes on one way
    return [
        ("a part of another size, whose pads miss ours by millimetres",
         chip(theirs=record("SO-8W", [(n, x * 1.5, *q) for n, x, *q in CHIP], PINS)), "package 9848cf", "does not go on"),
        ("a part of half the pitch, whose pads come down nearer to others of ours",
         Line("U1", ROW, record("SIP-4N", [(n, x / 2, *q) for n, x, *q in ROW])), "package 5c2195", "does not go on"),
        ("a part whose pads are where ours are, numbered in another order",
         chip(theirs=record("SO-8X", renamed(CHIP, "8 7 6 5 4 3 2 1"))), "numbering 1b0b32", "its 8 is on our 1"),
        ("a header counted down its sides, where ours counts across", Line("J1", both, record("HDR", renamed(both, "1 6 2 5 3 4"))),
         "numbering 7687d3", "at +0 or +180 degrees, and the CPL has +0"),
        ("a part with one pin more than the land",
         Line("U1", ROW, record("SIP-5", [*ROW, ("5", 3.175, 0, 0.6, 1.5)])), "package 978ca0", "no pad of ours"),
        ("a pin of the netlist that the fab's part does not have",
         Line("U1", ROW, record("SIP-3", ROW[:3])), "pinout 980698", "have no pad"),
        ("two pins with each other's names", chip(names="IN+ IN- GPIO1 GND SDA SCL VCC OUT"), "pin_name 51986c", "'IN+'"),
        ("a pin whose name only begins alike", chip(names="IN- IN+ GPIO10 GND SDA SCL VCC OUT"), "pin_name 830071", "GPIO10"),
        ("a pair that is changed over, called by a sign here and by a letter there",
         Line("U1", ROW, record("SIP-4", ROW, dict(zip("1234", ("TDN", "TDP", "RDN", "RDP")))), names="TD+ TD- RD- RD+"),
         "pin_name 85d233", "'TD+'"),
        ("a diode with nothing on our side that says which end is which",
         Line("D1", TWO, record("SMA", TWO, {"1": "K", "2": "A"}, tags=diode)), "polarity 19457d", "netlist.csv does not say"),
        ("a diode with nothing on the fab's side that says so",
         Line("D1", TWO, record("SMA", TWO, tags=diode), names="K A"), "polarity b64471", "JLC's SMA does not say"),
        ("a TVS diode that clamps one way, with nothing on our side that says which end is which",
         Line("D1", TWO, record("SMB_L4.6-BIG-RD", TWO, {"1": "K", "2": "A"}, tags="TVS"), names="A1 A2"),
         "polarity 19457d", "netlist.csv does not say"),
        ("two pins changed over on a part with four whose package ends like that",
         Line("U1", ROW, record("SOT-BI", ROW, dict(zip("1234", ("IN", "GND", "OUT", "EN")))), names="GND IN OUT EN"),
         "pin_name 30fa25", "'IN' on 1"),
        ("one diode, on the number of two with their anodes joined", pinned(SOT, "A ~ K", "K1 K2 A", diode), "pin_name 3352ff", "with 'A' on 3"),
        ("a bridge with its plus where ours has the minus", pinned(uneven, "- ~ ~ +", "V+ AC AC V-", "Bridge Rectifiers"),
         "numbering cd6b29", "its A is on our K"),
        ("two address pins, called by a letter and a number", pinned(ROW, "A0 A1 SDA SCL", "A1 A0 SDA SCL"), "pin_name 288828", "'A0' on 2"),
        ("the two sides of a level shifter", pinned(CHIP, "VCCA A1 A2 GND DIR B2 B1 VCCB", "VCCA B1 B2 GND DIR A2 A1 VCCB"),
         "pin_name 0338af", "with 'A1' on 7"),
        ("an output on the pin that is not connected in the fab's part", pinned(ROW, "IN GND NC OUT", "IN GND OUT NC"),
         "pin_name 518cf3", "JLC 'NC', with 'OUT' on 3"),
        ("a pin that we use, and the fab's part has nothing there", pinned(ROW, "IN GND BYP OUT", "IN GND NC OUT"),
         "pin_name 685dcd", "ours 'BYP', JLC 'NC'"),
        ("a tantalum capacitor that neither side marks",
         Line("C1", TWO, record("CASE-B", TWO, tags="Tantalum Capacitors")), "polarity 6b76ba", "do not say which end"),
        ("a pin that does not go in our hole",
         Line("J1", drilled, record("TH", [(*q, 1.4) for q in TWO])), "holes e16804", "hole of 1.00 mm"),
        ("a pin where we have no hole at all", Line("J1", TWO, record("TH", drilled)), "holes 37c455", "no hole"),
        ("a part that lies on its pads, where we have holes for its pins", Line("J1", drilled, record("SMD", TWO)),
         "holes 04aae7", "JLC's none"),
        ("one locating peg that is off its hole",
         Line("SW1", ROW, record("SW", ROW, holes=[(0, -2.8, 0.9)]), holes=[(0, -2.0, 0.9)]), "holes 8f933d", "0.80 mm"),
        ("a locating peg we have no hole for",
         Line("SW1", ROW, record("SW", ROW, holes=[(0, -2.0, 0.9)])), "holes 2dd69a", "ours none"),
        ("a part whose pads are only half on ours", Line("U1", CHIP, record("SO-8N", [(n, x * 0.8, *q) for n, x, *q in CHIP])),
         "package b2d947", "64 % on it"),
        ("a chip of another size that still touches both lands",
         Line("R1", TWO, record("R0603", TWO), footprint="R_0805_2012Metric"), "package 155eb8", "0603 part"),
        ("a coil of another size, by the two names",
         Line("L1", TWO, record("IND-SMD_L6.0-W6.0_X", TWO), footprint="L_3.0x3.0_H1.5"), "package 671f1d", "6 x 6 mm"),
        ("... and eight leads that come down beside the middle of our pads",
         chip(theirs=record("SOIC-8_L5.3-W5.3-P1.27", [(n, x * 1.1, *q) for n, x, *q in CHIP], PINS),
              footprint="Package_SO:SSO-8_6.8x5.9mm_P1.27mm"), "package ebbf47", "5.3 x 5.3 mm"),
        ("pads of a quarter of the area", chip(theirs=record("SO-8", [(*q[:3], 3.0, 1.2) for q in CHIP], PINS)),
         "lands d9f744", "out of proportion"),
        ("... and one alone", chip(theirs=record("SO-8", [*CHIP[:2], (*CHIP[2][:3], 3.0, 1.2), *CHIP[3:]], PINS)),
         "lands 4bde26", "out of proportion"),
        ("another resistance", Line("R1", TWO, comment="10k", sells="5.1kΩ", part="RC-5K1"), "value 1947cd", "5.1 kohm"),
        ("a voltage the part does not stand, written apart", cap("16V 100nF X7R ±10% 0603", "100nF 25 V"), "value 808552", "rated 16 V"),
        ("the relative of the part", Line("Q1", ROW[:3], comment="BSS123", part="BSS138LT1G"), "value dcc8cc", "BSS123"),
        ("a regulator of ten times the volts, whose number may mean either", Line("U1", ROW, comment="AC1117 1.2V", part="AC1117DT12RKG",
         kind="Voltage Regulators - Linear", sells={"Output Voltage": "12V"}), "value e459fb", "AC1117DT12RKG (12 V out)"),
        ("... and one of 50 mV more", Line("U1", ROW, comment="AC702 2.8V", part="AC702285DBVR",
         kind="Voltage Regulators - Linear", sells={"Output Voltage": "2.85V"}), "value e8b6b6", "AC702285DBVR (2.85 V out)"),
        ("a number the assembly library does not have", Line("U9", ROW, stock=None), "stock", "not in JLC's"),
    ]


def wrong_parts(td: Path) -> None:
    what, line, tag, _words = faults()[0]
    rc, v, _ = shop(td, [line], accept("holes 000000", line))
    check("an entry of another kind accepts nothing, and is stale itself", rc == 1 and len(v["failures"]) == 2
          and f"holes {line.lcsc} matched nothing" in v["failures"][1], v["failures"])
    for what, line, tag, words in faults():
        rc, v, said = shop(td, [line])
        check(f"refused: {what}", rc == 1 and tags(v) == [tag] and words in v["failures"][0], v.get("failures") or said[-600:])
        for ref in (False, True):
            rc, v, said = shop(td, [line], accept(tag, line, ref))
            check(f"... and accepted by what stands behind it{', for this part alone' if ref else ''}, with the reason",
                  rc == 0 and any("looked at" in x for x in v["accepted"]), v.get("failures") or said[-600:])
        entry, line.lcsc = accept(tag, line, True), "C777"
        rc, v, said = shop(td, [line], entry)
        check("... but not when the BOM has another number for the part by then", rc == 1 and (
            tag == "stock" or len(v["failures"]) == 2 and f"and {line.ref} is C777 in the BOM" in v["failures"][-1]),
            v.get("failures") or said[-600:])


def ledger(td: Path) -> None:
    """An entry accepts the finding that it was written for, and no other."""
    def chip(names: str, ref: str = "U1") -> Line:
        return Line(ref, CHIP, record("SO-8", CHIP, PINS), names=names, lcsc="C85")
    swapped, one = chip("IN+ IN- GPIO1 GND SDA SCL VCC OUT"), chip("IN- IN+ GPIO10 GND SDA SCL VCC OUT")
    two_pins, one_pin = (tags(shop(td, [line])[1])[0] for line in (swapped, one))
    rc, v, _ = shop(td, [swapped], accept(one_pin, swapped))
    check("an entry for one pin does not accept two others, is named in the finding, and is not called stale as well",
          rc == 1 and tags(v) == [two_pins] != [one_pin] and f"has {one_pin.split()[1]}: what that was written for has changed"
          in v["failures"][0], v["failures"])
    rc, v, _ = shop(td, [swapped], accept("pin_name", swapped))
    check("... nor does one that does not say which finding it is about, and the message has what to add", rc == 1 and
          len(v["failures"]) == 1 and f'entry for C85 does not say which finding it is about: when it is this one, add finding '
          f'= "{two_pins.split()[1]}"' in v["failures"][0], v["failures"])
    rc, v, _ = shop(td, [swapped], accept(two_pins, swapped) + accept(one_pin, swapped, True))
    check("of two entries the one that accepts nothing is stale", rc == 1 and len(v["failures"]) == len(v["accepted"]) == 1
          and "pin_name U1 C85 matched nothing -- remove" in v["failures"][0], v["failures"])
    others = [accept(two_pins.replace("pin_name", "lands"), swapped), accept(two_pins, Line("U1", CHIP, lcsc="C5")),
              accept(one_pin, swapped, True).replace('ref = "U1"', 'ref = "U7"')]
    rc, v, _ = shop(td, [swapped], "".join(others))
    check("a finding names no entry that is about another kind or number, or another finding of another part", len(v["failures"]) == 4
          and v["failures"][0].endswith(f"[{two_pins}]"), v["failures"])
    twin = chip(" ".join(swapped.names), "U2")
    rc, v, _ = shop(td, [swapped, twin], accept(two_pins, swapped))
    check("an entry is for every part with its number", rc == 0 and len(v["accepted"]) == 2, v["failures"])
    rc, v, _ = shop(td, [swapped, twin], accept(two_pins, swapped, True))
    check("... unless it names one, and that is said", rc == 1 and [f.split()[0] for f in v["failures"]] == ["U2"]
          and "[[fab.jlc.accept]] has it for U1 alone, and this is about U2" in v["failures"][0], v["failures"])
    rc, v, _ = shop(td, [swapped, chip(" ".join(one.names), "U2")], accept(two_pins, swapped))
    check("... and one that has accepted its finding is not told of beside another", rc == 1 and len(v["accepted"]) == 1
          and tags(v) == [one_pin] and "[[fab.jlc.accept]]" not in v["failures"][0], v["failures"])

    # The same finding on the same pins, of something else.
    third = chip("SDA IN- GPIO1 GND IN+ SCL VCC OUT")
    rc, v, _ = shop(td, [third], accept(two_pins, third))
    check("an entry about two pins that changed places does not accept other names on them", rc == 1 and tags(v) != [two_pins],
          v["failures"])
    chips = [Line("R1", TWO, record(theirs, TWO), footprint=ours) for theirs, ours in (
        ("R0603", "R_0805_2012Metric"), ("R0603", "R_2512_6332Metric"), ("R0402", "R_0805_2012Metric"))]
    sizes = [tags(shop(td, [line])[1])[0] for line in chips]
    check("... nor one about a chip on lands of another size the next size", len(set(sizes)) == 3, sizes)
    lines = [Line("R1", TWO, comment=says, sells="10kΩ", part="RC-10K", lcsc="C25") for says in ("9k76", "4k7", " 9k76 ")]
    words = [tags(shop(td, [line])[1])[0] for line in lines]
    check("... nor one about a word of the BOM another word", words[0] == words[2] != words[1], words)

    def on_one_line(rows: list[list]) -> list[list]:
        return [[rows[0][0], "R1,R2", *rows[0][2:]]]
    pair = [lines[0], Line("R2", TWO, comment="9k76", sells="10kΩ", part="RC-10K", lcsc="C25")]
    rc, v, _ = shop(td, pair, accept(words[0], lines[0], True), bom=on_one_line)
    check("an entry for one part does not speak for the other one on its line", rc == 1 and tags(v) == [words[0]]
          and "[[fab.jlc.accept]] has it for R1 alone, and this is about R1, R2" in v["failures"][0], v["failures"])
    check("... and one for the number does", shop(td, pair, accept(words[0], lines[0]), bom=on_one_line)[0] == 0)

    # Two faults of one kind on one part: a peg, and a pin.
    legs = [(*q, 1.0) for q in ROW]
    two = Line("SW1", legs, record("SW", [(*legs[0][:5], 1.6), *legs[1:]], holes=[(0, -2.0, 0.9)]))
    peg, pin = tags(shop(td, [two])[1])
    rc, v, _ = shop(td, [two], accept(peg, two))
    check("two findings of one kind want an entry each", rc == 1 and tags(v) == [pin] != [peg], v["failures"])
    rc, v, _ = shop(td, [two], accept(peg, two) + accept(pin, two))
    check("... and have them", rc == 0 and len(v["accepted"]) == 2, v["failures"])
    entry = '[[fab.jlc.accept]]\nkind = "pin_name"\nref = "U1"\nreason = "looked at"\n'
    for more, words in (("", "lcsc is missing"), ('lcsc = " "\n', "lcsc is empty")):
        rc, v, said = shop(td, [swapped], entry + more)
        check("an entry that names no part number is refused, before anything is judged", rc != 0 and not v and words in said,
              said[-400:])
    rc, v, said = shop(td, [swapped])
    shown = re.search(r"\n    (\[\[fab\.jlc\.accept\]\]\n(?:    .+\n)+)", said)
    check("the report writes an entry out, and that accepts the finding", shown and shop(
        td, [swapped], shown[1])[0] == 0, said[-500:])


def built(td: Path) -> None:
    """A board that was built outranks the library, about the part that was on it."""
    chip = Line("U1", CHIP, cpl=(90, 0, 0))
    rc, v, _ = shop(td, [chip], proven(chip, 90))
    check("a placement that a built board proved stands, and that the library asks for another one is said",
          rc == 0 and v["rows"][0]["status"] == "proven" and "kept at +90" in v["accepted"][0] and "asks for +0" in v["accepted"][0], v)
    chip.cpl = (0, 0, 0)
    rc, v, _ = shop(td, [chip], proven(chip, 0))
    check("... and nothing is said where it asks for the same", rc == 0 and v["accepted"] == [], v)
    chip.cpl = (90, 0, 0)
    rc, v, _ = shop(td, [chip], proven(chip, 90, lcsc="C777"))
    check("... and proves nothing about another number: the entry is refused, and the part judged",
          rc == 1 and len(v["failures"]) == 2 and "is about C777, and the BOM has" in v["failures"][0]
          and "needs +0" in v["failures"][1], v["failures"])
    pads = re.search(r'pads = "(.*)"', proven(chip, 90))[0]
    rc, v, _ = shop(td, [chip], proven(chip, 90, "pads"))
    check("... nor does one that does not say which footprint was built, and the message has what to add",
          rc == 1 and len(v["failures"]) == 2 and f"does not say which footprint was built. When it is the one on the board now, "
          f"add {pads}" in v["failures"][0], v["failures"])
    # A diode with its cathode on the left was built. Then somebody took a footprint with it on the right.
    diode = Line("D1", TWO, record("SMA", TWO, {"1": "K", "2": "A"}, tags="Switching Diode"))
    check("a diode as it was built needs no names", shop(td, [diode], proven(diode, 0))[0] == 0)
    now = {"drawn from the other end": Line("D1", renamed(TWO, "2 1"), diode.theirs, lcsc=diode.lcsc),
           "with a pad a tenth further out": Line("D1", [TWO[0], ("2", 1.1, *TWO[1][2:])], diode.theirs, lcsc=diode.lcsc),
           "on the other side of the board": Line("D1", TWO, diode.theirs, lcsc=diode.lcsc, side="B")}
    for what, line in now.items():
        rc, v, _ = shop(td, [line], proven(diode, 0))
        check(f"... and its entry is refused when the footprint is {what}", rc == 1 and "A board that was built says nothing of "
              "another footprint" in v["failures"][0] and proven(line, 0).split('pads = "')[1][:6] in v["failures"][0], v["failures"])
    codes = [proven(line, 0).split('pads = "')[1][:6] for line in (
        diode, Line("D1", [("1", -1.001, 0.001, 2.0, 1.0), TWO[1]], diode.theirs), Line("D1", TWO, diode.theirs, rot=90))]
    check("... but not when it is turned, when its pads are of another size, or moved by a hair", len(set(codes)) == 1, codes)


def marks(td: Path) -> None:
    """A polarised part of which one side does not say which end is which: only
    a person can, by the mark on it."""
    # The fab's calls its ends 1 and 2, with the plus at 1. Ours has the minus there.
    tan = "Tantalum Capacitors"

    def tantalum(names: str = "- +", turn: float = 0, rot: float = 0, off: float = 0) -> Line:
        return Line("C1", TWO, record("CASE-B", turned(TWO, 0, off), tags=tan), names=names, rot=rot, cpl=(turn, 0, 0))
    cap = tantalum()
    file, turn = 'corrections_file = "off.json"\n', 'rot180 = ["C1"]\n'
    rc, v, _ = shop(td, [cap])
    as_it_is, half_round = tags(v)[0], tags(shop(td, [tantalum(turn=180)])[1])[0]
    check("a capacitor whose mark the library does not give is for a person to look at, as it is in the CPL",
          rc == 1 and "goes on ours at +0 or +180 degrees, and the CPL has +0" in v["failures"][0]
          and as_it_is.startswith("polarity ") and v["rows"][0]["by"] == "mark", v["failures"])
    rc, v, _ = shop(td, [cap], file + accept(as_it_is, cap), "--write-offsets")
    check("... accepted so, WRITE=1 leaves it so", v["failures"] == [] and v["file"] == {}, v)
    # Ours says it, theirs does not, and nothing there says that it is a polarised part.
    rc, v, _ = shop(td, [Line("D9", TWO, record("PKG", TWO), names="A K")])
    check("... and so is one of which only our side says it", rc == 1 and "JLC's PKG does not say which end is which" in v["failures"][0],
          v["failures"])
    seen = [tags(shop(td, [tantalum(turn=turn, rot=rot)])[1])[0] for rot, turn in ((90, 0), (90, 180), (270, 180))]
    check("the turn is counted from KiCad's angle, whatever that is",
          seen == [as_it_is, half_round, half_round] and as_it_is != half_round, (as_it_is, half_round, seen))
    cap = tantalum(turn=180)
    rc, v, _ = shop(td, [cap], turn + accept(half_round, cap))
    check("a person that found it back to front turns it, and accepts that", rc == 0 and v["rows"][0]["status"] == "ok", v["failures"])
    for entry in (accept(half_round, cap), ""):
        rc, v, _ = shop(td, [cap], file + turn + entry, "--write-offsets")
        check(f"... which WRITE=1 keeps{'' if entry else ', accepted or not yet'}", v["file"] == {"C1": {"rot": 180.0, "dx": 0.0, "dy": 0.0}},
              v["file"])
    rc, v, _ = shop(td, [cap], accept(as_it_is, cap))
    check("an entry for the one turn does not accept the other", rc == 1 and tags(v) == [half_round]
          and f"has {as_it_is.split()[1]}: what that was written for has changed" in v["failures"][0], v["failures"])
    other = {"when plus and minus have changed places in netlist.csv since": tantalum("+ -"),
             "when our lands are others": Line("C1", [(n, x * 1.2, *q) for n, x, *q in TWO], cap.theirs, names="- +"),
             "when the fab's are drawn from the other end": Line("C1", TWO, record("CASE-B", renamed(TWO, "2 1"), tags=tan), names="- +")}
    for what, line in other.items():
        rc, v, _ = shop(td, [line], accept(as_it_is, line))
        check(f"... nor {what}", rc == 1 and tags(v)[0].startswith("polarity ") and tags(v) != [as_it_is], v["failures"])
    # Several of one number. What our netlist calls their ends holds for all of them, and their nets for each alone.
    tagged = "Light Emitting Diodes (LED)"

    def lamp(ref: str, one: str, two: str, names: str = "", theirs: str = "K A", number: str = "C7") -> Line:
        """One whose pins are on these nets."""
        said = dict(zip("12", theirs.split()))
        return Line(ref, TWO, record("LED0603", TWO, said, tags=tagged), lcsc=number, names=names, nets={"1": one, "2": two})
    three = [("D1", "GND", "LIT_1"), ("D2", "GND", "LIT_2"), ("D3", "GND", "LIT_3")]
    check("lamps whose ends both sides name need nobody to look", shop(td, [lamp(*row, "K A") for row in three])[0] == 0)
    called = [lamp(*row, "K A", "") for row in three]
    rc, v, _ = shop(td, called)
    check("... and where the fab's names are missing it is one thing to look at, whatever nets each is on",
          rc == 1 and len(tags(v)) == 3 and len(set(tags(v))) == 1 and "name its ends" not in v["failures"][0]
          and shop(td, called, accept(tags(v)[0], called[0]))[0] == 0, v["failures"])
    turned_round = [*called[:2], lamp(*three[2], "A K", "")]
    rc, w, _ = shop(td, turned_round, accept(tags(v)[0], called[0]))
    check("... until one of them has its names the other way round", rc == 1 and len(w["failures"]) == 1
          and w["failures"][0].startswith("D3 "), w["failures"])
    bare = [lamp(*row) for row in three]
    rc, v, _ = shop(td, bare)
    each = tags(v)
    check("where ours are missing each lamp is one of its own, and the message says how to have it compared", len(set(each)) == 3
          and "netlist.csv does not say which end is which (name its ends A and K, or + and -, in netlist.csv, PinName, and it is "
          "compared by them); here 1 is on GND, 2 is on LIT_1. " in v["failures"][0], v["failures"])
    rc, v, _ = shop(td, bare, accept(each[0], bare[0]))
    check("... so that an entry for one does not accept the next", rc == 1 and tags(v) == each[1:], v["failures"])
    rc, v, _ = shop(td, [lamp(*row, "", "") for row in three])
    check("... and where both are, naming ours makes it one look for all", len(set(tags(v))) == 3
          and "PinName, and one look does for all parts of its number)" in v["failures"][0], v["failures"])
    side_by_side = [lamp(ref, "VIN", "GND") for ref in ("D1", "D2", "D3")]
    rc, v, _ = shop(td, side_by_side)
    check("those that lie side by side on the same two nets are one", len(set(tags(v))) == 1
          and shop(td, side_by_side, accept(tags(v)[0], side_by_side[0]))[0] == 0, v["failures"])
    rc, v, _ = shop(td, [*side_by_side[:2], lamp("D3", "GND", "VIN")], accept(tags(v)[0], side_by_side[0]))
    check("... until one of them is changed over", rc == 1 and len(v["failures"]) == 1 and v["failures"][0].startswith("D3 "), v["failures"])
    # Net names do not tell. The second of each of these two is in backwards, or may be. What is R lies beside them.
    for what, *nets in (("in a string, by the node that they share", "TOP UPPER", "LOWER UPPER", "TOP UPPER", "UPPER LOWER", "LOWER GND"),
                        ("with a return that sounds like a supply", "24V_RTN N1", "N2 GND"),
                        ("with a signal that does", "PWR_RED N1", "GND N2"),
                        ("used forwards and as a clamp", "BOOST VCC", "COIL 12V"),
                        ("with one net on the same pin", "GND LIT", "GND -5V")):
        pair = [lamp(f"D{i}", *two.split()) for i, two in enumerate(nets[:2], 1)]
        lines = [*pair, *(Line(f"R{i}", TWO, nets=dict(zip("12", two.split()))) for i, two in enumerate(nets[2:], 1))]
        got = tags(shop(td, lines)[1])
        rc, v, _ = shop(td, lines, accept(got[0], pair[0]))
        check(f"an entry for one does not accept another {what}", rc == 1 and len(got) == 2 and tags(v) == got[1:], v["failures"])
    rc, v, _ = shop(td, [tantalum(turn=90)], file, "--write-offsets")
    check("one that stands across the pads is refused, and WRITE=1 does not choose an end for it",
          rc == 1 and len(v["failures"]) == 1 and "Put the right one of these in [[fab.jlc.correction]]" in v["failures"][0]
          and tags(v) == [""] and v["file"] == {}, v)
    # The library's origin is off, too: that is measured, and the turn is left as it was.
    off = tantalum(turn=180, off=0.5)
    rc, v, _ = shop(td, [off], file + turn, "--write-offsets")
    check("an origin that is off is corrected at the turn that the part has", tags(v)[0].startswith("polarity ")
          and v["file"] == {"C1": {"rot": 180.0, "dx": 0.5, "dy": 0.0}}, v["file"])
    cap = tantalum()
    rc, v, _ = shop(td, [cap], proven(cap, 0))
    check("a built board says it too, and needs no other entry", rc == 0 and v["rows"][0]["status"] == "proven", v["failures"])
    cap = tantalum(turn=90)
    rc, v, _ = shop(td, [cap], proven(cap, 90))
    check("... also at a turn at which the library's footprint does not go on, and that is said", rc == 0 and [
        w in v["accepted"][i] for i, w in enumerate(("works one way round only", "kept at +90"))] == [True, True], v)
    cap = tantalum()
    cap.back = True
    rc, v, _ = shop(td, [cap], proven(cap, 0))
    check("... and on the back", rc == 0 and len(v["accepted"]) == 1 and "works one way round only" in v["accepted"][0], v)
    rc, v, _ = shop(td, [cap])
    check("on the back it is one part for a person, with the angle of either end", rc == 1 and not v["failures"]
          and "the angle would be 0 or 180, by the mark" in v["needs_person"][0], v)
    # One whose ends have names of their own. Both sides say them, one does, or none.
    def photo(names: str, theirs: str) -> Line:
        return Line("Q1", TWO, record("LAMP_L3.2", TWO, dict(zip("12", theirs.split())), tags="Phototransistors"), names=names)
    check("a collector and an emitter that both sides name need nobody to look", shop(td, [photo("C E", "COLLECTOR E")])[0] == 0)
    rc, v, _ = shop(td, [photo("E C", "C E")])
    check("... and are found when they have changed places", rc == 1 and len(v["failures"]) == 1 and tags(v)[0].startswith("pin_name "), v["failures"])
    rc, v, _ = shop(td, [photo("", "C E")])
    check("... where only the fab says them, it says which names to write", rc == 1 and tags(v)[0].startswith("polarity ")
          and "(name its ends C, E, as JLC does, in netlist.csv, PinName, and it is compared by them)" in v["failures"][0], v["failures"])
    rc, v, _ = shop(td, [photo("C E", "1 2")])
    check("... and where the fab does not, a person looks", rc == 1 and tags(v)[0].startswith("polarity "), v["failures"])
    tab = [("1", -2.0, 0, 1.0, 1.0), ("2", 1.0, 0, 3.0, 3.0)]
    rc, v, _ = shop(td, [Line("D1", tab, record("DPAK", tab, tags="Schottky Diodes"), names="A K")])
    check("a part whose pads fit one way only is not asked about", rc == 0, v["failures"])


def placements(td: Path) -> None:
    """What the CPL has to say."""
    con = record("CONN", turned(TWO, 180), tags="Wire To Board Connector")
    rc, v, _ = shop(td, [Line("J1", TWO, con)])
    check("a two-pin connector half a turn round is refused, with where it is and where it belongs", rc == 1 and
          "CPL has +0 deg at (10.000,20.000); JLC's footprint CONN needs +180 deg, origin (+0.000,+0.000) -> (10.000,20.000)"
          in v["failures"][0], v)
    shifted = record("USB", turned(CHIP, 90, 0.0, 0.76))
    rc, v, _ = shop(td, [Line("J1", CHIP, shifted, rot=90)])
    check("... and so is an origin that is off", rc == 1 and "origin (+0.000,-0.760)" in v["failures"][0]
          and "needs +270" in v["failures"][0], v.get("failures"))
    rc, v, _ = shop(td, [Line("J1", CHIP, shifted, rot=90, cpl=(270, 0, -0.76))])
    check("... until the CPL has both", rc == 0, v.get("failures"))
    rcs = [shop(td, [Line("U1", CHIP, cpl=(0, dx, dy))])[0] for dx, dy in ((0.012, -0.012), (0.018, 0.018), (0, 0.03))]
    check("a part at the right angle is right to 0.02 mm", rcs == [0, 1, 1], rcs)
    rcs = [shop(td, [Line("U1", CHIP, cpl=(turn, 0, 0))])[0] for turn in (0.005, 0.02)]
    check("... and one in the right place to a hundredth of a degree", rcs == [0, 1], rcs)

    # The far side of a connector: pads fit pad for pad, the body is over the board.
    side = [(*q, 0.8) for q in TWO]
    body = (-3, -1.5, 3, 6)
    line = Line("J1", side, record("SIDE", renamed(side, "2 1"), body=body), court=body)
    rc, v, _ = shop(td, [line])
    order = tags(v)[0]
    check("a side-entry connector numbered from the other end is refused", rc == 1 and len(v["failures"]) == 1
          and "another order (its 2 is on our 1" in v["failures"][0] and order.startswith("numbering "), v.get("failures"))
    rc, v, _ = shop(td, [line], accept(order, line))
    check("... and, once accepted, placed with its body where ours is", rc == 0 and v["rows"][0]["need"]["rot"] == 0, v)
    drawn = Line("J1", side, record("SIDE", turned(renamed(side, "2 1"), 180), body=(-3, -6, 3, 1.5)), court=body)
    rc, v, _ = shop(td, [drawn], accept(order, drawn))
    check("... whichever way round the library drew it", rc == 1 and "needs +180" in v["failures"][0], v)
    # One whose body is drawn on the other side, whatever the pads are called: three pins, not evenly spaced.
    odd = [("1", -2.0, 0, 1, 1), ("2", 0.0, 0, 1, 1), ("3", 3.0, 0, 1, 1)]
    over = Line("J1", odd, record("OVER", odd, body=(-3, -6, 4, 1)), court=(-3, -1, 4, 6))
    rc, v, _ = shop(td, [over])
    check("a body that the library has on the other side of the same pads is refused", rc == 1
          and "stands on the other side" in v["failures"][0] and tags(v)[0].startswith("numbering "), v["failures"])
    stands = tags(v)[0]
    rc, v, _ = shop(td, [over], accept(order, over))
    check("... also when another order of the numbers was accepted", rc == 1 and tags(v) == [stands] != [order], v["failures"])
    check("... and is accepted by itself", shop(td, [over], accept(stands, over))[0] == 0)
    rc, v, _ = shop(td, [line], proven(line, 0))
    check("a placement a built board proved needs no such entry", rc == 0 and any(
        x.startswith("proven:") and "order 7" in x for x in v["accepted"]), v)
    rc, v, _ = shop(td, [line], proven(line, 90))
    check("... and has to be the one in the CPL", rc == 1 and "says +90" in v["failures"][0]
          and "make export" in v["failures"][0], v)
    small = Line("U1", CHIP, record("SO-8", [(*q[:3], 3.0, 1.2) for q in CHIP], PINS), names=" ".join(PINS.values()))
    rc, v, _ = shop(td, [small], proven(small, 0))
    check("... and proves nothing about the size of the pads", rc == 1 and "out of proportion" in v["failures"][0], v)
    under = Line("U1", CHIP, side="B")
    rc, v, _ = shop(td, [under], proven(under, 0))
    check("... and is what a part on the back needs", rc == 0 and v["rows"][0]["status"] == "proven", v)

    # Four pins under two numbers: a push button goes on either way.
    pads = [("1", -3, 2, 1, 1), ("1", 3, 2, 1, 1), ("2", -3, -2, 1, 1), ("2", 3, -2, 1, 1)]
    same = record("SW", [("1", -3, 2, 1, 1), ("2", 3, 2, 1, 1), ("3", -3, -2, 1, 1), ("4", 3, -2, 1, 1)])
    rcs = [shop(td, [Line("SW1", pads, same, cpl=(turn, 0, 0))])[0] for turn in (0, 90, 180)]
    check("a part that goes on two ways is right both ways and wrong between them", rcs == [0, 1, 0], rcs)
    needs = [shop(td, [Line("SW1", pads, same, rot=90, cpl=(turn, 0, 0))], 'corrections_file = "off.json"\n',
                  offsets={"SW1": {"rot": 90}})[1]["rows"][0]["need"]["rot"] for turn in (0, 180)]
    check("... and where the corrections ask for neither, it needs the one that the CPL has", needs == [0, 180], needs)
    # The library's drawing is a hair nearer to ours half a turn round. The numbers say that it goes on as it is.
    legs = [("1", -0.96, 1, .5, .5), ("2", -1, -1, .5, .5), ("3", 1, -1, .5, .5), ("4", 1, 1, .5, .5)]
    hair = [("1", -1, 1, .5, .5), ("2", -1, -1, .5, .5), ("3", 0.96, -1, .5, .5), ("4", 1, 1, .5, .5)]
    rc, v, _ = shop(td, [Line("U1", legs, record("QFN", hair))])
    check("a part that goes on by its numbers does, though another way round fits a hair better", rc == 0, v["failures"])
    # Two pegs, one of them thick, and the library counts from the other end.
    row = [(*q, 0.9) for q in ROW]
    ours = [(-3, 2, 1.0), (3, 2, 1.6)]
    keyed = Line("J1", row, record("KEYED", renamed(row, "4 3 2 1"), holes=ours), holes=ours)
    rc, v, _ = shop(td, [keyed])
    check("a connector whose pegs go in one way is numbered from the other end, when its numbers want it the other way",
          rc == 1 and len(v["failures"]) == 1 and "another order" in v["failures"][0], v["failures"])
    # Neither by its numbers nor by its pads: it goes on the pads in another order, and then not in the holes,
    # or with its body on the other side.
    odd = [("1", -2.0, 0, 1, 1), ("2", 0.0, 0, 1, 1), ("3", 3.0, 0, 1, 1)]
    for what, line in (
            ("a peg that we have no hole for", Line("J1", odd, record("X", renamed(odd, "2 1 3"), holes=[(0, 3, 1)]))),
            ("a body on the other side", Line("J1", odd, record("X", renamed(odd, "2 1 3"), body=(-3, -6, 4, 1)), court=(-3, -1, 4, 6)))):
        rc, v, _ = shop(td, [line])
        check(f"pads in another order and {what} are another package", rc == 1 and "does not go on" in v["failures"][0]
              and "[package" in v["failures"][0], v["failures"])
    # Our lands are narrow and the library's wide, and one of them is drawn far out: no lead's middle is on ours.
    thin = [("1", -1, 0, .4, 1), ("2", 1, 0, .4, 1)]
    rc, v, _ = shop(td, [Line("U1", thin, record("WIDE", [("1", -1.5, 0, 1, 1), ("2", 1, 0, 1, 1)]))])
    check("a part with our numbers in our order is not called numbered in another", rc == 1 and len(v["failures"]) == 1
          and "[package" in v["failures"][0], v["failures"])
    rc, v, _ = shop(td, [Line("R1", TWO, record("R1206", [(n, x * 1.7, *q) for n, x, *q in TWO]), footprint="R_0603_1608Metric")])
    check("a part of another size that does not go on either is one finding", rc == 1 and len(v["failures"]) == 1
          and "1206 part" in v["failures"][0], v["failures"])

    rc, v, said = shop(td, [Line("U1", [("", *q[1:]) for q in ROW], record("X", ROW)), Line("U2", CHIP)])
    check("a part of ours without pad numbers is for a person, not a crash",
          rc == 1 and v and not v["failures"] and "no numbered pad" in v["needs_person"][0], v or said[-600:])
    rc, v, _ = shop(td, [Line("U1", CHIP, side="B"), Line("U2", CHIP, side="B", rot=90, cpl=(0, 0.3, 0.4))])
    check("a bottom-side part is for a person", rc == 1 and "bottom-side" in v["needs_person"][0] and not v["failures"], v)
    check("... who is told how far off it is", ["0.00 mm from there" in v["needs_person"][0], "0.50 mm from there" in v["needs_person"][1]]
          == [True, True], v["needs_person"])


def files(td: Path) -> None:
    """The BOM and the CPL as files."""
    lines = [Line("R1", TWO, comment="10k", sells="10kΩ"), Line("R2", TWO, comment="1k", sells="1kΩ")]
    rc, v, said = shop(td, lines, bom=lambda rows: [*rows, ["1k", "R1 R9", "x", rows[1][3]]])
    check("a part on two lines of the BOM is refused", rc != 0 and not v and "R1 (line 2 and line 4)" in said, said[-400:])
    rc, v, _ = shop(td, lines, bom=lambda rows: [[*rows[0][:3], ""], [*rows[1][:3], "25804"]])
    check("a line without a number of the fab's is refused, and one with another shop's",
          rc == 1 and any("no LCSC number" in f for f in v["failures"]) and any("'25804'" in f for f in v["failures"]), v)
    rc, v, _ = shop(td, lines, cpl=lambda rows: [*rows, rows[0]])
    check("a part on two lines of the CPL is refused", rc == 1 and "more than one line" in v["failures"][0], v)
    rc, v, _ = shop(td, lines, cpl=lambda rows: [*rows, ["R7", *rows[0][1:]]])
    check("a part in the CPL and in no line of the BOM is refused", rc == 1 and "R7" in v["failures"][0], v)
    for what, kw in (("the CPL", {"cpl": lambda rows: rows[1:]}), ("KiCad's own positions", {"raw": lambda rows: rows[1:]}),
                     ("the board", {"bom": lambda rows: [[rows[0][0], "R1 R8", *rows[0][2:]], rows[1]],
                                    "cpl": lambda rows: [*rows, ["R8", *rows[0][1:]]], "raw": lambda rows: [*rows, ["R8", *rows[0][1:]]]})):
        rc, v, said = shop(td, lines, **kw)
        check(f"a part in the BOM that is not in {what} is refused", rc == 1 and len(v.get("failures", ())) == 1
              and "in the BOM but not on the board / in the CPL" in v["failures"][0], v.get("failures") or said[-600:])
    rc, v, said = shop(td, [Line("U1", CHIP, {"result": None})])
    check("a number for which the library has no footprint is for a person", rc == 1 and not v.get("failures")
          and "no footprint in JLC's library" in v["needs_person"][0], v or said[-600:])
    check("... and what is said of parts on the back is said where there is one", "not judged, on purpose" not in said
          and "WRONG:" not in said and "not judged, on purpose" in shop(td, [lines[0], Line("U1", CHIP, side="B")])[2], said[-600:])
    rc, v, _ = shop(td, lines, cpl=lambda rows: [[*rows[0][:6], "bottom"], rows[1]])
    check("a part on the wrong side in the CPL is refused", rc == 1 and "on the top" in v["failures"][0], v)
    rc, v, _ = shop(td, lines, bom=lambda rows: [["10kOhm", *rows[0][1:]], ["USB 2.0 cable", *rows[1][1:]]])
    check("a line in which nothing can be held to the part is named, to compare by hand", rc == 0 and any(
        "Compare them by hand: R2" in n and "'USB 2.0 cable' is ACME-1" in n for n in v["notes"]), v["notes"])
    chips = [Line("U1", ROW, comment="AC8574", part="AC8574AT/3,518"), Line("U2", ROW, comment="AC4051", part="AC4051", lcsc="C9")]
    rc, v, _ = shop(td, chips)
    check("... and so is one that has only the start of the part's number", rc == 0 and [
        "'AC8574' is AC8574AT/3,518" in n and "U2" not in n for n in v["notes"] if "only the start" in n] == [True], v["notes"])

    mine = "Comment,Designator,Footprint,LCSC Part #\n10k,R1,x,C1\n"
    stamp = json.dumps({"bom": {"name": "bom.csv", "sha256": hashlib.sha256(mine.encode()).hexdigest()}})
    rc, v, said = shop(td, lines, more={"bom.csv": mine, "fab/source.json": stamp})
    check("a package that was made from the BOM as it is now is judged", rc == 0, v or said)
    rc, v, said = shop(td, lines, more={"bom.csv": mine.replace("10k", "11k"), "fab/source.json": stamp})
    check("a BOM edited since the export is said, and the old lines are not judged",
          rc != 0 and not v and "bom.csv has changed since the export" in said and "make export" in said, said)
    with tempfile.TemporaryDirectory() as t:
        cpl = Path(t) / "x_CPL.csv"
        cpl.write_text("Designator,Mid X,Mid Y,Rotation,Layer\nR1,1,2,0,top\n", encoding="utf-8-sig")
        check("a CPL that a spreadsheet saved, with a mark before its first name, is read", list(a.cpl_rows(cpl)[0]) == ["R1"])
        cpl.write_text("Designator;Mid X;Mid Y;Rotation;Layer\nR1;1;2;0;top\n")
        try:
            said = str(a.cpl_rows(cpl))
        except a.AssemblyConfigError as exc:
            said = str(exc)
        check("... and one with other columns is refused by name", "no 'Designator' and no 'Mid X'" in said, said)


POS = """Ref,Val,Package,PosX,PosY,Rot,Side
"FID1","Fiducial","Fiducial_1mm",3.000000,3.000000,0.000000,top
"J1","0.1" header, 2 pins","PinHeader_1x02",10.000000,20.000000,90.000000,top
"R1","10k","R_0603_1608Metric",12.500000,8.000000,0.000000,top
"U1","ACME-1","SOIC-8",30.000000,20.000000,180.000000,bottom
"""
BOM = ('10k,R1,0603,C1', '"0.1"" header, 2 pins",J1,HDR,C2', 'ACME-1,U1,SO8,C3')


def export(td: Path, toml: str = "", bom=BOM, more: str = "", offsets: dict | None = None) -> tuple | str:
    """(BOM rows, CPL rows, KiCad's own rows, warnings) of the exporter's
    assembly step, or what it refused with. `more` are parts of the board and
    of netlist.csv that KiCad's position file does not have."""
    root = Path(tempfile.mkdtemp(dir=td))
    (root / "fab").mkdir()
    (root / "bom.csv").write_text("\n".join(["Comment,Designator,Footprint,LCSC Part #", *bom]) + "\n")
    if offsets is not None:
        (root / "off.json").write_text(json.dumps(offsets))
    parts, said = {"J1", "R1", "U1", *more.split()}, io.StringIO()
    try:
        with contextlib.redirect_stderr(said):
            files, fitted, warnings = export_fab.assembly_files(
                tomllib.loads('[fab.jlc]\nbom_csv = "bom.csv"\n' + toml), root, root / "fab" / "jlcpcb", "b", POS,
                parts | {"FID1"}, parts)
    except SystemExit:
        left = [f for f in root.rglob("*.csv") if f.name != "bom.csv"]
        return said.getvalue() + (f" but wrote {left}" if left else "")
    assert fitted == {"J1", "R1", "U1"} and [f.name for f in files] == ["b_BOM.csv", "b_CPL.csv"]
    return (*([*csv.reader(open(f, newline="", encoding="utf-8"))][1:]
              for f in (*files, root / "build" / "CPL.kicad.csv")), warnings)


def exported(td: Path) -> None:
    """The two files that the exporter writes, from KiCad's position file."""
    bom, cpl, raw, warnings = export(td)
    check("a value with quotes and a comma in it stays one field, in both files",
          bom[1] == ['0.1" header, 2 pins', "J1", "HDR", "C2"]
          and cpl[0] == ["J1", '0.1" header, 2 pins', "PinHeader_1x02", "10.000000", "20.000000", "90", "top"],
          f"{bom} {cpl}")
    check("... and marks are not in the order", [r[0] for r in cpl] == ["J1", "R1", "U1"] and raw == cpl
          and not warnings, warnings)
    _bom, cpl, raw, _w = export(td, '[[fab.jlc.correction]]\nref = "J1"\nrotation = 180\ndx = 1.0\n')
    check("a correction turns with the part, and KiCad's own row is kept",
          cpl[0][3:6] == ["10.000000", "21.000000", "270"] and raw[0][3:6] == ["10.000000", "20.000000", "90"], cpl)

    toml = 'corrections_file = "off.json"\n'
    _bom, cpl, _raw, warnings = export(td, toml, offsets={"R1": {"rot": 90}, "U1": {"rot": 90}, "R9": {"rot": 180}})
    check("measured rows for a part on the back or one that is gone are not applied, and that is said",
          [r[5] for r in cpl] == ["90", "90", "180"] and any("U1" in w and "bottom" in w for w in warnings)
          and any("R9" in w and "ignored" in w for w in warnings), f"{cpl} {warnings}")
    for what, want, warnings in (
            ("a file of corrections that is not there yet", "off.json, which is not there", export(td, toml)[3]),
            ("a line without a part number", "no part number of JLCPCB's (C and digits) for J1, U1",
             export(td, bom=("10k,R1,0603,C1", "hdr,J1,H,", "x,U1,S,25804"))[3])):
        check(f"{what} is said", any(want in w for w in warnings), warnings)

    by_hand = '[[fab.jlc.not_assembled]]\nref = "{}"\nreason = "by hand"\n'
    for what, want, said in (
            ("a part on the board and not in the BOM", "on the board but not in bom.csv: R1", export(td, bom=BOM[1:])),
            ("... nor in KiCad's position file", "on the board but not in bom.csv: TP1", export(td, more="TP1")),
            ("a part in the BOM that KiCad leaves out", "lists TP1, and KiCad leaves them out of its position file",
             export(td, bom=(*BOM, "x,TP1,h,C2"), more="TP1")),
            ("a line of the BOM for a part that is not there", "lists R7, and the board has no such part",
             export(td, bom=(*BOM, "x,R7,h,C2"))),
            ("a part marked dnp that is in the BOM", "lists R1, marked dnp", export(td, "[parts.R1]\ndnp = true\n")),
            ("a correction for a part that is not in the BOM", "place R11, not in bom.csv", export(td, 'rot180 = ["R11"]\n')),
            ("a part fitted by hand that is in the BOM", "names R1: a part that bom.csv lists", export(td, by_hand.format("R1"))),
            ("... or neither there nor on the board", "names R8: a part that", export(td, by_hand.format("R8")))):
        check(f"refused, with nothing written: {what}",
              isinstance(said, str) and want in said and "; " not in said and "but wrote" not in said, said)
    check("a test point in the netlist, listed as not assembled, stops nothing",
          isinstance(export(td, by_hand.format("TP1"), more="TP1"), tuple))
    built = '[[fab.jlc.proven]]\nref = "R1"\nlcsc = "{}"\nrotation = 0\nreason = "order 7"\n'
    said = export(td, built.format("C9"))
    check("a proven placement of another part number than the BOM's is refused", isinstance(said, str)
          and "is about C9, and the BOM has C1" in said and "but wrote" not in said, said)
    check("... and one of that number is taken", isinstance(export(td, built.format("C1")), tuple))
    said = export(td, bom=(*BOM, "4k7,,0603,C9"))
    check("a line with a part number and no part is refused, with its number", isinstance(said, str)
          and "line 5 (C9) has a part number and no Designator" in said, said)
    check("... and an empty one is not", isinstance(export(td, bom=(*BOM, ",,,", "total 3 parts,,,")), tuple))
    inside = Path("fab/jlcpcb/mine_BOM.csv")
    check("a BOM where the export deletes such files is refused, and one beside it is not",
          "make export` deletes" in (a.overwritten(td / inside, td / "fab") or "")
          and a.overwritten(td / "fab" / "jlcpcb" / "mine.csv", td / "fab") is None
          and a.overwritten(td / "mine_BOM.csv", td / "fab") is None)
    said = export(td, by_hand.format("HS1"), bom=(*BOM, "Heat sink,HS1,-,"))
    check("a line that is no part of the board, a heat sink, stays out of the fab's BOM, where that names it",
          isinstance(said, tuple) and [r[1] for r in said[0]] == [r[1] for r in export(td)[0]] and not said[3], said)


def remarks(td: Path) -> None:
    """What is only worth saying, and is not said of every part."""
    def notes(*lines: Line, toml: str = "") -> list[str]:
        rc, v, said = shop(td, list(lines), toml)
        return v["notes"] if rc == 0 else [f"exit {rc}", said[-900:]]
    names = "IN GND OUT EN"
    pins = dict(zip("1234", names.split()))
    plain = notes(Line("U1", ROW, record("SIP", ROW, pins), names=names))
    check("a part that is as the library has it needs no remark", plain == ["pin names compared on 1 of 1 part(s)"], plain)
    held = [("MP", -4, 2, 1, 2), ("MP", 4, 2, 1, 2)]
    wide = [("1", -1.905, 0.2, 0.6, 1.5), *ROW[1:3], ("4", 1.905, -0.2, 0.6, 1.5)]
    pegs = [(0, -3, 1.0)]
    for what, line, words in (
            ("pads that hold a part down have other numbers in every library",
             Line("U1", [*ROW, *held], record("SIP", [*ROW, *renamed(held, "5 6")], pins), names=names),
             "mechanical pad(s) MP are not called that in JLC's SIP, which has 5, 6"),
            ("a land of ours for two pads of the fab's",
             Line("U1", [*ROW[:3], ("4", 2.0, 0, 1.0, 1.5)], record("SIP", [*ROW, ("9", 2.3, 0, 0.2, 1.5)], pins), names=names),
             "ours only [], theirs only ['9']"),
            ("a part that its pegs place", Line("U1", ROW, record("SIP", turned(ROW, 0, 0.1), pins, holes=pegs), names=names, holes=pegs),
             "its pads alone would have put it 0.10 mm away"),
            ("a hole of ours that no peg goes in", Line("U1", ROW, record("SIP", ROW, pins), names=names, holes=pegs),
             "has 1 locating hole(s), JLC's SIP 0"),
            ("pads that are drawn elsewhere, and still go on", Line("U1", ROW, record("SIP", wide, pins), names=names),
             "by up to 0.20 mm")):
        said = notes(line)
        check(f"said: {what}", len(said) == 2 and words in said[0], said)
    con = notes(Line("J1", TWO, record("CONN", TWO, {"1": "VBUS", "2": "GND"}, tags="USB Connectors"), names="VBUS GND"))
    check("a connector whose pins both sides name is compared like any other part", con == plain, con)
    loose = notes(Line("U1", [*ROW, ("", 0, 3, 1, 1)], record("SIP", ROW, pins), names=names))
    check("a pad of ours without a number, beside others that have one, is no reason not to look", loose == plain, loose)
    way = notes(Line("SW1", [("1", -3, 0, 1, 1), ("1", 3, 0, 1, 1)], record("SW", [("1", -3, 0, 1, 1), ("2", 3, 0, 1, 1)])))
    check("said: that a part goes on either way", any("goes on ours at +0 or +180 degrees, and nothing in it says which" in n
                                                      for n in way), way)
    ends = [notes(Line("X1", TWO, record("PKG", TWO, tags=kind))) for kind in ("Speakers", "Resistors", "Spring Terminal", "")]
    check("said: that nobody knows whether a part with two pads goes on either way, of a kind that nothing here knows",
          [any("no name tells its two ends apart" in n for n in some) for some in ends] == [True, False, False, True]
          and "JLC files PKG under 'Speakers', and" in ends[0][0] and "under 'no kind of part', and" in ends[3][0], ends)
    quiet = notes(Line("U1", ROW), Line("U2", TWO))
    check("a part with three pins and no names on one side is named, one with two is not",
          any("not one of U1, where the names of one side say nothing" in n and "U2" not in n for n in quiet), quiet)
    some = notes(pinned(ROW, "IN GND A7 EN", "IN GND B7 EN"), Line("U2", ROW, record("SIP", ROW, pins), names=names))
    check("... and so are the pins of one that could not be compared, beside others that were",
          some == ["pin names compared on 2 of 2 part(s), but not every one of U1 (3)"], some)


def writing(td: Path) -> None:
    """--write-offsets, and the lists that are read back."""
    toml = 'corrections_file = "off.json"\nrot180 = ["R1", "J1"]\n'
    res = Line("R1", TWO, comment="10k", sells="10kΩ", cpl=(180, 0, 0))
    con = Line("J1", TWO, record("CONN", turned(TWO, 180), tags="Wire To Board Connector"))
    far = Line("U1", CHIP, record("SO-8W", [(n, x * 1.5, *q) for n, x, *q in CHIP]))
    rc, v, _ = shop(td, [res, con, far], toml, "--write-offsets", "--no-stock", offsets={"J1": {"rot": 0, "dx": 0, "dy": 0}})
    check("a half turn that rot180 asks for in vain is written off, and a part that does not fit is left out",
          v["file"] == {"R1": {"rot": 0.0, "dx": 0.0, "dy": 0.0}, "J1": {"rot": 180.0, "dx": 0.0, "dy": 0.0}}, v.get("file"))
    beside = [Line(ref, CHIP, record("SO-8", turned(CHIP, 0, 0.0, off))) for ref, off in (("U1", 0.3), ("U2", 0.04))]
    rc, v, _ = shop(td, beside, toml.replace('"R1", "J1"', ""), "--write-offsets")
    check("a part that only stands beside its place is written, and one that is a hair off is not",
          v["file"] == {"U1": {"rot": 0.0, "dx": 0.0, "dy": -0.3}}, v["file"])
    hand = '[[fab.jlc.correction]]\nref = "J1"\nrotation = 90\n'
    rc, v, said = shop(td, [Line("J1", TWO, con.theirs, cpl=(90, 0, 0))], toml.replace('"R1", ', "") + hand)
    check("a correction by hand that is wrong is named: WRITE=1 leaves it alone",
          rc == 1 and "entry says otherwise" in v["failures"][0] and "make assembly WRITE=1" not in said, v)
    rc, v, said = shop(td, [Line("J1", TWO, con.theirs)], toml.replace('"R1", "J1"', "") + hand.replace("90", "180"))
    check("... and not where it is right, and only the CPL is from before", rc == 1 and "needs +180" in v["failures"][0]
          and "entry says" not in v["failures"][0], v)
    rc, v, said = shop(td, [Line("J1", TWO, con.theirs)])
    check("... for the others the report names the command that measures them", "1 of those are placements" in said
          and "make assembly WRITE=1" in said and "add  corrections_file" in said, said[-900:])


def supply(td: Path) -> None:
    """Stock comes and goes: too little is said, and does not make a board wrong."""
    few = Line("R1", TWO, comment="10k", sells="10kΩ", stock=7)
    rc, v, said = shop(td, [few], "", "--boards", "8")
    check("too few in stock is a warning, in the verdict too", rc == 0 and v["passed"] and "stock 7, 8 boards need 8" in v["short"][0]
          and "not enough in stock" in said, v)
    check("... which has what the parts service said of each number", [(s["lcsc"], s["per_board"], s["stock"]) for s in v["stock"]]
          == [(few.lcsc, 1, 7)], v["stock"])
    rc, v, _ = shop(td, [Line("R1", TWO, comment="10k", sells="10kΩ")], "", "--no-stock")
    check("a verdict that did not ask for the stock does not pass", rc == 1 and not v["passed"] and not v["stock_checked"]
          and not v["failures"] and not v["needs_person"], v)
    entries = accept("stock", few) + accept("value", few)
    rc, v, _ = shop(td, [few], entries, "--no-stock")
    check("... and does not call an entry stale that only the parts service can match", not v["failures"] and not any(
        "matched nothing" in n for n in v["notes"]), v)
    gone = Line("U1", CHIP, stock=None)
    rc, v, said = shop(td, [gone], "", "--offline", more={f"build/easyeda/{gone.lcsc}.json": json.dumps(gone.theirs)})
    check("offline nobody is asked for the stock", rc == 1 and not v["stock_checked"] and v["failures"] == [], v or said[-600:])
    rc, v, said = shop(td, [gone], "", "--offline")
    check("... and a part whose record is not kept stops it", rc != 0 and not v and "--offline was given" in said, said[-600:])
    rc, v, said = shop(td, [gone])
    check("a number that is not in the assembly library is in the table too", "NOT IN JLC'S ASSEMBLY LIBRARY" in said, said[-900:])
    twin = Line("R2", TWO, comment="10k", sells="10kΩ", stock=7, lcsc=few.lcsc)
    rc, v, _ = shop(td, [few, twin], "", "--boards", "4")
    check("one number on two lines is counted together", "4 boards need 8" in (v["short"] or [""])[0], v)
    rc, v, _ = shop(td, [few], accept("stock", few, True), "--boards", "8")
    check("... which an entry accepts, by the part too", rc == 0 and not v["short"] and "looked at" in v["accepted"][0], v)
    back = Line("R1", TWO, comment="10k", sells="10kΩ")
    rc, v, _ = shop(td, [back], accept("stock", back))
    check("an entry about stock that is back is not a stale one", rc == 0 and any("today" in n for n in v["notes"]), v)
    rc, v, _ = shop(td, [back], accept("lands 000000", back))
    check("... any other that matches nothing is", rc == 1 and "stale" in v["failures"][0], v)


def symbols(td: Path) -> None:
    """Pin names the netlist does not give come from the symbol in the schematic."""
    def sch(lib: str, ref: str, *names: str) -> str:
        pins = " ".join(f'(pin passive line (at 0 0 0) (name "{n}") (number "{i}"))' for i, n in enumerate(names, 1))
        return (f'(kicad_sch (lib_symbols (symbol "{lib}" (symbol "X_1_1" {pins}))) (symbol (lib_id "{lib}") (at 1 1 0)'
                f' (property "Reference" "{ref}" (at 0 0 0))))')
    diode = Line("D1", TWO, record("SMA", renamed(TWO, "2 1"), {"1": "A", "2": "K"}, tags="Switching Diode"))
    rc, v, _ = shop(td, [diode], schematic=sch("Device:D", "D1", "K", "A"))
    check("a stock symbol says which end of a diode is which", rc == 0 and v["rows"][0]["by"] == "polarity"
          and v["rows"][0]["need"]["rot"] == 0, v)
    rc, v, _ = shop(td, [diode], schematic=sch("Device:D", "D1", "A", "K"))
    check("... and that it would go on back to front", rc == 1 and "needs +180" in v["failures"][0], v)
    diode.names = ["K", "A"]
    rc, v, _ = shop(td, [diode], schematic=sch("Device:D", "D1", "A", "K"))
    check("a name in netlist.csv comes before the symbol's", rc == 0, v)
    rc, v, _ = shop(td, [Line("U1", ROW)])
    check("a part none of whose pins could be compared by name is said", any("not one of U1, where the names" in n for n in v["notes"]),
          v["notes"])
    fet = Line("Q1", SOT, record("SOT-23", SOT, dict(zip("123", "GSD")), tags="MOSFETs"))
    rc, v, _ = shop(td, [fet], schematic=sch("Transistor_FET:Q_NMOS_GDS", "Q1", "G", "D", "S"))
    check("a transistor whose symbol of KiCad's has drain and source the other way round is refused", rc == 1
          and tags(v)[0].startswith("pin_name ") and "(2: ours 'D', JLC 'S', with 'D' on 3, 3: ours 'S', JLC 'D', with 'S' on 2)"
          in v["failures"][0], v)
    rc, v, _ = shop(td, [fet], schematic=sch("Transistor_FET:Q_NMOS_GSD", "Q1", "G", "S", "D"))
    check("... and one that has them so is not", rc == 0 and not any("other names" in n for n in v["notes"]), v)

    bus, theirs = "A0 A1 A2 A3", dict(zip("1234", ("A1", "A2", "A3", "A4")))
    rc, v, _ = shop(td, [Line("U1", ROW, record("ROW", ROW, theirs))], schematic=sch("74xx:BUS", "U1", *bus.split()))
    check("a symbol of KiCad's that counts from 0 goes with a fab's that counts from 1", rc == 0 and not any(
        "other names" in n for n in v["notes"]), v)
    for there, ok in (("A4 A3 A2 A1 B1 B2 B3 B4", True), ("A4 A3 A2 A1 B4 B3 B2 B1", False)):
        rc, v, _ = shop(td, [Line("U1", CHIP, record("CHIP", CHIP, dict(zip("12345678", there.split()))))],
                        schematic=sch("74xx:BUS", "U1", *bus.split(), "B3", "B2", "B1", "B0"))
        check(f"... and {'' if ok else 'not '}with one that counts {'both its rows' if ok else 'its inputs alone'} from the other end",
              rc == (0 if ok else 1) and any("other names" in n for n in v["notes"]) == ok, v)
    rc, v, _ = shop(td, [Line("U1", ROW, record("ROW", ROW, dict(zip("1234", ("IN", "GND", "FB", "OUT")))), names="IN GND NC OUT",
                              nets={"3": "NC"})])
    check("a pin that is NC in netlist.csv and FB at the fab is said", rc == 0 and any(
        "U1: called NC here and left open, and at JLC it is 3: FB" in n for n in v["notes"]), v)
    turned_round = Line("Y1", ROW, record("XTAL", ROW, dict(zip("1234", ("OSC2", "GND", "OSC1", "GND"))), tags="Crystals"),
                        names="XIN GND XOUT GND")
    rc, v, _ = shop(td, [turned_round])
    check("a crystal is no other part for the end that comes first", rc == 0, v["failures"])
    turned_round.names = "XIN XOUT GND GND".split()
    rc, v, _ = shop(td, [turned_round])
    check("... but for the case on one of its ends", rc == 1 and tags(v)[0].startswith("pin_name "), v["failures"])

    # A crystal: KiCad's symbol calls its case G, the library GND.
    xtal = Line("Y1", ROW, record("XTAL", ROW, dict(zip("1234", ("OSC1", "GND", "OSC2", "GND")))))
    rc, v, _ = shop(td, [xtal], schematic=sch("Device:Crystal", "Y1", "1", "G", "3", "G"))
    check("KiCad's own name for a pin is no fault, and that it differs is said",
          rc == 0 and any("Y1: KiCad's symbol has other names" in n and "'G'" in n for n in v["notes"]), v)
    drawn = sch("Mine:XTAL", "Y1", "1", "G", "3", "G")
    rc, v, _ = shop(td, [xtal], '[libs]\nname = "Mine"\n', schematic=drawn)
    check("... that of a symbol of yours is", rc == 1 and tags(v)[0].startswith("pin_name ")
          and "(2: ours 'G', JLC 'GND', 4: ours 'G', JLC 'GND')" in v["failures"][0], v["failures"])
    rc, v, _ = shop(td, [xtal], '[libs]\nname = "b"\nsymbol_dirs = ["syms"]\n', schematic=drawn, more={"syms/Mine.kicad_sym": ""})
    check("... also from a library in a folder beside board.toml", rc == 1 and "'G'" in v["failures"][0], v["failures"])
    xtal.names = ["", "GND", "", "CASE"]
    rc, v, _ = shop(td, [xtal], schematic=sch("Device:Crystal", "Y1", "1", "G", "3", "G"))
    check("... and one that netlist.csv gives", rc == 1 and tags(v)[0].startswith("pin_name ")
          and "(4: ours 'CASE', JLC 'GND')" in v["failures"][0], v["failures"])


CASES = (sizes, corrections, turns_with_the_part, no_connects, lying, limits, written, names, values, records, asking,
         verdict_is_about, package_gate)
SHOPS = (exported, right, wrong_parts, ledger, built, marks, placements, files, remarks, writing, supply, symbols)


def main() -> int:
    for case in CASES:
        case()
    with tempfile.TemporaryDirectory() as td:
        for case in SHOPS:
            case(Path(td))
    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
