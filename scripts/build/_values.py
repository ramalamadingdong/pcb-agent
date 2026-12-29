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

`@100MHz` is how something was measured (`@50V` is what it stands), `x4` how many
there are, `1%` how exact it is, and `0603` a size. None of them is the value.
"""

from __future__ import annotations

import functools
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
         **dict.fromkeys(("V", "VDC", "VAC", "VW", "WV", "WVDC", "WVAC", "VOLT", "VOLTS"), "V"), "A": "", "W": ""}
# What a part can be of. Where a line has several, the first of these is what
# the part is and the others are about it: `10uH 3A 45mR` is a coil.
VALUES = ("H", "Hz", "F", "ohm")

_START = r"(?<![A-Za-z0-9.])"
# No letter and no digit follows a value, but for the volts of `100nF50V`.
_END = r"(?:(?!\.?[A-Za-z0-9])|(?=\d+(?:\.\d+)?\s?V(?![A-Za-z0-9])))"
_HEAD = re.compile(rf"{_START}(?=\.?\d|[Rr]\d)")
_PLAIN = re.compile(rf"{_START}(?P<num>[1-9]\d{{0,2}}(?:,\d{{3}})+(?!\d)|\d+(?:\.\d+)?|\.\d+)"
                    rf"(?P<gap>\s?)(?P<pre>[pPnNuUmMkKgG]|[Mm][Ee][Gg])?"
                    rf"(?:\s?(?P<word>(?i:ohms?|Ω))|(?P<unit>(?i:Hz|volts?|VW|W?V(?:DC|AC)?|[RFHAW])))?{_END}")
_POINT = re.compile(rf"{_START}(?P<whole>\d{{0,4}})(?P<by>[RrkKMmuUnNpPVvΩ])(?P<part>\d{{1,4}})(?!\d)"
                    rf"(?:(?P<unit>(?i:ohms?|Ω|F|Hz?))|(?P<tol>[BCDGJKM]))?{_END}")
_CODE = re.compile(rf"{_START}(?P<head>[1-9]\d{{1,2}})(?P<zeros>\d)(?P<tol>[BCDFGJKMZ])?{_END}")
# The first two figures of the values that capacitors are made in, one per cent
# aside: 104 is a code, and 805 is a size without its zero. And the volts that they
# are made for, which some write with no unit: 100n/50.
_MADE = frozenset("10 11 12 13 15 16 18 20 22 24 27 30 33 36 39 43 47 51 56 62 68 75 82 91".split())
_RATINGS = frozenset("6.3 10 16 25 35 50 63 100 200 250 400 450 500 630 1000 2000 3000".split())
_VOLTS_FIRST = re.compile(r"(?<![A-Za-z0-9])(?:V|U|VR|UR|WV|VDC)\s?[=:]\s?(\d+(?:\.\d+)?)(?![\w.]|\s?[kKmM]?V)")      # V=50

# What is no value, and is blanked out first, so that the rest stays where it was.
_NOISE = [re.compile(p, re.I) for p in (
    # 600R@100MHz, but not 100nF@50V
    r"@\s*(?!(?:\d+V\d{1,2}|\d+(?:\.\d+)?\s?k?(?:W?V(?:DC|AC)?|volts?))(?![A-Za-z0-9]))[^\s,;)]+",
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
    alone: bool = False         # a number and nothing else: `means` has it as it stands, and as a code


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
    line = _VOLTS_FIRST.sub(lambda m: f"{m[1]}V".ljust(len(m[0])), _with_points(normal(text)))
    for noise in _NOISE:
        line = noise.sub(lambda m: " " * len(m[0]), line)
    out: list[Said] = []
    at = 0
    while found := _HEAD.search(line, at):
        at = found.start()
        if re.match(r"0\d", line[at:]):         # a size, or a piece of a maker's number: the 0710K of RC0402FR-0710K is 10K
            at += 1
            continue
        got, alone = _POINT.match(line, at), False
        means, sure = _pointed(got) if got else ({}, False)
        if not means:
            plain, code = _PLAIN.match(line, at), _CODE.match(line, at)
            got = max((m for m in (plain, code) if m), key=lambda m: m.end(), default=None)
            alone = plain is not None and got is plain and not (plain["pre"] or plain["word"] or plain["unit"])
            if got is None or alone and got[0] in CHIP_SIZES | _METRIC:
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
    says_volts: str = ""        # in its number: "tenths", 33 for 3.3 V, or "whole", 33 for 33 V
    gives: float | None = None  # what a regulator gives, 0 where it is to be set, None when nobody says
    out: str = ""               # ...in words
    fed: bool = False           # volts beside its name may be what goes in, as with a converter
    round: bool = False         # a reference, whose 2.048 V are called 2.0, and its 1.225 are called 1.2

    @property
    def spelt(self) -> str:
        """How volts stand in its number, for _spelled. In that of a part with a value none do."""
        return "code" if self.unit else self.says_volts


def _by_value(comment: str, sold: Sold) -> tuple[bool | None, str]:
    line = normal(comment)
    for word in _words(line):           # its number is no value: 7M-24.000MAAJ-T is a crystal of 24 MHz
        if _by_number(word, sold) or sold.number and _whole([word], _number(sold), sold.spelt):
            line = line.replace(word, " " * len(word), 1)
    said, rest = _scan(line)

    def close(value: float, by: float = 0.01) -> bool:
        return math.isclose(value, sold.value, rel_tol=by, abs_tol=1e-15)

    def same(s: Said) -> bool:                  # 4702 alone is 47 k, and not nearly 4700
        return any(close(v, 0.0001 if s.alone else 0.01) for v in s.means[sold.unit])

    def other(s: Said) -> tuple[bool, str]:     # of a maker's number all of it: 7M-25.000MAAJ-T does not say 7M
        word = next((w for w in _words(line) if s.text in w and _is_name(w)), "")
        return False, f"the BOM says {repr(word) if word else s.text}, the part is {written(sold.value, sold.unit)}"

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
        # `330` on a part of 33 ohm is its code, and 330 to anybody else.
        slip = sold.unit == "ohm" and not any(same(s) and (s.text[-1] != "0" or close(s.means["ohm"][0])) for s in mine)
        return (None if slip else True), ""
    if mine and (sold.unit == "ohm" and not re.search(r"[A-Za-z]", rest)
                 or sold.unit == "F" and mine[0].text[:2] in _MADE and not mine[0].text.endswith("0")):
        return other(mine[0])
    return None, ""


def _bare(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", text.upper())


def _spelled(text: str, volts: str = "") -> str:
    """A maker's number in one spelling: capitals, a dash for any mark, and 3.3 for
    3V3, in a regulator's for 3-3 as well. Where it says whole volts, 5.0 is 5. The V
    of a capacitor is a letter: C3216X7R1V475K are 4.7 uF, and 1V is its code for 35 V."""
    text = text.upper()
    if volts != "code":
        text = re.sub(r"(?<=\d)V(?=\d)", ".", text)
    text = re.sub(r"(?<!\d)\.|\.(?!\d)", "", text)
    text = re.sub(r"[^A-Z0-9.]+", "-", re.sub(r"\.0+(?!\d)", "", text) if volts == "whole" else text).strip("-")
    return re.sub(r"(?<=-)([1235])-([0258]|(?<=3-)3)(?=-|$)", r"\1.\2", text) if volts == "tenths" else text


def _marks(volts: str) -> str:
    """What does not count in a _spelled number. The point does where it says whole
    volts: SMBJ6.5A is not SMBJ65A. Elsewhere AMS1117-33 is AMS1117-3.3."""
    return "-" if volts == "whole" else "-."


def _run(spelled: str, volts: str) -> str:
    return re.sub(f"[{_marks(volts)}]", "", spelled)


def _find(piece: str, number: str, volts: str, whole: bool = True) -> re.Match | None:
    """Where the one is in the other, both _spelled, whatever marks stand between.
    `whole`: not cut off within its last figure, TPS5433 is no TPS54331."""
    letters = [re.escape(c) for c in _run(piece, volts)]
    end = r"(?!\.?\d)" if whole and piece[-1:].isdigit() else ""
    start = r"(?<![\d.])" if piece[:1].isdigit() else ""
    return re.search(start + f"[{_marks(volts)}]?".join(letters) + end, number) if letters else None


# Words with a digit that say nothing about which part it is: a package, a count
# of pins, a size, the fab's own number.
_ASIDE = re.compile(r"(?i:(?:[HTVMLQSW]*S?OP|SOIC|SOJ|SO|SOT|SOD|TO|DIP|SIP|[A-Z]*QF[NP]|[A-Z]*DFN|[A-Z]*SON|"
                    r"[A-Z]*BGA|LGA|CASE|SMD|THT)-?\d.*|[RCLD]?(?:" + "|".join(sorted(CHIP_SIZES | _METRIC)) + r")|"
                    r"C\d{4,}|\d+(?:pins?|p|pos|ways?|ch|bit|mm|mil)|"
                    r"\d+(?:\.\d+)?(?:[x×*]\d+(?:\.\d+)?)+(?:mm)?|P\d+(?:\.\d+)?(?:mm)?)")


def _is_name(word: str) -> bool:
    """A word that can be a maker's number: letters and digits, and no value."""
    bare = _bare(word)
    return (len(bare) > 3 and bool(re.search(r"[A-Z]", bare)) and bool(re.search(r"\d", bare))
            and not _ASIDE.fullmatch(word) and not any(s.sure and s.text == word for s in read(word)))


