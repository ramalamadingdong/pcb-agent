#!/usr/bin/env python3
"""Route the board, off a snapshot, and verify the router actually routed.

Routing is the only slow, non-repeatable step, and importing the router's
output rewrites the board into a format the rest of the tools cannot read.
So it lives here, starting from a snapshot, and placement can be re-run
twenty times without paying for a re-route.

    snapshot -> export DSN -> freerouting -> import SES
             -> post_route_fix -> finish_routes -> cleanup -> fill -> DRC x N

Every stage is one of the passes in this directory, run as a subprocess; each
one's JSON line is collected into this pass's own JSON line under "stages".

THE THINGS THAT ARE NOT PREFERENCES
-----------------------------------
* **Use `-mt 1`.** Freerouting itself warns that multi-threaded optimization
  is broken and generates clearance violations, and it does: `-mt 4` gave
  19-20 DRC errors (5 clearance, 5 shorts, 1 tracks-crossing, 4 mask
  bridges) where `-mt 1` gave ZERO routing violations on the same input, and
  converged FASTER (61 s vs 210 s) because it stops when it stops improving
  instead of grinding out every pass.
* **Run it in the foreground.** Backgrounding it (`nohup ... &`) makes it
  open the .dsn and exit without routing.
* **Each release needs a different Java, so resolve it before the slow
  step.** Running a jar on too old a JRE dies with UnsupportedClassVersionError
  *after* the DSN export has already spent a minute, so the required
  class-file version is read out of the jar itself rather than assumed.
  Override the interpreter with FREEROUTING_JAVA.
* **Count copper segments across the router call.** If it lists nets
  correctly and emits zero copper, that is a silent no-op and its own report
  will not tell you. This pass fails loudly on it.
* **DRC is not deterministic — sample it, and gate on it.** Five runs by
  default (drc_sample.py). Anything unexplained in ANY run fails the route:
  an error not in the board.toml ledger, an unconnected item, a stale ledger
  entry. The JSON line is still emitted first, so the evidence survives.
* **Measure what the router left, yourself.** Right after the SES import,
  before the completion passes paper over it, the unconnected nets are
  counted by pcbnew (``unrouted_after_router``), not read from
  Freerouting's log. It is the number the placement loop scores against
  (score_route.py, /improve-placement).
* `ImportSpecctraSES` + `SaveBoard` rewrites the board into the name-only net
  dialect: the top-level `(net <id> "<name>")` table goes to zero entries.
  KiCad, DRC and every fab export read this fine, but tools with their own
  board parser cannot — so route AFTER the build passes, never before, and
  do not assert the net table downstream of the import. It is asserted once,
  inside export_dsn, which is where an empty one would actually hurt: the
  router would report "nets to route: 0" and do nothing.

Environment: FREEROUTING_JAR (required), FREEROUTING_JAVA (default `java`),
KICAD_CLI (default `kicad-cli`).

board.toml keys consumed: `[drc]` / `[[drc.accept]]` (via drc_sample.py);
`--config` is also forwarded verbatim to every pass it runs.

Not ported from the source shell script:
  * the multi-candidate JRE search (`~/.local/java/jdk-*`, a distribution's
    install path). Which JREs a host has is host-specific; the class-file
    check and the FREEROUTING_JAVA override are what survive.
  * the router A/B comparison log (version-vs-version violation counts, the
    confounds tested and ruled out) and the "why not this other router"
    argument. Both are findings about one board's copy of two jars.
  * the download-it-yourself hint on a missing jar — `make setup` and
    `scripts/fetch-freerouting.sh` fetch the pinned, checksum-verified jar.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import drc_sample  # noqa: E402
import _rules  # noqa: E402
from _lib import (OVERRIDE_ENV, count_segments, emit, fail,  # noqa: E402
                  load_config, pass_parser, unrouted_nets)

HERE = Path(__file__).resolve().parent

# Unique per-run temp names: an orphaned router process from a killed run once
# overwrote the .ses mid-route and its STALE PLACEMENT was imported,
# scrambling the entire floorplan. Never share these files.
RUN_ID = os.getpid()

# The lines worth putting in front of a human while the router runs.
FR_INTERESTING = re.compile(
    r"Auto-routing|optimization|Saving|ERROR|pass|incomplete|items|Starting|completed",
    re.I)


def log(*a) -> None:
    print(*a, file=sys.stderr)


# ---- freerouting runtime resolution -----------------------------------------

def jar_needs_java(jar: Path) -> int | None:
    """The Java feature version this jar was compiled for, read out of it."""
    try:
        with zipfile.ZipFile(jar) as z:
            mf = z.read("META-INF/MANIFEST.MF").decode("utf-8", "replace")
            m = re.search(r"^Main-Class:\s*(\S+)", mf, re.M)
            if not m:
                return None
            data = z.read(m.group(1).replace(".", "/") + ".class")
    except (OSError, KeyError, zipfile.BadZipFile):
        return None
    if len(data) < 8:
        return None
    # bytes 7-8 of a .class file are the big-endian major version; major-44 = Java N
    return int.from_bytes(data[6:8], "big") - 44


def java_feature(java: str) -> int | None:
    try:
        p = subprocess.run([java, "-version"], capture_output=True, text=True)
    except OSError:
        return None
    m = re.search(r'version "(\d+)(?:\.(\d+))?', (p.stderr or "") + (p.stdout or ""))
    if not m:
        return None
    major, minor = int(m.group(1)), int(m.group(2) or 0)
    return minor if major == 1 else major     # 1.8 -> 8, 17 -> 17


def jar_major(jar: Path) -> int:
    m = re.match(r"freerouting-(\d+)\.", jar.name)
    return int(m.group(1)) if m else 1


# ---- pass plumbing -----------------------------------------------------------

def run_pass(script: str, *argv: str, allow: tuple[int, ...] = (0,),
             env: dict | None = None) -> tuple[dict, int]:
    """Run a build pass, return (its JSON line, exit code).

    stdout is captured because the JSON line is the pass's report; stderr is
    inherited so its progress lands in front of the human as it happens.
    """
    cmd = [sys.executable, str(HERE / script), *argv]
    log("+", " ".join(cmd))
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, text=True, env=env)
    data: dict = {}
    for line in reversed(proc.stdout.strip().splitlines()):
        try:
            data = json.loads(line)
            break
        except json.JSONDecodeError:
            continue
    if proc.returncode not in allow:
        fail(f"{script}: exit {proc.returncode} — routing stopped, "
             f"board left as {script} found it")
    return data, proc.returncode


DEFAULT_RETRY_ATTEMPTS = 4
DEFAULT_RETRY_EDGE_STEP_MM = 0.02


def retry_ladder(cfg: dict) -> list[dict]:
    """The `[route]` overrides to try, in order. The first rung is always {}.

      [route.retry]
      attempts          = 4      # 1 switches the ladder off
      edge_step_mm      = 0.02   # each rung widens [route] edge_clearance_mm
      edge_clearance_mm = [0.40, 0.42, 0.44]   # or name the rungs yourself

    The knob is the board-edge margin because it is the one input that can
    only make the result stricter: every rung is at or above the margin
    board.toml asks for (a smaller value is refused), so no rung routes
    copper the first one would not have been allowed.
    """
    route = cfg.get("route") or {}
    retry = route.get("retry") or {}
    base = float(route.get("edge_clearance_mm") or 0.0)
    explicit = retry.get("edge_clearance_mm")
    if explicit is not None:
        vals = [float(v) for v in explicit]
        low = [v for v in vals if v < base - 1e-9]
        if low:
            fail(f"[route.retry] edge_clearance_mm {low} is under [route] "
                 f"edge_clearance_mm = {base}: a retry may tighten the rule, never relax it")
        rungs = [{"edge_clearance_mm": v} for v in vals if abs(v - base) > 1e-9]
        return [{}] + rungs
    n = int(retry.get("attempts", DEFAULT_RETRY_ATTEMPTS))
    if n <= 1 or not base:
        # No edge margin declared: there is nothing safe to vary, and the
        # router gives the same answer to the same input.
        return [{}]
    step = float(retry.get("edge_step_mm", DEFAULT_RETRY_EDGE_STEP_MM))
    if step <= 0:
        fail("[route.retry] edge_step_mm must be positive")
    return [{}] + [{"edge_clearance_mm": round(base + step * k, 4)} for k in range(1, n)]


def main() -> int:
    ap = pass_parser("route")
    ap.add_argument("--snapshot", default="pre_route.kicad_pcb",
                    help="post-build snapshot to route from (never modified)")
    ap.add_argument("--passes", type=int, default=100,
                    help="freerouting max passes (-mp)")
    ap.add_argument("--timeout", type=float, default=None,
                    help="freerouting wall-clock timeout in seconds "
                         "(default [route] timeout_s, else 300; <=0 disables)")
    ap.add_argument("--drc-runs", type=int, default=None,
                    help="DRC samples; DRC is not deterministic (default "
                         "[drc] runs, else 5; min 1)")
    ap.add_argument("--keep-intermediates", action="store_true",
                    help="keep the .dsn/.ses instead of deleting them")
    ap.add_argument("--report", default=None,
                    help="also write this pass's JSON line to a file, for "
                         "render_review.py / score_route.py")
    args = ap.parse_args()

    board = Path(args.board)
    snapshot = Path(args.snapshot)
    workdir = board.parent if str(board.parent) else Path(".")
    os.environ.pop(OVERRIDE_ENV, None)      # a stale rung from a caller's shell
    cfg = load_config(args.config)
    rules = _rules.load_or_fail(cfg)
    drc_runs = args.drc_runs or int((cfg.get("drc") or {}).get("runs", 5))
    if args.timeout is not None:
        raw_timeout = args.timeout
    else:
        raw_timeout = float((cfg.get("route") or {}).get("timeout_s", 300.0))
    fr_timeout: float | None = None if raw_timeout <= 0 else float(raw_timeout)

    if not snapshot.exists():
        fail(f"{snapshot}: no snapshot to route from — run the build first")
    if snapshot.resolve() == board.resolve():
        fail("--board and --snapshot are the same file; routing would "
             "destroy the snapshot this pass restarts from")

    # ---- preflight: everything that can fail before the slow step -----------
    jar_env = os.environ.get("FREEROUTING_JAR")
    if not jar_env:
        fail("FREEROUTING_JAR is not set (see `make setup` / "
             "scripts/fetch-freerouting.sh)")
    jar = Path(jar_env)
    if not jar.is_file():
        fail(f"{jar}: no freerouting jar there (FREEROUTING_JAR)")

    java = os.environ.get("FREEROUTING_JAVA") or "java"
    have = java_feature(java)
    if have is None:
        fail(f"{java}: not runnable / unreadable version — set FREEROUTING_JAVA")
    need = jar_needs_java(jar)
    if need is not None and have < need:
        fail(f"{jar.name} needs Java {need}; {java} is {have}. Point "
             f"FREEROUTING_JAVA at a newer JRE (leave JAVA_HOME alone — other "
             f"toolchains on this machine may need the older one).")
    log(f"freerouting: {jar.name}  on Java {have}"
        + (f" (needs {need})" if need else ""))

    # Fails now, before the slow step, rather than after a 60 s route.
    drc_sample.kicad_cli()

    def run_once() -> tuple[dict, bool]:
        """One route from the snapshot, through every finisher, to the verdict."""
        dsn = workdir / f"board.{RUN_ID}.dsn"
        ses = workdir / f"board.{RUN_ID}.ses"
        fr_log = workdir / "freerouting.log"

        # ---- 0. restart from the snapshot ---------------------------------------
        # Every re-run starts from the same bytes, so this pass is idempotent even
        # though the router itself is not repeatable.
        shutil.copyfile(snapshot, board)
        seg_before = count_segments(board)
        log(f"=== 0/7  snapshot {snapshot} -> {board}  ({seg_before} segments)")

        stages: dict[str, dict] = {}

        try:
            # ---- 1. export DSN ---------------------------------------------------
            log("=== 1/7  export DSN ==========================================")
            dsn_env = dict(os.environ)
            if "DSN_KO_STYLE" not in dsn_env:
                dsn_env["DSN_KO_STYLE"] = "plain" if jar_major(jar) < 2 else "full"
            stages["export_dsn"], _ = run_pass(
                "export_dsn.py", "--board", str(board), "--config", args.config,
                "--netlist", args.netlist, "--out", str(dsn), env=dsn_env)

            # ---- 2. freerouting --------------------------------------------------
            log("=== 2/7  freerouting (single-threaded, foreground) ============")
            # -mt 1 is not a performance choice, it is a correctness one.
            fr_args = [java, "-jar", str(jar.resolve()), "-de", str(dsn.resolve()),
                       "-do", str(ses.resolve()), "-mp", str(args.passes), "-mt", "1"]
            if jar_major(jar) >= 2:
                # 2.x opens a GUI unless told not to (which hangs a headless run) and
                # uploads anonymous analytics by default, hence -da.
                # --user_data_path keeps freerouting.json/log out of $HOME.
                fr_args += ["--gui.enabled=false", "-da",
                            f"--user_data_path={(workdir / '.freerouting').resolve()}"]
            elif not os.environ.get("DISPLAY"):
                if shutil.which("xvfb-run"):
                    fr_args = ["xvfb-run", "-a"] + fr_args
                else:
                    fail("DISPLAY is unset and xvfb-run is not installed — Freerouting 1.x "
                         "needs xvfb-run in headless mode (install xvfb or use the container)")
            log("+", " ".join(fr_args))
            if fr_timeout is not None:
                log(f"  timeout: {fr_timeout:.0f} s")
            # Run in a temp cwd so Freerouting 1.9.0's log4j writes its own
            # `logs/freerouting.log` there instead of polluting the repo root.
            # Use a dedicated process group so a timeout kills both xvfb-run and
            # the child java process (leaving no orphaned router behind).
            import tempfile
            with tempfile.TemporaryDirectory(prefix="freerouting.") as fr_cwd:
                proc = subprocess.Popen(
                    fr_args,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    cwd=fr_cwd,
                    start_new_session=True,
                )
                try:
                    fr_out, _ = proc.communicate(timeout=fr_timeout)
                except subprocess.TimeoutExpired as exc:
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    try:
                        tail, _ = proc.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        tail, _ = proc.communicate()
                    partial = exc.stdout or ""
                    if isinstance(partial, bytes):
                        partial = partial.decode("utf-8", errors="replace")
                    if isinstance(tail, bytes):
                        tail = tail.decode("utf-8", errors="replace")
                    fr_log.write_text(partial + (tail or ""), encoding="utf-8")
                    fail(
                        f"freerouting timed out after {fr_timeout:.0f} s — see {fr_log} "
                        f"(adjust [route] timeout_s or --timeout; if it hung on a plane "
                        f"keepout, ensure the layer is in [layers] planes)"
                    )
            fr_log.write_text(fr_out or "", encoding="utf-8")
            for line in (fr_out or "").splitlines():
                if FR_INTERESTING.search(line):
                    log("   ", line.rstrip())
            if proc.returncode != 0:
                fail(f"freerouting exited {proc.returncode} — see {fr_log}")
            if not ses.exists() or ses.stat().st_size == 0:
                fail(f"freerouting wrote no session file at {ses} — see {fr_log}")

            # ---- 3. import SES ---------------------------------------------------
            log("=== 3/7  import SES ==========================================")
            stages["import_ses"], _ = run_pass(
                "import_ses.py", "--board", str(board), "--config", args.config,
                "--netlist", args.netlist, "--ses", str(ses), "--out", str(board))

            # ---- VERIFY RATHER THAN TRUST ----------------------------------------
            # A router that lists the nets correctly and emits zero copper reports
            # success. Segment count across the router+import is the independent
            # check that it did anything at all.
            seg_routed = count_segments(board)
            log(f"segments: {seg_before} before -> {seg_routed} after router+import")
            if seg_routed <= seg_before:
                fail(f"SILENT NO-OP: the router reported success and the board gained "
                     f"no copper ({seg_before} segments before, {seg_routed} after). "
                     f"Check {fr_log} for 'nets to route: 0' — an empty top-level net "
                     f"table, or a DSN whose layers are all (type power), produces "
                     f"exactly this.")

            # What the router left undone, counted by pcbnew (zones filled in memory,
            # nothing saved) before post_route_fix / finish_routes complete it.
            unrouted = unrouted_nets(board)
            log(f"unrouted after router: {unrouted['pad_links_missing']} pad link(s) "
                f"in {len(unrouted['nets'])} net(s), ratsnest "
                f"{unrouted['ratsnest_unconnected']}: {list(unrouted['nets'])[:8]}")

            # ---- 4-6. the completion stack ---------------------------------------
            log("=== 4/7  post_route_fix ======================================")
            stages["post_route_fix"], _ = run_pass(
                "post_route_fix.py", "--board", str(board), "--config", args.config,
                "--netlist", args.netlist)

            # What the completion pass is about to be asked to complete, counted by
            # pcbnew, so its own "nets needing completion" can be checked against it.
            unrouted_pre_completion = unrouted_nets(board)
            log(f"unrouted before finish_routes (pcbnew): "
                f"{unrouted_pre_completion['pad_links_missing']} pad link(s) in "
                f"{list(unrouted_pre_completion['nets'])}")

            log("=== 5/7  finish_routes =======================================")
            # Exit 2 means "nets remain unfinished", which is a reported result on a
            # board that spends layers on planes — not a reason to abandon the route.
            # Exit 1 (from _lib.fail) is a real failure and stops the pass.
            fin, rc = run_pass("finish_routes.py", "--board", str(board),
                               "--config", args.config, "--netlist", args.netlist,
                               allow=(0, 2))
            stages["finish_routes"] = fin
            redundant = (set(fin.get("nets_worked") or [])
                         - set(unrouted_pre_completion["nets"])
                         - set(fin.get("stripped_nets") or []))
            if redundant:
                log(f"WARNING finish_routes worked {sorted(redundant)}, which pcbnew counted "
                    f"as connected and it did not strip: those links are redundant copper")
            if rc == 2:
                log(f"finish_routes: {len(fin.get('unfixed', []))} net(s) unfinished: "
                    f"{fin.get('unfixed')}")

            log("=== 6/7  cleanup + fill ======================================")
            stages["cleanup_pass"], _ = run_pass(
                "cleanup_pass.py", "--board", str(board), "--config", args.config,
                "--netlist", args.netlist)
            if (cfg.get("hooks") or {}).get("post_route"):
                log("=== 6b   post_route hooks ====================================")
                stages["post_route_hooks"], _ = run_pass(
                    "run_hooks.py", "--stage", "post_route",
                    "--board", str(board), "--config", args.config,
                    "--netlist", args.netlist)
            # Final authoritative fill: DRC refills stale zones with its own filler,
            # which invents thermal-relief errors that are not on the board.
            drc_sample.fill_zones(board)

            # ---- 7. DRC, sampled and gated ---------------------------------------
            log("=== 7/7  DRC x%d =============================================="
                % max(1, drc_runs))
            drc, drc_ok = drc_sample.sample(board, cfg, drc_runs, fill="none",
                                            netlist=args.netlist)
        finally:
            if not args.keep_intermediates:
                dsn.unlink(missing_ok=True)
                ses.unlink(missing_ok=True)


        # ---- the via-in-pad gate, on the board ------------------------------
        # A finisher or a hook bonding a pad to its plane with a via on the
        # pad centre passes DRC. It is judged here, by the shared policy
        # (_rules), so an attempt that leaves one is not kept.
        import pcbnew
        vip = _rules.vias_in_pads(pcbnew.LoadBoard(str(board)), rules)
        for v in vip[:12]:
            log(f"  FAIL via in pad: {v['ref']}.{v['pad']} [{v['net']}] {v['how']} "
                f"@({v['x']}, {v['y']})")
        if vip:
            log(f"route: {len(vip)} via(s) in solderable pads -- move them beside "
                f"the pad, or name the pad in [route] allow_via_in_pad with a reason")
        report = dict(
            board=str(board),
            snapshot=str(snapshot),
            passes=args.passes,
            timeout_s=fr_timeout,
            jar=jar.name,
            java=have,
            segments_before=seg_before,
            segments_after_router=seg_routed,
            segments_final=count_segments(board),
            unrouted_after_router=unrouted,
            unrouted_before_completion=unrouted_pre_completion,
            unfixed=stages.get("finish_routes", {}).get("unfixed", []),
            drc=drc,
            vias_in_pads=vip,
            rules=rules.as_dict(),
            stages=stages,
        )
        return report, bool(drc_ok and not vip)

    # ---- the retry ladder ----------------------------------------------------
    # On a dense board one autoroute run often ends a net short, and which
    # net depends on tiny input changes. So the same snapshot is routed again
    # with a slightly different input, and the FIRST attempt that passes every
    # gate is kept. A rung only ever tightens the input (a wider edge margin);
    # the gates are the same on every rung, so the verdict is never relaxed.
    ladder = retry_ladder(cfg)
    attempts: list[dict] = []
    report, ok = {}, False
    for i, rung in enumerate(ladder, 1):
        if len(ladder) > 1:
            log(f"=== route attempt {i}/{len(ladder)}: "
                + (", ".join(f"{k} = {v}" for k, v in rung.items()) or "board.toml as written"))
        os.environ[OVERRIDE_ENV] = json.dumps({"route": rung})
        cfg = load_config(args.config)
        rules = _rules.load_or_fail(cfg)
        try:
            report, ok = run_once()
            why = None if ok else "a gate failed"
        except SystemExit as exc:
            # A hang, a silent no-op, a crashed pass: this attempt is lost. A
            # different input may not hit it, so the ladder goes on; the last
            # rung's failure is the pass's failure.
            if i == len(ladder):
                raise
            ok, why = False, f"stopped (exit {exc.code})"
        attempts.append({"attempt": i, "overrides": rung, "passed": ok, "why": why})
        if ok:
            break
        if i < len(ladder):
            log(f"=== route attempt {i} did not pass every gate ({why}); trying the next rung")
    report["attempts"] = attempts
    if len(ladder) > 1:
        log("=== route " + (f"PASSED on attempt {len(attempts)} of {len(ladder)}" if ok
                            else f"FAILED on all {len(ladder)} attempts"))
    drc_ok = ok
    emit("route", **report)
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(json.dumps({"pass": "route", **report}),
                                     encoding="utf-8")
    if not drc_ok:
        log("route: gate FAILED -- see the FAIL lines above. Fix the board "
            "(or, for a real, explained exception, add a [[drc.accept]] entry "
            "with its reason)")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
