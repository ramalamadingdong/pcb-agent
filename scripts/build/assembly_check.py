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
in _fabpart.py. All but the first are kinds of [[fab.jlc.accept]]:

  placement  The rotation and origin offset that land the library footprint on
             ours, pad number for pad number, must be what the CPL says. That
             goes for two pads as well: a battery connector half a turn round
             is on back to front. Parts with an anode and a cathode are paired
             by those names, not by pad number: the library numbers some LEDs
             1 = anode and others 1 = cathode.
  pinout     Every netlist pin has a pad there, pads that lie on each other
             have one number, and the body stands on the same side of them. Of
             a part that works one way round only, both sides say which end is
             which.
  pin_name   The library symbol's pin names against the netlist's PinName
             column, or our own symbol's names where that is empty. A part
             whose library pinout is not the one the netlist was written from
             is the wrong part number.
  lands      Every pad of the part comes down on its pad of ours, the chip size
             is the same, and no pad has under half or over two and a half
             times the area of the fab's. The two are drawn by different hands,
             so closer than that is not asked. Accept one when the part's own
             land drawing is the reason.
  holes      Its locating pegs and its pins go into our holes.
  value      The BOM's Comment against what the number is: 10k on the line of a
             5.1k resistor, 25 V on that of a 16 V capacitor.
  stock      The number is in the assembly library. How many there are, against
             the batch ([fab.jlc] boards, or --boards), is a warning: stock
             changes by the hour, and the board is no worse for it.

Per-board evidence outranks the library. `[[fab.jlc.proven]]` (see
_assembly.py) names a placement that was built correctly on a real order;
the part is still measured and still printed, as `proven:`, and is not
failed for how the library draws, numbers or places it -- the library has been
wrong about parts that were assembled right. `[[fab.jlc.accept]]` does the same
for one kind of finding, with a reason; an entry that matches nothing fails.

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
            [[correction]], [[proven]], [[accept]] kind/ref|lcsc/reason
  [[pin_alias]] ref, pin, lib_pin, skip
  [[libs.symbols]] name, pins
  [parts.<ref>] symbol

Needs the network (and `curl`: JLC's library refuses Python's client).
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _assembly  # noqa: E402
import _boardtext  # noqa: E402
import _fabpart  # noqa: E402
import _lib  # noqa: E402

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


def pin_names(netlist: Path, cfg: dict, schematic: Path | None = None) -> dict[tuple[str, str],
                                                                              tuple[str, str]]:
    """(ref, library pad number) -> (net, pin name), from netlist.csv. Where it
    leaves the name empty, the name our own symbol gives that pin."""
    drawn = _boardtext.symbol_pins(schematic) if schematic else {}
    return {(ref, pad): (r.net, r.name if r.name not in ("", "~") else drawn.get(ref, {}).get(pad, ""))
            for (ref, pad), r in _lib.netlist_pads(netlist, cfg).items()}


def board_pads(part: _boardtext.Part) -> list[dict]:
    """Our footprint's copper pads, footprint frame, mm, Y up, each at the centre
    of its copper. A bottom-side part's are as seen from the top. A pad without a
    number carries nothing; it is there for a tab of the part to stand on."""
    return [{"num": p.number, "x": (p.centre or (p.x, p.y))[0],
             "y": -(p.centre or (p.x, p.y))[1], "w": p.w, "h": p.h, "net": p.net,
             "custom": p.custom, "hole": p.hole}
            for p in part.pads if p.copper]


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
        pins = sorted((num, name) for (r, num), (_net, name) in names.items() if r == ref)
        pegs = sorted(tuple(round(v, 4) for v in h) for h in board_holes(part))
        body = [round(v, 3) for v in board_body(part) or ()]
        out.append([ref, part.back, pads, pins, pegs, body])
    return hashlib.sha256(json.dumps(out).encode()).hexdigest()


# ---- what was found -------------------------------------------------------------------

