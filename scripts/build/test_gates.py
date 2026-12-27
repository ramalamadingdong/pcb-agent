#!/usr/bin/env python3
"""The gates and the export, on small boards that are wrong in one place.

    ./run.sh python3 scripts/build/test_gates.py      (needs pcbnew and kicad-cli)

Each fault here once passed with every gate green. Beside each stands the same
board without it, since a gate that fails everything also catches the fault.
"""

from __future__ import annotations

import json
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
import drc_sample  # noqa: E402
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
    rc, _said, err = run("power_paths.py", pinched, SIZE)
    check("with no path declared it says that nothing was measured", rc == 0 and "SKIP" in err, f"exit {rc} {err[-300:]}")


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


CASES = (severities, drc, holes, edge, unfilled, paths, export)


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
