#!/usr/bin/env python3
"""Tests for _lib.read_netlist.  python3 scripts/build/test_netlist.py

No KiCad needed (Python 3.11+, like every pass). Also reads the example's
and the template's netlist, so a rule added here cannot quietly reject them.
"""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _lib  # noqa: E402

failures: list[str] = []
HEADER = "Net,RefDes,Pin,PinName,Note\n"


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def read(text: str):
    """(rows, None) or (None, the failure message)."""
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "netlist.csv"
        p.write_text(text, encoding="utf-8")
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                return _lib.read_netlist(p), None
        except SystemExit:
            return None, err.getvalue()


def main() -> int:
    rows, err = read(HEADER + "GND,U1,1,GND,\nVIN,U1,2,VIN,\"a note, with a comma\"\nNC,U1,3,NC,why\n")
    check("plain netlist reads", rows == [("GND", "U1", "1"), ("VIN", "U1", "2"), ("NC", "U1", "3")], str(err))

    rows, err = read(HEADER + "GND,U1,1,,\nVIN,U1,1,,\n")
    check("one pin on two nets is rejected", rows is None and "more than one row" in err, str(rows))
    rows, err = read(HEADER + "GND,U1,1,,\nGND,U1,1,,\n")
    check("the same row twice is rejected", rows is None and "twice" in err, str(rows))

    for bad in ("nc", "N/C", "Nc", "DNC", "no_connect"):
        rows, err = read(HEADER + f"{bad},U2,7,,\n{bad},U5,3,,\n")
        check(f"no-connect spelled {bad!r} is rejected", rows is None and "NC exactly" in err, str(rows))

    rows, err = read(HEADER + "Net,U1,1,,\nNet,R1,2,,\n")
    check("a net named Net is kept, not taken for a header",
          rows == [("Net", "U1", "1"), ("Net", "R1", "2")], str(err))
    rows, err = read(HEADER + '"GND",R1,1,,\nGND,R2,1,,\n')
    check("a quoted net name is the same net", rows is not None and {r[0] for r in rows} == {"GND"}, str(rows))
    rows, err = read(HEADER + ",U1,1,,\n")
    check("an empty net is rejected", rows is None)
    rows, err = read("# only a comment\n" + HEADER)
    check("no rows is rejected", rows is None)

    rows, err = read("\ufeff" + HEADER + 'GND,U1,1,GND,"line 1\nline 2"\nVIN,U1,2,VIN,ok\n')
    check("UTF-8 BOM and multiline quoted note read cleanly",
          rows == [("GND", "U1", "1"), ("VIN", "U1", "2")], str(err))

    # assert_net_table: KiCad 9/10 valid vs stripped top-level table.
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "b.kicad_pcb"

        def ok_net_table(body: str) -> bool:
            p.write_text(body, encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()):
                try:
                    _lib.assert_net_table(p)
                    return True
                except SystemExit:
                    return False

        check("assert_net_table accepts KiCad 9/10 top-level nets",
              ok_net_table('(kicad_pcb\n\t(net 0 "")\n\t(net 1 "GND")\n)\n'))
        check("assert_net_table rejects stripped table even with pad-level nets",
              not ok_net_table('(kicad_pcb\n\t(footprint "R"\n\t\t(pad "1" smd rect (net 1 "GND"))\n\t)\n)\n'))
        check("assert_net_table rejects only (net 0 \"\")",
              not ok_net_table('(kicad_pcb\n\t(net 0 "")\n\t(net 0 "")\n)\n'))
        check("assert_net_table rejects unconnected-only nets",
              not ok_net_table('(kicad_pcb\n\t(net 0 "")\n\t(net 1 "unconnected-(U1-Pad1)")\n)\n'))

        # write_text_atomic leaves no sibling temp files behind.
        out = Path(td) / "atomic.txt"
        _lib.write_text_atomic(out, "hello\n")
        _lib.write_text_atomic(out, "world\n")
        leftovers = [f.name for f in Path(td).iterdir() if f.name.startswith(".atomic.txt.")]
        check("write_text_atomic replaces cleanly with no leftover temps",
              out.read_text(encoding="utf-8") == "world\n" and not leftovers, str(leftovers))

    repo = HERE.parent.parent
    for rel in ("examples/unoq-power-shield/netlist.csv", "templates/netlist.csv"):
        with contextlib.redirect_stderr(io.StringIO()) as e:
            try:
                n = len(_lib.read_netlist(repo / rel))
                check(f"{rel} reads ({n} rows)", n > 0)
            except SystemExit:
                check(f"{rel} reads", False, e.getvalue())

    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