class Findings:
    """What is wrong, what a person has to look at, what was accepted with a
    reason and is said all the same, and what is only worth saying."""

    def __init__(self, cfg: dict) -> None:
        self.wrong: list[str] = []
        self.person: list[str] = []     # not wrong as far as can be told; nothing here can tell
        self.accepted: list[str] = []
        self.short: list[str] = []      # not enough in stock
        self.notes: list[str] = []
        self.entries = []               # [[fab.jlc.accept]]
        for e in ((cfg.get("fab") or {}).get("jlc") or {}).get("accept") or []:
            kind = str(e.get("kind") or "").strip()
            key = str(e.get("ref") or e.get("lcsc") or "").strip()
            if not key:
                _lib.fail(f"[[fab.jlc.accept]] {kind} names no part: give a ref or an lcsc")
            if not str(e.get("reason") or "").strip():
                _lib.fail(f"[[fab.jlc.accept]] {kind} {key} has no reason")
            self.entries.append({"kind": kind, "key": key, "reason": str(e["reason"]), "used": False})

    def reason(self, kind: str, *keys: str) -> str | None:
        """Why this is fine, when an entry says so."""
        for e in self.entries:
            if e["kind"] == kind and e["key"] in keys:
                e["used"] = True
                return e["reason"]
        return None

    def add(self, kind: str, msg: str, *keys: str) -> bool:
        """A fault, unless an entry explains it. True when one does."""
        why = self.reason(kind, *keys)
        if why:
            self.accepted.append(f"{msg} -- {why}")
        else:
            self.wrong.append(msg)
        return bool(why)

    def stale(self, unasked: tuple[str, ...] = ()) -> None:
        """Entries that match nothing are wrong: they are waiting to hide the
        next fault. Those about stock are not, it comes and goes."""
        for e in self.entries:
            if e["used"] or e["kind"] in unasked:
                continue
            said = f"[[fab.jlc.accept]] {e['kind']} {e['key']} matched nothing"
            if e["kind"] == "stock":
                self.notes.append(f"{said} today")
            else:
                self.wrong.append(f"{said} -- remove the stale entry")


# ---- one part --------------------------------------------------------------------------

