#!/usr/bin/env python3
"""The gates and the export, on small boards that are wrong in one place.

    ./run.sh python3 scripts/build/test_gates.py      (needs pcbnew and kicad-cli)

Each fault here once passed with every gate green. Beside each stands the same
board without it, since a gate that fails everything also catches the fault.
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import pcbnew
except ImportError:
    print("SKIP  the gates on real boards: no pcbnew here (run under ./run.sh)")
    raise SystemExit(0)
sys.path.insert(0, str(HERE.parent))
import drc_sample  # noqa: E402
import validate_gerbers  # noqa: E402
from _testboard import TestBoard, at, run  # noqa: E402

failures: list[str] = []
SIZE = "[build]\nwidth_mm = 40\nheight_mm = 30\nlayers = 2\n"


def check(name: str, cond: bool, detail: object = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


# --------------------------------------------------------------------------
# DRC
# --------------------------------------------------------------------------

def severities(td: Path) -> None:
    """drc_sample's two lists are KiCad's, and go stale when KiCad's change."""
    pcbnew.BOARD().Save(str(td / "empty.kicad_pcb"))
    ds = json.loads((td / "empty.kicad_pro").read_text(encoding="utf-8"))["board"]["design_settings"]
    for name, want, ours in (("error", "error", drc_sample.ERRORS),
                             ("not looked for", "ignore", drc_sample.NOT_LOOKED_FOR)):
        kicads = {k for k, v in ds["rule_severities"].items() if v == want}
        check(f"what KiCad ships as {name} is what the gate takes for it", kicads == ours,
              sorted(kicads ^ ours))


def bare() -> TestBoard:
    """A board with one part, joined to nothing: a parts list has a row."""
    b = TestBoard()
    b.part("R1", 5, 25, [("1", 0, 0, 1, 1, "ALONE")])
    return b


