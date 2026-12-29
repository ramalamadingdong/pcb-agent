"""Placement corrections for the assembly files: one definition, two readers.

The fab places ITS OWN library footprint at the position and rotation the
CPL gives. Its footprints are not all drawn the way round KiCad's are (JLC
draws SO/QFN/DFN parts with pin 1 bottom-left, SOT-23 bottom-right; KiCad
draws them top-left), nor always about the same origin (USB-C, U.FL). So a
CPL straight out of KiCad can be wrong for a part while every gerber gate
passes: electrically perfect, assembled with the charger turned 90 degrees.

export_fab.py applies the corrections below when it writes the CPL;
assembly_check.py measures what each part needs from the fab's own library
and fails when the CPL does not say that. Both read them through here.

board.toml:

  [fab.jlc]
  rot180 = ["Q1"]                        # shorthand: rotation = 180
  corrections_file = "jlc_offsets.json"  # measured: `make assembly WRITE=1`
                                         # {"U4": {"rot": 270, "dx": 0, "dy": 0}}

  [[fab.jlc.correction]]                 # by hand, any angle, with an offset
  ref      = "J3"
  rotation = 270
  dx       = -0.762                      # mm, footprint frame, Y up
  dy       = 0.0
  reason   = "library origin is between the pads"

  [[fab.jlc.proven]]                     # evidence from a built board
  ref      = "J1"
  lcsc     = "C1234"                     # the part number on that order
  pads     = "9b1c22"                    # the footprint on that board, and which pin was at
                                         # which of its pads: the check says the code
  rotation = 0                           # the placement that was built
  reason   = "order <number>: uploaded unshifted, not revised, assembled right"

A `proven` entry outranks everything else for the placement of its part, the
library check included: the check still measures the part and still prints
what the library says, as `proven:`, but it does not fail and nothing
overrides the placement. An entry needs a reason, the part number and the pads
that were built. One whose part is no longer in the BOM is refused, and so is one
whose part has another number or other pads now, or other names in netlist.csv for
its pins, a diode whose cathode is at the other pad -- stale evidence is a check that
passes forever. Of a connector, by [connector_policy] or by its footprint's name, only
which of two ends is which is held: other names there are what is wired to it.

Precedence: proven > [[fab.jlc.correction]] > corrections_file > rot180.
"""

from __future__ import annotations

import csv
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path

import _lib


class AssemblyConfigError(ValueError):
    pass


# ---- the files ----------------------------------------------------------------

# The number everything JLCPCB has about a part is filed under.
LCSC = re.compile(r"C\d+")
_BOM_COLUMNS = {"bom_value_column": "Comment",
                "bom_property_columns": {"footprint": "Footprint", "lcsc": "LCSC Part #"}}
_BOM_FORM = "The BOM in [fab.jlc] has the columns Comment, Designator, Footprint and LCSC Part #"


def bom_lines(path: Path) -> list[dict]:
    """The lines of a BOM in JLCPCB's form: comment, refs, footprint, lcsc. A
    part on two lines is refused, and so is a file that does not read whole
    (_lib.load_bom)."""
    lines: dict[int, dict] = {}
    for ref, e in _lib.load_bom(path, _BOM_COLUMNS, _BOM_FORM).items():
        has = e["properties"]
        lines.setdefault(e["line"], {"comment": e["value"], "footprint": has.get("footprint", ""),
                                     "lcsc": has.get("lcsc", ""), "refs": []})["refs"].append(ref)
    return list(lines.values())


def without_number(lines: list[dict]) -> list[str]:
    """The parts whose line has no part number of the fab's."""
    return [ref for line in lines if not LCSC.fullmatch(line["lcsc"]) for ref in line["refs"]]


SOURCE_STAMP = "source.json"        # what export_fab.py writes about the package, beside it


def overwritten(path: Path, out_dir: Path) -> str | None:
    """What is wrong with a BOM that lies where the export puts its own: it
    empties that folder first, and the BOM would be gone before it is read."""
    if path.resolve().parent != (out_dir / "jlcpcb").resolve() or not path.name.endswith(("_BOM.csv", "_CPL.csv")):
        return None
    return (f"[fab.jlc] bom_csv names {path.name} in {path.parent}, where `make export` deletes and writes such "
            f"files itself. Keep your BOM beside board.toml")


