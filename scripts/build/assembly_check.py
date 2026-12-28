#!/usr/bin/env python3
"""The assembly files, checked against the fab's own data. A gate, like DRC.

Gerbers can pass every check while the placement file is wrong: the fab
places ITS library footprint at the CPL's position and rotation, and that
footprint is not always drawn the way round, or about the same origin, as
the KiCad one. A board that is electrically perfect and assembled with the
charger turned 90 degrees is still scrap. So the BOM and CPL get the same
treatment as copper: measured, against something this pipeline did not
generate, with a PASS/FAIL verdict that `make check` reads.

Each assembled part is held to the footprint, the symbol and the value JLCPCB
has for its LCSC number: the JLCEDA/EasyEDA Official Library, which is what
JLC's placement preview draws, and its parts service. The comparing itself is
in _fabpart.py and _values.py.

The rotation and the origin offset that land the library footprint on ours,
pad number for pad number, must be what the CPL says. That goes for two pads as
well: a battery connector half a turn round is on back to front. Parts with an
anode and a cathode are paired by those names, not by pad number: the library
numbers some LEDs 1 = anode and others 1 = cathode.

The rest are kinds of finding, which [[fab.jlc.accept]] can accept:

  pinout     A pin of the netlist has no pad there.
  polarity   The part works one way round only, and one of the two sides does
             not say which end is which. A person compares the mark on the part
             with the fab's preview, and accepts it with the turn it has then,
             for all the parts of that number at once.
  numbering  The pads lie where ours do and have other numbers, or the body
             stands on the other side of them.
  pin_name   The library symbol's pin names against the netlist's PinName
             column, or against your own symbol's where that is empty. A part
             whose library pinout is not the one the netlist was written from
             is the wrong part number. KiCad's symbols have names of their own
             making, so another name there is a note.
  package    A pad of the part does not come down on its pad of ours, or the
             two names give another size.
  lands      A pad of ours has under half or over two and a half times the area
             of the fab's. The two are drawn by different hands, so closer than
             that is not asked. Accept one when the part's own land drawing is
             the reason.
  holes      A locating peg or a pin does not go into our hole.
  value      The BOM's Comment against what the number is: 10k on the line of a
             5.1k resistor, 25 V on that of a 16 V capacitor.
  stock      The number is not in the assembly library. How many there are,
             against the batch ([fab.jlc] boards, or --boards), is a warning:
             stock changes by the hour, and the board is no worse for it.

Every finding has a code, six characters worked out from the facts it rests on:
the pads and their names or sizes, the turn, the words of the BOM. An entry
accepts the finding with its code, of its part number. Another pin, another name
or another turn has another code, and is looked at again. The code stands in
brackets behind the finding. An entry that matches nothing fails too.

Per-board evidence outranks the library. `[[fab.jlc.proven]]` (see
_assembly.py) names a placement that was built correctly on a real order, by the
part number and by the code of the footprint's pads (footprint_code); the part is
still measured and still printed, as `proven:`, and is not failed for how the
library draws, numbers or places it -- the library has been wrong about parts
that were assembled right.

Writes build/assembly.json: the verdict, stamped with the sha256 of the BOM
and CPL it judged, and of the pads and pin names (judged_sha). validate_gerbers
refuses a package whose assembly files have no verdict, a failed one, or one
for something else than what the package holds now.

`--write-offsets` writes the measured corrections to `[fab.jlc]
corrections_file`; re-export and re-check (`make assembly WRITE=1` does all
three). Fetched library data is cached in build/easyeda/ and is not yours to
commit.

board.toml keys consumed:
  [fab] name, out_dir
  [fab.jlc] bom_csv, corrections_file, boards (default 5), rot180,
            [[correction]], [[proven]], [[accept]] kind/lcsc/ref/finding/reason
  [libs] name, symbol_dirs
  [[pin_alias]] ref, pin, lib_pin, skip

Needs the network (and `curl`: JLC's library refuses Python's client).
"""

from __future__ import annotations

import collections
import datetime
import hashlib
import itertools
import json
import math
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _assembly  # noqa: E402
import _boardtext  # noqa: E402
import _fabpart  # noqa: E402
import _lib  # noqa: E402
import _values  # noqa: E402

POS_TOL_MM = 0.02           # CPL position against the measured one
ORIGIN_DEADBAND_MM = 0.05   # a library origin this close to ours needs nothing
LAND_WARN_MM = 0.15         # pad-centre disagreement worth a note
VERDICT = "assembly.json"


def log(*a) -> None:
    print(*a, file=sys.stderr)


def _few(items, most: int = 6) -> str:
    items = [str(i) for i in items]
    return ", ".join(items[:most]) + (f" and {len(items) - most} more" if len(items) > most else "")


# ---- what is ours ---------------------------------------------------------------------

# Pads that hold a part down rather than carry a signal; libraries number
# them however they like (MP, SH, 3/4, 5/6).
_MECHANICAL = re.compile(r"^(MP\d*|SH\d*|SHIELD\d*|S\d+|MH\d*|G\d+|EP|PAD|TAB)$", re.I)


class Pin(NamedTuple):
    net: str
    name: str
    stock: bool = False         # only a symbol of KiCad's own calls it that


def pin_names(netlist: Path, cfg: dict, cfg_dir: Path, schematic: Path) -> dict[tuple[str, str], Pin]:
    """(ref, library pad number) -> its net and name, from netlist.csv. Where it
    leaves the name empty, the name that the part's symbol gives that pin: one of
    yours ([libs] name, or a library in a folder of [libs] symbol_dirs beside
    board.toml), or one of KiCad's."""
    drawn = _boardtext.symbol_pins(schematic)
    libs = cfg.get("libs") or {}
    yours = {str(libs.get("name") or "")} | {
        f.stem for d in libs.get("symbol_dirs") or [] if not Path(d).is_absolute()
        for f in (cfg_dir / d).glob("*.kicad_sym")}

    def pin(ref: str, pad: str, row) -> Pin:
        lib, names = drawn.get(ref, ("", {}))
        return Pin(row.net, row.name) if row.name not in ("", "~") else Pin(row.net, names.get(pad, ""), lib not in yours)
    return {(ref, pad): pin(ref, pad, r) for (ref, pad), r in _lib.netlist_pads(netlist, cfg).items()}


