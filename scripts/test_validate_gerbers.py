#!/usr/bin/env python3
"""Tests for validate_gerbers.py, on gerbers written here as text.

    python3 scripts/test_validate_gerbers.py

No KiCad and no dependencies (Python 3.11+, like the checker). Each case is a
way a gate used to pass when it should have failed.
"""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import validate_gerbers as vg  # noqa: E402

failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


ROUND_RECT = ("%AMRoundRect*4,1,4,$2,$3,$4,$5,$6,$7,$8,$9,$2,$3,0*1,1,$1+$1,$2,$3*1,1,$1+$1,$4,$5*"
              "1,1,$1+$1,$6,$7*1,1,$1+$1,$8,$9*20,1,$1+$1,$2,$3,$4,$5,0*20,1,$1+$1,$4,$5,$6,$7,0*"
              "20,1,$1+$1,$6,$7,$8,$9,0*20,1,$1+$1,$8,$9,$2,$3,0*%\n")
HEAD = "%FSLAX46Y46*%\n%MOMM*%\n%ADD10C,0.300000*%\n%ADD11C,0.600000*%\n%ADD12R,2.000000X1.000000*%\n"


def c(v: float) -> str:
    return str(int(round(v * 1e6)))


def region(pts) -> str:
    out = f"G36*\nX{c(pts[0][0])}Y{c(pts[0][1])}D02*\n"
    for x, y in pts[1:] + pts[:1]:
        out += f"X{c(x)}Y{c(y)}D01*\n"
    return out + "G37*\n"


def track(x1, y1, x2, y2, ap=10) -> str:
    return f"D{ap}*\nX{c(x1)}Y{c(y1)}D02*\nX{c(x2)}Y{c(y2)}D01*\n"


def flash(x, y, ap) -> str:
    return f"D{ap}*\nX{c(x)}Y{c(y)}D03*\n"


OUTLINE = track(0, 0, 100, 0) + track(100, 0, 100, 80) + track(100, 80, 0, 80) + track(0, 80, 0, 0)
KO = {"name": "antenna", "x1": 50.0, "y1": 30.0, "x2": 60.0, "y2": 40.0}
FULL = [(1, 1), (99, 1), (99, 79), (1, 79)]
# The same pour carved round the keepout, as KiCad plots it: one fractured
# contour, the hole joined to the outside by a zero-width slit.
CARVED = [(1, 1), (99, 1), (99, 79), (1, 79), (1, 30), (50, 30), (50, 40),
          (60, 40), (60, 30), (1, 30)]


def run(layers: dict[str, str], cfg: dict, board: str | None = None, stamp: str | None = None):
    """Write a package, run every check, return {check: (status, detail)}.

    board: contents of a board file to check the package against.
    stamp: contents of the board the package claims to be exported from.
    """
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "fab"
        root.mkdir()
        (root / "b-Edge_Cuts.gbr").write_text(HEAD + OUTLINE + "M02*\n")
        (root / "b.drl").write_text("M48\nMETRIC\nT1C0.300\n%\nT1\nX10.0Y10.0\nM30\n")
        for fname, body in layers.items():
            (root / fname).write_text(HEAD + body + "M02*\n")
        pkg = vg.load_package(root)
        if board is not None:
            pkg.board = Path(td) / "b.kicad_pcb"
            pkg.board.write_text(board)
        if stamp is not None:
            import hashlib
            import json
            (root / "source.json").write_text(json.dumps(
                {"board": "b.kicad_pcb", "sha256": hashlib.sha256(stamp.encode()).hexdigest()}))
        rep = vg.Report()
        for chk in vg.CHECKS:
            chk(pkg, cfg, rep)
        return {r.check: (r.status, r.detail) for r in rep.results}


def base_cfg(**ko_extra) -> dict:
    return {"frame": {"outline_bbox": [0, 0, 100, 80]},
            "keepouts": [{**KO, **ko_extra}]}


