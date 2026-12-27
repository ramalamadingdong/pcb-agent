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
import io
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


# Column names as the passes use them, whatever case the header is written in.
_COLUMNS = {"net": "Net", "refdes": "RefDes", "pin": "Pin", "pinname": "PinName",
            "direct": "Direct", "note": "Note"}

# Spellings of "no connect" that are NOT the one the pipeline understands.
# Every pass treats exactly `NC` as "leave this pin floating"; anything else
# is a net name, so `nc,U2,7` and `nc,U5,3` would be wired TOGETHER.
_NC_LOOKALIKES = {"NC", "N/C", "N.C.", "N.C", "DNC", "NOCONNECT", "NO_CONNECT",
                  "NO-CONNECT", "NO CONNECT"}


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
        yield start, fields
        start = reader.line_num + 1


def _hidden(s: str) -> str | None:
    """A character a person cannot see in the file, or None."""
    return next((c for c in s if not c.isprintable()), None)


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
            header = header or [_COLUMNS.get(x.lower(), x) for x in f]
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
        if net != "NC" and net.upper() in _NC_LOOKALIKES:
            errors.append(f"{at}: net {net!r} on {ref}.{pin}: a no-connect is spelled NC exactly. "
                          f"As written this is a real net that ties every {net!r} pin together")
        elif "/" in net:
            errors.append(f"{at}: net {net!r} on {ref}.{pin} holds a '/', which KiCad keeps for "
                          f"sheet paths and stores as {{slash}}: the name no longer matches in "
                          f"any rule. Write it with _")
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
    """The rows of a file. A leading byte-order mark is not part of a name."""
    p = Path(path)
    if not p.exists():
        raise NetlistError(f"{p}: netlist not found")
    return parse(p.read_text(encoding="utf-8-sig"), str(p))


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
