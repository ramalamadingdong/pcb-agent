"""netlist.csv, parsed once and strictly. The one parser.

netlist.csv is the source of truth, so what it says is checked here and not
differently in each pass. `_lib.netlist_rows` is the entry for a pass (it
reports a fault the way a pass does), `_lib.netlist_pads` the same rows by pad
number.

Pure Python, and it raises instead of exiting. validate_gerbers.py has a
reader of its own, because it also ships alone; test_netlist.py holds the two
to one answer.
"""

from __future__ import annotations

import csv
import difflib
import io
import re
from dataclasses import dataclass, field
from pathlib import Path


class NetlistError(ValueError):
    """netlist.csv says something no board can be built from."""


@dataclass(frozen=True)
class Row:
    net: str
    ref: str
    pin: str
    name: str = ""                  # the PinName column
    line: int = 0
    cols: dict = field(default_factory=dict, hash=False, compare=False)


# Column names as the passes use them. `pin_name` and `Pin Name` are PinName.
_COLUMNS = {"net": "Net", "refdes": "RefDes", "pin": "Pin", "pinname": "PinName",
            "direct": "Direct", "note": "Note", "notes": "Note"}

# What a name cannot hold on its way through the router (measured, Freerouting
# 1.9.0): at a | or a ` or a letter outside Latin-1 it stops for good without a
# word, and a " it leaves out, so the tracks come back on a net nobody has.
_UNROUTABLE = re.compile(r'["`|]|[^\x00-\xff]')

# What KiCad's file reader takes for a number where no quotes stand round it.
_NUMBER = re.compile(r"[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?", re.ASCII)

# Spellings of "no connect" that are NOT the one the pipeline understands.
# Every pass treats exactly `NC` as "leave this pin floating"; anything else
# is a net name, so `nc,U2,7` and `nc,U5,3` would be wired TOGETHER.
_NC_LOOKALIKES = {"NC", "N/C", "N.C.", "N.C", "DNC", "NOCONNECT", "NO_CONNECT",
                  "NO-CONNECT", "NO CONNECT"}


def decode(data: bytes, name: str) -> str:
    """The text of a file a person saved, a byte-order mark left out. Raises
    NetlistError for another encoding than UTF-8, with where it shows: `10 µF`
    out of a spreadsheet program that saves its own."""
    how = "Save it as UTF-8 (a spreadsheet calls that `CSV UTF-8`)"
    if b"\0" in data or data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        raise NetlistError(f"{name} is not UTF-8 text, it looks like UTF-16. {how}")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        line = data.count(b"\n", 0, exc.start) + 1
        raise NetlistError(f"{name}:{line}: the file is not UTF-8 text (byte 0x{data[exc.start]:02X} "
                           f"in this line). {how}") from None


def _reads_as_row(line: str) -> bool:
    """Is this line of a quoted note a row of the file: a net, a part, a pin?

    `GND,C5,2` is one. A list of parts is not (`R4, R5, R6`), nor is a sentence
    with commas in it: with a space after a comma, each of the three has to be
    one word, the part has to have a number, and three names of parts
    (`R4, C5, D6`) are a list.
    """
    f = line.split(",")
    net, ref, pin = (x.strip() for x in f[:3]) if len(f) > 2 else ("", "", "")
    if not (net and pin and re.fullmatch(r"[A-Za-z_][\w.]*", ref)):
        return False
    letters = re.match(r"[A-Za-z_]+", ref)[0]
    listed = [re.match(letters + r"\d", w) is not None for w in (net.split()[-1], ref, pin)]
    if not (f[1][0].isspace() or f[2][0].isspace()):
        return not all(listed)
    return listed[1] and not listed[2] and not re.search(r"\s", net + pin) \
        and not all(re.fullmatch(r"[A-Za-z]{1,3}\d+", w) for w in (net, ref, pin))