def compare(ref: str, lcsc: str, part: _boardtext.Part, lib: dict, names: dict, say: Findings,
            proven: str = "") -> dict | None:
    """Hold one part to the library's. Returns what its placement is judged by:
    {"al": the alignment, "by", "turns": [the corrections that land it], "named":
    how many pin names were compared}. None when it does not go on our footprint
    and nobody accepted that: there is no right rotation to ask for then.

    `proven` is the reason of its [[fab.jlc.proven]] entry. A board that was
    built right outranks the library about how the part is drawn, numbered and
    placed. Its value, its pin names and the size of its pads are judged as ever.
    """
    jlc, own = lib["name"], part.footprint.rpartition(":")[2]

    def wrong(kind: str, msg: str, place: bool = False) -> bool:
        msg = f"{ref} {lcsc}: {msg}"
        if place and proven:
            say.accepted.append(f"proven: {msg} -- {proven}")
            return True
        return say.add(kind, msg, ref, lcsc)

    kp, ep = board_pads(part), lib["pads"]
    ours = {num: name for (r, num), (_net, name) in names.items() if r == ref}
    knums, enums = {p["num"] for p in kp if p["num"]}, _fabpart.library_numbers(ep)

    # -- pad numbers -------------------------------------------------------
    wired = knums & ours.keys()
    mech = {n for n in wired - enums if _MECHANICAL.match(n)}
    if mech:
        say.notes.append(f"{ref}: mechanical pad(s) {_few(sorted(mech))} are numbered differently in "
                         f"JLC's {jlc}; not compared")
        wired -= mech
    if wired - enums:
        wrong("pinout", f"netlist pins {_few(sorted(wired - enums))} have no pad in JLC's footprint "
              f"{jlc} (pads {_few(sorted(enums), 12)})")
    elif knums != enums:
        say.notes.append(f"{ref}: pad numbers differ from JLC's {jlc} (ours only "
                         f"{sorted(knums - enums)}, theirs only {sorted(enums - knums)}); every "
                         f"netlist pin is present")

    # -- which end is which, or what the pins are called ---------------------
    signal = {n for n in knums if not _MECHANICAL.match(n)}
    mine = _fabpart.ends({n: ours.get(n, "") for n in signal})
    its = _fabpart.ends({p["num"]: lib["names"].get(p["num"], "") for p in ep if p["num"]})
    named = 0
    if mine and its:
        # Paired by these from here on, so another pad NUMBER is not a fault.
        kp = [dict(p, num=mine.get(p["num"], p["num"])) for p in kp]
        ep = [dict(p, num=its.get(p["num"], p["num"])) for p in ep]
        named = 2
    elif len(signal) == 2 and _fabpart.EITHER_WAY.search(jlc):
        say.notes.append(f"{ref}: goes on either way round by JLC's {jlc}; its pin names are not compared")
    elif ((mine or its and len(signal) == 2
           or len(signal) == 2 and _fabpart.POLARISED.search(lib["tags"]))
          and not _fabpart.NUMBERED.search(lib["tags"])):
        silent = [who for who, told in (("netlist.csv", mine), (f"JLC's {jlc}", its)) if not told]
        wrong("pinout", f"it works one way round only, and {' and '.join(silent)} "
              f"{'does' if len(silent) == 1 else 'do'} not say which end is which. "
              + ("Name its pins A and K there" if its else
                 "Compare the mark on the part's drawing with JLC's preview; that is the reason to "
                 "accept it with"))
    else:
        odd, named = _fabpart.wrong_names({n: ours[n] for n in wired}, lib["names"])
        if odd:
            wrong("pin_name", f"pin names disagree with JLC's symbol ({_few(odd)})")

    # -- does it go on, and which way round ------------------------------------
    pegs, body = board_holes(part), board_body(part)

    def lay(by_place: bool) -> dict:
        return _fabpart.align(kp, ep, pegs, lib["holes"], part.back, by_place, body, lib["body"])

    al = lay(False)
    fab = al["placed"]
    if al["by"] == "number" and (al["away"] or al["loose"] or not al["fits"]):
        other = lay(True)
        order = _fabpart.renumbered(kp, other["placed"])
        if (order and other["fits"] and not other["away"] and not other["loose"]
                and (al["crossed"] or al["away"] or al["loose"] or al["theta"] not in other["at"])):
            if not wrong("pinout", f"JLC's {jlc} is our footprint with the pads numbered in another "
                         f"order ({_few(order, 4)}). Either this is not the part the netlist was "
                         f"written for, or the library counts from the other end: the maker's "
                         f"drawing says which", place=True):
                return None
            al, fab = other, _fabpart.as_ours(kp, other["placed"])
    if not al["fits"] and not wrong("lands", f"JLC's {jlc} does not go on our {own}: "
                                    f"{_few(al['crossed'] + al['missed'], 4)}. It is another package, "
                                    f"or another part number", place=True):
        return None
    if al["away"] and not wrong("pinout", f"the body of JLC's {jlc} stands on the other side of the "
                                f"pads than that of our {own}: one of the two is numbered from the "
                                f"other end", place=True):
        return None

    # -- holes and pads ----------------------------------------------------------
    if al["loose"]:
        wrong("holes", f"{_few(al['loose'], 3)} ({jlc}): the part does not sit. Check the land "
              f"drawing", place=True)
    elif al["hole_shift"] > ORIGIN_DEADBAND_MM:
        say.notes.append(f"{ref}: placed by its locating holes; its pads alone would have put it "
                         f"{al['hole_shift']:.2f} mm away")
    if len(pegs) > len(lib["holes"]):
        say.notes.append(f"{ref}: {own} has {len(pegs)} locating hole(s), JLC's {jlc} "
                         f"{len(lib['holes'])}")
    tight = _fabpart.pin_holes(kp, fab)
    if tight:
        wrong("holes", f"{_few(tight, 4)} ({jlc}): the pins do not go in. Check the drawing")
    size, theirs = _fabpart.chip_size(own), _fabpart.chip_size(jlc)
    sizes = _fabpart.land_sizes(kp, fab, 0)
    if size and theirs and size != theirs:
        wrong("lands", f"the number is a {theirs} part ({jlc}), our land is for {size} ({own})")
    elif sizes:
        wrong("lands", f"pad size out of proportion to JLC's {jlc}: {_few(sizes, 4)}. Check the land "
              f"drawing")
    elif al["fits"] and al["err"] > LAND_WARN_MM:
        say.notes.append(f"{ref}: pad centres differ from JLC's {jlc} by up to {al['err']:.2f} mm once "
                         f"aligned -- compare the lands")

    turns = []
    for theta, (x, y) in sorted(al["at"].items()):
        near = math.hypot(x, y) <= ORIGIN_DEADBAND_MM
        turns.append(_assembly.Correction(rot=float(theta), dx=0.0 if near else round(x, 3) + 0.0,
                                          dy=0.0 if near else round(y, 3) + 0.0))
    if len(turns) > 1:
        say.notes.append(f"{ref}: JLC's {jlc} goes on ours at "
                         f"{' or '.join(f'+{c.rot:g}' for c in turns)} degrees, and nothing in it says "
                         f"which")
    return {"al": al, "by": "polarity" if mine and its else al["by"], "turns": turns, "named": named}