def keepout_tests() -> None:
    r = run({"b-F_Cu.gbr": region(FULL)}, base_cfg())
    check("pour flooded across a keepout fails (no vertex inside it)",
          r["keepouts/antenna"][0] == vg.FAIL, str(r["keepouts/antenna"]))

    r = run({"b-F_Cu.gbr": region(CARVED)}, base_cfg())
    check("pour carved round the keepout passes",
          r["keepouts/antenna"][0] == vg.PASS, str(r["keepouts/antenna"]))

    # 0.30 mm track, centreline 0.10 mm outside the keepout: 0.05 mm inside.
    r = run({"b-F_Cu.gbr": track(40, 29.9, 70, 29.9)}, base_cfg())
    check("track whose WIDTH reaches into the keepout fails",
          r["keepouts/antenna"][0] == vg.FAIL, str(r["keepouts/antenna"]))
    r = run({"b-F_Cu.gbr": track(40, 29.8, 70, 29.8)}, base_cfg())
    check("track 0.05 mm clear of the keepout passes",
          r["keepouts/antenna"][0] == vg.PASS, str(r["keepouts/antenna"]))

    r = run({"b-F_Cu.gbr": flash(49.8, 35, 11)}, base_cfg())
    check("round pad centred outside, copper inside, fails",
          r["keepouts/antenna"][0] == vg.FAIL, str(r["keepouts/antenna"]))
    r = run({"b-F_Cu.gbr": flash(49.2, 35, 12)}, base_cfg())
    check("rectangular pad centred outside, copper inside, fails",
          r["keepouts/antenna"][0] == vg.FAIL, str(r["keepouts/antenna"]))
    r = run({"b-F_Cu.gbr": flash(48.9, 35, 12)}, base_cfg())
    check("rectangular pad clear of the keepout passes",
          r["keepouts/antenna"][0] == vg.PASS, str(r["keepouts/antenna"]))

    r = run({"b-F_Cu.gbr": ""}, base_cfg(layers=["F.Cu"]))
    check("dotted layer name (F.Cu) is the same layer",
          r["keepouts/antenna"][0] == vg.PASS, str(r["keepouts/antenna"]))
    r = run({"b-F_Cu.gbr": ""}, base_cfg(layers=["F_Cu", "B_Cu"]))
    check("keepout layer missing from the package fails, not 'clear'",
          r["keepouts/antenna"][0] == vg.FAIL, str(r["keepouts/antenna"]))

    # G02/G03 arc bulging into the keepout (chord outside at y=29, arc bulges up to y=33).
    arc_body = (
        "G75*\nD10*\n"
        f"X{c(45)}Y{c(29)}D02*\n"
        f"G02X{c(65)}Y{c(29)}I{c(10)}J{c(-10.5)}D01*\n"
        "G01*\n"
    )
    r = run({"b-F_Cu.gbr": arc_body}, base_cfg())
    check("G02/G03 arc bulging into keepout fails",
          r["keepouts/antenna"][0] == vg.FAIL, str(r["keepouts/antenna"]))

    # Clear-polarity (%LPC*%) region over keepout is ignored (does not add copper).
    clear_body = "%LPC*%\n" + region(FULL) + "%LPD*%\n"
    r = run({"b-F_Cu.gbr": clear_body}, base_cfg())
    check("LPC clear-polarity region over keepout is not counted as copper",
          r["keepouts/antenna"][0] == vg.PASS, str(r["keepouts/antenna"]))

    pad = ("%TA.AperFunction,SMDPad,CuDef*%\n%ADD20R,1.500000X0.900000*%\n%TD*%\n"
           "%TO.P,U1,1*%\n%TO.N,GND*%\n" + flash(55, 35, 20) + "%TD*%\n")
    r = run({"b-F_Cu.gbr": pad}, base_cfg())
    check("a pad in a keepout fails, and is named",
          r["keepouts/antenna"][0] == vg.FAIL and "U1.1" in r["keepouts/antenna"][1],
          str(r["keepouts/antenna"]))
    r = run({"b-F_Cu.gbr": pad}, base_cfg(allow_pads=True))
    check("allow_pads = true lets the pad stand", r["keepouts/antenna"][0] == vg.PASS,
          str(r["keepouts/antenna"]))
    r = run({"b-F_Cu.gbr": pad + track(51, 32, 58, 32)}, base_cfg(allow_pads=True))
    check("...and still fails a track", r["keepouts/antenna"][0] == vg.FAIL, str(r["keepouts/antenna"]))

    # Dotted plane layer name ("In1.Cu") is normalized like keepout layers.
    r = run({"b-F_Cu.gbr": "", "b-In1_Cu.gbr": track(10, 10, 20, 10)},
            {"layers": {"planes": ["In1.Cu"]}})
    check("dotted plane name (In1.Cu) catches stray tracks",
          r["planes/In1.Cu"][0] == vg.FAIL, str(r.get("planes/In1.Cu")))


def package_tests() -> None:
    three = {f"b-{n}.gbr": "" for n in ("F_Cu", "In1_Cu", "B_Cu")}
    r = run(three, {"build": {"layers": 4}})
    check("3 copper layers on a 4-layer board fails",
          r["package/copper"][0] == vg.FAIL, str(r["package/copper"]))
    r = run(three, {"build": {"layers": 3}})
    check("matching layer count passes", r["package/copper"][0] == vg.PASS)
    r = run(three, {})
    check("no [build] layers: count is SKIP, not PASS",
          r.get("package/layer-count", ("",))[0] == vg.SKIP)
    r = run({"old-F_Cu.gbr": "", "new-F_Cu.gbr": ""}, {})
    check("two files for one layer fails",
          r.get("package/duplicates", ("",))[0] == vg.FAIL)


def source_tests() -> None:
    cu = {"b-F_Cu.gbr": ""}
    r = run(cu, {}, board="(kicad_pcb v1)", stamp="(kicad_pcb v1)")
    check("package exported from the board as it is now passes", r["package/source"][0] == vg.PASS)
    r = run(cu, {}, board="(kicad_pcb v2 re-routed)", stamp="(kicad_pcb v1)")
    check("package from an older board fails", r["package/source"][0] == vg.FAIL)
    r = run(cu, {}, board="(kicad_pcb v1)")
    check("package with no source stamp fails when a board is named",
          r["package/source"][0] == vg.FAIL)
    r = run(cu, {})
    check("no --board: source is SKIP, not PASS", r["package/source"][0] == vg.SKIP)


def config_tests() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "fab"
        root.mkdir()
        (root / "b-F_Cu.gbr").write_text(HEAD + "M02*\n")
        rc = vg.main([str(root), "-c", str(Path(td) / "nope.toml"), "--no-color"])
        check("a config named with -c that does not exist is an error", rc == 2, f"rc={rc}")
        rc = vg.main([str(root), "--netlist", str(Path(td) / "nope.csv"), "--no-color"])
        check("a missing --netlist path is an error", rc == 2, f"rc={rc}")


