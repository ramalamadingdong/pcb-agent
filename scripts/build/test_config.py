#!/usr/bin/env python3
"""board.toml and netlist.csv held to each other, to the board and to the last
build (check_config.py, _inputs.py, snapshot.py).

    python3 scripts/build/test_config.py

No KiCad: a small board is written here as text. Each case is a slip that used
to pass every gate.
"""

from __future__ import annotations

import contextlib
import copy
import functools
import hashlib
import io
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))
import _boardtext  # noqa: E402
import _inputs  # noqa: E402
import _lib  # noqa: E402
import _netlist  # noqa: E402
import _schema  # noqa: E402
import check_config as cc  # noqa: E402

failures: list[str] = []


def check(name: str, cond: bool, detail: object = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


# A chip with a metal pad (9), a connector with a mounting pad, a resistor.
NETLIST = """Net,RefDes,Pin,PinName,Direct,Note
GND,U1,1,GND,,
SDA_3V3,U1,2,SDA,,
GND,U1,9,EP,,the metal pad
VCC,U1,3,VCC,,
GND,J1,1,GND,,
SDA_3V3,J1,2,SDA,,
VCC,J1,3,VCC,,
VCC,R1,1,,,
SDA_3V3,R1,2,,,
"""
CFG: dict = {
    "build": {"width_mm": 50.0, "height_mm": 40.0, "layers": 4},
    "libs": {"name": "small"},
    "layers": {"planes": ["In1_Cu"]},
    "zones": {"pour": [{"net": "GND", "layer": "In1_Cu", "clearance_mm": 0.2,
                        "min_thickness_mm": 0.2}]},
    "nets": {"power": {"patterns": ["VCC"], "class_width_mm": 0.4}},
    "part_rules": [{"prefix": "R", "symbol": "Device:R", "footprint": "R_0603"}],
    "parts": {"U1": {"symbol": "x:CHIP", "footprint": "SO:SOIC-8-EP"},
              "J1": {"symbol": "x:CONN", "footprint": "JST_3-1MP"}},
    "floorplan": {"place": [{"ref": "U1", "x": 20.0, "y": 25.0, "rotation": 90},
                            {"ref": "J1", "x": 5.0, "y": 10.0, "side": "bottom"},
                            {"ref": "R1", "x": 30.0, "y": 10.0, "locked": False}]},
    "mounting_holes": {"positions": [[4.0, 4.0]]},
    "fiducials": {"positions": [[45.0, 35.0]]},
}


def files(change=None, netlist: str = NETLIST, here: Path | None = None) -> tuple[str, str]:
    """(faults, notes) of `make config` with one thing changed."""
    cfg = copy.deepcopy(CFG)
    if change:
        change(cfg)
    slips = _schema.check(cfg)
    assert not slips, slips
    with tempfile.TemporaryDirectory() as td:
        bad, notes = cc.check_files(_schema.strict(cfg), here or Path(td), _netlist.parse(netlist))
    return "\n".join(bad), "\n".join(notes)


def one(name: str, want: str, change=None, netlist: str = NETLIST, **kw) -> None:
    """Exactly one fault, and it says `want`."""
    bad, _notes = files(change, netlist, **kw)
    check(name, want in bad and "\n" not in bad, bad or "nothing was said")


def put(path: str, value):
    def change(cfg: dict) -> None:
        *head, key = path.split(".")
        node = cfg
        for part in head:
            node = node.setdefault(part, {})
        node[key] = value
    return change


def add(path: str, entry: dict):
    def change(cfg: dict) -> None:
        *head, key = path.split(".")
        node = cfg
        for part in head:
            node = node.setdefault(part, {})
        node.setdefault(key, []).append(entry)
    return change


def shipped() -> None:
    """What a new user copies has to pass as it is."""
    for name, toml in (("the template", ROOT / "templates" / "board.example.toml"),
                       ("the example", ROOT / "examples" / "unoq-power-shield" / "board.toml")):
        cfg = tomllib.loads(toml.read_text(encoding="utf-8"))
        bad, notes = cc.check_files(_schema.strict(cfg), toml.parent, _netlist.load(toml.parent / "netlist.csv"))
        check(f"{name}'s board.toml and netlist.csv fit each other", not bad, bad)
        if name == "the template":
            check("... and the template leaves nothing to explain", not notes, notes)


def names() -> None:
    bad, notes = files()
    check("a board without a slip passes", not bad and not notes, bad + notes)
    one("[parts.R01] is not R1", "netlist.csv has no part R01. It has R1",
        put("parts.R01", {"footprint": "R_2512"}))
    one("a pad named by its function", "no row for pad EP of U1. Pads go by number, and the rows are for 1, 2, 3, 9",
        put("route.no_via_pads", ["U1.EP"]))
    one("a pad list that ends in a dot", "Every pad of U1 is U1", put("route.allow_via_in_pad", ["U1."]))
    one("a net that is not there", "no net SDA_3V. Did you mean SDA_3V3?",
        put("route.fixed_nets", ["SDA_3V"]))
    one("a power pattern that takes no net", "netlist.csv has no net VDD*",
        put("nets.power.patterns", ["VCC", "VDD*"]))
    one("vias of another net in a pad", "U1: pad 3 is on VCC (netlist.csv line 5), not on GND",
        add("fanout.thermal_vias", {"ref": "U1", "pad": 3, "net": "GND"}))
    one("a part that left the netlist", "[[floorplan.place]] C9: netlist.csv has no part C9",
        lambda c: c["floorplan"]["place"].append({"ref": "C9", "x": 1, "y": 1}))
    one("...placed by the tool itself", "`make autoplace` wrote this entry",
        lambda c: c["floorplan"]["place"].append({"ref": "C9", "x": 1, "y": 1, "auto": True}))
    one("a layer this board does not have", "there is no layer In3_Cu here",
        add("keepouts", {"name": "a", "x1": 1, "y1": 1, "x2": 2, "y2": 2, "layers": ["In3_Cu"]}))
    check("a printed layer in a keepout is one", files(add("keepouts", {
        "name": "a", "x1": 1, "y1": 1, "x2": 2, "y2": 2, "layers": ["F.SilkS", "In1.Cu"]}))[0] == "")
    one("an opening for a footprint nobody uses", "no part here has that footprint. Did you mean JST_3-1MP?",
        put("connector_footprints", {"JST_3": {"opening": "+y"}}))
    one("a hole with a part's name", "Give theirs another ref_prefix",
        put("mounting_holes", {"positions": [[4.0, 4.0]], "ref_prefix": "J"}))
    check("a generated mark may be named", files(put("drc.accept", [
        {"kind": "k", "refs": ["FID1", "H1"], "reason": "r"}]))[0] == "")
    gone = put("drc.accept", [{"kind": "k", "refs": ["LOGO1"], "reason": "r"}])
    one("an exception for a part that is not there", "[[drc.accept]] number 1 refs: netlist.csv has no "
        "part LOGO1", gone)

    def scripted(cfg: dict) -> None:
        gone(cfg)
        cfg["hooks"] = {"pre_snapshot": "add-logo {board}"}
    bad, notes = files(scripted)
    check("...is only noted when the board has scripts that may add it", not bad and "LOGO1" in notes, bad)

    one("a layer in another case", "there is no layer f_cu here. Did you mean F_Cu?",
        add("keepouts", {"name": "a", "x1": 1, "y1": 1, "x2": 2, "y2": 2, "layers": ["f_cu"]}))
    rule = {"symbol": "Device:R", "footprint": "R_0805"}
    one("a second rule for one prefix", "number 2: R has a rule already, number 1, and only the first is read",
        add("part_rules", {"prefix": "R", **rule}))
    one("a rule for one part", "R1 is no prefix. That is the letters before the number, so this rule is for no "
        "part. One part has its own table, [parts.R1]", add("part_rules", {"prefix": "R1", **rule}))
    bad, notes = files(add("part_rules", {"prefix": "LED", **rule}))
    check("a rule for parts the board has none of is noted", not bad and "LED, and no part here" in notes, bad + notes)
    one("a plane with nothing on it", "nothing is poured on In2_Cu",
        put("layers.planes", ["In1_Cu", "In2_Cu"]))
    one("a pin alias for no row", "netlist.csv has no such row",
        add("pin_alias", {"ref": "U1", "pin": "EP", "lib_pin": "9"}))
    one("no width for the power nets", "[nets.power] class_width_mm is missing",
        lambda c: c["nets"]["power"].pop("class_width_mm"))


def nets() -> None:
    slip = NETLIST.replace("SDA_3V3,R1,2", "SDA_3V,R1,2")
    one("a net with one pin joins nothing", "line 10: net SDA_3V has one pin, R1.2, so it joins "
        "nothing. Did you mean SDA_3V3?", netlist=slip)
    ok = add("netlist.accept", {"net": "SDA_3V", "reason": "a probe goes here"})
    bad, notes = files(ok, slip)
    check("...unless the file says it is meant", not bad and "a probe goes here" in notes, bad)
    one("...and that entry fails once the net has two pins", "SDA_3V3: the net has 3 pins, so it ends nowhere. "
        "Remove the entry, or it hides the day it does", add("netlist.accept", {"net": "SDA_3V3", "reason": "r"}))
    bad, notes = files(netlist=NETLIST + "SPARE_IO,J1,4,,,\n")
    check("a spare contact of a connector is listed, not refused", not bad and "SPARE_IO (J1.4)" in notes, bad)
    one("...but not when it is another net's name but for a space or a case", "Did you mean SDA_3V3?",
        netlist=NETLIST + "SDA 3V3,J1,4,,,\n")
    for slip, of in (("GDN", "GND"), ("GMD", "GND"), ("GNBD", "GND"), ("+VCC", "VCC"), ("3.3V", "3V3")):
        one(f"... or for a slip of a letter: {slip}", f"net {slip} has one pin, J1.4, so it joins nothing. "
            f"Did you mean {of}?", netlist=NETLIST + f"{slip},J1,4,,,\n3V3,U1,4,,,\n3V3,R2,1,,,\nGND,R2,2,,,\n")
    own = ("AGND", "VDDA", "SDA_3V2", "12V", "GN", "DP")
    bad, notes = files(netlist=NETLIST + "1V2,U1,4,,,\n1V2,R2,1,,,\nPD,U1,5,,,\nPD,R2,2,,,\n"
                       + "".join(f"{n},J1,{i},,,\n" for i, n in enumerate(own, 4)))
    check("... and names of their own are no slips", not bad and all(f"{n} (J1." in notes for n in own)
          and "12V (J1.7, and there is a net 1V2)" in notes, bad + notes)

    def joined(*nets: str) -> str:
        """Rows that put each of these on the two pins of a resistor."""
        return "".join(f"{n},R{i},1,,,\n{n},R{i},2,,,\n" for i, n in enumerate(nets, 20))

    rails = put("nets.power.patterns", ["VCC", "V*", "*GND"])
    beside = {"RTS": "RST", "ADC1": "DAC1", "nRTS": "nRST", "SBUS": "VBUS", "AREF": "VREF", "AOUT": "VOUT",
              "SND": "GND", "PGD": "PGND", "VSNS": "VSYS", "VA_SNS": "VB_SNS"}
    bad, notes = files(rails, NETLIST + joined(*sorted(set(beside.values()) - {"GND"}))
                       + "".join(f"{n},J1,{i},,,\n" for i, n in enumerate(beside, 4)))
    check("... nor is a word of its own beside a net that looks like it",
          not bad and all(f"{n} (J1." in notes for n in beside)
          and "RTS (J1.4, and there is a net RST)" in notes, bad + notes)
    every = put("nets.power.patterns", ["*"])       # so that every name here is a supply's
    for two in (("SLOT1_12V", "SLOT1_1V2"), ("J2_1V8", "J2_18V"), ("+IN", "IN"), ("-12V", "+12V"), ("IN-A", "INA"),
                ("USB_D+", "USB_D-"), ("nRST", "RST"), ("VLED", "VLCD"), ("VA_SNS", "VB_SNS"), ("5V", "5V_0"),
                ("1V05", "1V5"), ("AGND", "GNDA"), ("SDN", "nSD"), ("NO", "ON"), ("5V_0", "5V_1"),
                ("VDD_ADC", "VDD_DAC"), ("GND_ISO", "GND_IO"), ("GND_SNS", "GND_SYS"), ("LED_GND", "LCD_GND"),
                ("LEDGND", "LCDGND"), ("CHGND", "CGND"), ("DVDD", "VDDD"), ("VCC_MCU", "VCC_MPU"),
                ("GND_PA", "GND_AP"), ("VDD", "VDDD"), ("VIN", "VINN"), ("GNDD", "GNDDA"), ("SEND", "SGND"),
                ("PEND", "PGND"), ("XEND", "XGND"), ("nRF_RST", "RF_RST_N"), ("nRF52_CS", "RF52_CS_N"),
                ("N_IN", "IN_N", "IN_P"), ("N_CLK", "CLK_N", "CLK_P"), ("VB_ADC", "VC_ADC")):
        bad, notes = files(every, NETLIST + joined(*two))
        check(f"{' and '.join(two)} are nets of their own", bad + notes == "", bad + notes)
    bad, notes = files(netlist=NETLIST + joined("SGND") + "SEND,J1,4,,,\n")
    check("... on a contact of a connector, too", not bad and "SEND (J1.4)" in notes, bad + notes)
    bad, notes = files(every, NETLIST + joined("GNDD"))
    check("GNDD is no GND with a slip in it", bad + notes == "", bad + notes)
    bad, notes = files(rails, NETLIST + joined("RTS", "RST"))
    check("two signals are held to no supply", bad + notes == "", bad + notes)
    for two in (("3V3", "3.3V"), ("3V30", "3V3"), ("3_3V", "3V3"), ("+5V", "5V"), ("5V", "5V0"), ("+BATT", "BATT"),
                ("I2C-SDA", "I2C_SDA"), ("RST#", "~{RST}"), ("nRST", "RSTn"), ("A_1", "A1"), ("5V0", "5V_0"),
                ("RSTn", "RST_N"), ("nRST", "N_RST"), ("n_RST", "RST_N"), ("RST_N", "RST#"), ("RSTN", "RST_N"),
                ("CSn", "CS_N"), ("CSn1", "nCS1"), ("LCD_nRST", "LCD_RST_N"), ("~CS", "nCS")):
        one(f"{two[0]} and {two[1]} are one name", "one name spelled 2 ways", netlist=NETLIST + joined(*two))
    one("three spellings of one name are told together", "one name spelled 3 ways",
        netlist=NETLIST + joined("RST_N", "RSTn", "~{RST}"))
    for *two, word in (("nWR", "WR_N", "PWR"), ("nOE", "OE_N", "POE"), ("nRESET", "RESET_N", "PRESET"), ("nCS", "CS_N", "PCS"),
                       ("N_WR", "WR_N", "PWR"), ("N_OE", "OE_N", "POE"), ("N_RESET", "RESET_N", "PRESET"), ("nWP", "WP_N", "WPP")):
        one(f"... and a net {word} is no other half of a pair with {two[0]}", "one name spelled 2 ways",
            netlist=NETLIST + joined(*two, word))

    for nets_ in (("RD_P", "RD_N", "nRD"), ("RD-P", "RD_N", "nRD"), ("SYNC_P", "SYNC_N", "nSYNC"), ("GNSS", "GNDS")):
        check(f"{' and '.join(nets_)} are nets of their own", files(every, NETLIST + joined(*nets_)) == ("", ""),
              files(every, NETLIST + joined(*nets_)))

    # Copy a row and the slip has two pins. It joins them to each other. The
    # message says what to write when it is no slip, and that ends it.
    def answer(said: str) -> dict:
        net, other = re.search(r'\[\[netlist\.accept\]\] net = "(.+?)", beside = "(.+?)"', said).groups()
        return {"net": net, "beside": other, "reason": "a probe goes here"}

    def also(entry: dict):
        return lambda c: (rails(c), add("netlist.accept", entry)(c))

    for nets_, slip, of in ((["GDN"], "GDN", "GND"), (["GMD"], "GMD", "GND"), (["VBSU", "VBUS"], "VBSU", "VBUS"),
                            (["VBUS", "VBSU"], "VBSU", "VBUS"), (["GND_RF", "GDN_RF"], "GDN_RF", "GND_RF"),
                            (["G_ND"], "G_ND", "GND"), (["BVUS", "VBUS"], "BVUS", "VBUS"),
                            (["DVD_IO", "VDD_IO"], "DVD_IO", "VDD_IO"), (["CVC_MCU", "VCC_MCU"], "CVC_MCU", "VCC_MCU")):
        body = NETLIST + joined(*nets_)
        one(f"a slip on two pins is refused: {slip}", f'say why they are apart: [[netlist.accept]] net = "{slip}", '
            f'beside = "{of}"', rails, netlist=body)
        entry = {"net": slip, "beside": of, "reason": "a probe goes here"}
        for e, more in ((entry, ""), ({**entry, "net": of, "beside": slip}, ""), (entry, slip), (entry, of)):
            bad, notes = files(also(e), body + joined("X").replace("X", more).replace("R20", "R30") * bool(more))
            check(f"... unless an entry says of {e['net']} and {e['beside']} why"
                  + (f", however many pins {more} gets" if more else ""), not bad and "a probe goes here" in notes, bad + notes)
        bad, _notes = files(also({"net": slip, "reason": "r"}), body)
        check("... and one of that net alone does not", "say why they are apart" in bad
              and f'{slip}: the net has 2 pins' in bad and f'That it is not {of} is said with beside = "{of}"' in bad, bad)
    one("... and an entry hides no second slip", "GMD (R21.1 and 1 more, line 13) and GND (U1.1",
        also({"net": "GDN", "beside": "GND", "reason": "the drain of Q1"}), netlist=NETLIST + joined("GDN", "GMD"))
    one("... nor another spelling of the same", "VBOS (R20.1 and 1 more, line 11) and V_BOS (R22.1 and 1 more, line 15)",
        also({"net": "VBOS", "beside": "VBUS", "reason": "the boost converter"}), netlist=NETLIST + joined("VBOS", "VBUS", "V_BOS"))
    one("an entry for two nets that nothing takes for each other is refused", "SDA_3V3 beside GND: nothing takes one for the other",
        add("netlist.accept", {"net": "SDA_3V3", "beside": "GND", "reason": "r"}))
    bad, notes = files(also({"net": "GDN", "beside": "GND", "reason": "r"}), NETLIST + "GDN,U1,4,,,\n")
    check("... and so is one for a net that ends at one pin", "GDN beside GND: GDN has one pin" in bad, bad)
    for two in (("VBOS", "VBUS"), ("VCC_FLT", "VCC_LFT"), ("GGND", "GND"), ("VC_MCU", "VCC_MCU"), ("VD_IO", "VDD_IO"),
                ("AGNDD", "AGND"), ("VAIN", "AVIN"), ("VACC", "AVCC"), ("N_IN", "IN_N"), ("SENSE_N", "N_SENSE"),
                ("VSSY", "VSYS")):
        body = NETLIST + joined(*sorted({*two} - {"GND"}))
        bad, notes = files(rails, body)
        check(f"{two[0]} beside {two[1]} is noted, and may be meant", not bad
              and "Is one a slip of the other?" in notes, bad + notes)
        bad, notes = files(also(answer(notes)), body)
        check("... and the entry that the note asks for ends that", not bad and "Is one a slip" not in notes
              and "a probe goes here" in notes, bad + notes)
    both = put("nets.power.patterns", ["VCC", "VBOS", "VBUS"])
    check("... unless board.toml has the name too", files(both, NETLIST + joined("VBOS", "VBUS")) == ("", ""))
    one("... and an entry for them says something that nobody asked", "VBOS beside VBUS: nothing takes one for the other",
        lambda c: (both(c), add("netlist.accept", {"net": "VBOS", "beside": "VBUS", "reason": "r"})(c)),
        netlist=NETLIST + joined("VBOS", "VBUS"))
    one("... and alone on a connector it is refused", "net VSSY has one pin, J1.4, so it joins nothing. Did you mean VSYS?",
        rails, netlist=NETLIST + joined("VSYS") + "VSSY,J1,4,,,\n")
    # The slip may be in the name on the parts, and not in the one on the contact.
    bad, notes = files(rails, NETLIST + joined("VRF") + "VREF,J1,4,,,\n")
    check("a contact is listed with the net that may be a slip of its name", not bad
          and "VREF (J1.4, and there is a net VRF)" in notes and "beside" not in notes, bad + notes)
    many = "".join(f"IO{i},J1,{i + 3},,,\n" for i in range(1, 31))
    bad, notes = files(rails, NETLIST + joined("AGD") + many + "AGND,J1,34,,,\n")
    check("... at the head of a long list, where IO12 is no slip of IO21", not bad and "31 connector contact(s) with a net of "
          "their own, joined to nothing: AGND (J1.34, and there is a net AGD), IO1 (J1.4)" in notes
          and "IO23 (J1.26) and 7 more" in notes, bad + notes)
    bad, notes = files(netlist=NETLIST + many + "".join(f"S{i}DA,J1,{i + 33},,,\nS{i}AD,R{i + 9},1,,,\nS{i}AD,R{i + 9},2,,,\n"
                                                        for i in range(1, 31)))
    check("... and each such contact is in it", not bad and notes.count(", and there is a net S") == 30
          and "IO1 (" not in notes and "S30AD) and 30 more" in notes, bad + notes)
    body = NETLIST + joined("VYSS") + "VSYS,J1,4,,,\n"
    # `patterns` may name the supply, which its slip does not match.
    for how, told in (("a pattern", rails), ("its name", put("nets.power.patterns", ["VCC", "VSYS"]))):
        one(f"... and refused with one that is bound to be a slip, with {how} in board.toml",
            "net VSYS has one pin, J1.4, so it joins nothing. Did you mean VYSS?", told, netlist=body)
    one("... and so is a slip of a supply with a plus before it", "net VABT has one pin, J1.4, so it joins nothing. Did you mean +VBAT?",
        put("nets.power.patterns", ["VCC", "+VBAT"]), netlist=NETLIST + joined("+VBAT") + "VABT,J1,4,,,\n")
    bad, notes = files(also({"net": "VSYS", "reason": "a probe goes here"}), body)
    check("... unless an entry says that it ends there", not bad and "VSYS ends at J1.4 -- a probe goes here" in notes
          and "VYSS" not in notes, bad + notes)

    # A net with a pour is a supply, whatever `patterns` says, and a board may have no pour.
    body = NETLIST + joined("VSYS") + "VYSS,J1,4,,,\n"
    alone = files(netlist=body)
    check("a contact named like a net that is no supply is listed", not alone[0]
          and "VYSS (J1.4, and there is a net VSYS)" in alone[1], alone)
    one("... and refused when that net has a pour", "net VYSS has one pin, J1.4, so it joins nothing. Did you mean VSYS?",
        add("zones.pour", {"net": "VSYS", "layer": "In2_Cu", "clearance_mm": 0.2, "min_thickness_mm": 0.2}), netlist=body)
    for how, change in (("no [zones]", lambda c: c.pop("zones")), ("no pour in it", put("zones", {}))):
        bad, notes = files(change)
        check(f"a board with {how} is read like any other", "one pin" not in bad and "nothing joins" not in bad, bad + notes)

    # Whatever the names are, the file has an answer: what the messages say to
    # write ends every question, and no such entry is refused.
    rnd = random.Random(5)
    words = ("GND G_ND GDN GMD AGND AGDN VBUS VBSU VBOS V_BUS VSYS VYSS VSSY VREF VRF +VCC V_CC VC_C nWR WR_N PWR N_IN IN_N "
             "IN_P 3V3 3.3V +3V3 5V 5V0 nRST RST_N RST# DVD_IO VDD_IO").split()
    stuck = []
    for _ in range(300):
        pick = rnd.sample(words, 7)
        rows = NETLIST + joined(*(n for n in pick[:4] if n not in ("GND", "VCC"))) + "".join(
            f"{n},J1,{i},,,\n" for i, n in enumerate(pick[4:], 4) if n not in ("GND", "VCC"))
        entries: list[dict] = []
        for _ in range(12):
            bad, notes = files(lambda c: (put("nets.power.patterns", ["V*", "*GND", "*V*"])(c),
                                          c.update(netlist={"accept": list(entries)})), rows)
            ask = "\n".join(line for line in (bad + "\n" + notes).split("\n") if "accepted:" not in line)
            more = [{"net": a, "beside": b, "reason": "r"} for a, b in
                    re.findall(r'\[\[netlist\.accept\]\] net = "(.+?)", beside = "(.+?)"', ask)]
            more += [{"net": a, "reason": "r"} for a in re.findall(r"net (\S+) has one pin", ask)]
            if not more:
                break
            entries += more
        if bad or more:
            stuck.append((pick, bad, notes))
    check("what the messages say to write ends them, in 300 netlists of slips", not stuck, stuck[:2])

    ok = add("netlist.accept", {"net": "+3V3", "reason": "a probe goes here"})
    one("an accepted contact hides no slip of the same name", "3V3 (R20.1 and 1 more, line 12) and 3.3V (R21.1",
        ok, netlist=NETLIST + "+3V3,J1,4,,,\n" + joined("3V3", "3.3V"))

    caps = "".join(f"G_ND,C{i},2,,,\nVCC,C{i},1,,,\n" for i in (1, 2))
    part = lambda c: c["part_rules"].append({"prefix": "C", "symbol": "Device:C", "footprint": "C_0603"})  # noqa: E731
    one("one name in two spellings is two nets, however many pins they have",
        "GND (U1.1 and 2 more, line 2) and G_ND (C1.2 and 1 more, line 11): one name spelled 2 ways",
        part, netlist=NETLIST + caps)
    ok = add("netlist.accept", {"net": "G_ND", "beside": "GND", "reason": "the quiet side of L1"})
    bad, notes = files(lambda c: (part(c), ok(c)), NETLIST + caps)
    check("... unless the file says why they are apart", not bad and "the quiet side of L1" in notes, bad)
    one("... and that entry is for those two alone", "GND (U1.1 and 2 more, line 2) and G_ND (C1.2 and 1 more, line 11) "
        "and GND_ (R20.1", lambda c: (part(c), ok(c)), netlist=NETLIST + caps + joined("GND_"))
    two = "P1_2,U1,4,,,\nP1_2,J1,4,,,\nP12,U1,5,,,\nP12,J1,5,,,\n"
    check("a mark between two digits says something", files(netlist=NETLIST + two)[0] == "")
    bad, notes = files(netlist=NETLIST.replace("Note\n", "Note,Supplier\n", 1).replace("the metal pad", "the metal pad,x"))
    check("a column nothing reads is noted", not bad and "a column no pass reads: Supplier" in notes, bad + notes)

    one("two rows for one pad count as one pin", "net SHELL has one pin", lambda c: c.update(pin_alias=[
        {"ref": "U1", "pin": "S1", "lib_pin": "10"},
        {"ref": "U1", "pin": "S2", "lib_pin": "10", "skip": True}]),
        netlist=NETLIST + "SHELL,U1,S1,,,\nSHELL,U1,S2,,,\n")


def fab() -> None:
    one("a clearance the fab cannot hold", "clearance 0.015 mm (minimum 0.09)",
        put("route.clearance_mm", 0.015))
    one("a track the fab cannot etch", "track_width_mm = 0.05: the fab's smallest track is 0.09",
        put("route.track_width_mm", 0.05))
    one("a via that is nearly all hole", "leaves a ring of 0.025 mm",
        put("route", {"via_size_mm": 0.35, "via_drill_mm": 0.3}))
    two = {"build": {"width_mm": 50.0, "height_mm": 40.0, "layers": 2}, "layers": {}, "zones": {}}
    one("the same track on two layers has another limit", "smallest track is 0.1 mm",
        lambda c: (c.update(copy.deepcopy(two)), put("route.track_width_mm", 0.095)(c)))
    bad, notes = files(lambda c: (put("route.track_width_mm", 0.05)(c), add("fab.limits.accept", {
        "check": "track", "match": "0.05", "reason": "ordered by hand from another fab"})(c)))
    check("an accepted limit is noted, and judged on the board", not bad and "accept" in notes, bad)
    one("rules that contradict each other", "lets the router closer to the board edge than DRC",
        put("route.edge_clearance_mm", 0.3))
    pour = lambda **more: lambda c: c["zones"]["pour"][0].update(more)  # noqa: E731
    one("a pad's thermal gap the fab cannot hold", "thermal_gap_mm = 0.02: the fab's smallest gap is 0.09",
        pour(thermal_gap_mm=0.02))
    one("spokes the fab cannot etch", "thermal_bridge_mm = 0.03", pour(thermal_bridge_mm=0.03))
    one("a pour nearer to other nets than the fab can", "clearance_mm = 0.05: the fab's smallest gap",
        pour(clearance_mm=0.05))
    one("a decimal lost in the least width of power", "[nets.power] min_width_mm = 0.04",
        put("nets.power.min_width_mm", 0.04))
    one("no floor under a pad's own clearance", "[rules] min_clearance_mm = 0",
        put("rules.min_clearance_mm", 0))


def contradictions() -> None:
    """Two numbers of which one pass keeps the first and a gate the second."""
    one("DRC's clearance over the router's", "min_clearance_mm = 0.2 is more than [route] clearance_mm = 0.15",
        put("rules.min_clearance_mm", 0.2))
    for key, value, want in (("min_track_width_mm", 0.3, "[route] track_width_mm = 0.25 is under"),
                             ("min_via_diameter_mm", 0.7, "[route] via_size_mm = 0.6 is under"),
                             ("min_through_hole_diameter_mm", 0.35, "[route] via_drill_mm = 0.3 is under"),
                             ("min_via_annular_width_mm", 0.2, "leaves a ring of 0.15 mm, under [rules]")):
        one(f"DRC's {key} over what is laid", want, put(f"rules.{key}", value))
    target = {"ref": "U1", "track_width_mm": 0.15, "via_size_mm": 0.45, "via_drill_mm": 0.2}
    bad, _ = files(lambda c: (put("rules.min_track_width_mm", 0.2)(c), add("fanout.target", target)(c)))
    check("... the escapes of one part count too", "[[fanout.target]] U1 track_width_mm = 0.15" in bad, bad)
    check("... and equal numbers are no contradiction", files(lambda c: (
        put("rules.min_track_width_mm", 0.15)(c), put("rules.min_via_diameter_mm", 0.45)(c),
        put("rules.min_clearance_mm", 0.15)(c), add("fanout.target", target)(c)))[0] == "")
    check("... nor is a thin neck in a pour, which is no track", files(lambda c: (
        put("rules.min_track_width_mm", 0.25)(c), put("nets.power.min_width_mm", 0.2)(c)))[0] == "")
    bad, notes = files(put("rules.min_copper_edge_clearance_mm", 0.8))
    check("an edge distance only DRC knows is noted", not bad and "[route] edge_clearance_mm = 0.8" in notes, notes)
    one("a limit on planes for a board without one", "max_plane_islands", lambda c: (
        c.pop("layers"), put("route.islands.max_plane_islands", 1)(c)))

    tongue = put("frame.outline_bbox", [0, 0, 50, 42])
    one("an outline that is not the board that is made", "[build] makes a board of 50 x 40 mm, and [frame] "
        "outline_bbox says 50 x 42", tongue)
    bad, notes = files(lambda c: (tongue(c), put("hooks.pre_snapshot", "add-tongue {board}")(c)))
    check("... is noted when a script of the board's own may draw the rest",
          not bad and "outline_bbox says 50 x 42. A pre_snapshot script may draw the rest" in notes, bad + notes)
    one("fewer holes than counted", "[mounting_holes] count = 4, and positions has 1", put("mounting_holes.count", 4))
    one("more marks than counted", "[fiducials] count = 0, and positions has 1", put("fiducials.count", 0))
    one("a critical class that asks for nothing", "[[route.critical]] in sets no limit",
        add("route.critical", {"name": "in", "nets": ["VCC"], "reason": "r", "escape_mm": 1.0}))
    check("... no via at all is a limit", files(add("route.critical", {
        "name": "in", "nets": ["VCC"], "reason": "r", "max_vias": 0}))[0] == "")

    crit = {"name": "in", "nets": ["VCC"], "reason": "r", "width_mm": 0.2}
    least = put("nets.power.min_width_mm", 0.3)
    one("a critical class thinner than its power net may be", "VCC is a power net and needs 0.3",
        lambda c: (least(c), add("route.critical", crit)(c)))
    ledger = {"net": "VCC", "layer": "F_Cu", "min_width_mm": 0.2, "reason": "r"}
    check("... passes where the ledger lets it", files(lambda c: (
        least(c), add("route.critical", {**crit, "layers": ["F.Cu"]})(c),
        add("nets.power.accept", ledger)(c)))[0] == "")
    over = {"name": "clk", "nets": ["SDA_3V3"], "reason": "r", "over_plane": {"net": "GND", "layer": "In2_Cu"}}
    one("a net that must run over a plane nobody pours", "no [[zones.pour]] puts GND on In2_Cu",
        add("route.critical", over))
    check("... and over one that is there", files(add("route.critical", {
        **over, "over_plane": {"net": "GND", "layer": "In1.Cu"}}))[0] == "")


def strays() -> None:
    """Places in KiCad's page millimetres are beside a board of 50 x 40."""
    box = {"x1": 100.0, "y1": 61.0, "x2": 126.0, "y2": 68.0}
    keepout = {"name": "antenna", **box}
    for name, change in (
            ("[[keepouts]] antenna", add("keepouts", keepout)),
            ("[[placement.keepout]] number 1", add("placement.keepout", box)),
            ("[[thermal_vias]] slug", add("thermal_vias", {"name": "slug", "min_count": 4, **box})),
            ("[[silk.text]] REV A", add("silk.text", {"text": "REV A", "x": 100, "y": 5})),
            ("[[silk.line]] number 1", add("silk.line", box)),
            ("[mounting_holes] H2 at (120, 66)", put("mounting_holes.positions", [[4.0, 4.0], [120, 66]])),
            ("[fiducials] FID1 at (3, 41)", put("fiducials.positions", [[3, 41]])),
            ("[[zones.pour]] #2 (VCC on F_Cu): it", add("zones.pour", {
                "net": "VCC", "layer": "F_Cu", "clearance_mm": 0.2, "min_thickness_mm": 0.2,
                "bbox": [105, 65, 117, 70]}))):
        one(f"{name} beside the board", f"{name} is off the board, which goes from (0, 0) to (50, 40)", change)
    one("an area of no height", "[[keepouts]] antenna has no width or no height",
        add("keepouts", {**keepout, "x1": 1.0, "x2": 9.0, "y1": 5.0, "y2": 5.0}))
    edge = {"x1": 38.0, "y1": 45.0, "x2": 60.0, "y2": 39.0}
    check("an area may hang over the edge, a hole be a notch in it, and print stand on it", files(lambda c: (
        add("keepouts", {**keepout, **edge})(c), put("mounting_holes.diameter_mm", 3.2)(c),
        put("mounting_holes.positions", [[-1.0, 20.0]])(c),
        add("silkscreen.accept", {"x1": 50, "y1": 0, "x2": 55, "y2": 40, "reason": "r"})(c)))[0] == "")
    check("[frame] says where the finished board is", files(lambda c: (
        put("frame.outline_bbox", [85, 35, 135, 75])(c), put("mounting_holes", {})(c),
        put("fiducials", {})(c), add("keepouts", keepout)(c)))[0] == "")


def boms() -> None:
    with tempfile.TemporaryDirectory() as td:
        here = Path(td)

        def bom(*rows: str, head: str = "Comment,Designator,Footprint,LCSC Part #") -> None:
            (here / "bom.csv").write_text("\n".join([head, *rows]) + "\n")
        chip, conn, res = "chip,U1,SO8,C1", "conn,J1,JST,C2", "10k,R1,0603,C3"
        jlc = put("fab.jlc", {"bom_csv": "bom.csv"})
        one("a BOM that is not there", "[fab.jlc] bom_csv names bom.csv, which is not there", jlc, here=here)
        bom(chip, conn)
        one("a part the BOM forgot", "bom.csv does not have R1", jlc, here=here)
        bom(chip, conn, res)
        check("a BOM with every part passes", files(jlc, here=here)[0] == "")
        one("a part not to be fitted, in the BOM", "bom.csv lists R1, which board.toml marks dnp",
            lambda c: (jlc(c), put("parts.R1", {"dnp": True})(c)), here=here)
        both = {"bom_csv": "bom.csv", "not_assembled": [{"ref": "R1", "reason": "fitted by hand"}]}
        bom(chip, conn)
        check("a part fitted by hand need not be in it", files(put("fab.jlc", both), here=here)[0] == "")

        bom(chip, conn, "10k,R1,0603,")
        bad, notes = files(jlc, here=here)
        check("a line without a part number is said, and does not stop a board that is still being drawn",
              bad == "" and "no part number of JLCPCB's (C and digits) for R1" in notes, bad or notes)

        def refused(change) -> str:
            said = io.StringIO()
            try:
                with contextlib.redirect_stderr(said):
                    files(change, here=here)
            except SystemExit:
                return said.getvalue()
            return "nothing was said"
        bom(chip, conn, res, head="Value,Designator,Footprint,LCSC Part #")
        said = refused(lambda c: (jlc(c), put("schematic.bom", "bom.csv")(c),
                                  put("schematic.bom_value_column", "Value")(c)))
        check("a BOM the exporter could not read is refused here, before the route",
              "no 'Comment' column" in said and "[fab.jlc] has the columns" in said, said)
        bom(chip, conn, res, head="Comment,Designator,Footprint,LCSC")
        said = refused(jlc)
        check("... one whose numbers are in a column of another name", "no 'LCSC Part #' column" in said, said)
        bom(chip, conn, res, "a reel of tape,,,C9")
        said = refused(jlc)
        check("... and one that orders a part for nothing on the board",
              "line 5 (C9) has a part number and no Designator" in said, said)

        bom(chip, conn, res)
        built = {"ref": "J1", "lcsc": "C2", "rotation": 0, "reason": "order 1, assembled right"}
        check("evidence from a built board is about the part that was built",
              files(put("fab.jlc", {"bom_csv": "bom.csv", "proven": [built]}), here=here)[0] == "")
        one("... and says nothing of the one that took its place", "[[fab.jlc.proven]] J1 is about C7, and the BOM has C2",
            put("fab.jlc", {"bom_csv": "bom.csv", "proven": [{**built, "lcsc": "C7"}]}), here=here)
        for name in ("small_BOM.csv", "small_CPL.csv"):
            (here / "fab" / "jlcpcb").mkdir(parents=True, exist_ok=True)
            (here / "fab" / "jlcpcb" / name).write_text((here / "bom.csv").read_text())
            one(f"a BOM where the export deletes and writes its own: {name}", f"[fab.jlc] bom_csv names {name} in ",
                put("fab.jlc", {"bom_csv": f"fab/jlcpcb/{name}"}), here=here)
        check("... beside them it is safe", files(lambda c: (
            put("fab.jlc", {"bom_csv": "fab/jlcpcb/small_BOM.csv"})(c), put("fab.out_dir", "out")(c)), here=here)[0] == "")

        one("a script that is not there", "[hooks] post_route names tidy.py, which is not there",
            put("hooks.post_route", ["tidy.py", "echo {board}"]), here=here)
        one("... nor one that is given arguments", "[hooks] pre_snapshot names {board_dir}/tools/rf.py, which",
            put("hooks.pre_snapshot", ["python3 {board_dir}/tools/rf.py --board {board} notes.py"]), here=here)
        (here / "there.sh").write_text("true\n")
        check("a command the shell has to read is left to the shell", files(put("hooks.pre_snapshot", [
            "cd tools && python3 rf.py", "sh there.sh gone.py", "{python} $TOOL.py",
            "bash -c 'python3 tools/rf.py {board}'"]), here=here)[0] == "")
        check("... and a program without a folder to the PATH", files(put("hooks.pre_snapshot", [
            "esptool.py --version", "tidy.sh {board}", "tidy.sh", "A=b/c.py esptool.py"]), here=here)[0] == "")
        (here / "my tools").mkdir()
        (here / "my tools/lay.py").write_text("")
        for cmd in ('python3 "my tools/rfx.py"', r"A=1 /bin/sh -e my\ tools/rfx.py {board}", "'my tools/rfx.py' {board}"):
            one(f"a script that is not there, in a folder with a space: {cmd}", "names my tools/rfx.py, which is not",
                put("hooks.pre_snapshot", [cmd]), here=here)
        check("... and one that is", files(put("hooks.pre_snapshot", [
            'python3 "my tools/lay.py" {board}', "ssh host 'python3 tools/rf.py'", "python3 -c 'import rf.py'"]),
            here=here)[0] == "")
        right = ["python3 tools/*.py", "chmod +x tools/*.sh", "uv run --directory tools rf.py", "python3 ~/pcb/rf.py",
                 'bash -lc "tools/launch rf.py"', "blender --python tools/rf.py", "python3 -m tools.rf", "make -f rf.sh"]
        check("... and what only the shell or another program can judge", files(put("hooks.pre_snapshot", right),
              here=here)[0] == "", files(put("hooks.pre_snapshot", right), here=here)[0])

        bom(chip, conn, '10k,"R1,R7",0603,C3', "screw,H1,,")
        one("a line for a part this board does not have", "bom.csv lists H1, R7, and netlist.csv has no such part",
            jlc, here=here)
        check("... which a script of the board's own may add", files(lambda c: (
            jlc(c), put("hooks.pre_snapshot", "add-part {board}")(c)), here=here)[0] == "")
        loose = [{"ref": r, "reason": "glued on by hand"} for r in ("H1", "R7")]
        check("... or that not_assembled names, a screw or a heat sink", files(put("fab.jlc", {
            "bom_csv": "bom.csv", "not_assembled": loose}), here=here)[0] == "")
        one("... and that has to be in the BOM", "[[fab.jlc.not_assembled]] HS9: netlist.csv has no part HS9",
            put("fab.jlc", {"bom_csv": "bom.csv", "not_assembled": [*loose, {"ref": "HS9", "reason": "r"}]}), here=here)
        one("a part in the BOM and fitted by hand", "bom.csv lists R1, and [[fab.jlc.not_assembled]] says the fab",
            put("fab.jlc", {"bom_csv": "bom.csv", "not_assembled": [*loose, {"ref": "R1", "reason": "r"}]}), here=here)
        bad, notes = files(put("schematic.bom", "bom.csv"), here=here)
        check("a BOM that only the schematic reads may have more on it", not bad and "lists H1, R7, and" in notes, bad)
        bom(chip, "conn,J-1,JST,C2", res)
        bad, _ = files(lambda c: (jlc(c), c["parts"].update({"J-1": c["parts"].pop("J1")}),
                                  c["floorplan"]["place"][1].update(ref="J-1")),
                       NETLIST.replace(",J1,", ",J-1,"), here=here)
        check("a part whose name has a dash in it is a part", bad == "", bad)
        bom(chip, conn, "10k,R1 (DNP),0603,C3", "stencil,-,,")
        one("a remark among the designators", "bom.csv has (DNP), - among the designators, and that is no part",
            jlc, here=here)
        bom(chip, conn, res, head="Comment, Designator ,Footprint,LCSC Part #")
        check("a column whose name has a space at its end is read", files(jlc, here=here)[0] == "")
        bom(chip, conn, res, head="Comment,Ref ,Ref,LCSC Part #")
        p = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import _lib; from "
                            "pathlib import Path; _lib.load_bom(Path(sys.argv[2]), {'bom_designator_column': 'Ref'})",
                            str(HERE), str(here / "bom.csv")], capture_output=True, text=True)
        check("... and refused when it is there twice", p.returncode == 1 and "more than one 'Ref' column" in p.stderr,
              p.stderr)

        for key in ("vendor_dir", "footprint_dirs", "symbol_dirs"):
            one(f"a library folder that is not there: {key}", f"[libs] {key} names boughtt, which is not there",
                put(f"libs.{key}", "boughtt" if key == "vendor_dir" else ["boughtt", "/usr/share/none"]), here=here)