def check_value(line: dict, lib: dict | None, sold: dict | None, say: Findings) -> str | None:
    """The BOM's words against what the number is. Returns what a person has to
    compare, where neither says a value that could be."""
    says = {**((lib or {}).get("says") or {}), **((sold or {}).get("says") or {})}
    part = (sold or {}).get("part") or (lib or {}).get("part") or ""
    who = f"{_few(line['refs'], 4)} {line['lcsc']}"
    compared, clash = _fabpart.value_of(line["comment"], says)
    if clash is None and not compared:
        same = _fabpart.same_part(line["comment"], part)
        if same is None:
            return f"{who} {line['comment']!r} is {part or 'unknown to JLC'}"
        if same is False:
            clash = f"the BOM says {line['comment']!r}"
    if clash:
        say.add("value", f"{who}: {clash}, and the number is {part}", line["lcsc"], *line["refs"])
    return None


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
    return (abs((a.rot - b.rot + 180.0) % 360.0 - 180.0) < 0.01
            and math.hypot(a.dx - b.dx, a.dy - b.dy) < POS_TOL_MM)


def _said(c: _assembly.Correction) -> str:
    return f"+{c.rot:g} ({c.dx:+.3f},{c.dy:+.3f})"


def place(ref: str, lcsc: str, back: bool, jlc: str, found: dict, corr: _assembly.Correction,
          kicad: tuple, got: tuple, say: Findings) -> tuple[str, _assembly.Correction]:
    """(status, the correction it needs) of one line of the CPL. `kicad` is where
    KiCad has the part, `got` what the CPL says, each (x, y, rotation).

    Where the footprint goes on more than one way, the turn that the corrections
    ask for now is as good as any."""
    want = next((t for t in found["turns"] if _same(t, corr)), found["turns"][0])

    def meets(c: _assembly.Correction) -> bool:
        x, y, rot = _assembly.apply(*kicad, c)
        return _same(_assembly.Correction(got[2], got[0], got[1]), _assembly.Correction(rot, x, y))

    if back and not corr.proven:
        x, y, _rot = _assembly.apply(*kicad, want)
        say.person.append(
            f"{ref} {lcsc}: bottom-side part, not judged. By the pads JLC's origin belongs at "
            f"({x:.3f},{y:.3f}) seen from the top; the CPL has it "
            f"{math.hypot(got[0] - x, got[1] - y):.2f} mm from there. For the website preview the "
            f"angle would be {preview_angle_below(kicad[2], want.rot):g}; the CPL says {got[2]:g}")
        return "person", want
    if corr.proven:
        if not meets(corr):
            say.wrong.append(f"{ref} {lcsc}: [[fab.jlc.proven]] says {_said(corr)} but the CPL has "
                             f"+{(got[2] - kicad[2]) % 360.0:g} -- re-run `make export`")
            return "FAIL", want
        if not _same(want, corr):
            say.accepted.append(f"proven: {ref} {lcsc} kept at {_said(corr)}; JLC's library {jlc} "
                                f"asks for {_said(want)} -- {corr.reason}")
        return "proven", want
    if any(meets(t) for t in found["turns"]):
        return "ok", want
    x, y, _rot = _assembly.apply(*kicad, want)
    by_hand = ("; the [[fab.jlc.correction]] entry says otherwise, and WRITE=1 does not touch it"
               if corr.source == "correction" and not _same(corr, want) else "")
    say.wrong.append(f"{ref} {lcsc}: CPL has +{(got[2] - kicad[2]) % 360.0:g} deg at "
                     f"({got[0]:.3f},{got[1]:.3f}); JLC's footprint {jlc} needs +{want.rot:g} deg, origin "
                     f"({want.dx:+.3f},{want.dy:+.3f}) -> ({x:.3f},{y:.3f}){by_hand}")
    return "FAIL", want


