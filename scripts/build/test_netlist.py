#!/usr/bin/env python3
"""Tests for the netlist readers.  python3 scripts/build/test_netlist.py

No KiCad needed (Python 3.11+, like every pass). There are two readers: the
build's (_netlist.py) and the gerber checker's own, because the checker also
ships alone. Every file here goes through both, and they have to agree. Also
reads the example's and the template's netlist, so a rule added here cannot
quietly reject them.
"""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import _lib  # noqa: E402
import _netlist  # noqa: E402
import validate_gerbers  # noqa: E402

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


def both(text: str | bytes, aliases: list[dict] = ()) -> tuple[dict | None, dict | None, str]:
    """{(ref, pad): net} as the build and as the gerber checker read it, None
    where it was refused, and what they said."""
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "netlist.csv"
        p.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)
        try:
            mine, said = {k: r.net for k, r in
                          _netlist.by_pad(_netlist.load(p), list(aliases)).items()}, ""
        except _netlist.NetlistError as exc:
            mine, said = None, str(exc)
        pads, faults = validate_gerbers.read_netlist(p, list(aliases))
    return mine, None if faults else pads, f"{said} | {'; '.join(faults)}"


def reader_tests() -> None:
    """The same files through the build's reader and the checker's."""
    skip = {"ref": "J1", "pin": "SH2", "lib_pin": "SH", "skip": True}
    main_ = {"ref": "J1", "pin": "SH1", "lib_pin": "SH"}
    shell = "GND,J1,SH1,SHELL,\n{},J1,SH2,SHELL,\nGND,C1,1,,\n"
    for name, body, aliases, want in (
            ("a plain file", "GND,U1,1,,\nVIN,U1,2,,\n", [], {("U1", "1"): "GND", ("U1", "2"): "VIN"}),
            ("a file with comments, blank lines and spaces", "\n# note\n GND , U1 ,1,,\n,,,,\n", [],
             {("U1", "1"): "GND"}),
            ("a quote inside a quoted note", 'GND,U1,1,,"the ""big"" one"\n', [], {("U1", "1"): "GND"}),
            ("a note over two lines", 'GND,U1,1,,"one\ntwo"\nVIN,U1,2,,\n', [],
             {("U1", "1"): "GND", ("U1", "2"): "VIN"}),
            ("a quote that is not closed", 'GND,U1,1,,"5 V rail\nVIN,U1,2,,\nEN,U1,3,,"up"\n', [], None),
            ("a quote that is never closed", 'GND,U1,1,,"5 V rail\nVIN,U1,2,,\n', [], None),
            ("text after a closed quote", 'GND,U1,1,,"2.2k" pull-up\n', [], None),
            # closed again by the quote of a later note: good CSV, and two pins fewer
            ("a quote that takes in the rows after it",
             'GND,U1,1,,"5 V rail\nVIN,U1,2,,\nEN,U1,3,,up"\nGND,C1,1,,\n', [], None),
            ("a quote that takes in a part with no number",
             'GND,U1,1,,"5 V rail\nVIN,CON,2,,"\nGND,C1,1,,\n', [], None),
            ("a note whose second line has commas in it",
             'GND,U1,1,,"tied low\nsee the datasheet, page 4, table 2, and the errata"\n', [],
             {("U1", "1"): "GND"}),
            ("a pin on two nets", "GND,U1,1,,\nVIN,U1,1,,\n", [], None),
            ("the same row twice", "GND,U1,1,,\nGND,U1,1,,\n", [], None),
            ("a no-connect spelled N/C", "GND,U1,1,,\nN/C,U1,2,,\n", [], None),
            ("a row with no pin", "GND,U1,,,\n", [], None),
            ("a row of two fields", "GND,U1\n", [], None),
            ("a zero-width space in a net name", "GND,U1,1,,\nGND\u200b,U1,2,,\n", [], None),
            ("no rows", "", [], None),
            ("a pin written another way than the library does", "GND,U1,A1,,\n",
             [{"ref": "U1", "pin": "A1", "lib_pin": "1"}], {("U1", "1"): "GND"}),
            ("two rows for one pad, the second skipped", shell.format("GND"), [main_, skip],
             {("J1", "SH"): "GND", ("C1", "1"): "GND"}),
            ("a skipped row on another net than its pad", shell.format("CHASSIS"), [main_, skip], None),
            ("two rows for one pad, neither skipped", shell.format("GND"),
             [main_, {**skip, "skip": False}], None),
            ("a skipped row with no other row for its pad", "GND,J1,SH2,,\n", [skip], None),
            ("a skipped row that names no pad", shell.format("GND"),
             [main_, {"ref": "J1", "pin": "SH2", "skip": True}], None),
            ("an alias for a pin the file does not have", "GND,U1,1,,\n", [main_], None),
            ("an alias given twice", shell.format("GND"), [main_, main_, skip], None)):
        mine, theirs, said = both(HEADER + body, aliases)
        check(f"{name} is {'refused' if want is None else 'read'}, by both readers",
              mine == want and theirs == want, f"build {mine}, checker {theirs}: {said}")
    mine, theirs, said = both("GND,U1,1,,\nVIN,U1,2,,\n")
    check("a file with no header is refused, by both readers", mine is None and theirs is None, said)

    # What only the build has to refuse: names KiCad would change or keep apart.
    for name, body, want in (
            ("nets that differ only in case", "Vbus,U1,1,,\nVBUS,U1,2,,\n", "upper and lower case"),
            ("parts that differ only in case", "GND,u1,1,,\nGND,U1,2,,\n", "upper and lower case"),
            ("a net with a slash", "DATA/CLK,U1,1,,\n", "'/'"),
            ("a net the router would stop at", "A|B,U1,1,,\n", "holds a '|'"),
            ("a net it would give back changed", '"5""V",U1,1,,\n', "holds a '\"'"),
            ("a letter it does not know", "R\u03a9,U1,1,,\n", "router cannot read"),
            ("a net KiCad reads as a number", "5,U1,1,,\n", "Put a letter in it")):
        mine, _theirs, said = both(HEADER + body)
        check(f"refused by the build: {name}", mine is None and want in said, said)
    _m, _t, said = both(HEADER + "GND,U1,1,,\nN/C,U1,2,,\nVIN,U1,1,,\n")
    check("every fault is named at once, with its line", ":3:" in said and ":4:" in said, said)
    mine, _theirs, said = both(HEADER + "3V3,U1,1,,\n+5V,U1,2,,\nD-,U1,3,,\n\u00b5A,U1,4,,\nV#~{RST},U1,5,,\n")
    check("names with the signs people use are read", mine is not None and len(mine) == 5, said)

    # KiCad writes a net's name without quotes where it can. Tried on a board: a file with one of
    # these in it cannot be read back, and those come back as they were.
    numbers = ("5", "+5", "-3", "1.2", ".5", "5.", "1e3", "1.2E-3")
    names = ("1_1", "10_3", "0x10", "0xSEL", "1e", "1e3V", "5V", "1.2.3", "NaN", "INF")
    for many, asked in ((numbers, "every way of writing a number is refused as a net's name"),
                        (names, "... and a name that only starts like one is read")):
        mine, _theirs, said = both(HEADER + "".join(f"{net},U1,{pin},,\n" for pin, net in enumerate(many, 1)))
        got = [net for net in many if f"net '{net}' on" in said] if mine is None else []
        check(asked, got == (list(numbers) if many is numbers else []) and (mine is None) == (many is numbers), said)

    # A note over two lines may list parts, or be a sentence with commas in it.
    for line, row in (("GND,C5,2", True), ("GND, C5, 2", True), (" SDA , U3 ,A4,,", True), ("VIN,CON,2,,", True),
                      ("NC,U1,12", True), ("5 V rail,U1,3", True), ("R4,R5,R6", False), ("R4, R5, R6", False),
                      ("resistors R4, R5, R6", False), ("Fit C5, R6, 4k7", False), ("GND, A1, A1", False),
                      ("R4, C5, D6", False), ("R4 ,C5 , D6, D7", False), ("GND, C5, D6", True), ("R4,C5,D6", True),
                      ("see the datasheet, page 4, table 2", False), ("one, U2, then test", False)):
        mine, theirs, said = both(HEADER + f'VCC,U1,1,,"as drawn\n{line}"\nVCC,U1,2,,\n')
        check(f"a note with {line!r} in it is {'refused, a row swallowed' if row else 'a note'}, by both readers",
              (mine is None, theirs is None) == (row, row), said)

    for name, header, want in (
            ("a column a letter off is refused", "Net,RefDes,Pin,PinName,Direkt", "Did you mean Direct?"),
            ("... and one that is there twice", "Net,RefDes,Pin,Pin Name,PinName", "PinName is there twice"),
            ("... but a second column like one that is there is the board's own", "Net,RefDes,Pin,PinName,PinName2", ""),
            ("... and so is one like the notes, that no pass reads", "Net,RefDes,Pin,PinName,Note 2", "")):
        mine, _theirs, said = both(header + "\nGND,U1,1,VSS,yes\n")
        check(name, (mine is None and want in said) if want else mine is not None, said)
    rows = _netlist.parse("net,refdes,pin,Pin_Name,notes,Supplier\nGND,U1,1,VSS,x,Acme\n")
    check("other spellings of a column are the column, and the board may have its own",
          (rows[0].name, rows[0].cols["Note"], _netlist.spare_columns(rows)) == ("VSS", "x", ["Supplier"]), str(rows))

    body = HEADER + "GND,U1,1,,10 \u00b5F\nVIN,U1,2,,\n"
    for name, data, want in (("UTF-16", body.encode("utf-16"), "UTF-16"),
                             ("a spreadsheet's own encoding", body.encode("cp1252"), ":2: the file is not UTF-8")):
        mine, theirs, said = both(data)
        check(f"a file in {name} is refused, by both readers",
              mine is None and theirs is None and want in said and "netlist.csv is not UTF-8" in said, said)
    with tempfile.TemporaryDirectory() as td:
        toml = Path(td) / "board.toml"
        said = {}
        for name, data in (("marked", '[board]\nname = "b"\n'.encode("utf-8-sig")),
                           ("utf-16", '[board]\nname = "b"\n'.encode("utf-16"))):
            toml.write_bytes(data)
            err = io.StringIO()
            try:
                with contextlib.redirect_stderr(err):
                    said[name] = _lib.load_config(toml)
                    said[name + ", checker"] = 0
            except SystemExit:
                said[name] = err.getvalue()
            (Path(td) / "fab").mkdir(exist_ok=True)
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                said[name + ", checker"] = validate_gerbers.main([str(Path(td) / "fab"), "--config", str(toml)])
        check("board.toml may start with a byte-order mark", said["marked"] == {"board": {"name": "b"}}, str(said))
        check("... and one in UTF-16 is refused by name", "UTF-16" in str(said["utf-16"])
              and said["utf-16, checker"] == 2 and "not UTF-8" in err.getvalue(), str(said))

    rows = _netlist.parse(HEADER + 'GND,U1,1,VSS,"a\nb"\nVIN,U1,2,VDD,\n')
    check("a row knows its line, past a note of two lines, and its pin's name",
          [(r.line, r.name) for r in rows] == [(2, "VSS"), (4, "VDD")], str(rows))


def main() -> int:
    reader_tests()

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
                continue
        cfg = _lib.load_config(next(p for p in (repo / rel).parent.glob("board*.toml")))
        mine, theirs, said = both((repo / rel).read_text(encoding="utf-8"), cfg.get("pin_alias") or [])
        check(f"{rel}: both readers give the same pads", bool(mine) and mine == theirs, said[:300])

    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
