#!/usr/bin/env python3
"""board.toml and netlist.csv held to each other, to the board and to the last
build (check_config.py, _inputs.py, snapshot.py).

    python3 scripts/build/test_config.py

No KiCad: a small board is written here as text. Each case is a slip that used
to pass every gate.
"""

from __future__ import annotations

import copy
import json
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
        bad, notes = cc.check_files(cfg, here or Path(td), _netlist.parse(netlist))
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
        bad, notes = cc.check_files(cfg, toml.parent, _netlist.load(toml.parent / "netlist.csv"))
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
    one("...and that entry fails once the net has two pins", "has 3 pins now",
        add("netlist.accept", {"net": "SDA_3V3", "reason": "r"}))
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

    caps = "".join(f"G_ND,C{i},2,,,\nVCC,C{i},1,,,\n" for i in (1, 2))
    part = lambda c: c["part_rules"].append({"prefix": "C", "symbol": "Device:C", "footprint": "C_0603"})  # noqa: E731
    one("one name in two spellings is two nets, however many pins they have",
        "GND (U1.1 and 2 more, line 2) and G_ND (C1.2 and 1 more, line 11): one name spelled 2 ways",
        part, netlist=NETLIST + caps)
    ok = add("netlist.accept", {"net": "G_ND", "reason": "the quiet side of L1"})
    bad, notes = files(lambda c: (part(c), ok(c)), NETLIST + caps)
    check("... unless the file says why they are apart", not bad and "the quiet side of L1" in notes, bad)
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

    one("an outline that is not the board that is made", "[build] makes a board of 50 x 40 mm, and [frame] "
        "outline_bbox says 50 x 42", put("frame.outline_bbox", [0, 0, 50, 42]))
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
        bom = here / "bom.csv"
        jlc = put("fab.jlc", {"bom_csv": "bom.csv"})
        one("a BOM that is not there", "[fab.jlc] bom_csv names bom.csv, which is not there", jlc, here=here)
        bom.write_text("Comment,Designator,Footprint\nchip,U1,SO8\nconn,J1,JST\n")
        one("a part the BOM forgot", "bom.csv does not have R1", jlc, here=here)
        bom.write_text("Comment,Designator,Footprint\nchip,U1,SO8\nconn,J1,JST\n10k,\"R1\",0603\n")
        check("a BOM with every part passes", files(jlc, here=here)[0] == "")
        one("a part not to be fitted, in the BOM", "bom.csv lists R1, which board.toml marks dnp",
            lambda c: (jlc(c), put("parts.R1", {"dnp": True})(c)), here=here)
        both = {"bom_csv": "bom.csv", "not_assembled": [{"ref": "R1", "reason": "fitted by hand"}]}
        bom.write_text("Comment,Designator,Footprint\nchip,U1,SO8\nconn,J1,JST\n")
        check("a part fitted by hand need not be in it", files(put("fab.jlc", both), here=here)[0] == "")
        one("a script that is not there", "[hooks] post_route names tidy.py, which is not there",
            put("hooks.post_route", ["tidy.py", "echo {board}"]), here=here)
        one("... nor one that is given arguments", "[hooks] pre_snapshot names {board_dir}/tools/rf.py, which",
            put("hooks.pre_snapshot", ["python3 {board_dir}/tools/rf.py --board {board} notes.py"]), here=here)
        (here / "there.sh").write_text("true\n")
        check("a command the shell has to read is left to the shell", files(put("hooks.pre_snapshot", [
            "cd tools && python3 rf.py", "sh there.sh gone.py", "{python} $TOOL.py"]), here=here)[0] == "")

        bom.write_text("Comment,Designator,Footprint\nchip,U1,SO8\nconn,J1,JST\n10k,\"R1,R7\",0603\nscrew,H1,\n")
        one("a line for a part this board does not have", "bom.csv lists R7, and netlist.csv has no such part",
            jlc, here=here)
        check("... which a script of the board's own may add", files(lambda c: (
            jlc(c), put("hooks.pre_snapshot", "add-part {board}")(c)), here=here)[0] == "")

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