# --------------------------------------------------------------------------
# the board
# --------------------------------------------------------------------------

OUT = (100.0, 60.0, 150.0, 100.0)       # page mm: 50 x 40


def pad(num: str, x: float, net: str, kind: str = 'smd rect', layers: str = '"F.Cu" "F.Mask"') -> str:
    return (f'(pad "{num}" {kind} (at {x} 0) (size 0.8 0.8) (layers {layers})'
            + (f' (net "{net}")' if net else "") + ")")


PARTS = {   # ref: (footprint, x, y (board frame), rotation, side, pads)
    "U1": ("small:SOIC-8-EP", 20.0, 25.0, 90, "F.Cu",
           [pad("1", -2, "GND"), pad("2", -1, "SDA_3V3"), pad("3", 1, "VCC"), pad("9", 0, "GND"),
            pad("", 0, "", layers='"F.Paste"')]),
    "J1": ("small:JST_3-1MP", 5.0, 10.0, 0, "B.Cu",
           [pad("1", -2, "GND"), pad("2", -1, "SDA_3V3"), pad("3", 1, "VCC"), pad("MP", 4, ""),
            pad("", 6, "", "np_thru_hole circle", '"*.Cu"')]),
    "R1": ("small:R_0603", 33.0, 12.0, 0, "F.Cu", [pad("1", -1, "VCC"), pad("2", 1, "SDA_3V3")]),
    "H1": ("MountingHole", 4.0, 4.0, 0, "F.Cu", [pad("", 0, "", "np_thru_hole circle", '"*.Cu"')]),
    "FID1": ("Fiducial", 45.0, 35.0, 0, "F.Cu", [pad("", 0, "")]),
}


