#!/usr/bin/env python3
"""From the parts list to the bare board, on parts lists of a few lines.

    ./run.sh python3 scripts/build/test_front.py      (needs KiCad and kicad_tools)

make_libs, generate_schematic, create_pcb and apply_netclasses run as `make
build` runs them, on stock parts. What they made is then read with KiCad
itself, never with the passes' own code: a writer and a reader that share an
idea of where a pin is agree about a label that touches nothing.
"""

from __future__ import annotations

import csv
import io
import itertools
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import pcbnew
except ImportError:
    print("SKIP  the front half of the build: no pcbnew here (run under ./run.sh)")
    raise SystemExit(0)
import erc_check  # noqa: E402
from _testboard import TestBoard  # noqa: E402

failures: list[str] = []


def check(name: str, cond: bool, detail: object = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


HEAD = """[board]
name = "front"
[build]
width_mm = 80
height_mm = 60
layers = 2
[libs]
name = "front"
[nets.power]
patterns = ["VCC"]
class_width_mm = 0.4
"""
CLASS = "class_width_mm = 0.4\n"        # the last line of HEAD: a table can be extended there


class Project:
    """A board directory: the two files a person writes, and what is made of them."""

    def __init__(self, folder: Path, rows: str, toml: str = "", head: str = HEAD):
        folder.mkdir(parents=True, exist_ok=True)
        self.dir = folder
        self.lib = folder / "front.pretty"
        self.sch, self.board = folder / "front.kicad_sch", folder / "front.kicad_pcb"
        self.write(rows, toml, head)

    def write(self, rows: str, toml: str = "", head: str = HEAD) -> None:
        (self.dir / "netlist.csv").write_text("Net,RefDes,Pin,PinName\n" + rows, encoding="utf-8")
        (self.dir / "board.toml").write_text(head + toml, encoding="utf-8")

    def rows(self) -> dict[tuple[str, str], str]:
        """{(ref, pin): net} of the parts list, read here with the csv module."""
        text = (self.dir / "netlist.csv").read_text(encoding="utf-8")
        return {(r["RefDes"], r["Pin"]): r["Net"] for r in csv.DictReader(io.StringIO(text))}

    def run(self, script: str, *extra: str, **env: str) -> tuple[int, dict, str]:
        """(exit code, the pass's JSON line, what it said)."""
        files = {"make_libs.py": [], "generate_schematic.py": ["--schematic", self.sch],
                 "create_pcb.py": ["--schematic", self.sch, "--board", self.board],
                 "erc_check.py": ["--schematic", self.sch],
                 }.get(script, ["--board", self.board])
        p = subprocess.run(
            [sys.executable, str(HERE / script), "--netlist", str(self.dir / "netlist.csv"),
             "--config", str(self.dir / "board.toml"), *map(str, files), *extra],
            capture_output=True, text=True,
            env={**os.environ, "PCB_AGENT_STRICT_SETTINGS": "1", **env})
        lines = [ln for ln in p.stdout.splitlines() if ln.startswith("{")]
        return p.returncode, json.loads(lines[-1]) if lines else {}, p.stderr

    def make(self, *scripts: str) -> tuple[int, str]:
        """Run these in order. (0, "") when all went well, else the first that did not."""
        for script in scripts:
            rc, _said, err = self.run(script)
            if rc:
                return rc, f"{script}: {err[-1500:]}"
        return 0, ""

    def drawn(self) -> dict[tuple[str, str], str]:
        """{(ref, pin): net} of the schematic, from KiCad's own export."""
        out = self.dir / "front.xml"
        p = subprocess.run(["kicad-cli", "sch", "export", "netlist", "--format", "kicadxml",
                            "-o", str(out), str(self.sch)], capture_output=True, text=True)
        if p.returncode or not out.exists():
            return {("KiCad", "failed"): (p.stderr or p.stdout)[-300:]}
        return {(node.get("ref"), node.get("pin")): net.get("name")
                for net in ET.parse(out).getroot().iter("net") for node in net.iter("node")}

    def copper(self) -> dict[tuple[str, str], set[str]]:
        """{(ref, pad): nets} of the board, from pcbnew."""
        out: dict[tuple[str, str], set[str]] = {}
        for fp in pcbnew.LoadBoard(str(self.board)).GetFootprints():
            for pad in fp.Pads():
                if pad.GetNumber():
                    out.setdefault((fp.GetReference(), pad.GetNumber()), set()).add(pad.GetNetname())
        return out


FRONT = ("make_libs.py", "generate_schematic.py", "create_pcb.py")


def wrong_nets(want: dict, got: dict) -> list[str]:
    """Pins of the parts list that KiCad has on another net. An NC pin may be
    missing, or on a net of its own (`unconnected-(...)`)."""
    out = []
    for key, net in want.items():
        have = got.get(key)
        have = next(iter(have)) if isinstance(have, set) and len(have) == 1 else have
        if net == "NC":
            if have and not str(have).startswith("unconnected-"):
                out.append(f"{key}: NC, and KiCad has {have}")
        elif have != net:
            out.append(f"{key}: {net}, and KiCad has {have}")
    return out


# --------------------------------------------------------------------------
# the schematic
# --------------------------------------------------------------------------

OPAMP = {"1": "OUT_A", "2": "IN_AN", "3": "IN_AP", "4": "GND", "5": "IN_BP", "6": "IN_BN",
         "7": "OUT_B", "8": "VCC"}
STOCK = """
[parts.U1]
symbol = "Amplifier_Operational:LM358"
footprint = "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"
[parts.J9]
symbol = "Connector_Generic:Conn_01x02"
footprint = "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical"
[parts.D1]
symbol = "Device:D"
footprint = "Diode_SMD:D_SOD-123"
[[part_rules]]
prefix = "R"
symbol = "Device:R"
footprint = "Resistor_SMD:R_0603_1608Metric"
[[part_rules]]
prefix = "J"
symbol = "Connector_Generic:Conn_02x40_Odd_Even"
footprint = "Connector_PinHeader_2.54mm:PinHeader_2x40_P2.54mm_Vertical"
"""


def stock(td: Path) -> None:
    """A part drawn in several units, two large ones side by side, one that is
    joined to nothing at all, and names KiCad has a meaning for."""
    rows = "".join(f"{net},U1,{pin},\n" for pin, net in OPAMP.items())
    # A slip of a grid square would join two pins of neighbours: each its own net.
    rows += "".join(f"{ref}_{n},{ref},{n},\n" for ref in ("J1", "J2") for n in range(1, 81))
    rows += "NC,J9,1,\nNC,J9,2,\nVCC,D1,1,K\nGND,D1,2,A\nD+,R1,1,\n~{RESET},R1,2,\n"
    # The connectors are 100 mm long: this board is only looked at, not laid out.
    p = Project(td / "stock", rows, STOCK, HEAD.replace("width_mm = 80", "width_mm = 300"))
    rc, why = p.make(*FRONT)
    check("a parts list of ordinary parts gives a board", rc == 0, why)
    if rc:
        return
    want, got = p.rows(), p.drawn()
    check("KiCad reads every pin of the schematic on the net of its row", not wrong_nets(want, got),
          wrong_nets(want, got)[:6])
    check("... and no pin that has no row", not set(got) - set(want), sorted(set(got) - set(want))[:6])
    pads = p.copper()
    check("and so does the board, pad by pad", not wrong_nets(want, pads) and set(pads) == set(want),
          wrong_nets(want, pads)[:6] or sorted(set(pads) ^ set(want))[:6])
    check("a part with nothing on its pins is still there", ("J9", "1") in pads, sorted(pads)[:5])

    first = p.sch.read_bytes()
    said = [p.run("generate_schematic.py", PYTHONHASHSEED=seed)[0] for seed in ("1", "2", "3")]
    check("the same parts list gives the same file, byte for byte",
          said == [0, 0, 0] and p.sch.read_bytes() == first, said)

    # What a person writes for a diode. The number is not a guess: KiCad's
    # diodes have the cathode on 1.
    p.write("VCC,D1,K,\nGND,D1,A,\nVCC,R1,1,\nGND,R1,2,\n", STOCK)
    rc, _said, err = p.run("generate_schematic.py")
    check("a pin given by its name is refused, with its number",
          rc != 0 and "D1.K" in err and "Write its number, 1" in err and "Write its number, 2" in err,
          f"exit {rc} {err[-400:]}")
    p.write("VCC,D1,1,\nVCC,R1,1,\nGND,R1,2,\n", STOCK)
    rc, _said, err = p.run("generate_schematic.py")
    check("a pin without a row is refused", rc != 0 and "D1: no row for pin(s) 2" in err,
          f"exit {rc} {err[-400:]}")
    check("... and the schematic of the last good parts list stays as it was",
          p.sch.read_bytes() == first)


CHIP = """
[parts.U1]
symbol = "{symbol}"
footprint = "Package_SO:SOIC-8-1EP_3.9x4.9mm_P1.27mm_EP2.41x3.3mm"
[parts.R1]
symbol = "Device:R"
footprint = "Resistor_SMD:R_0603_1608Metric"
"""


def metal_pad(td: Path) -> None:
    """The metal pad under a chip, which most symbols do not show. It came out
    on no net, and every check after that took the board's word for it."""
    rows = "".join(f"{net},U1,{pin},\n" for pin, net in OPAMP.items()) + "VCC,R1,1,\nGND,R1,2,\n"
    eight = CHIP.format(symbol="Connector_Generic:Conn_02x04_Odd_Even")
    p = Project(td / "ep", rows, eight)
    rc, why = p.make("make_libs.py", "generate_schematic.py")
    check("a footprint with one pad more than the symbol has a schematic", rc == 0, why)
    rc, _said, err = p.run("create_pcb.py")
    check("but no board: the pad has no row", rc != 0 and "U1: no row in netlist.csv for pad(s) 9" in err,
          f"exit {rc} {err[-400:]}")

    p.write(rows + "GND,U1,9,\n", eight)
    rc, _said, err = p.run("generate_schematic.py")
    check("a row for it needs a symbol that has the pin", rc != 0 and "has no pin 9" in err,
          f"exit {rc} {err[-400:]}")

    pins = "".join(f'[[libs.symbols.pins]]\nnumber = "{n}"\nname = "{net}"\ntype = "passive"\n'
                   for n, net in [*OPAMP.items(), ("9", "EP")])
    p.write(rows + "GND,U1,9,\n",
            CHIP.format(symbol="DUAL_EP") + '[[libs.symbols]]\nname = "DUAL_EP"\n' + pins)
    rc, why = p.make(*FRONT)
    pads = p.copper() if rc == 0 else {}
    check("with one, the pad is on its net", pads.get(("U1", "9")) == {"GND"}, why or pads.get(("U1", "9")))


def values(td: Path) -> None:
    """What the schematic prints beside a part, out of a BOM a person keeps."""
    comments = {"R1": "10k 1% 0402", "R2": "4k7", "R3": "WS2812B 5V RGB", "R4": "10 uF 16V X7R",
                "R5": "Crystal 16 MHz (HC49)", "R6": "2.2uH/3A"}
    p = Project(td / "values", "".join(f"VCC,{r},1,\nGND,{r},2,\n" for r in comments),
                f'[[part_rules]]\nprefix = "R"\nsymbol = "Device:R"\nfootprint = "{STOCK_R}"\n'
                '[schematic]\nbom = "bom.csv"\n')
    bom = p.dir / "bom.csv"
    bom.write_text("Comment,Designator\n" + "".join(f"{c},{r}\n" for r, c in comments.items()), encoding="utf-8")
    rc, why = p.make("make_libs.py", "generate_schematic.py")
    drawn = {} if rc or not p.drawn() else {c.get("ref"): c.findtext("value")
                                            for c in ET.parse(p.dir / "front.xml").getroot().iter("comp")}
    check("a value is printed short, and a part's name is not taken for one",
          drawn == {"R1": "10k", "R2": "4k7", "R3": "WS2812B 5V RGB", "R4": "10uF", "R5": "16MHz", "R6": "2.2uH"},
          why or drawn)
    p.write(TWO, R_ONLY.format(footprint=STOCK_R) + '[schematic]\nbom = "bom.csv"\nbom_value_column = "Valeu"\n')
    rc, _said, err = p.run("generate_schematic.py")
    check("a BOM column that is not there is refused", rc != 0 and "no 'Valeu' column" in err, err[-300:])
    p.write(TWO, R_ONLY.format(footprint=STOCK_R) + '[schematic]\nbom = "bom.csv"\n')
    bom.write_bytes("Comment,Designator\n10 µF,R1\n".encode("cp1252"))
    rc, _said, err = p.run("generate_schematic.py")
    check("... and a BOM in another encoding, with the line", rc != 0 and "bom.csv:2: the file is not UTF-8" in err,
          err[-300:])

    chip = ('[parts.U1]\nsymbol = "CHIP"\nfootprint = "Package_TO_SOT_SMD:SOT-23"\n[[libs.symbols]]\nname = "CHIP"\n'
            + "".join(f'[[libs.symbols.pins]]\nnumber = "{n}"\nname = "{name}"\ntype = "{kind}"\n'
                      for n, name, kind in ((1, "IN", "passive"), (2, "GND", "passive"), (3, "NC", "no_connect"))))
    p.write("VCC,U1,1,\nGND,U1,2,\nVCC,U1,3,\n", chip)
    rc, why = p.make("make_libs.py")
    said, _out, err = p.run("generate_schematic.py")
    check("a net on a pin that its symbol leaves unconnected is refused, with the way out",
          rc == 0 and said != 0 and "U1.3 (line 4) is on VCC" in err and "[[libs.symbols]]" in err, why or err[-400:])
    p.write("VCC,U1,1,\nGND,U1,2,\nNC,U1,3,\n", chip)
    rc, why = p.make("generate_schematic.py")
    check("... and NC there is fine", rc == 0, why)


def exported(td: Path) -> None:
    """The BOM of an assembly order holds every part, or board.toml says who is left out."""
    b = TestBoard(40, 30)
    two = [("1", -0.8, 0, 0.8, 0.9, "VCC"), ("2", 0.8, 0, 0.8, 0.9, "GND")]
    part = {ref: b.part(ref, x, 15, two) for ref, x in (("R1", 10), ("D1", 20), ("TP1", 30))}
    b.part("H1", 5, 5, [("", 0, 0, 3.2, 3.2, "", 3.2)])         # a screw's hole, in KiCad's position file too
    part["TP1"].SetExcludedFromPosFiles(True)           # as KiCad's own test points are
    part["R1"].SetValue('0.1" wide, 10k')               # KiCad leaves that quote as it is
    (td / "order").mkdir()
    board = b.save(td / "order" / "b.kicad_pcb")
    cpl = board.parent / "fab" / "jlcpcb" / "b_CPL.csv"
    head = ('[board]\nname = "b"\n[build]\nwidth_mm = 40\nheight_mm = 30\nlayers = 2\n'
            '[mounting_holes]\npositions = [[5, 5]]\n[fab.jlc]\nbom_csv = "bom.csv"\n')
    diode = '[[part_rules]]\nprefix = "D"\ndnp = true\n'
    columns = "Comment, Designator ,Footprint,LCSC Part #"      # with the spaces that some programs write

    def by_hand(*refs: str) -> str:
        return "".join(f'[[fab.jlc.not_assembled]]\nref = "{ref}"\nreason = "fitted here"\n' for ref in refs)

    def export(bom: str, more: str = "", *lines: str, form: str = columns) -> tuple[int, str, list]:
        (board.parent / "board.toml").write_text(head + more)
        (board.parent / "bom.csv").write_text("\n".join([form, f"10k,{bom},0603,C1", *lines]) + "\n")
        q = subprocess.run([sys.executable, str(HERE / "export_fab.py"), "--board", str(board), "--netlist",
                            str(board.parent / "netlist.csv"), "--config", str(board.parent / "board.toml")],
                           capture_output=True, text=True)
        return q.returncode, q.stderr[-500:], [*csv.reader(open(cpl, newline=""))] if cpl.exists() else []
    rc, err, rows = export("R1")
    check("a part on the board and not in the BOM stops the export",
          rc != 0 and "not in bom.csv: D1, TP1" in err and not rows, err)
    rc, err, rows = export("R1", diode + by_hand("TP1"))
    check("... unless board.toml says that it is not fitted", rc == 0 and len(rows) == 2
          and rows[1][:2] == ["R1", '0.1" wide, 10k'] and rows[1][3:] == ["10.000000", "15.000000", "0", "top"],
          f"{rows} {err}")
    rc, err, rows = export("R1 TP1", diode)
    check("a part that KiCad keeps out of its position file cannot be assembled, and that is said",
          rc != 0 and "lists TP1" in err and "exclude_from_pos_files" in err and not rows, err)

    # A line that is no part of the netlist stays in the board's BOM and out of the fab's.
    more = ("Heat sink,HS1,-,", "Screw,H1")
    rc, err, rows = export("R1", diode + by_hand("TP1", "HS1", "H1"), *more)
    fab = cpl.with_name("b_BOM.csv")
    listed = [row[1] for row in csv.reader(open(fab, newline=""))] if fab.exists() else []
    check("a heat sink and a screw in the BOM stay out of the fab's, where not_assembled names them",
          rc == 0 and listed == ["Designator", "R1"] and [row[0] for row in rows] == ["Designator", "R1"], f"{listed} {err}")
    for ref in ("HS9", "R1"):
        rc, err, rows = export("R1", diode + by_hand("TP1", "HS1", "H1", ref), *more)
        check(f"... and an entry for {'nothing' if ref == 'HS9' else 'a part the fab is to fit'} stops the export",
              rc != 0 and f"[[fab.jlc.not_assembled]] names {ref}:" in err and not rows, err)
    rc, err, rows = export("R1", diode + by_hand("TP1"), form=columns.replace("LCSC Part #", "LCSC"))
    check("a BOM without a column that the fab needs is refused by its name",
          rc != 0 and "no 'LCSC Part #' column" in err and not rows, err)


# --------------------------------------------------------------------------
# the library
# --------------------------------------------------------------------------

TWO = "VCC,R1,1,\nGND,R1,2,\n"
R_ONLY = """
[parts.R1]
symbol = "Device:R"
footprint = "{footprint}"
"""
STOCK_R = "Resistor_SMD:R_0603_1608Metric"


def footprint(name: str, pads: str = "") -> str:
    pads = pads or "".join(
        f'(pad "{n}" smd rect (at {x} 0) (size 0.8 0.9) (layers "F.Cu" "F.Mask" "F.Paste"))'
        for n, x in ((1, -0.8), (2, 0.8)))
    return (f'(footprint "{name}" (version 20240108) (generator "by-hand") (layer "F.Cu")'
            f' (attr smd) {pads})\n')


def undriven(td: Path) -> None:
    """Two inputs that nothing drives. A project that sets that kind to Ignore
    made ERC pass: KiCad does not look then, and its report does not say so."""
    rows = "".join(f"{net},{pin.replace('.', ',')},\n" for net, pin in (
        ("SIG", "U1.3"), ("SIG", "U1.5"), ("OUT_A", "U1.1"), ("OUT_A", "U1.2"), ("OUT_B", "U1.6"),
        ("OUT_B", "U1.7"), ("VCC", "U1.8"), ("GND", "U1.4"), ("VCC", "R1.1"), ("GND", "R1.2")))
    base = STOCK + '[schematic]\npwr_flag_nets = ["VCC", "GND"]\n'      # the rails are driven
    p = Project(td / "undriven", rows, base)
    rc, why = p.make(*FRONT, "apply_netclasses.py")         # which writes the project
    if rc:
        check("two op-amps on one input give a board", False, why)
        return
    pro = p.board.with_suffix(".kicad_pro")
    kept = json.loads(pro.read_text(encoding="utf-8"))

    def judge(severity: str = "", toml: str = "") -> tuple[int, str]:
        erc = {"erc": {"rule_severities": {"pin_not_driven": severity}}} if severity else {}
        pro.write_text(json.dumps({**kept, **erc}), encoding="utf-8")
        p.write(rows, base + toml)
        rc, _said, err = p.run("erc_check.py")
        return rc, err[-600:]

    rc, err = judge()
    check("inputs that nothing drives fail ERC", rc == 1 and "FAIL  error pin_not_driven" in err, err)
    rc, err = judge("warning")
    check("... also where the project calls it a warning", rc == 1 and "FAIL  warning pin_not_driven" in err, err)
    rc, err = judge("ignore")
    check("... or tells KiCad to ignore it", rc == 1 and "sets pin_not_driven to Ignore" in err, err)
    rc, err = judge(toml='[[erc.accept]]\nkind = "pin_not_driven"\nrefs = ["U1"]\nreason = "a test"\n')
    check("... and pass with a reason in the ledger", rc == 0, err)


def two_outputs(td: Path) -> None:
    """Two outputs that drive one net, and two ways a project has to keep ERC
    quiet about them that are no severity."""
    rows = "".join(f"{net},{pin.replace('.', ',')},\n" for net, pin in (
        ("SIG", "U1.3"), ("SIG", "U1.5"), ("SIG", "R1.1"), ("GND", "R1.2"), ("OUT", "U1.1"), ("OUT", "U1.2"),
        ("OUT", "U1.6"), ("OUT", "U1.7"), ("VCC", "U1.8"), ("GND", "U1.4"), ("VCC", "R2.1"), ("GND", "R2.2")))
    p = Project(td / "outputs", rows, STOCK + '[schematic]\npwr_flag_nets = ["VCC", "GND"]\n')
    rc, why = p.make(*FRONT, "apply_netclasses.py")
    if rc:
        check("two op-amps with their outputs on one net give a board", False, why)
        return
    pro = p.board.with_suffix(".kicad_pro")
    kept = json.loads(pro.read_text(encoding="utf-8"))

    def judge(**erc: list) -> tuple[int, str]:
        pro.write_text(json.dumps({**kept, **({"erc": erc} if erc else {})}), encoding="utf-8")
        rc, _said, err = p.run("erc_check.py")
        return rc, err[-700:]

    rc, err = judge()
    check("two outputs on one net fail ERC", rc == 1 and "FAIL  error pin_to_pin" in err, err)
    marks = [[int(c) for c in row] for row in erc_check.PIN_MAP]
    marks[1][1] = 0
    rc, err = judge(pin_map=marks)
    check("... also where the project's map lets them meet", rc == 1 and "output + output" in err
          and "pin_to_pin" not in err, err)
    marks[1][1], marks[4][6], marks[6][4] = 2, 0, 0
    rc, err = judge(pin_map=marks)
    check("... and a pair that is no more than a warning is said", rc == 1 and "FAIL  error pin_to_pin" in err
          and "note  front.kicad_pro lets pins meet that KiCad calls a warning: passive + unspecified" in err, err)

    # What KiCad's "Exclude this violation" writes: kind, place, the two pins and
    # their sheets. Every order of them is tried, KiCad knows its own.
    judge()
    out = td / "erc.json"

    def report() -> list[dict]:
        subprocess.run(["kicad-cli", "sch", "erc", "--format", "json", "--severity-all", "-o", str(out), str(p.sch)],
                       capture_output=True)
        found = [v for s in json.loads(out.read_text(encoding="utf-8"))["sheets"] for v in s["violations"]]
        return [v for v in found if v["type"] == "pin_to_pin"]

    sheet = "/" + re.search(r'\(uuid "([^"]+)"', p.sch.read_text(encoding="utf-8"))[1]
    pins = report()[0]["items"]
    lines = [[f"pin_to_pin|{round(at['pos']['x'] * unit)}|{round(at['pos']['y'] * unit)}|{a['uuid']}|{b['uuid']}|"
              + "|".join(sheets), "a test"]
             for at in pins for unit in (10000, 1000000) for a, b in (pins, pins[::-1])
             for sheets in itertools.product(("", sheet), repeat=3)]
    rc, err = judge(erc_exclusions=lines)
    # KiCad names the pair once for every line that fits it.
    check("... and one that somebody excluded in KiCad is not in the ledger",
          {v.get("excluded") for v in report()} == {True} and rc == 1 and "FAIL  exclusion pin_to_pin" in err,
          f"{report()[:2]} {err}")

    demo = Path("/usr/share/kicad/demos/cm5_minima/CM5_MINIMA_3.kicad_pro")
    if demo.exists():
        theirs = json.loads(demo.read_text(encoding="utf-8"))["erc"]["pin_map"]
        check("what the gate has for two pins that meet is what KiCad ships",
              tuple("".join(map(str, row)) for row in theirs) == erc_check.PIN_MAP, theirs)
    else:
        print(f"SKIP  KiCad's own map of the pins: no {demo}")


def libraries(td: Path) -> None:
    """What a person drew is never this pass's to delete."""
    p = Project(td / "mine", TWO, R_ONLY.format(footprint="My_R"),
                HEAD.replace('name = "front"\n[nets', 'name = "front"\nvendor_dir = "front.pretty"\n[nets'))
    p.lib.mkdir()
    mine = p.lib / "My_R.kicad_mod"
    mine.write_text(footprint("My_R"), encoding="utf-8")
    rc, _said, err = p.run("make_libs.py")
    check("the library this pass writes is refused as a source",
          rc != 0 and "vendor_dir" in err and mine.is_file(), f"exit {rc} {err[-300:]}")

    p = Project(td / "stray", TWO, R_ONLY.format(footprint=STOCK_R))
    p.lib.mkdir()
    (p.lib / "My_R.kicad_mod").write_text(footprint("My_R"), encoding="utf-8")
    p.write(TWO + "VCC,C1,1,\nGND,C1,2,\n", R_ONLY.format(footprint=STOCK_R)
            + '[parts.C1]\nsymbol = "Device:C"\nfootprint = "Capacitor_SMD:C_0603_1608Metric"\n')
    first = p.run("make_libs.py")[0]
    p.write(TWO, R_ONLY.format(footprint=STOCK_R))
    rc, _said, err = p.run("make_libs.py")
    left = sorted(f.stem for f in p.lib.glob("*.kicad_mod"))
    check("a footprint nothing asks for goes, one that exists nowhere else stays",
          first == rc == 0 and left == ["My_R", "R_0603_1608Metric"], f"{first} {rc} {left} {err[-300:]}")

    lib = '(kicad_symbol_lib (version 20231120) (generator "kicad_symbol_editor") (symbol "X"))\n'
    p = Project(td / "symbols", TWO, R_ONLY.format(footprint=STOCK_R))
    own = p.dir / "front.kicad_sym"
    own.write_text(lib, encoding="utf-8")
    rc, _said, err = p.run("make_libs.py")
    check("a symbol library drawn by hand is left alone",
          rc == 0 and own.is_file() and own.read_text() == lib, f"exit {rc} {err[-300:]}")
    own.write_text(lib, encoding="utf-8")
    p.write(TWO, R_ONLY.format(footprint=STOCK_R) + '[[libs.symbols]]\nname = "Y"\n'
            'pins = [{ number = "1", name = "A", type = "passive" }]\n')
    rc, _said, err = p.run("make_libs.py")
    check("... and refused when a generated one would replace it",
          rc != 0 and own.read_text() == lib and "another program" in err, f"exit {rc} {err[-300:]}")

    # KiCad's own folders are only known in the container, so `make config` cannot say it.
    p = Project(td / "gone", TWO, R_ONLY.format(footprint=STOCK_R), HEAD.replace(
        'name = "front"\n[nets', 'name = "front"\nfootprint_dirs = ["/usr/share/kicad/footprnts", '
        '"/usr/share/kicad/footprints"]\n[nets'))
    rc, _said, err = p.run("make_libs.py")
    check("a library folder that is not there is refused, not passed over",
          rc != 0 and "footprint_dirs names /usr/share/kicad/footprnts, which is not there" in err,
          f"exit {rc} {err[-300:]}")

    p = Project(td / "holes", TWO, R_ONLY.format(footprint=STOCK_R)
                + "[mounting_holes]\ndiameter_mm = 3.2\npositions = [[5, 5], [75, 55]]\n")
    rc, why = p.make(*FRONT, "add_mounting_holes.py")
    holes = [] if rc else [f for f in pcbnew.LoadBoard(str(p.board)).GetFootprints()
                           if f.GetReference() in ("H1", "H2")]
    check("a mounting hole needs no footprint named or copied by hand",
          rc == 0 and len(holes) == 2
          and all(pcbnew.ToMM(q.GetDrillSize().x) == 3.2 for f in holes for q in f.Pads()), why)


EAGLE = """<?xml version="1.0"?><eagle version="7.7"><drawing><library><packages>
<package name="EDGE">
  <smd name="P$1" x="-1" y="2" dx="1.6" dy="0.6" layer="1"/>
  <smd name="P$2" x="-1" y="2" dx="1.6" dy="0.6" layer="16" cream="no"/>
  <smd name="P$3" x="1" y="-2" dx="1.6" dy="0.6" layer="1" rot="R90" stop="no"/>
  <pad name="P$4" x="4" y="0" drill="1" diameter="1.8"/>
</package>
<package name="ANTENNA">
  <smd name="P$1" x="0" y="0" dx="1" dy="1" layer="1"/>
  <polygon width="0.1" layer="1"><vertex x="0" y="0"/><vertex x="5" y="0"/><vertex x="5" y="5"/></polygon>
</package>
<package name="SHELL">
  <smd name="1" x="-3" y="0" dx="1" dy="1" layer="1"/>
  <smd name="2" x="3" y="0" dx="1" dy="1" layer="1"/>
  <rectangle x1="-1" y1="1" x2="1" y2="2" layer="41"/>
  <rectangle x1="-1" y1="3" x2="1" y2="4" layer="42" rot="R45"/>
  <polygon width="0.1" layer="43"><vertex x="-1" y="-1"/><vertex x="1" y="-1"/>
    <vertex x="1" y="-2" curve="90"/><vertex x="0" y="-3"/></polygon>
  <circle x="5" y="0" radius="0.6" width="0" layer="41"/>
  <circle x="7" y="0" radius="0.6" width="0.2" layer="41"/>
  <wire x1="-9" y1="-6" x2="9" y2="-6" width="0.2" layer="21"/>
</package>
<package name="ROUND">
  <smd name="1" x="-1" y="0" dx="1" dy="1" layer="1"/>
  <smd name="2" x="1" y="0" dx="1" dy="1" layer="1"/>
  <wire x1="4" y1="0" x2="0" y2="4" width="0.5" curve="90" layer="41"/>
  <wire x1="-4" y1="-1" x2="-4" y2="1" width="0" layer="41"/>
</package>
<package name="NOTCHED">
  <smd name="1" x="0" y="0" dx="1" dy="1" layer="1"/>
  <wire x1="-2" y1="1" x2="2" y2="1" width="0" layer="20"/>
  <circle x="4" y="0" radius="1" width="0" layer="46"/>
</package>
</packages></library></drawing></eagle>
"""


def eagle_areas(fp) -> dict[tuple, "pcbnew.SHAPE_POLY_SET"]:
    """{(layers, tracks, vias, pours kept out): the area} of a footprint."""
    out: dict[tuple, pcbnew.SHAPE_POLY_SET] = {}
    for z in fp.Zones():
        key = (tuple(ly for ly in z.GetLayerSet().CuStack()), bool(z.GetDoNotAllowTracks()),
               bool(z.GetDoNotAllowVias()), bool(z.GetDoNotAllowZoneFills()))
        out.setdefault(key, pcbnew.SHAPE_POLY_SET()).BooleanAdd(z.Outline())
    return out


def eagle(td: Path) -> None:
    """A footprint out of an Eagle library: what is on the back stays on the
    back, and what cannot be converted is said."""
    job = '[[libs.eagle]]\nlbr = "part.lbr"\npackage = "{0}"\nname = "Vendor_{0}"\n'
    part = '[parts.J1]\nsymbol = "Connector_Generic:Conn_01x04"\nfootprint = "Vendor_EDGE"\n'
    rows = "VCC,J1,1,\nGND,J1,2,\nVCC,J1,3,\nGND,J1,4,\n"
    p = Project(td / "eagle", rows, job.format("EDGE") + part)
    (p.dir / "part.lbr").write_text(EAGLE, encoding="utf-8")
    rc, why = p.make(*FRONT)
    pads = {}
    if rc == 0:
        b = pcbnew.LoadBoard(str(p.board))
        fp = next(f for f in b.GetFootprints() if f.GetReference() == "J1")
        for q in fp.Pads():
            at = q.GetFPRelativePosition()
            size = q.GetSize(q.GetLayerSet().CuStack()[0])
            pads[q.GetNumber()] = (
                (pcbnew.ToMM(at.x), pcbnew.ToMM(at.y)), (pcbnew.ToMM(size.x), pcbnew.ToMM(size.y)),
                {b.GetLayerName(ly) for ly in q.GetLayerSet().Seq()} & {
                    "F.Cu", "B.Cu", "F.Mask", "B.Mask", "F.Paste", "B.Paste"})
    want = {"1": ((-1, -2), (1.6, 0.6), {"F.Cu", "F.Mask", "F.Paste"}),
            "2": ((-1, -2), (1.6, 0.6), {"B.Cu", "B.Mask"}),
            "3": ((1, 2), (0.6, 1.6), {"F.Cu", "F.Paste"}),
            "4": ((4, 0), (1.8, 1.8), {"F.Cu", "B.Cu", "F.Mask", "B.Mask"})}
    check("Eagle pads come out in their place, on their side, open where they were", pads == want,
          why or pads)

    p.write(rows, job.format("ANTENNA") + part)
    rc, _said, err = p.run("make_libs.py")
    check("copper drawn as a polygon is refused by name, not dropped",
          rc != 0 and "polygon on layer 1" in err, f"exit {rc} {err[-300:]}")

    p.write(rows, job.format("NOTCHED") + part)
    rc, _said, err = p.run("make_libs.py")
    check("... and so is a cut in the board",
          rc != 0 and "wire on layer 20" in err and "circle on layer 46" in err, f"exit {rc} {err[-300:]}")

    # What the maker keeps free of copper, held to KiCad's own Eagle reader.
    p.write("VCC,J1,1,\nGND,J1,2,\n", job.format("SHELL")
            + '[parts.J1]\nsymbol = "Connector_Generic:Conn_01x02"\nfootprint = "Vendor_SHELL"\n')
    rc, _said, err = p.run("make_libs.py")
    kicad = pcbnew.PCB_IO_MGR.FindPlugin(pcbnew.PCB_IO_MGR.EAGLE).FootprintLoad(str(p.dir / "part.lbr"), "SHELL")
    got = {} if rc else eagle_areas(pcbnew.FootprintLoad(str(p.lib), "Vendor_SHELL"))
    want = eagle_areas(kicad)
    off = {}
    for key in set(got) | set(want):
        a, z = got.get(key, pcbnew.SHAPE_POLY_SET()), want.get(key, pcbnew.SHAPE_POLY_SET())
        only = [pcbnew.SHAPE_POLY_SET(a), pcbnew.SHAPE_POLY_SET(z)]
        only[0].BooleanSubtract(z)
        only[1].BooleanSubtract(a)
        off[key[1:]] = round(sum(s.Area() for s in only) / max(1.0, z.Area()), 4)
    check("an area the maker keeps free of copper comes along, where KiCad's own reader has it",
          rc == 0 and len(want) == 3 and max(off.values()) < 0.02, off or err[-300:])
    check("... and a body drawn far outside the pads is said",
          "beyond the courtyard" in err and "6.00 mm" not in err, err[-300:])

    # A quarter of a ring round (0, 0), which KiCad's reader leaves out, and a line of no width.
    p.write("VCC,J1,1,\nGND,J1,2,\n", job.format("ROUND")
            + '[parts.J1]\nsymbol = "Connector_Generic:Conn_01x02"\nfootprint = "Vendor_ROUND"\n')
    rc, _said, err = p.run("make_libs.py")
    zones = [] if rc else list(pcbnew.FootprintLoad(str(p.lib), "Vendor_ROUND").Zones())
    ring = [pcbnew.VECTOR2I_MM(r * math.cos(math.radians(a)), -r * math.sin(math.radians(a)))
            for a in (1, 23, 45, 67, 89) for r in (3.8, 4.2)]
    off = [pcbnew.VECTOR2I_MM(x, y) for x, y in ((2, -2), (3.5, -3.5), (2.5, -2.5), (-2.83, -2.83), (2.83, 2.83))]
    check("a curved line keeps free what lies under the curve, not under its chord",
          len(zones) == 1 and all(zones[0].Outline().Contains(q) for q in ring)
          and not any(zones[0].Outline().Contains(q) for q in off), f"exit {rc} {len(zones)} {err[-300:]}")
    check("... and one of no width keeps nothing free, which is said",
          "the wire on layer 41 has no width" in err, err[-300:])


def area(points: list[tuple[float, float]], out: str = "", layers: str = '"F.Cu"') -> str:
    """An area of a footprint, on its front, that keeps these out. None: a zone of copper."""
    ban = "".join(f"({what} {'not_allowed' if what in out.split() else 'allowed'})"
                  for what in ("tracks", "vias", "pads", "copperpour", "footprints"))
    return (f'(zone (net 0) (net_name "") (layers {layers}) (name "antenna") (hatch edge 0.5)'
            f' (connect_pads (clearance 0)) (min_thickness 0.25) {f"(keepout {ban})" if out else ""}'
            f' (fill {"" if out else "yes "}(thermal_gap 0.5) (thermal_bridge_width 0.5))'
            f' (polygon (pts {" ".join(f"(xy {x} {y})" for x, y in points)})))')


def box(x1: float, y1: float, x2: float, y2: float) -> list[tuple[float, float]]:
    return [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]


# Six corners no turn and no mirror maps on themselves, each with a mark: an
# opening in the paste layer. Marks are pads, and pads go where the part goes.
NOTCHED = [(-6, -9), (4, -9), (4, -5), (-1, -5), (-1, -3), (-6, -3)]
SHELL = footprint("Shell", "".join(
    f'(pad "{n}" smd rect (at {x} 0) (size 0.8 0.9) (layers "F.Cu" "F.Mask" "F.Paste"))' for n, x in ((1, -2), (2, 2)))
    + "".join(f'(pad "" smd rect (at {x} {y}) (size 0.1 0.1) (layers "F.Paste"))' for x, y in NOTCHED)
    + area(NOTCHED, "tracks vias copperpour footprints"))
# Pad 3 stands in an area of its own part that no track may cross. Beside it
# are one that only pours stay out of, and a zone of copper.
WALLED = footprint("Walled", "".join(
    f'(pad "{n}" smd rect (at {x} {y}) (size 0.8 0.9) (layers "F.Cu" "F.Mask" "F.Paste"))'
    for n, x, y in ((1, -2, 0), (2, 2, 0), (3, 0, -4)))
    + area(box(-2, -5, 2, -3), "tracks vias copperpour") + area(box(-6, 2, -3, 4), "copperpour")
    + area(box(3, 2, 6, 4)))


def own_areas(td: Path) -> None:
    """The copper-free area of a part goes where the part goes: turned, and on the other side."""
    p = Project(td / "shell", "GND,U1,1,\nVCC,U1,2,\nVCC,U2,1,\nGND,U2,2,\n",
                "".join(f'[parts.{ref}]\nsymbol = "Connector_Generic:Conn_01x02"\nfootprint = "Shell"\n'
                        f'[[floorplan.place]]\nref = "{ref}"\nx = {x}\ny = 30\nrotation = {turn}\nside = "{side}"\n'
                        for ref, x, turn, side in (("U1", 25, 90, "top"), ("U2", 55, 30, "bottom")))
                + "".join(f'[[zones.pour]]\nnet = "GND"\nlayer = "{ly}"\nclearance_mm = 0.2\nmin_thickness_mm = 0.2\n'
                          for ly in ("F_Cu", "B_Cu")),
                HEAD.replace('name = "front"\n[nets', 'name = "front"\nvendor_dir = "bought"\n[nets'))
    (p.dir / "bought").mkdir()
    (p.dir / "bought" / "Shell.kicad_mod").write_text(SHELL, encoding="utf-8")
    rc, why = p.make(*FRONT, "apply_netclasses.py", "floorplan.py", "flip_sides.py", "zones.py")
    looked = {}
    for again in (0, 1):
        for script, *extra in (("add_keepouts.py",), ("fix_pad_angles.py",), ("zones.py", "--fill-only")):
            if not rc:
                rc, _said, why = p.run(script, *extra)
        if rc:
            break
        b = pcbnew.LoadBoard(str(p.board))
        for fp in b.GetFootprints():
            ref, layer = fp.GetReference(), "B.Cu" if fp.IsFlipped() else "F.Cu"
            marks = sorted((q.GetPosition().x, q.GetPosition().y) for q in fp.Pads() if not q.GetNumber())
            def rim(z):
                c = z.Outline().COutline(0)
                return sorted((c.CPoint(k).x, c.CPoint(k).y) for k in range(c.PointCount()))
            def there(z):
                have = rim(z)
                return (len(have) == len(marks)
                        and all(math.dist(a, m) < 2000 for a, m in zip(have, marks))
                        and [b.GetLayerName(ly) for ly in z.GetLayerSet().CuStack()] == [layer]
                        and z.GetDoNotAllowTracks() and z.GetDoNotAllowVias() and z.GetDoNotAllowZoneFills())
            listed = [z for z in b.Zones() if z.GetZoneName().startswith(f"KEEPOUT_{ref}_")]
            pour = next(z for z in b.Zones() if not z.GetIsRuleArea() and z.IsOnLayer(b.GetLayerID(layer)))
            # the middle of the long bar of the area, from the marks at its two ends
            def mark(x, y):
                return next(q.GetPosition() for q in fp.Pads() if not q.GetNumber()
                            and round(pcbnew.ToMM(q.GetFPRelativePosition().x), 2) == x
                            and abs(round(pcbnew.ToMM(q.GetFPRelativePosition().y), 2)) == -y)
            m1, m2 = mark(-6, -9), mark(-1, -5)
            mid = pcbnew.VECTOR2I((m1.x + m2.x) // 2, (m1.y + m2.y) // 2)
            out = fp.GetPosition() - (mid - fp.GetPosition())
            looked[ref, again] = (
                "own there" if [there(z) for z in fp.Zones()] == [True] else "own astray",
                "listed" if [there(z) and not z.GetDoNotAllowPads() and not z.GetDoNotAllowFootprints()
                             for z in listed] == [True] else "not listed",
                "bare" if not pour.HitTestFilledArea(b.GetLayerID(layer), mid, 0) else "copper in it",
                "poured" if pour.HitTestFilledArea(b.GetLayerID(layer), out, 0) else "no copper beside it")
    good = ("own there", "listed", "bare", "poured")
    check("the copper-free area of a part is where the part is, turned or on the other side",
          rc == 0 and looked == dict.fromkeys(looked, good), why[-600:] if rc else looked)
    if rc:
        return
    lands = subprocess.run([sys.executable, str(HERE / "check_lands.py"), "--board", str(p.board),
                            "--netlist", str(p.dir / "netlist.csv"), "--config", str(p.dir / "board.toml")],
                           capture_output=True, text=True)
    b = pcbnew.LoadBoard(str(p.board))
    z = next(iter(next(f for f in b.GetFootprints() if f.GetReference() == "U1").Zones()))
    z.Move(pcbnew.VECTOR2I_MM(1, 0))
    pcbnew.SaveBoard(str(p.board), b)
    rc, _said, err = p.run("check_lands.py")
    check("the check of the lands says when it is not",
          lands.returncode == 0 and rc != 0 and "U1: 1 of its 1 area(s)" in err and "U2" not in err,
          f"{lands.returncode} {rc} {lands.stderr[-300:]} {err[-300:]}")


def walled_pad(td: Path) -> None:
    """A pad that stands inside an area of its own part, where no track may go,
    is named before the router leaves it open. What the router is told of the
    parts' areas is read from its own input."""
    parts = "".join(f'[parts.{ref}]\nsymbol = "Connector_Generic:Conn_01x03"\nfootprint = "Walled"\n'
                    f'[[floorplan.place]]\nref = "{ref}"\nx = {x}\ny = 30\n' for ref, x in (("U1", 25), ("U2", 55)))
    p = Project(td / "walled", "GND,U1,1,\nVCC,U1,2,\nSIG,U1,3,\nGND,U2,1,\nVCC,U2,2,\nNC,U2,3,\nSIG,R1,1,\nGND,R1,2,\n",
                parts + f'[parts.R1]\nsymbol = "Device:R"\nfootprint = "{STOCK_R}"\n'
                '[[floorplan.place]]\nref = "R1"\nx = 40\ny = 45\n'
                '[[keepouts]]\nname = "corner"\nx1 = 1\ny1 = 1\nx2 = 6\ny2 = 6\n'
                '[[keepouts]]\nname = "no_pour"\nx1 = 10\ny1 = 1\nx2 = 16\ny2 = 6\nallow_tracks = true\nallow_vias = true\n',
                HEAD.replace('name = "front"\n[nets', 'name = "front"\nvendor_dir = "bought"\n[nets'))
    (p.dir / "bought").mkdir()
    (p.dir / "bought" / "Walled.kicad_mod").write_text(WALLED, encoding="utf-8")
    rc, why = p.make(*FRONT, "apply_netclasses.py", "floorplan.py")
    lists = []
    for _again in (0, 1):
        if not rc:
            rc, said, why = p.run("add_keepouts.py")
        if rc:
            break
        b = pcbnew.LoadBoard(str(p.board))
        lists.append(sorted(
            (z.GetZoneName(), "".join(k for k, no in (("t", z.GetDoNotAllowTracks()), ("v", z.GetDoNotAllowVias()),
                                                      ("p", z.GetDoNotAllowZoneFills())) if no),
             tuple(b.GetLayerName(ly) for ly in z.GetLayerSet().CuStack())) for z in b.Zones()))
    want = sorted([("KEEPOUT_U1_1", "tvp", ("F.Cu",)), ("KEEPOUT_U1_2", "p", ("F.Cu",)),
                   ("KEEPOUT_U2_1", "tvp", ("F.Cu",)), ("KEEPOUT_U2_2", "p", ("F.Cu",)),
                   ("KEEPOUT_corner", "tvp", ("F.Cu", "B.Cu")), ("KEEPOUT_no_pour", "p", ("F.Cu", "B.Cu"))])
    check("the board's list has each area of the parts, and what it keeps out", rc == 0
          and lists[0] == want, why[-600:] if rc else lists[0])
    check("... and a second run over areas on every layer leaves the same", rc == 0 and lists[1:] == [want],
          why[-600:] if rc else lists)
    if rc:
        return
    check("a pad in one that no track may cross is named, when its net has another pad",
          "U1: pad 3 [SIG] lies wholly in KEEPOUT_U1_1, which no track may cross, and nothing can join it" in why
          and "U2: pad" not in why and said["shut_in"] == [
              {"ref": "U1", "pad": "3", "net": "SIG", "areas": ["KEEPOUT_U1_1"], "ways": []}], why[-600:])
    check("a zone of copper in a footprint is laid where the part is, and said to make none",
          "U1: its footprint has a zone of copper of its own, and KiCad makes no copper of that" in why
          and p.run("check_lands.py")[0] == 0, why[-600:])

    dsn = p.dir / "front.dsn"
    rc, _said, why = p.run("export_dsn.py", "--out", str(dsn))
    kinds = {}
    if not rc:
        board, parts = dsn.read_text(encoding="utf-8").split("(placement", 1)
        kinds = {where: sorted(re.findall(r"\((\w*keepout) ", text)) for where, text in (("board", board), ("parts", parts))}
    # The corner is on two layers. What only keeps pours out is none of the router's business.
    check("the router is told of each area once, and of none that lets it through",
          kinds == {"board": ["keepout"] * 4, "parts": []}, why[-600:] if rc else kinds)


# A can over pad 3 that lets pours in and nothing else, on both sides. Pad 4 in
# an area that only tracks stay out of. And one on a layer few boards have.
CAN = footprint("Can", "".join(
    f'(pad "{n}" smd rect (at {x} {y}) (size 0.8 0.9) (layers "F.Cu" "F.Mask" "F.Paste"))'
    for n, x, y in ((1, -6, 0), (2, 6, 0), (3, 0, 0), (4, 0, 6)))
    + area(box(-4, -3, 4, 3), "tracks vias", '"F.Cu" "B.Cu"') + area(box(-2, 5, 2, 7), "tracks")
    + area(box(-2, -7, 2, -5), "tracks vias", '"In1.Cu"') + area(box(-3, -7, -2, -5), "vias", '"F.Cu" "In3.Cu"'))


def area_layers(td: Path) -> None:
    """A part's areas on more than one layer, and on one that this board does not have, on either side."""
    p = Project(td / "can", "VCC,U1,1,\nVCC,U1,2,\nGND,U1,3,\nSIG,U1,4,\nVCC,U2,1,\nGND,U2,2,\nSIG,U2,3,\nSIG,U2,4,\n",
                "".join(f'[parts.{ref}]\nsymbol = "Connector_Generic:Conn_01x04"\nfootprint = "Can"\n'
                        f'[[floorplan.place]]\nref = "{ref}"\nx = {x}\ny = 30\nside = "{side}"\n'
                        for ref, x, side in (("U1", 20, "top"), ("U2", 55, "bottom")))
                + "".join(f'[[zones.pour]]\nnet = "GND"\nlayer = "{ly}"\nclearance_mm = 0.2\nmin_thickness_mm = 0.2\n'
                          for ly in ("F_Cu", "B_Cu")),
                HEAD.replace('name = "front"\n[nets', 'name = "front"\nvendor_dir = "bought"\n[nets'))
    (p.dir / "bought").mkdir()
    (p.dir / "bought" / "Can.kicad_mod").write_text(CAN, encoding="utf-8")
    rc, why = p.make(*FRONT, "apply_netclasses.py", "floorplan.py", "flip_sides.py", "zones.py", "add_keepouts.py")
    have = [] if rc else sorted(
        (z.GetZoneName(), "".join(k for k, no in (("t", z.GetDoNotAllowTracks()), ("v", z.GetDoNotAllowVias()),
                                                  ("p", z.GetDoNotAllowZoneFills())) if no),
         " ".join(pcbnew.LayerName(ly) for ly in z.GetLayerSet().CuStack()))
        for z in pcbnew.LoadBoard(str(p.board)).Zones() if z.GetIsRuleArea())
    want = [("KEEPOUT_U1_1", "tv", "F.Cu B.Cu"), ("KEEPOUT_U1_2", "t", "F.Cu"), ("KEEPOUT_U1_3", "v", "F.Cu"),
            ("KEEPOUT_U2_1", "tv", "F.Cu B.Cu"), ("KEEPOUT_U2_2", "t", "B.Cu"), ("KEEPOUT_U2_3", "v", "B.Cu")]
    check("the areas of a part are on their own layers, and on the other side on the opposite ones", have == want,
          why[-900:] if rc else have)
    if rc:
        return
    rc, said, why = p.run("add_keepouts.py")
    check("... and each pad that no track may reach is named", rc == 0 and sorted(
        (c["ref"], c["pad"], c["net"], *c["areas"]) for c in said["shut_in"]) == [
            ("U1", "3", "GND", "KEEPOUT_U1_1"), ("U1", "4", "SIG", "KEEPOUT_U1_2"),
            ("U2", "3", "SIG", "KEEPOUT_U2_1"), ("U2", "4", "SIG", "KEEPOUT_U2_2")], (why[-900:], said))
    check("... with what may still join it", re.findall(r"pad (\d) .*, and only (.*) can join it", why)
          == [("3", POUR), ("4", f"{POUR} or {VIA}")] * 2, why[-900:])
    check("... and where that is set", [f"That is set in a copy of {ref}'s footprint in [libs] vendor_dir" in why
                                        for ref in ("U1", "U2", "U3")] == [True, True, False], why[-900:])
    rc, _said, why = p.run("check_lands.py")
    check("an area on an inner layer keeps nothing out of a board without one, on either side", rc == 0, why[-600:])
    dsn = p.dir / "front.dsn"
    rc, _said, why = p.run("export_dsn.py", "--out", str(dsn))
    board, parts = dsn.read_text(encoding="utf-8").split("(placement", 1) if rc == 0 else ("", "")
    told = [sorted(re.findall(r"\((\w*keepout) ", text)) for text in (board, parts)]
    check("... and the router is told of the board's list alone",
          told == [["keepout"] * 4 + ["via_keepout"] * 2 + ["wire_keepout"] * 2, []], why[-600:] if rc else told)


POUR, VIA = "a pour of its net", "a via in the pad (once [route] allow_via_in_pad names it)"
# Pads of 1 x 1 mm, each with areas over it: from where to where beside its middle,
# on which side, and what may pass. None: it can be reached. Else what may join it.
SHUT = {
    "WHOLE": ([(-1, 1, "F", "")], []),
    "STRIP": ([(-1, 0.3, "F", "")], None),                          # 0.2 mm of it is outside
    "HAIR": ([(-1, 0.45, "F", "")], []),                            # and 0.05 mm, which is no track's width
    "TWO": ([(-1, 0, "F", ""), (0, 1, "F", "")], []),
    "ONE_LETS_POURS": ([(-1, 1, "F", "pours"), (-1, 1, "F", "tracks vias")], []),
    "ONLY_TRACKS": ([(-1, 1, "F", "pours vias")], [POUR, VIA]),
    "MAY_HOLD_ONE": ([(-1, 1, "F", "vias")], ["a via in the pad"]),  # by allow_via_in_pad
    "NEVER_ONE": ([(-1, 1, "F", "pours vias")], [POUR]),            # by no_via_pads
    "NO_VIA_BEHIND": ([(-1, 1, "F", "pours vias"), (-1, 1, "B", "tracks pours")], [POUR]),
    "THROUGH": ([(-1, 1, "F", "pours"), (-1, 1, "B", "")], [POUR]),
    "THROUGH_BACK_OPEN": ([(-1, 1, "F", "")], None),
    "OTHER_SIDE": ([(-1, 1, "F", ""), (-1, 1, "B", ""), (-1, 1, "F", "tracks")], []),
    "LONE": ([(-1, 1, "F", "")], None),                             # nothing to join it to
    "COPPER_BESIDE": ([(1, 3, "F", "")], []),                       # drawn 2 mm beside the pad's place
    "PLACE_ALONE": ([(-1, 1, "F", "")], None),
    "TOUCHES": ([(-1, 0.6, "F", "")], None),                        # an open pad of its net
    "TWO_SHAPES": ([(-1, 2, "F", "")], None),                       # of one pad, and no other on the net
    "ONE_OF_TWO": ([(-1, 0.5, "F", "pours"), (0.4, 2, "F", "")], [POUR]),   # and what joins that joins both
}


def shut_pads(td: Path) -> None:
    """A pad is shut in when the areas together leave none of its copper to a track, and only then."""
    b, areas = TestBoard(110, 60), ('[route]\nallow_via_in_pad = ["U1.MAY_HOLD_ONE"]\nno_via_pads = ["U1.NEVER_ONE"]\n'
                                    '[keepouts_from_pad_clearance]\nenabled = true\n')
    pads, others = [], []
    for i, (net, (over, _want)) in enumerate(SHUT.items()):
        x = 5 + 5.5 * i
        pads.append((net, x - 40, 10, 1.0, 1.0, net, *((0.5,) if net.startswith("THROUGH") else ())))
        others += [] if net in ("LONE", "TWO_SHAPES") else [("1", x - 40, -10, 1.0, 1.0, net)]
        areas += "".join(
            f'[[keepouts]]\nname = "{net}{k}"\nx1 = {x + x1}\ny1 = 39\nx2 = {x + x2}\ny2 = 41\nlayers = ["{side}_Cu"]\n'
            + "".join(f"allow_{what} = true\n" for what in may.split()) for k, (x1, x2, side, may) in enumerate(over))
        if net in ("TOUCHES", "TWO_SHAPES", "ONE_OF_TWO"):
            pads.append(("T2" if net == "TOUCHES" else net, x + 0.9 - 40, 10, 1.0, 1.0, net))
    part = b.part("U1", 40, 30, pads)
    b.part("U2", 40, 30, others)
    for pad in part.Pads():
        if pad.GetNumber() in ("COPPER_BESIDE", "PLACE_ALONE"):
            pad.SetOffset(pcbnew.F_Cu, pcbnew.VECTOR2I_MM(2, 0))
    # A square on its corner, all of it in one area. Another lies in the corner of its box.
    b.part("U3", 10, 50, [("1", 0, 0, 1.0, 1.0, "TURNED")], rot=45)
    areas += "".join(f'[[keepouts]]\nname = "{name}"\nx1 = {x1}\ny1 = {y1}\nx2 = 11\ny2 = 51\nlayers = ["F_Cu"]\n'
                     for name, x1, y1 in (("all of it", 9, 49), ("beside it", 10.5, 50.5)))
    # A pad in the ring round a hole that wants 2 mm to all copper.
    hole = b.part("U4", 20, 50, [("1", 2.5, 0, 1.0, 1.0, "RINGED"), ("", 0, 0, 3.0, 3.0, "", 3.0)])
    next(pad for pad in hole.Pads() if pad.HasHole()).SetLocalClearance(pcbnew.FromMM(2))
    b.part("U5", 30, 50, [("1", 0, 0, 1.0, 1.0, "TURNED"), ("2", 3, 0, 1.0, 1.0, "RINGED")])
    p = Project(td / "shut", "GND,R1,1,\nGND,R1,2,\n", areas)
    b.save(p.board)
    rc, said, why = p.run("add_keepouts.py")
    got = {c["net"]: c for c in said.get("shut_in") or []}
    for net, (_over, want) in SHUT.items():
        ways = got.get(net, {}).get("ways")
        check(f"a pad under areas: {net}", rc == 0 and ways == want, (ways, why[-300:] if rc else ""))
    check("... and no other pad is named, nor one of them twice", rc == 0 and len(said["shut_in"]) == len(got)
          and not got.keys() - SHUT.keys() - {"TURNED", "RINGED"}, said.get("shut_in"))
    for net, want in (("TWO", ["KEEPOUT_TWO0", "KEEPOUT_TWO1"]), ("OTHER_SIDE", ["KEEPOUT_OTHER_SIDE0"]),
                      ("ONE_OF_TWO", ["KEEPOUT_ONE_OF_TWO0", "KEEPOUT_ONE_OF_TWO1"]),
                      ("TURNED", ["KEEPOUT_all of it"]), ("RINGED", ["KEEPOUT_PAD_RING"])):
        areas = got.get(net, {}).get("areas")
        check(f"... with every area it lies in, and no other: {net}", areas == want and re.search(
            rf"pad \w+ \[{net}\] lies wholly in {' and '.join(want)}, ", why) is not None, (areas, why[-900:] if rc else ""))
    check("... and where a ring's size is set", "That is set in [keepouts_from_pad_clearance]" in why, why[-900:])


def number_names(td: Path) -> None:
    """The names _netlist.py refuses as numbers are those KiCad cannot read
    where no quotes stand round them, as in the boards kicad_tools writes."""
    import _netlist
    names = ["5", "+5", "-3", "1.2", ".5", "5.", "1e3", "1.2E-3",
             "1_1", "10_3", "0x10", "0xSEL", "1e", "1e3V", "5V", "1.2.3", "NaN", "INF"]
    wrong = []
    for net in names:
        b = TestBoard(20, 20)
        b.part("R1", 10, 10, [("1", -1, 0, 0.6, 0.6, net), ("2", 1, 0, 0.6, 0.6, "GND")])
        path = b.save(td / "number.kicad_pcb")
        path.write_text(path.read_text(encoding="utf-8").replace(f'(net "{net}")', f"(net {net})"), encoding="utf-8")
        back = pcbnew.LoadBoard(str(path))
        read = back is not None and net in {q.GetNetname() for f in back.GetFootprints() for q in f.Pads()}
        if read is bool(_netlist._NUMBER.fullmatch(net)):
            wrong.append((net, "read" if read else "not read"))
    check("the names refused as numbers are the ones KiCad cannot read", not wrong, wrong)


# --------------------------------------------------------------------------
# net classes, marks, placement
# --------------------------------------------------------------------------

READ_CLASSES = """
import sys, pcbnew
b = pcbnew.LoadBoard(sys.argv[1])
d = b.GetDesignSettings().m_NetSettings.GetDefaultNetclass()
print("CLASS", "Default", pcbnew.ToMM(d.GetTrackWidth()), pcbnew.ToMM(d.GetClearance()))
for name, net in b.GetNetsByName().items():
    c = net.GetNetClassSlow()
    print("CLASS", name, pcbnew.ToMM(c.GetTrackWidth()), pcbnew.ToMM(c.GetClearance()))
"""


def read_classes(p: Project) -> dict[str, tuple[float, float]]:
    """{net: (track width, clearance)} as KiCad has them, in a process of its
    own: pcbnew keeps the first project it opens."""
    out = subprocess.run([sys.executable, "-c", READ_CLASSES, str(p.board)], capture_output=True, text=True)
    return {w[1]: (float(w[2]), float(w[3])) for w in (ln.split() for ln in out.stdout.splitlines())
            if w[:1] == ["CLASS"] and len(w) == 4}


def classes(td: Path) -> None:
    """KiCad reads a class's pattern as a name with wildcards and as an
    expression, both. `D+` also took a net called D."""
    p = Project(td / "classes", "D+,R1,1,\nD,R1,2,\nD+,R2,1,\nVCC,R2,2,\nVCC,R3,1,\nV1.8,R3,2,\n"
                                "V1_8,R4,1,\nD,R4,2,\nV1.8,R5,1,\nV1_8,R5,2,\n",
                '[route]\ntrack_width_mm = 0.22\nclearance_mm = 0.17\n[[part_rules]]\nprefix = "R"\n'
                f'symbol = "Device:R"\nfootprint = "{STOCK_R}"\n',
                HEAD.replace('patterns = ["VCC"]', 'patterns = ["VCC", "D+", "V1.8"]'))
    rc, why = p.make(*FRONT, "apply_netclasses.py")
    got = {} if rc else read_classes(p)
    power, signal = (0.4, 0.17), (0.22, 0.17)
    want = {"Default": signal, "VCC": power, "D+": power, "V1.8": power, "D": signal, "V1_8": signal}
    check("each net has its own class in KiCad, and no other net's", rc == 0 and got == want, why or got)

    # Every sign that means something in a pattern, each net beside the one it
    # took along. board.toml has wildcards too, so `VDD?` there is the net VDD*.
    # A `|` is not among them: the netlist's reader refuses it, for the router.
    odd = {"VDD*": "VDD_CORE", "V+*": "V+AB", "V{2}": "VV", "D[0]": "D0",
           "V(1)": "V1", "A.1": "AX1", "~{RST}": "RST", "V^2": "V2", "B\\1": "B1"}
    b = TestBoard(40, 30)
    b.part("J1", 20, 15, [(str(n), n * 0.8 - 8.4, 0, 0.5, 1, net)
                          for n, net in enumerate([*odd, *odd.values()], 1)])
    p = Project(td / "odd", "", "[route]\ntrack_width_mm = 0.22\nclearance_mm = 0.17\n",
                HEAD.replace('["VCC"]', json.dumps([net.replace("*", "?") for net in odd])))
    b.save(p.board)
    rc, _said, err = p.run("apply_netclasses.py")
    got = read_classes(p)
    want = {"Default": signal, **dict.fromkeys(odd, power), **dict.fromkeys(odd.values(), signal)}
    check("... and none is lost or taken along for a sign in its name", rc == 0 and got == want,
          err[-300:] if rc else {k: v for k, v in got.items() if v != want.get(k)})


def marks(td: Path) -> None:
    """Fiducials on the back alone, which a board assembled on that side needs."""
    b = TestBoard(40, 30)
    b.part("U1", 20, 15, [("1", -1, 0, 0.6, 0.3, "VCC"), ("2", 1, 0, 0.6, 0.3, "GND")], side="B")
    p = Project(td / "marks", "VCC,U1,1,\nGND,U1,2,\n",
                "[fiducials]\nbottom_positions = [[4, 4], [36, 4], [4, 26]]\n",
                HEAD.replace("= 80", "= 40").replace("= 60", "= 30"))
    b.save(p.board)
    rc, _said, err = p.run("add_fiducials.py")
    board = pcbnew.LoadBoard(str(p.board))
    on = [(q.IsOnLayer(pcbnew.F_Cu), q.IsOnLayer(pcbnew.B_Cu))
          for f in board.GetFootprints() if f.GetReference() != "U1" for q in f.Pads()]
    check("marks can be on the bottom alone", rc == 0 and on == [(False, True)] * 3,
          f"exit {rc} {on} {err[-300:]}")


def calm(td: Path) -> None:
    """A layout with nothing wrong with it. The tool that counts conflicts
    prints no total then, and the build took that for a count it cannot read."""
    p = Project(td / "calm", TWO + "VCC,R2,1,\nGND,R2,2,\n",
                R_ONLY.format(footprint=STOCK_R)
                + f'[parts.R2]\nsymbol = "Device:R"\nfootprint = "{STOCK_R}"\n'
                + '[[floorplan.place]]\nref = "R1"\nx = 20\ny = 30\n')
    rc, why = p.make(*FRONT, "floorplan.py")
    rc, said, err = p.run("place.py", "--rounds", "1") if rc == 0 else (rc, {}, why)
    check("a placement without a conflict is one with 0 conflicts",
          rc == 0 and said.get("best_conflicts") == 0, f"exit {rc} {said} {err[-400:]}")


# --------------------------------------------------------------------------
# the checks that hold the board to the library and the fab
# --------------------------------------------------------------------------


def twins(td: Path) -> None:
    """The pads of a part whose library file is gone were compared with
    nothing, and that was a pass."""
    p = Project(td / "twins", TWO + "VCC,R2,1,\nGND,R2,2,\n",
                R_ONLY.format(footprint=STOCK_R) + '[parts.R2]\nsymbol = "Device:R"\n'
                'footprint = "Resistor_SMD:R_0402_1005Metric"\n')
    rc, why = p.make(*FRONT)
    ok = [p.run("check_lands.py")[0], p.run("fix_pad_angles.py", "--check")[0]] if rc == 0 else why
    check("a board fresh from its library agrees with it", ok == [0, 0], ok)
    if rc:
        return
    fresh = p.board.read_bytes()
    for what, how in (("mask margin", lambda q: q.SetLocalSolderMaskMargin(pcbnew.FromMM(-0.5))),
                      ("paste ratio", lambda q: q.SetLocalSolderPasteMarginRatio(-0.4))):
        b = pcbnew.LoadBoard(str(p.board))
        how(list(b.FindFootprintByReference("R1").Pads())[0])
        pcbnew.SaveBoard(str(p.board), b)
        rc, _said, err = p.run("check_lands.py")
        check(f"a pad with another {what} than the library's fails", rc == 1 and what in err,
              f"exit {rc} {err[-300:]}")
        p.board.write_bytes(fresh)
    (p.lib / "R_0603_1608Metric.kicad_mod").unlink()
    (p.lib / "Other.kicad_mod").write_text(footprint("Other"), encoding="utf-8")
    for script, extra in (("check_lands.py", ()), ("fix_pad_angles.py", ("--check",))):
        rc, _said, err = p.run(script, *extra)
        bad = [ln for ln in err.splitlines() if "FAIL" in ln]
        check(f"{script}: a part with no library file fails, by name",
              rc != 0 and any("R1" in ln for ln in bad) and not any("R2" in ln for ln in bad),
              f"exit {rc} {err[-300:]}")


def margins(td: Path) -> None:
    """One number in KiCad's board setup changes every opening in the mask and
    the stencil. The build takes it from board.toml, and a board that has another
    fails check_lands."""
    asked = "layers = {}\nmask_margin_mm = 0.05\npaste_margin_mm = -0.02\npaste_margin_ratio = -0.1\n"
    for layers in (2, 6):
        p = Project(td / f"margins{layers}", TWO, R_ONLY.format(footprint=STOCK_R),
                    HEAD.replace("layers = 2\n", asked.format(layers)))
        rc, why = p.make(*FRONT)
        said = p.run("check_lands.py")[0] if rc == 0 else why
        pad = next(iter(pcbnew.LoadBoard(str(p.board)).FindFootprintByReference("R1").Pads())) if rc == 0 else None
        got = [round(pcbnew.ToMM(v), 3) for v in
               (pad.GetSize(pcbnew.F_Cu).x, pad.GetSolderMaskExpansion(pcbnew.F_Mask),
                pad.GetSolderPasteMargin(pcbnew.F_Paste).x)] if pad else []
        check(f"board.toml sets the mask and paste margins of a board with {layers} layers",
              said == 0 and got == [0.8, 0.05, -0.1], f"{got} {said}")
    if rc:
        return
    p.write(TWO, R_ONLY.format(footprint=STOCK_R))
    rc, _said, err = p.run("check_lands.py")
    check("margins that board.toml does not have fail", rc == 1 and all(
        s in err for s in ("the board: mask_margin_mm is 0.05 in its board setup and 0 in [build]",
                           "paste_margin_mm is -0.02 ", "paste_margin_ratio is -0.1 ")), err[-500:])
    p.write(TWO, R_ONLY.format(footprint=STOCK_R), HEAD.replace("layers = 2\n", asked.format(2).replace("0.1", "10")))
    rc, why = p.make(*FRONT)
    check("a ratio that takes the whole pad away is refused", rc != 0 and "5 % off is -0.05" in why, why)


def limits(td: Path) -> None:
    """The fab's limits on a board that breaks four of them in one place each."""
    b = TestBoard(40, 30)
    b.part("J1", 10, 15, [("1", 0, 0, 1.7, 1.7, "VCC", 1.0), ("2", 0, 2.54, 1.2, 1.2, "GND", 1.0)])
    b.via("GND", 20, 15)
    b.via("GND", 20.35, 15)
    b.track("VCC", "F.Cu", [(25, 10), (35, 10)], 0.07)
    p = Project(td / "limits", "VCC,J1,1,\nGND,J1,2,\n", "",
                HEAD.replace("= 80", "= 40").replace("= 60", "= 30"))
    b.save(p.board, clearance=0.05)
    rc, said, err = p.run("fab_limits.py")
    text = "\n".join(said.get("failures") or [])
    check("two vias drilled into each other", rc == 1 and "hole_to_hole: holes of a GND via" in text, text)
    check("a track the fab cannot etch", "track: net VCC" in text and "0.07 mm" in text, text)
    check("a pad with too thin a ring", "pth_ring: J1.2" in text and "J1.1" not in text, text)
    check("a class DRC would pass and the fab would not", "0.05" in text and "Default" in text, text)
    check("and nothing else", len(said.get("failures") or []) == 4, text or err[-300:])

    ledger = "".join(f'[[fab.limits.accept]]\ncheck = "{c}"\nmatch = "{m}"\nreason = "a test board"\n'
                     for c, m in (("hole_to_hole", "a GND via"), ("track", "net VCC"),
                                  ("pth_ring", "J1.2"), ("npth", "J1.2")))
    p.write("VCC,J1,1,\nGND,J1,2,\n", ledger, HEAD.replace("= 80", "= 40").replace("= 60", "= 30"))
    rc, said, _err = p.run("fab_limits.py")
    left = said.get("failures") or []
    check("an accepted one is let through by its own entry, and an entry for nothing is not",
          rc == 1 and len(left) == 2 and any("Default" in f for f in left)
          and any("npth / 'J1.2' matched nothing" in f for f in left), left)


def rings(td: Path) -> None:
    """What the fab's limits are measured on: the hole where it sits in its
    pad, a slot along its length, a pad that sets its own clearance."""
    b = TestBoard(40, 30)
    j1 = b.part("J1", 10, 15, [("1", 0, 0, 1.6, 1.6, "VCC", 0.9), ("2", 3, 0, 1.6, 1.6, "GND", 0.9),
                               ("3", 6, 0, 1.36, 1.36, "GND", 1.0)])
    for pad in j1.Pads():
        pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
        if pad.GetNumber() == "1":
            pad.SetOffset(pcbnew.VECTOR2I(pcbnew.FromMM(0.3), 0))
    # A slot 2 mm long, turned a quarter with its part, so that it lies along
    # X, and one that points 30 degrees to the left of straight up.
    for ref, x, y, rot in (("J2", 30, 15, 90), ("J3", 10, 23, 30)):
        for pad in b.part(ref, x, y, [("1", 0, 0, 1.2, 2.6, "VCC", 0.6)], rot=rot).Pads():
            pad.SetDrillShape(pcbnew.PAD_DRILL_SHAPE_OBLONG)
            pad.SetDrillSize(pcbnew.VECTOR2I(pcbnew.FromMM(0.6), pcbnew.FromMM(2.0)))
    b.via("GND", 31.25, 15)             # 0.1 mm past its end
    b.via("GND", 30, 16.25)             # and where its end would be, were it along Y
    b.via("GND", 9.375, 24.0825)        # past the end of the other
    b.via("GND", 10.625, 24.0825)       # and where that would be, were it turned the other way
    b.via("GND", 20, 5, 0.4, 0.35)
    b.part("U1", 20, 22, [("1", -1, 0, 0.6, 0.3, "VCC"), ("2", 1, 0, 0.6, 0.3, "GND")]) \
        .SetLocalClearance(pcbnew.FromMM(0.02))
    p = Project(td / "rings", "VCC,J1,1,\nGND,J1,2,\n", "",
                HEAD.replace("= 80", "= 40").replace("= 60", "= 30"))
    for floor, want in ((0.0, ["hole_to_hole", "hole_to_hole", "pth_ring", "spacing", "via"]),
                        (0.1, ["hole_to_hole", "hole_to_hole", "pth_ring", "via"])):
        b.save(p.board, rules={"min_clearance": floor})
        _rc, said, err = p.run("fab_limits.py")
        got = sorted(said.get("failures") or [])
        text = "\n".join(got)
        check(f"five faults and nothing else, or four with a floor for DRC ({floor:g})",
              [f.split(":")[0] for f in got] == want, text or err[-400:])
        check("... the ring where the hole is off its middle", "pth_ring: J1.1 annular ring 0.05" in text, text)
        check("... the hole past the end of each slot, by the slot's name",
              all(any(ref in f and "0.100 mm apart" in f and at in f for f in got)
                  for ref, at in (("J2.1", ""), ("J3.1", "at (9.38, 24.08)"))), text)
        check("... the limit of a via that is broken, and its place",
              "1 via(s) 0.4/0.35 mm" in text and "ring 0.025 mm (minimum 0.05)" in text
              and "diameter" not in text and "at (20.00, 5.00)" in text, text)
        check("... the part whose pads set their own clearance", ("U1: 2 pad(s)" in text) == (not floor), text)


CASES = (stock, metal_pad, undriven, two_outputs, values, libraries, eagle, own_areas, walled_pad, area_layers,
         shut_pads, number_names, exported, classes, marks, calm, twins, margins, limits, rings)


def main() -> int:
    only = sys.argv[1:]                     # names of cases, to run just those
    with tempfile.TemporaryDirectory() as td:
        for case in (c for c in CASES if not only or c.__name__ in only):
            try:
                case(Path(td))
            except Exception as exc:        # noqa: BLE001 -- the other cases still run
                check(f"{case.__name__} ran to its end", False, repr(exc))
    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
