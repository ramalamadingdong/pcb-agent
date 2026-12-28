#!/usr/bin/env python3
"""Tests of validate_gerbers.py: a fab package read, and its files held to each
other.

    python3 scripts/test_fab_package.py

The board is written here as text, as KiCad plots one, and each case damages
one thing in it. No KiCad and no dependencies, like the checker.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import validate_gerbers as vg  # noqa: E402

failures: list[str] = []


def check(name: str, cond: bool, detail: object = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def says(name: str, got: tuple[str, str], status: str, *words: str) -> None:
    check(name, got[0] == status and all(w in got[1] for w in words), got)


# ---- a board written as text -----------------------------------------------

# The apertures by what they are for: 10-12 tracks, 20 via, 21 through pad,
# 22 surface pad, 23 fiducial, 24 a wide opening.
HEAD = ("%FSLAX46Y46*%\n%MOMM*%\n%ADD10C,0.300000*%\n%ADD11C,0.600000*%\n%ADD12C,0.200000*%\n"
        "%TA.AperFunction,ViaPad*%\n%ADD20C,0.600000*%\n"
        "%TA.AperFunction,ComponentPad*%\n%ADD21C,1.700000*%\n"
        "%TA.AperFunction,SMDPad,CuDef*%\n%ADD22R,1.000000X1.400000*%\n"
        "%TA.AperFunction,FiducialPad,Local*%\n%ADD23C,1.000000*%\n%TD*%\n"
        "%ADD24R,4.400000X1.400000*%\n")


def c(v: float) -> str:
    return str(int(round(v * 1e6)))


def line(*pts, ap: int = 10) -> str:
    return (f"D{ap}*\nX{c(pts[0][0])}Y{c(pts[0][1])}D02*\n"
            + "".join(f"X{c(x)}Y{c(y)}D01*\n" for x, y in pts[1:]))


def flash(x: float, y: float, ap: int = 22) -> str:
    return f"D{ap}*\nX{c(x)}Y{c(y)}D03*\n"


def fill(x1: float, y1: float, x2: float, y2: float) -> str:
    pts = [(x2, y1), (x2, y2), (x1, y2), (x1, y1)]
    return (f"G36*\nX{c(x1)}Y{c(y1)}D02*\n"
            + "".join(f"X{c(x)}Y{c(y)}D01*\n" for x, y in pts) + "G37*\n")


def on(net: str, body: str) -> str:
    return f"%TO.N,{net}*%\n{body}%TD*%\n"


def pad(ref: str, pin: str, net: str, x: float, y: float, ap: int = 22) -> str:
    return f"%TO.P,{ref},{pin}*%\n%TO.N,{net}*%\n{flash(x, y, ap)}%TD*%\n"


def beside(body: str, dx: float, dy: float) -> str:
    """The same drawing from another origin."""
    return re.sub(r"X(-?\d+)Y(-?\d+)D", lambda m: f"X{int(m[1]) + int(c(dx))}Y{int(m[2]) + int(c(dy))}D", body)


EDGE = line((0, 0), (80, 0), (80, 50), (0, 50), (0, 0))
J1 = pad("J1", "1", "VCC", 60, 20, 21) + pad("J1", "2", "GND", 60, 23, 21)
PARTS = (pad("R1", "1", "VCC", 20, 20) + pad("R1", "2", "SIG", 23, 20)
         + pad("U1", "1", "SIG", 40, 40) + pad("U1", "2", "GND", 43, 40))
VCC = on("VCC", line((20, 20), (20, 10), (60, 10), (60, 20)))
SIG = on("SIG", line((23, 20), (40, 20), (40, 40)))
VIA = on("GND", flash(46, 40, 20))
TOP = PARTS + J1 + VCC + SIG + VIA + on("GND", line((43, 40), (46, 40)))
POUR = on("GND", fill(30, 22, 62, 45))
BOTTOM = J1 + VIA + POUR
LANDS = "".join(flash(x, y) for x, y in ((20, 20), (23, 20), (40, 40), (43, 40)))
LEADS = flash(60, 20, 21) + flash(60, 23, 21)
DRILL = ("M48\n; #@! TF.FileFunction,Plated,1,2,PTH\nFMAT,2\nMETRIC\n"
         "; #@! TA.AperFunction,Plated,PTH,ViaDrill\nT1C0.300\n"
         "; #@! TA.AperFunction,Plated,PTH,ComponentDrill\nT2C1.000\n%\nG90\nG05\n"
         "T1\nX46.0Y40.0\nT2\nX60.0Y20.0\nX60.0Y23.0\nM30\n")
ROWS = "GND,U1,2\nGND,J1,2\nVCC,R1,1\nVCC,J1,1\nSIG,R1,2\nSIG,U1,1\n"


def place(net: str, ref: str, pin: str, x: float, y: float, hole: float = 0, plated: bool = True,
          side: int = 0) -> str:
    """A line of an IPC-D-356 netlist."""
    drill = f"D{round(hole / 0.00254):04d}{'P' if plated else 'U'}" if hole else " " * 6
    return (f"{317 if hole else 327}{net:<14.14}   {ref:<6.6}{'-' if ref != 'VIA' else ' '}{pin:<4.4} "
            f"{drill}A{side:02d}X{round(x / 0.00254):+07d}Y{round(y / 0.00254):+07d}X0100Y0000R000S0\n")


D356 = ("P  JOB   small\nP  UNITS CUST 0\n" + place("GND", "VIA", "", 46, 40, 0.3)
        + place("VCC", "J1", "1", 60, 20, 1.0) + place("GND", "J1", "2", 60, 23, 1.0)
        + place("VCC", "R1", "1", 20, 20, side=1) + place("SIG", "R1", "2", 23, 20, side=1)
        + place("SIG", "U1", "1", 40, 40, side=1) + place("GND", "U1", "2", 43, 40, side=1) + "999\n")

FILES = {"b-F_Cu.gbr": TOP, "b-B_Cu.gbr": BOTTOM, "b-Edge_Cuts.gbr": EDGE,
         "b-F_Mask.gbr": LANDS + LEADS, "b-B_Mask.gbr": LEADS, "b-F_Paste.gbr": LANDS,
         "b-PTH.drl": DRILL}
RAW = {".drl", ".xln", ".txt", ".d356", ".gbrjob", ".csv", ".json"}


def write(root: Path, files: dict[str, str | None]) -> None:
    for name, body in files.items():
        if body is None:
            continue
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body if path.suffix in RAW else HEAD + body + "M02*\n", encoding="utf-8")


class Lines(dict):
    """{check: (status, what it says)}. A check that said nothing has no line."""

    def __missing__(self, _name: str) -> tuple[str, str]:
        return "no line", ""


def run(changes: dict[str, str | None] | None = None, cfg: dict | None = None, rows: str | None = ROWS,
        only: tuple | None = None, also=None) -> dict[str, tuple[str, str]]:
    """The small board with some files changed, or gone (None), under every check.

    `only`: files to take instead of the whole board. `also(root, pkg)` is
    called before the checks.
    """
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "fab"
        root.mkdir()
        write(root, {**{k: v for k, v in FILES.items() if only is None or k in only}, **(changes or {})})
        pkg = vg.load_package(root)
        if rows is not None:
            pkg.netlist_csv = Path(td) / "netlist.csv"
            pkg.netlist_csv.write_text("Net,RefDes,Pin\n" + rows)
        if also:
            also(root, pkg)
        rep = vg.Report()
        for chk in vg.CHECKS:
            chk(pkg, cfg or {}, rep)
        return Lines({r.check: (r.status, r.detail) for r in rep.results})


def draws(text: str) -> vg.GerberLayer:
    """What a gerber file draws, read on its own."""
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "x.gbr"
        path.write_text(text, encoding="utf-8")
        return vg.parse_gerber(path)


def drills(text: str, name: str = "b.drl") -> tuple[list[vg.Hole], list[str]]:
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / name
        path.write_text(text)
        wrong: list[str] = []
        return vg.parse_drill(path, wrong), wrong


# ---- one net is one piece of copper ----------------------------------------

def joined_tests() -> None:
    says("a whole board passes, each net followed from pad to pad", run()["copper/nets"], vg.PASS,
         "6 pads on 3 nets", "3 plated holes")

    short = VCC.replace(c(60) + "Y" + c(20), c(60) + "Y" + c(18.9))
    says("a track that ends 0.1 mm before its pad is an open net",
         run({"b-F_Cu.gbr": TOP.replace(VCC, short)})["copper/nets"], vg.FAIL, "VCC is 2 pieces")
    says("a track of one net laid over another's is a short, and says where",
         run({"b-F_Cu.gbr": TOP + on("SIG", line((23, 20), (23, 9.9)))})["copper/nets"], vg.FAIL,
         "SIG", "VCC", "one piece", "F_Cu at (")
    says("a hole missing from the drill file leaves the two sides apart",
         run({"b-PTH.drl": DRILL.replace("T1\nX46.0Y40.0\n", "")})["copper/nets"], vg.FAIL,
         "GND is 2 pieces")
    says("a pour that was never filled leaves its net open",
         run({"b-B_Cu.gbr": J1 + VIA})["copper/nets"], vg.FAIL, "GND is 2 pieces")
    says("a hole through copper of two nets joins them",
         run({"b-F_Cu.gbr": TOP + on("VCC", line((40, 10), (33, 24))),
              "b-PTH.drl": DRILL.replace("X46.0Y40.0\n", "X46.0Y40.0\nX33.0Y24.0\n")})["copper/nets"],
         vg.FAIL, "GND", "VCC", "one piece")

    edge = run({"b-B_Cu.gbr": J1 + VIA + on("GND", fill(30, 32, 62, 45) + fill(30, 22, 62, 32))})
    says("two pours of one net that share an edge are not joined", edge["copper/nets"], vg.FAIL,
         "GND is 2 pieces", "touch along an edge")
    lap = run({"b-B_Cu.gbr": J1 + VIA + on("GND", fill(30, 31.99, 62, 45) + fill(30, 22, 62, 32))})
    says("...and 0.01 mm of overlap joins them", lap["copper/nets"], vg.PASS)
    # KiCad plots a pour with a hole in it as one outline, slit from the outside
    # in; what stands in the hole is not in the pour.
    slit = [(30, 22), (62, 22), (62, 45), (30, 45), (30, 40), (45, 40), (45, 41), (47, 41), (47, 39),
            (45, 39), (45, 40), (30, 40)]
    pour = f"G36*\nX{c(30)}Y{c(22)}D02*\n" + "".join(
        f"X{c(x)}Y{c(y)}D01*\n" for x, y in slit[1:] + slit[:1]) + "G37*\n"
    says("a via in the clearance hole of a pour is not joined to it",
         run({"b-B_Cu.gbr": J1 + VIA + on("GND", pour)})["copper/nets"], vg.FAIL, "GND is 2 pieces")

    # What the copper was meant to be comes from netlist.csv, not from the plot.
    says("a pad plotted on another net than netlist.csv has it on fails",
         run({}, rows=ROWS.replace("SIG,U1,1", "VCC,U1,1"))["copper/nets"], vg.FAIL, "SIG", "VCC")
    says("a pin of netlist.csv with no pad in the gerbers fails",
         run({}, rows=ROWS + "SIG,R9,1\n")["copper/nets"], vg.FAIL, "R9.1 (SIG)", "no pad")
    lone = pad("U1", "3", "unconnected-(U1-Pad3)", 40, 43)
    says("a pin that is meant to be on no net and has copper to one fails",
         run({"b-F_Cu.gbr": TOP + lone + on("SIG", line((40, 40), (40, 43)))}, rows=ROWS + "NC,U1,3\n")
         ["copper/nets"], vg.FAIL, "U1.3", "no net", "SIG")
    says("...and one that stands alone passes",
         run({"b-F_Cu.gbr": TOP + lone}, rows=ROWS + "NC,U1,3\n")["copper/nets"], vg.PASS)
    says("with no netlist.csv the nets are the gerbers' own", run(rows=None)["copper/nets"], vg.PASS)
    says("gerbers that name no net, and no netlist.csv, prove nothing",
         run({"b-F_Cu.gbr": pad("R1", "1", "", 20, 20), "b-B_Cu.gbr": ""}, rows=None)["copper/nets"],
         vg.SKIP, "names a net")

    # A net tie: copper that a part draws, not as a pad, to join two nets.
    tie = (pad("NT1", "1", "GND", 50, 40) + pad("NT1", "2", "AGND", 53, 40)
           + "%TO.C,NT1*%\n" + line((50, 40), (53, 40)) + "%TD*%\n" + on("GND", line((46, 40), (50, 40))))
    tied = ROWS + "GND,NT1,1\nAGND,NT1,2\n"
    says("a part's own copper may join two of its nets (a net tie), and is named",
         run({"b-F_Cu.gbr": TOP + tie}, rows=tied)["copper/nets"], vg.PASS, "NT1", "AGND and GND")
    says("a plain track between the same two pads is a short",
         run({"b-F_Cu.gbr": TOP + tie.replace("%TO.C,NT1*%\n", "")}, rows=tied)["copper/nets"], vg.FAIL,
         "AGND", "GND", "one piece")
    says("a third net on the copper of the tie is joined to both",
         run({"b-F_Cu.gbr": TOP + tie + on("SIG", line((40, 40), (40, 42), (51.5, 42), (51.5, 40)))}, rows=tied)
         ["copper/nets"], vg.FAIL, "SIG lies on the copper with which NT1 joins AGND and GND", "F_Cu at (")
    says("...one of its own two nets there is not",
         run({"b-F_Cu.gbr": TOP + tie + on("GND", line((50, 40), (50, 42), (51.5, 42), (51.5, 40)))}, rows=tied)
         ["copper/nets"], vg.PASS)
    lap = {"b-F_Cu.gbr": TOP + pad("NT1", "1", "GND", 50, 40) + pad("NT1", "2", "AGND", 50.8, 40)
           + on("GND", line((46, 40), (50, 40))), "b-F_Mask.gbr": LANDS + LEADS + flash(50, 40) + flash(50.8, 40)}
    says("a tie whose pads lie on each other looks like a fault, and the way out is named",
         run(lap, rows=tied)["copper/nets"], vg.FAIL, "Two pads of NT1 lie on each other", "[[copper.accept]]")
    says("...and passes with that entry", run(lap, {"copper": {"accept": [
        {"nets": ["GND", "AGND"], "reason": "a net tie"}]}}, rows=tied)["copper/nets"], vg.PASS,
        "AGND and GND joined (a net tie)")
    tab = pad("J2", "MP", "N/C", 10, 30)
    says("a tab that is on no net may stand there", run({"b-F_Cu.gbr": TOP + tab})["copper/nets"], vg.PASS)
    says("...and have no net's copper on it",
         run({"b-F_Cu.gbr": TOP + tab + on("VCC", line((20, 20), (10, 30)))})["copper/nets"], vg.FAIL,
         "J2.MP, meant to be on no net, joined to VCC")
    shell = pad("J2", "SH", "SHIELD", 10, 30) + pad("J2", "SH", "SHIELD", 14, 30)
    says("pads of one number are joined inside the part, and that is said",
         run({"b-F_Cu.gbr": TOP + shell}, rows=ROWS + "SHIELD,J2,SH\n")["copper/nets"], vg.PASS,
         "SHIELD is joined only inside J2.SH")

    wrong = {"b-F_Cu.gbr": TOP + on("SIG", line((23, 20), (23, 9.9)))}
    ok = {"nets": ["SIG", "VCC"], "reason": "joined on purpose for the bring-up"}
    says("[[copper.accept]] with both nets and a reason lets it pass, and is printed",
         run(wrong, {"copper": {"accept": [ok]}})["copper/nets"], vg.PASS, "on purpose")
    says("...with other nets it does not",
         run(wrong, {"copper": {"accept": [{**ok, "nets": ["GND", "VCC"]}]}})["copper/nets"], vg.FAIL)
    says("...with nothing left to accept it is stale",
         run({}, {"copper": {"accept": [ok]}})["copper/nets"], vg.FAIL, "stale")
    says("...without a reason it is refused",
         run(wrong, {"copper": {"accept": [{"nets": ["SIG", "VCC"]}]}})["copper/nets"], vg.FAIL, "reason")
    # VCC with three pads, cut on one side of the middle one, or on both.
    cut = {n: TOP.replace(VCC, "".join(on("VCC", line(*p)) for p in (((20, 20), (20, 10), (29, 10)), ((30, 10), (39, 10)),
                                                                    ((39 if n == 2 else 40, 10), (60, 10), (60, 20)))))
           .replace(PARTS, PARTS + pad("C1", "1", "VCC", 34, 10)) for n in (2, 3)}
    split = {"nets": ["VCC"], "reason": "the other half is on the next board"}
    of = {(n, k): run({"b-F_Cu.gbr": cut[n]}, {"copper": {"accept": [{**split, **({"pieces": k} if k else {})}]}},
                      rows=ROWS + "VCC,C1,1\n")["copper/nets"] for n in (2, 3) for k in (0, 3)}
    says("a net accepted in two pieces is two", of[2, 0], vg.PASS, "accepted: VCC in 2 pieces")
    says("...and when a track more is cut, that is not covered", of[3, 0], vg.FAIL, "VCC is 3 pieces", "is for 2")
    says("...unless it says three", of[3, 3], vg.PASS, "in 3 pieces")
    says("...which two are not", of[2, 3], vg.FAIL, "VCC is 2 pieces", "is for 3")

    # What the mill and the drill take away again.
    notch = line((0, 0), (39, 0), (39, 15), (41, 15), (41, 0), (80, 0), (80, 50), (0, 50), (0, 0))
    says("a track that a notch in the outline cuts is cut",
         run({"b-Edge_Cuts.gbr": notch})["copper/nets"], vg.FAIL, "VCC on F_Cu runs over a slot or a notch")
    slot = line((39, 5), (41, 5), (41, 15), (39, 15), (39, 5))
    says("...and by a slot", run({"b-Edge_Cuts.gbr": EDGE + slot})["copper/nets"], vg.FAIL, "VCC on F_Cu runs over")
    says("...a notch beside it does not", run({"b-Edge_Cuts.gbr": EDGE + slot.replace(c(15), c(9))})["copper/nets"],
         vg.PASS)
    says("a track off the board is not there", run({"b-Edge_Cuts.gbr": EDGE.replace(c(80), c(50))})["copper/nets"],
         vg.FAIL, "VCC on F_Cu runs off the board at (60.00, 10.00)", "J1.1 on F_Cu is off the board")
    # A title in copper beside the board, as KiCad plots a text: strokes on no net.
    def title(x: float, y: float) -> str:
        return line((x, y), (x + 2, y)) + line((x, y), (x, y + 3))
    aside = run({"b-F_Cu.gbr": TOP + title(90, 10), "b-B_Cu.gbr": BOTTOM + title(20, -9)})["copper/nets"]
    says("a text in copper beside the board is no fault, and is said", aside, vg.PASS,
         "2 lines on F_Cu beside the board, on no net", "2 lines on B_Cu")
    for what, more in (("one that reaches over the edge", title(79, 10)), ("one that touches it", title(80.1, 10)),
                       ("a line that goes past it on both sides", line((-5, 30), (85, 30))),
                       ("the same line on a net", on("GND", line((90, 10), (92, 10))))):
        says(f"...{what} is one", run({"b-F_Cu.gbr": TOP + more})["copper/nets"], vg.FAIL, "runs off the board")
    says("...and so is one that goes to a pad out there",
         run({"b-F_Cu.gbr": TOP + pad("X1", "1", "", 90, 10) + line((90, 10), (95, 10))})["copper/nets"], vg.FAIL,
         "a track on F_Cu runs off the board", "X1.1 on F_Cu is off the board")
    bore = "M48\n; #@! TF.FileFunction,NonPlated,1,2,NPTH\nMETRIC\nT1C{}\n%\nT1\nX40.0Y{}\nM30\n"
    says("an unplated hole on a track cuts it", run({"b-NPTH.drl": bore.format(3.2, 10)})["copper/nets"], vg.FAIL,
         "VCC on F_Cu is drilled through at (40.00, 10.00)", "3.20 mm")
    says("...one that leaves less than half of it too", run({"b-NPTH.drl": bore.format(3.2, 11.55)})["copper/nets"],
         vg.FAIL, "drilled through")
    says("...one that grazes it does not", run({"b-NPTH.drl": bore.format(3.2, 11.7)})["copper/nets"], vg.PASS)
    says("...nor one beside it", run({"b-NPTH.drl": bore.format(3.2, 12)})["copper/nets"], vg.PASS)
    # C1.1 lies in the pour that joins it, so no track says that it is gone.
    held = {"b-B_Cu.gbr": BOTTOM + pad("C1", "1", "GND", 52, 30)}
    rows, there = ROWS + "GND,C1,1\n", bore.replace("X40.0", "X52.0")
    for size, y, lost in ((2.0, 30, 100), (1.6, 30, 100), (0.9, 30.25, 4)):
        says(f"an unplated hole of {size} mm on a pad in a pour takes it away",
             run({**held, "b-NPTH.drl": there.format(size, y)}, rows=rows)["copper/nets"], vg.FAIL,
             f"C1.1 on B_Cu is drilled through at (52.00, {y:.2f}): {size:.2f} mm, not plated, and {lost}")
    says("...one that takes its corner does not", run({**held, "b-NPTH.drl": there.format(0.9, 30.9)}, rows=rows)
         ["copper/nets"], vg.PASS)
    rows = ROWS + "GND,H1,1\n"
    ring = {"b-B_Cu.gbr": BOTTOM + "%TA.AperFunction,SMDPad,CuDef*%\n%ADD30C,6.400000*%\n%TD*%\n"
            + pad("H1", "1", "GND", 52, 30, 30)}
    says("...nor does the hole in the middle of a screw's pad",
         run({**ring, "b-NPTH.drl": there.format(3.2, 30)}, rows=rows)["copper/nets"], vg.PASS)
    says("...but the same hole beside its middle does",
         run({**ring, "b-NPTH.drl": there.format(3.2, 31)}, rows=rows)["copper/nets"], vg.FAIL,
         "H1.1 on B_Cu is drilled through")
    # A narrow ring, most of which goes with the hole: right where the hole is that
    # pad's own (KiCad calls it a washer's), and a lost pad where it is not.
    for use, status in (("SMDPad,CuDef", vg.FAIL), ("WasherPad", vg.PASS)):
        thin = ring["b-B_Cu.gbr"].replace("SMDPad,CuDef", use).replace("6.400000", "4.000000")
        says(f"a hole that takes two thirds of a pad, {use}: {status}",
             run({"b-B_Cu.gbr": thin, "b-NPTH.drl": there.format(3.2, 30)}, rows=rows)["copper/nets"], status)

    # A panel: the board and a copy of it 100 mm further up. A cut in one of the
    # two is mended by the other, where pads go by their name.
    def twice(text: str) -> str:
        return text + "".join(re.sub(r"Y(-?\d+)", lambda m: f"Y{int(m[1]) + 100_000_000}", ln)
                              for ln in text.splitlines(keepends=True))
    says("two copies of a board in one package are not followed, and that is said",
         run({"b-F_Cu.gbr": twice(TOP), "b-B_Cu.gbr": twice(BOTTOM)})["copper/nets"], vg.SKIP, "2 times", "panel")

    says("copper that is drawn and then erased is not judged",
         run({"b-B_Cu.gbr": BOTTOM + "%LPC*%\n" + fill(40, 30, 50, 35) + "%LPD*%\n"})["copper/nets"],
         vg.SKIP, "B_Cu", "clear polarity")
    none = run({"b-PTH.drl": None})
    says("without a drill file nothing joins the layers", none["copper/nets"], vg.SKIP, "no drill file")
    check("...and that is a failure of its own", none["package/drill"][0] == vg.FAIL)

    # A blind via joins the layers it goes through and no others.
    inner = {"b-In1_Cu.gbr": VIA + J1, "b-In2_Cu.gbr": J1}
    through = DRILL.replace("Plated,1,2,PTH", "Plated,1,4,PTH")
    says("four layers, holes through all of them", run({**inner, "b-PTH.drl": through})["copper/nets"],
         vg.PASS, "4 layers")
    blind = {"b-PTH.drl": through.replace("T1\nX46.0Y40.0\n", ""),
             "b-L12.drl": DRILL.replace("X60.0Y20.0\nX60.0Y23.0\n", "").replace("T2\n", "")}
    says("a hole from the first layer to the second does not reach the last",
         run({**inner, **blind})["copper/nets"], vg.FAIL, "GND is 2 pieces")

    # No X2 attributes: the pads are found by the places the netlist file gives.
    bare = {k: "".join(ln + "\n" for ln in v.splitlines() if "%TO" not in ln and "%TD" not in ln)
            for k, v in FILES.items() if k.endswith("_Cu.gbr")}
    says("without X2 attributes the IPC-D-356 netlist says where the pads are",
         run({**bare, "b.d356": D356})["copper/nets"], vg.PASS, "6 pads on 3 nets", "by their places")
    says("...and an open net is found that way too",
         run({**bare, "b.d356": D356, "b-B_Cu.gbr": flash(60, 23, 21) + flash(46, 40, 20)})["copper/nets"],
         vg.FAIL, "GND is 2 pieces")
    says("without either, nothing is claimed", run(bare)["copper/nets"], vg.SKIP, "X2")
    says("a netlist drawn from another origin finds no pads, and that is said",
         run({**bare, "b.d356": D356.replace("X+0", "X+1")})["copper/nets"], vg.SKIP, "have no copper")
    corners = "".join(place("N/C", f"H{n}", "", x, y, 3.2, plated=False)
                      for n, (x, y) in enumerate(((4, 4), (76, 4), (4, 46), (76, 46)), 1))
    says("...but a mounting hole without copper is no lost pad",
         run({**bare, "b.d356": D356.replace("999\n", corners + "999\n")})["copper/nets"], vg.PASS, "6 pads")


# ---- the drill file and the copper -----------------------------------------

def drill_tests() -> None:
    good = run({"b.d356": D356})
    says("holes in the middle of their pads pass", good["drill/copper"], vg.PASS, "3 plated holes")
    says("...with the sizes the IPC-D-356 netlist has", good["drill/sizes"], vg.PASS, "3 holes")
    moved = DRILL.replace("X46", "X146").replace("X60", "X160")
    says("a drill file from another origin fails", run({"b-PTH.drl": moved})["drill/copper"], vg.FAIL,
         "3 of 3 plated holes come out on F_Cu where there is no copper")
    says("a via hole 0.2 mm off its pad fails",
         run({"b-PTH.drl": DRILL.replace("X46.0", "X46.2")})["drill/copper"], vg.FAIL, "not in the middle")
    lost = run({"b-PTH.drl": DRILL.replace("X60.0Y23.0\n", ""), "b.d356": D356})
    says("a through pad with no hole fails", lost["drill/copper"], vg.FAIL, "1 through pads", "(60.00, 23.00)")
    says("...and the netlist misses it too", lost["drill/sizes"], vg.FAIL, "J1.2", "no hole")
    says("a hole of another size than the netlist says fails",
         run({"b-PTH.drl": DRILL.replace("T1C0.300", "T1C0.200"), "b.d356": D356})["drill/sizes"],
         vg.FAIL, "a via", "0.20 mm", "says 0.30 mm")
    says("a hole the netlist does not have fails",
         run({"b-PTH.drl": DRILL.replace("X60.0Y23.0\n", "X60.0Y23.0\nX62.0Y43.0\n"), "b.d356": D356})
         ["drill/sizes"], vg.FAIL, "not in it", "(62.00, 43.00)")
    unplated = "M48\n; #@! TF.FileFunction,NonPlated,1,2,NPTH\nMETRIC\nT1C1.000\n%\nT1\nX60.0Y20.0\nM30\n"
    says("a hole that was to be plated and is in the other file fails",
         run({"b-PTH.drl": DRILL.replace("X60.0Y20.0\n", ""), "b-NPTH.drl": unplated, "b.d356": D356})
         ["drill/sizes"], vg.FAIL, "J1.1", "unplated")
    says("...and without a netlist too",
         run({"b-PTH.drl": DRILL.replace("X60.0Y20.0\n", ""), "b-NPTH.drl": unplated})["drill/copper"],
         vg.FAIL, "through pads", "(60.00, 20.00)")

    # One drill file for everything, and no word on plating: a mounting hole is
    # in it, and has no copper.
    silent = "M48\nMETRIC\nT1C0.300\nT2C1.000\nT3C3.200\n%\nT1\nX46.0Y40.0\nT2\nX60.0Y20.0\nX60.0Y23.0\nT3\n"
    r = run({"b-PTH.drl": None, "b.drl": silent + "X4.0Y4.0\nM30\n"})
    says("a drill file that does not say what is plated may hold a mounting hole", r["drill/copper"],
         vg.PASS, "1 more have no copper", "taken for unplated")
    r = run({"b-PTH.drl": None, "b.drl": silent + "X4.0Y4.0\nM30\n",
             "b.d356": D356 + place("N/C", "H1", "", 4, 4, 3.2, plated=False)})
    says("...which the netlist calls unplated, and nobody else said a word", r["drill/sizes"], vg.PASS, "4 holes")
    says("...but not when most of its holes are nowhere",
         run({"b-PTH.drl": None, "b.drl": silent.replace("X46", "X6").replace("X60", "X0") + "M30\n"})
         ["drill/copper"], vg.FAIL, "no copper")
    says("a netlist of another origin is named as that",
         run({"b.d356": D356.replace("X+0", "X+1")})["drill/sizes"], vg.FAIL, "3 of the 3 holes", "another origin")

    # Four layers. A via may stop short of the last one, and KiCad's netlist has it
    # as a record 307. Or it has no ring on an outer layer that it does not use.
    ring = {n: J1 + VIA for n in ("In1", "In2")}
    four = {**{f"b-{n}_Cu.gbr": body for n, body in ring.items()},
            "b-PTH.drl": DRILL.replace("Plated,1,2,PTH", "Plated,1,4,PTH")}
    short = {**four, "b-PTH.drl": four["b-PTH.drl"].replace("T1\nX46.0Y40.0\n", ""),
             "b-L12.drl": DRILL.replace("X60.0Y20.0\nX60.0Y23.0\n", "").replace("T2\n", "")}
    blind = place("GND", "VIA", "", 46, 40, 0.3, side=1)
    says("a blind via is in the netlist too",
         run({**short, "b.d356": D356.replace(place("GND", "VIA", "", 46, 40, 0.3), "307" + blind[3:])})
         ["drill/sizes"], vg.PASS, "3 holes")
    inside = {**four, "b-F_Cu.gbr": PARTS + J1 + VCC + SIG, "b-B_Cu.gbr": J1}
    r = run(inside)
    says("a via that joins two inner layers needs no ring on the outer ones", r["drill/copper"], vg.PASS,
         "1 via(s) have no ring")
    says("...one with a ring on one layer alone joins nothing, and is in no pad",
         run({**inside, "b-In2_Cu.gbr": J1})["drill/copper"], vg.FAIL, "come out on F_Cu")
    says("...and a part's pad needs its ring",
         run({**four, "b-B_Cu.gbr": VIA})["drill/copper"], vg.FAIL, "2 of 3", "come out on B_Cu")

    # Holes off the middle of their pads by design: the two rows of a module, each
    # drawn out to its side.
    big = ("%TA.AperFunction,ComponentPad*%\n%ADD41O,2.600000X1.600000*%\n%TD*%\n")
    rows = [(x, 5 + 2.5 * n, way) for x, way in ((10, -0.5), (30, 0.5)) for n in range(6)]

    def module(way: dict[float, float], shift: float = 0.0) -> dict[str, str]:
        pads = big + "".join(pad("U5", str(n), f"P{n}", x + way[w], y, 41) for n, (x, y, w) in enumerate(rows, 1))
        bits = "T2\n" + "".join(f"X{x + shift:.2f}Y{y:.2f}\n" for x, y, _w in rows)
        return {"b-F_Cu.gbr": pads, "b-B_Cu.gbr": pads, "b-PTH.drl": DRILL[:DRILL.index("T1\nX")] + bits + "M30\n"}
    out, same = {-0.5: -0.5, 0.5: 0.5}, {-0.5: 0.5, 0.5: 0.5}
    says("holes off the middle of their pads, each row its own way, are meant",
         run(module(out), rows=None)["drill/copper"], vg.PASS, "12 off its middle")
    says("...all of them the same way are of another drawing", run(module(same), rows=None)["drill/copper"], vg.FAIL,
         "all 12 holes are off the middle of their pads by the same (+0.50, +0.00) mm")
    where = "".join(place(f"P{n}", "U5", str(n), x, y, 1.0) for n, (x, y, _w) in enumerate(rows, 1))
    says("...unless the netlist has them in that place too",
         run({**module(same), "b.d356": "P  UNITS CUST 0\n" + where + "999\n"}, rows=None)["drill/copper"], vg.PASS)
    long = "%TA.AperFunction,ComponentPad*%\n%ADD42O,5.000000X1.600000*%\n%TD*%\n"
    got = {x: run({"b-F_Cu.gbr": long + pad("D1", "1", "A", x + 1.1, 20, 42),
                   "b-B_Cu.gbr": long + pad("D1", "1", "A", x + 1.1, 20, 42),
                   "b-PTH.drl": DRILL[:DRILL.index("T1\nX")] + f"T2\nX{x}Y20.0\nM30\n"}, rows=None)["drill/copper"][0]
           for x in (20.8, 20.9, 21.0)}
    check("a hole 1.1 mm from the middle of a long pad is in it, wherever that is on the board",
          set(got.values()) == {vg.PASS}, got)

    # Some tools draw their pads as short strokes and flash none of them.
    drawn = on("GND", line((60, 22.6), (60, 23.4), ap=11))
    says("a hole under a pad that is drawn, not flashed, is in copper",
         run({"b-F_Cu.gbr": TOP.replace(pad("J1", "2", "GND", 60, 23, 21), drawn),
              "b-B_Cu.gbr": BOTTOM.replace(pad("J1", "2", "GND", 60, 23, 21), drawn)}, rows=None)
         ["drill/copper"], vg.PASS)


# ---- the package -----------------------------------------------------------

def package_tests() -> None:
    r = run()
    check("nothing in the small board is read in part", "package/reading" not in r, r.get("package/reading"))
    job = {"GeneralSpecs": {"LayerNumber": 2}, "FilesAttributes": [{"Path": n} for n in FILES if
                                                                  n.endswith(".gbr")]}
    check("a job file that lists what is there says nothing", "package/files" not in run(
        {"b-job.gbrjob": json.dumps(job)}))
    says("a file that the job file lists and that is gone fails",
         run({"b-job.gbrjob": json.dumps(job), "b-B_Mask.gbr": None})["package/files"], vg.FAIL,
         "b-B_Mask.gbr")
    says("a file that says inside that it is another layer fails",
         run({"b-B_Cu.gbr": "%TF.FileFunction,Copper,L1,Top*%\n" + BOTTOM})["package/reading"], vg.FAIL,
         "b-B_Cu.gbr", "F_Cu")
    says("a pad whose aperture is never defined is not passed over",
         run({"b-F_Cu.gbr": TOP + flash(5, 5, 77)})["package/reading"], vg.FAIL, "D77")
    says("a drill file with nothing in it that is a drill command fails",
         run({"b-NPTH.drl": "see the other file\n"})["package/reading"], vg.FAIL, "b-NPTH.drl")

    # The names other tools give their files.
    eagle = {"copper_top.gbr": TOP, "copper_bottom.gbr": BOTTOM, "profile.gbr": EDGE, "drills.xln": DRILL}
    says("Eagle's file names are known", run(eagle, only=())["package/copper"], vg.PASS, "F_Cu, B_Cu")
    four = {"copper_top_l1.gbr": TOP, "copper_inner_l2.gbr": "", "copper_inner_l3.gbr": "",
            "copper_bottom_l4.gbr": BOTTOM}
    says("...with inner layers too", run(four, only=())["package/copper"], vg.PASS,
         "F_Cu, In1_Cu, In2_Cu, B_Cu")
    protel = {"b.gtl": TOP, "b.gbl": BOTTOM, "b.gko": EDGE, "b.gm1": line((5, 5), (6, 6)), "b.txt": DRILL}
    r = run(protel, only=())
    says("a .gko outline beside a .gm1 drawing is the outline", r["package/outline"], vg.PASS, "80.0 x 50.0")
    says("a drill file called .txt is one by its first line", r["package/drill"], vg.PASS, "3 holes")
    r = run({**protel, "b.gko": None, "b.gm1": EDGE}, only=())
    says("...and .gm1 is the outline when there is no other", r["package/outline"], vg.PASS)
    says("files with names that say nothing are listed",
         run({"top.pho": TOP, "bot.pho": BOTTOM}, only=())["package/copper"], vg.FAIL, "top.pho")
    holes = "%TF.FileFunction,Plated,1,2,PTH,Drill*%\n%ADD30C,0.300000*%\n%ADD31C,1.000000*%\n" \
            + flash(46, 40, 30) + flash(60, 20, 31) + flash(60, 23, 31)
    says("a drill file written as a gerber is one",
         run({"b-PTH.drl": None, "b-PTH-drl.gbr": holes})["copper/nets"], vg.PASS, "3 plated holes")
    says("...called .drl too", run({"b-PTH.drl": HEAD + holes + "M02*\n"})["copper/nets"], vg.PASS, "3 plated holes")

    # Inner planes as Protel plots them: what is drawn is where there is none.
    negative = {**{k: v for k, v in protel.items() if k != "b.gm1"}, "b.GP1": flash(60, 20, 21), "b.GP2": ""}
    r = run(negative, {"build": {"layers": 4}, "layers": {"planes": ["In1.Cu"]}}, only=())
    says("a plane drawn as a negative is a copper layer", r["package/copper"], vg.PASS, "4 layers", "b.GP1, b.GP2")
    says("...which is not looked at, and that is said", r["package/planes"], vg.SKIP, "b.GP1, b.GP2")
    says("...so no net is followed through it", r["copper/nets"], vg.SKIP, "b.GP1", "not copper")
    check("...and none of it fails", not [k for k, v in r.items() if v[0] == vg.FAIL and k != "mask/F_Mask"
                                          and k != "mask/B_Mask"], r)
    r = run({**{f"b-In{n}_Cu.gbr": "%TF.FilePolarity,Negative*%\n" + J1 for n in (1, 2)},
             "b-PTH.drl": DRILL.replace("Plated,1,2,PTH", "Plated,1,4,PTH")})
    says("...one that says so itself too", r["package/copper"], vg.PASS, "4 layers", "b-In1_Cu.gbr")
    says("...with the holes through all four in their pads", r["drill/copper"], vg.PASS, "3 plated holes")


def outline_tests() -> None:
    def outline(*pts, more: str = "") -> dict[str, tuple[str, str]]:
        return run({"b-Edge_Cuts.gbr": line(*pts) + more})

    says("an outline that closes passes", run()["package/outline"], vg.PASS, "80.0 x 50.0")
    says("an outline with a side missing fails, and says where it is open",
         outline((80, 50), (0, 50), (0, 0), (80, 0))["package/outline"], vg.FAIL, "2 loose end",
         "(80.00, 50.00)")
    says("two ends within half the pen's width are closed as drawn",
         outline((0, 0), (80, 0), (80, 50), (0, 50), (0, 0.12))["package/outline"], vg.PASS)
    says("...further apart they are not",
         outline((0, 0), (80, 0), (80, 50), (0, 50), (0, 0.2))["package/outline"], vg.FAIL)
    says("a line that ends in the middle of a side leaves an end loose",
         outline((0, 0), (80, 0), (80, 50), (0, 50), (0, 0), more=line((40, 0), (40, 20)))
         ["package/outline"], vg.FAIL)

    # A V-cut is asked for by a line across the board in the outline layer.
    def across(*lines: str, rim: str = EDGE, **frame) -> dict[str, tuple[str, str]]:
        return run({"b-Edge_Cuts.gbr": rim + "".join(lines)}, {"frame": {"outline_bbox": [0, 0, 80, 50], **frame}})
    up, over = line((50, 0), (50, 50)), line((-5, 35), (85, 35))
    says("a line from side to side is asked about, with the way out", across(up)["package/outline"], vg.FAIL,
         "(50.00, 0.00) to (50.00, 50.00)", "v_cuts = 1")
    r = across(up, over, v_cuts=2)
    says("...and is a V-cut where board.toml has it", r["package/outline"], vg.PASS, "80.0 x 50.0 mm", "2 V-cut")
    says("...one that goes past the edge moves nothing", r["frame/origin"], vg.PASS)
    says("...and the board is on both sides of it", r["copper/nets"], vg.PASS)
    says("...one that was lost fails", across(up, v_cuts=2)["package/outline"], vg.FAIL, "v_cuts is 2")
    halves = line((50, 0), (0, 0), (0, 50), (50, 50), (50, 0)) + line((50, 0), (80, 0), (80, 50), (50, 50))
    says("two boards that share a side are cut along it", across(rim=halves, v_cuts=1)["package/outline"], vg.PASS,
         "80.0 x 50.0 mm", "1 V-cut")
    three = "".join(line((a, 0), (b, 0), (b, 50), (a, 50), (a, 0)) for a, b in ((0, 20), (20, 50), (50, 80)))
    says("...and three along both", across(rim=three, v_cuts=2)["package/outline"], vg.PASS, "80.0 x 50.0 mm",
         "2 V-cut")
    says("a line inside the board is no V-cut, and no slot", across(line((20, 30), (40, 30)))["package/outline"],
         vg.FAIL, "not closed")
    says("four sides that do not meet are no board and four V-cuts",
         across(rim="".join(line(*p) for p in (((0.3, 0), (79.7, 0)), ((80, 0.3), (80, 49.7)), ((79.7, 50), (0.3, 50)),
                                               ((0, 49.7), (0, 0.3)))))["package/outline"], vg.FAIL, "not closed")

    r = run({"b-Edge_Cuts.gbr": EDGE + EDGE, "b-F_Silkscreen.gbr": line((10, 30), (20, 30), ap=12)})
    says("an outline drawn twice is one outline", r["package/outline"], vg.PASS, "80.0 x 50.0 mm")
    says("...with the board inside it", r["silk/F_Silkscreen"], vg.PASS)

    ell = ((0, 0), (80, 0), (80, 15), (30, 15), (30, 50), (0, 50), (0, 0))
    says("silk in the notch of an L-shaped board is off the board",
         run({"b-Edge_Cuts.gbr": line(*ell), "b-F_Silkscreen.gbr": line((50, 30), (60, 30), ap=12)})
         ["silk/F_Silkscreen"], vg.FAIL, "(50.00,30.00)")
    says("...and silk beside it is on it",
         run({"b-Edge_Cuts.gbr": line(*ell), "b-F_Silkscreen.gbr": line((10, 30), (20, 30), ap=12)})
         ["silk/F_Silkscreen"], vg.PASS)
    slot = line((20, 30), (40, 30), (40, 32), (20, 32), (20, 30))
    says("silk over a slot in the board is off it",
         run({"b-Edge_Cuts.gbr": EDGE + slot, "b-F_Silkscreen.gbr": line((30, 31), (50, 31), ap=12)})
         ["silk/F_Silkscreen"], vg.FAIL, "1 points")

    def frame(outline: str, **more) -> dict[str, tuple[str, str]]:
        return run({"b-Edge_Cuts.gbr": outline}, {"frame": {"outline_bbox": [0, 0, 80, 50], **more}})

    r = frame(EDGE + slot)
    says("the cut-outs of a board are said", r["package/outline"], vg.PASS,
         "1 cut-out: 20.0 x 2.0 mm at (30.0, 31.0)")
    says("...and one that board.toml does not count fails", r["frame/cutouts"], vg.FAIL,
         "20.0 x 2.0 mm at (30.0, 31.0)", "cutouts = 0")
    r = frame(EDGE + slot, cutouts=1)
    check("...one that it does count passes", "frame/cutouts" not in r and r["frame/origin"][0] == vg.PASS, r)
    says("...and one that was lost fails", frame(EDGE, cutouts=1)["frame/cutouts"], vg.FAIL, "no cut-out",
         "cutouts = 1")
    says("...without the outline's box in board.toml too", run(cfg={"frame": {"cutouts": 1}})["frame/cutouts"],
         vg.FAIL, "cutouts = 1")
    check("...which says nothing of cut-outs when it does not name them", "frame/cutouts" not in
          run({"b-Edge_Cuts.gbr": EDGE + slot}, {"frame": {}}))
    r = frame(line(*ell) + line((50, 30), (80, 30), (80, 50), (50, 50), (50, 30)))
    check("a second board in the notch of the first is no cut-out", "frame/cutouts" not in r
          and "cut-out" not in r["package/outline"][1], r)
    r = frame(EDGE + slot + line((25, 30.5), (30, 30.5), (30, 31.5), (25, 31.5), (25, 30.5)))
    says("an island in a cut-out is board again", r["frame/cutouts"], vg.FAIL, "1 cut-out:")

    holes = DRILL.replace("T2C1.000\n", "T2C1.000\nT3C3.200\n").replace(
        "M30", "T3\nX4.0Y4.0\nX76.0Y4.0\nX4.0Y46.0\nX76.0Y44.0\nM30")
    want = {"count": 4, "diameter_mm": 3.2, "positions": [[4, 4], [76, 4], [4, 46], [76, 46]]}
    says("a mounting hole 2 mm from where board.toml has it fails",
         run({"b-PTH.drl": holes}, {"mounting_holes": want})["drill/mounting-holes"], vg.FAIL,
         "(76.00, 46.00)", "(76.00, 44.00)")
    says("...and in its place it passes",
         run({"b-PTH.drl": holes.replace("Y44", "Y46")}, {"mounting_holes": want})["drill/mounting-holes"],
         vg.PASS, "in its place")


def export_tests() -> None:
    def stamped(root: Path, pkg: vg.FabPackage) -> None:
        pkg.board = root.parent / "b.kicad_pcb"
        pkg.board.write_text("(kicad_pcb)")
        files = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in sorted(root.rglob("*")) if p.is_file()}
        with zipfile.ZipFile(root / "b_gerbers.zip", "w") as zf:
            for name in files:
                zf.write(root / name, name)
        (root / "source.json").write_text(json.dumps(
            {"board": "b.kicad_pcb", "sha256": hashlib.sha256(pkg.board.read_bytes()).hexdigest(),
             "files": files}))

    def then(change):
        def also(root: Path, pkg: vg.FabPackage) -> None:
            stamped(root, pkg)
            change(root)
            again = vg.load_package(root)
            pkg.files, pkg.copper = again.files, again.copper
        return run(also=also)

    r = run(also=stamped)
    says("an export nobody touched passes", r["package/source"], vg.PASS, "7 files")
    says("...and so does its zip", r["package/zip"], vg.PASS, "7 files")
    r = then(lambda root: (root / "b-F_Cu.gbr").write_text(HEAD + TOP + flash(5, 5) + "M02*\n"))
    says("a gerber changed after the export fails", r["package/source"], vg.FAIL, "b-F_Cu.gbr was changed")
    says("...and is not the one in the zip", r["package/zip"], vg.FAIL, "b-F_Cu.gbr is another version")
    r = then(lambda root: (root / "b-B_Mask.gbr").unlink())
    says("a gerber that is gone fails", r["package/source"], vg.FAIL, "b-B_Mask.gbr is gone")
    says("...and the zip still has it", r["package/zip"], vg.FAIL, "b-B_Mask.gbr is not in the folder")
    r = then(lambda root: (root / "b-F_Paste.gbr").rename(root / "b-B_Paste.gbr"))
    says("a file the export did not write fails", r["package/source"], vg.FAIL, "b-B_Paste.gbr was not in it")
    r = then(lambda root: (root / "old_gerbers.zip").write_bytes((root / "b_gerbers.zip").read_bytes()))
    says("two zips of gerbers fail: one is of another export", r["package/zip"], vg.FAIL, "2 zips")
    r = then(lambda root: (root / "b_gerbers.zip").unlink())
    says("no zip beside an export that makes one fails", r["package/zip"], vg.FAIL, "no zip")
    r = then(lambda root: (root / "b_gerbers.zip").write_text("not a zip"))
    says("a zip that does not open fails", r["package/zip"], vg.FAIL, "cannot be opened")
    says("without a board named, no zip is needed", run()["package/zip"], vg.SKIP)
    r = then(lambda root: (root / "preview.gif").write_text("GIF89a"))
    says("a picture in the folder is no gerber", r["package/zip"], vg.PASS)
    r = then(lambda root: (root / "b.glb").write_bytes(b"glTF\x02\x00\x00\x00JSON{}"))
    says("...nor is KiCad's 3D model", r["package/zip"], vg.PASS)

    def zipped(*entries: tuple[str, str], **files) -> tuple[str, str]:
        """The small board, some of its files under other names, beside a zip
        of just that and `entries`."""
        def also(root: Path, _pkg: vg.FabPackage) -> None:
            with zipfile.ZipFile(root / "z.zip", "w") as zf:
                for name, body in entries:
                    zf.writestr(name, body)
                for p in sorted(root.iterdir()):
                    if p.suffix != ".zip":
                        zf.write(p, p.name)
        return run(files or None, also=also)["package/zip"]

    other = HEAD + TOP + flash(5, 5) + "M02*\n"
    for ext in ("TXT", "tap", "nc", "cnc", "drill"):
        says(f"a drill file called .{ext} is in the zip as it is in the folder",
             zipped(**{"b-PTH.drl": None, f"b.{ext}": DRILL}), vg.PASS, "7 files")
    says("a second gerber of one name in the zip fails, whichever comes first",
         zipped(("old/b-F_Cu.gbr", other)), vg.FAIL, "b-F_Cu.gbr is in it 2 times")
    says("...from a tool that writes its folders with \\ too",
         zipped(("old\\b-F_Cu.gbr", other)), vg.FAIL, "b-F_Cu.gbr is in it 2 times")
    says("a drill file more in the zip fails, whatever it is called",
         zipped(("stale.txt", DRILL)), vg.FAIL, "its stale.txt is not in the folder")
    says("...a note is not one", zipped(("readme.txt", "white, please"), ("photo.jpg", "\0")), vg.PASS)
    says("...nor what a Mac adds to a zip", zipped(("__MACOSX/._b-F_Cu.gbr", "\0\5\26\7")), vg.PASS)


# ---- planes and pours --------------------------------------------------------

def pour_tests() -> None:
    planes = {"layers": {"planes": ["In1_Cu"]}}
    says("a plane layer with no plane on it fails",
         run({"b-In1_Cu.gbr": J1 + VIA}, planes)["planes/In1_Cu"], vg.FAIL, "0 %")
    says("...and with one it passes",
         run({"b-In1_Cu.gbr": J1 + VIA + on("GND", fill(1, 1, 79, 49))}, planes)["planes/In1_Cu"], vg.PASS)

    def pours(*z: dict, frame=(0, 0, 80, 50), **files) -> tuple[str, str]:
        return run({f"b-{k}.gbr": v for k, v in files.items()},
                   {"frame": {"outline_bbox": list(frame)}, "zones": {"pour": list(z)}})["pours"]

    gnd = {"net": "GND", "layer": "B.Cu", "bbox": [30, 22, 62, 45]}
    says("a pour that is there passes", pours(gnd), vg.PASS, "1 declared")
    says("a pour that was not filled fails", pours(gnd, B_Cu=J1 + VIA), vg.FAIL, "GND on B_Cu",
         "nothing is poured")
    says("another net's pour in its place fails",
         pours(gnd, B_Cu=J1 + VIA + on("VCC", fill(30, 22, 62, 45))), vg.FAIL, "pours of VCC")
    says("one of two pours missing fails, and is named",
         pours(gnd, {"net": "VCC", "layer": "F_Cu", "polygon": [[5, 30], [15, 30], [15, 45], [5, 45]]}),
         vg.FAIL, "1 of 2", "VCC on F_Cu")
    lost = J1 + VIA + fill(30, 22, 62, 45)
    says("a pour that lost its net fails", pours(gnd, B_Cu=lost), vg.FAIL, "0 %", "pours of no net")
    nameless = {f"b-{k}.gbr": "".join(ln for ln in FILES[f"b-{k}.gbr"].splitlines(keepends=True)
                                      if not ln.startswith("%TO.")) for k in ("F_Cu", "B_Cu")}
    says("...but where the files name no net at all, it is copper that counts",
         run(nameless, {"frame": {"outline_bbox": [0, 0, 80, 50]}, "zones": {"pour": [gnd]}})["pours"],
         vg.PASS)
    over = {"net": "VCC", "layer": "B_Cu", "bbox": [30, 22, 50, 45], "priority": 1}
    half = J1 + VIA + on("VCC", fill(30, 22, 50, 45))
    says("where a pour gives way to another it is not missed",
         pours(gnd, over, B_Cu=half + on("GND", fill(50.3, 22, 62, 45))), vg.PASS)
    says("...where it does not, it is", pours(gnd, over, B_Cu=half), vg.FAIL, "GND on B_Cu", "0 %")
    says("one that gives way over all of its outline is nowhere, and fails",
         pours(gnd, {**over, "bbox": [30, 22, 62, 45]}, B_Cu=J1 + VIA + on("VCC", fill(30, 22, 62, 45))),
         vg.FAIL, "GND on B_Cu", "higher priority")
    says("so does one whose outline is not on the board",
         pours({**gnd, "bbox": [130, 22, 162, 45]}), vg.FAIL, "no part of its outline", "GND on B_Cu")
    strip = [[30, 22], [30.3, 22], [62, 44.7], [62, 45], [61.7, 45], [30, 22.3]]
    says("a narrow strip across its box is looked at along the strip",
         pours({"net": "GND", "layer": "B_Cu", "polygon": strip}), vg.PASS, "1 declared")
    says("where the board is not where the config has it, nothing is claimed",
         pours(gnd, frame=(100, 0, 180, 50)), vg.SKIP)


# ---- mask and stencil --------------------------------------------------------

def mask_tests() -> None:
    says("pads that are open in the mask pass, a covered via too", run()["mask/openings"], vg.PASS,
         "8 pads")
    r = run({"b-F_Mask.gbr": LANDS.replace(flash(43, 40), "") + LEADS})
    says("a pad under the mask fails, and is named", r["mask/openings"], vg.FAIL, "1 pads", "U1.2 on F_Cu")
    says("no mask file for a side with pads fails", run({"b-B_Mask.gbr": None})["mask/B_Mask"], vg.FAIL,
         "2 pads on B_Cu")
    says("a through pad needs its opening on both sides",
         run({"b-B_Mask.gbr": flash(60, 20, 21)})["mask/openings"], vg.FAIL, "J1.2 on B_Cu")
    says("an opening that is not over its pad does not open it",
         run({"b-F_Mask.gbr": LANDS.replace(c(43), c(44)) + LEADS})["mask/openings"], vg.FAIL, "U1.2")
    says("...one opening may cover a whole row",
         run({"b-F_Mask.gbr": flash(41.5, 40, 24) + flash(21.5, 20, 24) + LEADS})["mask/openings"], vg.PASS)
    says("...and may be a filled outline",
         run({"b-F_Mask.gbr": LANDS.replace(flash(43, 40), fill(42, 39, 44, 41)) + LEADS})["mask/openings"],
         vg.PASS)
    mark = flash(5, 45, 23)
    says("a fiducial under the mask fails", run({"b-F_Cu.gbr": TOP + mark})["mask/openings"], vg.FAIL,
         "fiducial at (5.00, 45.00)")
    # An exposed pad has thermal vias in it, and copper on the other side that
    # the mask covers. Its pin is open where the part is soldered.
    says("copper of a pin that is open elsewhere may be covered",
         run({"b-B_Cu.gbr": BOTTOM + pad("U1", "2", "GND", 43, 40)})["mask/openings"], vg.PASS)
    # Copper drawn larger than the part, to spread its heat, and opened where the
    # part is: 1.5 of its 4.4 mm.
    spreader = {"b-F_Cu.gbr": TOP + pad("U3", "9", "GND", 20, 40, 24)}
    slot = "%ADD30R,1.500000X1.400000*%\n" + flash(20, 40, 30)
    says("a spreader is open when all its paste falls in the opening",
         run({**spreader, "b-F_Mask.gbr": LANDS + LEADS + slot, "b-F_Paste.gbr": LANDS + slot})
         ["mask/openings"], vg.PASS, "9 pads")
    says("...paste that lands on the mask tells of an opening that is too small",
         run({**spreader, "b-F_Mask.gbr": LANDS + LEADS + slot, "b-F_Paste.gbr": LANDS + flash(20, 40, 24)})
         ["mask/openings"], vg.FAIL, "U3.9 on F_Cu (36 % open)", "goes in [[mask.accept]]")
    says("...and with no paste there is nothing to say that it was meant",
         run({**spreader, "b-F_Mask.gbr": LANDS + LEADS + slot})["mask/openings"], vg.FAIL, "U3.9 on F_Cu")
    sliver = slot.replace("1.500000X", "0.200000X")
    says("...a sliver is never enough",
         run({**spreader, "b-F_Mask.gbr": LANDS + LEADS + sliver, "b-F_Paste.gbr": LANDS + sliver})
         ["mask/openings"], vg.FAIL, "U3.9 on F_Cu")
    # A maker's window of 3.62 mm in a pad of 6.5 mm: 31 % of it.
    square = "%ADD30R,3.620000X3.620000*%\n" + flash(20, 40, 30)
    says("...a third of the pad is, where its maker draws it so",
         run({"b-F_Cu.gbr": TOP + "%ADD31R,6.500000X6.500000*%\n" + pad("U3", "9", "GND", 20, 40, 31),
              "b-F_Mask.gbr": LANDS + LEADS + square, "b-F_Paste.gbr": LANDS + square})["mask/openings"], vg.PASS)
    half = "%ADD30R,2.150000X1.400000*%\n" + flash(20, 40, 30)
    says("a pad that is half open can be soldered, whatever the stencil does",
         run({**spreader, "b-F_Mask.gbr": LANDS + LEADS + half, "b-F_Paste.gbr": LANDS + flash(20, 40, 24)})
         ["mask/openings"], vg.PASS)
    # Pads that stand at 45 degrees, and an opening of their size that stands the other way.
    slant = ROT_RECT + "%ADD30RotRect,2.000000X0.400000X45.000000*%\n%ADD31RotRect,2.100000X0.500000X{}*%\n"
    for turn, status in ((45.0, vg.PASS), (-45.0, vg.FAIL)):
        body = slant.format(f"{turn:.6f}")
        says(f"a slanted pad with an opening at {turn:+.0f} degrees {'is open' if status == vg.PASS else 'is not'}",
             run({"b-F_Cu.gbr": body + TOP + pad("U3", "9", "GND", 20, 40, 30),
                  "b-F_Mask.gbr": body + LANDS + LEADS + flash(20, 40, 31)})["mask/openings"], status)
    # A shell held by four tabs, all of one number.
    tabs = {"b-F_Cu.gbr": TOP + "".join(pad("J2", "SH", "GND", x, y) for x, y in ((10, 30), (16, 30), (10, 36), (16, 36)))}
    says("tabs of one number that are covered while another is open are named",
         run({**tabs, "b-F_Mask.gbr": LANDS + LEADS + flash(10, 30)})["mask/openings"], vg.PASS,
         "covered: J2.SH on F_Cu, 3 of its 4 pads")
    row = "".join(pad("J2", "SH", "GND", x, 30) for x in (10, 10.9))
    check("...not one that is a piece of the open one", "covered" not in run(
        {"b-F_Cu.gbr": TOP + row, "b-F_Mask.gbr": LANDS + LEADS + flash(10, 30)})["mask/openings"][1])
    says("a mask drawn from another origin fails, though every pad is half open",
         run({"b-F_Mask.gbr": beside(LANDS + LEADS, 0.5, 0)})["mask/F_Mask"], vg.FAIL,
         "(+0.50, +0.00) mm beside 6 of 6 pads of F_Cu", "another origin")
    says("...so does one that is far off", run({"b-F_Mask.gbr": beside(LANDS + LEADS, -30, 12.5)})["mask/F_Mask"],
         vg.FAIL, "(-30.00, +12.50) mm beside")
    says("...one that is moved by less than a hole may be passes",
         run({"b-F_Mask.gbr": beside(LANDS + LEADS, 0.03, 0)})["mask/openings"], vg.PASS)
    says("a mask that is wiped again is not taken for open",
         run({"b-F_Mask.gbr": LANDS + LEADS + "%LPC*%\n" + fill(0, 0, 80, 50)})["mask/openings"], vg.SKIP,
         "F_Mask", "clear polarity")
    # A tool that writes what a pad is for, and not whose it is.
    nameless = {name: re.sub(r"%TO\.[PC],[^%]*%\n", "", FILES[name]) for name in ("b-F_Cu.gbr", "b-B_Cu.gbr")}
    r = run({**nameless, "b-F_Mask.gbr": None, "b-B_Mask.gbr": None}, rows=None)
    check("pads without names need a mask as well",
          r["mask/F_Mask"][0] == r["mask/B_Mask"][0] == vg.FAIL and "6 pads on F_Cu" in r["mask/F_Mask"][1], r)
    says("...and with one it is said that they were not looked at one by one", run(nameless, rows=None)["mask/pads"],
         vg.SKIP, "not of which part")
    shut = {"b-F_Mask.gbr": LANDS.replace(flash(43, 40), "") + LEADS}
    ok = {"ref": "U1", "pad": "2", "reason": "a test point that is probed through the mask"}
    says("[[mask.accept]] with the pad and a reason lets it pass",
         run(shut, {"mask": {"accept": [ok]}})["mask/openings"], vg.PASS, "accepted: U1")
    says("...for another pad it does not",
         run(shut, {"mask": {"accept": [{**ok, "pad": "1"}]}})["mask/openings"], vg.FAIL, "U1.2")
    says("...and with nothing covered it is stale",
         run({}, {"mask": {"accept": [ok]}})["mask/openings"], vg.FAIL, "stale")


def paste_tests() -> None:
    cpl = "Designator,Mid X,Mid Y,Layer,Rotation\nR1,21.5,20,Top,0\nU1,41.5,40,Top,0\n"
    parts = {"jlcpcb/b_CPL.csv": cpl}
    says("bare boards need no stencil", run({"b-F_Paste.gbr": None})["paste/openings"], vg.SKIP, "bare boards")
    r = run()
    says("a stencil that is there is looked at all the same", r["paste/openings"], vg.PASS, "4 openings")
    says("...without a word on which parts need paste", r["paste/parts"], vg.SKIP)
    # Every export of KiCad has its own list of the parts, for bare boards too.
    pos = {"b-pos.csv": "Ref,Val,Package,PosX,PosY,Rot,Side\n" + "".join(
        f'"{ref}","x","y",{x},{y},0.0,top\n' for ref, x, y in (("R1", 21.5, 20), ("U1", 41.5, 40)))}
    says("KiCad's own list of parts asks for no stencil", run({**pos, "b-F_Paste.gbr": None})["paste/openings"],
         vg.SKIP, "the 2 parts of b-pos.csv")
    says("...and a part that gets no paste is a note there",
         run({**pos, "b-F_Paste.gbr": LANDS.split(flash(40, 40))[0]})["paste/openings"], vg.PASS, "U1.1/2")
    says("paste for every placed part passes", run(parts)["paste/openings"], vg.PASS, "2 placed parts")
    says("a part with none of its pads in the stencil fails",
         run({**parts, "b-F_Paste.gbr": LANDS.split(flash(40, 40))[0]})["paste/openings"], vg.FAIL,
         "U1 on F_Cu gets no paste")
    says("no stencil file fails", run({**parts, "b-F_Paste.gbr": None})["paste/openings"], vg.FAIL,
         "no F_Paste", "2 parts")
    # A paste margin of -35 % for the whole board leaves 9 % of each pad.
    less = LANDS.replace("D22*", "D30*")
    for share, sizes in ((9, "0.300000X0.420000"), (0, "0.100000X0.100000")):
        says(f"a stencil with openings of {share} % of the pads fails", run(
            {**parts, "b-F_Paste.gbr": f"%ADD30R,{sizes}*%\n" + less})["paste/openings"], vg.FAIL,
            "R1 on F_Cu gets", "of its best pad" if share else "no paste at all")
    says("...with a third of each pad it does not",
         run({**parts, "b-F_Paste.gbr": "%ADD30R,0.600000X0.800000*%\n" + less})["paste/openings"], vg.PASS)
    dry = {**parts, "b-F_Paste.gbr": LANDS.split(flash(40, 40))[0]}
    ok = {"ref": "U1", "reason": "soldered by hand after the others"}
    says("[[paste.accept]] with the part and a reason lets one go without",
         run(dry, {"paste": {"accept": [ok]}})["paste/openings"], vg.PASS)
    says("...without a reason it does not", run(dry, {"paste": {"accept": [{"ref": "U1"}]}})["paste/openings"],
         vg.FAIL, "reason")
    says("...and is stale when the part has paste", run(parts, {"paste": {"accept": [ok]}})["paste/openings"],
         vg.FAIL, "stale")
    says("a stencil drawn from another origin fails", run({**parts, "b-F_Paste.gbr": beside(LANDS, 0.9, 0)})
         ["paste/openings"], vg.FAIL, "F_Paste lie (+0.90, +0.00) mm beside 4 of 4 pads")
    says("a stencil that is wiped again is not taken for one",
         run({**parts, "b-F_Paste.gbr": LANDS + "%LPC*%\n" + fill(0, 0, 80, 50)})["paste/openings"], vg.SKIP,
         "clear polarity")
    says("one opening over pads of two nets fails",
         run({**parts, "b-F_Paste.gbr": flash(41.5, 40, 24) + flash(20, 20) + flash(23, 20)})
         ["paste/openings"], vg.FAIL, "U1.1 and U1.2")
    # So wide that a spread of points on it steps over the pads.
    for how, body in (("a filled outline", fill(5, 5, 75, 45)),
                      ("a flash", "%ADD30R,70.000000X40.000000*%\n" + flash(40, 25, 30))):
        says(f"...and one over the whole board, drawn as {how}", run({**parts, "b-F_Paste.gbr": body})
             ["paste/openings"], vg.FAIL, "one opening of the stencil covers J1.1 and J1.2 and R1.1")
    bare = {k: re.sub(r"%TO\.N,[^*]*\*%\n", "", v) for k, v in (("b-F_Cu.gbr", TOP), ("b-B_Cu.gbr", BOTTOM))}
    r = run({**bare, "b-F_Paste.gbr": flash(41.5, 40, 24)})
    says("gerbers whose pads name no net say so", r["paste/nets"], vg.SKIP, "names its net")
    check("...and claim nothing of the openings", r["paste/openings"][0] == vg.PASS
          and "two nets" not in r["paste/openings"][1], r["paste/openings"])
    # A net tie whose two pads lie on each other is one piece of copper, and
    # paste over both joins nothing that is apart.
    tie = {**parts, "b-F_Cu.gbr": TOP + pad("X1", "1", "SIG", 40, 43) + pad("X1", "2", "GND", 40.8, 43),
           "b-F_Paste.gbr": LANDS + flash(40.4, 43)}
    says("...unless they are one piece of copper already", run(tie)["paste/openings"], vg.PASS)
    fine = {**parts, "b-F_Cu.gbr": TOP + pad("U2", "1", "SIG", 50, 5) + pad("U2", "2", "GND", 51.5, 5)
            + pad("U2", "3", "GND", 53, 5) + pad("U2", "4", "N/C", 54.5, 5) + pad("U2", "5", "N/C", 56, 5)}
    wide = LANDS + "%ADD30R,1.500000X1.400000*%\n"
    says("two openings of different nets that run into each other fail",
         run({**fine, "b-F_Paste.gbr": wide + flash(50, 5, 30) + flash(51.5, 5, 30)})["paste/openings"],
         vg.FAIL, "U2.1 and U2.2 run into each other")
    says("...two of one net may",
         run({**fine, "b-F_Paste.gbr": wide + flash(51.5, 5, 30) + flash(53, 5, 30)})["paste/openings"],
         vg.PASS)
    says("...and so may two pins that go nowhere",
         run({**fine, "b-F_Paste.gbr": wide + flash(54.5, 5, 30) + flash(56, 5, 30)})["paste/openings"],
         vg.PASS)
    says("...with a tenth between them they pass",
         run({**fine, "b-F_Paste.gbr": wide.replace("1.500000X", "1.400000X") + flash(50, 5, 30)
              + flash(51.5, 5, 30)})["paste/openings"], vg.PASS)
    says("a through part gets none, and is not missed",
         run({"jlcpcb/b_CPL.csv": cpl + "J1,60,21.5,Top,0\n"})["paste/openings"], vg.PASS)
    says("a part placed on the bottom is looked for there",
         run({"jlcpcb/b_CPL.csv": cpl + "C1,60,40,Bottom,0\n",
              "b-B_Cu.gbr": BOTTOM + pad("C1", "1", "GND", 60, 40)})["paste/openings"], vg.FAIL,
         "no B_Paste")


# ---- reading a gerber --------------------------------------------------------

ROUND_RECT = """%AMRoundRect*
0 Rectangle with rounded corners*
0 $1 Rounding radius*
0 $2 $3 $4 $5 $6 $7 $8 $9 X,Y pos of 4 corners*
0 Add a 4 corners polygon primitive as box body*
4,1,4,$2,$3,$4,$5,$6,$7,$8,$9,$2,$3,0*
0 Add four circle primitives for the rounded corners*
1,1,$1+$1,$2,$3*
1,1,$1+$1,$4,$5*
1,1,$1+$1,$6,$7*
1,1,$1+$1,$8,$9*
0 Add four rect primitives between the rounded corners*
20,1,$1+$1,$2,$3,$4,$5,0*
20,1,$1+$1,$4,$5,$6,$7,0*
20,1,$1+$1,$6,$7,$8,$9,0*
20,1,$1+$1,$8,$9,$2,$3,0*%
"""
ROT_RECT = """%AMRotRect*
0 Rectangle, with rotation*
0 The origin of the aperture is its center*
0 $1 length*
0 $2 width*
0 $3 Rotation angle, in degrees counterclockwise*
0 Add horizontal line*
21,1,$1,$2,0,0,$3*%
"""
HORIZ_OVAL = """%AMHorizOval*
0 Thick line with rounded ends*
0 $1 width*
0 $2 $3 position (X,Y) of the first rounded end (center of the circle)*
0 $4 $5 position (X,Y) of the second rounded end (center of the circle)*
0 Add line between two ends*
20,1,$1,$2,$3,$4,$5,0*
0 Add two circle primitives to create the rounded ends*
1,1,$1,$2,$3*
1,1,$1,$4,$5*%
"""
MM = "%FSLAX46Y46*%\n%MOMM*%\n"


def shape_tests() -> None:
    def hits(layer: vg.GerberLayer, x: float, y: float) -> bool:
        return vg.point_to_flash_dist(x, y, layer.flashes[0]) <= 1e-9

    def one(defs: str, use: str) -> vg.GerberLayer:
        return draws(f"{MM}{defs}%ADD10{use}*%\nD10*\nX0Y0D03*\nM02*\n")

    rot = one(ROT_RECT, "RotRect,2.000000X0.400000X45.000000")
    check("a pad turned by 45 degrees has its real extent",
          all(abs(v - 0.8485) < 1e-3 for v in rot.flashes[0].aperture.reach), rot.flashes[0].aperture.reach)
    check("...copper along it", hits(rot, 0.6, 0.6) and hits(rot, -0.6, -0.6))
    check("...and none in the corners of its box", not hits(rot, 0.6, -0.6) and not hits(rot, -0.6, 0.6))
    f = rot.flashes[0]
    check("a rectangle that only the corner of that box reaches is clear",
          vg.flash_hits_rect(f, {"x1": 0.5, "y1": 0.4, "x2": 2.0, "y2": 2.0})
          and not vg.flash_hits_rect(f, {"x1": 0.5, "y1": -0.85, "x2": 0.85, "y2": -0.5}))
    oval = one(HORIZ_OVAL, "HorizOval,0.400000X-0.500000X-0.500000X0.500000X0.500000X0")
    check("a turned oval is a stroke with round ends",
          hits(oval, 0.6, 0.6) and not hits(oval, 0.68, 0.68) and not hits(oval, 0.5, -0.5))
    rr = one(ROUND_RECT, "RoundRect,0.200000X-0.300000X-0.500000X0.300000X-0.500000X0.300000X0.500000"
                         "X-0.300000X0.500000X0")
    check("a rounded pad is a box of its corners grown by the radius",
          hits(rr, 0.49, 0.0) and hits(rr, 0.0, 0.69) and hits(rr, 0.44, 0.64) and not hits(rr, 0.48, 0.68))
    free = one("%AMFreePoly0*\n4,1,6,0.5,-0.5,-0.5,-0.5,-0.5,0.5,0.0,0.5,0.0,0.0,0.5,0.0,0.5,-0.5,$1*%\n",
               "FreePoly0,90.000000")
    check("a pad of any outline is its outline, turned as it is placed",
          hits(free, 0.25, 0.25) and hits(free, 0.25, -0.25) and not hits(free, -0.25, 0.25))
    ring = one("", "C,2.0")
    check("a plain circle", hits(ring, 0.99, 0) and not hits(ring, 0.8, 0.8))
    slot = one("", "O,2.0X1.0")
    check("a plain oval", hits(slot, 0.99, 0) and not hits(slot, 0.95, 0.45) and hits(slot, 0.4, 0.49))
    octagon = one("%AMOC8*5,1,8,0,0,1.08239X$1,22.5*%\n", "OC8,1.000000")
    check("a macro may calculate", abs(octagon.flashes[0].aperture.reach[0] - 0.5) < 1e-3,
          octagon.flashes[0].aperture.reach)
    const = one("%AMV*$3=$1/2*1,1,$3,$2-0.5,0*%\n", "V,1.000000X2.000000")
    check("...and name what it calculated", hits(const, 1.5, 0.0) and not hits(const, 1.2, 0.0))
    evil = one("%AMX*1,1,__import__('os').getpid(),0,0*%\n", "X,1.0")
    check("...but it runs nothing", any("D10" in p for p in evil.problems), evil.problems)
    heat = one("%AMT*7,0,0,2.0,1.6,0.3,0*%\n", "T")
    check("a thermal is a ring with gaps",
          hits(heat, 0.9 * math.cos(math.pi / 4), 0.9 * math.sin(math.pi / 4)) and not hits(heat, 0.9, 0.0)
          and not hits(heat, 0.0, 0.0), heat.problems)
    eaten = one("%AMR*1,1,2.0,0,0*1,0,1.0,0,0*%\n", "R1")
    check("an aperture nobody defined is a problem", any("D10" in p for p in eaten.problems))


def reader_tests() -> None:
    def first(text: str) -> tuple[float, float]:
        got = draws(text)
        return (round(got.flashes[0].x, 4), round(got.flashes[0].y, 4)) if got.flashes else (0.0, 0.0)

    want = (12.5, 3.0)
    ap = "%ADD10C,1.0*%\n"
    check("millimetres, leading zeros left out", first(MM + ap + "D10*\nX12500000Y3000000D03*\n") == want)
    check("trailing zeros left out", first("%FSTAX33Y33*%\n%MOMM*%\n" + ap + "D10*\nX0125Y003D03*\n") == want)
    inch = first("%FSLAX24Y24*%\n%MOIN*%\n%ADD10C,0.04*%\nD10*\nX10000Y5000D03*\n")
    check("inches", inch == (25.4, 12.7), inch)
    check("steps from the last point", first(MM.replace("LA", "LI") + ap
                                             + "D10*\nX10000000Y1000000D02*\nX2500000Y2000000D03*\n") == want)
    older = draws(MM + ap + "G54D10*\nX12500000Y3000000D03*\n")
    check("the older way to pick an aperture (G54D10)", len(older.flashes) == 1 and not older.problems,
          older.problems)
    many = draws(MM + ap + "D10*\nX1000000Y0D03*\nX2000000*\nX3000000*\n")
    check("a point with no D code does what the last one did", len(many.flashes) == 3, len(many.flashes))
    run_on = draws(MM + ap + "D10*\nX0Y0D02*\nX5000000D01*\nY5000000*\nX0*\n")
    check("...a track too", len(run_on.draws) == 3 and run_on.draws[-1].x2 == 0.0, run_on.draws)

    arc = draws(MM + ap + "G75*\nD10*\nX0Y0D02*\nG02X10000000Y0I5000000J0D01*\nG01*\n").draws
    top = max(d.y2 for d in arc)
    check("a half circle, clockwise, goes over the top", abs(top - 5.0) < 0.01, top)
    old = draws(MM + ap + "G74*\nD10*\nX5000000Y0D02*\nG03X0Y5000000I5000000J0D01*\nG01*\n").draws
    check("a quarter circle with unsigned offsets (G74) turns about its centre",
          all(abs(math.hypot(d.x2, d.y2) - 5.0) < 0.01 for d in old), old[:2])
    whole = draws(MM + ap + "G75*\nD10*\nX5000000Y0D02*\nG03X5000000Y0I-5000000J0D01*\n").draws
    check("an arc that ends where it starts is a circle", abs(min(d.x2 for d in whole) + 5.0) < 0.01)

    rep = draws(MM + ap + "%SRX3Y2I10.0J20.0*%\nD10*\nX1000000Y1000000D03*\n%SR*%\nX90000000Y0D03*\n")
    places = {(round(f.x), round(f.y)) for f in rep.flashes}
    check("step and repeat draws it six times", len(rep.flashes) == 7 and (21, 21) in places, places)

    named = draws(MM + "%TA.AperFunction,SMDPad,CuDef*%\n%ADD10C,1.0*%\n%TD*%\n"
                  "%TO.P,U1,17,EP*%\n%TO.N,/a\\u002Cb*%\nD10*\nX0Y0D03*\n%TD*%\nX0Y0D03*\n")
    a, b = named.flashes
    check("part, pin and net of a pad are read, and end with %TD*%",
          (a.component, a.pin, a.net) == ("U1", "17", "/a,b") and (b.pin, b.net) == (None, None), a)
    same = draws(MM + "G04 #@! TA.AperFunction,SMDPad,CuDef*\n%ADD10C,1.0*%\nG04 #@! TD*\n"
                 "G04 #@! TO.P,U1,17,EP*\nG04 #@! TO.N,GND*\nD10*\nX0Y0D03*\n").flashes[0]
    check("...written as comments too", (same.component, same.pin, same.net) == ("U1", "17", "GND")
          and same.aperture.function == "SMDPad,CuDef", same)

    for what, text in {"an aperture block": "%AB D11*%\n", "a mirrored image": "%MIA1B0*%\n",
                       "a negative image": "%IPNEG*%\n", "a command it does not know": "%ZZ1*%\n",
                       "a track with an aperture that is not defined": "D99*\nX0Y0D02*\nX1000000D01*\n"}.items():
        check(f"what it cannot read is named: {what}", draws(MM + ap + text + "M02*\n").problems != [])
    habit = "%IPPOS*%\n%LNtop*%\n%INboard*%\n%MIA0B0*%\n%SFA1.0B1.0*%\n%OFA0B0*%\n%IR0*%\n%ASAXBY*%\nG04 hello*\n"
    check("...and what is written out of habit is not", draws(MM + habit + ap + "D10*\nX0Y0D03*\n").problems == [],
          draws(MM + habit + ap + "D10*\nX0Y0D03*\n").problems)


def drill_reader_tests() -> None:
    def at(text: str, name: str = "b.drl") -> list[tuple]:
        return [(round(h.x, 3), round(h.y, 3), round(h.diameter, 3)) for h in drills(text, name)[0]]

    want = [(12.5, 3.0, 0.3)]
    for what, head, xy in (
            ("points", "METRIC\n", "X12.5Y3.0"), ("leading zeros kept", "METRIC,LZ\n", "X0125Y003"),
            ("trailing zeros kept", "METRIC,TZ\n", "X12500Y3000"),
            ("its own digits", ";FORMAT={3:2/ absolute / metric / suppress leading zeros}\nMETRIC,TZ\n",
             "X1250Y300"),
            ("its own digits as zeros", "METRIC,TZ,0000.00\n", "X1250Y300")):
        check(f"a drill file with {what}", at(f"M48\n{head}T1C0.3\n%\nT1\n{xy}\nM30\n") == want,
              at(f"M48\n{head}T1C0.3\n%\nT1\n{xy}\nM30\n"))
    check("in inches", at("M48\nINCH,TZ\nT1C0.0118\n%\nT1\nX010000Y005000\nM30\n") == [(25.4, 12.7, 0.3)])
    check("a point that gives one number keeps the other",
          at("M48\nMETRIC\nT1C0.3\n%\nT1\nX1.0Y2.0\nX5.0\nY9.0\nM30\n")
          == [(1, 2, 0.3), (5, 2, 0.3), (5, 9, 0.3)])
    slot = drills("M48\nMETRIC\nT1C0.6\n%\nT1\nX1.0Y2.0G85X4.0Y2.0\nM30\n")[0]
    check("a slot has two ends", len(slot) == 1 and slot[0].ends == ((1.0, 2.0), (4.0, 2.0)), slot)
    milled = drills("M48\nMETRIC\nT1C0.6\n%\nT1\nG00X1.0Y2.0\nM15\nG01X4.0Y2.0\nM16\nG05\nX8.0Y8.0\nM30\n")[0]
    check("...a routed one too, and drilling goes on after it",
          [h.ends for h in milled] == [((1.0, 2.0), (4.0, 2.0)), ((8.0, 8.0), (8.0, 8.0))], milled)
    check("a hole repeated", at("M48\nMETRIC\nT1C0.3\n%\nT1\nX1.0Y1.0\nR3X2.0\nM30\n")
          == [(1, 1, 0.3), (3, 1, 0.3), (5, 1, 0.3), (7, 1, 0.3)])
    typed = drills("M48\nMETRIC\n;TYPE=PLATED\nT1C0.3\n;TYPE=NON_PLATED\nT2C3.2\n%\nT1\nX1.0Y1.0\nT2\nX5.0Y5.0\n")[0]
    check("which tools are plated, by ;TYPE=", [h.plated for h in typed] == [True, False], typed)
    kicad = drills(DRILL)[0]
    check("...and by KiCad's attributes, with what the hole is for",
          [(h.plated, "Via" in (h.function or ""), h.span) for h in kicad]
          == [(True, True, (1, 2)), (True, False, (1, 2)), (True, False, (1, 2))], kicad)
    check("...and by the file's name", not drills("M48\nMETRIC\nT1C0.3\n%\nT1\nX1.0Y1.0\n", "b-NPTH.drl")[0][0].plated)
    for what, text in {"a hole before any tool": "M48\nMETRIC\nT1C0.3\n%\nX1.0Y1.0\nM30\n",
                       "a tool with no size": "M48\nMETRIC\nT1\n%\nT1\nX1.0Y1.0\nM30\n",
                       "a command it does not know": "M48\nMETRIC\nT1C0.3\n%\nT1\nX1.0Y1.0\nQ17\nM30\n"}.items():
        check(f"what it cannot read is named: {what}", drills(text)[1] != [])
    check("a file with nothing in it is not a drill file with no holes", drills("")[1] != [])
    check("a list of no unplated holes is no fault", drills("M48\nMETRIC\n%\nT0\nM30\n", "b-NPTH.drl") == ([], []))


def main() -> int:
    # The board is the same everywhere below: a fault in it would hide in all.
    whole = run({"b.d356": D356, "jlcpcb/b_CPL.csv": "Designator,Layer\nR1,Top\nU1,Top\n"})
    check("the small board fails nothing", not [k for k, v in whole.items() if v[0] == vg.FAIL],
          {k: v for k, v in whole.items() if v[0] == vg.FAIL})
    check("the rows of its netlist are read", len(list(csv.reader(io.StringIO(ROWS)))) == 6)
    joined_tests()
    drill_tests()
    package_tests()
    outline_tests()
    export_tests()
    pour_tests()
    mask_tests()
    paste_tests()
    shape_tests()
    reader_tests()
    drill_reader_tests()
    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