def _records(text: str, name: str):
    """(first line, fields) per CSV record. Strict: a quote that is opened and
    not closed reads on to the next quote in the file, and the parts on the
    lines in between are gone from the board without a word."""
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    start = 1
    while True:
        try:
            fields = next(reader)
        except StopIteration:
            return
        except csv.Error as exc:
            raise NetlistError(
                f"{name}:{start}: a quote in this row is not closed, or text follows a closed "
                f"one ({exc}). Quote a whole field, and write a quote inside it twice") from None
        inside = next((ln for f in fields for ln in f.split("\n")[1:] if _reads_as_row(ln)), None)
        if inside is not None:
            raise NetlistError(
                f"{name}:{start}: a quote opened in this row closes on line {reader.line_num}, and "
                f"what it took in reads as a row of its own: {inside.strip()!r}. Close the quote, or "
                f"write the note on one line")
        yield start, fields
        start = reader.line_num + 1


def _hidden(s: str) -> str | None:
    """A character a person cannot see in the file, or None."""
    return next((c for c in s if not c.isprintable()), None)


def _header(fields: list[str], at: str) -> list[str]:
    """The columns under the names the passes know. One that is a letter off
    such a name is refused: `Direkt` left a capacitor in a corner of the board
    instead of on the pin it serves. It is the board's own column when the one
    it looks like is there too, and so is every other."""
    bare = [re.sub(r"[\s_-]", "", f).casefold() for f in fields]
    out = [_COLUMNS.get(b) for b in bare]
    for i, name in enumerate(out):
        if name in out[:i] and name is not None:
            raise NetlistError(f"{at}: the column {name} is there twice")
        near = difflib.get_close_matches(bare[i], _COLUMNS, 1, 0.82) if name is None and bare[i] else []
        if near and _COLUMNS[near[0]] not in (*out, "Note"):        # no pass reads a note
            raise NetlistError(f"{at}: there is no column {fields[i]!r}, and nothing would read it. Did you "
                               f"mean {_COLUMNS[near[0]]}?")
    return [name or f for name, f in zip(out, fields)]


def spare_columns(rows: list[Row]) -> list[str]:
    """Columns that no pass reads: the board's own, or a name nobody knows."""
    return [c for c in (rows[0].cols if rows else {}) if c and c not in _COLUMNS.values()]


def parse(text: str, name: str = "netlist.csv") -> list[Row]:
    """Every row, in file order. Raises NetlistError with all faults at once."""
    rows: list[Row] = []
    header: list[str] | None = None
    errors: list[str] = []
    seen: dict[tuple[str, str], Row] = {}
    for line, raw in _records(text, name):
        if not any(c.strip() for c in raw) or raw[0].lstrip().startswith("#"):
            continue
        f = [x.strip() for x in raw]
        if [x.lower() for x in f[:3]] == ["net", "refdes", "pin"]:
            header = header or _header(f, f"{name}:{line}")
            continue
        if header is None:
            raise NetlistError(f"{name}:{line}: the first line must be the header, "
                               f"Net,RefDes,Pin,PinName,Note")
        if len(f) < 3 or not (f[0] and f[1] and f[2]):
            raise NetlistError(f"{name}:{line}: a row needs at least Net,RefDes,Pin, and this is "
                               f"{','.join(raw)!r}")
        net, ref, pin = f[:3]
        at = f"{name}:{line}"
        odd = next((c for c in map(_hidden, (net, ref, pin)) if c), None)
        if odd:
            errors.append(f"{at}: {ref}.{pin} on {net!r} holds an invisible character "
                          f"(U+{ord(odd):04X}): it is not the name it looks like")
        sign = _UNROUTABLE.search(net + ref + pin)
        if sign and not odd:
            errors.append(f"{at}: {ref}.{pin} on {net!r} holds a {sign[0]!r}. The router cannot read "
                          f"that in a name: it stops there, or gives the net back under another one")
        if net != "NC" and net.upper() in _NC_LOOKALIKES:
            errors.append(f"{at}: net {net!r} on {ref}.{pin}: a no-connect is spelled NC exactly. "
                          f"As written this is a real net that ties every {net!r} pin together")
        elif "/" in net:
            errors.append(f"{at}: net {net!r} on {ref}.{pin} holds a '/', which KiCad keeps for "
                          f"sheet paths and stores as {{slash}}: the name no longer matches in "
                          f"any rule. Write it with _")
        elif _NUMBER.fullmatch(net):
            errors.append(f"{at}: net {net!r} on {ref}.{pin} is a number, and KiCad reads it as one "
                          f"and not as a name. Put a letter in it: NET_5, 3V3")
        first = seen.get((ref, pin))
        if first is not None:
            what = ("the same row twice" if first.net == net
                    else f"on {first.net!r} (line {first.line}) and {net!r}")
            errors.append(f"{at}: {ref}.{pin} has more than one row: {what}. One row per pin")
        row = Row(net, ref, pin, line=line,
                  cols={h: (f[i] if i < len(f) else "") for i, h in enumerate(header)})
        row = Row(net, ref, pin, row.cols.get("PinName", ""), line, row.cols)
        seen.setdefault((ref, pin), row)
        rows.append(row)

    # Two names that differ only in case are two nets (or two parts) to KiCad
    # and one to the person who typed them.
    for what, get in (("nets", lambda r: r.net), ("parts", lambda r: r.ref)):
        by_fold: dict[str, dict[str, int]] = {}
        for r in rows:
            by_fold.setdefault(get(r).casefold(), {}).setdefault(get(r), r.line)
        for names in by_fold.values():
            if len(names) > 1:
                errors.append(f"{name}: " + " and ".join(f"{n!r} (line {ln})" for n, ln in
                                                         names.items())
                              + f" differ only in upper and lower case, so they are different "
                                f"{what}. Use one spelling")
    if errors:
        raise NetlistError("\n".join(errors[:20])
                           + (f"\n... and {len(errors) - 20} more" if len(errors) > 20 else ""))
    if not rows:
        raise NetlistError(f"{name}: no netlist rows")
    return rows