def drc(td: Path) -> None:
    """A gap of 0.05 mm under a rule of 0.15, and the ways to keep DRC quiet about it."""
    def judge(name: str, gap: float, severity: dict | None = None, rule: str = "",
              toml: str = "") -> tuple[int, dict, str]:
        b = bare()
        b.track("A", "F.Cu", [(10, 10), (20, 10)], 0.2)
        b.track("B", "F.Cu", [(10, 10.2 + gap), (20, 10.2 + gap)], 0.2)
        path = b.save(td / f"{name}.kicad_pcb")
        pro = path.with_suffix(".kicad_pro")
        doc = json.loads(pro.read_text(encoding="utf-8"))
        doc["board"]["design_settings"].setdefault("rule_severities", {}).update(severity or {})
        pro.write_text(json.dumps(doc), encoding="utf-8")
        if rule:
            path.with_suffix(".kicad_dru").write_text(f"(version 1)\n{rule}\n", encoding="utf-8")
        return run("drc_sample.py", path, SIZE + "[drc]\nparity = false\n" + toml, "--runs", "1")

    rc, said, err = judge("good", 0.2)
    check("two tracks at a fair distance pass DRC", rc == 0, f"exit {rc} {err[-400:]}")
    rc, said, err = judge("near", 0.05)
    check("two that are too near fail", rc == 1 and "clearance" in err, f"exit {rc} {err[-400:]}")
    rc, said, err = judge("warning", 0.05, {"clearance": "warning"})
    check("... also where the project calls it a warning", rc == 1, f"exit {rc} {err[-400:]}")
    rc, said, err = judge("ignore", 0.05, {"clearance": "ignore"})
    check("... or tells KiCad to ignore it", rc == 1 and "sets clearance to Ignore" in err, f"exit {rc} {err[-400:]}")
    rc, said, err = judge("rule_off", 0.05, rule='(rule "hush" (severity ignore) (constraint clearance (min 0.1mm)))')
    check("... or a rule of the board's own does", rc == 1 and "hush" in err, f"exit {rc} {err[-400:]}")
    rc, said, err = judge("silk", 0.2, {"silk_overlap": "ignore"})
    check("a warning that is ignored is said and passes", rc == 0 and "silk_overlap" in err, f"exit {rc} {err[-400:]}")

    rule = '(rule "tight" (constraint clearance (min 0.01mm)))'
    rc, said, err = judge("rule_low", 0.05, rule=rule)
    check("a rule with a smaller gap makes DRC pass it, which is said", rc == 0 and "tight" in err,
          f"exit {rc} {err[-400:]}")
    rc, said, err = run("fab_limits.py", td / "rule_low.kicad_pcb", SIZE)
    check("... and the fab's limits do not", rc == 1 and "tight" in "".join(said.get("failures") or []),
          f"exit {rc} {said.get('failures')} {err[-300:]}")
    for written, why in (("0.01 mm", "0.01 mm"), ("0.005mm + 0.005mm", "cannot read")):
        name = f"rule {written}"
        rc, said, err = judge(name, 0.05, rule=rule.replace("0.01mm", written))
        rc2, limits, err2 = run("fab_limits.py", td / f"{name}.kicad_pcb", SIZE)
        check(f"... also when it is written {written}, which KiCad takes", rc == 0 and rc2 == 1
              and why in "".join(limits.get("failures") or []), f"{rc} {rc2} {limits.get('failures')} {err[-300:]}")

    # A size is nothing that can be broken: KiCad plots it, and DRC has nothing to say.
    for kind, size in (("solder_mask_expansion", "0.35mm"), ("solder_paste_abs_margin", "0.3mm"),
                       ("solder_paste_rel_margin", "-0.1")):            # 0.2 it does not read, 0.2mm it does
        rc, said, err = judge(kind, 0.2, rule=f'(rule "wide" (constraint {kind} (opt {size})))')
        check(f"a rule that changes every opening by its {kind} is refused by name", rc == 1 and not said["failing"]
              and f"rule wide sets {kind}" in err and "mask_margin_mm" in err and "read nothing of" not in err,
              f"exit {rc} {said.get('failing')} {err[-500:]}")

    # KiCad drops the whole file for one slip in it, and does not say so.
    high = "(rule \"high\" (condition \"A.NetName == 'A'\") (constraint clearance (min 3mm)))"
    rc, said, err = judge("rule_high", 0.2, rule=high)
    check("a rule that asks for more is held", rc == 1 and {f["kind"] for f in said["failing"]} == {"clearance"},
          f"exit {rc} {said.get('failing')} {err[-300:]}")
    for what, broken in (("no unit", high.replace("3mm", "3")), ("a remark behind it", high + " # high voltage"),
                         ("a slip in another one", high + '\n(rule "x" (constraint trackwidth (min 1mm)))'),
                         ("a name KiCad does not know", high.replace("NetName", "NetNam"))):
        name = f"high {what}"
        rc, said, err = judge(name, 0.2, rule=broken)
        check(f"... and with {what}, that nobody read it is said", rc == 1 and not said["failing"]
              and "KiCad read nothing of" in err, f"exit {rc} {said.get('failing')} {err[-300:]}")
    dru = td / "rule_high.kicad_dru"
    was = dru.read_bytes()
    for fill in ("none", "inplace"):
        rc, said, err = run("drc_sample.py", dru.with_suffix(".kicad_pcb"), SIZE + "[drc]\nparity = false\n",
                            "--runs", "1", "--fill", fill)
        check(f"... the same for a board that route.py has {'filled' if fill == 'none' else 'yet to fill'}",
              rc == 1 and {f["kind"] for f in said["failing"]} == {"clearance"} and dru.read_bytes() == was,
              f"exit {rc} {said.get('failing')} {err[-300:]}")


