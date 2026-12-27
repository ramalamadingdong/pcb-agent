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
import json
import math
import os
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
import assembly_check as ac  # noqa: E402
import export_fab  # noqa: E402
import validate_gerbers as vg  # noqa: E402
from _boardtext import Board, Pad, Part  # noqa: E402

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
          fp.land_sizes(pads(("1", -1, 0, 0.9, 1.6), ("2", 1, 0, 1.3, 2.4)), fab, 0) == [])
    half = fp.land_sizes(pads(("1", -1, 0, 0.5, 1.0), ("2", 1, 0, 1.0, 2.0)), fab, 0)
    check("a pad at half length and width is named", len(half) == 1 and "pad 1" in half[0], str(half))
    check("a pad at twice length and width is named",
          len(fp.land_sizes(pads(("1", -1, 0, 2.0, 4.0)), fab, 0)) == 1)
    check("sizes are compared after the quarter turn between the two footprints",
          fp.land_sizes(pads(("1", 0, -1, 2.0, 1.0), ("2", 0, 1, 2.0, 1.0)), fab, 90) == [])
    check("a custom pad, whose size is only its anchor's, is not compared",
          fp.land_sizes([dict(pads(("1", -1, 0, 0.1, 0.1))[0], custom=True)], fab, 0) == [])
    slot = [dict(fab[0], hole=(1.0, 2.0))]
    check("a slot takes a pin as thick and as long as the fab's, give or take a tenth",
          fp.pin_holes([dict(fab[0], hole=(0.95, 1.8))], slot) == []
          and "1.00 x 2.00" in fp.pin_holes([dict(fab[0], hole=(0.7, 2.0))], slot)[0]
          and "1.00 x 2.00" in fp.pin_holes([dict(fab[0], hole=(1.0, 1.5))], slot)[0])
    check("a hole of 0.3 mm is a via under a thermal pad, not a pin's", fp.pin_holes(fab, [dict(fab[0], hole=(0.3, 0.3))]) == [])
    names = {"R_0603_1608Metric": "0603", "C0402": "0402", "LED0603-RD": "0603", "Lib:R_0805_2012Metric": "0805",
             "0201": "0201", "CAP-SMD_L3.2-W1.6-0603": None, "SOT-23-3": None, "R06031": None}
    check("a chip size is read where a name begins with it", {n: fp.chip_size(n) for n in names} == names,
          {n: fp.chip_size(n) for n in names})
    check("a number several pads share is not compared",
          fp.land_sizes(pads(("1", -1, 0, 0.1, 0.1), ("1", -1, 1, 0.1, 0.1)), fab, 0) == [])