def board_pads(part: _boardtext.Part) -> list[dict]:
    """Our footprint's copper pads, footprint frame, mm, Y up, each as the box
    round its copper. A bottom-side part's are as seen from the top. A pad
    without a number carries nothing; it is there for a tab of the part to stand on."""
    return [{"num": p.number, "x": x, "y": -y, "w": w, "h": h, "net": p.net, "custom": p.custom, "hole": p.hole}
            for p in part.pads if p.copper for x, y, w, h in [p.drawn or (p.x, p.y, p.w, p.h)]]


def board_holes(part: _boardtext.Part) -> list[tuple[float, float, float]]:
    """Our footprint's unplated holes, (x, y, diameter) in the same frame."""
    return [(p.x, -p.y, p.peg_mm) for p in part.pads if p.peg_mm]


def board_body(part: _boardtext.Part) -> tuple[float, float, float, float] | None:
    """The box of its courtyard in the same frame, when it draws one."""
    if not part.has_courtyard:
        return None
    x1, y1, x2, y2 = part.courtyard
    return x1, -y2, x2, -y1


def judged_sha(board: _boardtext.Board, names: dict, refs) -> str:
    """What a verdict rests on besides the BOM and the CPL: the side, pads,
    holes and body of every assembled part, and what the netlist calls its pins.

    The exporter stamps the package with the same number. A pad made smaller in
    the library leaves the BOM and the CPL as they were, and the verdict from
    before the change went on passing.
    """
    out = []
    for ref in sorted(set(refs) & board.parts.keys()):
        part = board.parts[ref]
        pads = sorted((p["num"], *(round(p[k], 4) for k in ("x", "y", "w", "h")), p["custom"],
                       *(p["hole"] or (0.0, 0.0))) for p in board_pads(part))
        pins = sorted((num, *pin[1:]) for (r, num), pin in names.items() if r == ref)
        pegs = sorted(tuple(round(v, 4) for v in h) for h in board_holes(part))
        body = [round(v, 3) for v in board_body(part) or ()]
        out.append([ref, part.back, pads, pins, pegs, body])
    return hashlib.sha256(json.dumps(out).encode()).hexdigest()


# ---- what was found -------------------------------------------------------------------

def code(*facts) -> str:
    """Six characters for what was found. The same facts give the same ones, on
    any machine and in the next version: no wording goes in, nor the order of a set."""
    def plain(f):
        if isinstance(f, set):
            return sorted((plain(x) for x in f), key=json.dumps)
        return [plain(x) for x in f] if isinstance(f, (list, tuple)) else f
    return hashlib.sha256(json.dumps(plain(facts)).encode()).hexdigest()[:6]


def at_pads(faults) -> set[tuple]:
    """The facts of these findings (_fabpart.Fault), each with its pad."""
    return {(f.pin, *f.facts) for f in faults}


def pads_code(part: _boardtext.Part) -> str:
    """The code of a footprint's pads on the board: the side it is on, and where
    each number is. A board that was built proves how THESE were placed."""
    return code(part.back, _fabpart.lie(board_pads(part), 2))


def _off(a: float, b: float) -> float:
    """Degrees between two angles."""
    return abs((a - b + 180.0) % 360.0 - 180.0)


@dataclass
class Entry:
    """One [[fab.jlc.accept]]: which finding, of which part, is meant."""
    kind: str
    lcsc: str
    ref: str
    finding: str
    reason: str
    used: bool = False          # it has accepted one
    told: bool = False          # it stands beside one that is about something else, and is named there


class Findings:
    """What is wrong, what a person has to look at, what was accepted with a
    reason and is said all the same, and what is only worth saying."""

    def __init__(self, cfg: dict) -> None:
        self.wrong: list[str] = []
        self.person: list[str] = []     # not wrong as far as can be told; nothing here can tell
        self.accepted: list[str] = []
        self.short: list[str] = []      # not enough in stock
        self.notes: list[str] = []
        self.example: tuple[str, str, str] | None = None    # one of `wrong` that could be accepted
        self.beside: list[tuple[int, str, list[str], list[Entry]]] = []     # findings that have entries near them
        self.entries: list[Entry] = []
        for e in ((cfg.get("fab") or {}).get("jlc") or {}).get("accept") or []:
            self.entries.append(Entry(*(str(e.get(k) or "").strip() for k in ("kind", "lcsc", "ref", "finding", "reason"))))

    def _entries(self, kind: str, lcsc: str, refs) -> list[Entry]:
        return [e for e in self.entries if e.kind == kind and e.lcsc == lcsc and (not e.ref or e.ref in refs)]

    def reason(self, kind: str, lcsc: str, refs, finding: str = "") -> str | None:
        """Why this is fine, when an entry says so. One with a `ref` speaks for that
        part, and not for the others on its line."""
        hit = next((e for e in self._entries(kind, lcsc, refs)
                    if e.finding == finding and (not e.ref or {e.ref} == set(refs))), None)
        if hit:
            hit.used = True
        return hit.reason if hit else None

    def add(self, kind: str, msg: str, lcsc: str, refs, *facts) -> bool:
        """A fault, unless an entry explains it. True when one does. `facts` is what
        it rests on, in names and numbers: another fact is another finding. There
        are none where the finding is that the number is not sold."""
        finding = code(kind, *facts) if facts else ""
        why = self.reason(kind, lcsc, refs, finding)
        if why:
            self.accepted.append(f"{msg} -- {why}")
            return True
        near = self._entries(kind, lcsc, refs)
        near += [e for e in self.entries if finding and (e.kind, e.lcsc, e.finding) == (kind, lcsc, finding) and e not in near]
        self.beside.append((len(self.wrong), finding, list(refs), near))
        self.wrong.append(f"{msg} [{' '.join(filter(None, (kind, finding)))}]")
        self.example = self.example or (kind, lcsc, finding)
        return False

    def _not_for_it(self, e: Entry, finding: str, refs) -> str:
        """Why this entry of the same kind and part number does not accept the finding."""
        if not e.finding:
            return (f"the [[fab.jlc.accept]] entry for {e.ref or e.lcsc} does not say which finding it is about: when it "
                    f"is this one, add finding = \"{finding}\"")
        if e.finding == finding:
            return f"[[fab.jlc.accept]] has it for {e.ref} alone, and this is about {_few(refs)}"
        return (f"[[fab.jlc.accept]] has {e.finding}{f' for {e.ref}' if e.ref else ''}: what that was written for has "
                f"changed, so look again")

    def close(self, numbers: dict[str, str], unasked: tuple[str, ...] = ()) -> None:
        """The last word, once everything was looked at. Beside a finding that was not
        accepted stand the entries that might have been meant for it, but not one that
        has accepted another. An entry that matches nothing is wrong too: it is waiting to
        hide the next fault. One about stock is not, that comes and goes. `numbers` is the
        BOM: {ref: part number}."""
        for i, finding, refs, entries in self.beside:
            for e in entries:
                if not e.used or e.finding == finding:
                    self.wrong[i] += f"; {self._not_for_it(e, finding, refs)}"
                    e.told = True
        for e in self.entries:
            if e.used or e.told or e.kind in unasked:
                continue
            now = numbers.get(e.ref)
            said = (f"[[fab.jlc.accept]] {' '.join(filter(None, (e.kind, e.ref, e.lcsc)))} matched nothing"
                    + (f", and {e.ref} is {now} in the BOM" if now and now != e.lcsc else ""))
            if e.kind == "stock":
                self.notes.append(f"{said} today")
            else:
                self.wrong.append(f"{said} -- remove the stale entry")