# What two figures in a regulator's number come to. A 33 is 3.3 V and a 05 is 5; a 12
# is 1.2 V or 12, and its number does not say which. Any others there are something
# else. One that is to be set has 00 or 01 there, or ADJ.
_OUTPUTS = {"05": (5.0,), "06": (6.0,), "08": (0.8, 8.0), "09": (0.9, 9.0), "10": (1.0, 10.0), "12": (1.2, 12.0),
            "15": (1.5, 15.0), "24": (2.4, 24.0),
            **{two: (int(two) / 10,) for two in "11 18 20 25 27 28 30 33 36 40 41 45 50".split()}}
# In the 78 and 79 families they are whole volts, as far as those go.
_SERIES_78 = {**_OUTPUTS, "03": (3.3, 3.0), "18": (18.0, 1.8), "20": (20.0,),
              **{two: (float(two),) for two in "08 09 10 12 15 24".split()}}
_OUTPUT_MOST = 5.5          # volts beside a regulator's name that are more than this may be what goes in


def _figures(text: str) -> tuple[float, ...]:
    """The volts that two to four figures in a regulator's number can mean, none where
    they are something else: 285 is 2.85, 120 is 1.2 or 12, 332 and 3302 are 3.3 V at
    two per cent, and 1000 is a current."""
    two = text[:2]
    if len(text) == 4 or len(text) == 3 and text[2] in "12":
        return (int(two) / 10,) if two in _OUTPUTS and re.fullmatch(r"0?[1-5]", text[2:]) else ()
    if len(text) == 3 and text[0] == "0":
        return _figures(text[1:])
    if len(text) == 3 and text[2] != "0":
        return (int(text) / 100,) if two in _OUTPUTS else ()
    return _OUTPUTS.get(two, ())