def bom_moved_on(bom_csv: Path, out_dir: Path) -> str | None:
    """What is wrong when your BOM is no longer the one that the package was
    exported with. A stamp from before 2026-12-29 does not say."""
    try:
        was = json.loads((out_dir / SOURCE_STAMP).read_text(encoding="utf-8")).get("bom")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(was, dict):
        return None
    if not bom_csv.is_file():
        return f"{bom_csv.name}, which the BOM of the package was made from, is not there"
    if was.get("sha256") != _lib.text_sha(bom_csv):
        return f"{bom_csv.name} has changed since the export, and the package still has the old lines"
    return None


def entries(jlc: dict) -> list[str]:
    """What the [[fab.jlc.accept]] and [[fab.jlc.proven]] entries say, without the
    words that are for the reader. A verdict was given with these: one that is
    taken out again takes it along. validate_gerbers.py has the same."""
    return sorted(f"{kind} " + json.dumps({k: v for k, v in e.items() if k not in ("reason", "note", "source", "comment")},
                                          sort_keys=True, default=str)       # a date
                  for kind in ("accept", "proven") for e in jlc.get(kind) or [])


_CPL_COLUMNS = ("Designator", "Mid X", "Mid Y", "Rotation", "Layer")


def cpl_rows(path: Path) -> tuple[dict[str, dict], list[str]]:
    """({ref: its line}, the refs that have more than one) of a CPL."""
    out: dict[str, dict] = {}
    twice = []
    with open(path, encoding="utf-8-sig", newline="") as fh:
        rows = csv.DictReader(fh)
        lacks = [c for c in _CPL_COLUMNS if c not in (rows.fieldnames or [])]
        if lacks:
            raise AssemblyConfigError(f"{path}: no {' and no '.join(map(repr, lacks))} column. `make export` "
                                      f"writes this file: run it again")
        for row in rows:
            if row["Designator"] in out:
                twice.append(row["Designator"])
            out.setdefault(row["Designator"], row)
    return out, sorted(set(twice))


_POS_HEAD = "Ref,Val,Package,PosX,PosY,Rot,Side"
_POS_LINE = re.compile(r'"(.*?)","(.*)","([^"]*)",(-?[\d.]+),(-?[\d.]+),(-?[\d.]+),(\w+)')


def positions(text: str) -> list[dict]:
    """The rows of KiCad's position file, by the names of its columns.

    KiCad puts quotes round the first three columns and leaves the quotes that
    are in them as they are: the value `0.1" header, 2 pins` is written
    "0.1" header, 2 pins". A CSV reader ends that column early, and the part
    lands a column to the right. So a line is read from both its ends.
    """
    head, *lines = [line.rstrip("\r") for line in text.split("\n")]
    if head != _POS_HEAD:
        raise AssemblyConfigError(f"KiCad's position file does not begin with {_POS_HEAD}: {head!r}")
    out = []
    for n, line in enumerate(lines, 2):
        m = _POS_LINE.fullmatch(line)
        if m:
            out.append(dict(zip(_POS_HEAD.split(","), m.groups())))
        elif line:
            raise AssemblyConfigError(f"line {n} of KiCad's position file does not read: {line}")
    return out


# ---- the corrections --------------------------------------------------------------


@dataclass(frozen=True)
class Correction:
    rot: float = 0.0        # degrees added to the KiCad rotation
    dx: float = 0.0         # mm, in the footprint's own frame, Y up
    dy: float = 0.0
    source: str = "none"    # proven | correction | file | rot180 | none
    reason: str = ""

    @property
    def proven(self) -> bool:
        return self.source == "proven"

    @property
    def is_identity(self) -> bool:
        return not (self.rot % 360) and math.hypot(self.dx, self.dy) < 1e-9


IDENTITY = Correction()


def _num(entry: dict, key: str, where: str) -> float:
    try:
        return float(entry.get(key, 0.0) or 0.0)
    except (TypeError, ValueError):
        raise AssemblyConfigError(f"{where}: {key} must be a number") from None