def taken_away(td: Path) -> None:
    """Three errors, and for each a setting that takes it away and is no severity."""
    def judge(name: str, rule: str = "", rules: dict | None = None, bridges: bool = False, tick: bool = False,
              paste: bool = True, toml: str = "", fill: str = "copy") -> tuple[int, set, str]:
        b = TestBoard()
        for ref, x in (("C1", 8), ("C2", 9)):           # each stands on the other's place
            fp = b.part(ref, x, 25, [("1", 0, 0, 0.5, 0.5, f"N{ref}")])
            line = pcbnew.PCB_SHAPE(fp, pcbnew.SHAPE_T_RECT)
            line.SetLayer(pcbnew.F_CrtYd)
            line.SetWidth(pcbnew.FromMM(0.05))
            line.SetStart(at(x - 1, 26))
            line.SetEnd(at(x + 1, 24))
            fp.Add(line)
        near = b.part("U1", 20, 25, [("1", -0.35, 0, 0.55, 1.2, "P"), ("2", 0.35, 0, 0.55, 1.2, "Q")])
        near.SetAllowSolderMaskBridges(tick)
        for pad in near.Pads():
            pad.SetLocalSolderMaskMargin(pcbnew.FromMM(0.1))        # the two openings are one
            if not paste:
                bare = pcbnew.LSET()
                bare.AddLayer(pcbnew.F_Cu)
                bare.AddLayer(pcbnew.F_Mask)
                pad.SetLayerSet(bare)
        held = b.part("J1", 20, 15, [("1", 0, 0, 1.6, 1.6, "GND")])
        for pad in held.Pads():
            pad.SetThermalSpokeAngle(pcbnew.EDA_ANGLE(90, pcbnew.DEGREES_T))
        b.part("J2", 30, 5, [("1", 0, 0, 1.6, 1.6, "GND")])
        b.track("A", "F.Cu", [(18.0, 12.4), (18.0, 16.9), (22.0, 16.9), (22.0, 12.4)], 0.2)
        b.track("B", "F.Cu", [(18.4, 12.4), (18.4, 16.5), (21.6, 16.5), (21.6, 12.4)], 0.2)
        b.pour("GND", "F.Cu")                                       # one spoke of four gets out
        b.b.GetDesignSettings().m_AllowSoldermaskBridgesInFPs = bridges
        path = b.save(td / f"{name}.kicad_pcb", rules=rules)
        if rule:
            path.with_suffix(".kicad_dru").write_text(f"(version 1)\n{rule}\n", encoding="utf-8")
        was = path.read_bytes()
        rc, said, err = run("drc_sample.py", path, SIZE + "[drc]\nparity = false\n" + toml, "--runs", "1", "--fill", fill)
        check(f"{name}: the board itself is left alone", fill == "inplace" or path.read_bytes() == was)
        return rc, {f["kind"] for f in said.get("failing") or []}, "\n".join(said.get("switched_off", [err[-300:]])
                                                                             or [ln for ln in err.splitlines() if "run together" in ln])

    three = {"courtyards_overlap", "solder_mask_bridge", "starved_thermal"}
    rc, kinds, said = judge("plain")
    check("two parts in one place, a pad on one spoke and two openings that are one all fail",
          rc == 1 and kinds >= three and not said, f"exit {rc} {kinds} {said}")
    for name, gone, words, how in (
            ("near", "courtyards_overlap", "stand on each other",
             {"rule": '(rule "near" (constraint courtyard_clearance (min -10mm)))'}),
            ("spokes", "starved_thermal", "spokes.kicad_pro lets a pad hang on 0 spoke(s)",
             {"rules": {"min_resolved_spokes": 0}}),
            ("spokes_rule", "starved_thermal", "hang on 0 spoke(s)",
             {"rule": '(rule "loose" (constraint min_resolved_spokes 0))'}),
            ("bridges", "solder_mask_bridge", "mask openings", {"bridges": True})):
        rc, kinds, said = judge(name, **how)
        check(f"{name}: KiCad says nothing about {gone} any more, and the gate says so",
              rc == 1 and kinds >= three - {gone} and gone not in kinds and words in said and said.count("\n") == 0,
              f"exit {rc} {kinds} {said}")

    # The part's own tick for the same. It is there for a jumper, which gets no paste.
    for fill in ("copy", "none"):
        rc, kinds, said = judge(f"tick {fill}", tick=True, fill=fill)
        check(f"two pads with paste in one opening fail, though their footprint allows it ({fill})",
              rc == 1 and "solder_mask_bridge" in kinds and "U1: the footprint allows its mask openings to run together" in said,
              f"exit {rc} {kinds} {said}")
    rc, kinds, said = judge("tick accepted", tick=True,
                            toml='[[drc.accept]]\nkind = "solder_mask_bridge"\nrefs = ["U1"]\nreason = "one opening in its drawing"\n')
    check("... until an entry says so", rc == 1 and kinds >= three - {"solder_mask_bridge"} and "solder_mask_bridge" not in kinds,
          f"exit {rc} {kinds} {said}")
    rc, kinds, said = judge("tick bare", tick=True, paste=False)
    check("... and where the pads get no paste, the footprint may allow it", rc == 1 and "solder_mask_bridge" not in kinds
          and kinds >= three - {"solder_mask_bridge"} and not said, f"exit {rc} {kinds} {said}")