def board(parts: dict, layers=("F.Cu", "In1.Cu", "In2.Cu", "B.Cu")) -> str:
    out = ["(kicad_pcb (version 20241229)", "(layers " + " ".join(
        f'({i} "{n}" signal)' for i, n in enumerate(layers)) + ' (25 "Edge.Cuts" user))',
        '(net 0 "") (net 1 "GND") (net 2 "VCC") (net 3 "SDA_3V3")',
        f"(gr_rect (start {OUT[0]} {OUT[1]}) (end {OUT[2]} {OUT[3]}) (layer \"Edge.Cuts\"))"]
    for ref, (fp, x, y, rot, side, pads) in parts.items():
        out.append(f'(footprint "{fp}" (layer "{side}") (at {OUT[0] + x} {OUT[3] - y} {rot}) '
                   f'(property "Reference" "{ref.strip()}" (at 0 0) (layer "F.SilkS")) '
                   + " ".join(pads) + ")")
    return "\n".join(out) + ")\n"


def on_board(change=None, cfg_change=None, layers=None) -> tuple[str, str]:
    parts = {k: list(v) for k, v in copy.deepcopy(PARTS).items()}
    if change:
        change(parts)
    cfg = copy.deepcopy(CFG)
    if cfg_change:
        cfg_change(cfg)
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "b.kicad_pcb"
        path.write_text(board(parts, *([layers] if layers else [])))
        bad, notes = cc.check_board(cfg, _netlist.parse(NETLIST), path)
    return "\n".join(bad), "\n".join(notes)


