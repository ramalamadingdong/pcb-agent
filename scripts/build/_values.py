"""What a line of a BOM says its part is: the value, or the maker's number.

A person writes `4k7`, `4,7 kOhm` or `472` for one resistor. This reads such a
line in every sense it can have and holds it to what the fab sells under the
number. Two passes read the same column: generate_schematic.py prints the value
beside the part, assembly_check.py compares it.

What is read as a value:

  a number with its unit       100nF   4.7 uF   10kOhm   0,1uF   16 MHz   50VDC
  a letter for the point       4k7   2u2   4R7   R05   6V3
  a number with its prefix     10K   100n   1M
  the maker's code             104   475K   1002   4R7M        (pF, ohm or uH)
  a number alone               100      (of a resistor: its ohms, or its code)

`@100MHz` is how something was measured, `x4` how many there are, `1%` how
exact it is, and `0603` a size. None of them is the value.
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass

# Chip sizes in hundredths of an inch, as KiCad's library and the fab's name
# them, and the names some of them have in tenths of a millimetre.
CHIP_SIZES = frozenset("""01005 0201 0306 0402 0504 0508 0603 0612 0805 0815 1008 1020 1206 1210 1218 1225
    1806 1808 1812 1825 2010 2114 2220 2225 2512 2728 2816 2920 3220 3640 4020""".split())
_METRIC = frozenset("""1005 1220 1310 1608 1632 2012 2038 2520 2550 3216 3225 3246 3264 3652 4516 4520 4532
    4564 5025 5650 5664 5750 6332 7142 7451 8050 9110""".split())

# What a letter before a unit means there. Nobody writes `12mhz` for
# millihertz or `1MH` for a megahenry; of an ohm, `m` and `M` are two things.
_PICO_NANO_MICRO = {"p": 1e-12, "P": 1e-12, "n": 1e-9, "N": 1e-9, "u": 1e-6, "U": 1e-6}
_KILO, _MEGA = {"k": 1e3, "K": 1e3}, {"M": 1e6, "MEG": 1e6}
_SIZE = {"ohm": {"u": 1e-6, "m": 1e-3, **_KILO, **_MEGA, "G": 1e9}, "F": {**_PICO_NANO_MICRO, "m": 1e-3},
         "H": {**_PICO_NANO_MICRO, "m": 1e-3, "M": 1e-3}, "Hz": {**_KILO, **_MEGA, "m": 1e6, "G": 1e9, "g": 1e9},
         "V": {"m": 1e-3, **_KILO}, "": {"u": 1e-6, "m": 1e-3, **_KILO}}
# What a number can be of that has the letter and no unit.
_OPEN = {**dict.fromkeys("pPnNuU", ("F", "H")), "m": ("ohm", "F", "H"),
         **dict.fromkeys(("k", "K", "M", "MEG", "G"), ("ohm", "Hz"))}
_UNIT = {"Ω": "ohm", "OHM": "ohm", "OHMS": "ohm", "R": "ohm", "F": "F", "H": "H", "HZ": "Hz",
         "V": "V", "VDC": "V", "VAC": "V", "A": "", "W": ""}
# What a part can be of. Where a line has several, the first of these is what
# the part is and the others are about it: `10uH 3A 45mR` is a coil.
VALUES = ("H", "Hz", "F", "ohm")

_START = r"(?<![A-Za-z0-9.])"
# No letter and no digit follows a value, but for the volts of `100nF50V`.
_END = r"(?:(?!\.?[A-Za-z0-9])|(?=\d+(?:\.\d+)?\s?V(?![A-Za-z0-9])))"
_HEAD = re.compile(rf"{_START}(?=\.?\d|[Rr]\d)")
_PLAIN = re.compile(rf"{_START}(?P<num>[1-9]\d{{0,2}}(?:,\d{{3}})+(?!\d)|\d+(?:\.\d+)?|\.\d+)"
                    rf"(?P<gap>\s?)(?P<pre>[pPnNuUmMkKgG]|[Mm][Ee][Gg])?"
                    rf"(?:\s?(?P<word>(?i:ohms?|Ω))|(?P<unit>(?i:Hz|VDC|VAC|[RFHVAW])))?{_END}")
_POINT = re.compile(rf"{_START}(?P<whole>\d{{0,4}})(?P<by>[RrkKMmuUnNpPVvΩ])(?P<part>\d{{1,4}})(?!\d)"
                    rf"(?:(?P<unit>(?i:ohms?|Ω|F|Hz?))|(?P<tol>[BCDGJKM]))?{_END}")
_CODE = re.compile(rf"{_START}(?P<head>[1-9]\d{{1,2}})(?P<zeros>\d)(?P<tol>[BCDFGJKMZ])?{_END}")

# What is no value, and is blanked out first, so that the rest stays where it was.
_NOISE = [re.compile(p, re.I) for p in (
    r"@\s*[^\s,;)]+",                                       # 600R@100MHz
    r"\d+/\d+\s?W(?:atts?)?(?![A-Za-z0-9])",                # 1/4W
    r"\+\s?\d+(?:\.\d+)?\s?/\s?-\s?\d+(?:\.\d+)?\s?%",      # +80/-20%
    r"(?:\+/-|[±+\-])?\s?\d+(?:\.\d+)?\s?%",                # 1%
    r"(?<![A-Za-z0-9.])\d{1,2}\s?[x×*]\s?(?=\d)",           # 4x10k
    r"(?<=[A-Za-z0-9Ω])\s?[x×*]\s?\d{1,2}(?![A-Za-z0-9.])",  # 10k x4
)]


@dataclass(frozen=True)
class Said:
    """One value of a line. `means` is what it comes to, by unit: one that names
    no unit has several. "" is the unit of amperes and watts, which say nothing
    here."""
    text: str
    start: int
    means: dict[str, tuple[float, ...]]
    sure: bool = True           # cannot be a name: `1N4148` could be 1.4 nF
    alone: bool = False         # a number and nothing else


def normal(text: str) -> str:
    """One spelling for each sign. The ohm and the micro have two each."""
    return unicodedata.normalize("NFKC", text or "").replace("μ", "u")


def _with_points(text: str) -> str:
    """`4,7uF` as `4.7uF`. The comma of `100,1%` or `100,50V` parts two numbers,
    and that of `1,000` parts nothing."""
    def point(m: re.Match) -> str:
        whole, part = m.groups()
        behind = text[m.end():].lstrip()[:1].upper()
        if behind == "%" or (len(part) > 2 and whole != "0") or (len(part) == 2 and behind == "V"):
            return m[0]
        return f"{whole}.{part}"
    return re.sub(r"(?<![A-Za-z0-9.])(0|[1-9]\d{0,2}),(\d+)(?![\d,])", point, text)


def _pointed(m: re.Match) -> tuple[dict, bool]:
    """What `4k7` or `4R7` comes to, and whether it cannot be a name. R1 is a
    name, R0603 is a size, R05 is a value."""
    by, unit, size = m["by"], _UNIT.get((m["unit"] or "").upper()), m["part"] in CHIP_SIZES
    if not m["whole"] and (len(m["part"]) < 2 or size):
        return {}, False
    value = float(f"{m['whole'] or 0}.{m['part']}")
    if by in "Vv":
        return ({} if unit or m["tol"] else {"V": (value,)}), False
    if by in "RrΩ":                 # the marking of a coil is in uH, of a capacitor in pF
        return ({"ohm": (value,)} if unit == "ohm" else {} if unit in ("H", "Hz") else
                {"ohm": (value,), "H": (value * 1e-6,), "F": (value * 1e-12,)}), True
    if m["tol"] and by not in "kKM":
        return {}, False
    units = [unit] if unit else _OPEN[by]
    return {u: (value * _SIZE[u][by],) for u in units if by in _SIZE[u]}, bool(unit) or by not in "PNU"


def _plain(m: re.Match) -> tuple[dict, bool]:
    """The same of a number with its unit or its prefix, or alone."""
    pre, unit = m["pre"] or "", _UNIT.get((m["word"] or m["unit"] or "").upper())
    pre = pre.upper() if len(pre) == 3 else pre
    value = float(m["num"].replace(",", ""))
    if unit is not None:
        return ({unit: (value * _SIZE[unit].get(pre, 1.0),)} if not pre or pre in _SIZE[unit] else {}), True
    if not pre:
        return {"ohm": (value,)}, False
    if m["gap"] and pre not in _KILO | _MEGA:
        return {}, False
    return {u: (value * _SIZE[u][pre],) for u in _OPEN[pre] if pre in _SIZE[u]}, pre not in "PNUm"


def _coded(m: re.Match) -> dict:
    """A maker's code: `104` is 10 and four zeros, in pF, ohm or uH. `1002`, with
    one digit more, is a resistor's. `100K` is 10 pF to a capacitor, ten per
    cent, and no code to a resistor, whose tolerances have other letters."""
    head, zeros, tol = int(m["head"]), int(m["zeros"]), m["tol"] or "-"
    small = head * 10.0 ** (zeros if zeros < 8 else zeros - 10)         # 109 is 1 pF
    return {**({} if tol in "KMZ" else {"ohm": (head * 10.0 ** zeros,)}),
            **({"F": (small * 1e-12,), "H": (small * 1e-6,)} if head < 100 else {})}


def _scan(text: str) -> tuple[list[Said], str]:
    """The values written in a line, in their order, and the line without them."""
    line = _with_points(normal(text))
    for noise in _NOISE:
        line = noise.sub(lambda m: " " * len(m[0]), line)
    out: list[Said] = []
    at = 0
    while found := _HEAD.search(line, at):
        at = found.start()
        got, alone = _POINT.match(line, at), False
        means, sure = _pointed(got) if got else ({}, False)
        if not means:
            plain, code = _PLAIN.match(line, at), _CODE.match(line, at)
            got = max((m for m in (plain, code) if m), key=lambda m: m.end(), default=None)
            alone = plain is not None and got is plain and not (plain["pre"] or plain["word"] or plain["unit"])
            if got is None or alone and (got[0] in CHIP_SIZES | _METRIC or re.match(r"0\d\d", got[0])):
                at += 1
                continue
            means, sure = _plain(plain) if plain else ({}, False)
            for unit, values in (_coded(code) if code else {}).items():
                means[unit] = (*means.get(unit, ()), *values)
        if not means:
            at += 1
            continue
        out.append(Said(got[0].strip(), at, means, sure, alone))
        line = line[:at] + " " * len(got[0]) + line[got.end():]
    return out, line


def read(text: str) -> list[Said]:
    """The values written in a line, in their order."""
    return _scan(text)[0]


def written(value: float, unit: str) -> str:
    for letter, size in (("G", 1e9), ("M", 1e6), ("k", 1e3), ("", 1.0), ("m", 1e-3), ("u", 1e-6),
                         ("n", 1e-9), ("p", 1e-12)):
        if value >= size * 0.9995:
            return f"{value / size:.5g} {letter}{unit}"
    return f"{value:g} {unit}"


# ---- against the part ------------------------------------------------------------------

@dataclass(frozen=True)
class Sold:
    """What the fab sells under a number."""
    number: str = ""            # the maker's
    unit: str = ""              # one of VALUES, "" for a part that has no value
    value: float = 0.0
    volts: float = 0.0          # what a capacitor stands, 0 when nobody says
    filed: bool = False         # the library files it under the parts of that unit


def _by_value(comment: str, sold: Sold) -> tuple[bool | None, str]:
    said, rest = _scan(comment)

    def same(s: Said) -> bool:
        return any(math.isclose(v, sold.value, rel_tol=0.01, abs_tol=1e-15) for v in s.means[sold.unit])

    def other(s: Said) -> tuple[bool, str]:
        return False, f"the BOM says {s.text}, the part is {written(sold.value, sold.unit)}"

    ranked = sorted((min(VALUES.index(u) for u in s.means if u in VALUES), s.start, s)
                    for s in said if s.sure and not s.means.keys().isdisjoint(VALUES))
    main = {u for rank, _at, s in ranked if rank == ranked[0][0] for u in s.means}
    if "Hz" in main:
        main.add("ohm")         # a bead's, whose megahertz are how it was measured
    if main and sold.unit not in main:
        return other(ranked[0][2]) if sold.filed else (None, "")
    mine = [s for s in said if sold.unit in s.means]
    clear = [s for s in mine if not s.alone]
    if clear:
        if same(clear[0]):
            return True, ""
        # Of two resistances in one line the second may be the part's own.
        return (None, "") if any(same(s) for s in clear) else other(clear[0])
    if any(same(s) for s in mine):
        return True, ""
    if mine and sold.unit == "ohm" and not re.search(r"[A-Za-z]", rest):
        return other(mine[0])
    return None, ""


def _bare(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", text.upper())


# Words with a digit that say nothing about which part it is: a package, a count
# of pins, a size.
_ASIDE = re.compile(r"(?i:(?:[HTVMLQSW]*S?OP|SOIC|SOJ|SO|SOT|SOD|TO|DIP|SIP|[A-Z]*QF[NP]|[A-Z]*DFN|[A-Z]*SON|"
                    r"[A-Z]*BGA|LGA|CASE|SMD|THT)-?\d.*|[RCLD]?\d{4,5}|\d+(?:pins?|p|pos|ways?|ch|bit|mm|mil)|"
                    r"\d+(?:\.\d+)?(?:[x×*]\d+(?:\.\d+)?)+(?:mm)?|P\d+(?:\.\d+)?(?:mm)?)")


def _is_name(word: str) -> bool:
    """A word that can be a maker's number: letters and digits, and no value."""
    bare = _bare(word)
    return (len(bare) > 3 and bool(re.search(r"[A-Z]", bare)) and bool(re.search(r"\d", bare))
            and not _ASIDE.fullmatch(word) and not any(s.sure and s.text == word for s in read(word)))