def v_cut(td: Path) -> None:
    """A line straight across the board asks the fab to cut there. For KiCad it
    is a fault of the outline, and docs/upgrading.md says what to write."""
    b = bare()
    line = pcbnew.PCB_SHAPE(b.b, pcbnew.SHAPE_T_SEGMENT)
    line.SetLayer(pcbnew.Edge_Cuts)
    line.SetWidth(pcbnew.FromMM(0.05))
    line.SetStart(at(20, 0))
    line.SetEnd(at(20, 30))
    b.b.Add(line)
    path = b.save(td / "v_cut.kicad_pcb")
    toml = SIZE + "[drc]\nparity = false\n"
    rc, said, err = run("drc_sample.py", path, toml, "--runs", "1")
    check("a line across the board is a fault of the outline to DRC", rc == 1
          and [f["kind"] for f in said["failing"]] == ["invalid_outline"], f"exit {rc} {said.get('failing')} {err[-300:]}")
    text = (HERE.parent.parent / "docs" / "upgrading.md").read_text(encoding="utf-8")
    entry = text[text.index('kind = "invalid_outline"'):]
    rc, said, err = run("drc_sample.py", path, toml + "[[drc.accept]]\n" + entry[:entry.index("```")].replace("\n  ", "\n"),
                        "--runs", "1")
    check("... and passes with the entry that the notes on upgrading give", rc == 0, f"exit {rc} {said} {err[-300:]}")


def holes(td: Path) -> None:
    """Holes drilled into each other are a warning of KiCad's."""
    for name, step, want in (("apart", 0.52, 0), ("near", 0.4, 1), ("in one place", 0.0, 1)):
        b = bare()
        b.via("A", 20, 15)
        b.via("A", 20 + step, 15)
        b.track("A", "F.Cu", [(10, 15), (30, 15)], 0.3)
        b.track("A", "B.Cu", [(10, 15), (30, 15)], 0.3)
        path = b.save(td / f"{want}{step}.kicad_pcb", rules={"min_hole_to_hole": 0.2})
        rc, said, err = run("drc_sample.py", path, SIZE + "[drc]\nparity = false\n", "--runs", "1")
        kinds = {f["kind"] for f in said.get("failing") or []}
        check(f"two holes {name}", rc == want and kinds <= drc_sample.GATED_HOLES and bool(kinds) == bool(want),
              f"exit {rc} {kinds} {err[-400:]}")


# --------------------------------------------------------------------------
# pours, and the export
# --------------------------------------------------------------------------

def poured(path: Path) -> Path:
    """GND on the back, with a pad and a via; VCC on the front."""
    b = TestBoard()
    b.pour("GND", "B.Cu")
    b.part("R1", 10, 15, [("1", -0.8, 0, 0.8, 0.9, "GND"), ("2", 0.8, 0, 0.8, 0.9, "VCC")])
    b.part("R2", 30, 15, [("1", -0.8, 0, 0.8, 0.9, "VCC"), ("2", 0.8, 0, 0.8, 0.9, "GND")])
    b.via("GND", 7, 15)
    b.via("GND", 33, 15)
    b.track("GND", "F.Cu", [(9.2, 15), (7, 15)], 0.3)
    b.track("GND", "F.Cu", [(30.8, 15), (33, 15)], 0.3)
    b.track("VCC", "F.Cu", [(10.8, 15), (29.2, 15)], 0.3)
    return b.save(path)


def change(path: Path, how) -> None:
    """Change a board as a person or a script would: loaded, edited, saved, not filled."""
    b = pcbnew.LoadBoard(str(path))
    how(b)
    pcbnew.SaveBoard(str(path), b)


def later_via(b) -> None:
    v = pcbnew.PCB_VIA(b)
    v.SetPosition(at(20, 15))
    v.SetWidth(pcbnew.FromMM(0.6))
    v.SetDrill(pcbnew.FromMM(0.3))
    v.SetNet(b.FindNet("VCC"))
    b.Add(v)