def netlist_ipc_tests() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "fab"
        root.mkdir()
        (root / "b-Edge_Cuts.gbr").write_text(HEAD + OUTLINE + "M02*\n")
        (root / "b-F_Cu.gbr").write_text(HEAD + "M02*\n")
        (root / "b.drl").write_text("M48\nMETRIC\nT1C0.300\n%\nT1\nX10.0Y10.0\nM30\n")
        # IPC-D-356 records: col 1-3 type, 4-17 net, 21-26 ref, 27 '-', 28-31 pin.
        (root / "b.d356").write_text(
            "P  JOB   test\n"
            f"327{'GND':<14}   {'U1':<6}-{'1':<4}A00X+010000Y+010000X0100Y0100R000 S0\n"
            f"327{'SIG':<14}   {'U1':<6}-{'2':<4}A00X+012000Y+010000X0100Y0100R000 S0\n"
            f"327{'N/C':<14}   {'U1':<6}-{'3':<4}A00X+014000Y+010000X0100Y0100R000 S0\n"
            "999\n"
        )
        nl = Path(td) / "netlist.csv"
        nl.write_text(
            "\ufeff# comment line\n"
            "Net,RefDes,Pin,PinName,Note\n"
            "GND,U1,1,GND,ok\n"
            "SIG,U1,2,SIG,ok\n"
            "NC,U1,3,RESERVED,floating\n",
            encoding="utf-8",
        )
        pkg = vg.load_package(root)
        pkg.netlist_csv = nl
        rep = vg.Report()
        vg.check_netlist(pkg, {}, rep)
        res = {r.check: (r.status, r.detail) for r in rep.results}
        check("IPC-D-356 netlist check handles UTF-8 BOM, # comments, and NC pins",
              res["netlist/b.d356"][0] == vg.PASS, str(res.get("netlist/b.d356")))