def load_corrections(cfg: dict, cfg_dir: str | Path) -> dict[str, Correction]:
    """ref -> Correction, from every source, highest precedence winning."""
    jlc = (cfg.get("fab") or {}).get("jlc") or {}
    out: dict[str, Correction] = {}

    for ref in jlc.get("rot180") or []:
        out[str(ref)] = Correction(rot=180.0, source="rot180")

    fname = jlc.get("corrections_file")
    if fname:
        path = Path(cfg_dir) / str(fname)
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise AssemblyConfigError(f"{path}: not valid JSON ({exc})") from None
            for ref, o in (data or {}).items():
                where = f"{path.name} {ref}"
                if not isinstance(o, dict) or set(o) - {"rot", "dx", "dy"}:
                    raise AssemblyConfigError(f"{where}: expected {{rot, dx, dy}} and nothing else, "
                                              f"found {o}")
                out[str(ref)] = Correction(rot=_num(o, "rot", where) % 360.0,
                                           dx=_num(o, "dx", where), dy=_num(o, "dy", where),
                                           source="file")

    by_hand: set[str] = set()
    for e in jlc.get("correction") or []:
        ref = str(e.get("ref") or "").strip()
        if not ref:
            raise AssemblyConfigError("[[fab.jlc.correction]] entry has no ref")
        if ref in by_hand:
            raise AssemblyConfigError(f"[[fab.jlc.correction]] {ref} is listed twice")
        by_hand.add(ref)
        where = f"[[fab.jlc.correction]] {ref}"
        out[ref] = Correction(rot=_num(e, "rotation", where) % 360.0,
                              dx=_num(e, "dx", where), dy=_num(e, "dy", where),
                              source="correction", reason=str(e.get("reason") or ""))

    seen: set[str] = set()
    for e in jlc.get("proven") or []:
        ref = str(e.get("ref") or "").strip()
        if not ref:
            raise AssemblyConfigError("[[fab.jlc.proven]] entry has no ref")
        reason = str(e.get("reason") or "").strip()
        if not reason:
            raise AssemblyConfigError(
                f"[[fab.jlc.proven]] {ref} has no reason: say which order or "
                f"which board proved this placement")
        if not str(e.get("lcsc") or "").strip():
            raise AssemblyConfigError(
                f"[[fab.jlc.proven]] {ref} does not say which part number was built: add lcsc, the number "
                f"on the order that proved it. A board that was built says nothing of another part")
        if ref in seen:
            raise AssemblyConfigError(f"[[fab.jlc.proven]] {ref} is listed twice")
        seen.add(ref)
        where = f"[[fab.jlc.proven]] {ref}"
        out[ref] = Correction(rot=_num(e, "rotation", where) % 360.0,
                              dx=_num(e, "dx", where), dy=_num(e, "dy", where),
                              source="proven", reason=reason)
    return out


def wrong_evidence(cfg: dict, lines: list[dict], drawn: dict[str, tuple[str, str]] | None = None) -> dict[str, str]:
    """{ref: what is wrong} of the `proven` entries whose part has another number
    in the BOM than the one that was built, or other pads on the board. `lines`
    are bom_lines(), `drawn` the code of each part's pads, and in words which pin
    is at which of them where netlist.csv names those (assembly_check)."""
    has = {ref: line["lcsc"] for line in lines for ref in line["refs"]}
    out = {}
    for e in ((cfg.get("fab") or {}).get("jlc") or {}).get("proven") or []:
        ref, lcsc, pads = (str(e.get(k) or "").strip() for k in ("ref", "lcsc", "pads"))
        now, pins = (drawn or {}).get(ref) or ("", "")
        if lcsc and ref in has and has[ref] != lcsc:
            out[ref] = (f"[[fab.jlc.proven]] {ref} is about {lcsc}, and the BOM has {has[ref] or 'no number'} for "
                        f"{ref}: a board that was built says nothing of another part. Take the entry out")
        elif now and not pads:
            out[ref] = (f"[[fab.jlc.proven]] {ref} does not say which footprint was built. When it is the one on the "
                        f"board now{f', where {pins}' if pins else ''}, add pads = \"{now}\"")
        elif now and pads != now:
            out[ref] = (f"[[fab.jlc.proven]] {ref} is about pads {pads}, and {ref} has pads {now} on the board: other "
                        f"places, other numbers, the other side, or other names in netlist.csv for its pins"
                        f"{f' ({pins} now)' if pins else ''}. A board that was built says nothing of another "
                        f"footprint. Look what has changed. When it was built like this, or when it is a connector or a "
                        f"switch and only what is wired to it has changed, write the new code")
    return out