class Job:
    """A board folder, and the two steps that frame a build."""

    def __init__(self, td: str):
        self.dir = Path(td)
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
                            "--netlist", str(self.dir / "netlist.csv"), *more], capture_output=True, text=True)
        return p.returncode, p.stderr + p.stdout

    def step(self, stage: str) -> tuple[int, str]:
        return self.run("snapshot.py", "--stage", stage, "--board", str(self.pcb), "--snapshot", str(self.snap))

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
        rc, out = j.step("end")
        check("a build that ends keeps its board", rc == 0 and j.snap.read_text() == j.pcb.read_text(), out)
        rc, out = j.gate()
        check("the board of the last build passes", rc == 0 and "nothing tells" not in out, out)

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
        check("a setting of the board's own script is noted", rc == 0 and "mine changed since" in out, out)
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
        j.step("begin")
        j.step("end")
        check("a board with footprints of its own passes", j.gate()[0] == 0, j.gate()[1])
        for name, counts in own.items():
            (j.dir / name).write_text("2")
            rc, out = j.gate()
            check(f"{name} edited after the build " + ("fails" if counts else "is nothing to it"),
                  (rc == 1 and f"{name} changed" in out) if counts else rc == 0, out)
            (j.dir / name).write_text("1")
        j.toml(HOOK)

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
    """What a build reads of the board's own beside board.toml, netlist.csv and
    the footprints: what its scripts lead to, its symbols, its BOM."""
    things = {      # name: (text, is the board made from it)
        "rf.py": ('import json, geo.arcs\nprint(cfg["mine"])\n', True),
        "shapes.py": ("x = 1\n", True),
        "geo/__init__.py": ("", True),
        "geo/arcs.py": ("import shapes\nfrom . import turns\n", True),
        "geo/turns.py": ("x = 1\n", True),
        "geo/unused.py": ("x = 1\n", False),
        "tools/late.sh": ("cd tools && python3 text.py\npython3 marks.py\n", True),
        "tools/text.py": ('run(["python3", "tools/last.py"])\n', True),
        "tools/last.py": ("x = 1\n", True),
        "marks.py": ("x = 1\n", True),
        "tools/after.py": ("x = 1\n", False),
        "syms/own.kicad_sym": ("1", True),
        "syms/other.kicad_sym": ("1", False),
    }
    toml = ('[hooks]\npre_snapshot = ["{python} {board_dir}/rf.py --board {board}", "sh tools/late.sh"]\n'
            'post_route = "tools/after.py"\nreads = ["mine", "yours"]\n[mine]\nx = 1\n[yours]\nx = 1\n'
            '[libs]\nname = "b"\nsymbol_dirs = ["syms"]\n[schematic]\nbom = "bom.csv"\n')
    with tempfile.TemporaryDirectory() as td:
        j = Job(td)
        for d in ("geo", "tools", "syms"):
            (j.dir / d).mkdir()

        def write(name: str, text: str) -> None:
            (j.dir / name).write_text(text)

        def settings(text: str) -> None:
            j.toml(text)
            write("board.toml", (j.dir / "board.toml").read_text().replace(
                "[parts.U1]\n", '[parts.U1]\nsymbol = "own:CHIP"\n'))

        for name, (text, _counts) in things.items():
            write(name, text)
        write("bom.csv", "Comment,Designator\n10k,R1\nchip,U1\n")
        settings(toml)
        j.step("begin")
        j.step("end")
        rc, out = j.gate()
        check("a board with scripts, symbols and a BOM of its own passes", rc == 0 and "the BOM says" not in out, out)
        for name, (text, counts) in things.items():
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
        settings(toml.replace("[mine]\nx = 1", "[mine]\nx = 2"))
        rc, out = j.gate()
        check("a setting that a pre_snapshot script names fails", rc == 1
              and "mine changed, which a pre_snapshot script reads" in out, out)
        settings(toml.replace("[yours]\nx = 1", "[yours]\nx = 2"))
        rc, out = j.gate()
        check("... and one that no such script names is noted", rc == 0
              and "yours changed since the build. No pre_snapshot script names it" in out, out)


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
    own_things()
    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