# ---- one part --------------------------------------------------------------------------

def _on(names: dict, signal: set[str], ends: dict[str, str] | None, alike: tuple[str, ...]) -> set[tuple]:
    """What tells one end of these parts from the other here: the name of each pin, or
    else the net. A netlist that has the two changed over is to be looked at again."""
    if ends is not None:
        return {(n, ends.get(n)) for n in signal}
    rows: dict[str, list[tuple]] = {}
    for (r, num), pin in names.items():
        if r in alike and num in signal:
            rows.setdefault(r, []).append((num, pin[0]))
    return {tuple(sorted(row)) for row in rows.values()}


def wiring(names: dict) -> dict[str, dict[str, tuple[str, bool]]]:
    """ref -> pin -> (its net, whether that has more than two pads), but for NC."""
    size = collections.Counter(pin.net for pin in names.values())
    out: dict[str, dict[str, tuple[str, bool]]] = {}
    for (ref, num), pin in names.items():
        if pin.net != "NC":
            out.setdefault(ref, {})[num] = pin.net, size[pin.net] > 2
    return out


_BELOW = re.compile(r"-\d|V-($|\d)|V?NEG|VEE|N\d+V")
_SUPPLY = re.compile(r"\+|V(?!SS)|P?\d+V|PWR|POWER|BAT|(.*_)?\+?\d+V\d*(_|$)")


def height(net: str) -> int:
    """How high a net is, by its name: a negative supply is below ground, a signal
    above it, and a supply above that."""
    net = net.upper()
    ground = _fabpart.names_agree(net, "GND") is True or net.endswith("-")
    return -1 if _BELOW.match(net) else 0 if ground else 2 if _SUPPLY.match(net) else 1


def other_way(ours: dict[str, tuple[str, bool]], theirs: dict[str, tuple[str, bool]]) -> bool | None:
    """Is one of these two, both of one number, wired the other way round (`wiring` of
    each)? The higher net is on another pin then. The two that clamp a signal between
    ground and a supply point the same way. Where the names do not say how high a net
    is, two nets that changed places are the other way round. With one, nobody can tell
    (None) one that is turned round from the next one in a string."""
    same = [math.prod(height(on[a][0]) - height(on[b][0]) for on in (ours, theirs))
            for a, b in itertools.combinations(sorted(ours.keys() & theirs.keys()), 2)]
    if any(same):
        return min(same) < 0

    def pins(on: dict[str, tuple[str, bool]]) -> dict[str, set[str]]:
        return {net: {num for num, (name, _more) in on.items() if name == net} for net, more in on.values() if more}
    mine, its = pins(ours), pins(theirs)
    moved = [net for net in mine.keys() & its.keys() if mine[net].isdisjoint(its[net])]
    return True if len(moved) > 1 else None if moved else False


