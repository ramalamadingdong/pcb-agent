#!/usr/bin/env python3
"""Tests for pipeline improvements across post_route_fix, export_dsn, route,
silk_finish, apply_netclasses, generate_schematic, export_fab, run_hooks, and
check_placement.

Pure-Python checks always run; pcbnew/kicad-cli board tests run when pcbnew
is importable (inside the pcb-agent container via `./run.sh`).
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import traceback
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
EXAMPLE = REPO / "examples" / "unoq-power-shield"
sys.path.insert(0, str(HERE))

import _lib  # noqa: E402
import _rules  # noqa: E402
import export_fab  # noqa: E402

failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def run_py(script: str, *argv: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(HERE / script), *argv],
        capture_output=True,
        text=True,
        env=env,
    )


def last_json(stdout: str) -> dict:
    for line in reversed(stdout.strip().splitlines()):
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            continue
    return {}


# ---------------------------------------------------------------------------
# Pure-Python tests (run everywhere)
# ---------------------------------------------------------------------------


def test_project_rules() -> None:
    # Derived min from [route] and [[fanout.target]]
    doc: dict = {}
    cfg = {
        "route": {"via_size_mm": 0.6, "via_drill_mm": 0.3, "track_width_mm": 0.2},
        "fanout": {
            "target": [
                {"ref": "U2", "via_size_mm": 0.45, "via_drill_mm": 0.20, "track_width_mm": 0.15}
            ]
        },
    }
    applied = _lib.sync_project_rules(doc, cfg)
    rules = doc["board"]["design_settings"]["rules"]
    check("project rules derive 0.45/0.20 from [[fanout.target]]",
          rules["min_via_diameter"] == 0.45
          and rules["min_through_hole_diameter"] == 0.20
          and rules["min_track_width"] == 0.15,
          str(rules))

    # Explicit [rules] wins over derived values
    doc2: dict = {"board": {"design_settings": {"rules": {"min_via_diameter": 0.5, "min_through_hole_diameter": 0.3}}}}
    cfg2 = {
        "rules": {"min_via_diameter_mm": 0.40, "min_through_hole_diameter_mm": 0.20, "min_via_annular_width_mm": 0.08},
        "route": {"via_size_mm": 0.6, "via_drill_mm": 0.3},
    }
    _lib.sync_project_rules(doc2, cfg2)
    r2 = doc2["board"]["design_settings"]["rules"]
    check("explicit [rules] overrides .kicad_pro values",
          r2["min_via_diameter"] == 0.40
          and r2["min_through_hole_diameter"] == 0.20
          and r2["min_via_annular_width"] == 0.08,
          str(r2))

    # End-to-end apply_netclasses.py writes rules into .kicad_pro
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        board = td_p / "b.kicad_pcb"
        board.write_text("(kicad_pcb (net 1 \"GND\"))\n")
        nl = td_p / "netlist.csv"
        nl.write_text("Net,RefDes,Pin\nGND,U1,1\nSIG,U1,2\n")
        toml = td_p / "board.toml"
        toml.write_text(
            '[nets.power]\npatterns = ["GND"]\nclass_width_mm = 0.3\n'
            '[route]\nvia_size_mm = 0.6\nvia_drill_mm = 0.3\n'
            '[[fanout.target]]\nref = "U1"\ntrack_width_mm = 0.18\nvia_size_mm = 0.45\nvia_drill_mm = 0.20\n'
        )
        p = run_py("apply_netclasses.py", "--board", str(board), "--netlist", str(nl), "--config", str(toml))
        pro = json.loads((td_p / "b.kicad_pro").read_text())
        pr = pro["board"]["design_settings"]["rules"]
        check("apply_netclasses writes min_via_diameter=0.45 and min_through_hole_diameter=0.20",
              p.returncode == 0 and pr["min_via_diameter"] == 0.45 and pr["min_through_hole_diameter"] == 0.20,
              f"rc={p.returncode} rules={pr}")

        # A class of somebody's own, for a net that needs more room than the
        # rest: it was given the board's clearance and via like the power class.
        hv = {"name": "HV", "clearance": 1.5, "track_width": 0.5, "via_diameter": 0.8, "via_drill": 0.4}
        mine = {"netclass": "HV", "pattern": "SIG"}
        (td_p / "b.kicad_pro").write_text(json.dumps({"net_settings": {
            "classes": [hv, {"name": "Power", "clearance": 0.4}],
            "netclass_patterns": [{"netclass": "Power", "pattern": "VCC*"}, mine]}}))
        p = run_py("apply_netclasses.py", "--board", str(board), "--netlist", str(nl), "--config", str(toml))
        ns = json.loads((td_p / "b.kicad_pro").read_text())["net_settings"]
        got = {c["name"]: c for c in ns["classes"]}
        check("a net class of somebody's own is left as it is, and named",
              p.returncode == 0 and got.get("HV") == hv and mine in ns["netclass_patterns"]
              and last_json(p.stdout).get("other_classes") == ["HV"],
              f"rc={p.returncode} {got.get('HV')} {ns['netclass_patterns']}")
        ours = {name: (c.get("clearance"), c.get("via_diameter"), c.get("track_width"))
                for name, c in got.items() if name != "HV"}
        check("... and the two that are ours get the board's, Default made where there was none",
              ours == {"Default": (0.15, 0.6, 0.25), "Power": (0.15, 0.6, 0.3)}, str(ours))

    # The forms are what KiCad 10 was measured to take as that one name; what
    # it makes of them is test_front.py's `classes`.
    from apply_netclasses import class_pattern
    want = {"VCC": "VCC", "VDD*": "VDD[*]", "V?": "V[?]", "D+": "D[+]", "V1.8": "V1[.]8",
            "VIN|VOUT": "VIN[|]VOUT", "V{2}": "V[{]2[}]", "V(1)": "V[(]1[)]", "D[0]": r"D\[0\]",
            "V^2": r"V\^2", "V\\1": r"V\\1", "A B": "A B", "/pwr/V-": "/pwr/V-"}
    got = {net: class_pattern(net) for net in want}
    check("a net's name is written so that no sign in it means more than itself", got == want,
          str({k: v for k, v in got.items() if v != want[k]}))


def test_bom_dnp_and_rot180() -> None:
    from check_config import Bom, bom_faults

    cfg = {
        "parts": {
            "R46": {"dnp": True},
            "R47": {},
            "R48": {},
        },
        "fab": {"jlc": {"not_assembled": [{"ref": "J9", "reason": "hand soldered"}]}},
    }
    refs = {"R46", "R47", "R48", "J9"}

    # Clean match
    errs, _notes = bom_faults(refs, cfg, Bom("bom.csv", {"R47", "R48"}, True))
    check("bom<->dnp clean match passes", errs == [], str(errs))

    # Direction 1: dnp=true part present in bom_csv
    errs, _notes = bom_faults(refs, cfg, Bom("bom.csv", {"R46", "R47", "R48"}, True))
    check("bom<->dnp catches dnp=true part present in bom.csv (R46)",
          len(errs) == 1 and "R46" in errs[0], str(errs))

    # Direction 2: non-DNP part missing from bom_csv
    errs, _notes = bom_faults(refs, cfg, Bom("bom.csv", {"R48"}, True))
    check("bom<->dnp catches non-DNP part missing from bom.csv (R47)",
          len(errs) == 1 and "R47" in errs[0], str(errs))

    # Example board passes bom<->dnp cleanly
    ex_cfg = _lib.load_config(EXAMPLE / "board.toml")
    ex_refs = {ref for _n, ref, _p in _lib.read_netlist(EXAMPLE / "netlist.csv")}
    ex_errs = bom_faults(ex_refs, ex_cfg, Bom("bom.csv", set(_lib.load_bom(EXAMPLE / "bom.csv")), True))
    check("example unoq-power-shield passes bom<->dnp validation", ex_errs == ([], []), str(ex_errs))

    # JLC rot180 warnings
    kept_sot = [
        ["Q1", "BSS138", "SOT-23", "10", "10", "0", "top"],
        ["D1", "BZT52C12", "D_SOD-123", "20", "10", "0", "top"],
        ["D2", "LED", "LED_0603_1608Metric", "30", "10", "0", "top"],
        ["R1", "10k", "R_0603_1608Metric", "40", "10", "0", "top"],
    ]
    said = export_fab.unmeasured_turns(kept_sot, {}, set()) or ""
    check("export_fab names the SOT-23, SOD and LED parts nobody measured, and no other",
          all(r in said for r in ("Q1", "D1", "D2")) and "R1" not in said, said)
    said = export_fab.unmeasured_turns(kept_sot, {}, {"Q1"}) or ""
    check("... but not the one that has a correction", "Q1" not in said and "D1" in said, said)
    check("... and nothing when all of them have",
          export_fab.unmeasured_turns(kept_sot, {}, {"Q1", "D1", "D2"}) is None)
    said = export_fab.unmeasured_turns([["Q9", "x", "custom", "1", "1", "0", "top"]],
                                       {"Q9": "SOT-23"}, set()) or ""
    check("... going by the BOM's name when KiCad's says nothing", "Q9 (custom)" in said, said)


def test_hooks() -> None:
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        board = td_p / "b.kicad_pcb"
        board.write_text('(kicad_pcb\n  (net 1 "GND")\n)\n')
        nl = td_p / "netlist.csv"
        nl.write_text("Net,RefDes,Pin\nGND,U1,1\n")
        marker = td_p / "marker.txt"

        # 1. No [hooks] configured -> fast no-op
        cfg_empty = td_p / "empty.toml"
        cfg_empty.write_text('[board]\nname = "t"\n')
        p = run_py("run_hooks.py", "--stage", "pre_snapshot", "--board", str(board),
                   "--config", str(cfg_empty), "--netlist", str(nl))
        d = last_json(p.stdout)
        check("run_hooks with no [hooks] is a clean no-op",
              p.returncode == 0 and d.get("hooks_run") == [], f"rc={p.returncode} d={d}")

        # 2. Bare .py script + shell command with placeholders and env vars
        hook_py = td_p / "my_hook.py"
        hook_py.write_text(
            "import os, sys\n"
            "from pathlib import Path\n"
            "Path('marker.txt').write_text('py:' + os.environ['PCB_STAGE'] + ':' + ' '.join(sys.argv[1:]) + '\\n')\n"
        )
        cfg_hooks = td_p / "hooks.toml"
        cfg_hooks.write_text(
            '[hooks]\n'
            'pre_snapshot = ["my_hook.py", "{python} -c \\"from pathlib import Path; '
            'p = Path(\'marker.txt\'); p.write_text(p.read_text() + \'sh:{board}\')\\""]\n'
        )
        p = run_py("run_hooks.py", "--stage", "pre_snapshot", "--board", str(board),
                   "--config", str(cfg_hooks), "--netlist", str(nl))
        d = last_json(p.stdout)
        mtext = marker.read_text() if marker.exists() else ""
        check("run_hooks executes bare .py and placeholder shell commands in order",
              p.returncode == 0
              and len(d.get("hooks_run", [])) == 2
              and "py:pre_snapshot:--board" in mtext
              and f"sh:{board.resolve()}" in mtext,
              f"rc={p.returncode} d={d} mtext={mtext!r}")

        # 2b. A folder with a space, a quote and a $ in its name: the paths go
        # in bare, in double quotes, in single quotes and glued to an option.
        odd = td_p / "Ann's $5 board"
        odd.mkdir()
        shutil.copy(board, odd / "b.kicad_pcb")
        (odd / "say.py").write_text("import json, sys\njson.dump(sys.argv[1:], open('args.json', 'w'))\n")
        cmd = "{python} say.py {board} \"{board}\" '{board}' --at={board_dir}/x ${HOME:+home} ${board}."
        (odd / "hooks.toml").write_text(f"[hooks]\npost_route = {json.dumps(cmd)}\n")
        p = run_py("run_hooks.py", "--stage", "post_route", "--board", str(odd / "b.kicad_pcb"),
                   "--config", str(odd / "hooks.toml"), "--netlist", str(nl))
        got = json.loads((odd / "args.json").read_text()) if (odd / "args.json").exists() else None
        here = str((odd / "b.kicad_pcb").resolve())
        check("a hook gets its paths whole from a folder with a space, a quote and a $ in its name",
              got == [here, here, here, f"--at={odd.resolve()}/x", "home", "."], f"rc={p.returncode} {got}")

        # 2c. A script of its own, given with its folder and nothing else
        (odd / "hooks.toml").write_text('[hooks]\npost_route = "{board_dir}/say.py"\n')
        p = run_py("run_hooks.py", "--stage", "post_route", "--board", str(odd / "b.kicad_pcb"),
                   "--config", str(odd / "hooks.toml"), "--netlist", str(nl))
        check("a hook may be written {board_dir}/x.py", p.returncode == 0
              and json.loads((odd / "args.json").read_text())[:2] == ["--board", here], p.stderr[-200:])

        # 3. Failing hook exits non-zero
        cfg_fail = td_p / "fail.toml"
        cfg_fail.write_text('[hooks]\npost_route = ["exit 7"]\n')
        p = run_py("run_hooks.py", "--stage", "post_route", "--board", str(board),
                   "--config", str(cfg_fail), "--netlist", str(nl))
        check("run_hooks fails when a hook exits non-zero", p.returncode != 0, f"rc={p.returncode}")


def test_route_timeout() -> None:
    """Verify route.py enforces [route] timeout_s / --timeout and kills the child."""
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        # Create a minimal fake jar containing a manifest & stub .class (Java 17 = major 61)
        jar = td_p / "freerouting-2.0.0.jar"
        with zipfile.ZipFile(jar, "w") as z:
            z.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\nMain-Class: FakeMain\n")
            z.writestr("FakeMain.class", b"\xca\xfe\xba\xbe\x00\x00\x00\x3d")

        # Fake java script: prints version on -version, sleeps 30s on -jar
        fake_java = td_p / "fake_java"
        fake_java.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "-version" ]; then echo \'openjdk version "21.0.1"\' >&2; exit 0; fi\n'
            'echo "Starting fake router..."\n'
            "sleep 30\n"
        )
        fake_java.chmod(fake_java.stat().st_mode | stat.S_IEXEC)

        # Fake kicad-cli that passes preflight
        fake_kcli = td_p / "fake_kcli"
        fake_kcli.write_text("#!/bin/sh\necho 10.0.0\n")
        fake_kcli.chmod(fake_kcli.stat().st_mode | stat.S_IEXEC)

        # Skip full pcbnew export_dsn if pcbnew is absent; otherwise run the real route.py
        try:
            import pcbnew  # noqa: F401
            have_pcbnew = True
        except ImportError:
            have_pcbnew = False
        if not have_pcbnew:
            return

        snap = td_p / "pre_route.kicad_pcb"
        shutil.copyfile(EXAMPLE / "pre_route.kicad_pcb", snap)
        board = td_p / "unoq-power-shield.kicad_pcb"
        cfg = td_p / "board.toml"
        cfg.write_text((EXAMPLE / "board.toml").read_text() + "\n")
        shutil.copyfile(EXAMPLE / "unoq-power-shield.kicad_pro", td_p / "unoq-power-shield.kicad_pro")
        env = dict(os.environ)
        env["FREEROUTING_JAR"] = str(jar)
        env["FREEROUTING_JAVA"] = str(fake_java)
        env["KICAD_CLI"] = str(fake_kcli)
        import time
        t0 = time.monotonic()
        p = run_py(
            "route.py",
            "--board", str(board),
            "--snapshot", str(snap),
            "--netlist", str(EXAMPLE / "netlist.csv"),
            "--config", str(cfg),
            "--timeout", "2",
            env=env,
        )
        elapsed = time.monotonic() - t0
        fr_log = td_p / "freerouting.log"
        check("route.py times out promptly, kills process group, writes freerouting.log",
              p.returncode != 0
              # Three attempts, each cut off after 2 s of a 30 s sleep: 90 s if
              # nothing were killed. The rest is start-up time, which on a busy
              # machine passed a 15 s limit and failed a sound route.py.
              and elapsed < 60.0
              and "timed out" in p.stderr.lower()
              and fr_log.exists()
              and "Starting fake router" in fr_log.read_text(),
              f"rc={p.returncode} elapsed={elapsed:.1f}s stderr={p.stderr[-200:]!r}")
        check("a timeout is retried with fewer passes, not repeated as it was",
              "max passes: 100" in p.stderr and "max passes: 20" in p.stderr
              and "max passes: 4" in p.stderr and p.stderr.count("max passes: 100") == 1,
              p.stderr[-400:])
        check("after the pass budget is spent the ladder stops instead of timing out again",
              "would time out the same way" in p.stderr and "edge_clearance_mm = 0." not in
              "".join(l for l in p.stderr.splitlines() if l.startswith("=== route attempt")),
              p.stderr[-400:])
    import route
    check("fewer_passes: 100 -> 20 -> 4 -> 1 -> stop",
          [route.fewer_passes(n) for n in (100, 20, 4, 1)] == [20, 4, 1, None])


def test_thermal_via_grid() -> None:
    """[[fanout.thermal_vias]] count / pitch_mm / grid (needs kicad_tools: container)."""
    try:
        import fanout
    except ImportError:
        return
    check("thermal via grid: 4 at 1.2 mm is a centred 2 x 2",
          sorted(fanout.grid_offsets(4, 1.2)) == [(-0.6, -0.6), (-0.6, 0.6), (0.6, -0.6), (0.6, 0.6)])
    check("thermal via grid: 3 is two and a centred one",
          fanout.grid_offsets(3, 1.0) == [(-0.5, -0.5), (0.5, -0.5), (0.0, 0.5)])
    check("thermal via grid: grid = [4, 1] is a row",
          fanout.grid_offsets(4, 1.0, (4, 1)) == [(-1.5, 0.0), (-0.5, 0.0), (0.5, 0.0), (1.5, 0.0)])
    tv = fanout.load_thermal_vias({"fanout": {"thermal_vias": [
        {"ref": "U7", "pad": "9", "net": "VSYS", "count": 4, "pitch_mm": 1.2, "offset_mm": [1.0, 0.0]},
        {"ref": "U1", "pad": "29"}]}})
    check("count expands to one via per grid point, on top of offset_mm; a plain entry is one via",
          len(tv) == 5 and sorted(t.offset for t in tv[:4])[0] == (0.4, -0.6)
          and tv[4].offset == (0.0, 0.0), str([t.offset for t in tv]))
    # the lane past a ring-A via must take a track at rule + margin
    spec0, _ = fanout.derive_target(0.5, {}, 0.15)
    spec1, _ = fanout.derive_target(0.5, {}, 0.15, fanout.lane_margin({}))
    gap = lambda s: 0.5 - s.via_size / 2 - s.track_width / 2
    check("auto fanout sizes the via so a track can pass it with the router's margin",
          spec0.via_size == 0.5 and spec1 is not None and spec1.via_size == 0.48
          and gap(spec1) >= 0.15 + 0.01 - 1e-9 and spec1.via_drill >= 0.2,
          f"{spec0} {spec1}")
    check("the lane margin is the larger of eps_mm and router_margin_mm",
          fanout.lane_margin({}) == 0.01
          and fanout.lane_margin({"route": {"router_margin_mm": 0.03}}) == 0.03
          and fanout.lane_margin({"route": {"router_margin_mm": 0.0}}) == 0.001)
    try:
        fanout.load_thermal_vias({"fanout": {"thermal_vias": [
            {"ref": "U7", "pad": "9", "count": 4, "pitch_mm": 0.3}]}})
        refused = False
    except SystemExit:
        refused = True
    check("a pitch under the via size is refused", refused)


# ---------------------------------------------------------------------------
# pcbnew / KiCad container tests
# ---------------------------------------------------------------------------


def test_pcbnew_suite() -> None:
    try:
        import pcbnew  # noqa: F401
    except ImportError:
        print("SKIP  pcbnew tests (no pcbnew on host; run under ./run.sh)")
        return

    import check_placement
    import silk_finish
    from _testboard import write_netlist

    # --- [[zones.pour]] polygon + keep_tracks_out ---
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        board = td_p / "b.kicad_pcb"
        shutil.copyfile(EXAMPLE / "pre_route.kicad_pcb", board)
        shutil.copyfile(EXAMPLE / "unoq-power-shield.kicad_pro", td_p / "b.kicad_pro")
        toml = (EXAMPLE / "board.toml").read_text()
        old = "bbox = [2.0, 12.0, 21.5, 30.0]"
        assert old in toml
        cfg = td_p / "board.toml"
        cfg.write_text(toml.replace(
            old, "polygon = [[2.0, 12.0], [21.5, 12.0], [21.5, 20.0], [10.0, 20.0], "
                 "[10.0, 30.0], [2.0, 30.0]]\nkeep_tracks_out = true"))
        runs = [run_py("zones.py", "--board", str(board), "--config", str(cfg),
                       "--netlist", str(EXAMPLE / "netlist.csv")) for _ in range(2)]
        zb = pcbnew.LoadBoard(str(board))
        vin = [z for z in zb.Zones() if not z.GetIsRuleArea() and z.GetNetname() == "VIN"]
        guards = [z for z in zb.Zones() if z.GetIsRuleArea()
                  and z.GetZoneName().startswith("POUR_NOTRACK_VIN_F")]
        check("a polygon pour is one zone with the corners given",
              runs[0].returncode == 0 and len(vin) == 1
              and vin[0].Outline().Outline(0).PointCount() == 6,
              f"rc={runs[0].returncode} {runs[0].stderr[-300:]}")
        check("keep_tracks_out lays a no-track area under the pour that still allows vias and pads",
              len(guards) == 1 and guards[0].GetDoNotAllowTracks()
              and not guards[0].GetDoNotAllowVias() and not guards[0].GetDoNotAllowPads()
              and guards[0].GetLayer() == vin[0].GetLayer())
        check("re-running zones.py rebuilds the no-track area instead of stacking a second one",
              runs[1].returncode == 0 and len(guards) == 1)
        bad = td_p / "bad.toml"
        bad.write_text(toml.replace(old, old + "\npolygon = [[0, 0], [1, 0], [1, 1]]"))
        p_bad = run_py("zones.py", "--board", str(board), "--config", str(bad),
                       "--netlist", str(EXAMPLE / "netlist.csv"))
        check("bbox and polygon on one pour is refused", p_bad.returncode != 0
              and "both bbox and polygon" in p_bad.stderr, p_bad.stderr[-200:])

    # --- same-net pours that overlap at one priority are refused before the build ---
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        board = td_p / "b.kicad_pcb"
        shutil.copyfile(EXAMPLE / "pre_route.kicad_pcb", board)
        shutil.copyfile(EXAMPLE / "unoq-power-shield.kicad_pro", td_p / "b.kicad_pro")
        toml = (EXAMPLE / "board.toml").read_text()
        old = "bbox = [2.0, 12.0, 21.5, 30.0]"
        i0 = toml.rindex("[[zones.pour]]", 0, toml.index(old))
        i1 = toml.index("\n\n", toml.index(old))
        cfg = td_p / "board.toml"
        cfg.write_text(toml[:i1] + "\n\n" + toml[i0:i1].replace(old, "bbox = [20.0, 12.0, 25.0, 30.0]")
                       + toml[i1:])
        before = board.read_bytes()
        p_lap = run_py("zones.py", "--board", str(board), "--config", str(cfg),
                       "--netlist", str(EXAMPLE / "netlist.csv"))
        check("zones.py refuses the pair and leaves the board as it was",
              p_lap.returncode != 0 and "zones_intersect" in p_lap.stderr
              and board.read_bytes() == before, p_lap.stderr[-300:])

    # --- a silk marking is only warned off pads open on its own side ---
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        src = pcbnew.LoadBoard(str(EXAMPLE / "pre_route.kicad_pcb"))
        fx, fy = _lib.board_frame(src)
        spot = None
        for fp in src.GetFootprints():
            for pad in fp.Pads():
                if pad.IsOnLayer(pcbnew.F_Cu) and not pad.IsOnLayer(pcbnew.B_Cu):
                    spot = (round(pcbnew.ToMM(pad.GetPosition().x) - fx, 3),
                            round(fy - pcbnew.ToMM(pad.GetPosition().y), 3),
                            f"{fp.GetReference()}.{pad.GetNumber()}")
                    break
            if spot:
                break
        toml = (EXAMPLE / "board.toml").read_text()
        got = {}
        for side in ("F_SilkS", "B_SilkS"):
            board = td_p / f"{side}.kicad_pcb"
            shutil.copyfile(EXAMPLE / "pre_route.kicad_pcb", board)
            shutil.copyfile(EXAMPLE / "unoq-power-shield.kicad_pro", td_p / f"{side}.kicad_pro")
            cfg = td_p / f"{side}.toml"
            cfg.write_text(toml + f'\n[[silk.text]]\ntext = "MARK"\nx = {spot[0]}\ny = {spot[1]}\n'
                                  f'size = 0.8\nlayer = "{side}"\n')
            r_s = run_py("silk_finish.py", "--board", str(board), "--config", str(cfg),
                         "--netlist", str(EXAMPLE / "netlist.csv"))
            got[side] = (r_s.returncode, [w for w in json.loads(r_s.stdout.strip().splitlines()[-1])
                                          ["warnings"] if '"MARK"' in w])
        check("a top marking over a top-side pad is warned about, naming the pad",
              got["F_SilkS"][0] == 0 and len(got["F_SilkS"][1]) == 1
              and spot[2] in got["F_SilkS"][1][0], str(got["F_SilkS"]))
        check("the same marking on the bottom, where that pad has no opening, is not",
              got["B_SilkS"] == (0, []), str(got["B_SilkS"]))

    # --- a fanned-out part's pin with no copper leaving it is named before the route ---
    with tempfile.TemporaryDirectory() as td:
        import check_escapes
        td_p = Path(td)
        be = pcbnew.BOARD()
        e = pcbnew.PCB_SHAPE(be)
        e.SetShape(pcbnew.SHAPE_T_RECT)
        e.SetStart(pcbnew.VECTOR2I(0, 0))
        e.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(30), pcbnew.FromMM(20)))
        e.SetLayer(pcbnew.Edge_Cuts)
        be.Add(e)
        en = {}
        for nm in ("T", "V", "Z", "BARE", "LONE"):
            en[nm] = pcbnew.NETINFO_ITEM(be, nm)
            be.Add(en[nm])

        def part(ref, pads):
            fp = pcbnew.FOOTPRINT(be)
            fp.SetReference(ref)
            fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(pads[0][1]), pcbnew.FromMM(pads[0][2])))
            for num, x, y, net in pads:
                pad = pcbnew.PAD(fp)
                pad.SetNumber(num)
                pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
                pad.SetShape(pcbnew.F_Cu, pcbnew.PAD_SHAPE_RECT)
                pad.SetSize(pcbnew.F_Cu, pcbnew.VECTOR2I(pcbnew.FromMM(0.3), pcbnew.FromMM(0.8)))
                pad.SetLayerSet(pcbnew.PAD.SMDMask())
                pad.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y)))
                pad.SetNet(en[net])
                fp.Add(pad)
            be.Add(fp)
        part("U1", [("1", 5.0, 5, "T"), ("2", 7.0, 5, "V"), ("3", 9.0, 5, "Z"),
                    ("4", 11.0, 5, "BARE"), ("5", 13.0, 5, "LONE")])
        part("R1", [("1", 25.0, 15, "T"), ("2", 25.0, 16, "V"), ("3", 25.0, 17, "Z"),
                    ("4", 25.0, 18, "BARE")])
        t = pcbnew.PCB_TRACK(be)                       # pin 1: a stub
        t.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(5.0), pcbnew.FromMM(5.2)))
        t.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(5.0), pcbnew.FromMM(3.0)))
        t.SetWidth(pcbnew.FromMM(0.2))
        t.SetLayer(pcbnew.F_Cu)
        t.SetNet(en["T"])
        be.Add(t)
        v = pcbnew.PCB_VIA(be)                         # pin 2: a via on it
        v.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(7.0), pcbnew.FromMM(5.0)))
        v.SetWidth(pcbnew.F_Cu, pcbnew.FromMM(0.3))
        v.SetDrill(pcbnew.FromMM(0.15))
        v.SetNet(en["V"])
        be.Add(v)
        z = pcbnew.ZONE(be)                            # pin 3: its net's pour
        z.SetNet(en["Z"])
        z.SetLayer(pcbnew.F_Cu)
        z.SetIslandRemovalMode(pcbnew.ISLAND_REMOVAL_MODE_NEVER)
        o = z.Outline()
        o.NewOutline()
        for x, y in ((8, 4), (10, 4), (10, 9), (8, 9)):
            o.Append(pcbnew.FromMM(x), pcbnew.FromMM(y))
        be.Add(z)
        t2 = pcbnew.PCB_TRACK(be)                      # a BARE track that ends short of pin 4
        t2.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(11.0), pcbnew.FromMM(7.0)))
        t2.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(11.0), pcbnew.FromMM(9.0)))
        t2.SetWidth(pcbnew.FromMM(0.2))
        t2.SetLayer(pcbnew.F_Cu)
        t2.SetNet(en["BARE"])
        be.Add(t2)
        pcbnew.ZONE_FILLER(be).Fill(be.Zones())
        eb = td_p / "esc.kicad_pcb"
        pcbnew.SaveBoard(str(eb), be)
        bare, missing, looked = check_escapes.bare_pins(eb, ["U1", "U9"])
        check("a stub, a via on the pad and the net's own pour each count as an escape; "
              "a pin with none is named, a one-pad net is not",
              bare == ["U1.4"] and missing == ["U9"] and looked == 4, f"{bare} {missing} {looked}")
        check("the parts default to the fanout targets, and [route.escapes] refs replaces them",
              check_escapes.refs_to_check({"fanout": {"target": [{"ref": "U1"}]}}) == ["U1"]
              and check_escapes.refs_to_check({"fanout": {"target": [{"ref": "U1"}]},
                                               "route": {"escapes": {"refs": ["U2"]}}}) == ["U2"])
        write_netlist(eb)
        runs = {}
        for label, body in (("warn", 'refs = ["U1"]'), ("stop", 'refs = ["U1"]\nrequire = true'),
                            ("accepted", 'refs = ["U1"]\nrequire = true\naccept = ["U1.4"]'),
                            ("skipped", 'require = true\n[[fanout.target]]\nref = "U1"\n'
                                        'skip_pads = ["4"]\ntrack_width_mm = 0.2\n'
                                        'via_size_mm = 0.6\nvia_drill_mm = 0.3')):
            c = td_p / f"{label}.toml"
            c.write_text("[route.escapes]\n" + body + "\n")
            r_e = run_py("check_escapes.py", "--board", str(eb), "--config", str(c),
                         "--netlist", str(td_p / "netlist.csv"))
            runs[label] = (r_e.returncode, last_json(r_e.stdout).get("bare", r_e.stderr[-300:]))
        check("a bare pin is a warning, a stop with require, and passes once accepted or in skip_pads",
              runs == {"warn": (0, ["U1.4"]), "stop": (2, ["U1.4"]), "accepted": (0, []),
                       "skipped": (0, [])}, str(runs))

    # --- every pad is the pad its library says it is ---
    with tempfile.TemporaryDirectory() as td:
        import check_lands
        td_p = Path(td)
        lib = td_p / "lib.pretty"
        shutil.copytree(EXAMPLE / "unoq_power_shield.pretty", lib)
        good, no_lib, looked = check_lands.compare(EXAMPLE / "pre_route.kicad_pcb", lib)
        check("the example's pads match the library, and parts with no library file are named",
              good == {} and looked > 100 and no_lib == ["FID1", "FID2", "FID3"], f"{good} {no_lib} {looked}")

        def changed(label, edit):
            bl = pcbnew.LoadBoard(str(EXAMPLE / "pre_route.kicad_pcb"))
            edit(bl.FindFootprintByReference("U1"))
            out = td_p / f"{label}.kicad_pcb"
            pcbnew.SaveBoard(str(out), bl)
            return check_lands.compare(out, lib)[0]

        def halve(fp):
            p1 = fp.FindPadByNumber("1")
            sz = p1.GetSize(pcbnew.F_Cu)
            p1.SetSize(pcbnew.F_Cu, pcbnew.VECTOR2I(sz.x // 2, sz.y // 2))

        def nudge(fp):
            p1 = fp.FindPadByNumber("1")
            pos = p1.GetPosition()
            p1.SetPosition(pcbnew.VECTOR2I(pos.x + pcbnew.FromMM(0.05), pos.y))

        def turn_over(fp):
            fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_TOP_BOTTOM)
            fp.SetOrientationDegrees(90)

        small, moved = changed("small", halve), changed("moved", nudge)
        check("one pad at half size is named with both sizes",
              list(small) == ["U1"] and len(small["U1"]) == 1 and "pad 1 is" in small["U1"][0]
              and "library" in small["U1"][0], str(small))
        check("a pad 0.05 mm off its place is named",
              list(moved) == ["U1"] and "position" in moved["U1"][0], str(moved))
        check("a part turned over to the back, and rotated, still matches",
              changed("back", turn_over) == {})
        write_netlist(td_p / "small.kicad_pcb")
        rcs = {}
        for label, ref in (("plain", None), ("accepted", "U1"), ("stale", "U2")):
            c = td_p / f"{label}.toml"
            c.write_text(f'[project]\nfootprint_lib = "{lib}"\n'
                         + (f'[[lands.accept]]\nref = "{ref}"\nreason = "test"\n' if ref else ""))
            rcs[label] = run_py("check_lands.py", "--board", str(td_p / "small.kicad_pcb"),
                                "--config", str(c), "--netlist", str(td_p / "netlist.csv")).returncode
        check("a wrong pad fails the gate, an accepted one passes, a stale accept fails",
              rcs == {"plain": 1, "accepted": 0, "stale": 1}, str(rcs))

    # --- the fab's footprint on ours, with KiCad as the judge, on both sides ---
    with tempfile.TemporaryDirectory() as td:
        import csv
        import math
        import _boardtext
        import _fabpart
        import assembly_check as ac
        td_p = Path(td)
        lib = td_p / "lib.pretty"
        lib.mkdir()
        # Five pads with no symmetry, one of them drawn off-centre from its anchor,
        # two pegs, and an unnumbered pad marking where the fab's origin is.
        ox, oy = 0.7, 0.4                       # that origin, footprint frame, Y up
        plain = [("1", -2.0, 1.5), ("2", -2.0, 0.0), ("3", -2.0, -1.5), ("4", 2.0, 1.0)]
        pegs = [(-1.0, 2.5), (1.2, -2.4)]
        (lib / "odd.kicad_mod").write_text(
            '(footprint "odd" (version 20240108) (generator "test") (layer "F.Cu") (attr smd)\n'
            '  (property "Reference" "REF**" (at 0 -4 0) (layer "F.SilkS"))\n'
            '  (property "Value" "odd" (at 0 4 0) (layer "F.Fab"))\n'
            + "".join(f'  (pad "{n}" smd rect (at {x} {-y}) (size 0.8 0.5) (layers "F.Cu" "F.Mask"))\n'
                      for n, x, y in plain)
            + '  (pad "5" smd custom (at 2 1.5 90) (size 0.2 0.2) (layers "F.Cu" "F.Mask")\n'
              '    (options (clearance outline) (anchor circle))\n'
              '    (primitives (gr_poly (pts (xy -0.1 -0.1) (xy 1.1 -0.1) (xy 1.1 0.5) (xy -0.1 0.5)) (width 0) (fill yes))))\n'
            + "".join(f'  (pad "" np_thru_hole circle (at {x} {-y}) (size 0.9 0.9) (drill 0.9) (layers "*.Cu" "*.Mask"))\n'
                      for x, y in pegs)
            + f'  (pad "" smd rect (at {ox} {-oy}) (size 0.1 0.1) (layers "F.Paste")))\n')
        bo = pcbnew.BOARD()
        eo = pcbnew.PCB_SHAPE(bo)
        eo.SetShape(pcbnew.SHAPE_T_RECT)
        eo.SetStart(pcbnew.VECTOR2I(0, 0))
        eo.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(80), pcbnew.FromMM(40)))
        eo.SetLayer(pcbnew.Edge_Cuts)
        bo.Add(eo)
        no = pcbnew.NETINFO_ITEM(bo, "A")
        bo.Add(no)
        truth, rows = {}, []
        for i, (side, rot) in enumerate((("top", 0), ("top", 30), ("bottom", 0), ("bottom", 90), ("bottom", 30))):
            fp = pcbnew.FootprintLoad(str(lib), "odd")
            bo.Add(fp)
            ref = f"U{i}"
            fp.SetReference(ref)
            fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(20 + 10 * i), pcbnew.FromMM(20)))
            if side == "bottom":
                fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_TOP_BOTTOM)
            fp.SetOrientationDegrees(rot)
            for p in fp.Pads():
                if p.GetNumber():
                    p.SetNet(no)
            mark = [p for p in fp.Pads() if not p.GetNumber()
                    and p.GetAttribute() == pcbnew.PAD_ATTRIB_SMD][0].GetPosition()
            b5 = fp.FindPadByNumber("5").GetEffectivePolygon(
                pcbnew.B_Cu if side == "bottom" else pcbnew.F_Cu).BBox()
            c5, s5 = b5.GetCenter(), sorted((pcbnew.ToMM(b5.GetWidth()), pcbnew.ToMM(b5.GetHeight())))
            truth[ref] = (s5, pcbnew.ToMM(mark.x), -pcbnew.ToMM(mark.y),
                          pcbnew.ToMM(c5.x), -pcbnew.ToMM(c5.y))
            rows.append([ref, "odd", "odd", pcbnew.ToMM(fp.GetPosition().x),
                         -pcbnew.ToMM(fp.GetPosition().y), rot, side])
        odd_b = td_p / "odd.kicad_pcb"
        pcbnew.SaveBoard(str(odd_b), bo)
        # The fab's drawing of the same part, from its top, about its own origin.
        # Pad 5's copper is x 1.9..2.5, y -1.6..-0.4 in ours (drawn turned 90).
        d5 = next(p.drawn for p in _boardtext.load_board(odd_b).parts["U0"].pads if p.number == "5")
        theirs = [(n, x, y) for n, x, y in plain] + [("5", d5[0], -d5[1])]
        U = _fabpart.UNIT_MM
        ee = {"result": {"dataStr": {"shape": []}, "packageDetail": {"dataStr": {
            "head": {"x": 4000, "y": 3000, "c_para": {"package": "ODD"}},
            "shape": [f"PAD~RECT~{4000 + (x - ox) / U}~{3000 - (y - oy) / U}~{0.8 / U}~{0.5 / U}~1~~{n}~0~~0~g"
                      for n, x, y in theirs]
            + [f"HOLE~{4000 + (x - ox) / U}~{3000 - (y - oy) / U}~{0.45 / U}~h~0" for x, y in pegs]}}}}
        jlib = _fabpart.parse_library_part(ee)
        parts_o = _boardtext.load_board(odd_b).parts
        worst = c_worst = s_worst = 0.0
        for (ref, *_r, x0, y0, rot, side) in rows:
            size5, mx, my, cx, cy = truth[ref]
            al = _fabpart.align(ac.board_pads(parts_o[ref]), jlib["pads"], ac.board_holes(parts_o[ref]),
                                jlib["holes"], mirror=side == "bottom")
            t = math.radians(rot)

            def world(px, py):
                return (x0 + px * math.cos(t) - py * math.sin(t), y0 + px * math.sin(t) + py * math.cos(t))
            worst = max(worst, math.dist(world(*al["origin"]), (mx, my)), al["err"], 9.0 if al["loose"] else 0.0)
            if rot % 90 == 0:                # KiCad's box of a turned pad has another centre
                p5 = [p for p in ac.board_pads(parts_o[ref]) if p["num"] == "5"][0]
                c_worst = max(c_worst, math.dist(world(p5["x"], p5["y"]), (cx, cy)))
                s_worst = max(s_worst, math.dist(sorted((p5["w"], p5["h"])), size5))
        check("a custom pad is measured at the centre of its copper, as KiCad draws it",
              c_worst < 0.002, f"{c_worst}")
        check("... and as large as that copper is", s_worst < 0.002, f"{s_worst}")
        check("the fab's origin is found where KiCad puts it, on both sides and at any angle",
              worst < 0.002, f"{worst}")

        # The whole path the fault took: WRITE=1, then what the exporter would apply.
        (td_p / "fab" / "jlcpcb").mkdir(parents=True)
        (td_p / "build" / "easyeda").mkdir(parents=True)
        (td_p / "build" / "easyeda" / "C1.json").write_text(json.dumps(ee))
        head = ["Designator", "Comment", "Footprint", "Mid X", "Mid Y", "Rotation", "Layer"]
        for dest in (td_p / "build" / "CPL.kicad.csv", td_p / "fab" / "jlcpcb" / "o_CPL.csv"):
            with open(dest, "w", newline="") as fh:
                csv.writer(fh).writerows([head] + rows)
        (td_p / "fab" / "jlcpcb" / "o_BOM.csv").write_text(
            'Comment,Designator,Footprint,LCSC Part #\nodd,"U0,U1,U2,U3,U4",odd,C1\n')
        (td_p / "netlist.csv").write_text("Net,RefDes,Pin\n" + "".join(
            f"A,U{i},{n}\n" for i in range(5) for n in range(1, 6)))
        (td_p / "board.toml").write_text('[fab]\nname = "o"\n[fab.jlc]\nbom_csv = "bom.csv"\n'
                                         'corrections_file = "off.json"\n')
        # a file left by the old version, with a bottom-side row in it
        (td_p / "off.json").write_text('{"U3": {"rot": 180, "dx": 2.0, "dy": 0.0}}')
        r_a = run_py("assembly_check.py", "--board", str(odd_b), "--config", str(td_p / "board.toml"),
                     "--netlist", str(td_p / "netlist.csv"), "--offline", "--write-offsets")
        wrote = json.loads((td_p / "off.json").read_text())
        check("WRITE=1 writes the top-side parts, right, and no bottom-side part",
              sorted(wrote) == ["U0", "U1"] and all(
                  v["rot"] == 0 and abs(v["dx"] - ox) < 0.002 and abs(v["dy"] - oy) < 0.002
                  for v in wrote.values()), f"{wrote} {r_a.stderr[-300:]}")
        check("the old bottom-side row is named as ignored, and bottom parts still do not pass",
              "ignored" in r_a.stderr and "U3" in r_a.stderr and r_a.returncode == 1
              and r_a.stderr.count("\nPERSON  ") == 3 and "3 for a person to confirm" in r_a.stderr
              and r_a.stderr.rindex("PERSON  ") < r_a.stderr.index("WRONG:")
              and r_a.stderr.count("bottom-side part, not judged") == 3
              and r_a.stderr.count("What settles it") == 1, r_a.stderr[-600:])

    # --- the fab's assembly advice, as notes ---
    with tempfile.TemporaryDirectory() as td:
        import fab_limits
        adv = {k: v for k, v in _rules.fab_limits({}, 4).items() if "_rec_" in k}
        ba = pcbnew.BOARD()
        ea = pcbnew.PCB_SHAPE(ba)
        ea.SetShape(pcbnew.SHAPE_T_RECT)
        ea.SetStart(pcbnew.VECTOR2I(0, 0))
        ea.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(80), pcbnew.FromMM(60)))
        ea.SetLayer(pcbnew.Edge_Cuts)
        ea.SetWidth(pcbnew.FromMM(0.1))
        ba.Add(ea)

        def put(ref, x, y, kind="smd", back=False):
            fp = pcbnew.FOOTPRINT(ba)
            fp.SetReference(ref)
            fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y)))
            pd = pcbnew.PAD(fp)
            pd.SetNumber("" if kind == "mark" else "1")
            pd.SetPosition(fp.GetPosition())
            pd.SetShape(pcbnew.F_Cu, pcbnew.PAD_SHAPE_CIRCLE)
            pd.SetSize(pcbnew.F_Cu, pcbnew.VECTOR2I(pcbnew.FromMM(1), pcbnew.FromMM(1)))
            if kind == "pin":
                pd.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
                pd.SetLayerSet(pcbnew.PAD.PTHMask())
                pd.SetDrillSize(pcbnew.VECTOR2I(pcbnew.FromMM(0.6), pcbnew.FromMM(0.6)))
            else:
                pd.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
                pd.SetLayerSet(pcbnew.PAD.SMDMask())
            if kind == "mark":
                pd.SetProperty(pcbnew.PAD_PROP_FIDUCIAL_GLBL)
            fp.Add(pd)
            ba.Add(fp)
            if back:
                fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_TOP_BOTTOM)
        put("FID1", 3.0, 30, "mark")             # 3.0 mm from the edge
        put("FID2", 40, 10, "mark")
        put("R1", 43.2, 10)                      # copper from 2.7 mm away
        put("R2", 37, 10, back=True)             # 3 mm away, but on the other side
        put("FID3", 60, 40, "mark")              # clear
        put("J1", 20, 40, "pin")
        put("U1", 24, 40, back=True)             # solder side of J1, 4 mm
        put("U2", 20, 43)                        # J1's own side
        put("C1", 40, 56)                        # 4 mm from the edge
        put("C2", 40, 50)
        got = fab_limits.assembly_notes(ba, adv)
        check("a mark by the edge, a crowded mark, a pin by a solder-side part and a capacitor by "
              "the edge are each noted, and nothing else is",
              len(got) == 4 and "FID1 3.00 mm" in got[0] and "FID2 (pads of R1)" in got[1]
              and "J1 (U1)" in got[2] and "edge: C1." in got[3]
              and not any(x in " ".join(got) for x in ("FID3", "R2", "U2", "C2")), str(got))
        check("a limit set to 0 is left out",
              fab_limits.assembly_notes(ba, dict.fromkeys(adv, 0.0)) == [])

    # --- copper that only touches ---
    with tempfile.TemporaryDirectory() as td:
        import check_seams
        td_p = Path(td)

        def seam_board(label, prio, x_b, bridge=False):
            bs2 = pcbnew.BOARD()
            es = pcbnew.PCB_SHAPE(bs2)
            es.SetShape(pcbnew.SHAPE_T_RECT)
            es.SetStart(pcbnew.VECTOR2I(0, 0))
            es.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(40), pcbnew.FromMM(20)))
            es.SetLayer(pcbnew.Edge_Cuts)
            bs2.Add(es)
            ns = pcbnew.NETINFO_ITEM(bs2, "PWR")
            bs2.Add(ns)
            for pr, x0, x1 in ((5, 5, 15), (prio, x_b, 25)):
                zs = pcbnew.ZONE(bs2)
                zs.SetNet(ns)
                zs.SetLayer(pcbnew.F_Cu)
                zs.SetAssignedPriority(pr)
                zs.SetIslandRemovalMode(pcbnew.ISLAND_REMOVAL_MODE_NEVER)
                zo = zs.Outline()
                zo.NewOutline()
                for zx, zy in ((x0, 5), (x1, 5), (x1, 15), (x0, 15)):
                    zo.Append(pcbnew.FromMM(zx), pcbnew.FromMM(zy))
                bs2.Add(zs)
            for ref, px in (("U1", 7), ("R1", 23)):
                fp = pcbnew.FOOTPRINT(bs2)
                fp.SetReference(ref)
                fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(px), pcbnew.FromMM(10)))
                pd = pcbnew.PAD(fp)
                pd.SetNumber("1")
                pd.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
                pd.SetShape(pcbnew.F_Cu, pcbnew.PAD_SHAPE_RECT)
                pd.SetSize(pcbnew.F_Cu, pcbnew.VECTOR2I(pcbnew.FromMM(1), pcbnew.FromMM(1)))
                pd.SetLayerSet(pcbnew.PAD.SMDMask())
                pd.SetPosition(fp.GetPosition())
                pd.SetNet(ns)
                fp.Add(pd)
                bs2.Add(fp)
            if bridge:
                tb = pcbnew.PCB_TRACK(bs2)
                tb.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(10), pcbnew.FromMM(7)))
                tb.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(20), pcbnew.FromMM(7)))
                tb.SetWidth(pcbnew.FromMM(0.5))
                tb.SetLayer(pcbnew.F_Cu)
                tb.SetNet(ns)
                bs2.Add(tb)
            pcbnew.ZONE_FILLER(bs2).Fill(bs2.Zones())
            out = td_p / f"{label}.kicad_pcb"
            pcbnew.SaveBoard(str(out), bs2)
            return check_seams.seams(out)
        lap = seam_board("lap", 6, 12)
        check("two pours of one net at different priorities hang on a seam, though drawn overlapping",
              lap == {"PWR": [["R1.1"], ["U1.1"]]}, str(lap))
        check("a track across the edge, or real overlap, is a joint",
              seam_board("bridge", 6, 12, bridge=True) == {} and seam_board("solid", 5, 12) == {})
        check("a net that was already in two pieces is DRC's to report, not a seam",
              seam_board("apart", 6, 17) == {})
        check("the example's nets all overlap where they join",
              check_seams.seams(EXAMPLE / "unoq-power-shield.kicad_pcb") == {})
        write_netlist(td_p / "lap.kicad_pcb")
        rcs = {}
        for label, net in (("plain", None), ("accepted", "PWR"), ("stale", "GND")):
            c = td_p / f"{label}.toml"
            c.write_text(f'[[seams.accept]]\nnet = "{net}"\nreason = "test"\n' if net else "")
            rcs[label] = run_py("check_seams.py", "--board", str(td_p / "lap.kicad_pcb"), "--config",
                                str(c), "--netlist", str(td_p / "netlist.csv")).returncode
        check("a seam fails the gate, an accepted one passes, a stale accept fails",
              rcs == {"plain": 1, "accepted": 0, "stale": 1}, str(rcs))

    # --- fiducials on the bottom ---
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        toml = (EXAMPLE / "board.toml").read_text()
        a_pos = "positions = [[31.0, 36.0], [8.0, 33.0], [46.0, 58.0]]"
        assert a_pos in toml
        bf = pcbnew.LoadBoard(str(EXAMPLE / "pre_route.kicad_pcb"))
        fr = _lib.board_frame(bf)

        def xy_of(ref, num):
            p = bf.FindFootprintByReference(ref).FindPadByNumber(num).GetPosition()
            return round(pcbnew.ToMM(p.x) - fr[0], 3), round(fr[1] - pcbnew.ToMM(p.y), 3)

        def fids(label, bottom, flip=None):
            brd = td_p / f"{label}.kicad_pcb"
            bx = pcbnew.LoadBoard(str(EXAMPLE / "pre_route.kicad_pcb"))
            if flip:
                f = bx.FindFootprintByReference(flip)
                f.Flip(f.GetPosition(), pcbnew.FLIP_DIRECTION_TOP_BOTTOM)
            pcbnew.SaveBoard(str(brd), bx)
            c = td_p / f"{label}.toml"
            c.write_text(toml.replace(a_pos, a_pos + (f"\nbottom_positions = {bottom}" if bottom else "")))
            argv = ("--board", str(brd), "--config", str(c), "--netlist", str(EXAMPLE / "netlist.csv"))
            r_f = [run_py("add_fiducials.py", *argv) for _ in range(2)][-1]     # twice: idempotent
            got = {}
            for f in pcbnew.LoadBoard(str(brd)).GetFootprints():
                if f.GetReference().startswith("FID"):
                    p = list(f.Pads())[0]
                    got[f.GetReference()] = (
                        round(pcbnew.ToMM(f.GetPosition().x) - fr[0], 3),
                        round(fr[1] - pcbnew.ToMM(f.GetPosition().y), 3),
                        p.IsOnLayer(pcbnew.F_Cu), p.IsOnLayer(pcbnew.F_Mask),
                        p.IsOnLayer(pcbnew.B_Cu), p.IsOnLayer(pcbnew.B_Mask))
            return r_f, got
        # one of them straight under a top-side surface part, which is no clash
        under = list(xy_of("R17", "1"))
        r_f, got = fids("both", [[20.0, 45.0], under, [12.0, 57.0]])
        check("bottom marks go on the back, where they are declared, and only there",
              r_f.returncode == 0 and len(got) == 6
              and all(got[f"FID{i}"][2:] == (True, True, False, False) for i in (1, 2, 3))
              and all(got[f"FID{i}"][2:] == (False, False, True, True) for i in (4, 5, 6))
              and got["FID4"][:2] == (20.0, 45.0) and list(got["FID5"][:2]) == under,
              f"{r_f.returncode} {got} {r_f.stderr[-300:]}")
        r_f, _g = fids("hole", [[20.0, 45.0], list(xy_of("J5", "1")), [12.0, 57.0]])
        check("a bottom mark on a through-hole pad is refused",
              r_f.returncode != 0 and "J5 pad 1" in r_f.stderr, r_f.stderr[-300:])
        r_f, _g = fids("smd", [[20.0, 45.0], under, [12.0, 57.0]], flip="R17")
        check("a bottom mark on a bottom-side part is refused",
              r_f.returncode != 0 and "R17 pad" in r_f.stderr, r_f.stderr[-300:])
        r_f, _g = fids("line", [[20.0, 45.0], [25.0, 45.0], [30.0, 45.0]])
        check("bottom marks in one line are refused",
              r_f.returncode != 0 and "bottom fiducials are collinear" in r_f.stderr, r_f.stderr[-300:])
        r_f, _g = fids("warn", None, flip="R17")
        r_n, _g = fids("none", None)
        check("parts on the bottom with no marks there are a warning, and only then",
              r_f.returncode == 0 and "1 part(s) on the bottom (R17)" in r_f.stderr
              and "on the bottom" not in r_n.stderr, r_f.stderr[-300:])

    # --- stub clearance against a pad is measured to its box, not a circle ---
    import post_route_fix as prf
    # a 0.3 x 1.4 pad at the origin; a stub leaving its 0.5 mm-pitch neighbour
    check("post_route_fix: stub beside a long thin pad clears it by the real gap",
          abs(prf.d_seg_rect((0.5, 0.0), (0.5, 2.0), 0.0, 0.0, 0.15, 0.7) - 0.35) < 1e-9)
    check("post_route_fix: a stub crossing the pad is at distance 0",
          prf.d_seg_rect((-1.0, 0.2), (1.0, 0.2), 0.0, 0.0, 0.15, 0.7) == 0.0)
    check("post_route_fix: a diagonal stub is measured to the nearest corner",
          abs(prf.d_seg_rect((1.15, 0.7), (0.15, 1.7), 0.0, 0.0, 0.15, 0.7) - 0.5 ** 0.5) < 1e-9)

    # --- Item 4: silk_finish layer-aware [[keepouts]] ---
    check("silk_finish: In1_Cu/In2_Cu keepout does not block silk",
          silk_finish.keepout_silk_layers({"layers": ["In1_Cu", "In2_Cu"]}, 1, 2) == set())
    check("silk_finish: a copper-only keepout (F_Cu) does not block silk",
          silk_finish.keepout_silk_layers({"layers": ["F_Cu", "In1_Cu"]}, 1, 2) == set())
    check("silk_finish: keepout_silk = \"front\" blocks F_SilkS only",
          silk_finish.keepout_silk_layers({"layers": ["F_Cu"], "keepout_silk": "front"}, 1, 2) == {1})
    check("silk_finish: B_SilkS keepout blocks B_SilkS only",
          silk_finish.keepout_silk_layers({"layers": ["B_SilkS"]}, 1, 2) == {2})
    check("silk_finish: keepout_silk = true forces silk keepout on In1_Cu",
          silk_finish.keepout_silk_layers({"layers": ["In1_Cu"], "keepout_silk": True}, 1, 2) == {1, 2})
    check("silk_finish: keepout_silk = false disables silk keepout on F_Cu",
          silk_finish.keepout_silk_layers({"layers": ["F_Cu"], "keepout_silk": False}, 1, 2) == set())
    check("silk_finish: omitted layers (all copper) does not block silk",
          silk_finish.keepout_silk_layers({}, 1, 2) == set())

    # Run silk_finish.py on a copy of example board WITH a full-board In1_Cu/In2_Cu keepout
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        board = td_p / "b.kicad_pcb"
        shutil.copyfile(EXAMPLE / "pre_route.kicad_pcb", board)
        cfg = td_p / "board.toml"
        cfg.write_text(
            (EXAMPLE / "board.toml").read_text()
            + '\n[[keepouts]]\nname = "inner_planes"\n'
            + 'x1 = 0.0\ny1 = 0.0\nx2 = 53.34\ny2 = 68.58\n'
            + 'layers = ["In1_Cu", "In2_Cu"]\nallow_pours = true\nallow_vias = true\n'
        )
        p = run_py("silk_finish.py", "--board", str(board), "--config", str(cfg),
                   "--netlist", str(EXAMPLE / "netlist.csv"))
        d = last_json(p.stdout)
        check("silk_finish with full-board In1_Cu/In2_Cu keepout keeps all F.SilkS refdes clean",
              p.returncode == 0 and d.get("keepouts_dodged") == 1 and not d.get("warnings"),
              f"rc={p.returncode} keepouts_dodged={d.get('keepouts_dodged')} warnings={d.get('warnings')}")

    # --- Item 3: export_dsn withholds full-board no_tracks plane keepouts ---
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        board = td_p / "b.kicad_pcb"
        shutil.copyfile(EXAMPLE / "pre_route.kicad_pcb", board)
        shutil.copyfile(EXAMPLE / "unoq-power-shield.kicad_pro", td_p / "b.kicad_pro")
        cfg = td_p / "board.toml"
        cfg.write_text(
            (EXAMPLE / "board.toml").read_text()
            + '\n[[keepouts]]\nname = "solid_planes"\n'
            + 'x1 = 0.0\ny1 = 0.0\nx2 = 53.34\ny2 = 68.58\n'
            + 'layers = ["In1_Cu", "In2_Cu"]\nallow_pours = true\nallow_vias = true\nallow_tracks = false\n'
        )
        p_ko = run_py("add_keepouts.py", "--board", str(board), "--config", str(cfg),
                      "--netlist", str(EXAMPLE / "netlist.csv"))
        check("add_keepouts adds full-board plane keepout cleanly", p_ko.returncode == 0, p_ko.stderr)
        dsn_out = td_p / "b.dsn"
        p_dsn = run_py("export_dsn.py", "--board", str(board), "--config", str(cfg),
                       "--netlist", str(EXAMPLE / "netlist.csv"), "--out", str(dsn_out))
        d_dsn = last_json(p_dsn.stdout)
        dsn_text = dsn_out.read_text() if dsn_out.exists() else ""
        has_in1_wko = "(wire_keepout" in dsn_text and "(polygon In1.Cu" in dsn_text.split("(wire_keepout")[1][:200] if "(wire_keepout" in dsn_text else False
        # Specifically verify no wire_keepout mentions In1.Cu or In2.Cu from the full-board keepout
        import re
        wko_blocks = re.findall(r"\(wire_keepout[^)]*\(polygon\s+([^\s)]+)", dsn_text)
        check("export_dsn withholds full-board no_tracks keepout on plane layers",
              p_dsn.returncode == 0
              and d_dsn.get("plane_keepouts_withheld", 0) >= 1
              and "In1.Cu" not in wko_blocks
              and "In2.Cu" not in wko_blocks,
              f"rc={p_dsn.returncode} withheld={d_dsn.get('plane_keepouts_withheld')} wko_layers={wko_blocks}")

    # --- post_route_fix leaves locked copper alone in its sliver / keepout stage ---
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        board = td_p / "b.kicad_pcb"
        shutil.copyfile(EXAMPLE / "pre_route.kicad_pcb", board)
        shutil.copyfile(EXAMPLE / "unoq-power-shield.kicad_pro", td_p / "b.kicad_pro")
        cfg = td_p / "board.toml"
        cfg.write_text((EXAMPLE / "board.toml").read_text())
        b0 = pcbnew.LoadBoard(str(board))
        pad = next(p for fp in b0.GetFootprints() for p in fp.Pads()
                   if p.GetNetCode() > 0 and p.IsOnLayer(pcbnew.F_Cu))
        made = {}
        for name, locked, dy in (("locked", True, 0), ("free", False, 20000)):
            tr = pcbnew.PCB_TRACK(b0)
            c = pad.GetPosition()
            tr.SetStart(pcbnew.VECTOR2I(c.x, c.y + dy))
            tr.SetEnd(pcbnew.VECTOR2I(c.x + 10000, c.y + dy))     # 0.01 mm: a sliver
            tr.SetWidth(pcbnew.FromMM(0.15))
            tr.SetLayer(pcbnew.F_Cu)
            tr.SetNetCode(pad.GetNetCode())
            tr.SetLocked(locked)
            b0.Add(tr)
            made[name] = (tr.GetStart().x, tr.GetStart().y, tr.GetEnd().x, tr.GetEnd().y)
        pcbnew.SaveBoard(str(board), b0)
        p_fix = run_py("post_route_fix.py", "--board", str(board), "--config", str(cfg),
                       "--netlist", str(EXAMPLE / "netlist.csv"))
        b1 = pcbnew.LoadBoard(str(board))
        left = {(t.GetStart().x, t.GetStart().y, t.GetEnd().x, t.GetEnd().y)
                for t in b1.GetTracks() if t.Type() != pcbnew.PCB_VIA_T}
        check("post_route_fix keeps a locked sliver", made["locked"] in left,
              p_fix.stderr[-300:])
        check("post_route_fix still deletes an unlocked sliver", made["free"] not in left)

    # --- 2, 4 or 6 copper layers, from one place ---
    check("copper list for 6 layers is F, In1..In4, B",
          _lib.copper_layers({"build": {"layers": 6}})
          == ["F_Cu", "In1_Cu", "In2_Cu", "In3_Cu", "In4_Cu", "B_Cu"])
    check("copper list for 2 layers is F, B",
          _lib.copper_layers({"build": {"layers": 2}}) == ["F_Cu", "B_Cu"])
    check("[layers] copper alone gives the list, in KiCad's spelling too",
          _lib.copper_layers({"layers": {"copper": ["F.Cu", "B.Cu"]}}) == ["F_Cu", "B_Cu"])
    for what, cfg_l in (("an unsupported layer count", {"build": {"layers": 5}}),
                        ("a [layers] copper list that is not the count's",
                         {"build": {"layers": 6}, "layers": {"copper": ["F_Cu", "B_Cu"]}}),
                        ("a board that does not say how many layers it has", {})):
        try:
            _lib.copper_layers(cfg_l)
            odd = False
        except SystemExit:
            odd = True
        check(f"{what} is refused", odd)
    check("the fab export lists every copper layer of a 6-layer board",
          export_fab.default_layers({"build": {"layers": 6}}).split(",")[:6]
          == ["F.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "B.Cu"]
          and export_fab.default_layers({"build": {"layers": 4}}).startswith("F.Cu,In1.Cu,In2.Cu,B.Cu,F.Mask"))
    with tempfile.TemporaryDirectory() as td:
        import create_pcb
        board = Path(td) / "b.kicad_pcb"
        shutil.copyfile(EXAMPLE / "pre_route.kicad_pcb", board)
        nets_before = _lib.assert_net_table(board)
        fps_before = len(pcbnew.LoadBoard(str(board)).GetFootprints())
        create_pcb.widen_stack(board, 6)
        b6 = pcbnew.LoadBoard(str(board))
        check("widen_stack gives the board six copper layers",
              [b6.GetLayerName(l) for l in b6.GetEnabledLayers().CuStack()]
              == ["F.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "B.Cu"])
        check("widen_stack keeps the net table and every footprint",
              _lib.assert_net_table(board) == nets_before
              and len(b6.GetFootprints()) == fps_before,
              f"{_lib.assert_net_table(board)} vs {nets_before}")
        check("widen_stack leaves no four-layer stackup behind",
              '(type "copper")' not in board.read_text())

    # --- pour islands: a pour cut by a foreign track is counted, piece by piece ---
    with tempfile.TemporaryDirectory() as td:
        import pour_islands
        td = Path(td)
        bi = pcbnew.BOARD()
        e = pcbnew.PCB_SHAPE(bi)
        e.SetShape(pcbnew.SHAPE_T_RECT)
        e.SetStart(pcbnew.VECTOR2I(0, 0))
        e.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(30), pcbnew.FromMM(20)))
        e.SetLayer(pcbnew.Edge_Cuts)
        bi.Add(e)
        nets_i = {}
        for nm in ("PWR", "SIG"):
            nets_i[nm] = pcbnew.NETINFO_ITEM(bi, nm)
            bi.Add(nets_i[nm])
        z = pcbnew.ZONE(bi)
        z.SetNet(nets_i["PWR"])
        z.SetLayer(pcbnew.F_Cu)
        z.SetIslandRemovalMode(pcbnew.ISLAND_REMOVAL_MODE_NEVER)
        o = z.Outline()
        o.NewOutline()
        for x, y in ((1, 1), (29, 1), (29, 19), (1, 19)):
            o.Append(pcbnew.FromMM(x), pcbnew.FromMM(y))
        bi.Add(z)

        def smd(ref, x, y, net):
            fp = pcbnew.FOOTPRINT(bi)
            fp.SetReference(ref)
            fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y)))
            pad = pcbnew.PAD(fp)
            pad.SetNumber("1")
            pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
            pad.SetShape(pcbnew.F_Cu, pcbnew.PAD_SHAPE_RECT)
            pad.SetSize(pcbnew.F_Cu, pcbnew.VECTOR2I(pcbnew.FromMM(1), pcbnew.FromMM(1)))
            pad.SetLayerSet(pcbnew.PAD.SMDMask())
            pad.SetPosition(fp.GetPosition())
            pad.SetNet(nets_i[net])
            fp.Add(pad)
            bi.Add(fp)
        smd("U1", 5, 10, "PWR")
        smd("C1", 25, 10, "PWR")
        v = pcbnew.PCB_VIA(bi)
        v.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(8), pcbnew.FromMM(10)))
        v.SetWidth(pcbnew.F_Cu, pcbnew.FromMM(0.6))
        v.SetDrill(pcbnew.FromMM(0.3))
        v.SetNet(nets_i["PWR"])
        bi.Add(v)
        whole = td / "whole.kicad_pcb"
        pcbnew.ZONE_FILLER(bi).Fill(bi.Zones())
        pcbnew.SaveBoard(str(whole), bi)
        t = pcbnew.PCB_TRACK(bi)                     # a foreign track right across the pour
        t.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(18), pcbnew.FromMM(0.5)))
        t.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(18), pcbnew.FromMM(19.5)))
        t.SetWidth(pcbnew.FromMM(0.2))
        t.SetLayer(pcbnew.F_Cu)
        t.SetNet(nets_i["SIG"])
        bi.Add(t)
        cut = td / "cut.kicad_pcb"
        pcbnew.ZONE_FILLER(bi).Fill(bi.Zones())
        pcbnew.SaveBoard(str(cut), bi)
        one = pour_islands.measure(whole)["PWR"]["F_Cu"]["islands"]
        two = pour_islands.measure(cut)["PWR"]["F_Cu"]["islands"]
        check("an uncut pour is one piece, with its pads and via on it",
              len(one) == 1 and one[0]["pads"] == ["C1.1", "U1.1"] and one[0]["vias"] == 1, str(one))
        check("a track across it makes two pieces, and the smaller one's pad is named with no via",
              len(two) == 2 and two[0]["pads"] == ["U1.1"] and two[0]["vias"] == 1
              and two[1]["pads"] == ["C1.1"] and two[1]["vias"] == 0, str(two))
        f0, _s = pour_islands.judge(pour_islands.measure(cut), {})
        f1, _s = pour_islands.judge(pour_islands.measure(cut), {"route": {"islands": {"max_islands": 1}}})
        f2, _s = pour_islands.judge(pour_islands.measure(cut),
                                    {"build": {"layers": 2}, "layers": {"planes": ["F_Cu"]},
                                     "route": {"islands": {"max_plane_islands": 2}}})
        check("islands are a report until a limit is set, then a failure over it",
              f0 == [] and len(f1) == 1 and "2 pieces" in f1[0] and f2 == [], f"{f0} {f1} {f2}")

        # a second zone of the same net laid over part of the first is the same copper
        z2 = pcbnew.ZONE(bi)
        z2.SetNet(nets_i["PWR"])
        z2.SetLayer(pcbnew.F_Cu)
        z2.SetIslandRemovalMode(pcbnew.ISLAND_REMOVAL_MODE_NEVER)
        o2 = z2.Outline()
        o2.NewOutline()
        for x, y in ((20, 2), (28, 2), (28, 6), (20, 6)):
            o2.Append(pcbnew.FromMM(x), pcbnew.FromMM(y))
        bi.Add(z2)
        lap = td / "lap.kicad_pcb"
        pcbnew.ZONE_FILLER(bi).Fill(bi.Zones())
        pcbnew.SaveBoard(str(lap), bi)
        three = pour_islands.measure(lap)["PWR"]["F_Cu"]["islands"]
        check("an overlapping zone of the same net adds no piece and no floating copper",
              len(three) == 2 and all(s["pads"] for s in three), str(three))

    # --- a kept router session is only reused on the placement it was routed for ---
    with tempfile.TemporaryDirectory() as td:
        import route
        td = Path(td)
        snap = td / "snap.kicad_pcb"
        shutil.copyfile(EXAMPLE / "pre_route.kicad_pcb", snap)
        ses = td / "x.ses"
        ses.write_text("(session x)")
        keep = td / "build" / "route_keep"
        route.keep_session(keep, ses, snap, when="t", passes=7, attempt=1, overrides={})
        man = route.load_kept_session(keep, snap)
        check("a kept session loads against the snapshot it was routed from",
              man.get("passes") == 7 and (keep / "router.ses").read_text() == "(session x)")

        def refused(fn) -> str:
            import contextlib
            import io
            err = io.StringIO()
            try:
                with contextlib.redirect_stderr(err):
                    fn()
            except SystemExit:
                return err.getvalue() or "refused"
            return ""
        moved = td / "moved.kicad_pcb"
        bm = pcbnew.LoadBoard(str(snap))
        fp0 = sorted(bm.GetFootprints(), key=lambda f: f.GetReference())[0]
        fp0.SetPosition(fp0.GetPosition() + pcbnew.VECTOR2I(pcbnew.FromMM(0.5), 0))
        pcbnew.SaveBoard(str(moved), bm)
        check("a kept session is refused once a part has moved",
              "has changed" in refused(lambda: route.load_kept_session(keep, moved)))
        same = td / "same.kicad_pcb"
        pcbnew.SaveBoard(str(same), pcbnew.LoadBoard(str(snap)))
        check("a re-saved snapshot with nothing moved is still accepted",
              refused(lambda: route.load_kept_session(keep, same)) == "")
        # The rebuild changed a pad's shape and moved nothing; the kept board has
        # a locked pre-route the snapshot lacks. The start board needs both.
        rebuilt = td / "rebuilt.kicad_pcb"
        br = pcbnew.LoadBoard(str(snap))
        pr = br.FindFootprintByReference("U1").FindPadByNumber("1")
        pr.SetSize(pcbnew.F_Cu, pcbnew.VECTOR2I(pcbnew.FromMM(1.23), pcbnew.FromMM(0.45)))
        pcbnew.SaveBoard(str(rebuilt), br)
        bk = pcbnew.LoadBoard(str(snap))
        n0 = len(bk.GetTracks())
        tk = pcbnew.PCB_TRACK(bk)
        tk.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(130), pcbnew.FromMM(100)))
        tk.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(133), pcbnew.FromMM(100)))
        tk.SetLayer(pcbnew.F_Cu)
        tk.SetWidth(pcbnew.FromMM(0.31))
        tk.SetNet(bk.FindNet("GND"))
        tk.SetLocked(True)
        bk.Add(tk)
        pcbnew.SaveBoard(str(td / "pre.kicad_pcb"), bk)
        n = route.board_for_kept_session(rebuilt, td / "pre.kicad_pcb", td / "start.kicad_pcb")
        bs = pcbnew.LoadBoard(str(td / "start.kicad_pcb"))
        size = bs.FindFootprintByReference("U1").FindPadByNumber("1").GetSize(pcbnew.F_Cu)
        mine = [t for t in bs.GetTracks() if t.GetWidth(*([pcbnew.F_Cu] if t.Type() == pcbnew.PCB_VIA_T else [])) == pcbnew.FromMM(0.31)]
        check("a kept session starts from the rebuilt board with the kept board's copper",
              refused(lambda: route.load_kept_session(keep, rebuilt)) == ""
              and size == pcbnew.VECTOR2I(pcbnew.FromMM(1.23), pcbnew.FromMM(0.45))
              and n == len(bs.GetTracks()) == n0 + 1 and len(mine) == 1
              and mine[0].IsLocked() and mine[0].GetNetname() == "GND",
              f"{size} {n} {n0} {len(bs.GetTracks())} {len(mine)}")
        (keep / "router.ses").write_text("(session y)")
        check("a session file that is not the one in the manifest is refused",
              "manifest" in refused(lambda: route.load_kept_session(keep, snap)))
        check("with nothing kept, --from-ses says to route first",
              "no kept router session" in refused(
                  lambda: route.load_kept_session(td / "none", snap)))

    # --- a KiCad save reorders pads; the pad repair must not care ---
    # KiCad writes a footprint's pads sorted, unnumbered first; a library
    # lists them as drawn. A footprint with paste apertures between its
    # numbered pads is built in library order, widened (the first KiCad save
    # of the build), and every pad's coordinates are then scrambled the way
    # the placement optimiser does it. After the repair each footprint must
    # have the pads of the four-layer board it was made from: same number,
    # same place, same size, same layers.
    with tempfile.TemporaryDirectory() as td:
        import create_pcb
        td = Path(td)
        lib = td / "t.pretty"
        lib.mkdir()
        pads = [("1", -1, -1, 0.3, 0.6, '"F.Cu" "F.Paste" "F.Mask"'),
                ("2", -1, 1, 0.3, 0.6, '"F.Cu" "F.Paste" "F.Mask"'),
                ("", -0.5, 0, 0.4, 0.4, '"F.Paste"'),
                ("3", 1, 1, 0.3, 0.6, '"F.Cu" "F.Paste" "F.Mask"'),
                ("", 0.5, 0, 0.4, 0.4, '"F.Paste"'),
                ("4", 1, -1, 0.3, 0.6, '"F.Cu" "F.Paste" "F.Mask"'),
                ("5", 0, 0, 1.5, 1.5, '"F.Cu" "F.Mask"')]
        (lib / "U.kicad_mod").write_text(
            '(footprint "U" (layer "F.Cu")\n' + "".join(
                f'  (pad "{n}" smd rect (at {x} {y}) (size {w} {h}) (layers {ly}))\n'
                for n, x, y, w, h, ly in pads) + ")\n")
        (td / "board.toml").write_text('[project]\nfootprint_lib = "t.pretty"\n')
        four = td / "four.kicad_pcb"
        b4 = pcbnew.BOARD()
        b4.SetCopperLayerCount(4)
        net = pcbnew.NETINFO_ITEM(b4, "SIG")
        b4.Add(net)
        for k, (x, y, rot) in enumerate([(20, 20, 0), (40, 20, 90)]):
            fp = pcbnew.FootprintLoad(str(lib), "U")
            fp.SetReference(f"U{k + 1}")
            fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y)))
            fp.SetOrientationDegrees(rot)
            b4.Add(fp)
            for p in fp.Pads():
                if p.GetNumber() == "3":
                    p.SetNet(net)
        pcbnew.SaveBoard(str(four), b4)
        # as the board generator writes it: pads in library order
        text = four.read_text()
        import repair_pads as rp
        out, cur = [], 0
        for s0, e0 in rp.sexp_blocks(text, "footprint"):
            blk = text[s0:e0]
            spans = list(rp.sexp_blocks(blk, "pad"))
            by_key = {}
            for ps, pe in spans:
                by_key.setdefault(rp._pad_keys(blk[ps:pe])[0][0], []).append(blk[ps:pe])
            ordered = [by_key[k[0]].pop(0) for k in rp._pad_keys((lib / "U.kicad_mod").read_text())]
            body = blk[:spans[0][0]] + "\n\t\t".join(ordered) + blk[spans[-1][1]:]
            out += [text[cur:s0], body]
            cur = e0
        four.write_text("".join(out) + text[cur:])

        def pad_table(path):
            b = pcbnew.LoadBoard(str(path))
            return {fp.GetReference(): sorted(
                (p.GetNumber(), p.GetNetname(), round(pcbnew.ToMM(p.GetPosition().x), 3),
                 round(pcbnew.ToMM(p.GetPosition().y), 3),
                 round(pcbnew.ToMM(p.GetSize(pcbnew.F_Cu).x), 3),
                 round(pcbnew.ToMM(p.GetSize(pcbnew.F_Cu).y), 3),
                 tuple(sorted(b.GetLayerName(l) for l in p.GetLayerSet().Seq())))
                for p in fp.Pads()) for fp in b.GetFootprints()}

        want = pad_table(four)
        six = td / "six.kicad_pcb"
        shutil.copyfile(four, six)
        create_pcb.widen_stack(six, 6)
        order4 = re.findall(r'\(pad "([^"]*)"', four.read_text())
        order6 = re.findall(r'\(pad "([^"]*)"', six.read_text())
        check("the test board is in library order and the KiCad save reorders it",
              order4[:7] == [p[0] for p in pads] and order6 != order4, f"{order4} {order6}")
        check("widening alone keeps every pad's number, place, size and layers",
              pad_table(six) == want)
        results = {}
        for path in (four, six):
            n = 0

            def scramble(m):
                nonlocal n
                n += 1
                return f"{m.group(1)}{100 + n} {50 + n}{m.group(3)}"
            path.write_text(rp.PAD_AT.sub(scramble, path.read_text()))
            proc = run_py("repair_pads.py", "--board", str(path), "--config", str(td / "board.toml"))
            results[path.name] = (proc.returncode, pad_table(path) if proc.returncode == 0 else proc.stderr)
        check("pad repair restores a four-layer board's pads",
              results["four.kicad_pcb"] == (0, want), str(results["four.kicad_pcb"])[:600])
        check("pad repair after a KiCad save gives each pad its own position, not its neighbour's",
              results["six.kicad_pcb"] == (0, want), str(results["six.kicad_pcb"])[:600])
        # a footprint the library does not describe is refused, not guessed at
        odd = td / "odd.kicad_pcb"
        odd.write_text(four.read_text().replace('(pad "5"', '(pad "9"', 1))
        before = odd.read_text()
        proc = run_py("repair_pads.py", "--board", str(odd), "--config", str(td / "board.toml"))
        check("pads that do not pair with the library stop the repair and write nothing",
              proc.returncode != 0 and "do not pair" in proc.stderr and odd.read_text() == before,
              f"rc={proc.returncode} {proc.stderr[-300:]}")

    # --- drawn pads of one anchor size are not interchangeable ---
    with tempfile.TemporaryDirectory() as td:
        import check_lands
        import repair_pads as rp
        td_p = Path(td)
        lib = td_p / "lib.pretty"
        lib.mkdir()

        def seg(x, y, prim):
            return (f'  (pad "" smd custom (at {x} {y}) (size 0.2 0.2) (layers "F.Paste")\n'
                    f'    (options (clearance outline) (anchor circle))\n'
                    f'    (primitives {prim}))\n')
        wide = "(gr_poly (pts (xy -0.5 -0.1) (xy 0.5 -0.1) (xy 0.5 0.1) (xy -0.5 0.1)) (width 0) (fill yes))"
        tall = "(gr_arc (start -0.1 -0.5) (mid 0.05 0) (end -0.1 0.5) (width 0.2))"
        (lib / "ring.kicad_mod").write_text(
            '(footprint "ring" (version 20240108) (generator "test") (layer "F.Cu") (attr smd)\n'
            '  (property "Reference" "REF**" (at 0 -3 0) (layer "F.SilkS"))\n'
            '  (property "Value" "ring" (at 0 3 0) (layer "F.Fab"))\n'
            '  (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask"))\n'
            # drawing order, not the order a KiCad save sorts them into
            + seg(2, 0, tall) + seg(0, 2, wide) + seg(-2, 0, tall) + seg(0, -2, wide) + ")\n")
        br = pcbnew.BOARD()
        fp = pcbnew.FootprintLoad(str(lib), "ring")
        net = pcbnew.NETINFO_ITEM(br, "A")
        br.Add(net)
        br.Add(fp)
        fp.SetReference("M1")
        fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(20), pcbnew.FromMM(20)))
        fp.FindPadByNumber("1").SetNet(net)
        ring = td_p / "ring.kicad_pcb"
        pcbnew.SaveBoard(str(ring), br)
        (td_p / "board.toml").write_text(f'[project]\nfootprint_lib = "{lib}"\n')
        before = check_lands.compare(ring, lib)[0]
        proc = run_py("repair_pads.py", "--board", str(ring), "--config", str(td_p / "board.toml"))
        after = check_lands.compare(ring, lib)[0]
        check("pad repair keeps each drawn pad's own shape at its own place after a KiCad save",
              proc.returncode == 0 and before == {} and after == {},
              f"rc={proc.returncode} {proc.stderr[-200:]} before={before} after={after}")

    # --- cleanup_pass never removes locked copper ---
    # A dangling stub + via pair, laid twice: once locked, once free. The
    # free pair is dead copper and goes; the locked pair stays, and so does
    # a free duplicate's twin when the twin is locked.
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        board = td_p / "b.kicad_pcb"
        shutil.copyfile(EXAMPLE / "pre_route.kicad_pcb", board)
        shutil.copyfile(EXAMPLE / "unoq-power-shield.kicad_pro", td_p / "b.kicad_pro")
        cfg = td_p / "board.toml"
        cfg.write_text((EXAMPLE / "board.toml").read_text())
        b0 = pcbnew.LoadBoard(str(board))
        pour_codes = {z.GetNetCode() for z in b0.Zones() if not z.GetIsRuleArea()}
        pad = next(p for fp in b0.GetFootprints() for p in fp.Pads()
                   if p.GetNetCode() > 0 and p.GetNetCode() not in pour_codes
                   and p.IsOnLayer(pcbnew.F_Cu) and not p.HasHole())
        net, c = pad.GetNet(), pad.GetPosition()

        def _lay(dx_mm, dy_mm, locked):
            ex, ey = c.x + pcbnew.FromMM(dx_mm), c.y + pcbnew.FromMM(dy_mm)
            tr = pcbnew.PCB_TRACK(b0)
            tr.SetStart(pcbnew.VECTOR2I(c.x, c.y))
            tr.SetEnd(pcbnew.VECTOR2I(ex, ey))
            tr.SetWidth(pcbnew.FromMM(0.15))
            tr.SetLayer(pcbnew.F_Cu)
            tr.SetNet(net)
            tr.SetLocked(locked)
            b0.Add(tr)
            v = pcbnew.PCB_VIA(b0)
            v.SetPosition(pcbnew.VECTOR2I(ex, ey))
            v.SetWidth(pcbnew.F_Cu, pcbnew.FromMM(0.6))
            v.SetDrill(pcbnew.FromMM(0.3))
            v.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
            v.SetNet(net)
            v.SetLocked(locked)
            b0.Add(v)
            return (ex, ey)

        v_locked = _lay(0.0, -1.2, True)
        _lay(0.0, -1.2, False)             # a free copy on top of the locked pair
        v_free = _lay(0.0, 1.2, False)     # a free dangling pair on the other side
        pcbnew.SaveBoard(str(board), b0)
        p_cl = run_py("cleanup_pass.py", "--board", str(board), "--config", str(cfg))
        d_cl = last_json(p_cl.stdout)
        b1 = pcbnew.LoadBoard(str(board))
        at = {}
        for t in b1.GetTracks():
            pt = t.GetPosition() if t.Type() == pcbnew.PCB_VIA_T else t.GetEnd()
            at.setdefault((pt.x, pt.y), []).append((t.Type() == pcbnew.PCB_VIA_T, t.IsLocked()))
        check("cleanup_pass keeps a locked dangling stub and its via",
              p_cl.returncode == 0 and sorted(at.get(v_locked, [])) == [(False, True), (True, True)],
              f"exit {p_cl.returncode}, there: {at.get(v_locked)} {p_cl.stderr[-200:]}")
        check("cleanup_pass still prunes the same copper when it is not locked",
              v_free not in at, f"there: {at.get(v_free)}")
        check("cleanup_pass reports the locked items it kept",
              d_cl.get("locked_items") == 2 and d_cl.get("locked_kept", 0) >= 1,
              f"{d_cl.get('locked_items')} locked, {d_cl.get('locked_kept')} kept")

    # --- post_route_fix keeps what it lays off the board edge ---
    # With the edge rule widened to 3 mm, the bonds and links this pass adds
    # must all move inside it. (Before the edge test they did not: 35 of the
    # items it laid on this board sat inside the 3 mm band.)
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        board = td_p / "b.kicad_pcb"
        shutil.copyfile(EXAMPLE / "pre_route.kicad_pcb", board)
        shutil.copyfile(EXAMPLE / "unoq-power-shield.kicad_pro", td_p / "b.kicad_pro")
        cfg = td_p / "board.toml"
        ex_text = (EXAMPLE / "board.toml").read_text()
        wide = ex_text.replace("edge_clearance_mm = 0.5", "edge_clearance_mm = 3.0", 1)
        check("example board.toml carries the edge rule this test widens", wide != ex_text)
        cfg.write_text(wide)

        def _edge_gaps(path):
            bd = pcbnew.LoadBoard(str(path))
            bb = bd.GetBoardEdgesBoundingBox()
            out = set()
            for t in bd.GetTracks():
                is_via = t.Type() == pcbnew.PCB_VIA_T
                pts = [t.GetPosition()] if is_via else [t.GetStart(), t.GetEnd()]
                hw = (t.GetWidth(pcbnew.F_Cu) if is_via else t.GetWidth()) / 2
                gap = min(min(q.x - bb.GetLeft(), bb.GetRight() - q.x,
                              q.y - bb.GetTop(), bb.GetBottom() - q.y) for q in pts) - hw
                out.add((is_via, tuple((q.x, q.y) for q in pts), pcbnew.ToMM(int(gap))))
            return out

        had = _edge_gaps(board)
        p_fix = run_py("post_route_fix.py", "--board", str(board), "--config", str(cfg),
                       "--netlist", str(EXAMPLE / "netlist.csv"))
        laid = _edge_gaps(board) - had
        d_edge = last_json(p_fix.stdout)
        check("post_route_fix measures to the outline polygon, not its bounding box",
              d_edge.get("edge_outline") == "polygon" and d_edge.get("edge_segments", 0) >= 4
              and abs(d_edge.get("edge_clearance_mm", 0) - 3.0) < 1e-6,
              f"{d_edge.get('edge_outline')}, {d_edge.get('edge_segments')} segs, "
              f"{d_edge.get('edge_clearance_mm')} mm")
        near = sorted(g for _v, _p, g in laid if g < 3.0 - 0.001)
        check("post_route_fix still lays bonds and links with a wide edge rule",
              p_fix.returncode == 0 and len(laid) > 50, f"exit {p_fix.returncode}, laid {len(laid)}")
        check("post_route_fix lays no via or track inside the edge clearance",
              not near, f"{len(near)} item(s), closest {near[:1]} mm")

    # --- ...and off a cut-out the bounding box knows nothing about ---
    # Run once to learn where the pass puts a via, cut a round hole in the
    # outline right there, and run again from the same board: nothing it lays
    # the second time may sit inside the hole's edge band.
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        shutil.copyfile(EXAMPLE / "unoq-power-shield.kicad_pro", td_p / "b.kicad_pro")
        cfg = td_p / "board.toml"
        cfg.write_text((EXAMPLE / "board.toml").read_text())
        first = td_p / "first.kicad_pcb"
        shutil.copyfile(EXAMPLE / "pre_route.kicad_pcb", first)
        shutil.copyfile(td_p / "b.kicad_pro", td_p / "first.kicad_pro")
        b_pre = pcbnew.LoadBoard(str(first))
        had_v = {(t.GetPosition().x, t.GetPosition().y) for t in b_pre.GetTracks()
                 if t.Type() == pcbnew.PCB_VIA_T}
        run_py("post_route_fix.py", "--board", str(first), "--config", str(cfg),
               "--netlist", str(EXAMPLE / "netlist.csv"))
        b_first = pcbnew.LoadBoard(str(first))
        new_v = sorted({(t.GetPosition().x, t.GetPosition().y) for t in b_first.GetTracks()
                        if t.Type() == pcbnew.PCB_VIA_T} - had_v)
        check("post_route_fix lays vias on the example (cut-out test has a target)", bool(new_v))
        if new_v:
            hx, hy = new_v[len(new_v) // 2]
            # 3 mm: wide enough that its middle is further from every edge
            # than the clearance, so only an inside/outside test keeps copper out
            HOLE_R = pcbnew.FromMM(3.0)
            board = td_p / "b.kicad_pcb"
            b_cut = pcbnew.LoadBoard(str(EXAMPLE / "pre_route.kicad_pcb"))
            circ = pcbnew.PCB_SHAPE(b_cut)
            circ.SetShape(pcbnew.SHAPE_T_CIRCLE)
            circ.SetLayer(pcbnew.Edge_Cuts)
            circ.SetCenter(pcbnew.VECTOR2I(hx, hy))
            circ.SetEnd(pcbnew.VECTOR2I(hx + HOLE_R, hy))
            circ.SetWidth(pcbnew.FromMM(0.1))
            b_cut.Add(circ)
            pcbnew.SaveBoard(str(board), b_cut)
            had_all = {(t.Type(), t.GetStart().x, t.GetStart().y, t.GetEnd().x, t.GetEnd().y)
                       for t in pcbnew.LoadBoard(str(board)).GetTracks()}
            p_cut = run_py("post_route_fix.py", "--board", str(board), "--config", str(cfg),
                           "--netlist", str(EXAMPLE / "netlist.csv"))
            d_cut = last_json(p_cut.stdout)
            need = HOLE_R + pcbnew.FromMM(0.5)
            close = []
            for t in pcbnew.LoadBoard(str(board)).GetTracks():
                key = (t.Type(), t.GetStart().x, t.GetStart().y, t.GetEnd().x, t.GetEnd().y)
                if key in had_all:
                    continue
                is_via = t.Type() == pcbnew.PCB_VIA_T
                hw = (t.GetWidth(pcbnew.F_Cu) if is_via else t.GetWidth()) / 2
                s, e = t.GetStart(), t.GetEnd()
                dx, dy = e.x - s.x, e.y - s.y
                l2 = dx * dx + dy * dy
                u = 0 if l2 == 0 else max(0.0, min(1.0, ((hx - s.x) * dx + (hy - s.y) * dy) / l2))
                dist = ((hx - (s.x + u * dx)) ** 2 + (hy - (s.y + u * dy)) ** 2) ** 0.5
                if dist - hw < need - 1000:
                    close.append(round(pcbnew.ToMM(int(dist - hw - HOLE_R)), 3))
            check("post_route_fix reads a cut-out as part of the outline",
                  p_cut.returncode == 0 and d_cut.get("edge_outline") == "polygon"
                  and d_cut.get("edge_segments", 0) > 8,
                  f"exit {p_cut.returncode}, {d_cut.get('edge_outline')}, {d_cut.get('edge_segments')} segs")
            check("post_route_fix lays nothing inside a cut-out's edge clearance",
                  not close, f"gaps to the cut-out (mm): {sorted(close)[:5]}")

    # --- Item 1: post_route_fix forbids via-in-pad by default ---
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        board = td_p / "b.kicad_pcb"
        shutil.copyfile(EXAMPLE / "pre_route.kicad_pcb", board)
        shutil.copyfile(EXAMPLE / "unoq-power-shield.kicad_pro", td_p / "b.kicad_pro")
        cfg = td_p / "board.toml"
        cfg.write_text((EXAMPLE / "board.toml").read_text())

        # Count vias inside non-exempt SMD pads BEFORE and AFTER post_route_fix
        p_fix = run_py("post_route_fix.py", "--board", str(board), "--config", str(cfg),
                       "--netlist", str(EXAMPLE / "netlist.csv"))
        d_fix = last_json(p_fix.stdout)
        b_after = pcbnew.LoadBoard(str(board))
        ex_cfg = _lib.load_config(cfg)
        thermal_set = {(tv["ref"], tv["pad"]) for tv in ex_cfg.get("fanout", {}).get("thermal_vias", [])}
        # Measure every via against every non-exempt SMD pad mask opening on F.Mask/B.Mask
        bad_vias = []
        vias = [t for t in b_after.GetTracks() if t.Type() == pcbnew.PCB_VIA_T]
        f_mask, b_mask = b_after.GetLayerID("F.Mask"), b_after.GetLayerID("B.Mask")
        for v in vias:
            vx, vy = v.GetPosition().x, v.GetPosition().y
            vr = v.GetWidth(b_after.GetLayerID("F.Cu")) / 2.0
            for fp in b_after.GetFootprints():
                ref = fp.GetReference()
                for pad in fp.Pads():
                    if pad.HasHole():
                        continue
                    ls = pad.GetLayerSet()
                    if not (ls.Contains(f_mask) or ls.Contains(b_mask)):
                        continue
                    if (ref, pad.GetNumber()) in thermal_set:
                        continue
                    bb = pad.GetBoundingBox()
                    c = bb.GetCenter()
                    mm_exp = pad.GetLocalSolderMaskMargin() or 0
                    hw = bb.GetWidth() / 2.0 + max(0, mm_exp)
                    hh = bb.GetHeight() / 2.0 + max(0, mm_exp)
                    dx = max(abs(vx - c.x) - hw, 0.0)
                    dy = max(abs(vy - c.y) - hh, 0.0)
                    if (dx * dx + dy * dy) ** 0.5 < vr:
                        bad_vias.append(f"{ref}.{pad.GetNumber()}")
        check("post_route_fix with forbid_via_in_pad=true places 0 vias inside non-exempt SMD pads",
              p_fix.returncode == 0
              and d_fix.get("forbid_via_in_pad") is True
              and d_fix.get("pour_vias", 0) > 0
              and len(bad_vias) == 0,
              f"rc={p_fix.returncode} pour_vias={d_fix.get('pour_vias')} bad_vias={bad_vias[:6]}")

    # --- Item 8: check_placement [enclosure] wall clearance ---
    edges, cfaces, crefs = check_placement.enclosure_config({
        "enclosure": {"edge_clearance_mm": {"left": 0.6, "right": 0.6, "top": 0.6, "bottom": 7.0}}
    })
    avail, prob = check_placement.check_enclosure_wall("left", 0.5, 6.0, edges, False)
    check("enclosure wall flags connector facing 0.6 mm wall (1.1 < 6.0 mm)",
          prob is not None and abs(avail - 1.1) < 1e-6, f"avail={avail} prob={prob}")
    avail2, prob2 = check_placement.check_enclosure_wall("bottom", 0.5, 6.0, edges, False)
    check("enclosure wall passes connector facing 7.0 mm bottom wall (7.5 >= 6.0 mm)",
          prob2 is None and abs(avail2 - 7.5) < 1e-6, f"avail={avail2} prob={prob2}")
    avail3, prob3 = check_placement.check_enclosure_wall("left", 0.5, 6.0, edges, True)
    check("enclosure_cutout = true exempts wall port", prob3 is None and avail3 is None)

    # End-to-end check_placement.py on example board with [enclosure]
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        cfg = td_p / "board.toml"
        # Copy example footprint lib path by pointing [project] footprint_lib to example
        ex_text = (EXAMPLE / "board.toml").read_text().replace(
            'footprint_lib = "unoq_power_shield.pretty"',
            f'footprint_lib = "{(EXAMPLE / "unoq_power_shield.pretty").resolve()}"',
        )
        # J3 faces left (6mm depth) -> 0.6mm wall MUST FAIL; J4 faces bottom (6mm) -> 7.0mm wall PASSES!
        cfg.write_text(
            ex_text
            + '\n[enclosure]\nedge_clearance_mm = { left = 0.6, right = 0.6, top = 0.6, bottom = 7.0 }\n'
        )
        p_cp = run_py("check_placement.py", "--board", str(EXAMPLE / "unoq-power-shield.kicad_pcb"),
                      "--config", str(cfg), "--netlist", str(EXAMPLE / "netlist.csv"))
        d_cp = last_json(p_cp.stdout)
        by_ref = {c["ref"]: c for c in d_cp.get("connectors", [])}
        check("check_placement flags J3 facing 0.6 mm left enclosure wall while J4 bottom passes",
              p_cp.returncode == 1
              and by_ref["J3"]["ok"] is False
              and by_ref["J4"]["ok"] is True
              and "enclosure wall on left" in p_cp.stderr,
              f"rc={p_cp.returncode} J3={by_ref.get('J3', {}).get('ok')} J4={by_ref.get('J4', {}).get('ok')}")

        # Adding cutout_refs = ["J3"] (and J1/J2 need 10mm on bottom -> give bottom 10.5 or cutout)
        cfg2 = td_p / "board2.toml"
        cfg2.write_text(
            ex_text
            + '\n[enclosure]\nedge_clearance_mm = { left = 0.6, right = 0.6, top = 0.6, bottom = 10.5 }\n'
            + 'cutout_refs = ["J3"]\n'
        )
        p_cp2 = run_py("check_placement.py", "--board", str(EXAMPLE / "unoq-power-shield.kicad_pcb"),
                       "--config", str(cfg2), "--netlist", str(EXAMPLE / "netlist.csv"))
        check("check_placement passes when cutout_refs excuses J3 and bottom wall clears J1/J2/J4",
              p_cp2.returncode == 0, f"rc={p_cp2.returncode} stderr={p_cp2.stderr}")

    # --- Item 5 (KiCad DRC integration): verify 0.45/0.20 via passes DRC with synced .kicad_pro ---
    if shutil.which("kicad-cli"):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            board = td_p / "b.kicad_pcb"
            shutil.copyfile(EXAMPLE / "pre_route.kicad_pcb", board)
            pro = td_p / "b.kicad_pro"
            shutil.copyfile(EXAMPLE / "unoq-power-shield.kicad_pro", pro)
            # Add a 0.45/0.20 via in open space on GND
            b = pcbnew.LoadBoard(str(board))
            v = pcbnew.PCB_VIA(b)
            v.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(138.0), pcbnew.FromMM(105.0)))
            v.SetWidth(pcbnew.FromMM(0.45))
            v.SetDrill(pcbnew.FromMM(0.20))
            v.SetViaType(pcbnew.VIATYPE_THROUGH)
            v.SetLayerPair(b.GetLayerID("F.Cu"), b.GetLayerID("B.Cu"))
            v.SetNet(b.FindNet("GND"))
            b.Add(v)
            pcbnew.SaveBoard(str(board), b)

            # Sync .kicad_pro with [[fanout.target]] 0.45/0.20 via apply_netclasses
            cfg = td_p / "board.toml"
            cfg.write_text(
                (EXAMPLE / "board.toml").read_text()
                + '\n[[fanout.target]]\nref = "U1"\ntrack_width_mm = 0.2\nvia_size_mm = 0.45\nvia_drill_mm = 0.20\n'
            )
            p_nc = run_py("apply_netclasses.py", "--board", str(board),
                          "--netlist", str(EXAMPLE / "netlist.csv"), "--config", str(cfg))
            drc_json = td_p / "drc.json"
            subprocess.run(["kicad-cli", "pcb", "drc", "--format", "json", "-o", str(drc_json), str(board)],
                           capture_output=True, text=True)
            viols = json.loads(drc_json.read_text()).get("violations", [])
            via_rule_errs = [x for x in viols if x.get("type") in ("via_diameter", "drill_out_of_range", "via_dangling_ignored")]
            via_size_errs = [x for x in viols if x.get("type") in ("via_diameter", "drill_out_of_range")]
            check("KiCad DRC accepts 0.45/0.20 via once apply_netclasses syncs .kicad_pro rules",
                  p_nc.returncode == 0 and len(via_size_errs) == 0,
                  f"rc={p_nc.returncode} errs={via_size_errs}")


def main() -> int:
    for test in (test_project_rules, test_bom_dnp_and_rot180, test_hooks, test_route_timeout,
                 test_thermal_via_grid, test_pcbnew_suite):
        try:
            test()
        except (Exception, SystemExit):         # a pass that refuses ends with SystemExit
            check(f"{test.__name__} ran to its end", False, traceback.format_exc()[-900:])
    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