def _names(word: str, number: str, volts: str, gives: float | None = None) -> list[str] | None:
    """What a maker's number (_spelled) goes on with behind each piece of a name, or
    None where the name is neither the number nor the start of it. All the pieces in
    their order will do: LM1117-3.3 is LM1117MPX-3.3/NOPB. So will the family in
    front of the volts, TLV702 of TLV70233. An `x` at the end stands for whatever is
    there, and the R or T at the end is the size of the reel."""
    short = re.sub(r"(?<=[A-Z0-9])x+$", "", word)
    name = _spelled(short, volts)
    there = _find(name, number, volts, whole=short == word)
    if not there and volts == "tenths":
        stem, letters = re.fullmatch(r"(.*?)((?<=\d)[A-Z]{1,2})?", name).groups("")
        if cut := _find(stem, number, volts, whole=False):
            # TLV702 of TLV70233 and of TLV702285, TLV755P of TLV75533P, LD1117 of LD1117V33.
            figures = re.match(rf"\.?(\d\d(?:[03-9]|(?<=10)2)?)(?!\d){letters}", number[cut.end():])
            known = ("00", "01", *(f"{gives * by:0{n}.0f}" for by, n in ((10, 2), (100, 3)) if gives))
            # ...and AC62P28 of AC62P282MR: with its volts, but not the per cent behind them.
            cents = gives and stem.endswith(f"{gives * 10:02.0f}") and re.match(r"[12](?!\d)", number[cut.end():])
            there = cut if figures and (_figures(figures[1]) or figures[1] in known) or cents and not letters else None
    if there:
        return [number[there.end():].lstrip(".")]
    one, two = _run(name, volts), _run(number, volts)
    if one[:-1] == two[:-1] and {one[-1:], two[-1:]} == {"R", "T"}:
        return [""]
    pieces, behind = [re.sub(r"(?<=\d)V$", "", piece) for piece in name.split("-")], []
    if len(pieces[0]) < 4:
        return None
    for piece in pieces:
        there = _find(piece, number, volts, whole=not re.fullmatch(r"[\d.]+", piece))
        if not there:
            return None
        number = number[there.end():]
        behind.append(number)
    return behind