def compare(ref: str, lcsc: str, part: _boardtext.Part, lib: dict, names: dict, say: Findings, turn: float = 0.0,
            proven: str = "", refs: tuple[str, ...] = (), wired_to: dict | None = None) -> dict | None:
    """Hold one part to the library's. Returns what its placement is judged by:
    {"al": the alignment, "by", "turns": [the corrections that land it], "mark":
    only a person can say which of those is right, "open": and nobody has yet,
    "named": the pins compared by name, "unnamed": those that have one with us and
    were not}. None when it does not go on our footprint and nobody accepted that:
    there is no right rotation to ask for then.

    `turn` is how far the CPL has the part turned from KiCad's angle. `proven` is
    the reason of its [[fab.jlc.proven]] entry. A board that was built right
    outranks the library about how the part is drawn, numbered and placed. Its
    value, its pin names and the size of its pads are judged as ever. `refs` are
    all the parts of this number: what a person has to look at is one finding for
    those of them that are wired alike, by the nets that each is on (`wiring`).
    """
    jlc, own = lib["name"], part.footprint.rpartition(":")[2]
    kp, ep = board_pads(part), lib["pads"]
    pins = {num: pin for (r, num), pin in names.items() if r == ref}
    ours, theirs = {num: pin[1] for num, pin in pins.items()}, lib["names"]

    def wrong(kind: str, msg: str, *facts, place: bool = False) -> bool:
        msg = f"{ref} {lcsc}: {msg}"
        if place and proven:
            say.accepted.append(f"proven: {msg} -- {proven}")
            return True
        return say.add(kind, msg, lcsc, [ref], *facts)

    # -- pad numbers -------------------------------------------------------
    knums, enums = {p["num"] for p in kp if p["num"]}, _fabpart.library_numbers(ep)
    wired = knums & ours.keys()
    mech = {n for n in wired - enums if _MECHANICAL.match(n)}
    if mech:
        say.notes.append(f"{ref}: mechanical pad(s) {_few(sorted(mech))} are not called that in JLC's {jlc}, which "
                         f"has {_few(sorted(enums - knums, key=_lib.natural)) or 'none more'}; not compared")
        wired -= mech
    if wired - enums:
        gone = sorted(wired - enums, key=_lib.natural)
        wrong("pinout", f"netlist pins {_few(gone)} have no pad in JLC's footprint {jlc} (pads "
              f"{_few(sorted(enums, key=_lib.natural), 12)})", set(gone))
    elif knums != enums and not mech:
        say.notes.append(f"{ref}: pad numbers differ from JLC's {jlc} (ours only "
                         f"{sorted(knums - enums)}, theirs only {sorted(enums - knums)}); every "
                         f"netlist pin is present")

    # -- which end is which, or what the pins are called ---------------------
    signal = {n for n in knums if not _MECHANICAL.match(n)}
    mine = _fabpart.ends({n: ours.get(n, "") for n in signal})
    its = _fabpart.ends({p["num"]: theirs.get(p["num"], "") for p in ep if p["num"]})
    named: list[str] = []
    silent: list[str] = []
    if mine and its:
        # Paired by these from here on, so another pad NUMBER is not a fault.
        kp, ep = _fabpart.by_ends(kp, mine, ours, ep, its, theirs)
        named = [*mine]
    elif len(signal) == 2 and _fabpart.EITHER_WAY.search(jlc):
        say.notes.append(f"{ref}: goes on either way round by JLC's {jlc}; its pin names are not compared")
        wired = set()
    elif not _fabpart.NUMBERED.search(lib["tags"]) and (
            len(signal) == 2 and (mine or its or _fabpart.POLARISED.search(lib["tags"]))
            or mine and _fabpart.say_nothing(theirs.values())
            or its and _fabpart.say_nothing(ours.get(n) for n in signal)):
        silent = [who for who, told in (("netlist.csv", mine), (f"JLC's {jlc}", its)) if not told]
    else:
        nets = {n: pins[n][0] for n in wired}
        odd, named = _fabpart.wrong_names({n: ours[n] for n in wired}, theirs, nets,
                                          bool(_fabpart.CRYSTAL.search(lib["tags"])))
        # A symbol of KiCad's own may use other words, but no maker's part has its gate on the drain.
        sure = [f for f in odd if f.moved or not getattr(pins[f.pin], "stock", False)]
        words = [f for f in odd if f not in sure]
        if sure:
            wrong("pin_name", f"pin names disagree with JLC's symbol ({_few(sure)})", at_pads(sure))
        if words:
            say.notes.append(f"{ref}: KiCad's symbol has other names for its pins than JLC's ({_few(words, 4)}). "
                             f"Put the names of the part's own drawing in netlist.csv, PinName, to have them compared")
        idle = _fabpart.left_open({n: ours[n] for n in wired}, theirs, nets)
        if idle:
            say.notes.append(f"{ref}: called NC here and left open, and at JLC it is {_few(idle, 4)}. Look whether "
                             f"{lcsc} is the part that was meant, or its sister")
    unnamed = sorted((n for n in wired if n not in named and not _fabpart.say_nothing([ours[n]])), key=_lib.natural)

    # -- does it go on, and which way round ------------------------------------
    pegs, body = board_holes(part), board_body(part)

    def lay(by_place: bool) -> dict:
        return _fabpart.align(kp, ep, pegs, lib["holes"], part.back, by_place, body, lib["body"])

    def by_eye(kind: str, msg: str, *facts) -> bool | None:
        """A finding on a part that goes on more than one way, where only a
        person can say which is right: an entry accepts the turn that the CPL
        has, for the pads of both as they were compared. None when the CPL has
        none of the turns."""
        ways = " or ".join(f"+{t}" for t in sorted(al["at"]))
        here = next((t for t in al["at"] if _off(t, turn) < 0.01), None)
        msg += f". JLC's footprint goes on ours at {ways} degrees, and the CPL has +{turn:g}"
        if here is None and not proven:
            say.wrong.append(f"{ref} {lcsc}: {msg}. Put the right one of these in [[fab.jlc.correction]], and "
                             f"export again")
            return None
        return wrong(kind, msg + ("" if proven else ". Compare the mark on the part with JLC's placement preview. "
                                  "When they agree, accept it with that; when it is back to front, put the other "
                                  "turn in [[fab.jlc.correction]] first"),
                     here, _fabpart.lie(kp, 1), _fabpart.lie(ep, 1), *facts, place=True)

    al, told = lay(False), True         # `told`: which way it goes is known, or a person has said so
    fab, mark = al["placed"], False
    # Its size, by what the two footprints are called. On the pads of a part with
    # few of them the next size stands as well. With more, leads that come down
    # where ours do say that it fits, and how long the body is does not matter.
    other = _fabpart.another_size(own, jlc) if len(enums) <= 4 or al["err"] > LAND_WARN_MM else None
    sized = not other or wrong("package", f"the number is {other} ({jlc} on {own})", own, jlc)
    if silent and (laid := lay(True))["fits"] and len(laid["at"]) > 1:
        al, fab, mark = laid, _fabpart.as_ours(kp, laid["placed"]), True
        if not part.back or proven:     # a part on the back is not judged at all
            on, to = [f"{n} is on {pins[n][0]}" for n in sorted(signal & pins.keys(), key=_lib.natural)], wired_to or {}
            ways = {r: other_way(to.get(ref, {}), to.get(r, {})) for r in refs if r != ref}
            back, maybe = ([r for r, way in ways.items() if way is which] for which in (True, None))
            alike = (ref, *(r for r, way in ways.items() if way is False))
            told = by_eye("polarity", f"it works one way round only, and {' and '.join(silent)} "
                          f"{'does' if len(silent) == 1 else 'do'} not say which end is which"
                          + (" (name its ends A and K, or + and -, in netlist.csv, PinName, and it is compared "
                             "by them)" if its else "") + (f"; here {_few(on, 4)}" if on else "")
                          + (f", and {_few(back)} of its number {'is' if len(back) == 1 else 'are'} wired the "
                             f"other way round" if back else "")
                          + (f", and {_few(maybe)} of its number may be wired the other way round, which the names of "
                             f"the nets do not say" if maybe else ""), _on(names, signal, ours if mine else None, alike))
    elif al["away"] or al["loose"] or not al["fits"]:
        laid = lay(True)
        order = _fabpart.renumbered(kp, laid["placed"])
        if order and laid["fits"] and not laid["away"] and not laid["loose"]:
            al, fab, mark = laid, _fabpart.as_ours(kp, laid["placed"]), len(laid["at"]) > 1
            said = (f"JLC's {jlc} is our footprint with the pads numbered in another order "
                    f"({_few(order, 4)}). Either this is not the part the netlist was written for, or the "
                    f"library counts from the other end: the maker's drawing says which")
            told = (by_eye("numbering", said, at_pads(order)) if mark else
                    wrong("numbering", said, at_pads(order), place=True))
            if not told and not mark:
                return None
    if told is None:
        return None
    if not al["fits"] and not (sized and wrong(
            "package", f"JLC's {jlc} does not go on our {own}: {_few(al['crossed'] + al['missed'], 4)}. It is "
            f"another package, or another part number", at_pads(al["crossed"] + al["missed"]), place=True)):
        return None
    if al["away"] and not wrong("numbering", f"the body of JLC's {jlc} stands on the other side of the "
                                f"pads than that of our {own}: one of the two is numbered from the "
                                f"other end", own, jlc, place=True):
        return None

    # -- holes and pads ----------------------------------------------------------
    if al["loose"]:
        wrong("holes", f"{_few(al['loose'], 3)} ({jlc}): the part does not sit. Check the land "
              f"drawing", at_pads(al["loose"]), place=True)
    elif al["hole_shift"] > ORIGIN_DEADBAND_MM:
        say.notes.append(f"{ref}: placed by its locating holes; its pads alone would have put it "
                         f"{al['hole_shift']:.2f} mm away")
    if len(pegs) > len(lib["holes"]):
        say.notes.append(f"{ref}: {own} has {len(pegs)} locating hole(s), JLC's {jlc} "
                         f"{len(lib['holes'])}")
    tight = _fabpart.pin_holes(kp, fab)
    if tight:
        wrong("holes", f"{_few(tight, 4)} ({jlc}): the pins do not go in. Check the drawing", at_pads(tight))
    sizes = _fabpart.land_sizes(kp, fab) if sized else []
    if sizes:
        wrong("lands", f"pad size out of proportion to JLC's {jlc}: {_few(sizes, 4)}. Check the land "
              f"drawing", at_pads(sizes))
    elif al["fits"] and al["err"] > LAND_WARN_MM:
        say.notes.append(f"{ref}: pad centres differ from JLC's {jlc} by up to {al['err']:.2f} mm once "
                         f"aligned -- compare the lands")

    turns = []
    for theta, (x, y) in sorted(al["at"].items()):
        near = math.hypot(x, y) <= ORIGIN_DEADBAND_MM
        turns.append(_assembly.Correction(rot=float(theta), dx=0.0 if near else round(x, 3) + 0.0,
                                          dy=0.0 if near else round(y, 3) + 0.0))
    if len(turns) > 1 and not mark:
        say.notes.append(f"{ref}: JLC's {jlc} goes on ours at "
                         f"{' or '.join(f'+{c.rot:g}' for c in turns)} degrees, and nothing in it says "
                         f"which")
    return {"al": al, "by": "mark" if mark else "polarity" if mine and its else al["by"], "turns": turns,
            "mark": mark, "open": not told, "named": named, "unnamed": unnamed}


