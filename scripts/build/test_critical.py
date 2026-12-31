#!/usr/bin/env python3
"""Tests for critical nets: the declaration, the gates, the pre-route.

    ./run.sh python3 scripts/build/test_critical.py

The first half needs nothing but Python. The second half (the pre-route on
the example board) needs pcbnew and is skipped, loudly, without it.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import _critical as cr  # noqa: E402
import critical_nets as cn  # noqa: E402
import validate_gerbers as vg  # noqa: E402

EXAMPLE = HERE.parent.parent / "examples" / "unoq-power-shield"
failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


NETS = ["GND", "VIN", "SW", "BOOT", "FB", "USB_DP", "USB_DM", "LED1"]


def load(crit=None, **route):
    cfg = {"route": {**({"critical": crit} if crit is not None else {}), **route}}
    try:
        return cr.load(cfg, NETS), None
    except cr.CriticalError as exc:
        return None, str(exc)


def declaration_tests() -> None:
    c, err = load([{"name": "sw", "nets": ["SW"], "reason": "hot", "width_mm": 0.5,
                    "layers": ["F_Cu"], "max_length_mm": 10}])
    check("a class loads and resolves its nets", c is not None and c.nets == ["SW"], str(err))
    check("one allowed layer implies no vias", c is not None and c.classes[0].max_vias == 0)
    c, err = load([{"name": "p", "nets": ["USB_D?"], "reason": "pair", "max_skew_mm": 0.3}])
    check("a pattern resolves in netlist order",
          c is not None and c.nets == ["USB_DP", "USB_DM"], str(err))
    c, err = load([{"name": "p", "nets": ["usb_d*", "sw"], "reason": "as KiCad reads a name"}])
    check("... in either case, like every net pattern here",
          c is not None and c.nets == ["USB_DP", "USB_DM", "SW"], str(err))
    for name, entry, want in [
        ("a pattern that matches no net is refused", {"name": "x", "nets": ["LX"], "reason": "r"}, "matches no net"),
        ("a class with no reason is refused", {"name": "x", "nets": ["SW"]}, "reason"),
        ("an unknown key is refused", {"name": "x", "nets": ["SW"], "reason": "r", "widht_mm": 1}, "unknown key"),
        ("a zero width is refused", {"name": "x", "nets": ["SW"], "reason": "r", "width_mm": 0}, "positive"),
        ("skew on three nets is refused", {"name": "x", "nets": ["SW", "FB", "BOOT"], "reason": "r",
                                           "max_skew_mm": 1}, "two nets"),
        ("a plane net that does not exist is refused", {"name": "x", "nets": ["SW"], "reason": "r",
                                                        "over_plane": {"net": "AGND", "layer": "In1_Cu"}}, "not in the netlist"),
    ]:
        c, err = load([entry])
        check(name, c is None and want in (err or ""), str(err))
    c, err = load([{"name": "a", "nets": ["SW"], "reason": "r"}, {"name": "b", "nets": ["S*"], "reason": "r"}])
    check("a net claimed by two classes is refused", c is None and "already in class" in err, str(err))
    c, err = load([{"name": "a", "nets": ["SW"], "reason": "r"}], critical_none="nothing here")
    check("critical_none beside a class is refused", c is None, str(err))
    c, err = load(critical_accept=[{"net": "SW", "reason": ""}])
    check("an accept with no reason is refused", c is None, str(err))
    c, err = load([{"name": "a", "nets": ["SW"], "reason": "r"}], critical_accept=[{"net": "SW", "reason": "x"}])
    check("accepting a net that is declared critical is refused", c is None, str(err))


def detector_tests() -> None:
    roles = {n: cr.pin_role(n) for n in
             ["SW", "SW1", "LX_2", "PH", "PH3", "BOOT", "VSENSE", "XTAL_IN", "OSC32_IN",
              "D+", "USB_D-", "DP1", "ANT", "SWDIO", "SWCLK", "EN", "D1", "GND",
              "BST_A+", "BSTB-", "MCLK", "I2S1_MCLK2_OUT", "BCLK", "SCLK", "BSTATUS",
              "PDMCLK", "PDM_CLK", "DMCLK1"]}
    check("switch, boot, feedback, crystal, USB and antenna pins are recognised",
          all(roles[n] for n in ["SW", "SW1", "LX_2", "PH", "BOOT", "VSENSE", "XTAL_IN",
                                 "OSC32_IN", "D+", "USB_D-", "ANT", "BST_A+", "BSTB-", "MCLK",
                                 "I2S1_MCLK2_OUT"]), str(roles))
    check("port, debug and bit-clock pins are not (PH3, DP1, SWDIO, SWCLK, EN, D1, GND, PDMCLK)",
          not any(roles[n] for n in ["PH3", "DP1", "SWDIO", "SWCLK", "EN", "D1", "GND", "BCLK",
                                     "SCLK", "BSTATUS", "PDMCLK", "PDM_CLK", "DMCLK1"]),
          str(roles))
    with tempfile.TemporaryDirectory() as td:
        nl = Path(td) / "netlist.csv"
        nl.write_text("Net,RefDes,Pin,PinName,Note\n"
                      "SW,U1,1,SW,\nSW,L1,1,~,\nBOOT,U1,2,BOOT,\nBOOT,C1,1,~,\n"
                      "KEY,SW1,1,SW,\nKEY,R1,1,~,\nGND,U1,3,GND,\nGND,C1,2,~,\n"
                      "LONE,U1,4,FB,\nNC,U1,5,XIN,\n")
        nets = cr.net_names(nl)

        def verdict(route):
            try:
                crit = cr.load({"route": route}, nets)
            except cr.CriticalError as exc:
                return None, [str(exc)]
            return cn.declaration(crit, {"route": route}, str(nl))

        rep, fails = verdict({})
        check("undeclared suspects fail, each by name",
              len(fails) == 3 and all(any(f"'{n}'" in f for f in fails) for n in ("SW", "BOOT", "KEY")),
              str(fails))
        check("a one-pin net and an NC pin are not suspects",
              not any("LONE" in f or "'NC'" in f for f in fails), str(fails))
        crit0 = cr.load({"route": {}}, nets)
        und = cr.undeclared(crit0, str(nl), {"SW"})
        check("a suspect that is a pour net is reported, not demanded",
              [s["net"] for s in und["poured"]] == ["SW"]
              and "SW" not in [s["net"] for s in und["open"]], str(und))
        rep, fails = verdict({"critical_none": "nothing"})
        check("critical_none does not answer for a switch node the detector found",
              len(fails) == 3, str(fails))
        answered = {"critical": [{"name": "hot", "nets": ["SW", "BOOT"], "reason": "buck"}],
                    "critical_accept": [{"net": "KEY", "reason": "a push button named SW1"}]}
        rep, fails = verdict(answered)
        check("declared plus accepted answers every suspect", not fails, str(fails))
        stale = dict(answered, critical_accept=answered["critical_accept"]
                     + [{"net": "GND", "reason": "x"}])
        rep, fails = verdict(stale)
        check("an accept nothing asks for is stale and fails",
              len(fails) == 1 and "GND" in fails[0], str(fails))
        nl.write_text("Net,RefDes,Pin,PinName,Note\nLED,D1,1,A,\nLED,R1,1,~,\n")
        nets = cr.net_names(nl)
        rep, fails = verdict({})
        check("a board that declares nothing and says nothing fails", len(fails) == 1, str(fails))
        rep, fails = verdict({"critical_none": "one LED and a resistor"})
        check("critical_none with a reason passes when the detector finds nothing", not fails, str(fails))

        # a number behind BOOT or PH: a strap and a port on a processor, a
        # bootstrap and a phase on a regulator with several outputs
        def asked(*pins: str) -> list[str]:
            nl.write_text("Net,RefDes,Pin,PinName\n" + "".join(
                f"{name},U1,{i},{name}\n{name},R{i},1,~\n" for i, name in enumerate(pins, 1)))
            return sorted(x["net"] for x in cr.suspects(nl))
        for what, pins, want in (
                ("a processor's BOOT0, BOOT1, PH0 and PH1", ("BOOT0", "BOOT1", "PH0", "PH1", "PA0", "PB13"), []),
                ("a module's too", ("BOOT0", "GPIO-PG10", "GPIO-PC3", "GPIO-PD13"), []),
                ("BOOT1 beside SW1", ("BOOT1", "SW1", "VIN"), ["BOOT1", "SW1"]),
                ("BOOT1 and BOOT2 beside PH1 and PH2", ("BOOT1", "BOOT2", "PH1", "PH2", "VIN"),
                 ["BOOT1", "BOOT2", "PH1", "PH2"]),
                ("... with power-good pins PG1 and PG2", ("BOOT1", "PH_1", "PG1", "PG2"), ["BOOT1", "PH_1"]),
                ("BOOT1 with neither", ("BOOT1", "BOOT2", "AC1", "AC2"), ["BOOT1", "BOOT2"]),
                ("PH1 on a part without a bootstrap", ("PH0", "PH1", "DIV"), [])):
            got = asked(*pins)
            check(f"{what}: {'asked about' if want else 'not asked about'}", got == want, str(got))
        for names, text in (("with no PinName column", "Net,RefDes,Pin\nLX,U1,1\nLX,L1,1\n"),
                            ("with an empty one", "Net,RefDes,Pin,PinName\nLX,U1,1,\nLX,L1,1,\n"),
                            ("with ~ in every row", "Net,RefDes,Pin,PinName\nLX,U1,1,~\nLX,L1,1,~\n")):
            nl.write_text(text)
            nets = cr.net_names(nl)
            rep, fails = verdict({"critical": [{"name": "a", "nets": ["LX"], "reason": "r"}]})
            check(f"a netlist {names} is not an answer: nothing could be found in it",
                  len(fails) == 1 and "PinName" in fails[0], str(fails))
            rep, fails = verdict({"critical_none": "two LEDs, no part has pins worth a name"})
            check(f"... unless board.toml says in words that nothing is critical ({names})", not fails, str(fails))


def judge_tests() -> None:
    crit, err = load([{"name": "sw", "nets": ["SW"], "reason": "r", "width_mm": 0.5,
                       "layers": ["F_Cu"], "max_length_mm": 10, "clearance_mm": 0.3,
                       "over_plane": {"net": "GND", "layer": "In1_Cu", "max_gap_mm": 0.2}},
                      {"name": "usb", "nets": ["USB_DP", "USB_DM"], "reason": "r", "max_skew_mm": 0.5}])
    assert crit is not None, err

    def meas(**sw):
        base = {"class": "sw", "open_links": 0, "segments": 3, "length_mm": 8.0, "vias": 0,
                "min_width_mm": 0.5, "layers": ["F_Cu"], "pads": ["U1.1", "L1.1"],
                "min_clearance_mm": 0.4, "clearance_to": "track of FB", "clearance_at": [1, 2, "F_Cu"],
                "plane_zones": 1, "plane_gap_mm": 0.0, "plane_uncovered_mm": 0.0, "plane_gap_at": None}
        base.update(sw)
        pair = {"class": "usb", "open_links": 0, "segments": 2, "vias": 0, "min_width_mm": 0.2,
                "layers": ["F_Cu"], "pads": ["J1.2", "U2.3"]}
        return {"SW": base, "USB_DP": dict(pair, length_mm=20.0), "USB_DM": dict(pair, length_mm=20.3)}

    check("a net inside its class has no failure", cn.judge(crit, meas()) == [])
    for name, change, want in [
        ("an open critical net fails", {"open_links": 1}, "not connected"),
        ("a thin track fails", {"min_width_mm": 0.25}, "wide"),
        ("a track on another layer fails", {"layers": ["B_Cu", "F_Cu"]}, "B_Cu"),
        ("a via on a one-layer class fails", {"vias": 1}, "via"),
        ("a long net fails", {"length_mm": 10.5}, "class allows 10"),
        ("copper too near fails", {"min_clearance_mm": 0.2}, "class wants 0.3"),
        ("a gap in the plane fails", {"plane_gap_mm": 0.9, "plane_gap_at": [3, 4, "F_Cu"]}, "no GND copper under it"),
        ("no plane at all fails", {"plane_zones": 0}, "no GND pour"),
    ]:
        f = cn.judge(crit, meas(**change))
        check(name, len(f) == 1 and want in f[0], str(f))
    m = meas()
    m["USB_DM"]["length_mm"] = 21.0
    f = cn.judge(crit, m)
    check("a pair whose lengths differ too much fails", len(f) == 1 and "differ by 1.00" in f[0], str(f))


# ---- the gerber side --------------------------------------------------------
G_HEAD = ("%FSLAX46Y46*%\n%MOMM*%\n%ADD10C,0.500000*%\n%ADD11C,0.200000*%\n"
          "%TA.AperFunction,ViaPad*%\n%ADD12C,0.600000*%\n%TD*%\n%ADD13R,1.000000X1.000000*%\n")


def g(v: float) -> str:
    return str(int(round(v * 1e6)))


def g_track(net, x1, y1, x2, y2, ap=10) -> str:
    return f"%TO.N,{net}*%\nD{ap}*\nX{g(x1)}Y{g(y1)}D02*\nX{g(x2)}Y{g(y2)}D01*\n%TD*%\n"


def g_pad(net, ref, pin, x, y) -> str:
    return f"%TO.P,{ref},{pin}*%\n%TO.N,{net}*%\nD13*\nX{g(x)}Y{g(y)}D03*\n%TD*%\n"


def g_via(net, x, y) -> str:
    return f"%TO.N,{net}*%\nD12*\nX{g(x)}Y{g(y)}D03*\n%TD*%\n"


def g_region(pts) -> str:
    out = f"G36*\nX{g(pts[0][0])}Y{g(pts[0][1])}D02*\n"
    for x, y in pts[1:] + pts[:1]:
        out += f"X{g(x)}Y{g(y)}D01*\n"
    return out + "G37*\n"


def gerber_run(front: str, plane: str, cls: dict) -> dict:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "fab"
        root.mkdir()
        (root / "b-F_Cu.gbr").write_text(G_HEAD + front + "M02*\n")
        (root / "b-In1_Cu.gbr").write_text(G_HEAD + plane + "M02*\n")
        nl = Path(td) / "netlist.csv"
        nl.write_text("Net,RefDes,Pin\nSW,U1,1\nSW,L1,1\nFB,U1,2\nFB,R1,1\nGND,U1,3\nGND,C1,2\n")
        pkg = vg.load_package(root)
        pkg.netlist_csv = nl
        rep = vg.Report()
        vg.check_critical_nets(pkg, {"route": {"critical": [cls]}}, rep)
        return {r.check: (r.status, r.detail) for r in rep.results}


def gerber_tests() -> None:
    cls = {"name": "sw", "nets": ["SW"], "reason": "r", "width_mm": 0.5, "layers": ["F_Cu"],
           "max_length_mm": 12, "clearance_mm": 0.3,
           "over_plane": {"net": "GND", "layer": "In1_Cu", "max_gap_mm": 0.3}}
    pads = g_pad("SW", "U1", "1", 10, 10) + g_pad("SW", "L1", "1", 20, 10)
    full = g_region([(0, 0), (40, 0), (40, 30), (0, 30)])
    good = pads + g_track("SW", 10, 10, 20, 10) + g_track("FB", 10, 14, 20, 14, ap=11)
    r = gerber_run(good, full, cls)
    check("gerbers: a net inside its class passes",
          r.get("critical/sw/SW", ("", ""))[0] == vg.PASS, str(r))
    for name, front, plane, want in [
        ("gerbers: a thin track fails", pads + g_track("SW", 10, 10, 20, 10, ap=11), full, "wide"),
        ("gerbers: a long detour fails",
         pads + g_track("SW", 10, 10, 10, 18) + g_track("SW", 10, 18, 20, 18) + g_track("SW", 20, 18, 20, 10),
         full, "class allows 12"),
        ("gerbers: a via fails", good + g_via("SW", 15, 10), full, "via"),
        ("gerbers: another net's track too near fails",
         pads + g_track("SW", 10, 10, 20, 10) + g_track("FB", 12, 10.5, 18, 10.5, ap=11), full, "class wants 0.3"),
        ("gerbers: a slot in the plane under the track fails", good,
         g_region([(0, 0), (14, 0), (14, 30), (0, 30)]) + g_region([(16, 0), (40, 0), (40, 30), (16, 30)]),
         "no copper under it"),
    ]:
        r = gerber_run(front, plane, cls)
        st, detail = r.get("critical/sw/SW", ("", ""))
        check(name, st == vg.FAIL and want in detail, f"{st}: {detail}")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "fab"
        root.mkdir()
        (root / "b-F_Cu.gbr").write_text(G_HEAD + good + "M02*\n")
        pkg = vg.load_package(root)
        rep = vg.Report()
        vg.check_critical_nets(pkg, {}, rep)
        check("gerbers: no declaration at all is a SKIP, never a pass",
              [r.status for r in rep.results] == [vg.SKIP], str([(r.status, r.detail) for r in rep.results]))


# ---- the pre-route, on the example board -------------------------------------
def run_py(script: str, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(HERE / script), *argv], capture_output=True, text=True)


def last_json(text: str) -> dict:
    for line in reversed(text.strip().splitlines()):
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            continue
    return {}


def preroute_tests() -> None:
    try:
        import pcbnew
    except ImportError:
        print("SKIP  pre-route tests: no pcbnew here (run under ./run.sh)")
        return
    ex_cfg = (EXAMPLE / "board.toml").read_text()
    check("the example declares its switch node", 'name = "switch_node"' in ex_cfg)
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        board = td_p / "b.kicad_pcb"
        shutil.copyfile(EXAMPLE / "pre_route.kicad_pcb", board)
        shutil.copyfile(EXAMPLE / "unoq-power-shield.kicad_pro", td_p / "b.kicad_pro")
        cfg = td_p / "board.toml"
        cfg.write_text(ex_cfg)
        nl = str(EXAMPLE / "netlist.csv")
        p = run_py("critical_nets.py", "--stage", "declare", "--config", str(cfg), "--netlist", nl)
        check("the example answers for every suspect pin", p.returncode == 0, p.stderr[-300:])
        p = run_py("critical_nets.py", "--stage", "pre", "--board", str(board),
                   "--config", str(cfg), "--netlist", nl)
        d = last_json(p.stdout)
        check("before the pre-route the critical nets are open, and that fails",
              p.returncode == 1 and any("not connected" in f for f in d.get("failures", [])),
              str(d.get("failures"))[:300])
        check("... in words of its own, and not in a dozen lines of wxWidgets'",
              "PH" in p.stderr and "Debug: " not in p.stderr, p.stderr[:300])
        # What else KiCad says while it loads a board is passed on.
        p = subprocess.run([sys.executable, "-c", "import os, sys, pcbnew, _lib\n"
                            "real = pcbnew.LoadBoard\n"
                            "pcbnew.LoadBoard = lambda path: (os.write(2, b'KiCad: odd\\n'), real(path))[1]\n"
                            "print([_lib.load_board(sys.argv[1]) is not None for _ in range(3)])\n"
                            "os.write(2, b'after\\n')\n"
                            "pcbnew.LoadBoard = lambda path: None\n_lib.load_board('none')\n", str(board)],
                           capture_output=True, text=True, cwd=HERE)
        check("what KiCad says of a board while it loads is passed on, in its place",
              p.stdout.strip() == "[True, True, True]" and p.stderr.splitlines()[:4] == ["KiCad: odd"] * 3 + ["after"],
              p.stdout + p.stderr[:600])
        check("... and a board that it cannot read is a failure", p.returncode == 1
              and "pcbnew could not load none" in p.stderr, p.stderr[-300:])
        for net in ("PH", "BOOT", "FB"):
            run_py("finish_routes.py", "--board", str(board), "--config", str(cfg), "--netlist", nl,
                   "--only", net, "--front-first", "--lock")
        b = pcbnew.LoadBoard(str(board))
        mine = [t for t in b.GetTracks() if t.GetNetname() in ("PH", "BOOT", "FB")]
        check("the pre-route lays the critical nets", len(mine) >= 6, f"{len(mine)} item(s)")
        check("every item it lays is locked", mine and all(t.IsLocked() for t in mine))
        ph = [t for t in mine if t.GetNetname() == "PH" and t.GetClass() != "PCB_VIA"]
        asked = next(c["width_mm"] for c in tomllib.loads(ex_cfg)["route"]["critical"] if c["name"] == "switch_node")
        check("the switch node is laid at its class width, on its class layer, with no via",
              ph and all(abs(pcbnew.ToMM(t.GetWidth()) - asked) < 1e-6 and t.GetLayer() == pcbnew.F_Cu
                         for t in ph)
              and not any(t.GetClass() == "PCB_VIA" for t in mine),
              str(sorted({(pcbnew.ToMM(t.GetWidth()), b.GetLayerName(t.GetLayer())) for t in ph})))
        p = run_py("critical_nets.py", "--stage", "pre", "--board", str(board),
                   "--config", str(cfg), "--netlist", nl)
        d = last_json(p.stdout)
        check("after the pre-route every class holds", p.returncode == 0 and d.get("ok") is True,
              str(d.get("failures")))
        ph_m = (d.get("nets") or {}).get("PH", {})
        check("the switch node runs over unbroken ground",
              ph_m.get("plane_zones", 0) >= 1 and ph_m.get("plane_gap_mm", 9) == 0.0, str(ph_m))
        cfg.write_text(ex_cfg.replace("max_length_mm = 20.0", "max_length_mm = 5.0", 1))
        p = run_py("critical_nets.py", "--stage", "pre", "--board", str(board),
                   "--config", str(cfg), "--netlist", nl)
        d = last_json(p.stdout)
        check("a class the copper does not meet fails the gate, naming the net",
              p.returncode == 1 and any(f.startswith("PH [switch_node]") and "class allows 5" in f
                                        for f in d.get("failures", [])), str(d.get("failures")))
        cfg.write_text(ex_cfg)
        out = td_p / "pics"
        p = run_py("render_critical.py", "--board", str(board), "--config", str(cfg),
                   "--netlist", nl, "--out", str(out))
        check("render_critical writes one picture per net and an index",
              p.returncode == 0 and sorted(x.name for x in out.iterdir())
              == ["bootstrap__BOOT.svg", "feedback__FB.svg", "index.html", "switch_node__PH.svg"],
              p.stderr[-300:])
        # the later passes must leave the locked pre-route alone
        before = sorted((t.GetStart().x, t.GetStart().y, t.GetEnd().x, t.GetEnd().y) for t in mine)
        run_py("post_route_fix.py", "--board", str(board), "--config", str(cfg), "--netlist", nl)
        run_py("cleanup_pass.py", "--board", str(board), "--config", str(cfg))
        b2 = pcbnew.LoadBoard(str(board))
        after = sorted((t.GetStart().x, t.GetStart().y, t.GetEnd().x, t.GetEnd().y)
                       for t in b2.GetTracks() if t.GetNetname() in ("PH", "BOOT", "FB"))
        check("post_route_fix and cleanup_pass leave the critical copper as laid", before == after,
              f"{len(before)} before, {len(after)} after")


def main() -> int:
    declaration_tests()
    detector_tests()
    judge_tests()
    gerber_tests()
    preroute_tests()
    print(f"\n{len(failures)} failure(s)" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