def _a_letter_more(word: str, behind: list[str], volts: str) -> bool:
    """Does the number go on with a letter or two where a piece of the name ends? With
    a diode they say how it is made: a BAT54 is one, a BAT54A, C or S are two. With
    others they are the package, TPS54331DR, but not behind a short last piece or
    within the name: an ESP32-S3-WROOM-1 has an antenna and an ESP32-S3-WROOM-1U has
    none, and a 2N7002DW-7-F is two of the 2N7002-7-F. A T or an R is the reel, and
    so is the LT1G of a BAT54CLT1G."""
    more = [m[0] if (m := re.match(r"[A-Z]{1,2}(?![A-Z0-9])", re.sub(r"[LWH]T\d+G$", "", rest))) else "" for rest in behind]
    first, _dash, last = _spelled(word, volts).rpartition("-")
    if not (volts == "whole" or first and len(last) < 3):
        more.pop()
    return any(m and (volts == "whole" or m not in ("T", "R")) for m in more)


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


def _own_volts(name: str) -> tuple[float, ...]:
    """The volts that a regulator's name (_spelled) has itself: LM1117-3.3, R-78E5.0,
    LP2985-50, L78M05. Nothing behind them in the number is volts, but amperes."""
    if dotted := re.search(r"(?<![\d.])\d+\.\d+(?![\d.])", name):
        return (float(dotted[0]),)
    if series := re.search(r"7[89][A-Z]{0,2}(\d\d)(?!\d)", name):
        return _SERIES_78.get(series[1], ())
    last = re.search(r"-(\d{2,4}|[35])$", name)
    return () if not last else (float(last[1]),) if len(last[1]) == 1 else _figures(last[1])


def _volts_behind(rest: str, volts: str) -> tuple[float, ...]:
    """The volts that a maker's number says behind the name that a line has, each way
    they can be meant. A diode's are whole and stand right there, 12 of BZT52C12. A
    regulator's are the figures there, 33 of -33DBVR, P332MR and T-3302E or 5 of
    CT-5, and not the watts of -10WR3; else the first number with a point, 3.3."""
    dotted = re.findall(r"(?<![\d.])\d+\.\d+(?![\d.])", rest)
    if volts == "whole":
        return tuple(float(v) for v in dotted or re.findall(r"^\d+", rest))
    if volts != "tenths":
        return ()
    if one := re.match(r"(?:[A-Z]{1,4})?-([35])(?=G?(?:-|$))", rest):
        return (float(one[1]),)
    figures = re.match(r"-?(?:[A-Z]{1,4}-?)?(\d{2,4})(?!\.?\d|W(?:R?\d|-|$))", rest)
    return figures and _figures(figures[1]) or tuple(float(v) for v in dotted[:1])


def _rounded(one: float, other: float) -> bool:
    """Is the one the other, said in round volts? 4.096 V are 4.1 and 4, and 1.225
    are 1.2. 1.25 V are not 1.2: there are references of both."""
    return any(math.isclose(a, math.floor(v * by + 0.5 + 1e-9) / by)
               for a, v in ((one, other), (other, one)) for by in (1, 10))


