#!/usr/bin/env python3
"""Tests for the placement score and the placer.

    python3 scripts/build/test_placement.py     (no KiCad needed)

Runs against the example's committed boards, so the geometry is held to a
real file: where this code says a pad is, the routed board must have copper.
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _boardtext as bt  # noqa: E402
import _lib  # noqa: E402
import _placement as pl  # noqa: E402
import autoplace as ap  # noqa: E402

EX = HERE.parent.parent / "examples" / "unoq-power-shield"
failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def geometry_tests() -> None:
    routed = EX / "unoq-power-shield.kicad_pcb"
    b = bt.load_board(routed)
    check("example board reads: 56 footprints, rectangular outline",
          len(b.parts) == 56 and b.outline_is_rect, f"{len(b.parts)} {b.outline_is_rect}")
    ends = bt.track_ends(routed)
    planes = {"GND", "5V"}
    hit = miss = 0
    for p in b.parts.values():
        turned = round(p.rot) % 180 == 90
        for pad in p.pads:
            if pad.net in ends and pad.net not in planes:
                x, y = bt.local_to_page(p.x, p.y, p.rot, pad.x, pad.y)
                hw, hh = (pad.h / 2, pad.w / 2) if turned else (pad.w / 2, pad.h / 2)
                ok = any(abs(ex - x) <= hw + 0.05 and abs(ey - y) <= hh + 0.05 for ex, ey in ends[pad.net])
                hit += ok
                miss += not ok
    check("every routed pad has a track end or via where this says the pad is",
          hit > 90 and miss == 0, f"{hit} hit, {miss} missed")
    bx, by = b.to_frame(*b.to_page(12.5, 30.0))
    check("board frame round-trips", abs(bx - 12.5) < 1e-9 and abs(by - 30.0) < 1e-9)
    cfg = tomllib.loads((EX / "board.toml").read_text(encoding="utf-8"))
    pre = bt.load_board(EX / "pre_route.kicad_pcb")
    off = [e["ref"] for e in cfg["floorplan"]["place"]
           if max(abs(a - c) for a, c in zip(pre.to_frame(pre.parts[e["ref"]].x, pre.parts[e["ref"]].y),
                                             (e["x"], e["y"]))) > 0.011
           or (round(pre.parts[e["ref"]].rot) - int(e.get("rotation", 0))) % 360]
    check("every [[floorplan.place]] entry reads back off the board in board.toml's frame",
          len(cfg["floorplan"]["place"]) == 49 and not off, str(off))
    check("90 deg turns a point at local +x to page -y (KiCad's sense)",
          all(abs(a - e) < 1e-9 for a, e in zip(bt.local_to_page(0, 0, 90, 1, 0), (0, -1))))


def model() -> pl.Model:
    cfg = tomllib.loads((EX / "board.toml").read_text(encoding="utf-8"))
    return pl.Model.build(bt.load_board(EX / "pre_route.kicad_pcb"), cfg)


def score_tests() -> None:
    m = model()
    s = m.score()
    check("plane nets (full-layer pours) are not in the ratsnest",
          m.planes == {"GND", "5V"} and not (m.planes & set(m.nets)), str(m.planes))
    check("a pour with a bbox is local copper, its net is still routed", "VIN" in m.nets)
    check("score has every term", s["ratsnest_mm"] > 0 and s["crossings"] > 0 and s["links"] ==
          sum(v["pads"] - 1 for v in s["per_net"].values()))
    check("crossings are counted once per pair",
          sum(v["crossings"] for v in s["per_net"].values()) == 2 * s["crossings"])
    # Pull one part to the far corner: its nets get longer, never shorter.
    poses = m.poses()
    x, y, r = poses["U2"]
    poses["U2"] = (m.board.outline[2] - 5, m.board.outline[1] + 25, r)
    worse = m.score(poses)
    check("moving a chip away from its nets raises the cost", worse["cost"] > s["cost"] + 20,
          f"{s['cost']} -> {worse['cost']}")
    check("crossing test: an X crosses, a T and a shared end do not",
          pl._cross((0, 0), (2, 2), (0, 2), (2, 0)) and not pl._cross((0, 0), (2, 0), (1, 0), (1, 2))
          and not pl._cross((0, 0), (2, 0), (2, 0), (2, 2)))
    mst = pl._mst([(0, 0), (10, 0), (10, 1), (0, 1)])
    check("ratsnest is the shortest tree", abs(sum(d for _, _, d in mst) - 12.0) < 1e-9)


def legality_tests() -> None:
    m = model()
    poses = m.poses()
    poses["R3"] = poses["R4"]
    probs = m.problems(poses, ["R3"])
    check("two parts on one spot is reported", any("R3" in p and "R4" in p for p in probs), str(probs))
    poses = m.poses()
    poses["R3"] = (m.board.outline[0] + 0.2, m.board.outline[1] + 20, 0)
    check("a part off the edge is reported", any("edge" in p for p in m.problems(poses, ["R3"])))
    kx1, ky1, kx2, ky2 = m.keepouts[0]
    poses["R3"] = ((kx1 + kx2) / 2, (ky1 + ky2) / 2, 0)
    check("a part in a keepout is reported", any("keepout" in p for p in m.problems(poses, ["R3"])))


def placer_tests() -> None:
    m = model()
    free = sorted(r for r in m.board.parts if r[0] in "RC")
    before = m.score()
    runs = []
    for _ in range(2):
        placer = ap.Placer(m, free, seed=1)
        with contextlib.redirect_stderr(io.StringIO()):
            placer.construct()
            placer.refine(150 * len(free))
        runs.append(dict(placer.poses))
    after = m.score(runs[0])
    check("placing the passives by their nets beats the starting cost",
          after["cost"] < before["cost"] and after["crossings"] < before["crossings"],
          f"{before['cost']} -> {after['cost']}")
    check("the result is legal: no overlap, edge or keepout problem", m.problems(runs[0], free) == [],
          str(m.problems(runs[0], free)[:3]))
    check("fixed parts did not move", all(runs[0][r] == m.poses()[r] for r in m.board.parts if r not in free))
    check("same seed, same placement", runs[0] == runs[1])
    rows = ap.entries(m, runs[0], free)
    on_grid = all(abs(v * 20 - round(v * 20)) < 1e-6 for r in rows for v in (r["x"], r["y"]))
    check("positions are on the 0.05 mm grid, rotations are right angles",
          on_grid and all(r["rotation"] in (0, 90, 180, 270) for r in rows))
    check("by default nothing is free on the example (board.toml places everything)",
          ap.default_free(m, m.cfg, str(EX / "netlist.csv")) == [])


def config_tests() -> None:
    with tempfile.TemporaryDirectory() as td:
        cfg = Path(td) / "board.toml"
        cfg.write_text('[floorplan]\nauto_file = "floorplan.auto.toml"\n'
                       '[[floorplan.place]]\nref = "U1"\nx = 1.0\ny = 2.0\n')
        got = _lib.load_config(cfg)
        check("no auto file yet: the hand floorplan alone",
              [e["ref"] for e in got["floorplan"]["place"]] == ["U1"])
        (Path(td) / "floorplan.auto.toml").write_text(
            '[[floorplan.place]]\nref = "R1"\nx = 5.0\ny = 6.0\nrotation = 90\n'
            '[[floorplan.place]]\nref = "U1"\nx = 9.0\ny = 9.0\n')
        place = _lib.load_config(cfg)["floorplan"]["place"]
        check("auto entries are merged and marked", [(e["ref"], e.get("auto", False)) for e in place]
              == [("U1", False), ("R1", True)], str(place))
        check("board.toml wins over the auto file for the same ref", place[0]["x"] == 1.0)

        # write_floorplan output is what load_config reads back
        m = model()
        rows = [{"ref": "R3", "x": 10.0, "y": 20.05, "rotation": 270}]
        s = m.score()
        ap.write_floorplan(Path(td) / "floorplan.auto.toml", rows, s, s, EX / "pre_route.kicad_pcb")
        back = [e for e in _lib.load_config(cfg)["floorplan"]["place"] if e.get("auto")]
        check("the written floorplan reads back as written",
              [(e["ref"], e["x"], e["y"], e["rotation"]) for e in back] == [("R3", 10.0, 20.05, 270)], str(back))

        # side = "bottom" is preserved by write_floorplan.
        rows_bot = [{"ref": "R3", "x": 10.0, "y": 20.05, "rotation": 90, "side": "bottom"}]
        ap.write_floorplan(Path(td) / "floorplan.auto.toml", rows_bot, s, s, EX / "pre_route.kicad_pcb")
        back_bot = [e for e in _lib.load_config(cfg)["floorplan"]["place"] if e.get("auto")]
        check("write_floorplan emits side = bottom",
              back_bot and back_bot[0].get("side") == "bottom", str(back_bot))


def regression_tests() -> None:
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "mini.kicad_pcb"
        p.write_text(
            '(kicad_pcb\n'
            '  (net 0 "")\n'
            '  (net 1 "GND")\n'
            '  (net 2 "SIG")\n'
            '  (gr_rect (start 0 0) (end 20 20) (layer "Edge.Cuts"))\n'
            '  (footprint "R" (layer "F.Cu") (at 5 5 0) (locked no)\n'
            '    (property "Reference" "CN1")\n'
            '    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "GND"))\n'
            '    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "SIG"))\n'
            '    (fp_rect (start -1 -1) (end 1 1) (layer "F.CrtYd"))\n'
            '  )\n'
            '  (footprint "C" (layer "F.Cu") (at 8 5 0)\n'
            '    (property "Reference" "C1")\n'
            '    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "GND"))\n'
            '    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "SIG"))\n'
            '    (fp_rect (start -1 -1) (end 1 1) (layer "F.CrtYd"))\n'
            '  )\n'
            '  (footprint "U" (layer "F.Cu") (at 12 12 0) (locked yes)\n'
            '    (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "GND"))\n'
            '    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "SIG"))\n'
            '    (fp_rect (start -1 -1) (end 1 1) (layer "F.CrtYd"))\n'
            '  )\n'
            '  (segment (start 5.5 5) (end 12.5 12) (width 0.25) (layer "F.Cu") (net 2))\n'
            ')\n',
            encoding="utf-8",
        )
        b = bt.load_board(p)
        check("(locked no) parses as locked=False",
              not b.parts["CN1"].locked and b.parts["U1"].locked)
        ends = bt.track_ends(p)
        check("track_ends resolves KiCad 9 numeric net IDs",
              "SIG" in ends and (5.5, 5.0) in ends["SIG"], str(ends))

        # Keepout layers & allow_pads; CN1 not treated as a bypass cap; GND tie-break.
        cfg_allow = {
            "zones": {"pour": [
                {"net": "GND", "layer": "In1_Cu"},
                {"net": "SIG", "layer": "In2_Cu"},
            ]},
            "keepouts": [{"name": "k1", "x1": 0, "y1": 0, "x2": 20, "y2": 20, "allow_pads": True}],
        }
        m1 = pl.Model.build(b, cfg_allow)
        check("CN1 is not classified as a bypass cap while C1 is (GND wins equal-pad tie-break over SIG)",
              m1.bypass == [("C1", 1, "SIG")], str(m1.bypass))
        r_cn1 = (4.0, 4.0, 6.0, 6.0)
        check("allow_pads keepout does not reject parts",
              not m1.in_keepout(b.parts["CN1"], r_cn1))

        cfg_inner = {"keepouts": [{"name": "k2", "x1": 0, "y1": 0, "x2": 20, "y2": 20, "layers": ["In1_Cu"]}]}
        m2 = pl.Model.build(b, cfg_inner)
        check("inner-layer-only keepout does not reject F.Cu SMD part",
              not m2.in_keepout(b.parts["CN1"], r_cn1))

        cfg_bot = {"keepouts": [{"name": "k3", "x1": 0, "y1": 0, "x2": 20, "y2": 20, "layers": ["B_Cu"]}]}
        m3 = pl.Model.build(b, cfg_bot)
        check("B.Cu-only keepout does not reject F.Cu SMD part",
              not m3.in_keepout(b.parts["CN1"], r_cn1))

        # repair_pads restores angles on space-indented (KiCad 10) rotated footprints.
        lib = Path(td) / "test.pretty"
        lib.mkdir()
        (lib / "R_0603.kicad_mod").write_text(
            '(footprint "R_0603"\n'
            '  (pad "1" smd rect (at -0.775 0) (size 0.9 0.95) (layers "F.Cu"))\n'
            '  (pad "2" smd rect (at 0.775 0) (size 0.9 0.95) (layers "F.Cu"))\n'
            ')\n',
            encoding="utf-8",
        )
        rp_cfg = Path(td) / "rp.toml"
        rp_cfg.write_text('[project]\nfootprint_lib = "test.pretty"\n', encoding="utf-8")
        rp_pcb = Path(td) / "rp.kicad_pcb"
        rp_pcb.write_text(
            '(kicad_pcb\n'
            '  (net 0 "")\n'
            '  (net 1 "GND")\n'
            '  (footprint "test:R_0603"\n'
            '    (layer "F.Cu")\n'
            '    (at 10 20 90)\n'
            '    (property "Reference" "R1")\n'
            '    (pad "1" smd rect\n'
            '      (at 9.225 20)\n'
            '      (size 0.9 0.95)\n'
            '    )\n'
            '    (pad "2" smd rect\n'
            '      (at 10.775 20)\n'
            '      (size 0.9 0.95)\n'
            '    )\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        proc = subprocess.run(
            [sys.executable, str(HERE / "repair_pads.py"),
             "--board", str(rp_pcb), "--config", str(rp_cfg)],
            capture_output=True, text=True,
        )
        fixed_text = rp_pcb.read_text(encoding="utf-8")
        js = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.returncode == 0 else {}
        check("repair_pads restores rotated pad angles on space-indented KiCad 10 footprints",
              proc.returncode == 0 and js.get("repaired") == 1
              and "(at -0.775 0 90)" in fixed_text and "(at 0.775 0 90)" in fixed_text,
              f"rc={proc.returncode} {js} {proc.stderr} {fixed_text}")


def main() -> int:
    geometry_tests()
    score_tests()
    legality_tests()
    placer_tests()
    config_tests()
    regression_tests()
    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