def _names(word: str, number: str) -> bool:
    """Is a name the maker's number, or what it begins with, with all its pieces in
    their order: LM1117-3.3 is LM1117MPX-3.3/NOPB. An `x` at the end stands for
    whatever is there, and the R or T at the end is the size of the reel."""
    word = re.sub(r"(?<=[A-Z0-9])x+$", "", word)
    whole, pieces = _bare(word), [_bare(p) for p in re.split(r"[^A-Za-z0-9.]+", word)]
    if whole in number or whole[:-1] == number[:-1] and {whole[-1:], number[-1:]} == {"R", "T"}:
        return True
    if len(pieces[0]) < 4:
        return False
    for piece in pieces:
        _before, there, number = number.partition(re.sub(r"(?<=\d)V$", "", piece))
        if not there:
            return False
    return True


def _relative(word: str, number: str) -> bool:
    """Another part of the same family, the usual slip in a number: SS54 for
    SS34, BSS123 for BSS138, BAT54S for BAT54C."""
    word = re.sub(r"(?<=[A-Z0-9])x+$", "", word)
    one, two = (re.findall(r"[A-Z]+|\d+", t.upper()) for t in (word, number))
    alike = 0
    while alike < min(len(one), len(two)) and one[alike] == two[alike]:
        alike += 1
    if not any(run.isalpha() for run in one[:alike]):
        return False
    if all(runs[alike:] and runs[alike].isdigit() for runs in (one, two)):
        return True
    return 0 < sum(x != y for x, y in zip(_bare(word), _bare(number))) <= 2


