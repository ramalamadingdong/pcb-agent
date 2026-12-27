#!/usr/bin/env python3
"""The passes that lay and remove copper after the router, on small boards.

    ./run.sh python3 scripts/build/test_finish.py      (needs pcbnew)

Each case is one fault, on the smallest board that shows it (_testboard.py).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import pcbnew  # noqa: F401
except ImportError:
    print("SKIP  the finishing passes: no pcbnew here (run under ./run.sh)")
    raise SystemExit(0)
from _testboard import TestBoard, tracks  # noqa: E402

failures: list[str] = []


def check(name: str, cond: bool, detail: object = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def run(script: str, board: Path, toml: str, *extra: str) -> tuple[int, dict, str]:
    """(exit code, the pass's JSON line, what it said)."""
    cfg = board.parent / "board.toml"
    cfg.write_text(toml, encoding="utf-8")
    net = board.with_name("netlist.csv")
    p = subprocess.run([sys.executable, str(HERE / script), "--board", str(board), "--config", str(cfg),
                        "--netlist", str(net), *extra], capture_output=True, text=True,
                       env={**os.environ, "PCB_AGENT_STRICT_SETTINGS": "1"})
    lines = [ln for ln in p.stdout.splitlines() if ln.startswith("{")]
    return p.returncode, json.loads(lines[-1]) if lines else {}, p.stderr


FOUR = "[build]\nwidth_mm = 40\nheight_mm = 30\nlayers = 4\n[layers]\nplanes = [\"In1_Cu\"]\n"


def bond_widths(td: Path) -> None:
    """A pad is tied to its plane by a stub that the gerber check accepts."""
    def board(name: str) -> Path:
        b = TestBoard(40, 30, layers=4)
        b.pour("GND", "In1.Cu")
        b.part("R1", 12, 15, [("1", -0.8, 0, 0.8, 0.9, "GND"), ("2", 0.8, 0, 0.8, 0.9, "SIG")])
        b.part("R2", 28, 15, [("1", -0.8, 0, 0.8, 0.9, "GND"), ("2", 0.8, 0, 0.8, 0.9, "SIG")])
        return b.save(td / f"{name}.kicad_pcb")

    power = '[nets.power]\npatterns = ["GND"]\nclass_width_mm = 0.5\nmin_width_mm = 0.4\n'
    for name, toml, least in (("a power net", power, 0.4),
                              ("a power net that a plane feeds", power + 'plane_fed = ["GND"]\n', 0.2),
                              ("one whose stub is longer than stub_max_mm",
                               power + 'plane_fed = ["GND"]\nstub_max_mm = 0.3\n', 0.4),
                              ("any other net", "", 0.2)):
        path = board(name.replace(" ", "_"))
        rc, said, err = run("post_route_fix.py", path, FOUR + toml)
        stubs = [t for t in tracks(path) if t["net"] == "GND" and not t["via"]]
        vias = [t for t in tracks(path) if t["net"] == "GND" and t["via"]]
        check(f"the stub that ties {name} to its plane is {least} mm wide or more",
              rc == 0 and len(vias) == 2 and len(stubs) >= 2 and min(t["width"] for t in stubs) >= least,
              f"exit {rc}, {len(vias)} via(s), widths {[t['width'] for t in stubs]} {err[-300:]}")


def pour_links(td: Path) -> None:
    """A part with a via of its own, out of reach of the plane: the link from
    there to the plane is as wide as the net has to be."""
    for name, toml, least in (("a power net", '[nets.power]\npatterns = ["GND"]\nclass_width_mm = 0.7\n'
                               'min_width_mm = 0.6\n', 0.6), ("any other net", "", 0.4)):
        b = TestBoard(40, 30, layers=4)
        b.pour("GND", "In1.Cu", (0.5, 0.5, 15, 29.5))
        b.part("R1", 8, 15, [("1", -0.8, 0, 0.8, 0.9, "GND"), ("2", 0.8, 0, 0.8, 0.9, "SIG")])
        b.part("R2", 32, 15, [("1", -0.8, 0, 0.8, 0.9, "GND"), ("2", 0.8, 0, 0.8, 0.9, "SIG")])
        for x in (7.2, 31.2):
            b.track("GND", "F.Cu", [(x, 15), (x, 17)], 0.4)
            b.via("GND", x, 17)
        path = b.save(td / f"{name.replace(' ', '_')}.kicad_pcb")
        rc, said, err = run("post_route_fix.py", path, FOUR + toml)
        link = [t["width"] for t in tracks(path) if t["net"] == "GND" and t["layer"] == "B.Cu"]
        check(f"the link that takes {name} to its plane is {least} mm wide or more",
              rc == 0 and said.get("unfixed") == [] and link and min(link) >= least,
              f"exit {rc} {link} {err[-400:]}")


def thin_stubs(td: Path) -> None:
    """A power pin between its neighbours, where only a stub thinner than the
    net's least width fits: laid when the board accepts it, and said so when not."""
    toml = FOUR.replace('"In1_Cu"', '"In1_Cu", "In2_Cu"') \
        + '[nets.power]\npatterns = ["VCORE"]\nclass_width_mm = 0.5\nmin_width_mm = 0.5\n'
    accept = '[[nets.power.accept]]\nnet = "VCORE"\nmin_width_mm = 0.2\nreason = "a test"\n'
    for name, extra, laid in (("accepted", accept, True),
                              ("accepted on its layer", accept + 'layer = "F_Cu"\n', True),
                              ("accepted on another layer", accept + 'layer = "B_Cu"\n', False),
                              ("not accepted", "", False)):
        b = TestBoard(40, 30, layers=4)
        b.pour("GND", "In1.Cu")
        b.pour("VCORE", "In2.Cu")
        nets = ("SIG1", "SIG2", "VCORE", "SIG3", "SIG4")
        b.part("U1", 20, 15, [(str(n), n * 0.5 - 1.5, 0, 0.3, 1.0, net) for n, net in enumerate(nets, 1)])
        path = b.save(td / f"{name.replace(' ', '_')}.kicad_pcb")
        rc, said, err = run("post_route_fix.py", path, toml + extra)
        widths = [t["width"] for t in tracks(path) if t["net"] == "VCORE" and not t["via"]]
        if laid:
            check(f"a stub under the least width, {name}: laid",
                  rc == 0 and widths == [0.25] and said.get("unfixed") == [],
                  f"exit {rc} {widths} {err[-300:]}")
        else:
            check(f"a stub under the least width, {name}: open, and the way out is named",
                  not widths and said.get("unfixed") == ["VCORE"]
                  and all(w in err for w in ("0.5 mm wide", "plane_fed", "[[nets.power.accept]]")),
                  f"exit {rc} {widths} {err[-500:]}")


def narrow_links(td: Path) -> None:
    """A power net whose class width does not fit through the only gap."""
    def board(name: str, free: float) -> Path:
        """Two pads of VIN, and a wall between them with `free` mm open in it."""
        b = TestBoard(24, 12, layers=4)
        for layer in ("In1.Cu", "In2.Cu"):
            b.pour("GND", layer)
        b.via("GND", 2, 2)          # or the pass puts one in the middle, which is the gap
        for ref, x in (("R1", 5), ("R2", 19)):
            b.part(ref, x, 6, [("1", 0, 0, 1.5, 1.5, "VIN")])
        for layer in ("F.Cu", "B.Cu"):
            for part, ends in (("LOW", (0.3, 5.8 - free / 2)), ("HIGH", (6.2 + free / 2, 11.7))):
                b.track(f"{part}_{layer[0]}", layer, [(12, y) for y in ends], 0.4, locked=True)
        return b.save(td / f"{name}.kicad_pcb")

    head = FOUR.replace("= 40", "= 24").replace("= 30", "= 12").replace('"In1_Cu"', '"In1_Cu", "In2_Cu"')
    power = '[route.completion]\ngrid_mm = 0.1\n[nets.power]\npatterns = ["VIN"]\nclass_width_mm = 1.0\n'
    own = '[[route.critical]]\nname = "supply"\nnets = ["VIN"]\nreason = "a test"\nwidth_mm = 1.0\n'
    for script in ("post_route_fix.py", "finish_routes.py"):
        for name, free, toml, want in (
                ("room for the class width", 2.0, "min_width_mm = 0.3\n", {1.0}),
                ("room for the least width only", 0.8, "min_width_mm = 0.3\n", {0.3}),
                ("room for something between", 1.25, "min_width_mm = 0.3\n", {0.55}),
                ("no room for the least width", 0.75, "min_width_mm = 0.5\n", set()),
                ("no least width", 0.8, "", set()),
                ("a critical class with a width of its own", 0.8, "min_width_mm = 0.3\n" + own, set())):
            if own in toml and script == "post_route_fix.py":
                continue
            path = board(f"{script[:4]}-{name.replace(' ', '_')}", free)
            _rc, said, err = run(script, path, head + power + toml)
            got = {t["width"] for t in tracks(path) if t["net"] == "VIN" and not t["via"]}
            slim = {"VIN": min(want)} if want and want != {1.0} else {}
            check(f"{script}: {name}", got == want and said.get("narrowed_mm") == slim
                  and said.get("unfixed") == ([] if want else ["VIN"]),
                  f"{got} {said.get('narrowed_mm')} {said.get('unfixed')} {err[-400:]}")


def walled(td: Path, name: str, gap: float) -> Path:
    """Two pads of SIG, and between them a wall on both outer layers that is
    open for `gap` mm along the bottom edge."""
    b = TestBoard(40, 30, layers=4)
    for layer in ("In1.Cu", "In2.Cu"):
        b.pour("GND", layer)
    b.part("R1", 10, 15, [("1", 0, 0, 0.8, 0.9, "SIG")])
    b.part("R2", 30, 15, [("1", 0, 0, 0.8, 0.9, "SIG")])
    for layer in ("F.Cu", "B.Cu"):
        b.track(f"WALL_{layer[0]}", layer, [(20, gap), (20, 29.7)], 0.4, locked=True)
    return b.save(td / f"{name}.kicad_pcb")


def completion(td: Path) -> None:
    """The completion router keeps off the planes and the edge."""
    # board.toml is read by the gerber check as well, so both spellings of a
    # layer are in use. `In1.Cu` was nobody's plane, and got tracks.
    for one, two in (("In1_Cu", "In2_Cu"), ("In1.Cu", "In2.Cu")):
        path = walled(td, one.replace(".", "-"), 0.3)
        rc, _said, err = run("finish_routes.py", path, FOUR.replace('"In1_Cu"', f'"{one}", "{two}"'))
        inner = [t for t in tracks(path) if t["layer"] in ("In1.Cu", "In2.Cu")]
        check(f"a plane called {one} gets no track, though a net stays open for it",
              rc == 2 and not inner, f"exit {rc} {inner[:3]} {err[-300:]}")

    path = walled(td, "edge", 2.0)
    toml = FOUR.replace('"In1_Cu"', '"In1_Cu", "In2_Cu"')
    rc, _said, err = run("finish_routes.py", path, toml)
    way = [t for t in tracks(path) if t["net"] == "SIG" and not t["via"]]
    check("a net finds the way round the end of a wall", rc == 0 and bool(way), f"exit {rc} {err[-300:]}")
    path = walled(td, "edge", 2.0)
    rc, _said, err = run("finish_routes.py", path, toml + "[route]\nedge_clearance_mm = 1.6\n")
    low = min((y - t["width"] / 2 for t in tracks(path) if t["net"] == "SIG" and not t["via"]
               for _x, y in t["ends"]), default=9.0)
    check("... but not inside the board's edge clearance", rc in (0, 2) and low >= 1.6,
          f"exit {rc}, {low:.2f} mm {err[-300:]}")


CASES = (bond_widths, pour_links, thin_stubs, narrow_links, completion)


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