def _says_volts(text: str, value: float, volts: str) -> bool:
    """Is this voltage anywhere in this piece of a maker's number? 5 V is 5.0 or 5V0,
    and 50 in a regulator's; a 5 alone may be anything, the 5 of SOT-23-5."""
    text = _spelled(text)
    if any(len(f) > 1 and re.search(rf"(?<![\d.]){re.escape(f)}(?![\d.])", text) for f in (f"{value:g}", f"{value:.1f}")):
        return True
    two = f"{round(value * 10):02d}"
    return (volts != "whole" and abs(value * 10 - round(value * 10)) < 1e-6 and len(_OUTPUTS.get(two, ())) == 1
            and bool(re.search(rf"{two}(?!\d)|(?<!\d){two}", text.replace(".", ""))))


def _words(line: str) -> list[str]:
    return [w for w in re.split(r"[\s,;()]+", line) if _bare(w)]


# A chip size in a maker's number that more figures stand right behind: the 0402 of CRCW040210K0FKED.
_SIZE_IN = re.compile(rf"(?<=[A-Z])({'|'.join(sorted(CHIP_SIZES | _METRIC))})(?=\d)", re.I)
# What a maker's code counts in: most in pF and uH, some coils in nH and electrolytic capacitors in uF.
_CODE_IN = {"F": (1.0, 1e6), "H": (1.0, 1e-3)}


def _number(sold: Sold) -> str:
    """The maker's number (_spelled), of a resistor, a capacitor or a coil with a mark
    behind the chip size: that is a place to stop at as well."""
    spelled = _spelled(sold.number, sold.spelt)
    return _SIZE_IN.sub(r"\1-", spelled, count=1) if sold.unit else spelled


def _values_at(text: str, start: int, sold: Sold) -> list[tuple[int, list[float]]]:
    """What a maker's number says from there on, if that is the value: where each piece
    of it that can be one ends, and what it comes to in the unit of the part. That is
    10K0, 4R7, R010 or 10N, or a code, 1002 or 104, and no other number alone. The 5L00
    of a shunt are milliohms."""
    out = []
    for end in range(start + 2, min(start + 8, len(text)) + 1):
        piece, behind = text[start:end], text[end:end + 2]
        if piece[-1] == "-":
            break
        figures = piece.isdigit()
        if piece[-1] == "." or re.match(r"\.?\d", behind) or figures and sold.unit == "ohm" and re.match("[RKM]", behind):
            continue                    # cut in two: 10K of 10K0, and 100 of 100K
        if figures and not piece.strip("0"):
            means = [0.0] if sold.unit == "ohm" and len(piece) in (3, 4) else []
        elif figures:
            code = _CODE.fullmatch(piece)
            means = [v * by for v in _coded(code).get(sold.unit, ()) for by in _CODE_IN.get(sold.unit, (1.0,))] if code else []
        else:
            milli = sold.unit == "ohm" and re.search(r"L\d", piece) is not None
            means = [v * (0.001 if milli else 1.0) for s in read(piece.replace("L", "R") if milli else piece)
                     if len(s.text) == len(piece) for v in s.means.get(sold.unit, ())]
        if means:
            out.append((end, means))
    return out


def _is_it(means: list[float], sold: Sold) -> bool:
    return any(math.isclose(v, sold.value, rel_tol=0.002, abs_tol=1e-15) for v in means)


@functools.lru_cache(maxsize=1024)
def _value_in(sold: Sold) -> tuple[int, int] | None:
    """Where the maker's number (_number) says the value, from where to where: the 10K of
    RC0402FR-0710KL, the 104 of CL05B104KO5NNNC. None where it does not say it in a way
    that is known here. Some makers just count."""
    text = _number(sold)
    found = [(start, end) for start, c in enumerate(text) if sold.unit and (c.isdigit() or c in "RL")
             for end, means in _values_at(text, start, sold) if _is_it(means, sold)]
    if not found:
        return None
    last = max(start for start, _end in found)          # a size may look like one as well
    end = min(end for start, end in found if start == last)
    return min(start for start, other in found if other == end), end