def aside(b) -> None:
    """The via of later_via, 0.15 mm to the right: as many corners round it, and
    a pour of the same area."""
    v = next(t for t in b.GetTracks() if t.Type() == pcbnew.PCB_VIA_T and t.GetNetname() == "VCC")
    v.SetPosition(at(20.15, 15))


def unfilled(td: Path) -> None:
    path = poured(td / "b.kicad_pcb")
    rc, _said, err = run("pour_islands.py", path, SIZE)
    check("a filled pour is measured", rc == 0, f"exit {rc} {err[-300:]}")
    change(path, lambda b: [z.UnFill() for z in b.Zones()])
    rc, _said, err = run("pour_islands.py", path, SIZE)
    check("a board whose pours are empty is not one without a fault", rc == 2 and "filled" in err,
          f"exit {rc} {err[-300:]}")


def paths(td: Path) -> None:
    """The copper between a connector and the chip it feeds, with and without
    something in its way."""
    want = SIZE + '[[nets.power.path]]\nnet = "VIN"\nfrom = ["J1"]\nto = ["U1.1", "U1.2"]\nmin_width_mm = {}\n'

    def board(name: str, gap: float) -> Path:
        b = TestBoard()
        b.pour("VIN", "F.Cu", (2, 2, 38, 28))
        b.part("J1", 6, 15, [("1", 0, 0, 3, 3, "VIN", 1.5), ("2", 0, 6, 3, 3, "GND", 1.5)])
        b.part("U1", 34, 15, [("1", 0, 1, 3, 1.5, "VIN"), ("2", 0, -1, 3, 1.5, "VIN"), ("3", 0, 5, 1, 1, "GND")])
        for x1, x2 in ((1, 15 - gap / 2), (15 + gap / 2, 29)) if gap else ():
            b.keepout(["F.Cu"], (19, x1, 21, x2), tracks=False, vias=False, pours=True)
        b.track("GND", "B.Cu", [(6, 21), (32, 21)], 0.5)
        b.track("GND", "F.Cu", [(32, 21), (34, 20)], 0.5)
        b.via("GND", 32, 21)
        return b.save(td / f"{name}.kicad_pcb")

    whole = board("open", 0)
    rc, _said, err = run("power_paths.py", whole, want.format(1.5))
    check("a sheet with nothing in the way carries what is asked", rc == 0 and "PASS" in err, f"exit {rc} {err[-300:]}")
    rc, said, err = run("power_paths.py", whole, want.format(4))
    row = (said.get("paths") or [{}])[0]
    check("... but no more than the four spokes that hold the connector's pin",
          rc == 1 and 1.7 < row.get("width", 0) < 2.3 and len(row["at"]) == 4, f"exit {rc} {row} {err[-300:]}")
    pinched = board("pinched", 0.5)
    rc, said, err = run("power_paths.py", pinched, want.format(1.5))
    row = (said.get("paths") or [{}])[0]
    check("one that is pinched to a thread does not", rc == 1 and 0.4 < row.get("width", 0) < 0.65, f"exit {rc} {row} {err[-300:]}")
    check("... and the place is named", [abs(p[1] - 20) < 1.5 and abs(p[2] - 15) < 0.5 for p in row.get("at") or []] == [True], row)
    rc, _said, err = run("power_paths.py", pinched, want.format(0.4))
    check("... and passes where that is enough", rc == 0, f"exit {rc} {err[-300:]}")
    rc, _said, err = run("power_paths.py", pinched, want.format(1.5).replace('"J1"', '"J1.2"'))
    check("a pad on another net is not a place to start from", rc == 1 and "J1.2" in err, f"exit {rc} {err[-300:]}")
    more = [want.format(mm)[len(SIZE):].replace('"J1"', pin) for mm, pin in ((0.4, '"J1"'), (1.5, '"J1.2"'), (1.5, '"J1"'))]
    rc, said, err = run("power_paths.py", pinched, SIZE + "".join(more))
    rows = said.get("paths") or []
    check("each of several ways on a net is judged by itself", rc == 1 and len(said["failures"]) == 2 and len(rows) == 3
          and [bool(row["fault"]) for row in rows] == [False, True, False] and rows[0]["width"] == 0.4 < rows[2]["width"] < 0.65,
          f"exit {rc} {rows} {err[-300:]}")
    rc, said, err = run("power_paths.py", whole, want.format(1.5).replace('"J1"', '"J1", "U1"'))
    check("nor is one that it ends at", rc == 1 and "U1.1, U1.2 is in `from` and in `to`" in err, f"exit {rc} {err[-300:]}")
    rc, _said, err = run("power_paths.py", pinched, SIZE)
    check("with no path declared it says that nothing was measured", rc == 0 and "SKIP" in err, f"exit {rc} {err[-300:]}")