def wrong(name: str, want: str, change=None, **kw) -> None:
    bad, _notes = on_board(change, **kw)
    check(name, want in bad and bad.count("\n") == want.count("\n"), bad or "nothing was said")


def set_pad(ref: str, i: int, *new: str):
    def change(parts: dict) -> None:
        parts[ref][5][i:i + 1] = new
    return change


def boards() -> None:
    bad, notes = on_board()
    check("the board that was described passes, and the mounting pad is named",
          not bad and notes == "mounting pads (MP) with no row, so on no net: J1", bad + notes)
    # The symbol had no pin for the chip's metal pad: no net, and nothing said so.
    wrong("a chip's metal pad on no net", "U1.9 is on no net, and netlist.csv says GND",
          set_pad("U1", 3, pad("9", 0, "")))
    wrong("a pad that has no row", "U1: no row in netlist.csv for pad(s) 10 of SOIC-8-EP",
          lambda p: p["U1"][5].append(pad("10", 3, "")))
    wrong("a pin the footprint does not have", "netlist.csv has pin(s) 9, and SOIC-8-EP has no such pad",
          set_pad("U1", 3))
    wrong("two pins swapped", "R1.1 is on SDA_3V3, and netlist.csv says VCC\nR1.2 is on VCC",
          lambda p: p["R1"].__setitem__(5, [pad("1", -1, "SDA_3V3"), pad("2", 1, "VCC")]))
    wrong("another footprint than board.toml gives", "R1 has the footprint R_0402, and board.toml "
          "gives it R_0603", lambda p: p["R1"].__setitem__(0, "small:R_0402"))
    wrong("a part that is not there", "not on the board: R1", lambda p: p.pop("R1"))
    extra = lambda p: p.update(LOGO1=["x:Logo", 9.0, 9.0, 0, "F.Cu", []])  # noqa: E731
    wrong("a part nobody listed", "in neither netlist.csv nor board.toml: LOGO1", extra)
    bad, notes = on_board(extra, put("hooks.post_route", "logo.py"))
    check("...is noted when the board has scripts of its own", not bad and "LOGO1" in notes, bad)
    twice = lambda p: p.update({"R1 ": p["R1"]})  # noqa: E731
    wrong("a part twice", "on the board more than once: R1", twice)
    bad, _notes = on_board(twice, put("hooks.post_route", "logo.py"))
    check("...which no script of the board's own excuses", "more than once: R1" in bad, bad)
    wrong("a part moved in board.toml after the build", "[[floorplan.place]] U1: on the board it is at "
          "(20.00, 25.00), not (21.00, 25.00)",
          cfg_change=lambda c: c["floorplan"]["place"][0].update(x=21.0))
    wrong("a part turned the other way", "U1: on the board it is turned 270 degrees, not 90",
          lambda p: p["U1"].__setitem__(3, -90))
    wrong("a part on the other side", "J1: on the board it is on the top, not the bottom",
          lambda p: p["J1"].__setitem__(4, "F.Cu"))
    check("a part the placer may move may stand anywhere", on_board(
        lambda p: p["R1"].__setitem__(1, 40.0))[0] == "")
    wrong("a hole that moved", "[mounting_holes] H1: on the board it is at (4.50, 4.00)",
          lambda p: p["H1"].__setitem__(1, 4.5))
    wrong("a mark that is gone", "[fiducials] FID1: not on the board", lambda p: p.pop("FID1"))
    wrong("a part beside the board", "beside the board, not on it: R1", lambda p: p["R1"].__setitem__(1, 120.0))
    check("... one that hangs over its edge is on it", on_board(lambda p: p["R1"].__setitem__(1, 50.9))[0] == "")
    wrong("fewer layers than were asked for", "the board has the copper layers F_Cu, B_Cu, and "
          "board.toml asks for F_Cu, In1_Cu, In2_Cu, B_Cu", layers=("F.Cu", "B.Cu"))
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "b.kicad_pcb"
        path.write_text(board({k: v for k, v in PARTS.items() if k in ("U1", "J1", "R1")}))
        fresh = cc.check_board({k: v for k, v in CFG.items()}, _netlist.parse(NETLIST), path, placed=False)
        check("a board only just made is not asked where its parts stand", fresh[0] == [], fresh[0])
        path.write_text(board({**{k: v for k, v in PARTS.items() if k in ("U1", "J1", "R1")},
                               "U1 ": PARTS["U1"]}))
        fresh = cc.check_board(dict(CFG), _netlist.parse(NETLIST), path, placed=False)
        check("...but whether one is there twice", fresh[0] == ["on the board more than once: U1"], fresh[0])
    check("a paste opening and a peg are no pads", [p.number for p in _boardtext_pads("J1")] ==
          ["1", "2", "3", "MP"])