def corrections() -> None:
    """The sources of a correction, and which one wins."""
    with tempfile.TemporaryDirectory() as td:
        (Path(td) / "off.json").write_text(json.dumps(
            {"U4": {"rot": 270, "dx": 0, "dy": 0}, "J3": {"rot": 270, "dx": -0.762, "dy": 0},
             "J1": {"rot": 0, "dx": 0, "dy": 1.27}, "Q1": {"rot": 180, "dx": 0.1, "dy": 0}}))
        cfg = {"fab": {"jlc": {
            "rot180": ["Q1", "Q2"], "corrections_file": "off.json",
            "correction": [{"ref": "J3", "rotation": 90, "dx": 0.5, "reason": "by hand"}],
            "proven": [{"ref": "J1", "rotation": 0, "reason": "previous order, built unshifted"}]}}}
        c = a.load_corrections(cfg, td)
        check("rot180 is shorthand for +180", c["Q2"].rot == 180 and c["Q2"].source == "rot180")
        check("the measured file outranks rot180", c["Q1"].source == "file" and c["Q1"].dx == 0.1)
        check("any angle: +270 from the file", c["U4"].rot == 270)
        check("a hand correction outranks the file", c["J3"].rot == 90 and c["J3"].dx == 0.5)
        check("proven outranks everything and keeps its reason",
              c["J1"].proven and c["J1"].is_identity and "previous order" in c["J1"].reason)
        why = refused({"fab": {"jlc": {"proven": [{"ref": "J1"}]}}}, td)
        check("proven without a reason is refused", bool(why) and "reason" in why, str(why))
        check("a duplicate proven entry is refused", bool(refused({"fab": {"jlc": {"proven": [
            {"ref": "J1", "reason": "x"}, {"ref": "J1", "reason": "y"}]}}}, td)))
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
    drawn = [dict(p, w=0.2, h=0.2, custom=True) for p in sw[:1]] + sw[1:]       # copper wider than its anchor
    check("a pad drawn as a polygon is not held to the size in its file",
          fp.align(drawn, [dict(sw[0], x=sw[0]["x"] + 0.2), *sw[1:]])["fits"])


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
          {"A1", "B12", "A1B12"} <= fp.library_numbers([{"num": "A1B12"}]))
    same = [("IN+", "INP"), ("IN+", "IN1+"), ("D-", "USB_DM"), ("GPIO4", "IO4"), ("V-", "VEE"), ("VCC", "VDD"),
            ("PC13", "PC13-TAMPER"), ("SW", "PH/SW"), ("K", "CATHODE"), ("1IN+", "INA+"), ("EN", "EN/UVLO")]
    other = [("IN+", "IN-"), ("GPIO1", "GPIO10"), ("OUT1", "OUT2"), ("1IN+", "2IN+"), ("AGND", "VIN"),
             ("G1", "S1"), ("D+", "D-"), ("VS", "VSS"), ("A", "K"), ("SCK", "SDI")]
    check("pin names that are one pin in two libraries agree",
          all(fp.names_agree(x, y) and fp.names_agree(y, x) for x, y in same),
          str([w for w in same if not fp.names_agree(*w)]))
    check("... and names that differ by a sign, a number or a letter do not",
          not any(fp.names_agree(x, y) or fp.names_agree(y, x) for x, y in other),
          str([w for w in other if fp.names_agree(*w)]))
    odd, n = fp.wrong_names({"1": "OUT", "2": "FB", "3": "VIN"}, {"1": "OUT", "2": "VIN", "3": "FB"})
    check("two pins changed over are both named, with where the name went",
          n == 3 and len(odd) == 2 and "'FB' on 3" in odd[0], str(odd))
    check("... also two whose names would pass for each other", fp.names_agree("FB", "VFB") and
          len(fp.wrong_names({"1": "FB", "2": "VFB"}, {"1": "VFB", "2": "FB"})[0]) == 2)
    check("a transistor's one letter is a name", fp.names_agree("G1", "S1") is False and fp.names_agree("G1", "G1") is True)
    kinds = ["Schottky Barrier Diodes (SBD)", "Light Emitting Diodes (LED)", "Tantalum Capacitors", "Supercapacitors",
             "Aluminum Electrolytic Capacitors - SMD", "Polymer Aluminum Capacitors", "Chip Resistor - Surface Mount",
             "Polymeric PTC Resettable Fuses", "Multilayer Ceramic Capacitors MLCC - SMD/SMT", "Wireless Charging Coils"]
    check("the kinds of part that work one way round only", [k for k in kinds if fp.POLARISED.search(k)] == kinds[:6])
    check("the two ends of a part, from one name or from two, and not of a part with other names",
          fp.ends({"1": "K", "2": "A"}) == {"1": "K", "2": "A"} and fp.ends({"1": "+", "2": ""}) == {"1": "A", "2": "K"}
          and fp.ends({"1": "+", "2": "V-", "3": "-", "4": "OUT"}) is None and fp.ends({"1": "1", "2": "2"}) is None)