def load(path: str | Path) -> list[Row]:
    """The rows of a file."""
    p = Path(path)
    if not p.exists():
        raise NetlistError(f"{p}: netlist not found")
    return parse(decode(p.read_bytes(), str(p)), str(p))


def by_pad(rows: list[Row], aliases: list[dict]) -> dict[tuple[str, str], Row]:
    """{(ref, pad number): its row}, with board.toml's [[pin_alias]] applied.

    A row may write a pin in a way the library does not (`lib_pin` is the
    library's number), and several rows may name one pad: a connector shell
    that is two tabs in the datasheet and one pin in the symbol. All but one
    of those carry `skip`. A skipped row used to be dropped unread, so moving
    the second tab from GND to CHASSIS changed nothing and said nothing: it
    has to agree with the row that carries the pad.
    """
    known = {(r.ref, r.pin): r for r in rows}
    errors: list[str] = []
    to: dict[tuple[str, str], tuple[str, bool]] = {}
    for e in aliases:
        ref, pin = str(e.get("ref") or "").strip(), str(e.get("pin") or "").strip()
        lib, skip = str(e.get("lib_pin") or "").strip(), bool(e.get("skip"))
        at = f"[[pin_alias]] {ref}.{pin}"
        if (ref, pin) not in known:
            errors.append(f"{at}: netlist.csv has no such row")
        elif (ref, pin) in to:
            errors.append(f"{at} is there twice")
        elif not lib:
            errors.append(f"{at}: lib_pin is missing, the pad number in the library"
                          + (" that the other row carries" if skip else ""))
        else:
            to[ref, pin] = lib, skip
    out: dict[tuple[str, str], Row] = {}
    for r in rows:
        pad, skip = to.get((r.ref, r.pin), (r.pin, False))
        if skip:
            continue
        first = out.setdefault((r.ref, pad), r)
        if first is not r:
            errors.append(f"{r.ref}: the rows for pin {first.pin} and pin {r.pin} are both pad "
                          f"{pad}. One of them needs skip = true in [[pin_alias]]")
    for (ref, pin), (pad, skip) in to.items():
        r, main = known[ref, pin], out.get((ref, pad))
        if skip and main is None:
            errors.append(f"[[pin_alias]] {ref}.{pin} skips its row, and no other row carries "
                          f"pad {pad}")
        elif skip and main.net != r.net:
            errors.append(f"{ref}.{pin} is on {r.net} (line {r.line}), but [[pin_alias]] makes it "
                          f"the same pad as {ref}.{main.pin}, which is on {main.net} (line "
                          f"{main.line}). One pad has one net")
    if errors:
        raise NetlistError("\n".join(errors))
    return out