def rows_to_write(need: dict, corrections: dict, back: set[str], rot180=()) -> dict:
    """The corrections_file: every measured placement that needs moving, but
    never a bottom-side part, a proven one, or one corrected by hand. A part in
    `rot180` that needs no turn gets a row of zeros, or that list would turn it."""
    out = {}
    for r, v in sorted(need.items()):
        moved = v["rot"] or math.hypot(v["dx"], v["dy"]) > ORIGIN_DEADBAND_MM
        if (r not in back and (moved or r in rot180)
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
    boards = args.boards or int(jlc.get("boards", 5))
    no_stock = args.no_stock or args.offline

    try:
        corrections = _assembly.load_corrections(cfg, cfg_dir)
    except _assembly.AssemblyConfigError as exc:
        _lib.fail(str(exc))
    say = Findings(cfg)
    board = _boardtext.load_board(args.board)
    names = pin_names(Path(args.netlist), cfg, Path(args.board).with_suffix(".kicad_sch"))
    back = {r for r, part in board.parts.items() if part.back}
    ignored = _assembly.drop_measured_for_back(corrections, back)
    if ignored:
        log(f"WARNING: {jlc.get('corrections_file')} has rows for bottom-side part(s) "
            f"{ignored}; they are ignored here and by the exporter. `make assembly "
            f"WRITE=1` rewrites the file without them")
    bom = _assembly.bom_lines(bom_path)
    (cpl, twice), (raw, _) = _assembly.cpl_rows(cpl_path), _assembly.cpl_rows(raw_path)
    cache = cfg_dir / "build" / "easyeda"

    say.wrong += [f"{ref}: on more than one line of {cpl_path.name}" for ref in twice]
    listed = {ref for line in bom for ref in line["refs"]}
    say.wrong += [f"{ref}: in {cpl_path.name}, and on no line of {bom_path.name}"
                  for ref in sorted(cpl.keys() - listed)]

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
    unread: list[str] = []              # BOM lines with no value to compare
    named: dict[str, int] = {}          # pin names compared, by part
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
            found = compare(ref, lcsc, part, lib, names, say, corr.reason if corr.proven else "")
            kicad, got = _at(raw[ref]), _at(cpl[ref])
            status, want = "FAIL", None
            if found:
                named[ref] = found["named"] if not _fabpart.NUMBERED.search(lib["tags"]) else 1
                status, want = place(ref, lcsc, part.back, lib["name"], found, corr, kicad, got, say)
                if status == "FAIL" and corr.source not in ("proven", "correction"):
                    uncorrected.append(ref)
                if not part.back:
                    need[ref] = {"rot": want.rot, "dx": want.dx, "dy": want.dy}
            rows.append({"ref": ref, "lcsc": lcsc, "kicad": part.footprint, "jlc": lib["name"],
                         "pads": [len(board_pads(part)), len(theirs)],
                         "by": found["by"] if found else "-", "need": need.get(ref),
                         "applied_rot": (got[2] - kicad[2]) % 360.0, "status": status,
                         "pos_err": round(found["al"]["err"], 3) if found else None,
                         "dsize": round(found["al"]["dsize"], 3) if found else None})

    # -- stock ---------------------------------------------------------------------
    comments = {line["lcsc"]: line["comment"] for line in bom}
    for lcsc, s in sold.items():
        n = wanted[lcsc]
        stock_rows.append({"lcsc": lcsc, "per_board": n, **(s or {"stock": None})})
        if s is None:
            say.add("stock", f"{lcsc} ({comments[lcsc]}): not in JLC's assembly library", lcsc)
        elif s["stock"] < n * boards:
            text = f"{lcsc} ({comments[lcsc]}): stock {s['stock']}, {boards} boards need {n * boards}"
            why = say.reason("stock", lcsc)
            (say.accepted if why else say.short).append(f"{text} -- {why}" if why else text)
    say.stale(("stock", "value") if no_stock else ())

    if unread:
        say.notes.append(f"the BOM gives no value to compare for {_few(unread, 12)}")
    quiet = [r for r, n in named.items() if not n and sum(1 for k in names if k[0] == r) > 2]
    say.notes.append(f"pin names compared on {sum(1 for n in named.values() if n)} of {len(named)} "
                     f"part(s)" + (f"; {_few(quiet, 12)} have three pins or more and names on one side "
                                   f"at most: check the part number by hand" if quiet else ""))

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