def check_value(line: dict, lib: dict | None, stock: dict | None, say: Findings) -> str | None:
    """The BOM's words against what the number is. Returns what a person has to
    compare, where nothing in the words can be held to the part."""
    sold = _fabpart.sold_as(lib, stock)
    same, why = _values.agrees(line["comment"], sold)
    who, out = f"{_few(line['refs'], 4)} {line['lcsc']}", f" ({sold.out})" if sold.out else ""
    if same is False:
        say.add("value", f"{who}: {why}, and the number is {sold.number or 'without a name'}{out}", line["lcsc"],
                line["refs"], " ".join(line["comment"].split()))
    return f"{who} {line['comment']!r} is {sold.number or 'unknown to JLC'}{out}" if same is None else None


# ---- its line in the CPL ------------------------------------------------------------------

def preview_angle_below(rot: float, theta: float) -> float:
    """A bottom-side part's angle, counter-clockwise looking at the bottom.

    `rot` is KiCad's angle (seen from the top), `theta` the turn align() found
    with mirror=True. It equals 180 - rot + the turn the same part needs on
    top, which is what the public exporters for this fab write so that its
    website preview looks right. Whether the fab's engineers read the number
    that way is another matter: see BOTTOM_NOTE.
    """
    return (-(rot + theta)) % 360.0


BOTTOM_NOTE = """bottom-side parts are not judged, on purpose.
  The angle printed for each is what makes JLC's website preview look right. It
  is not proof: in 2025 customers whose preview was right were told by JLC's
  engineers that every bottom angle was wrong, and one board was built right
  with the opposite sign (Bouni/kicad-jlcpcb-tools issue 636, still open). No
  angle is safe under both readings, 0 and 180 included.
  What settles it is the placement as JLC's engineer programmed it. Order with
  the option to confirm parts placement, compare THAT picture part by part, and
  record what was built under [[fab.jlc.proven]]."""


def _at(row: dict) -> tuple[float, float, float]:
    return float(row["Mid X"]), float(row["Mid Y"]), float(row["Rotation"]) % 360.0