def chip_ends(td: Path) -> None:
    """Where a current leaves a part: by the pad that is soldered, and not by the vias
    that its footprint has in there. Nor does a via right beside a pad make it larger."""
    path = SIZE + '[[nets.power.path]]\nnet = "VIN"\nfrom = ["J1"]\nto = ["U1"]\nmin_width_mm = 5\n'

    def width(pads: list, layer: str = "In1.Cu", side: str = "F", more=lambda b, fp: None, to: str = "U1") -> float:
        """Of the way from a connector through a plane to U1, whose middle is at (30, 15)."""
        b = TestBoard(layers=4)
        b.part("J1", 6, 15, [(str(k), 0, y, 3, 3, "VIN", 1.5) for k, y in enumerate((-6, 0, 6), 1)])
        more(b, b.part("U1", 30, 15, pads, side=side))
        b.pour("VIN", layer, (2, 2, 38, 28)).SetPadConnection(pcbnew.ZONE_CONNECTION_FULL)
        rc, said, err = run("power_paths.py", b.save(td / "end.kicad_pcb"), path.replace('"U1"', f'"{to}"'))
        return round(said["paths"][0]["width"], 2) if rc in (0, 1) and not said["paths"][0]["fault"] else f"{rc} {err[-300:]}"

    def behind(b, fp) -> None:
        """The copper that such a footprint has under the board."""
        p = pcbnew.PAD(fp)
        p.SetNumber("9")
        p.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
        p.SetShape(pcbnew.PAD_SHAPE_RECTANGLE)
        p.SetSize(pcbnew.VECTOR2I_MM(2.6, 2.6))
        far = pcbnew.LSET()
        far.AddLayer(pcbnew.F_Cu if fp.IsFlipped() else pcbnew.B_Cu)
        p.SetLayerSet(far)
        p.SetPosition(fp.GetPosition())
        p.SetNet(b.net("VIN"))
        fp.Add(p)

    flat = ("9", 0, 0, 2.6, 2.6, "VIN")
    vias = [("9", x, y, 0.5, 0.5, "VIN", 0.2) for x in (-0.6, 0.6) for y in (-0.6, 0.6)]
    got = [width([flat, *vias], side=side) for side in "FB"] + [width([flat, *vias], "B.Cu", more=behind)]
    check("a chip with thermal vias in its footprint gets what their barrels carry", got == [2.51] * 3, got)
    pieces = [("9", x, y, 1.2, 1.2, "VIN") for x in (-0.8, 0.8) for y in (-0.8, 0.8)]
    others = [flat, *(("10", *v[1:]) for v in vias)]
    got = [width(others), *(width(
        [*pieces, *((number, 0, y, 0.75, 0.75, "VIN", 0.45) for y in (-0.8, 0.8))],
        more=lambda b, fp: b.pour("VIN", "F.Cu", (28.2, 13.2, 31.8, 16.8)).SetPadConnection(pcbnew.ZONE_CONNECTION_FULL))
        for number in ("9", "10"))]
    check("... also when they have a number of their own, or stand between the pieces of the pad, or both", got == [2.51, 2.83, 2.83], got)
    legs = [("1", 0, 0, 7, 7, "VIN"), *((str(k), x, y, 2.2, 2.2, "VIN", 1.4) for k, (x, y) in enumerate(((-2, -2), (2, -2), (-2, 2), (2, 2)), 2))]
    got = [width(others, side=side, to="U1.10") for side in "FB"] + [width(legs, "B.Cu", to="U1.2")]
    check("a way can be asked for to such vias, or to one leg of a terminal that has a plate as well", got == [2.51, 2.51, 5.0], got)
    # The plate is as good as nowhere: what arrives is what goes round the ring of the pin, 0.65 mm wide.
    got = width([("A12", 0, 0, 0.3, 1.2, "VIN"), ("B1", 0, 1.4, 0.65, 0.65, "VIN", 0.4)])
    check("a thin pin beside such a pad, with a number of its own, is an end", got == 2.6, got)
    # What is over the edge of the pad: a tab with a pin beside it, a wire in a wide hole, and a land for a plug on both sides.
    pin = ("9", 3, 0, 1.4, 1.4, "VIN", 0.8)
    got = [width([flat, pin]), width([("9", 0, 0, 3, 3, "VIN", 1.4)]), width([flat], "B.Cu", more=behind)]
    check("... but a pin beside the pad, one alone, and a pad on the other side without vias are ends", got == [5.0] * 3, got)

    b = TestBoard()
    b.part("J1", 30, 15, [("1", 0, 0, 3, 3, "VIN", 1.5)])
    b.part("U1", 5, 15, [("1", 0, 0, 0.5, 0.6, "VIN")])
    b.via("VIN", 5.4, 15, 0.6, 0.3)
    b.pour("VIN", "B.Cu", (2, 2, 38, 28))
    rc, said, err = run("power_paths.py", b.save(td / "beside.kicad_pcb"), path)
    # Its middle is 0.15 mm beyond the pad's edge: so much of its ring is there.
    true = 2 * math.sqrt(0.3 ** 2 - 0.15 ** 2)
    row = (said.get("paths") or [{}])[0]
    check("a via at the edge of a small pad takes what copper joins them, not all that its barrel carries",
          rc == 1 and abs(row.get("width", 0) - true) < 0.02 and "F.Cu" in str(row.get("at")), f"exit {rc} {row} {true:.3f} {err[-300:]}")