def drop_measured_for_back(corrections: dict[str, Correction],
                           back: set[str]) -> list[str]:
    """Take `corrections_file` rows for bottom-side parts out, in place, and
    return their refs.

    That file is written by a measurement that is only sound for the top
    side. Until 2026-12-26 it was written for bottom-side parts too, without
    mirroring the library footprint, and a part placed by such a row lands
    turned round and off its pads. Files with those rows still exist, so the
    readers refuse them, not only the writer. An entry a person wrote
    (`correction`, `proven`, `rot180`) is left alone.
    """
    bad = sorted(r for r in back if r in corrections and corrections[r].source == "file")
    for r in bad:
        del corrections[r]
    return bad


def apply(x: float, y: float, rot: float, c: Correction) -> tuple[float, float, float]:
    """A CPL row (Mid X, Mid Y, Rotation; Y up) with the correction applied.

    The offset is given in the footprint's own frame, so it turns with the
    row's angle, on either side (KiCad gives a bottom-side part's position and
    angle as seen from the top, neither mirrored nor negated): a connector whose
    library origin is 0.76 mm along its body moves 0.76 mm along wherever the
    body points.
    """
    cs, sn = math.cos(math.radians(rot)), math.sin(math.radians(rot))
    return (x + c.dx * cs - c.dy * sn,
            y + c.dx * sn + c.dy * cs,
            (rot + c.rot) % 360.0)


def mark_no_connects(text: str, nc_nodes: set[tuple[str, str]]) -> tuple[str, int]:
    """IPC-D-356 text with the netlist's no-connect pads on net `N/C`.

    KiCad gives every deliberately unconnected pad a net of its own,
    `unconnected-(REF-PIN-PadN)`, and writes that (cut to the 14-column net
    field, or behind an NNAME alias) into the file. An e-test reader -- and
    validate_gerbers -- expects the conventional N/C for a pad that connects
    to nothing. Only pads netlist.csv lists as NC are touched, and only when
    the net in the file is one of those single-pad names: an NC pad the board
    has wired to a real net is left alone for the netlist gate to fail.
    """
    # The file has room for six characters of a refdes and four of a pin.
    cut = {(ref[:6], pin[:4]) for ref, pin in nc_nodes}
    alias: dict[str, str] = {}
    lines = text.splitlines()
    for ln in lines:
        if ln.startswith("P ") and "NNAME" in ln:
            parts = ln.split(None, 2)
            if len(parts) == 3 and parts[1].startswith("NNAME"):
                alias[parts[1]] = parts[2].strip()
    out, n = [], 0
    for ln in lines:
        if ln[:3] in ("317", "327") and len(ln) >= 28 and ln[26] == "-":
            net = ln[3:17].strip()
            ref, pin = ln[20:26].strip(), ln[27:31].strip()
            full = alias.get(net, net).lower()
            # A long name does not arrive as its head. KiCad writes the LAST
            # 14 characters, upper-cased: `unconnected-(J1-LONG_SUPPLY_NET-Pad1)`
            # is `PPLY_NET-PAD1)` in the file (measured on a large connector,
            # 2026-12-16: 204 no-connect pins left unmarked). The tail that
            # survives is `-PAD<pin>)`, which no real net name ends with.
            # Two names that collide once cut get a `#1` suffix.
            tail = bool(re.search(rf"-PAD{re.escape(pin.upper())}[^)]*\)(#\d+)?$", net.upper()))
            if (ref, pin) in cut and (full.startswith("unconnected-") or tail):
                ln = ln[:3] + "N/C".ljust(14) + ln[17:]
                n += 1
        out.append(ln)
    return "\n".join(out) + "\n", n