def values() -> None:
    """The BOM's words against what the fab's number is."""
    def told(comment: str, sells: str) -> str | None:
        return fp.value_of(comment, fp.measures(sells))[1]
    fine = [("10k", "10kΩ"), ("4k7", "4.7kOhm"), ("0R05", "50mΩ"), ("100nF 50V", "100nF 50V"), ("0.1uF", "100nF 16V"),
            ("4.7uF 25V", "4.7uF 50V"), ("2u2", "2.2uH"), ("10uH 3A 20mR", "10uH"), ("0R", "0Ω"), ("1M", "1MΩ 75V"),
            ("600R bead, 200mR", "600Ω")]
    wrong = [("10k", "5.1kΩ"), ("10k", "10Ω"), ("100nF 50V", "100nF 16V"), ("1uF", "1nF 50V"), ("22uH", "2.2uH"),
             ("10M", "10mΩ"), ("2u2", "4.7uH"), ("4k7", "470Ω"), ("R05", "500mΩ")]
    check("a value written another way is the same value", not any(told(*w) for w in fine),
          str([(w, told(*w)) for w in fine if told(*w)]))
    check("another value, and a rating that does not cover the BOM's, are said", all(told(*w) for w in wrong),
          str([w for w in wrong if not told(*w)]))
    check("words that say no value are not compared", not fp.value_of("USB-C", {"F": [1e-6]})[0]
          and not fp.value_of("TPS54331", {})[0] and fp.measures("0603 104 X7R R1 K7") == {})
    check("a part is known by its number, and a relative is not it",
          fp.same_part("TPS54331", "TPS54331DDAR") is True and fp.same_part("AO3401A", "AO3400A") is False
          and fp.same_part("USB-C", "TYPE-C-31-M-12") is None)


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
    check("library part: an unknown LCSC number is None", fp.parse_library_part({"result": None}) is None)

    # A slot turned a quarter, a pad drawn as a polygon off its own point, and lines on two layers.
    lib = fp.parse_library_part({"result": {"packageDetail": {"dataStr": {"head": {"x": 0, "y": 0}, "shape": [
        "PAD~OVAL~10~0~10~20~11~~1~2~~90~g1~10", "PAD~POLYGON~0~0~4~4~1~~2~0~10 10 20 10 20 30 10 30~0~g2",
        "TRACK~1~3~~-10 -20 10 20~g3", "TRACK~1~4~~-90 -90 90 90~g4", "HOLE~10~20~5~g5"]}}}})
    slot, poly = lib["pads"]
    mm = 0.254
    check("library part: a slot and its pad lie as the pad is turned", (slot["w"], slot["h"], *slot["hole"])
          == tuple(v * mm for v in (20, 10, 4, 10)), slot)
    check("library part: a drawn pad is where it is drawn", math.dist((poly["x"], poly["y"]), (15 * mm, -20 * mm)) < 1e-9, poly)
    check("library part: the body is what is printed on the top, a hole has its diameter",
          lib["body"] == (-10 * mm, -20 * mm, 10 * mm, 20 * mm) and lib["holes"] == [(10 * mm, -20 * mm, 10 * mm)], lib)

    asked, was = [], fp.http_json
    fp.http_json = lambda url, payload=None: asked.append(url) or record("NOW", TWO)
    try:
        with tempfile.TemporaryDirectory() as td:
            kept = Path(td) / "C1.json"
            kept.write_text(json.dumps(record("KEPT", TWO)))
            young = fp.library_part("C1", Path(td))["name"], len(asked)
            os.utime(kept, (time.time() - 40 * 86400,) * 2)
            check("a kept record is used for a month, then read again, and offline whatever its age",
                  young == ("KEPT", 0) and fp.library_part("C1", Path(td), offline=True)["name"] == "KEPT"
                  and fp.library_part("C1", Path(td))["name"] == "NOW" and len(asked) == 1
                  and fp.library_part("C1", Path(td))["name"] == "NOW" and len(asked) == 1, asked)
        sold = [{"componentCode": code, "stockCount": n, "componentModelEn": f"P{n}",
                 "attributes": [{"attribute_name_en": "Resistance", "attribute_value_name": "10kΩ"},
                                {"attribute_name_en": "Tolerance", "attribute_value_name": "1V"}]}
                for code, n in (("C10", 5), ("C1", 7))]
        fp.http_json = lambda url, payload=None: {"data": {"componentPageInfo": {"list": sold}}}
        got = fp.stock_of("C1")
        check("the parts service lists the part's relatives too: only its own number counts",
              got["stock"] == 7 and got["part"] == "P7" and got["says"] == {"ohm": [10000.0]} and fp.stock_of("C2") is None, got)
    finally:
        fp.http_json = was