def edge(td: Path) -> None:
    """A hole with a strip of board beside it that the mill can take away."""
    b = TestBoard()
    b.part("H1", 1.75, 15, [("1", 0, 0, 3.4, 3.4, "GND", 3.2)])
    b.part("H2", 20, 15, [("1", 0, 0, 3.8, 3.8, "GND", 3.2)])
    path = b.save(td / "b.kicad_pcb")
    _rc, _said, err = run("fab_limits.py", path, SIZE)
    note = [ln for ln in err.splitlines() if "from the board edge" in ln and "hole(s)" in ln]
    check("a hole 0.15 mm from the edge is noted, one in the middle is not",
          len(note) == 1 and "H1.1 0.15 mm" in note[0] and "H2" not in note[0], note or err[-400:])


def verdict(path: Path) -> tuple[list[str], dict[str, str]]:
    """The package beside this board: (its FAIL lines, {check: its line})."""
    p = subprocess.run([sys.executable, str(HERE.parent / "validate_gerbers.py"),
                        "-c", str(path.with_name("board.toml")), "--board", str(path)],
                       capture_output=True, text=True)
    lines = {ln.split()[1]: ln for ln in p.stdout.splitlines() if ln[:4] in ("PASS", "FAIL", "SKIP")}
    failed = [ln for ln in p.stdout.splitlines() if ln.startswith("FAIL")]
    return failed or ([] if p.returncode == 0 and lines else [f"exit {p.returncode} {p.stderr[-300:]}"]), lines


