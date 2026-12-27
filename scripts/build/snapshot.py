#!/usr/bin/env python3
"""snapshot — the first and the last step of `make build`.

  --stage begin   removes the last snapshot and writes down what this build
                  reads. If the build then stops halfway, `make route` finds no
                  board to route and `make check` says why, where they used to
                  take the board of the build before.
  --stage end     copies the finished board to the snapshot `make route`
                  starts from, and closes the record. Fails when board.toml or
                  netlist.csv was edited while the build ran.

See _inputs.py for the record and who reads it.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _inputs  # noqa: E402
import _lib  # noqa: E402

NAME = "snapshot"


def main() -> int:
    ap = _lib.pass_parser(NAME)
    ap.add_argument("--snapshot", required=True, help="the board `make route` starts from")
    ap.add_argument("--stage", required=True, choices=("begin", "end"))
    args = ap.parse_args()
    cfg = _lib.load_config(args.config)
    cfg_dir = Path(args.config).resolve().parent
    rows = _lib.netlist_rows(args.netlist)
    snap, board = Path(args.snapshot), Path(args.board)
    if snap.resolve() == board.resolve():
        _lib.fail("--board and --snapshot are the same file")

    if args.stage == "begin":
        _inputs.begun(snap, cfg, cfg_dir, rows)
    else:
        if not board.exists():
            _lib.fail(f"{board}: no board to keep")
        _lib.assert_net_table(board)
        tmp = snap.with_name(f".{snap.name}.partial")
        shutil.copyfile(board, tmp)
        os.replace(tmp, snap)
        changed = _inputs.finished(snap, cfg, cfg_dir, rows)
        if changed:
            snap.unlink()
            _lib.fail("board.toml or netlist.csv was edited while the build ran, so the board is "
                      "half one and half the other. Run `make build` again:\n  "
                      + "\n  ".join(changed[:12]))
        print(f"  snapshot: {snap}", file=sys.stderr)
    _lib.emit(NAME, stage=args.stage, snapshot=str(snap),
              record=str(_inputs.record_path(snap)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
