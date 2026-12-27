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
import json
import os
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
</packages></library></drawing></eagle>
"""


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
    odd = {"VDD*": "VDD_CORE", "V+*": "V+AB", "VIN|VOUT": "VIN_SENSE", "V{2}": "VV", "D[0]": "D0",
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
    (p.lib / "R_0603_1608Metric.kicad_mod").unlink()
    (p.lib / "Other.kicad_mod").write_text(footprint("Other"), encoding="utf-8")
    for script, extra in (("check_lands.py", ()), ("fix_pad_angles.py", ("--check",))):
        rc, _said, err = p.run(script, *extra)
        bad = [ln for ln in err.splitlines() if "FAIL" in ln]
        check(f"{script}: a part with no library file fails, by name",
              rc != 0 and any("R1" in ln for ln in bad) and not any("R2" in ln for ln in bad),
              f"exit {rc} {err[-300:]}")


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


CASES = (stock, metal_pad, libraries, eagle, classes, marks, calm, twins, limits, rings)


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