def same_part(comment: str, number: str) -> bool | None:
    """Does a BOM line name this part? True: `TPS54331` for TPS54331DDAR. False: a
    relative of it. None: it names nothing like it, or says more than the number
    does: `AMS1117 5.0V` for AMS1117-3.3."""
    line, theirs = normal(comment), _bare(number)
    if not theirs or not _bare(line):
        return None
    words = [w for w in re.split(r"[\s,;()]+", line) if _bare(w)]
    # The whole number, in a word or in several: BAS40S does not name a BAS40.
    if any(theirs == "".join(map(_bare, words[i:j])) for j in range(1, len(words) + 1) for i in range(j)):
        return True
    names = [w for w in words if _is_name(w)]
    hit = next((w for w in names if _names(w, theirs)), None)
    if hit is None:
        return False if any(_relative(w, number) for w in names) else None
    family = _bare(re.split(r"[^A-Za-z0-9.]+", hit)[0])
    rest = theirs.partition(family)[2]
    for w in words:
        volts = next((s for s in read(w) if "V" in s.means), None)
        if volts:                       # 3.3V is 33 or 3V3 in a regulator's number, or its family ends in it
            forms = {_bare(volts.text), *(_bare(f"{volts.means['V'][0]:{f}}") for f in ("g", ".1f"))}
            if not any(f in rest or family.endswith(f) for f in forms):
                return None
        elif (w != hit and re.search(r"\d", w) and re.search(r"[A-Z]", w) and not _ASIDE.fullmatch(w)
              and not read(w) and _bare(w) not in rest or w.upper() == "ADJ" and "ADJ" not in rest):
            return None
    return True


def agrees(comment: str, sold: Sold) -> tuple[bool | None, str]:
    """(is this line about that part, what it says instead). None where nothing in
    the line can tell."""
    told, why = _by_value(comment, sold) if sold.unit else (None, "")
    volts = max((v for s in read(comment) for v in s.means.get("V", ())), default=0.0)
    if told is not False and sold.unit == "F" and 0 < sold.volts * 1.001 < volts:
        return False, f"the BOM says {volts:g} V, the part is rated {sold.volts:g} V"
    if told is None:
        told = same_part(comment, sold.number)
        why = f"the BOM says {comment!r}" if told is False else ""
    return told, why
