#!/usr/bin/env python3
"""Tests for validate_gerbers.py, on gerbers written here as text.

    python3 scripts/test_validate_gerbers.py

No KiCad and no dependencies (Python 3.11+, like the checker). Each case is a
way a gate used to pass when it should have failed.
"""

from __future__ import annotations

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


def fiducial_tests() -> None:
    a = vg.worst_collinear_deviation([(0, 0), (1, 0.5), (50, 0)])
    b = vg.worst_collinear_deviation([(0, 0), (50, 0), (1, 0.5)])
    check("collinearity does not depend on list order", abs(a - b) < 1e-9, f"{a} vs {b}")
    check("near-collinear triple measures ~0.5 mm", abs(a - 0.5) < 0.01, f"{a}")
    sq = vg.worst_collinear_deviation([(0, 0), (40, 0), (0, 30)])
    check("3-4-5 triangle: altitude on the hypotenuse (24)", abs(sq - 24.0) < 1e-6, f"{sq}")


def main() -> int:
    keepout_tests()
    package_tests()
    source_tests()
    config_tests()
    fiducial_tests()
    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