def _boardtext_pads(ref: str):
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "b.kicad_pcb"
        path.write_text(board(PARTS))
        return [p for p in _boardtext.load_board(path).parts[ref].pads if p.copper]


# --------------------------------------------------------------------------
# the build it came from
# --------------------------------------------------------------------------


def hook_lists() -> None:
    """Which files a board with scripts of its own is held to."""
    tree = ("hook.py", "sizes.csv", "bom.csv", "firmware/main.py", "steps/10_line.py", "my tools/lay.py", "my tools/w.csv",
            "tools/rf.py", "tools/geo/arcs.py", "tools/after.py", "tools/Makefile", "tools/widths.csv", "tools/launch",
            "tools/rf.py~", "tools/.old.py", "tools/plan.toml", "tools/out/made.py", "build/x.py", "build/x.csv", "review/y.py",
            "b.kicad_pcb", "b.best.kicad_pcb", "pre_route.kicad_pcb", "pre_route.inputs.json", "fp-lib-table",
            "netlist.csv", "board.toml", "jlc_offsets.json", "floorplan.auto.toml", "freerouting.log", "board.4711.dsn",
            "~b.kicad_pcb.lck", "b.kicad_pro", "b-netlist.kicad_net", "made.kicad_sym", "kicad_tools_pwr.kicad_sym",
            "../common/rf.py", "../common/geo.py", "../common/more/arcs.py",
            "../common/w.csv", "../beside.py", "my tools/args.txt", "_autosave-b.kicad_pcb", "board.4711.pre.kicad_pcb",
            "b.fill.kicad_prl", "near/b.antenna.kicad_pcb", "near/rf.inputs.json", "near/board.2.csv")
    # What the tool writes in build, in review and in the folder for the fab.
    def said(script: str, name: str) -> str:
        return re.search(rf'^{name} = "([^"]+)"', (HERE / script).read_text(), re.M)[1]
    reports = [*re.findall(r"\$\(BOARD_DIR\)/((?:build|review)/[\w./-]+\.\w+)", (HERE.parents[1] / "Makefile").read_text()),
               f"build/{said('route.py', 'KEEP_DIR')}/manifest.json", f"build/{said('assembly_check.py', 'VERDICT')}",
               f"tools/out/{said('_assembly.py', 'SOURCE_STAMP')}", "build/CPL.kicad.csv", "build/easyeda/C1.json",
               "review/kicad/b-F_Cu.svg", "review/b-F_Cu.png", "review/b-In1_Cu.svg", "review/critical/index.html",
               "review/critical/hs__CLK.svg", "tools/out/b-F_Cu.gbr", "tools/out/b-PTH.drl", "tools/out/b-job.gbrjob",
               "tools/out/b.d356", "tools/out/b-pos.csv", "tools/out/b_gerbers.zip", "tools/out/jlcpcb/b_BOM.csv",
               "tools/out/jlcpcb/b_CPL.csv"]
    tree += tuple(reports)
    tools = ["tools/Makefile", "tools/after.py", "tools/link.py", "tools/rf.py"]
    common = ["../common/geo.py", "../common/rf.py"]
    with tempfile.TemporaryDirectory() as td:
        top = (Path(td) / "a board").resolve()
        for name in tree:
            f = top / name
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(name)
        (top / "tools/link.py").symlink_to("../../common/rf.py")
        (top / "tools/up").symlink_to("..")
        (top / "tools/nowhere.py").symlink_to("none.py")
        (top / "lib").symlink_to("../common")
        os.mkfifo(top / "tools/pipe.py")            # nobody writes into it, so a reader waits for ever
        on = _inputs.Files(top / "b.kicad_pcb", top / "pre_route.kicad_pcb", top / "board.toml", top / "netlist.csv")

        def holds(name: str, cmd, held: list[str], unseen: bool = False, **hooks) -> None:
            cfg = {"hooks": {"pre_snapshot": cmd, **hooks},
                   "fab": {"out_dir": "tools/out", "jlc": {"corrections_file": "jlc_offsets.json"}}, "libs": {"name": "made"},
                   "floorplan": {"auto_file": "tools/plan.toml"}}
            got, said = _inputs.hook_files(cfg, on), _inputs.unseen(cfg, on)
            check(name, list(got) == sorted(held) and bool(said) == unseen, (got, said))

        for cmd in ("tools/rf.py", "python3 -u tools/rf.py {board}", "{python} {board_dir}/tools/rf.py", "cd tools && python3 rf.py",
                    "bash -c 'python3 tools/rf.py {board}'", 'python3 "$PCB_BOARD_DIR/tools/rf.py"', "python3 ${PWD}/tools/rf.py",
                    "python3 steps/../tools/rf.py", f"python3 '{top}/tools/rf.py'", "make -f tools/Makefile",
                    "PYTHONPATH=lib:firmware python3 tools/rf.py"):
            holds(f"held to the file that is named, and to the scripts beside it: {cmd.replace(str(top), '...')}", cmd, tools)
        holds("... to one without a name for a script", "tools/launch {board}", [*tools, "tools/launch"])
        for cmd in ('python3 "my tools/lay.py"', "cd 'my tools' && python3 lay.py"):
            holds(f"... in a folder with a space in its name: {cmd}", cmd, ["my tools/lay.py"])
        holds("... beside the board", "python3 ../common/rf.py", common)
        holds("... one up, where other boards may lie", "python3 ../beside.py", ["../beside.py"])
        holds("... behind a link, and to those beside the file it leads to", "tools/link.py", [*tools, *common])
        holds("... in a folder behind a link", "python3 lib/rf.py", ["lib/geo.py", "lib/rf.py"])
        holds("... from such a folder", "cd lib && python3 ../common/rf.py", common)
        holds("... in the board's own folder, and not to those below it", "hook.py", ["hook.py"])
        holds("... by each command", ["tools/rf.py", "python3 steps/10_line.py"], [*tools, "steps/10_line.py"])
        holds("a table that is named", "tools/rf.py --widths=tools/widths.csv,sizes.csv", ["hook.py", *tools, "sizes.csv", "tools/widths.csv"])
        for arg in ('--widths="my tools/w.csv"', "--widths='my tools/w.csv'", '"--widths=my tools/w.csv"'):
            holds(f"... in one word with its option: {arg}", f"tools/rf.py {arg}", [*tools, "my tools/lay.py", "my tools/w.csv"])
        for arg in ("@sizes.csv", "-r @sizes.csv", "--from=@sizes.csv"):
            holds(f"... as a file of arguments: {arg}", f"python3 steps/10_line.py {arg}", ["hook.py", "sizes.csv", "steps/10_line.py"])
        holds("... with a space in its name", 'python3 steps/10_line.py "@my tools/args.txt"',
              ["my tools/args.txt", "my tools/lay.py", "steps/10_line.py"])
        holds("a script that post_route names too", "tools/rf.py", tools, post_route=["python3 tools/rf.py {board}"])
        holds("not the board itself, nor what the tool writes",
              "python3 tools/rf.py b.kicad_pcb b.best.kicad_pcb pre_route.inputs.json netlist.csv board.toml tools/plan.toml "
              "made.kicad_sym b-netlist.kicad_net freerouting.log jlc_offsets.json fp-lib-table", tools)
        check("the Makefile says where most reports go", {"build/route.json", "build/score.json", "review/placement.svg"}
              < set(reports), reports)
        for report in reports:
            holds(f"nor its reports, which are others after each route: {report}", f"python3 tools/rf.py --last {report}", tools)
            holds("... listed", "tools/rf.py", tools, unseen=True, files=[report])
        # Where the tool writes too, another file is the owner's when somebody names it.
        holds("a script of the owner's in `build`", "python3 build/x.py", ["build/x.py"])
        holds("... in the folder for the fab", "python3 tools/out/made.py", ["tools/out/made.py"])
        holds("... and a table", "python3 review/y.py --stackup build/x.csv", ["build/x.csv", "build/x.py", "review/y.py"])
        its = os.path.relpath(HERE / "place.py", top)
        holds("nor the machine's files and the tool's own passes", f"/usr/bin/python3 {its} /etc/hosts steps/10_line.py", ["steps/10_line.py"])
        holds("... which are known without a word", f"python3 {its} --board {{board}}", [])

        for cmd in ("make", "make -C tools", "python3 -m tools.rf", "for f in steps/*.py; do python3 $f; done", "/opt/rf {board}",
                    "python3 -c '" + "print(1);" * 99 + "'", "python3 -m rf b.kicad_pcb", "echo 'x"):
            holds(f"a command that names no file is told: {cmd[:40]}", cmd, [], unseen=True)
            holds("... unless the owner says what counts", cmd, [], files=[])
        for cmds in (["", "tools/rf.py"], ["tools/rf.py", "  "], "tools/rf.py"):
            holds("an empty command is none", cmds, tools)
        holds("... and nothing is said of it", ["", " "], [])
        holds("no hook, no files", [], [], files=["tools"])
        own = ["bom.csv", "hook.py", "sizes.csv"]
        for entries, held in (([], []), (["sizes.csv"], ["sizes.csv"]), (["tools"], [*tools, "tools/launch", "tools/widths.csv"]),
                              (["tools/", "tools/geo"], [*tools, "tools/launch", "tools/widths.csv", "tools/geo/arcs.py"]),
                              (["steps/*.py", "../common/*.csv"], ["steps/10_line.py", "../common/w.csv"]), (["*"], own), (["."], own),
                              (["near"], ["near/b.antenna.kicad_pcb", "near/board.2.csv", "near/rf.inputs.json"]),
                              (["build/x.csv", "review/y.py", "tools/out/made.py"], ["build/x.csv", "review/y.py", "tools/out/made.py"]),
                              ([str(top / "sizes.csv"), "none.csv"], ["sizes.csv"])):
            holds(f"[hooks] files = {[e.replace(str(top), '...') for e in entries]} is added to that",
                  "python3 firmware/main.py", ["firmware/main.py", *held], files=entries)
        for entry in ("build", "tools/out/*", "b.kicad_pcb"):
            holds(f"[hooks] files = {[entry]} is told to bring in nothing of the owner's", "python3 firmware/main.py",
                  ["firmware/main.py"], unseen=True, files=[entry])
        holds("board.toml and netlist.csv count without being listed, and nothing is said of them",
              "python3 firmware/main.py", ["firmware/main.py"], files=["netlist.csv", "board.toml", "../a board/netlist.csv"])
        # The same names beside board.toml: the owner's, though they look like the tool's.
        for name in ("b.antenna.kicad_pcb", "rf.inputs.json", "board.2.csv"):
            (top / name).write_text(name)
            holds(f"{name} is the owner's, named", f"python3 steps/10_line.py {name}", ["hook.py", name, "steps/10_line.py"])
            holds("... listed", "steps/10_line.py", ["steps/10_line.py", name], files=[name])
            holds("... and with a pattern", "steps/10_line.py", ["steps/10_line.py", *own, name], files=["*"])
            (top / name).unlink()

        # Many commands and many files, and each is read once.
        read, sha = [], _inputs._sha
        _inputs._sha = lambda f: (read.append(f), sha(f))[1]
        try:
            holds("many commands that name the same files", ["tools/rf.py", "cd tools && python3 after.py"] * 20, [
                *tools, "tools/launch", "tools/widths.csv"], files=["tools", "tools/*"])
        finally:
            _inputs._sha = sha
        check("... have each read once", len(read) == len(set(read)) == 6, len(read))

    bad, _notes = files(put("hooks", {"pre_snapshot": "true", "files": ["rf/*.csv", "tools", "**/*.py"]}))
    check("an entry of [hooks] files that fits nothing is refused", bad == "[hooks] files: rf/*.csv fits no file\n"
          "[hooks] files: tools fits no file\n[hooks] files: **/*.py: `**` does not look into folders below here. "
          "Name each folder", bad)

    # A long file is hashed in pieces, and is the same with other line ends.
    with tempfile.TemporaryDirectory() as td:
        f = Path(td) / "field.csv"
        line = b"0.125,0.25,0.5,1.0,2.0\n"
        for text in (b"", b"\r", line * 100_000, b"x" * ((1 << 20) - 1) + b"\n" + line, b"a\rb\n\nc"):
            f.write_bytes(text)
            one_way = _lib.text_sha(f)
            f.write_bytes(text.replace(b"\n", b"\r\n"))
            check(f"line ends are no other text, {len(text)} bytes", one_way == _lib.text_sha(f)
                  and one_way == hashlib.sha256(text).hexdigest())


