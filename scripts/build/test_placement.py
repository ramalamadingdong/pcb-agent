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
import score_placement  # noqa: E402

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
    # No track may reach a pad in an area that keeps them out: the pour does.
    no_tracks = [k for k in tomllib.loads((EX / "board.toml").read_text(encoding="utf-8"))["keepouts"]
                 if k.get("allow_pads") and k.get("allow_pours") and not k.get("allow_tracks")]
    hit = miss = 0
    for p in b.parts.values():
        turned = round(p.rot) % 180 == 90
        for pad in p.pads:
            if pad.net in ends and pad.net not in planes:
                x, y = bt.local_to_page(p.x, p.y, p.rot, pad.x, pad.y)
                fx, fy = b.to_frame(x, y)
                if any(k["x1"] <= fx <= k["x2"] and k["y1"] <= fy <= k["y2"] for k in no_tracks):
                    continue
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


def reserved_tests() -> None:
    """Placement-only obstacles: they bind the parts being placed, nothing else."""
    m = model()
    o = m.board.outline
    # a [[placement.keepout]] over the middle of the board, front side only
    cfg = dict(m.cfg)
    cfg["placement"] = dict(cfg.get("placement") or {})
    cfg["placement"]["keepout"] = [{"name": "plug access", "x1": 20, "y1": 20,
                                    "x2": 30, "y2": 30, "side": "front"}]
    cfg["fiducials"] = {"positions": [[10.0, 10.0]], "mask_dia_mm": 2.0, "clearance_mm": 0.6}
    cfg["rules"] = dict(cfg.get("rules") or {}, min_copper_edge_clearance_mm=0.5)
    m2 = pl.Model.build(m.board, cfg)
    check("[[placement.keepout]] is not read as a [placement] setting", m2.opts == m.opts)
    cx, cy = m2.board.to_page(25, 25)
    poses = m2.poses()
    poses["R3"] = (cx, cy, 0)
    check("a free part in a placement keepout is reported",
          any("placement keepout 'plug access'" in p for p in m2.problems(poses, ["R3"])),
          str(m2.problems(poses, ["R3"])))
    check("judging the whole board (anchored parts too) does not apply it",
          not any("placement keepout" in p for p in m2.problems(poses)))
    part = m2.board.parts["R3"]
    was = part.back
    part.back = True
    check("side = \"front\" does not bind a part on the back",
          not any("placement keepout" in p for p in m2.problems(poses, ["R3"])))
    part.back = was
    fx, fy = m2.board.to_page(10.0, 10.0)
    poses["R3"] = (fx + 1.0, fy, 0)
    check("a part under a fiducial's clearance ring is reported, before the fiducial exists",
          any("fiducial FID1" in p for p in m2.problems(poses, ["R3"])), str(m2.problems(poses, ["R3"])))
    # pads 0.4 mm from the edge: inside the 0.3 mm courtyard margin's reach, under the 0.5 mm copper rule
    box = pl.pad_extent(part)
    poses["R3"] = (o[0] + 0.4 - box[0], o[1] + 20, 0)
    probs = m2.problems(poses, ["R3"])
    check("pads nearer the edge than the copper-to-edge rule are reported",
          any("copper-to-edge" in p for p in probs), str(probs))
    # a peg outside its part's courtyard
    conn = next(r for r, p in sorted(m2.board.parts.items()) if p.through and r != "R3")
    cp = m2.board.parts[conn]
    saved_pads = list(cp.pads)
    # just outside the courtyard, on whichever side is well inside the board
    cands = [(cp.courtyard[2] + 2.0, 0.0), (cp.courtyard[0] - 2.0, 0.0),
             (0.0, cp.courtyard[3] + 2.0), (0.0, cp.courtyard[1] - 2.0)]
    lx, ly = next((x, y) for x, y in cands
                  if o[0] + 6 < pl.local_to_page(cp.x, cp.y, cp.rot, x, y)[0] < o[2] - 6
                  and o[1] + 6 < pl.local_to_page(cp.x, cp.y, cp.rot, x, y)[1] < o[3] - 6)
    peg = type(cp.pads[0])(number="", x=lx, y=ly, w=1.0, h=1.0, net="", through=True)
    cp.pads.append(peg)
    m3 = pl.Model.build(m2.board, cfg)
    check("a through pad outside the courtyard is found", conn in m3._stray())
    px, py = pl.local_to_page(cp.x, cp.y, cp.rot, peg.x, peg.y)
    poses = m3.poses()
    poses["R3"] = (px, py, 0)
    check("a part placed over another part's stray hole is reported",
          any(f"hole of {conn}" in p for p in m3.problems(poses, ["R3"])),
          str(m3.problems(poses, ["R3"])))
    cp.pads[:] = saved_pads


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


def plan_file_tests() -> None:
    """A floor plan to score, from an editor that marks its files, or writes another encoding."""
    m = model()
    ref = min(m.board.parts)
    plan = f'[[floorplan.place]]\nref = "{ref}"\nx = 11\ny = 12\n'
    said = {}
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "plan.toml"
        for name, data in (("marked", plan.encode("utf-8-sig")), ("UTF-16", plan.encode("utf-16"))):
            path.write_bytes(data)
            err, poses = io.StringIO(), m.poses()
            try:
                with contextlib.redirect_stderr(err):
                    moved = score_placement.apply_floorplan(m, poses, path)
                said[name] = moved, [round(v, 3) for v in m.board.to_frame(*poses[ref][:2])]
            except SystemExit:
                said[name] = err.getvalue()
    check("a floor plan with a byte-order mark is read", said["marked"] == ([ref], [11, 12]), str(said))
    check("... and one in UTF-16 is refused by name", "plan.toml" in said["UTF-16"] and "UTF-8" in said["UTF-16"],
          str(said))


def main() -> int:
    geometry_tests()
    score_tests()
    plan_file_tests()
    legality_tests()
    reserved_tests()
    placer_tests()
    config_tests()
    regression_tests()
    check("autoplace default effort: 400 for a small board, falls with the square above 60 parts",
          ap.default_effort(30) == 400 and ap.default_effort(60) == 400
          and ap.default_effort(200) == 36 and ap.default_effort(2000) == 10)
    u = "11111111-2222-3333-4444-555555555555"
    txt = f'(fp (uuid "{u}") (pad (uuid "{u}")) (pad (uuid {u})) (x (uuid "aaaaaaaa-2222-3333-4444-555555555555")))'
    out, n = bt.unique_uuids(txt, "board")
    again, n2 = bt.unique_uuids(out, "board")
    ids = bt._UUID_RE.findall(out)
    check("repeated uuids each get their own id, the first keeps it, a second run changes nothing",
          n == 2 and len(set(ids)) == 4 and ids[0] == u and n2 == 0 and again == out
          and bt.unique_uuids(txt, "board")[0] == out, f"{n} {ids}")
    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