def _same(a: _assembly.Correction, b: _assembly.Correction) -> bool:
    return _off(a.rot, b.rot) < 0.01 and math.hypot(a.dx - b.dx, a.dy - b.dy) < POS_TOL_MM


def _said(c: _assembly.Correction) -> str:
    return f"+{c.rot:g} ({c.dx:+.3f},{c.dy:+.3f})"


def place(ref: str, lcsc: str, back: bool, jlc: str, found: dict, corr: _assembly.Correction,
          kicad: tuple, got: tuple, say: Findings) -> tuple[str, _assembly.Correction]:
    """(status, the correction it needs) of one line of the CPL. `kicad` is where
    KiCad has the part, `got` what the CPL says, each (x, y, rotation).

    Where the footprint goes on more than one way, the turn that the corrections
    ask for now is as good as any, and after it the one in the CPL: WRITE=1 must
    not turn a part that somebody has looked at."""
    turn, turns = (got[2] - kicad[2]) % 360.0, found["turns"]
    want = next((t for asked in (corr.rot, turn) for t in turns if _off(t.rot, asked) < 0.01), turns[0])

    def meets(c: _assembly.Correction) -> bool:
        x, y, rot = _assembly.apply(*kicad, c)
        return _same(_assembly.Correction(got[2], got[0], got[1]), _assembly.Correction(rot, x, y))

    if back and not corr.proven:
        x, y, _rot = _assembly.apply(*kicad, want)
        angles = " or ".join(f"{preview_angle_below(kicad[2], t.rot):g}" for t in (turns if found["mark"] else [want]))
        say.person.append(
            f"{ref} {lcsc}: bottom-side part, not judged. By the pads JLC's origin belongs at "
            f"({x:.3f},{y:.3f}) seen from the top; the CPL has it "
            f"{math.hypot(got[0] - x, got[1] - y):.2f} mm from there. For the website preview the "
            f"angle would be {angles}{', by the mark on the part' if found['mark'] else ''}; the CPL says {got[2]:g}")
        return "person", want
    if corr.proven:
        if not meets(corr):
            say.wrong.append(f"{ref} {lcsc}: [[fab.jlc.proven]] says {_said(corr)} but the CPL has "
                             f"+{turn:g} -- re-run `make export`")
            return "FAIL", want
        if not _same(want, corr):
            say.accepted.append(f"proven: {ref} {lcsc} kept at {_said(corr)}; JLC's library {jlc} "
                                f"asks for {_said(want)} -- {corr.reason}")
        return "proven", want
    if any(meets(t) for t in turns):
        return "ok", want
    x, y, _rot = _assembly.apply(*kicad, want)
    by_hand = ("; the [[fab.jlc.correction]] entry says otherwise, and WRITE=1 does not touch it"
               if corr.source == "correction" and not _same(corr, want) else "")
    say.wrong.append(f"{ref} {lcsc}: CPL has +{turn:g} deg at "
                     f"({got[0]:.3f},{got[1]:.3f}); JLC's footprint {jlc} needs +{want.rot:g} deg, origin "
                     f"({want.dx:+.3f},{want.dy:+.3f}) -> ({x:.3f},{y:.3f}){by_hand}")
    return "FAIL", want


def rows_to_write(need: dict, corrections: dict, back: set[str], rot180=()) -> dict:
    """The corrections_file: every measured placement that needs moving, but
    never a bottom-side part, a proven one, or one corrected by hand. A part in
    `rot180` that needs no turn gets a row of zeros, or that list would turn it."""
    out = {}
    for r, v in sorted(need.items()):
        if (r not in back and (any(v.values()) or r in rot180)
                and corrections.get(r, _assembly.IDENTITY).source not in ("proven", "correction")):
            out[r] = v
    return out


# ---- the check ----------------------------------------------------------------------------