def hooks_change() -> None:
    """What a change to one of those files does to the board of the last build."""
    with tempfile.TemporaryDirectory() as td:
        j = Job(td)
        (j.dir / "tools").mkdir()

        def write(**files: str) -> None:
            for name, text in files.items():
                (j.dir / "tools" / name.replace("__", ".")).write_text(text)

        def says(name: str, want: str = "", ok: bool = True) -> None:
            rc, out = j.gate()
            check(name, (rc == 0) == ok and (want in out if want else "since the build" not in out and "last build" not in out
                                             and "pre_snapshot" not in out), out)

        def built(name: str, want: str = "", ok: bool = True) -> None:
            rc, out = j.build()
            check(name, (rc == 0) == ok and want in out, out)

        def edited(name: str, text: str, what: str, **back: str) -> None:
            write(**{name: text})
            says(what, f"tools/{name.replace('__', '.')} changed (it counts for the pre_snapshot hooks)", False)
            write(**back)

        write(rf__py="import geo\n", geo__py="x = 1\n", widths__csv="1\n")
        hook = f'[hooks]\npre_snapshot = "{sys.executable} tools/rf.py"\n'
        j.toml(hook)
        built("a build says what a change of asks for a new one", "to one of these asks for a new build: tools/geo.py, "
              "tools/rf.py. A table, or a script in another folder, counts when [hooks] files lists it")
        says("... and its board passes")
        edited("geo__py", "x = 2\n", "a module edited after the build fails", geo__py="x = 1\n")
        j.toml(hook + f'post_route = "{sys.executable} tools/rf.py"\n')
        edited("rf__py", "x = 2\n", "... and so does a script that runs after the router as well", rf__py="import geo\n")
        j.toml(hook)
        write(new__py="x = 1\n")
        says("... and a script that is new", "tools/new.py is new (it counts", False)
        (j.dir / "tools/new.py").unlink()
        (j.dir / "tools/geo.py").unlink()
        says("... or gone", "tools/geo.py is gone (it counts", False)
        write(geo__py="x = 1\n", widths__csv="2\n")
        says("a table counts when it is listed")

        j.toml(hook + 'files = ["tools/*.csv"]\n')
        says("... and that asks for a build", "tools/widths.csv is new", False)
        built("... which says so", "asks for a new build: tools/geo.py, tools/rf.py, tools/widths.csv.")
        says("... and has its board")
        edited("widths__csv", "3\n", "a listed table that is edited fails", widths__csv="2\n")
        edited("geo__py", "x = 2\n", "... and so does a module, listed or not", geo__py="x = 1\n")
        write(more__csv="1\n")
        says("a new file that the list fits is a change", "tools/more.csv is new", False)
        (j.dir / "tools/more.csv").unlink()
        (j.dir / "tools/widths.csv").unlink()
        says("... and so is one that is gone", "tools/widths.csv is gone", False)
        write(widths__csv="4\n")
        j.toml(hook)
        says("what is taken off the list counts no more")

        # What a hook writes itself is there when the record is made, whether it is new each time or not.
        write(gen__py="import pathlib, time\nfor n in ('runs.csv', 'lay.py'):\n"
                      "    pathlib.Path('tools', n).write_text(f't = {time.time_ns()}')\n")
        for listed in ("", 'files = ["tools"]\n'):
            j.toml(f'[hooks]\npre_snapshot = ["{sys.executable} tools/gen.py tools/lay.py", "tools/lay.py"]\n{listed}')
            for _ in range(2):
                built("a hook that writes a script for the next one gets its board")
                says("... which passes")
        check("... and the build says that it was written", "tools/lay.py, tools/runs.csv: written while the hooks ran. If that "
              "was you and not a hook" in j.build()[1])

        # A log is gone in the next clone when git ignores it, and what the hooks after the router write is
        # another text after each route.
        def after() -> str:
            rc, out = j.run("run_hooks.py", "--stage", "post_route", "--board", str(j.pcb), "--snapshot", str(j.snap))
            return out if rc == 0 else f"exit {rc}: {out}"

        write(log__py="import pathlib\npathlib.Path('tools/rf.log').write_text('12 tracks')\n", lay__py="x = 1\n",
              after__py="import pathlib, time\npathlib.Path('tools/lengths.csv').write_text(str(time.time_ns()))\n"
                        "pathlib.Path('tools/old.csv').unlink(missing_ok=True)\n")
        j.toml(f'[hooks]\npre_snapshot = "{sys.executable} tools/log.py --log tools/rf.log"\n'
               f'post_route = "{sys.executable} tools/after.py"\nfiles = ["tools/*.csv"]\n')
        for time_ in ("first", "second"):       # the second time the log says the same
            write(old__csv="1\n")
            built(f"a hook that writes a log gets its board the {time_} time", "tools/rf.log")
            (j.dir / "tools/rf.log").unlink()
            says("... which passes without the log")
            for _ in range(2):
                out = after()
                says("... and with what the hooks after the router wrote and took away")
        check("... which says what they wrote", "tools/lengths.csv: written while the hooks ran" in out
              and "asks for a new build" not in out, out)
        write(rf__log="13 tracks")
        says("a log that somebody edits is a change", "tools/rf.log changed", False)
        built("... until the next build")
        write(widths__csv="5\n")
        after()
        says("a table edited before the router ends is no work of the hooks", "tools/widths.csv changed", False)
        check("`make route` hands its hooks the build they belong to", re.search(
            r'"--stage", "post_route",.{0,200}?"--snapshot", args\.snapshot', (HERE / "route.py").read_text(), re.S))
        write(widths__csv="4\n")
        j.toml(hook)

        for step in (lambda: j.step("begin"), lambda: j.run("run_hooks.py", *j.hook[4:]), lambda: write(geo__py="x = 4\n")):
            step()
        rc, out = j.step("end")
        check("a file edited after the hooks leaves no board", rc == 1 and "tools/geo.py changed" in out and not j.snap.exists(), out)

        write(Makefile="all:\n\t@true\n")
        silent = "[hooks] pre_snapshot: `make -C tools` names no file by a path from the board's folder"
        j.toml('[hooks]\npre_snapshot = "make -C tools"\n')
        built("a command that names no file is told at the build", silent)
        says("... and at the gate", silent)
        j.toml('[hooks]\npre_snapshot = "make -C tools"\nfiles = ["tools/Makefile"]\n')
        built("... until [hooks] files says what counts", "asks for a new build: tools/Makefile.")
        says("... for good")

    # What a hook writes, and what the owner does in the same minute.
    with tempfile.TemporaryDirectory() as td:
        j = Job(td)
        (j.dir / "rf").mkdir()
        made, widths, owner = j.dir / "rf/made.csv", j.dir / "rf/widths.csv", j.dir / "at work"
        widths.write_text("1\n")
        (j.dir / "rf/make.py").write_text(
            "from pathlib import Path\nf = Path('rf/made.csv')\n"
            "if not f.exists() or f.read_text() != '1 2':\n    f.write_text('1 2')\n")
        (j.dir / "rf/after.py").write_text(
            "import time\nfrom pathlib import Path\nPath('rf/lengths.csv').write_text(str(time.time_ns()))\n"
            "if Path('at work').exists():\n    Path('rf/widths.csv').write_text('2')\n")
        j.toml(f'[hooks]\npre_snapshot = "{sys.executable} rf/make.py"\npost_route = "{sys.executable} rf/after.py"\n'
               'files = ["rf/*.csv"]\n')

        def route() -> str:
            return j.run("run_hooks.py", "--stage", "post_route", "--board", str(j.pcb), "--snapshot", str(j.snap))[1]

        begin = functools.partial(j.step, "begin")
        for before, name in (((), "a build"), ((j.build,), "the next one, where it had nothing to write"),
                             ((begin, begin), "one after two that stopped at once"),
                             ((begin, lambda: j.run("run_hooks.py", *j.hook[4:])), "one after one that stopped at its end")):
            for step in before:
                step()
            rc, out = j.build()
            made.unlink()
            check(f"a table that a hook writes only when it would be another may be gone after {name}",
                  rc == 0 and j.gate()[0] == 0, out + j.gate()[1])
            made.write_text("1 2")
        check("... and nothing is said of it", "written while" not in j.gate()[1], j.gate()[1])
        note = "written while the hooks after the router ran, so after the board was built. If that was you"
        owner.touch()
        out = route()
        check("what is written while the hooks after the router run is named, new or changed",
              "rf/lengths.csv, rf/widths.csv: written while the hooks ran. If that was you" in out, out)
        owner.unlink()
        for again in ("", ", also after another route"):
            rc, out = j.gate()
            check("... and at each gate, as the board may not have it" + again, rc == 0
                  and f"rf/lengths.csv, rf/widths.csv: {note}" in out, out)
            route()
        widths.write_text("3\n")
        rc, out = j.gate()
        check("... and an edit after that fails", rc == 1 and "rf/widths.csv changed" in out and "widths.csv: written" not in out, out)
        j.build()
        route()
        rc, out = j.gate()
        check("... until the next build, which has seen it and knows what the hooks write", rc == 0
              and "written while" not in out, out)


