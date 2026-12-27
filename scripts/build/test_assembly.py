#!/usr/bin/env python3
"""Tests for the assembly stage: placement corrections (_assembly.py), the
library comparison (assembly_check.py) and the package gate that reads its
verdict (validate_gerbers.check_assembly).

    python3 scripts/build/test_assembly.py     (no KiCad, no network)
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import _assembly as a  # noqa: E402
import assembly_check as ac  # noqa: E402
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


def main() -> int:
    # ---- pad sizes against the fab's footprint ------------------------------
    fab = pads(("1", -1, 0, 1.0, 2.0), ("2", 1, 0, 1.0, 2.0))
    check("pads drawn a little differently from the fab's are fine",
          ac.land_sizes(pads(("1", -1, 0, 0.9, 1.6), ("2", 1, 0, 1.3, 2.4)), fab, 0) == [])
    half = ac.land_sizes(pads(("1", -1, 0, 0.5, 1.0), ("2", 1, 0, 1.0, 2.0)), fab, 0)
    check("a pad at half length and width is named", len(half) == 1 and "pad 1" in half[0], str(half))
    check("a pad at twice length and width is named",
          len(ac.land_sizes(pads(("1", -1, 0, 2.0, 4.0)), fab, 0)) == 1)
    check("sizes are compared after the quarter turn between the two footprints",
          ac.land_sizes(pads(("1", 0, -1, 2.0, 1.0), ("2", 0, 1, 2.0, 1.0)), fab, 90) == [])
    check("a custom pad, whose size is only its anchor's, is not compared",
          ac.land_sizes([dict(pads(("1", -1, 0, 0.1, 0.1))[0], custom=True)], fab, 0) == [])
    check("a number several pads share is not compared",
          ac.land_sizes(pads(("1", -1, 0, 0.1, 0.1), ("1", -1, 1, 0.1, 0.1)), fab, 0) == [])

    # ---- corrections: sources and precedence ------------------------------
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

    # ---- apply: the offset turns with the part ----------------------------
    x, y, r = a.apply(10.0, 20.0, 0.0, a.Correction(rot=270, dx=1.0, dy=0.0))
    check("rot 0: offset along +x, rotation added", (round(x, 6), round(y, 6), r) == (11.0, 20.0, 270.0))
    x, y, r = a.apply(10.0, 20.0, 90.0, a.Correction(rot=270, dx=1.0, dy=0.0))
    check("rot 90: the same offset now points along +y, angles wrap",
          (round(x, 6), round(y, 6), r) == (10.0, 21.0, 0.0))

    # ---- IPC-D-356 no-connects ------------------------------------------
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

    # ---- library comparison ---------------------------------------------
    # SOT-23, KiCad: pins 1,2 on the left (x<0), 3 on the right. JLC's `-BR`
    # footprint is the same part drawn turned 180 degrees.
    k = pads(("1", -1.0, 0.95, 0.8, 0.6), ("2", -1.0, -0.95, 0.8, 0.6), ("3", 1.0, 0.0, 0.8, 0.6))
    e = pads(("1", 1.0, -0.95, 0.8, 0.6), ("2", 1.0, 0.95, 0.8, 0.6), ("3", -1.0, 0.0, 0.8, 0.6))
    al = ac.align(k, e)
    check("a footprint drawn turned 180 needs +180", al["theta"] == 180 and al["err"] < 1e-6, str(al))
    # SO-8 drawn pin 1 bottom-left: a quarter turn, which rot180 could not express
    k = pads(*[(str(i + 1), -2.7, 1.905 - 1.27 * i, 1.5, 0.6) for i in range(4)],
             *[(str(i + 5), 2.7, -1.905 + 1.27 * i, 1.5, 0.6) for i in range(4)])
    e = [dict(p, x=p["y"], y=-p["x"], w=p["h"], h=p["w"]) for p in k]     # turned -90
    al = ac.align(k, e)
    check("a footprint drawn a quarter turn round needs +90/+270, not +180",
          al["theta"] == 90 and al["err"] < 1e-6, str(al))
    # same orientation, origin 0.76 mm along x
    e = [dict(p, x=p["x"] + 0.76) for p in k]
    al = ac.align(k, e)
    check("an origin offset is measured", al["theta"] == 0 and abs(al["origin"][0] + 0.76) < 1e-6, str(al))

    # the same part on the bottom, seen from the top: x negated. Unmirrored, no
    # turn fits; the old code returned the best bad fit as a correction.
    b = [dict(p, x=-p["x"] + 0.3) for p in k]
    flat, al = ac.align(b, k), ac.align(b, k, mirror=True)
    check("a bottom-side part fits the mirrored library footprint, and only that",
          al["err"] < 1e-6 and abs(al["origin"][0] - 0.3) < 1e-6 and flat["err"] > 1.0, f"{al} {flat}")

    # Seen from below, the angle is 180 - KiCad's + the turn needed on top.
    turned = [dict(p, x=p["y"], y=-p["x"], w=p["h"], h=p["w"]) for p in k]
    flipped = [dict(p, y=-p["y"]) for p in k]          # KiCad turns a part over about its x axis
    on_top = ac.align(k, turned)["theta"]
    check("the preview angle of a bottom part follows the exporters' rule at any angle",
          on_top == 90 and all(
              abs(ac.preview_angle_below(r, ac.align(flipped, turned, mirror=True)["theta"])
                  - (180 - r + on_top) % 360) < 1e-9 for r in (0, 30, 90, 180, 275)))

    # A slide switch: three pads and two pegs. The library's pads are longer on
    # one side, which moves their centres 0.3 mm; the pegs have not moved.
    sw = pads(("1", -2.5, 1.0, 0.7, 1.4), ("2", 0.5, 1.0, 0.7, 1.4), ("3", 2.5, 1.0, 0.7, 1.4))
    lib = [dict(p, y=p["y"] + 0.3, h=p["h"] + 0.6) for p in sw]
    pegs = [(-1.5, -0.5), (1.5, -0.5)]
    al = ac.align(sw, lib, pegs, pegs)
    check("locating holes decide the position over pads of another length",
          math.hypot(*al["origin"]) < 1e-9 and al["hole_err"] < 1e-9 and abs(al["hole_shift"] - 0.3) < 1e-9, str(al))
    check("without holes on both sides the pads decide, as before",
          abs(ac.align(sw, lib, pegs, [])["origin"][1] + 0.3) < 1e-9)
    check("pegs that cannot meet their holes are measured",
          abs(ac.align(sw, lib, pegs, [(-1.9, -0.5), (1.9, -0.5)])["hole_err"] - 0.4) < 1e-9)

    need = {r: {"rot": 180, "dx": 0.0, "dy": 0.0} for r in ("T1", "B1", "P1", "H1")}
    have = {"P1": a.Correction(source="proven"), "H1": a.Correction(source="correction")}
    check("the corrections file never gets a bottom-side, proven or hand-corrected part",
          list(ac.rows_to_write(need, have, {"B1"})) == ["T1"])
    corr = {"T1": a.Correction(rot=90, source="file"), "B1": a.Correction(rot=90, source="file"),
            "B2": a.Correction(rot=90, source="correction"), "B3": a.Correction(source="proven")}
    check("a bottom-side row already in the file is dropped by its readers; a person's entry stays",
          a.drop_measured_for_back(corr, {"B1", "B2", "B3"}) == ["B1"] and sorted(corr) == ["B2", "B3", "T1"])

    check("pin names: token match", ac.names_agree("GPIO12/USB_D-", "GPIO12") is True)
    check("pin names: synonyms (GND/VSS)", ac.names_agree("GND", "VSS") is True)
    check("pin names: a bare number says nothing", ac.names_agree("VIN", "2") is None)
    check("pin names: a real disagreement", ac.names_agree("SDA", "SCL") is False)
    check("polarity: K/C/- are the cathode", {ac.polarity(x) for x in ("K", "C", "-")} == {"K"}
          and ac.polarity("A") == "A" and ac.polarity("1") is None)
    check("USB-C joined pads count as both numbers",
          {"A1", "B12", "A1B12"} <= ac.library_numbers([{"num": "A1B12"}]))

    lib = ac.parse_library_part({"result": {
        "dataStr": {"shape": ["P~show~0~3~400~280~90~g~0^^400~280^^M~#8^^0~403~293~270~D~end~~~#0^^0~399~289~270~3~start~~~#0^^x^^y"]},
        "packageDetail": {"dataStr": {"head": {"x": 4000, "y": 3000, "c_para": {"package": "SOT-23-BR"}},
                                      "shape": ["PAD~RECT~4004~3003~4~2~1~~1~0~pts~0~g~0~~Y~0~0~0.2~c"]}}}})
    check("library part: pad in mm, Y up, about the footprint origin",
          lib["name"] == "SOT-23-BR" and abs(lib["pads"][0]["x"] - 4 * 0.254) < 1e-9
          and abs(lib["pads"][0]["y"] + 3 * 0.254) < 1e-9)
    check("library part: symbol pin names by pad number", lib["names"] == {"3": "D"})
    check("library part: an unknown LCSC number is None", ac.parse_library_part({"result": None}) is None)

    # ---- what a verdict is about, besides the BOM and the CPL ---------------
    def judged(names: dict | None = None, **kw) -> str:
        pad = {"number": "1", "x": 0.0, "y": 0.0, "w": 1.0, "h": 2.0, "net": "A", "through": False}
        part = Part(ref="U1", footprint="X", x=kw.pop("at", 5.0), y=5.0, rot=kw.pop("rot", 0.0),
                    back=kw.pop("back", False), locked=False,
                    pads=[Pad(**{**pad, **kw}), Pad(**{**pad, "number": "", "peg_mm": kw.get("peg_mm", 0.9)})])
        board = Board(path=Path("b"), parts={"U1": part}, outline=(0, 0, 10, 10), outline_is_rect=True)
        return ac.judged_sha(board, names or {("U1", "1"): ("A", "VIN")}, ["U1", "U2"])

    was = judged()
    check("moving or turning a part leaves its verdict: the CPL covers that",
          judged(at=7.0) == was and judged(rot=90.0) == was and judged(net="B") == was)
    changed = {"a pad's size": judged(w=0.9), "a pad's place": judged(x=0.1), "its number": judged(number="2"),
               "a peg": judged(peg_mm=1.1), "the side": judged(back=True),
               "a pin's name": judged({("U1", "1"): ("A", "VOUT")}),
               "a pin's row": judged({("U1", "1"): ("A", "VIN"), ("U1", "2"): ("NC", "")})}
    check("anything else the verdict rests on ends it", len({was, *changed.values()}) == 8,
          str([k for k, v in changed.items() if v == was]))

    # ---- the package gate ---------------------------------------------------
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
        check("a passing verdict for these bytes passes", gate(cfg, pkg, root)[0] == vg.PASS)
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

    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