def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    ap = _lib.pass_parser("assembly_check")
    ap.add_argument("--boards", type=int, default=None,
                    help="batch size for the stock check (default [fab.jlc] boards, else 5)")
    ap.add_argument("--write-offsets", action="store_true",
                    help="write the measured corrections to [fab.jlc] corrections_file")
    ap.add_argument("--no-stock", action="store_true",
                    help="skip the parts service (the verdict then says so and does not pass)")
    ap.add_argument("--offline", action="store_true",
                    help="library data from build/easyeda/ only; implies --no-stock")
    args = ap.parse_args()

    cfg = _lib.load_config(args.config)
    cfg_dir = Path(args.config).resolve().parent
    fab = cfg.get("fab") or {}
    jlc = fab.get("jlc") or {}
    if not jlc.get("bom_csv"):
        _lib.fail("no [fab.jlc] bom_csv in board.toml: this board has no assembly "
                  "files to check")
    name = fab.get("name") or (cfg.get("board") or {}).get("name") or Path(args.board).stem
    jdir = cfg_dir / fab.get("out_dir", "fab") / "jlcpcb"
    bom_path, cpl_path = jdir / f"{name}_BOM.csv", jdir / f"{name}_CPL.csv"
    raw_path = cfg_dir / "build" / "CPL.kicad.csv"
    for p in (bom_path, cpl_path, raw_path):
        if not p.exists():
            _lib.fail(f"{p}: not found -- run `make export` first")
    moved_on = _assembly.bom_moved_on(cfg_dir / jlc["bom_csv"], jdir.parent)
    if moved_on:
        _lib.fail(f"{moved_on}: run `make export` first. No verdict written")
    boards = args.boards or int(jlc.get("boards", 5))
    no_stock = args.no_stock or args.offline

    try:
        corrections = _assembly.load_corrections(cfg, cfg_dir)
        (cpl, twice), (raw, _) = _assembly.cpl_rows(cpl_path), _assembly.cpl_rows(raw_path)
    except _assembly.AssemblyConfigError as exc:
        _lib.fail(str(exc))
    say = Findings(cfg)
    board = _boardtext.load_board(args.board)
    names = pin_names(Path(args.netlist), cfg, cfg_dir, Path(args.board).with_suffix(".kicad_sch"))
    back = {r for r, part in board.parts.items() if part.back}
    ignored = _assembly.drop_measured_for_back(corrections, back)
    if ignored:
        log(f"WARNING: {jlc.get('corrections_file')} has rows for bottom-side part(s) "
            f"{ignored}; they are ignored here and by the exporter. `make assembly "
            f"WRITE=1` rewrites the file without them")
    bom = _assembly.bom_lines(bom_path)
    cache = cfg_dir / "build" / "easyeda"

    say.wrong += [f"{ref}: on more than one line of {cpl_path.name}" for ref in twice]
    numbers = {ref: line["lcsc"] for line in bom for ref in line["refs"]}
    wired_to = wiring(names)
    say.wrong += [f"{ref}: in {cpl_path.name}, and on no line of {bom_path.name}"
                  for ref in sorted(cpl.keys() - numbers.keys())]
    drawn = {ref: pads_code(board.parts[ref]) for ref, c in corrections.items() if c.proven and ref in board.parts}
    for ref, why in _assembly.wrong_evidence(cfg, bom, drawn).items():
        say.wrong.append(why)
        del corrections[ref]        # it says nothing of the part that is there now

    # The parts service first: it says what a number is, and how many there are.
    wanted: dict[str, int] = {}
    for line in bom:
        wanted[line["lcsc"]] = wanted.get(line["lcsc"], 0) + len(line["refs"])
    stock_rows: list[dict] = []
    sold: dict[str, dict | None] = {}
    if not no_stock:
        for lcsc in (n for n in wanted if _assembly.LCSC.fullmatch(n)):
            try:
                sold[lcsc] = _fabpart.stock_of(lcsc)
            except OSError as exc:
                _lib.fail(f"could not reach JLC's parts service for {lcsc}: {exc}. "
                          f"No verdict written")

    rows: list[dict] = []
    need: dict[str, dict] = {}
    uncorrected: list[str] = []         # placement FAILs --write-offsets would fix
    unread: list[str] = []              # BOM lines that nothing could be held to
    named: dict[str, tuple] = {}        # by part: the pins compared by name, and those that were not
    counted: list[str] = []             # connectors, whose pins go by number
    for line in bom:
        lcsc, refs = line["lcsc"], line["refs"]
        if not _assembly.LCSC.fullmatch(lcsc):
            say.wrong.append(f"{_few(refs)} ({line['comment']}): "
                             + (f"{lcsc!r} is not an LCSC number (C and digits)" if lcsc else
                                "no LCSC number in the BOM"))
            continue
        try:
            lib = _fabpart.library_part(lcsc, cache, args.offline)
        except OSError as exc:
            _lib.fail(f"could not read JLC's library for {lcsc}: {exc}. Nothing was "
                      f"verified; no verdict written")
        look = check_value(line, lib, sold.get(lcsc), say)
        if look:
            unread.append(look)
        for ref in refs:
            part = board.parts.get(ref)
            if part is None or ref not in cpl or ref not in raw:
                say.wrong.append(f"{ref} {lcsc}: in the BOM but not on the board / in the CPL")
                continue
            corr = corrections.get(ref, _assembly.IDENTITY)
            side = "bottom" if part.back else "top"
            if cpl[ref]["Layer"].strip().lower() != side:
                say.wrong.append(f"{ref} {lcsc}: the CPL has it on the {cpl[ref]['Layer']}, the board "
                                 f"on the {side}")
            theirs = lib["pads"] if lib else []
            if not theirs or not any(p["num"] for p in board_pads(part)):
                if not corr.proven:
                    say.person.append(f"{ref} {lcsc}: no " + (
                        f"numbered pad in our footprint {part.footprint}" if theirs else
                        "footprint in JLC's library") + " -- cannot verify its placement")
                continue
            kicad, got = _at(raw[ref]), _at(cpl[ref])
            turn = (got[2] - kicad[2]) % 360.0
            found = compare(ref, lcsc, part, lib, names, say, turn, corr.reason if corr.proven else "",
                            tuple(r for r, number in numbers.items() if number == lcsc), wired_to)
            status, want = "FAIL", None
            if found:
                if _fabpart.NUMBERED.search(lib["tags"]) and not found["named"]:
                    counted.append(ref)
                else:
                    named[ref] = (found["named"], found["unnamed"])
                status, want = place(ref, lcsc, part.back, lib["name"], found, corr, kicad, got, say)
                if status == "FAIL" and corr.source not in ("proven", "correction"):
                    uncorrected.append(ref)
                if found["open"]:
                    status = "FAIL"
                if not part.back:
                    need[ref] = {"rot": want.rot, "dx": want.dx, "dy": want.dy}
            rows.append({"ref": ref, "lcsc": lcsc, "kicad": part.footprint, "jlc": lib["name"],
                         "pads": [len(board_pads(part)), len(theirs)],
                         "by": found["by"] if found else "-", "need": need.get(ref),
                         "applied_rot": turn, "status": status,
                         "pos_err": round(found["al"]["err"], 3) if found else None})

    # -- stock ---------------------------------------------------------------------
    comments = {line["lcsc"]: line["comment"] for line in bom}
    for lcsc, s in sold.items():
        n = wanted[lcsc]
        stock_rows.append({"lcsc": lcsc, "per_board": n, **(s or {"stock": None})})
        if s is None:
            say.add("stock", f"{lcsc} ({comments[lcsc]}): not in JLC's assembly library", lcsc,
                    [r for r, number in numbers.items() if number == lcsc])
        elif s["stock"] < n * boards:
            text = f"{lcsc} ({comments[lcsc]}): stock {s['stock']}, {boards} boards need {n * boards}"
            why = say.reason("stock", lcsc, [r for r, number in numbers.items() if number == lcsc])
            (say.accepted if why else say.short).append(f"{text} -- {why}" if why else text)
    say.close(numbers, ("stock", "value") if no_stock else ())

    if unread:
        say.notes.append(f"nothing in these lines of the BOM can be held to the part. Compare them by hand: "
                         f"{'; '.join(unread[:12])}" + (f"; and {len(unread) - 12} more" if len(unread) > 12 else ""))
    quiet = [r for r, (did, _) in named.items() if not did and sum(1 for k in names if k[0] == r) > 2]
    some = [f"{r} ({_few(rest)})" for r, (did, rest) in named.items() if did and rest]
    say.notes.append(f"pin names compared on {sum(1 for did, _ in named.values() if did)} of {len(named)} "
                     f"part(s)" + (f", but not every one of {_few(some, 12)}" if some else "")
                     + (f"; not one of {_few(quiet, 12)}, where the names of one side say nothing: check the part "
                        f"number by hand" if quiet else "")
                     + (f". The pins of {_few(counted, 12)} go by number, as those of connectors do: hold the "
                        f"numbers in the maker's drawing to the netlist" if counted else ""))

    # -- report ---------------------------------------------------------------------
    log(f"{'ref':7}{'lcsc':11}{'pads k/j':9}{'by':9}{'need':>6}{'cpl':>6}  {'status':7}"
        f"{'poserr':>7}  jlc footprint")
    for r in rows:
        log(f"{r['ref']:7}{r['lcsc']:11}{str(r['pads'][0]) + '/' + str(r['pads'][1]):9}"
            f"{r['by']:9}{(format(r['need']['rot'], '.0f') if r['need'] else '-'):>6}"
            f"{r['applied_rot']:6.0f}  {r['status']:7}"
            f"{'-' if r['pos_err'] is None else format(r['pos_err'], '.2f'):>7}  {r['jlc']}")
    if stock_rows:
        log(f"\n{'lcsc':11}{'qty/bd':>7}{'stock':>9} {'class':9}{'unit $':>8}  part")
        for s in stock_rows:
            if s["stock"] is None:
                log(f"{s['lcsc']:11}{s['per_board']:7}   NOT IN JLC'S ASSEMBLY LIBRARY")
                continue
            flag = "" if s["stock"] >= s["per_board"] * boards else "  << SHORT"
            unit = s["unit_usd"] if s["unit_usd"] is not None else float("nan")
            log(f"{s['lcsc']:11}{s['per_board']:7}{s['stock']:9} {s['class']:9}"
                f"{unit:8.4f}  {s['part'][:34]}{flag}")
    for n_ in say.notes:
        log(f"note: {n_}")
    for a in say.accepted:
        log(f"accepted: {a}")
    for s_ in say.short:
        log(f"WARNING  not enough in stock: {s_}")
    # What is wrong goes last, where it is read: on a board with parts on both
    # sides a real fault used to sit among dozens of lines saying "not judged".
    for p_ in say.person:
        log(f"PERSON  {p_}")
    if any("bottom-side" in p_ for p_ in say.person):
        log(f"\n{BOTTOM_NOTE}")
    if say.wrong:
        log(f"\n{len(say.wrong)} WRONG:")
    for f_ in say.wrong:
        log(f"FAIL  {f_}")
    if say.example:
        kind, lcsc, finding = say.example
        log("\nWhat stands in brackets is how an entry accepts that finding, once the maker's drawing says that it "
            f"is right.\n  For the first one:\n    [[fab.jlc.accept]]\n    kind = \"{kind}\"\n    lcsc = \"{lcsc}\"\n"
            + (f"    finding = \"{finding}\"\n" if finding else "")
            + "    reason = \"...\"")
    if uncorrected and not args.write_offsets:
        # On a first run this is most of the board: KiCad and JLC draw the
        # common packages a quarter or half turn apart. It is one fix, not
        # one per part.
        log(f"\n{len(uncorrected)} of those are placements the CPL has not been corrected "
            f"for yet. They were MEASURED against JLC's footprints, so the fix is "
            f"mechanical:"
            + ("" if jlc.get("corrections_file") else
               "\n  1. add  corrections_file = \"jlc_offsets.json\"  under [fab.jlc] in board.toml")
            + "\n  " + ("" if jlc.get("corrections_file") else "2. ")
            + "run  make assembly WRITE=1  -- it writes the measured corrections, "
              "re-exports and re-checks.\n  Bottom-side and [[fab.jlc.proven]] parts are "
              "never written; those stay yours to confirm.")

    wrote = None
    if args.write_offsets:
        fname = jlc.get("corrections_file")
        if not fname:
            _lib.fail("--write-offsets: set [fab.jlc] corrections_file = "
                      "\"jlc_offsets.json\" in board.toml first, so the exporter reads "
                      "what this writes")
        keep = rows_to_write(need, corrections, back, jlc.get("rot180") or [])
        wrote = cfg_dir / str(fname)
        _lib.write_text_atomic(wrote, json.dumps(keep, indent=1) + "\n")
        log(f"wrote {len(keep)} placement correction(s) to {wrote} -- re-run `make "
            f"export`, then this check")

    passed = not say.wrong and not say.person and not no_stock
    verdict = {
        "passed": passed,
        "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "boards": boards,
        "stock_checked": not no_stock,
        "bom_sha256": sha(bom_path),
        "cpl_sha256": sha(cpl_path),
        "judged_sha256": judged_sha(board, names, cpl),
        "placements": len(rows),
        "failures": say.wrong,
        "needs_person": say.person,
        "short": say.short,
        "accepted": say.accepted,
        "notes": say.notes,
        "rows": rows,
        "stock": stock_rows,
    }
    (cfg_dir / "build").mkdir(exist_ok=True)
    _lib.write_text_atomic(cfg_dir / "build" / VERDICT, json.dumps(verdict, indent=1) + "\n")
    log(f"\nassembly_check: {len(rows)} placement(s), {len(say.wrong)} wrong, "
        f"{len(say.person)} for a person to confirm, "
        f"{len(say.accepted)} accepted, {len(say.notes)} note(s)"
        + (f", {len(say.short)} SHORT IN STOCK" if say.short else "")
        + ("" if not no_stock else "; STOCK NOT CHECKED -- not a passing verdict")
        + f" -> {'PASS' if passed else 'FAIL'}")
    _lib.emit("assembly_check", passed=passed, placements=len(rows), failures=say.wrong,
              needs_person=say.person, short=say.short, accepted=say.accepted, notes=say.notes,
              boards=boards, stock_checked=not no_stock, wrote_offsets=str(wrote) if wrote else None)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