def ipc(rows: str, pins: list[tuple[str, str, str]], cfg: dict | None = None):
    """The netlist check's (status, detail). rows: netlist.csv under its header.
    pins: (net, ref, pin) as the exporter wrote them, each cut to its field."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "b.d356").write_text("".join(
            f"327{net:<14.14}   {ref:<6.6}-{pin:<4.4}A00X+010000Y+010000X0100Y0100R000 S0\n"
            for net, ref, pin in pins) + "999\n")
        (root / "netlist.csv").write_text("Net,RefDes,Pin,PinName,Note\n" + rows, encoding="utf-8")
        pkg = vg.FabPackage(root=root, ipc356=[root / "b.d356"])
        pkg.netlist_csv = root / "netlist.csv"
        rep = vg.Report()
        vg.check_netlist(pkg, cfg or {}, rep)
        return rep.results[0].status, rep.results[0].detail


def netlist_name_tests() -> None:
    def verdict(name: str, want: str, got, says: str = "") -> None:
        check(name, got[0] == want and says in got[1], str(got))

    two = "GND,U1,1,,\nVCC,U1,2,,\nGND,R1,1,,\nVCC,R1,2,,\n"
    good = [("GND", "U1", "1"), ("VCC", "U1", "2"), ("GND", "R1", "1"), ("VCC", "R1", "2")]
    verdict("every pin on its net passes", vg.PASS, ipc(two, good))
    verdict("a pin on another net fails", vg.FAIL,
            ipc(two, good[:3] + [("GND", "R1", "2")]), "R1.2: package says GND")
    verdict("a pin the package lost fails", vg.FAIL, ipc(two, good[:3]), "not in the package")
    verdict("one pin on two nets fails", vg.FAIL, ipc(two, good + [("VCC", "R1", "1")]),
            "R1.1: package says GND and VCC")
    # The quote opened on U1.9's row runs to the next one, and R9 is gone. The
    # build read it the same way, so R9 was not on the board either.
    verdict("a quote that is not closed fails, though the package lost the same rows", vg.FAIL,
            ipc(two + 'NC,U1,9,,"spare\nGND,R9,1,,\nVCC,R9,2,,"10k"\n', good), "quote")
    verdict("a pin with two rows fails", vg.FAIL, ipc(two + "GND,R1,2,,\n", good), "a row already")

    ep = ("N/C", "U1", "9")
    verdict("a pad on no net that has no row fails", vg.FAIL, ipc(two, good + [ep]), "U1.9: on no net")
    verdict("...and passes once a row says it is not connected", vg.PASS,
            ipc(two + "NC,U1,9,,on purpose\n", good + [ep]))
    verdict("KiCad's own name for a lone pad is no connection", vg.PASS,
            ipc(two + "NC,U1,9,,on purpose\n", good + [("-THERMAL-PAD9)", "U1", "9")]))
    verdict("a mounting pad may do without a row, and is named", vg.PASS,
            ipc(two, good + [("N/C", "R1", "MP")]), "mounting pads on no net: R1")
    verdict("a mark that is no part of the netlist needs no row", vg.PASS,
            ipc(two, good + [("N/C", "H1", "1")]))

    # KiCad keeps the last 14 characters, upper-cased, and numbers the second
    # of two names that end alike.
    long = ("Left_speaker_out_p,U1,1,,\nLeft_speaker_out_p,R1,1,,\n"
            "Right_speaker_out_p,U1,2,,\nRight_speaker_out_p,R1,2,,\n")
    a, b = "_SPEAKER_OUT_P", "AKER_OUT_P#1"
    verdict("two long names with one ending pass under KiCad's names", vg.PASS, ipc(long, [
        (a, "U1", "1"), (a, "R1", "1"), (b, "U1", "2"), (b, "R1", "2")]))
    verdict("two long names with one ending, joined, fail", vg.FAIL, ipc(long, [
        (a, "U1", "1"), (a, "R1", "1"), (a, "U1", "2"), (a, "R1", "2")]), "are one net")
    verdict("two long names with one ending, one pin swapped, fail", vg.FAIL, ipc(long, [
        (a, "U1", "1"), (b, "R1", "1"), (b, "U1", "2"), (b, "R1", "2")]))
    verdict("one long name under two of KiCad's is a net in two pieces", vg.FAIL, ipc(long, [
        (a, "U1", "1"), ("AKER_OUT_P#2", "R1", "1"), (b, "U1", "2"), (b, "R1", "2")]),
        "Left_speaker_out_p is 2 nets")

    refs = "GND,CONN_A1,1,,\nVCC,CONN_A2,1,,\nGND,R1,1,,\nVCC,R1,2,,\n"
    same = [("GND", "CONN_A1", "1"), ("VCC", "CONN_A2", "1"), ("GND", "R1", "1"), ("VCC", "R1", "2")]
    verdict("part names over six letters are compared by what the file keeps", vg.PASS,
            ipc(refs, same), "compared as groups")
    verdict("...and a wrong net among them still fails", vg.FAIL,
            ipc(refs, [("GND", "CONN_A1", "1"), ("GND", "CONN_A2", "1"), *same[2:]]), "CONN_A2.1")
    verdict("one long part name", vg.PASS,
            ipc("GND,SPEAKER1,1,,\nGND,R1,1,,\n", [("GND", "SPEAKER1", "1"), ("GND", "R1", "1")]))

    # Four parts on two channels, alike in the six letters the file keeps, and
    # two nets alike in the fourteen. Which pin has which name cannot be read,
    # but both names must be there wherever both nets are.
    left, right = "LEFT_MOTOR_CURRENT", "RIGHT_MOTOR_CURRENT"
    a, b = "_MOTOR_CURRENT", "OR_CURRENT#1"
    chans = "".join(f"{net},{ref}{n},1,,\nGND,{ref}{n},2,,\n" for ref in ("R_SENSE", "C_FILT")
                    for n, net in ((1, left), (2, right)))

    def on(sense: tuple, filt: tuple, *more) -> list[tuple[str, str, str]]:
        return [(net, f"{ref}{n}", pin) for ref, nets in (("R_SENSE", sense), ("C_FILT", filt))
                for n, net1 in ((1, nets[0]), (2, nets[1])) for net, pin in ((net1, "1"), ("GND", "2"))
                ] + list(more)

    verdict("two channels of parts alike when cut pass", vg.PASS, ipc(chans, on((a, b), (a, b))))
    verdict("...and fail when the two nets are joined", vg.FAIL, ipc(chans, on((a, a), (a, a))),
            "1 name(s) for 2 nets")
    verdict("...or one part sits on the other channel", vg.FAIL, ipc(chans, on((a, b), (a, a))),
            "C_FILT1.1/C_FILT2.1")
    ics = chans + f"{left},U1,1,,\n{right},U1,2,,\n"
    verdict("...also with a chip on each net to compare with", vg.FAIL,
            ipc(ics, on((a, b), (a, a), (a, "U1", "1"), (b, "U1", "2"))), "C_FILT1.1/C_FILT2.1")
    third = "OR_CURRENT#2"
    verdict("a third name among them is a net split in two", vg.FAIL,
            ipc(ics, on((a, b), (a, third), (a, "U1", "1"), (b, "U1", "2"))),
            "another net's elsewhere")
    verdict("...also when the chip's pin has it", vg.FAIL,
            ipc(ics, on((a, b), (a, b), (a, "U1", "1"), (third, "U1", "2"))),
            "another net's elsewhere")
    verdict("a name no net of the group can have fails", vg.FAIL,
            ipc(chans, on((a, b), (a, "CLOCK"))), "CLOCK")
    loose = chans.replace(f"{right},C_FILT2,1", "NC,C_FILT2,1")
    verdict("a pin left open on purpose, among pins alike when cut, passes", vg.PASS,
            ipc(loose, on((a, b), (a, "N/C"))))
    verdict("...and fails wired to its neighbour's net", vg.FAIL,
            ipc(loose + "NC,U1,3,,\n", on((a, b), (a, a), ("N/C", "U1", "3"))), "C_FILT1.1/C_FILT2.1")

    verdict("a pin on a net that netlist.csv does not list fails", vg.FAIL,
            ipc(two, good + [("GND", "U1", "7")]), "U1.7 on GND: not in netlist.csv")
    verdict("pin names over four letters are compared by what the file keeps", vg.PASS,
            ipc(two + "GND,U1,SHIELD,,\n", good + [("GND", "U1", "SHIELD")]))
    verdict("two rows that come to one pad fail", vg.FAIL,
            ipc(two + "GND,U1,EP,,\n", good, {"pin_alias": [{"ref": "U1", "pin": "EP", "lib_pin": "1"}]}),
            "two rows of U1 are pad 1")
    verdict("a pin listed as not connected that has a net fails", vg.FAIL,
            ipc(two + "NC,U1,3,,\n", good + [("VCC", "U1", "3")]), "U1.3: package says VCC")

    shell = "GND,J1,S1,,\nGND,J1,S2,,\nGND,R1,1,,\n"
    al = {"pin_alias": [{"ref": "J1", "pin": "S1", "lib_pin": "SH"},
                        {"ref": "J1", "pin": "S2", "lib_pin": "SH", "skip": True}]}
    on = [("GND", "J1", "SH"), ("GND", "R1", "1")]
    verdict("two rows that are one pad pass with [[pin_alias]]", vg.PASS, ipc(shell, on, al))
    verdict("a skipped row on another net than its pad fails", vg.FAIL,
            ipc(shell.replace("GND,J1,S2", "CHASSIS,J1,S2"), on, al), "one pad with")
    verdict("an alias for a row that is not there fails", vg.FAIL,
            ipc(shell, on, {"pin_alias": al["pin_alias"] + [{"ref": "J9", "pin": "1", "lib_pin": "2"}]}),
            "no such row")


def settings_tests() -> None:
    slips = {"[[keepout]]": {"keepout": [KO]}, "[net.power]": {"net": {"power": {}}},
             "[layer]": {"layer": {"planes": ["In1_Cu"]}},
             "a setting cut short": {"nets": {"power": {"min_width": 0.3}}},
             "a letter dropped": {"route": {"no_via_pad": ["U1.9"]}},
             "a key of a list entry": {"thermal_vias": [{"x1": 0, "min_cnt": 9}]}}
    for name, cfg in slips.items():
        check(f"used alone, the checker sees a slip: {name}", len(vg.misread(cfg)) == 1,
              str(vg.misread(cfg)))
    ours = {"keepouts": [KO], "route": {"via_drill_mm": 0.3, "track_width_mm": 0.2},
            "silk": {"text": []}, "mounting_holes": {"head_diameter_mm": 6.0}, "my_tool": {"x": 1}}
    check("another tool's settings are not slips", vg.misread(ours) == [], str(vg.misread(ours)))

    alone, vg.pipeline_module = vg.pipeline_module, lambda name: None
    try:
        r = run({"b-F_Cu.gbr": region(FULL)}, {"keepout": [KO]})
        check("a misspelt table fails instead of being a rule nobody applies",
              r["settings"][0] == vg.FAIL and "keepouts" in r["settings"][1], str(r["settings"]))
        r = run({"b-F_Cu.gbr": region(CARVED)}, base_cfg())
        check("a config without a slip passes", r["settings"][0] == vg.PASS, str(r["settings"]))
    finally:
        vg.pipeline_module = alone
    if vg.pipeline_module("_schema"):
        r = run({"b-F_Cu.gbr": region(FULL)}, {"my_tool": {"x": 1}})
        check("beside the build, a name nothing reads fails", r["settings"][0] == vg.FAIL,
              str(r["settings"]))

    zone = {"name": "slug", "x1": 5.0, "y1": 5.0, "x2": 15.0, "y2": 15.0}
    r = run({"b-F_Cu.gbr": region(FULL)}, {**base_cfg(), "thermal_vias": [zone]})
    check("a via area that does not say how many fails", r["thermal-vias/slug"][0] == vg.FAIL,
          str(r["thermal-vias/slug"]))


def package_folder_tests() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        for folder, layers in (("fab", ("F_Cu",)), ("order", ("F_Cu", "B_Cu"))):
            (root / folder).mkdir()
            (root / folder / "b-Edge_Cuts.gbr").write_text(HEAD + OUTLINE + "M02*\n")
            (root / folder / "b.drl").write_text("M48\nMETRIC\nT1C0.300\n%\nT1\nX10.0Y10.0\nM30\n")
            for ln in layers:
                (root / folder / f"b-{ln}.gbr").write_text(HEAD + region(FULL) + "M02*\n")
        toml = root / "board.toml"

        def said(text: str, *args: str) -> tuple[int, str]:
            toml.write_text(text)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                rc = vg.main([*args, "-c", str(toml), "--no-color"])
            return rc, out.getvalue()

        rc, out = said('[build]\nwidth_mm = 100\nheight_mm = 80\nlayers = 2\n'
                       '[fab]\nout_dir = "order"\n')
        check("with no folder named, the package is the one [fab] out_dir names",
              rc == 0 and "2 layers" in out, out)
        rc, out = said('[build]\nwidth_mm = 100\nheight_mm = 80\nlayers = 2\n')
        check("...and fab/ beside the config when it names none", rc == 1 and "1 copper layers" in out, out)
        rc, out = said('[fab]\nout_dir = "gone"\n')
        check("a folder that is not there is an error", rc == 2 and "make export" in out, out)
        rc, out = said("[fab\n")
        check("a config that is not TOML is an error in words", rc == 2 and "TOML" in out, out)


def fiducial_tests() -> None:
    a = vg.worst_collinear_deviation([(0, 0), (1, 0.5), (50, 0)])
    b = vg.worst_collinear_deviation([(0, 0), (50, 0), (1, 0.5)])
    check("collinearity does not depend on list order", abs(a - b) < 1e-9, f"{a} vs {b}")
    check("near-collinear triple measures ~0.5 mm", abs(a - 0.5) < 0.01, f"{a}")
    sq = vg.worst_collinear_deviation([(0, 0), (40, 0), (0, 30)])
    check("3-4-5 triangle: altitude on the hypotenuse (24)", abs(sq - 24.0) < 1e-6, f"{sq}")

    # Fiducial pad radius overlapping a keepout on F_Cu fails; inner-only keepout passes.
    fid_gbr = (
        "%TA.AperFunction,FiducialPad,Local*%\n"
        "%ADD20C,1.000000*%\n"
        "%TD*%\n"
        + flash(10, 10, 20) + flash(80, 10, 20) + flash(49.7, 35, 20)
    )
    fid_cfg = {
        "frame": {"outline_bbox": [0, 0, 100, 80]},
        "fiducials": {"count": 3, "min_collinear_deviation_mm": 1.0},
        "keepouts": [{**KO, "layers": ["F_Cu"]}],
    }
    r = run({"b-F_Cu.gbr": fid_gbr}, fid_cfg)
    check("fiducial pad radius overlapping F_Cu keepout fails",
          r.get("fiducials/keepout", ("",))[0] == vg.FAIL, str(r.get("fiducials/keepout")))

    fid_cfg_inner = {
        "frame": {"outline_bbox": [0, 0, 100, 80]},
        "fiducials": {"count": 3, "min_collinear_deviation_mm": 1.0},
        "keepouts": [{**KO, "layers": ["In1_Cu"]}],
    }
    r = run({"b-F_Cu.gbr": fid_gbr, "b-In1_Cu.gbr": ""}, fid_cfg_inner)
    check("fiducial on F_Cu clears an In1_Cu-only keepout",
          "fiducials/keepout" not in r, str(r.get("fiducials/keepout")))


def fiducial_side_tests() -> None:
    def marks(*xy):
        return ("%TA.AperFunction,FiducialPad,Global*%\n%ADD20C,1.000000*%\n%TD*%\n"
                + "".join(flash(x, y, 20) for x, y in xy))
    tri, line = [(10, 10), (80, 10), (10, 60)], [(10, 10), (40, 10), (80, 10)]

    def judged(top, bottom, **fd):
        r = run({"b-F_Cu.gbr": marks(*top), "b-B_Cu.gbr": marks(*bottom)},
                {"fiducials": {"count": 3, **fd}})
        return r["fiducials/count"], r.get("fiducials/collinear", ("",))
    both = {"bottom_positions": [list(p) for p in tri]}
    c, col = judged(tri, tri, **both)
    check("three marks on each side pass when the bottom ones are declared",
          c[0] == vg.PASS and col[0] == vg.PASS, f"{c} {col}")
    c, _ = judged(tri + tri[:0], [], **both)
    check("declared bottom marks that are missing fail", c[0] == vg.FAIL and "0 on the bottom" in c[1], str(c))
    c, _ = judged(tri[:2], tri + [(50, 50)], **both)
    check("a mark too many on one side does not make up for one missing on the other",
          c[0] == vg.FAIL, str(c))
    _, col = judged(tri, line, **both)
    check("a bottom set in one line fails although the top set is not",
          col[0] == vg.FAIL and "bottom" in col[1] and "top" not in col[1], str(col))
    c, _ = judged(tri, tri)
    check("undeclared bottom marks still fail the count, and the message says how to declare them",
          c[0] == vg.FAIL and "bottom_positions" in c[1], str(c))
    c, _ = judged(tri, tri, count=6)
    check("count without bottom_positions still means every mark on the board", c[0] == vg.PASS, str(c))


def vias_in_pads_tests() -> None:
    def run_vip(layers: dict[str, str], drl: str, cfg: dict):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "fab"
            root.mkdir()
            (root / "b-Edge_Cuts.gbr").write_text(HEAD + OUTLINE + "M02*\n")
            (root / "b-PTH.drl").write_text(drl)
            for fname, body in layers.items():
                (root / fname).write_text(HEAD + body + "M02*\n")
            pkg = vg.load_package(root)
            rep = vg.Report()
            vg.check_vias_in_pads(pkg, cfg, rep)
            return {r.check: (r.status, r.detail) for r in rep.results}

    via_drl = (
        "M48\nMETRIC\n"
        "; #@! TA.AperFunction,Plated,PTH,ViaDrill\n"
        "T1C0.300\n"
        "; #@! TA.AperFunction,Plated,PTH,ComponentDrill\n"
        "T2C1.000\n%\n"
        "T1\nX10.0Y10.0\n"
        "T2\nX30.0Y30.0\nM30\n"
    )
    via_cu = (
        "%TA.AperFunction,ViaPad*%\n%ADD30C,0.600000*%\n%TD*%\n"
        + flash(10, 10, 30)
        + "%TO.P,R1,1*%\n" + flash(10, 10, 12) + "%TD*%\n"
        + "%TO.P,J1,1*%\n" + flash(30, 30, 11) + "%TD*%\n"
    )
    # 1. Via drill dead-center in F_Mask SMD pad R1.1 fails.
    fmask_hit = "%TO.C,R1*%\n" + flash(10, 10, 12) + "%TD*%\n"
    r = run_vip({"b-F_Cu.gbr": via_cu, "b-F_Mask.gbr": fmask_hit}, via_drl, {})
    check("via drill inside F_Mask SMD pad fails",
          r["vias/in-pad"][0] == vg.FAIL and "R1.1" in r["vias/in-pad"][1],
          str(r["vias/in-pad"]))

    # 2. Via copper annulus encroaching on RoundRect SMD pad fails even when drill is outside.
    # RoundRect pad centered at (10.0, 10.0), hw=0.45, hh=0.475; via at (10.65, 10.0) has
    # drill edge at 10.50 (clear) but copper edge at 10.35 (0.10 inside mask!).
    rr_drl = (
        "M48\nMETRIC\n; #@! TA.AperFunction,Plated,PTH,ViaDrill\nT1C0.300\n%\n"
        "T1\nX10.65Y10.0\nM30\n"
    )
    rr_cu = (
        "%TA.AperFunction,ViaPad*%\n%ADD30C,0.600000*%\n%TD*%\n"
        + flash(10.65, 10.0, 30)
    )
    rr_mask = (
        ROUND_RECT + "%ADD20RoundRect,0.225000X-0.225000X-0.250000X0.225000X-0.250000"
        "X0.225000X0.250000X-0.225000X0.250000X0*%\n"
        "%TO.C,C5*%\n" + flash(10.0, 10.0, 20) + "%TD*%\n"
    )
    r = run_vip({"b-F_Cu.gbr": rr_cu, "b-F_Mask.gbr": rr_mask}, rr_drl, {})
    check("via copper encroaching on RoundRect SMD mask opening fails",
          r["vias/in-pad"][0] == vg.FAIL and "copper" in r["vias/in-pad"][1],
          str(r["vias/in-pad"]))

    # 3. Cross-layer collision: via colliding with B_Mask SMD pad fails.
    bmask_hit = "%TO.C,LED5*%\n" + flash(10, 10, 12) + "%TD*%\n"
    r = run_vip({"b-F_Cu.gbr": via_cu, "b-F_Mask.gbr": "", "b-B_Mask.gbr": bmask_hit}, via_drl, {})
    check("cross-layer via colliding with B_Mask SMD pad fails",
          r["vias/in-pad"][0] == vg.FAIL and "B_Mask LED5" in r["vias/in-pad"][1],
          str(r["vias/in-pad"]))

    # 4. Via clear of SMD mask openings (and THT component drill at 30,30) passes.
    fmask_clear = (
        "%TO.C,R1*%\n" + flash(20, 20, 12) + "%TD*%\n"
        "%TO.C,J1*%\n" + flash(30, 30, 11) + "%TD*%\n"
    )
    r = run_vip({"b-F_Cu.gbr": via_cu, "b-F_Mask.gbr": fmask_clear}, via_drl, {})
    check("via clear of SMD mask openings (THT drill ignored) passes",
          r["vias/in-pad"][0] == vg.PASS, str(r["vias/in-pad"]))

    # 5. allow_via_in_pad exempts matching pad; no_via_pads overrides allow_via_in_pad.
    r = run_vip({"b-F_Cu.gbr": via_cu, "b-F_Mask.gbr": fmask_hit}, via_drl,
                {"route": {"allow_via_in_pad": ["R1.1"]}})
    check("allow_via_in_pad exempts matching pad, and the pad is named",
          r["vias/in-pad"][0] == vg.PASS and "R1.1 x1" in r["vias/in-pad"][1],
          str(r["vias/in-pad"]))

    r = run_vip({"b-F_Cu.gbr": via_cu, "b-F_Mask.gbr": fmask_hit}, via_drl,
                {"route": {"allow_via_in_pad": ["R1.*"], "no_via_pads": ["R1.1"]}})
    check("no_via_pads overrides allow_via_in_pad",
          r["vias/in-pad"][0] == vg.FAIL, str(r["vias/in-pad"]))

    # 6. [[thermal_vias]] rectangle exempts vias inside it (unless in no_via_pads).
    r = run_vip({"b-F_Cu.gbr": via_cu, "b-F_Mask.gbr": fmask_hit}, via_drl,
                {"thermal_vias": [{"name": "ep", "x1": 9.0, "y1": 9.0, "x2": 11.0, "y2": 11.0, "min_count": 1}]})
    check("[[thermal_vias]] rectangle exempts vias inside it",
          r["vias/in-pad"][0] == vg.PASS, str(r["vias/in-pad"]))

    # 7. forbid_via_in_pad = false skips check.
    r = run_vip({"b-F_Cu.gbr": via_cu, "b-F_Mask.gbr": fmask_hit}, via_drl,
                {"route": {"forbid_via_in_pad": False}})
    check("forbid_via_in_pad = false skips check",
          r["vias/in-pad"][0] == vg.SKIP, str(r["vias/in-pad"]))


def ledger_tests() -> None:
    """[[silkscreen.accept]] and [[nets.power.accept]]: reasoned, narrow, never stale."""
    over = {"b-F_Silkscreen.gbr": track(98, 20, 103, 20) + track(10, 10, 20, 10)}
    r = run(over, {})
    check("silk past the outline fails", r["silk/F_Silkscreen"][0] == vg.FAIL)
    acc = {"name": "J3 overhang", "x1": 97, "y1": 15, "x2": 105, "y2": 25,
           "reason": "edge connector body overhangs by design"}
    r = run(over, {"silkscreen": {"accept": [acc]}})
    check("an accepted overhang area passes and says so",
          r["silk/F_Silkscreen"][0] == vg.PASS and "accepted" in r["silk/F_Silkscreen"][1]
          and "silk/accept" not in r, str(r.get("silk/F_Silkscreen")))
    r = run({"b-F_Silkscreen.gbr": track(98, 60, 103, 60)}, {"silkscreen": {"accept": [acc]}})
    check("it does not excuse silk past the edge anywhere else",
          r["silk/F_Silkscreen"][0] == vg.FAIL)
    r = run({"b-F_Silkscreen.gbr": track(10, 10, 20, 10)}, {"silkscreen": {"accept": [acc]}})
    check("an accept entry with nothing in it fails as stale",
          r.get("silk/accept", ("",))[0] == vg.FAIL, str(r.get("silk/accept")))
    r = run(over, {"silkscreen": {"accept": [{k: v for k, v in acc.items() if k != "reason"}]}})
    check("an accept entry with no reason fails", r.get("silk/accept", ("",))[0] == vg.FAIL)

    thin = {"b-F_Cu.gbr": "%TO.N,VBUS*%\n" + track(10, 10, 30, 10) + "%TD*%\n",
            "b-B_Cu.gbr": ""}
    pw = {"patterns": ["VBUS"], "min_width_mm": 0.5}
    r = run(thin, {"nets": {"power": dict(pw)}})
    check("a 0.3 mm trace on a 0.5 mm power net fails", r["power/width"][0] == vg.FAIL,
          str(r["power/width"]))
    ok = {"net": "VBUS", "min_width_mm": 0.3, "reason": "sense tap, 5 mA"}
    r = run(thin, {"nets": {"power": dict(pw, accept=[ok])}})
    check("[[nets.power.accept]] with a floor and a reason passes it and names it",
          r["power/width"][0] == vg.PASS and "sense tap" in r["power/width"][1],
          str(r["power/width"]))
    r = run(thin, {"nets": {"power": dict(pw, accept=[dict(ok, min_width_mm=0.4)])}})
    check("copper thinner than the accepted floor still fails", r["power/width"][0] == vg.FAIL)
    r = run(thin, {"nets": {"power": dict(pw, accept=[ok, dict(ok, net="VSYS")])}})
    check("an accept entry for a net with no thin copper fails as stale",
          r["power/width"][0] == vg.FAIL and "match nothing" in r["power/width"][1])


def layer_name_tests() -> None:
    """No copper layer may be dropped because of how its file is named."""
    six = ["b-F_Cu.gtl", "b-In1_Cu.g1", "b-In2_Cu.g2", "b-In3_Cu.g3", "b-In4_Cu.g4", "b-B_Cu.gbl"]
    planes = {"layers": {"planes": ["In1_Cu", "In4_Cu"]}, "build": {"layers": 6}}
    r = run({f: track(10, 10, 30, 10) for f in six}, planes)
    check("per-layer extensions: all six copper layers are read", r["package/copper"][0] == vg.PASS,
          str(r["package/copper"]))
    check("a track on a plane is found in .g1 and .g4 files",
          all(r.get(f"planes/{ly}", ("",))[0] == vg.FAIL for ly in ("In1_Cu", "In4_Cu")), str(r))
    r = run({"board.gtl": region(FULL), "board.g1": region(FULL), "board.g2": region(FULL),
             "board.gbl": region(FULL)}, {"build": {"layers": 4}})
    check("a file named only by its extension is placed by it", r["package/copper"][0] == vg.PASS,
          str(r["package/copper"]))

    def x2(fn):
        return f"%TF.FileFunction,{fn}*%\n" + region(FULL)
    r = run({"one.gbr": x2("Copper,L1,Top"), "two.ger": x2("Copper,L2,Inr"),
             "three.gbr": x2("Copper,L3,Inr"),
             "four.gbr": "G04 #@! TF.FileFunction,Copper,L4,Bot*\n" + region(FULL)},
            {"build": {"layers": 4}})
    check("a file whose name says nothing is placed by what it says it is",
          r["package/copper"] == (vg.PASS, "4 layers: F_Cu, In1_Cu, In2_Cu, B_Cu"), str(r["package/copper"]))
    r = run({"b-F_Cu.gbr": region(FULL), "b-B_Cu.gbr": region(FULL), "b-In1_Cu.gbr": region(FULL),
             "b-job.gbrjob": ""}, {})
    check("an unreadable job file claims nothing", "package/job" not in r)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        for f in ("b-F_Cu.gbr", "b-B_Cu.gbr"):
            (root / f).write_text(HEAD + region(FULL) + "M02*\n")
        (root / "b-job.gbrjob").write_text('{"GeneralSpecs": {"LayerNumber": 4}}')
        rep = vg.Report()
        vg.check_package_sane(vg.load_package(root), {}, rep)
    check("fewer copper layers than the job file lists fails, with no [build] layers set",
          any(x.check == "package/job" and x.status == vg.FAIL for x in rep.results))


def main() -> int:
    layer_name_tests()
    keepout_tests()
    ledger_tests()
    package_tests()
    source_tests()
    config_tests()
    netlist_ipc_tests()
    netlist_name_tests()
    settings_tests()
    package_folder_tests()
    fiducial_tests()
    fiducial_side_tests()
    vias_in_pads_tests()
    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