def export(td: Path) -> None:
    """What is plotted is what the gates judge: the pours as they are now."""
    toml = SIZE + ('[board]\nname = "one"\n[[zones.pour]]\nnet = "GND"\nlayer = "B_Cu"\n'
                   'clearance_mm = 0.2\nmin_thickness_mm = 0.15\n')
    path = poured(td / "b.kicad_pcb")
    fab = td / "fab"
    rc, said, err = run("export_fab.py", path, toml)
    check("a finished board is exported as it is", rc == 0 and said.get("refilled") == [], f"exit {rc} {said} {err[-300:]}")
    failed, checks = verdict(path)
    check("... and its package passes", not failed, failed)

    before = path.read_bytes()
    rc, said, err = run("export_fab.py", path, toml)
    check("a second export leaves the board alone", rc == 0 and path.read_bytes() == before, f"exit {rc} {said}")

    change(path, later_via)
    rc, said, err = run("export_fab.py", path, toml)
    check("a via that came after the fill is seen, and the pour filled again",
          rc == 0 and said.get("refilled") == ["GND on B.Cu"], f"exit {rc} {said} {err[-300:]}")
    failed, checks = verdict(path)
    check("... so the pour keeps off it in the gerbers",
          not failed and checks["copper/nets"].startswith("PASS"), failed or checks.get("copper/nets"))
    change(path, aside)
    rc, said, err = run("export_fab.py", path, toml)
    check("... and so is one that moved a little to the side",
          rc == 0 and said.get("refilled") == ["GND on B.Cu"], f"exit {rc} {said} {err[-300:]}")
    change(path, lambda b: [z.UnFill() for z in b.Zones()])
    rc, said, err = run("export_fab.py", path, toml)
    check("a board saved without its pours gets them back", rc == 0 and not verdict(path)[0],
          f"exit {rc} {said} {verdict(path)[0]}")

    # ---- the zip and the stamp ----
    (fab / "order-of-may_gerbers.zip").write_bytes(b"a saved order")
    rc, said, err = run("export_fab.py", path, toml.replace('"one"', '"two"'))
    zips = sorted(f.name for f in fab.glob("*.zip"))
    check("a new name takes the zip of the old one away, and no other",
          rc == 0 and zips == ["order-of-may_gerbers.zip", "two_gerbers.zip"], f"exit {rc} {zips}")
    failed, checks = verdict(path)
    check("... and the other one is asked about", len(failed) == 1 and "package/zip" in failed[0], failed)
    (fab / "order-of-may_gerbers.zip").unlink()
    stamp = json.loads((fab / "source.json").read_text(encoding="utf-8"))
    inside = set(zipfile.ZipFile(fab / "two_gerbers.zip").namelist())
    check("the stamp names the zip and every file of the package",
          stamp["zip"] == "two_gerbers.zip" and inside <= set(stamp["files"])
          and set(stamp["files"]) - inside == {"two-pos.csv"}, stamp)
    gerber = fab / "b-B_Cu.gbr"
    gerber.write_text(gerber.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    failed, checks = verdict(path)
    check("a gerber changed after the export is not the one that was judged",
          [ln.split()[1] for ln in failed] == ["package/source", "package/zip"], failed)


def mask_area(td: Path) -> None:
    """An opening in the mask that is drawn as a zone, over a track that is to carry
    solder. Its fill gets old like a pour's."""
    b = bare()
    b.track("A", "F.Cu", [(5, 15), (35, 15)], 3)
    b.pour("", "F.Mask", (10, 14, 30, 16))
    path = b.save(td / "b.kicad_pcb")

    def plotted() -> tuple[object, list]:
        """(what the export filled again, the openings in the gerber: x1, y1, x2, y2)"""
        rc, said, err = run("export_fab.py", path, SIZE)
        mask = validate_gerbers.load_package(td / "fab").mask.get("F_Mask")
        return said.get("refilled", f"exit {rc} {err[-300:]}"), [
            tuple(round(f(c), 1) for f, c in zip((min, min, max, max), [*zip(*ring), *zip(*ring)]))
            for ring in (mask.regions if mask else [])]

    was = plotted()
    check("an opening of the mask drawn as a zone is plotted", was == ([], [(10, 14, 30, 16)]), was)
    change(path, lambda b: [z.UnFill() for z in b.Zones()])
    now = plotted()
    check("... also when the board was saved without its fill", now == (["a zone on F.Mask"], was[1]), now)

    def up(b) -> None:
        line = b.Zones()[0].Outline()
        for i in range(4):
            line.SetVertex(i, line.CVertex(i) - pcbnew.VECTOR2I_MM(0, 1))

    change(path, up)
    now = plotted()
    check("... and at its new place when it was moved after the fill",
          now == (["a zone on F.Mask"], [(10, 15, 30, 17)]), now)


CASES = (severities, drc, taken_away, v_cut, holes, edge, unfilled, paths, chip_ends, export, mask_area)


def main() -> int:
    only = sys.argv[1:]                     # names of cases, to run just those
    with tempfile.TemporaryDirectory() as td:
        for case in (c for c in CASES if not only or c.__name__ in only):
            sub = Path(td) / case.__name__
            sub.mkdir()
            try:
                case(sub)
            except Exception as exc:        # noqa: BLE001 -- the other cases still run
                check(f"{case.__name__} ran to its end", False, repr(exc))
    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