def _by_number(word: str, sold: Sold) -> bool | None:
    """What a word says of a resistor, a capacitor or a coil by the maker's number. True:
    it is that number, as far as the value goes or further, RC0402FR-0710K. False: it is one
    of the same series with another value, RC0402FR-074K7. None: it says no value so."""
    if not sold.unit or not _is_name(word) or not (at := _value_in(sold)):
        return None
    mine, theirs = _spelled(word, sold.spelt), _number(sold)
    series = _find(theirs[:at[0]], mine, sold.spelt, whole=False)
    if not series or series.start() or series.end() < 4:
        return None
    start = series.end() + (mine[series.end():series.end() + 1] == "-")
    if mine[start:].isdigit() and re.match(mine[start:] + "[A-Z]", theirs[at[0]:at[1]]):
        return None                     # it stops within the value: RC0402FR-0710
    told = [means for _end, means in _values_at(mine, start, sold)]
    return any(_is_it(means, sold) for means in told) if told else None


def _whole(words: list[str], theirs: str, volts: str) -> bool:
    """Is the whole number (_spelled) there, in a word or in several? BAS40S does not name a BAS40."""
    mine = [_run(_spelled(w, volts), volts) for w in words]
    return any(_run(theirs, volts) == "".join(mine[i:j]) for j in range(1, len(mine) + 1) for i in range(j))


def _named(names: list[str], theirs: str, volts: str, gives: float | None) -> tuple[str, str, float | None, list[str]] | None:
    """The first of these names that is the number (_spelled) or the start of it: the
    word, the name in it, the volts it has behind a dash, and what the number goes on
    with behind each of its pieces (_names)."""
    for w in names:
        # Volts behind a dash are what the line asks for: LM1117-3.3 is LM1117MPX-3.3, and TPS763-3.3 is TPS76333.
        apart = re.fullmatch(r"(.+)-(\d{1,2}\.\d+|[35])V?", _spelled(w, volts)) if volts == "tenths" else None
        for name, meant in ([(apart[1], float(apart[2]))] if apart and _is_name(apart[1]) else []) + [(w, None)]:
            if (behind := _names(name, theirs, volts, gives)) is not None:
                return w, _spelled(name, volts), meant, behind
    return None


def cut_short(comment: str, sold: Sold) -> bool:
    """Is the name in a line that names this part only the start of its number? What
    follows may be the package and the reel. It may be another part as well: a
    PCF8574A is a PCF8574 at other addresses. In the number of a resistor, a
    capacitor or a coil it is the value: RC0402FR-07 is a series. That counts where
    the line has no value and the name does not say it, but the number does, or goes
    on with a figure there: some makers just count."""
    words, theirs = _words(normal(comment)), _number(sold)
    if not theirs or _whole(words, theirs, sold.spelt) or sold.unit and _by_value(comment, sold)[0] is not None:
        return False
    if not (hit := _named([w for w in words if _is_name(w)], theirs, sold.spelt, sold.gives)):
        return False
    if _value_in(sold):
        return not any(_by_number(w, sold) for w in words)
    return any(re.match(r"R?\d", _bare(rest)) if sold.unit else _bare(rest) for rest in hit[3])