def asking() -> None:
    """A service that refuses is not asked again at once; one that is away is."""
    waits, was, path = [], fp.time, os.environ["PATH"]
    with tempfile.TemporaryDirectory() as td:
        def curl(script: str) -> tuple[object, int]:
            """(what http_json gave, or what it said; how often it asked) with this for curl."""
            log = Path(td) / "log"
            log.unlink(missing_ok=True)
            (Path(td) / "curl").write_text(f"#!/bin/sh\necho x >> '{log}'\n{script}\n")
            (Path(td) / "curl").chmod(0o755)
            try:
                got: object = fp.http_json("https://fab.example/C1")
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
           part: str = "ACME-1", value: str = "", tags: str = "Integrated Circuits") -> dict:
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
        "title": part, "tags": [tags], "description": value,
        "dataStr": {"head": {"c_para": {"Manufacturer Part": part, "Value": value}},
                    "shape": [f"P~show^^^^^^0~0~0~0~{name}~end^^0~0~0~0~{n}~start" for n, name in (pins or {}).items()]},
        "packageDetail": {"dataStr": {"head": {"x": 4000, "y": 3000, "c_para": {"package": name}}, "shape": shape}}}}


class Line:
    """One part of the shop: ours, the fab's, and what the files say of it."""

    def __init__(self, ref: str, pads: list[tuple], theirs: dict | None = None, *, comment: str = "ACME-1",
                 names: str = "", holes=(), court: tuple | None = None, side: str = "F", rot: float = 0,
                 cpl: tuple = (0, 0, 0), stock: int | None = 1000, sells: str = "", part: str = "ACME-1",
                 footprint: str = "Lib:OURS", lcsc: str = ""):
        self.ref, self.pads, self.comment, self.holes, self.court = ref, pads, comment, holes, court
        self.theirs = theirs or record("SAME", pads, holes=holes)
        self.names = names.split()          # by pad, in the order of `pads`
        self.back, self.rot, self.cpl = side == "B", rot, cpl
        self.stock, self.sells, self.part, self.footprint = stock, sells, part, footprint
        self.lcsc = lcsc or "C" + "".join(str(ord(c)) for c in ref)

    def drawn(self, x: float, y: float) -> str:
        """As KiCad saves it: Y down, and mirrored in Y for a part on the back."""
        s, up = ("B", 1) if self.back else ("F", -1)
        out = [f'(footprint "{self.footprint}" (layer "{s}.Cu") (at {x} {y} {self.rot})',
               f'(property "Reference" "{self.ref}" (at 0 0 0) (layer "{s}.SilkS"))']
        for n, px, py, w, h, *drill in self.pads:
            out.append(f'(pad "{n}" ' + (f'thru_hole rect (at {px} {up * py} {self.rot}) (size {w} {h}) (drill {drill[0]}) '
                                        f'(layers "*.Cu" "*.Mask")' if drill else
                                        f'smd rect (at {px} {up * py} {self.rot}) (size {w} {h}) (layers "{s}.Cu")')
                       + (f' (net "{self.ref}_{n}")' if n else "") + ")")
        out += [f'(pad "" np_thru_hole circle (at {hx} {up * hy}) (size {d} {d}) (drill {d}) (layers "*.Cu"))'
                for hx, hy, d in self.holes]
        if self.court:
            x1, y1, x2, y2 = self.court
            out.append(f'(fp_rect (start {x1} {up * y1}) (end {x2} {up * y2}) (layer "{s}.CrtYd"))')
        return " ".join(out) + ")"