class Job:
    """A board folder, and the two steps that frame a build."""

    def __init__(self, td: str, name: str = ""):
        self.dir = Path(td) / name
        self.dir.mkdir(exist_ok=True)
        self.pcb, self.snap = self.dir / "b.kicad_pcb", self.dir / "pre_route.kicad_pcb"
        (self.dir / "hook.py").write_text("print(1)\n")
        self.toml('[hooks]\npre_snapshot = "hook.py"\nreads = ["mine"]\n[mine]\nx = 1\n')
        self.rows()
        self.pcb.write_text(board(PARTS))

    def toml(self, more: str = "") -> None:
        (self.dir / "board.toml").write_text(
            "[build]\nwidth_mm = 50\nheight_mm = 40\nlayers = 4\n[layers]\nplanes = [\"In1_Cu\"]\n"
            '[parts.U1]\nfootprint = "SOIC-8-EP"\n[parts.J1]\nfootprint = "JST_3-1MP"\n'
            '[parts.R1]\nfootprint = "R_0603"\n[mounting_holes]\npositions = [[4.0, 4.0]]\n'
            "[fiducials]\npositions = [[45.0, 35.0]]\n" + more)

    def rows(self, text: str = NETLIST) -> None:
        (self.dir / "netlist.csv").write_text(text)

    def run(self, script: str, *more: str) -> tuple[int, str]:
        p = subprocess.run([sys.executable, str(HERE / script), "--config", str(self.dir / "board.toml"),
                            "--netlist", str(self.dir / "netlist.csv"), *more], capture_output=True, text=True,
                           timeout=60)
        return p.returncode, p.stderr + p.stdout

    @property
    def hook(self) -> list[str]:
        """What `make build` gives run_hooks.py."""
        return ["--config", str(self.dir / "board.toml"), "--netlist", str(self.dir / "netlist.csv"), "--stage",
                "pre_snapshot", "--board", str(self.pcb), "--snapshot", str(self.snap)]

    def step(self, stage: str) -> tuple[int, str]:
        return self.run("snapshot.py", "--stage", stage, "--board", str(self.pcb), "--snapshot", str(self.snap))

    def build(self) -> tuple[int, str]:
        """The first step of a build, its hooks and its last step."""
        said = ""
        for step in (lambda: self.step("begin"), lambda: self.run("run_hooks.py", *self.hook[4:]), lambda: self.step("end")):
            rc, out = step()
            said += out
            if rc:
                break
        return rc, said

    def record(self) -> dict:
        return json.loads(_inputs.record_path(self.snap).read_text())

    def gate(self) -> tuple[int, str]:
        return self.run("check_config.py", "--stage", "board", "--board", str(self.pcb),
                        "--snapshot", str(self.snap))


HOOK = '[hooks]\npre_snapshot = "hook.py"\nreads = ["mine"]\n[mine]\nx = 1\n'


