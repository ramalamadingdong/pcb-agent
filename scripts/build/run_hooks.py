#!/usr/bin/env python3
"""run_hooks — run board-specific [hooks] entries from board.toml.

First-class extension points in the standard `make build route check` pipeline
so boards with custom RF pre-routes or post-route fixups do not need a custom
wrapper script around the Makefile.

Supported stages (configured under `[hooks]` in board.toml):
  * `pre_snapshot`: runs in `make build` after silk_finish and before the final
    zone refill + pre_route.kicad_pcb snapshot (e.g. custom RF pre-routing).
  * `post_route`: runs in `route.py` after cleanup_pass and before the final
    authoritative zone fill + sampled DRC.

Each stage accepts a single string or a list of strings:
  * A bare `.py` path (no spaces, relative to board.toml's directory) is run
    with the current Python interpreter and standard pass flags:
      `<python> <script> --board <board> --config <config> --netlist <netlist>`
  * Any other string is run as a shell command with cwd = board.toml's
    directory, after substituting `{board}`, `{config}`, `{netlist}`,
    `{board_dir}`, and `{python}`, quoted where they need it: a folder may have
    a space in its name. The same paths are also exported as `PCB_BOARD`,
    `PCB_CONFIG`, `PCB_NETLIST`, `PCB_BOARD_DIR`, and `PCB_STAGE`.

Hook stdout is redirected to stderr so this pass's single JSON line on stdout
stays intact (CONTRACT.md). After every hook, the board's net table is asserted.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _inputs  # noqa: E402
from _lib import assert_net_table, emit, fail, load_config, pass_parser  # noqa: E402

PASS = "run_hooks"
STAGES = ("pre_snapshot", "post_route")


def log(*a) -> None:
    print(*a, file=sys.stderr)


def parse_hook_list(cfg: dict, stage: str) -> list[str]:
    hooks = cfg.get("hooks") or {}
    if not isinstance(hooks, dict):
        fail("[hooks] in board.toml must be a table")
    raw = hooks.get(stage)
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw.strip()] if raw.strip() else []
    if isinstance(raw, list):
        out: list[str] = []
        for i, item in enumerate(raw):
            if not isinstance(item, str):
                fail(f"[hooks] {stage}[{i}] must be a string, got {type(item).__name__}")
            s = item.strip()
            if s:
                out.append(s)
        return out
    fail(f"[hooks] {stage} must be a string or list of strings")


def expand_placeholders(cmd: str, subs: dict[str, str]) -> str:
    """The command with {board} and the like filled in, each quoted as the
    shell needs it at that spot. Braces of the shell's own, ${VAR}, stay."""
    out: list[str] = []
    quote, i = "", 0
    while i < len(cmd):
        c = cmd[i]
        m = re.match(r"\{(\w+)\}", cmd[i:])
        if m and m[1] in subs and not cmd[:i].endswith("$"):
            path = subs[m[1]]
            out.append(shlex.quote(path) if not quote
                       else re.sub(r'([\\"$`])', r"\\\1", path) if quote == '"'
                       else path.replace("'", "'\\''"))
            i += m.end()
            continue
        if c == "\\" and quote != "'":          # the next sign stands for itself
            out.append(cmd[i:i + 2])
            i += 2
            continue
        if c in ("'", '"') and quote in ("", c):
            quote = "" if quote else c
        out.append(c)
        i += 1
    return "".join(out)


def main() -> int:
    ap = pass_parser(PASS)
    ap.add_argument("--stage", required=True, choices=STAGES,
                    help="hook stage to run (pre_snapshot or post_route)")
    ap.add_argument("--snapshot", help="the board the build is kept as: the record beside it gets the files that "
                                       "the pre_snapshot hooks are made of, as the hooks leave them (_inputs.py)")
    args = ap.parse_args()

    cfg_path = Path(args.config).resolve()
    cfg_dir = cfg_path.parent
    board_path = Path(args.board).resolve()
    netlist_path = Path(args.netlist).resolve()
    cfg = load_config(cfg_path)

    entries = parse_hook_list(cfg, args.stage)
    if not entries:
        emit(PASS, stage=args.stage, board=str(args.board), hooks_run=[])
        return 0

    if not board_path.exists():
        fail(f"{board_path}: board not found before running [hooks] {args.stage}")

    env = dict(os.environ)
    env["PCB_BOARD"] = str(board_path)
    env["PCB_CONFIG"] = str(cfg_path)
    env["PCB_NETLIST"] = str(netlist_path)
    env["PCB_BOARD_DIR"] = str(cfg_dir)
    env["PCB_STAGE"] = args.stage

    subs = {
        "board": str(board_path),
        "config": str(cfg_path),
        "netlist": str(netlist_path),
        "board_dir": str(cfg_dir),
        "python": sys.executable,
    }

    on = _inputs.Files.of(args) if args.snapshot else None
    was = _inputs.hook_files(cfg, on) if on else {}
    since = time.time_ns() - 20_000_000         # a file's time may lag the clock by a tick
    hooks_run: list[str] = []
    for entry in entries:
        is_bare_py = not any(ch.isspace() for ch in entry) and entry.endswith(".py")
        if is_bare_py:
            script = Path(entry.replace("{board_dir}", str(cfg_dir)))
            if not script.is_absolute():
                script = (cfg_dir / script).resolve()
            if not script.is_file():
                fail(f"[hooks] {args.stage}: script not found: {script}")
            cmd = [
                sys.executable,
                str(script),
                "--board", str(board_path),
                "--config", str(cfg_path),
                "--netlist", str(netlist_path),
            ]
            log(f"  hook [{args.stage}]: " + " ".join(cmd))
            proc = subprocess.run(cmd, cwd=cfg_dir, env=env, stdout=sys.stderr)
        else:
            cmd_str = expand_placeholders(entry, subs)
            log(f"  hook [{args.stage}]: {cmd_str}")
            proc = subprocess.run(cmd_str, shell=True, cwd=cfg_dir, env=env, stdout=sys.stderr)
        if proc.returncode != 0:
            fail(f"[hooks] {args.stage} hook failed (exit {proc.returncode}): {entry}")
        assert_net_table(board_path)
        hooks_run.append(entry)

    held = _inputs.hooks_ran(cfg, on, was, since) if on else {}
    if on and args.stage == "pre_snapshot":
        log(f"  a change to one of these asks for a new build: {_inputs.few(list(held)) or 'none'}. A table, or a "
            f"script in another folder, counts when [hooks] files lists it")
        for said in _inputs.unseen(cfg, on):
            log(f"  note: {said}")
    written = [n for n in held if was.get(n, held[n]) != held[n]]
    if written:
        log(f"  note: {_inputs.few(written)}: written while the hooks ran. If that was you and not a hook, "
            f"run `make build` again")
    emit(PASS, stage=args.stage, board=str(args.board), hooks_run=hooks_run, held=list(held))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