def shop(td: Path, lines: list[Line], toml: str = "", *args: str, bom=None, cpl=None, offsets: dict | None = None,
         schematic: str = "") -> tuple[int, dict, str]:
    """Run assembly_check on a board with these. (exit code, verdict, what it
    said). `bom` and `cpl` edit the rows of the two files first."""
    root = Path(tempfile.mkdtemp(dir=td))
    for d in ("fab/jlcpcb", "build/easyeda"):
        (root / d).mkdir(parents=True)
    at = {ln.ref: (10.0 * (i + 1), 20.0) for i, ln in enumerate(lines)}
    (root / "t.kicad_pcb").write_text(
        '(kicad_pcb (layers (0 "F.Cu" signal) (2 "B.Cu" signal)) (gr_rect (start 0 0) (end 200 40) (layer "Edge.Cuts"))'
        + " ".join(ln.drawn(at[ln.ref][0], 40 - at[ln.ref][1]) for ln in lines) + ")", encoding="utf-8")
    if schematic:
        (root / "t.kicad_sch").write_text(schematic, encoding="utf-8")
    rows = ["Net,RefDes,Pin,PinName,Direct,Note"]
    for ln in lines:
        numbers = dict.fromkeys(q[0] for q in ln.pads if q[0])
        rows += [f"{ln.ref}_{n},{ln.ref},{n},{ln.names[i] if i < len(ln.names) else ''},," for i, n in enumerate(numbers)]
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
    table("build/CPL.kicad.csv", head, [placed(ln, (0, 0, 0)) for ln in lines], None)
    table("fab/jlcpcb/t_CPL.csv", head, [placed(ln, ln.cpl) for ln in lines], cpl)

    def answer(url: str, payload: dict | None = None) -> dict:
        lcsc = payload["keyword"] if payload else url.split("/")[-2]
        ln = next(x for x in lines if x.lcsc == lcsc)
        if payload is None:
            return ln.theirs
        return {"data": {"componentPageInfo": {"list": [] if ln.stock is None else [{
            "componentCode": lcsc, "stockCount": ln.stock, "componentModelEn": ln.part,
            "attributes": [{"attribute_name_en": "Resistance", "attribute_value_name": ln.sells}]}]}}}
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


def accept(kind: str, key: str) -> str:
    return f'[[fab.jlc.accept]]\nkind = "{kind}"\n{"lcsc" if key[0] == "C" and key[1:].isdigit() else "ref"} = "{key}"\nreason = "looked at"\n'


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
    rc, v, said = shop(td, [chip, led, res, con, *both])
    check("a board that is right passes", rc == 0 and v["passed"] and not v["failures"] and not v["accepted"],
          said[-900:])
    check("... an LED by its anode and cathode, whatever their numbers",
          [r["by"] for r in v["rows"]] == ["number", "polarity", *["number"] * 5, "polarity"], v["rows"])
    check("... and a part that goes either way round needs no names, which is said",
          sum("either way round" in n for n in v["notes"]) == 3, v["notes"])