def builds() -> None:
    with tempfile.TemporaryDirectory() as td:
        j = Job(td)
        rc, out = j.gate()
        check("a board from before the record existed passes, and that is said",
              rc == 0 and "nothing tells whether" in out, out)
        j.snap.write_text("the board of the last build")
        rc, _ = j.step("begin")
        rec = json.loads(_inputs.record_path(j.snap).read_text())
        check("a build that starts removes the last snapshot", rc == 0 and not j.snap.exists()
              and rec["finished"] is False)
        rc, out = j.gate()
        check("a build that stopped halfway fails the gate, with the old board green",
              rc == 1 and "stopped before its end" in out, out)
        for script, what in (("route.py", "routed"), ("export_fab.py", "packed")):
            rc, out = j.run(script, "--board", str(j.pcb), "--snapshot", str(j.snap))
            check(f"...and is not {what}", rc == 1 and "stopped before its end" in out, out)
        rc, out = j.build()
        check("a build that ends keeps its board", rc == 0 and j.snap.read_text() == j.pcb.read_text(), out)
        rc, out = j.gate()
        check("the board of the last build passes", rc == 0 and "nothing tells" not in out, out)
        check("... and one that was only kept", j.step("end")[0] == 0 and j.gate()[0] == 0, j.gate()[1])

        j.rows(NETLIST.replace("VCC,R1,1", "GND,R1,1"))
        rc, out = j.gate()
        check("a row edited after the build fails, by name", rc == 1
              and "netlist.csv: R1.1 was on VCC, is on GND" in out, out)
        for script, what in (("route.py", "routed"), ("export_fab.py", "packed")):
            rc, out = j.run(script, "--board", str(j.pcb), "--snapshot", str(j.snap))
            check(f"...and is not {what}", rc == 1 and "R1.1 was on VCC" in out, out)
        j.rows(NETLIST.replace("the metal pad", "another note"))
        check("another word in Note is no new board", j.gate()[0] == 0)
        j.rows()

        j.toml(HOOK.replace("[hooks]", "[route]\nvia_size_mm = 0.5\n[hooks]"))
        rc, out = j.gate()
        check("a rule edited after the build fails, by name", rc == 1 and "[route] is new" in out, out)
        j.toml(HOOK + '[[drc.accept]]\nkind = "k"\nrefs = ["U1"]\nreason = "r"\n[route.retry]\nattempts = 2\n')
        check("what the build does not read needs no new build", j.gate()[0] == 0, j.gate()[1])
        # Two that sound as if they came later: fanout sizes its vias with the
        # one, and the silk pass keeps the other.
        for table, line in (("route", "router_margin_mm = 0.03"), ("silkscreen", "margin_mm = 0.3")):
            j.toml(HOOK + f"[{table}]\n{line}\n")
            rc, out = j.gate()
            check(f"[{table}] {line.split()[0]} does", rc == 1 and f"[{table}] is new" in out, out)
        j.toml(HOOK.replace("x = 1", "x = 2"))
        rc, out = j.gate()
        check("a setting of the board's own script is noted", rc == 0 and "mine changed since the build, and no file "
              "that pre_snapshot is made of names it" in out, out)
        j.toml(HOOK)
        (j.dir / "hook.py").write_text("print(2)\n")
        rc, out = j.gate()
        check("a hook edited after the build fails", rc == 1 and "hook.py changed" in out, out)

        # Every footprint the board keeps itself, wherever the build finds it.
        for d in ("mine", "more/x.pretty", "more/b.pretty"):
            (j.dir / d).mkdir(parents=True)
        own = {"mine/SOIC-8-EP.kicad_mod": True, "mine/MountingHole_3.2mm.kicad_mod": True,
               "mine/amp.lbr": True, "more/x.pretty/R_0603.kicad_mod": True,
               "mine/unused.kicad_mod": False, "more/b.pretty/R_0603.kicad_mod": False}
        for name in own:
            (j.dir / name).write_text("1")
        j.toml(HOOK + '[libs]\nname = "b"\nout_dir = "more"\nvendor_dir = "mine"\n'
               'footprint_dirs = ["more"]\n'
               '[[libs.eagle]]\nlbr = "amp.lbr"\npackage = "P"\nname = "SOIC-8-EP"\n')
        j.build()
        check("a board with footprints of its own passes", j.gate()[0] == 0, j.gate()[1])
        for name, counts in own.items():
            (j.dir / name).write_text("2")
            rc, out = j.gate()
            check(f"{name} edited after the build " + ("fails" if counts else "is nothing to it"),
                  (rc == 1 and f"{name} changed" in out) if counts else rc == 0, out)
            (j.dir / name).write_text("1")
        j.toml(HOOK)

        # A library that several boards share, beside them.
        shared = Job(td, "one")
        (Path(td) / "lib").mkdir()
        part = Path(td) / "lib/R_0603.kicad_mod"
        part.write_text("1")
        shared.toml(HOOK + '[libs]\nname = "b"\nfootprint_dirs = ["../lib"]\n')
        shared.build()
        check("a board with a footprint from a library beside it passes", shared.gate()[0] == 0, shared.gate()[1])
        part.unlink()
        rc, out = shared.gate()
        check("... and fails when that is gone", rc == 1 and "../lib/R_0603.kicad_mod is gone" in out, out)

        j.step("begin")
        j.rows(NETLIST.replace("SDA_3V3,R1,2", "GND,R1,2"))
        rc, out = j.step("end")
        check("a file edited while the build ran leaves no snapshot", rc == 1 and not j.snap.exists()
              and "R1.2 was on SDA_3V3" in out, out)
        rc, out = j.gate()
        check("...and the gate says there is no finished build", rc == 1 and "stopped before" in out, out)
        rc, out = j.run("check_config.py", "--stage", "board", "--board", str(j.dir / "none.kicad_pcb"))
        check("no board at all is a failure", rc == 1 and "run `make build` first" in out, out)


def own_things() -> None:
    """What a build reads of the board's own beside board.toml, netlist.csv, the
    footprints and its scripts: its symbols, its BOM, its scripts' settings."""
    toml = ('[hooks]\npre_snapshot = "tools/rf.py"\npost_route = "later/after.py"\nreads = ["fan", "links", "build.bend"]\n'
            '[fan]\nx = 1\n[links]\nx = 1\n'
            '[libs]\nname = "b"\nsymbol_dirs = ["syms"]\n[schematic]\nbom = "bom.csv"\n')
    with tempfile.TemporaryDirectory() as td:
        j = Job(td)
        for d in ("tools", "later", "syms"):
            (j.dir / d).mkdir()

        def write(name: str, text: str) -> None:
            (j.dir / name).write_text(text)

        def settings(text: str, bend: int = 1) -> None:
            j.toml(text)
            write("board.toml", (j.dir / "board.toml").read_text().replace(
                "[parts.U1]\n", '[parts.U1]\nsymbol = "own:CHIP"\n').replace("[build]\n", f"[build]\nbend = {bend}\n"))

        write("tools/rf.py", "import common\n")
        write("tools/common.py", 'def fan(cfg):\n    return cfg["fan"], cfg["build"]["bend"]\n')
        write("later/after.py", 'cfg["links"]\n')
        write("syms/own.kicad_sym", "1")
        write("syms/other.kicad_sym", "1")
        write("bom.csv", "Comment,Designator\n10k,R1\nchip,U1\n")
        settings(toml)
        said = j.build()[1]
        rc, out = j.gate()
        check("a board with scripts, symbols and a BOM of its own passes", rc == 0 and "last build" not in out
              and "since the build" not in out, said + out)
        for name, counts in (("tools/common.py", True), ("later/after.py", False), ("syms/own.kicad_sym", True),
                             ("syms/other.kicad_sym", False)):
            text = (j.dir / name).read_text()
            write(name, text + "# more\n")
            rc, out = j.gate()
            check(f"{name} edited after the build " + ("fails" if counts else "is nothing to it"),
                  (rc == 1 and f"{name} changed" in out) if counts else rc == 0, out)
            write(name, text)
        write("bom.csv", "Comment,Designator\n22k,R1\nchip,U1\n9k,R99\n")
        rc, out = j.gate()
        check("a value the schematic prints is noted when the BOM has another", rc == 0
              and "the BOM says something new about R1: the schematic still prints" in out, out)
        write("bom.csv", "Comment,Designator\n10k,R1\nchip,U1\n")
        settings(toml.replace("[fan]\nx = 1", "[fan]\nx = 2"))
        rc, out = j.gate()
        check("a setting that a pre_snapshot script names fails", rc == 1
              and "fan changed, and tools/common.py names it" in out, out)
        settings(toml, 2)
        check("... and so does one key of a table", "build.bend changed, and tools/common.py names it" in j.gate()[1], j.gate()[1])
        settings(toml.replace("[links]\nx = 1", "[links]\nx = 2"))
        rc, out = j.gate()
        check("... and one that no such script names is noted", rc == 0
              and "links changed since the build, and no file that pre_snapshot is made of names it" in out, out)

        settings(toml)
        j.step("begin")
        j.run("run_hooks.py", *j.hook[4:])
        settings(toml.replace("[fan]\nx = 1", "[fan]\nx = 2"))
        rc, out = j.step("end")
        check("a script's setting edited while the build ran leaves no snapshot", rc == 1 and not j.snap.exists()
              and "fan changed" in out, out)


def records() -> None:
    """The record outlives the files' line ends and the version that wrote it."""
    with tempfile.TemporaryDirectory() as td:
        j = Job(td)
        (j.dir / "mine").mkdir()
        (j.dir / "mine/R_0603.kicad_mod").write_text('(footprint "R_0603"\n)\n')
        j.toml(HOOK + '[libs]\nname = "b"\nvendor_dir = "mine"\n[[drc.accept]]\nkind = "k"\nrefs = ["U1"]\nreason = "r"\n')
        j.build()
        for name in ("hook.py", "mine/R_0603.kicad_mod", "board.toml", "netlist.csv"):
            f = j.dir / name
            f.write_bytes(f.read_bytes().replace(b"\n", b"\r\n"))
        rc, out = j.gate()
        check("a checkout with other line ends is no other board", rc == 0, out)

        # What a later version reads in the build, or no longer does, is its
        # own affair: the settings are the same.
        cfg = tomllib.loads((j.dir / "board.toml").read_text())
        rows = _netlist.load(j.dir / "netlist.csv")
        later, _inputs.LATER = _inputs.LATER, tuple(n for n in _inputs.LATER if n != "drc") + ("libs", "layers")
        try:
            on = _inputs.Files(j.pcb, j.snap, j.dir / "board.toml", j.dir / "netlist.csv")
            check("a setting counts as the reader of the record sees it",
                  _inputs.compare(cfg, on, rows) == ([], []), _inputs.compare(cfg, on, rows))
            cfg["drc"]["accept"][0]["kind"] = "another"
            changed = _inputs.compare(cfg, on, rows)[0]
            check("... and one it does read is held to what the build had",
                  len(changed) == 1 and 'kind was "k", is "another"' in changed[0], changed)
        finally:
            _inputs.LATER = later

        rec = _inputs.record_path(j.snap)
        old = json.loads(rec.read_text())
        del old["format"], old["bom"]
        old["settings"] = {"[build]": [{"width_mm": 50}], "[a table of its own time]": [{"x": 1}]}
        old["files"] = old.pop("hooks")                 # it had the scripts there, and not the footprints
        rec.write_text(json.dumps(old))
        rc, out = j.gate()
        check("a record in another form is not held against the settings, and that is said",
              rc == 0 and "was written by another version of these scripts" in out, out)
        (j.dir / "hook.py").write_text("print(2)\n")
        j.rows(NETLIST.replace("VCC,R1,1", "GND,R1,1"))
        rc, out = j.gate()
        check("... its pins and files still are", rc == 1 and "2 thing(s) changed" in out
              and "R1.1 was on VCC" in out and "hook.py changed" in out, out)


def main() -> int:
    shipped()
    names()
    nets()
    fab()
    contradictions()
    strays()
    boms()
    boards()
    builds()
    hook_lists()
    hooks_change()
    own_things()
    records()
    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