def same_part(comment: str, sold: Sold) -> bool | None:
    """Does a BOM line name this part? True: `TPS54331` for TPS54331DDAR. False: a
    relative of it, or the same at another voltage. None: it names nothing like it,
    or one of the two says what the other does not: `AMS1117` for AMS1117-3.3."""
    line, theirs, volts, gives = normal(comment), _number(sold), sold.spelt, sold.gives
    if not theirs or not _bare(line):
        return None
    words = _words(line)
    asked = {v for w in words for s in read(w) for v in s.means.get("V", ())}
    if _whole(words, theirs, volts):
        # Other volts beside it than it gives: what goes in, or it was taken for its sister.
        own = () if volts != "tenths" else _own_volts(theirs) if gives is None else (gives,) if gives else ()
        other = own and asked and all(abs(a - v) > 0.05 * v for a in asked for v in own)
        return None if other and min(asked) <= _OUTPUT_MOST else True
    names = [w for w in words if _is_name(w)]
    if not (named := _named(names, theirs, volts, gives)):
        return False if any(_relative(w, sold.number) for w in names) else None

    word, hit, meant, behind = named
    asked |= {meant} - {None}
    rest = behind[0]
    behind_it = _volts_behind(rest, volts)
    itself = {float(v) for v in re.findall(r"(?<![\d.])\d+\.\d+(?![\d.])", theirs)} | set(behind_it)

    def near(a: float, says) -> bool:
        """Are these the volts it says? What is listed counts to a per cent, 2.8 V are not
        2.85, but for the 1.2 of a number that gives 1.225 V. What the number alone says has
        two figures, and 12 may be 1.25 V; the 120 of another is 1.20. The 5 V of a diode
        are 5.1. A reference of 4.096 V is called one of 4.1, of 4, and 40 in its number.
        One of 1.25 V is called 1.2 when that is all its number says, and not where the
        number goes on behind the name of its family: that may be the other's, with 120."""
        def by(v: float) -> float:
            if volts == "whole":
                return 0.025 * v
            if sold.round and (a in itself or _rounded(a, v) or not re.search(r"\d", rest)
                           and any(math.isclose(x, round(x, 1)) for x in (a, v))):
                return max(0.05, 0.025 * v)
            if gives:
                return (0.05 if a in itself else 0.01) * v
            to_hundredths = re.match(r"-?(?:[A-Z]{1,4}-?)?\d\d0(?!\d)", rest)
            return 0.05 if v == round(v, 1) and not to_hundredths else 0.01 * v
        return any(abs(a - v) <= by(v) + 1e-9 for v in says)

    if volts == "tenths":
        own = [v for v in _own_volts(hit) if not gives or near(v, (gives,))]
        says = [gives] if gives else own or behind_it
    else:                                       # BZX84-C3V3 of BZX84-C3V3-7 says its volts itself
        own = [v for v in behind_it if _says_volts(hit.partition("-")[2], v, volts)]
        says = own or behind_it
    told = {a for a in asked if near(a, says)}
    if meant and says and meant not in told:
        return False
    if own:
        pass
    elif gives == 0 or volts == "tenths" and "ADJ" in rest:
        if asked:
            return False if meant else None     # is that what it is set to, or was one meant that is not to be set?
    elif says:
        if any(w.upper().startswith("ADJ") for w in words):
            return False
        if asked and not told:              # the 5 V of a B0512S go in, and those of an LM2596S-12 do not
            # A figure right behind the name says which one of a family it is, X3F of an XY560430X3FDBVR: so do the volts.
            into = min(asked) > _OUTPUT_MOST or sold.fed and not behind_it and not re.match(r"[A-Z]{0,2}\d", rest)
            return None if into and volts != "whole" else False
        if len(says) > 1 or not asked and (behind_it or _says_volts(rest, says[0], volts)):
            return None                         # the number does not say whether it is 1.2 or 12, or the line says nothing
    else:
        told = {a for a in asked if _says_volts(rest, a, volts)}
    others = asked - told
    if others and not (volts == "tenths" and (told or own) and min(others) > _OUTPUT_MOST):
        return None
    if volts != "tenths" and _a_letter_more(word, behind, volts):
        return None
    family = _find(hit.split("-")[0], theirs, volts, whole=False)
    rest = theirs[family.end():] if family else ""
    for w in words:
        if (w != word and re.search(r"\d", w) and re.search(r"[A-Z]", w) and not _ASIDE.fullmatch(w)
                and not read(w) and not _find(_spelled(w, volts), rest, volts, whole=False)
                or w.upper().startswith("ADJ") and "ADJ" not in rest and gives != 0):
            return None
    return True


def agrees(comment: str, sold: Sold) -> tuple[bool | None, str]:
    """(is this line about that part, what it says instead). None where nothing in
    the line can tell."""
    if any(_by_number(w, sold) is False for w in _words(normal(comment))):
        return False, f"the BOM says {comment!r}"
    told, why = _by_value(comment, sold) if sold.unit else (None, "")
    said = read(comment)
    volts = max((v for s in said for v in s.means.get("V", ())), default=0.0)
    if told is not False and sold.unit == "F" and 0 < sold.volts * 1.001 < volts:
        return False, f"the BOM says {volts:g} V, the part is rated {sold.volts:g} V"
    if told and sold.unit == "F" and not volts and any(
            0 < sold.volts < float(s.text) for s in said[1:] if s.text in _RATINGS):
        return None, ""             # 100n/50 on one of 16 V: volts, or how many there are
    if told is None:
        told = same_part(comment, sold)
        why = f"the BOM says {comment!r}" if told is False else ""
    return told, why