# (what is wrong, the part, the kind of an entry that accepts it, words of the finding)
def faults() -> list[tuple[str, Line, str, str]]:
    so = record("SO-8", CHIP, PINS)
    def chip(**kw) -> Line:
        return Line("U1", CHIP, kw.pop("theirs", so), **{"names": " ".join(PINS.values()), **kw})
    diode = "Schottky Barrier Diodes (SBD)"
    drilled = [(*q, 1.0) for q in TWO]
    return [
        ("a part of another size, whose pads miss ours by millimetres",
         chip(theirs=record("SO-8W", [(n, x * 1.5, *q) for n, x, *q in CHIP], PINS)), "lands", "does not go on"),
        ("a part whose pads are where ours are, numbered in another order",
         chip(theirs=record("SO-8X", renamed(CHIP, "8 7 6 5 4 3 2 1"))), "pinout", "its 8 is on our 1"),
        ("a part with one pin more than the land",
         Line("U1", ROW, record("SIP-5", [*ROW, ("5", 3.175, 0, 0.6, 1.5)])), "lands", "no pad of ours"),
        ("a pin of the netlist that the fab's part does not have",
         Line("U1", ROW, record("SIP-3", ROW[:3])), "pinout", "have no pad"),
        ("two pins with each other's names", chip(names="IN+ IN- GPIO1 GND SDA SCL VCC OUT"), "pin_name", "'IN+'"),
        ("a pin whose name only begins alike", chip(names="IN- IN+ GPIO10 GND SDA SCL VCC OUT"), "pin_name", "GPIO10"),
        ("a diode with nothing on our side that says which end is which",
         Line("D1", TWO, record("SMA", TWO, {"1": "K", "2": "A"}, tags=diode)), "pinout", "netlist.csv does not say"),
        ("a diode with nothing on the fab's side that says so",
         Line("D1", TWO, record("SMA", TWO, tags=diode), names="K A"), "pinout", "JLC's SMA does not say"),
        ("a TVS diode that clamps one way, with nothing on our side that says which end is which",
         Line("D1", TWO, record("SMB_L4.6-BIG-RD", TWO, {"1": "K", "2": "A"}, tags="TVS"), names="A1 A2"),
         "pinout", "netlist.csv does not say"),
        ("two pins changed over on a part with four whose package ends like that",
         Line("U1", ROW, record("SOT-BI", ROW, dict(zip("1234", ("IN", "GND", "OUT", "EN")))), names="GND IN OUT EN"),
         "pin_name", "'IN' on 1"),
        ("a tantalum capacitor that neither side marks",
         Line("C1", TWO, record("CASE-B", TWO, tags="Tantalum Capacitors")), "pinout", "do not say which end"),
        ("a pin that does not go in our hole",
         Line("J1", drilled, record("TH", [(*q, 1.4) for q in TWO])), "holes", "hole of 1.00 mm"),
        ("a pin where we have no hole at all", Line("J1", TWO, record("TH", drilled)), "holes", "no hole"),
        ("one locating peg that is off its hole",
         Line("SW1", ROW, record("SW", ROW, holes=[(0, -2.8, 0.9)]), holes=[(0, -2.0, 0.9)]), "holes", "0.80 mm"),
        ("a locating peg we have no hole for",
         Line("SW1", ROW, record("SW", ROW, holes=[(0, -2.0, 0.9)])), "holes", "ours none"),
        ("a part whose pads are only half on ours", Line("U1", CHIP, record("SO-8N", [(n, x * 0.8, *q) for n, x, *q in CHIP])),
         "lands", "64 % on it"),
        ("a chip of another size that still touches both lands",
         Line("R1", TWO, record("R0603", TWO), footprint="R_0805_2012Metric"), "lands", "0603 part"),
        ("a pad of a quarter of the area", chip(theirs=record("SO-8", [(*q[:3], 3.0, 1.2) for q in CHIP], PINS)),
         "lands", "out of proportion"),
        ("another resistance", Line("R1", TWO, comment="10k", sells="5.1kΩ", part="RC-5K1"), "value", "5.1 kohm"),
        ("the relative of the part", Line("Q1", ROW[:3], comment="AO3401A", part="AO3400A"), "value", "AO3401A"),
        ("a number the assembly library does not have", Line("U9", ROW, stock=None), "stock", "not in JLC's"),
    ]


def wrong_parts(td: Path) -> None:
    what, line, kind, _words = faults()[0]
    rc, v, _ = shop(td, [line], accept("holes", line.ref))
    check("an entry of another kind accepts nothing, and is stale itself", rc == 1 and len(v["failures"]) == 2
          and "holes U1 matched nothing" in v["failures"][1], v["failures"])
    for what, line, kind, words in faults():
        rc, v, said = shop(td, [line])
        found = [f for f in v.get("failures") or [] if words in f]
        check(f"refused: {what}", rc == 1 and len(found) == 1 and len(v["failures"]) == 1, v.get("failures") or said[-600:])
        key = line.lcsc if kind in ("value", "stock") else line.ref
        rc, v, said = shop(td, [line], accept(kind, key))
        check(f"... and accepted as {kind}, with the reason", rc == 0 and any("looked at" in x for x in v["accepted"]),
              v.get("failures") or said[-600:])


def placements(td: Path) -> None:
    """What the CPL has to say."""
    con = record("CONN", turned(TWO, 180), tags="Wire To Board Connector")
    rc, v, _ = shop(td, [Line("J1", TWO, con)])
    check("a two-pin connector half a turn round is refused", rc == 1 and "needs +180" in v["failures"][0], v)
    shifted = record("USB", turned(CHIP, 90, 0.0, 0.76))
    rc, v, _ = shop(td, [Line("J1", CHIP, shifted, rot=90)])
    check("... and so is an origin that is off", rc == 1 and "origin (+0.000,-0.760)" in v["failures"][0]
          and "needs +270" in v["failures"][0], v.get("failures"))
    rc, v, _ = shop(td, [Line("J1", CHIP, shifted, rot=90, cpl=(270, 0, -0.76))])
    check("... until the CPL has both", rc == 0, v.get("failures"))

    # The far side of a connector: pads fit pad for pad, the body is over the board.
    side = [(*q, 0.8) for q in TWO]
    body = (-3, -1.5, 3, 6)
    line = Line("J1", side, record("SIDE", renamed(side, "2 1"), body=body), court=body)
    rc, v, _ = shop(td, [line])
    check("a side-entry connector numbered from the other end is refused",
          rc == 1 and "another order (its 2 is on our 1" in v["failures"][0], v.get("failures"))
    rc, v, _ = shop(td, [line], accept("pinout", "J1"))
    check("... and, once accepted, placed with its body where ours is", rc == 0 and v["rows"][0]["need"]["rot"] == 0, v)
    drawn = Line("J1", side, record("SIDE", turned(renamed(side, "2 1"), 180), body=(-3, -6, 3, 1.5)), court=body)
    rc, v, _ = shop(td, [drawn], accept("pinout", "J1"))
    check("... whichever way round the library drew it", rc == 1 and "needs +180" in v["failures"][0], v)
    proven = '[[fab.jlc.proven]]\nref = "{}"\nrotation = {}\nreason = "order 7, built"\n'
    rc, v, _ = shop(td, [line], proven.format("J1", 0))
    check("a placement a built board proved needs no such entry", rc == 0 and any(
        x.startswith("proven:") and "order 7" in x for x in v["accepted"]), v)
    rc, v, _ = shop(td, [line], proven.format("J1", 90))
    check("... and has to be the one in the CPL", rc == 1 and "says +90" in v["failures"][0]
          and "make export" in v["failures"][0], v)
    small = record("SO-8", [(*q[:3], 3.0, 1.2) for q in CHIP], PINS)
    rc, v, _ = shop(td, [Line("U1", CHIP, small, names=" ".join(PINS.values()))], proven.format("U1", 0))
    check("... and proves nothing about the size of the pads", rc == 1 and "out of proportion" in v["failures"][0], v)

    # Four pins under two numbers: a push button goes on either way.
    pads = [("1", -3, 2, 1, 1), ("1", 3, 2, 1, 1), ("2", -3, -2, 1, 1), ("2", 3, -2, 1, 1)]
    same = record("SW", [("1", -3, 2, 1, 1), ("2", 3, 2, 1, 1), ("3", -3, -2, 1, 1), ("4", 3, -2, 1, 1)])
    rcs = [shop(td, [Line("SW1", pads, same, cpl=(turn, 0, 0))])[0] for turn in (0, 90, 180)]
    check("a part that goes on two ways is right both ways and wrong between them", rcs == [0, 1, 0], rcs)

    rc, v, said = shop(td, [Line("U1", [("", *q[1:]) for q in ROW], record("X", ROW)), Line("U2", CHIP)])
    check("a part of ours without pad numbers is for a person, not a crash",
          rc == 1 and v and not v["failures"] and "no numbered pad" in v["needs_person"][0], v or said[-600:])
    rc, v, _ = shop(td, [Line("U1", CHIP, side="B")])
    check("a bottom-side part is for a person", rc == 1 and "bottom-side" in v["needs_person"][0] and not v["failures"], v)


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
    rc, v, _ = shop(td, lines, cpl=lambda rows: [[*rows[0][:6], "bottom"], rows[1]])
    check("a part on the wrong side in the CPL is refused", rc == 1 and "on the top" in v["failures"][0], v)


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
    said = export(td, by_hand.format("HS1"), bom=(*BOM, "Heat sink,HS1,-,"))
    check("a line that is no part of the board, a heat sink, stays out of the fab's BOM, where that names it",
          isinstance(said, tuple) and [r[1] for r in said[0]] == [r[1] for r in export(td)[0]] and not said[3], said)


def writing(td: Path) -> None:
    """--write-offsets, and the lists that are read back."""
    toml = 'corrections_file = "off.json"\nrot180 = ["R1", "J1"]\n'
    res = Line("R1", TWO, comment="10k", sells="10kΩ", cpl=(180, 0, 0))
    con = Line("J1", TWO, record("CONN", turned(TWO, 180), tags="Wire To Board Connector"))
    far = Line("U1", CHIP, record("SO-8W", [(n, x * 1.5, *q) for n, x, *q in CHIP]))
    rc, v, _ = shop(td, [res, con, far], toml, "--write-offsets", "--no-stock", offsets={"J1": {"rot": 0, "dx": 0, "dy": 0}})
    check("a half turn that rot180 asks for in vain is written off, and a part that does not fit is left out",
          v["file"] == {"R1": {"rot": 0.0, "dx": 0.0, "dy": 0.0}, "J1": {"rot": 180.0, "dx": 0.0, "dy": 0.0}}, v.get("file"))
    hand = '[[fab.jlc.correction]]\nref = "J1"\nrotation = 90\n'
    rc, v, said = shop(td, [Line("J1", TWO, con.theirs, cpl=(90, 0, 0))], toml.replace('"R1", ', "") + hand)
    check("a correction by hand that is wrong is named: WRITE=1 leaves it alone",
          rc == 1 and "[[fab.jlc.correction]]" in v["failures"][0] and "make assembly WRITE=1" not in said, v)


def supply(td: Path) -> None:
    """Stock comes and goes: too little is said, and does not make a board wrong."""
    few = Line("R1", TWO, comment="10k", sells="10kΩ", stock=7)
    rc, v, said = shop(td, [few], "", "--boards", "8")
    check("too few in stock is a warning, in the verdict too", rc == 0 and v["passed"] and "stock 7, 8 boards need 8" in v["short"][0]
          and "not enough in stock" in said, v)
    rc, v, _ = shop(td, [Line("R1", TWO, comment="10k", sells="10kΩ")], "", "--no-stock")
    check("a verdict that did not ask for the stock does not pass", rc == 1 and not v["passed"] and not v["stock_checked"]
          and not v["failures"] and not v["needs_person"], v)
    twin = Line("R2", TWO, comment="10k", sells="10kΩ", stock=7, lcsc=few.lcsc)
    rc, v, _ = shop(td, [few, twin], "", "--boards", "4")
    check("one number on two lines is counted together", "4 boards need 8" in (v["short"] or [""])[0], v)
    rc, v, _ = shop(td, [Line("R1", TWO, comment="10k", sells="10kΩ")], accept("stock", few.lcsc))
    check("an entry about stock that is back is not a stale one", rc == 0 and any("today" in n for n in v["notes"]), v)
    rc, v, _ = shop(td, [Line("R1", TWO, comment="10k", sells="10kΩ")], accept("lands", "R1"))
    check("... any other that matches nothing is", rc == 1 and "stale" in v["failures"][0], v)


def symbols(td: Path) -> None:
    """Pin names the netlist does not give come from the symbol in the schematic."""
    sch = ('(kicad_sch (lib_symbols (symbol "Device:D" (symbol "D_1_1" (pin passive line (at 0 0 0) (name "{}") (number "1"))'
           ' (pin passive line (at 0 0 0) (name "{}") (number "2"))))) (symbol (lib_id "Device:D") (at 1 1 0)'
           ' (property "Reference" "D1" (at 0 0 0))))')
    diode = Line("D1", TWO, record("SMA", renamed(TWO, "2 1"), {"1": "A", "2": "K"}, tags="Switching Diode"))
    rc, v, _ = shop(td, [diode], schematic=sch.format("K", "A"))
    check("a stock symbol says which end of a diode is which", rc == 0 and v["rows"][0]["by"] == "polarity"
          and v["rows"][0]["need"]["rot"] == 0, v)
    rc, v, _ = shop(td, [diode], schematic=sch.format("A", "K"))
    check("... and that it would go on back to front", rc == 1 and "needs +180" in v["failures"][0], v)
    diode.names = ["K", "A"]
    rc, v, _ = shop(td, [diode], schematic=sch.format("A", "K"))
    check("a name in netlist.csv comes before the symbol's", rc == 0, v)
    rc, v, _ = shop(td, [Line("U1", ROW)])
    check("a part none of whose pins could be compared by name is said", any("U1 have three pins" in n for n in v["notes"]), v["notes"])


CASES = (sizes, corrections, turns_with_the_part, no_connects, lying, written, names, values, records, asking,
         verdict_is_about, package_gate)
SHOPS = (exported, right, wrong_parts, placements, files, writing, supply, symbols)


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
