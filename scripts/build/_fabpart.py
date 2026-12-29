"""One part as the fab's own library has it, and how ours compares with it.

The fab places ITS footprint for a part number at the position and angle of
the CPL. This module reads that footprint, its symbol and its value from the
library JLCPCB's placement preview draws (JLCEDA/EasyEDA), and compares them
with ours: pads, holes, body, pin names. It says what differs and by how much.
What of that is a fault is assembly_check.py's to decide; the value is
_values.py's to read.

Everything here is in a footprint's own frame: mm, Y up. No KiCad needed.
"""

from __future__ import annotations

import itertools
import json
import math
import re
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

import _values

LIB_URL = "https://easyeda.com/api/products/{lcsc}/components?version=6.4.19.5"
STOCK_URL = ("https://jlcpcb.com/api/overseas-pcb-order/v1/shoppingCart/smtGood/"
             "selectSmtComponentList")
UNIT_MM = 0.254             # the library's footprint unit is 10 mil
# Our pad's copper area over the fab's. Two libraries' lands for one package
# differ: over 65 part numbers on two boards the ratio ran from 0.70 to 2.08
# wherever nothing was wrong. Outside these limits it is not a matter of taste.
LAND_AREA_MIN, LAND_AREA_MAX = 0.5, 2.5
# How much of the smaller of two pads with one number lies on the other once the
# footprints are aligned. Over 806 pads of 146 parts that were right the least
# was 0.78, and the fab's centre was always inside our pad; parts of another
# size gave 0.60 and less.
SHARE_MIN = 0.65
CACHE_DAYS = 30             # after that a part's record is read again: the library is corrected too
PEG_TOL_MM = 0.1            # a locating peg this far off a hole of its size does not go in
# How far a pin may be from the middle of a hole that has no more room than the
# fab's own. Parts that were right came to 0.14; pins at 2.0 mm on holes at 2.5
# are 0.25 off, and the pads still overlap.
PIN_OFF_MM = 0.15
# How much smaller than the fab's a hole may be. Pairs that were right differ by
# up to a sixth (1.0 mm for 1.2 mm).
HOLE_LESS_SHARE, HOLE_LESS_MM = 0.2, 0.25
BODY_OFF_MM = 0.5           # a body this far beside its pads points somewhere
# How much better the pads have to cover each other one way round than the other
# before a part goes on that way only. Half a turn round on themselves, the lands
# of KiCad's library that fit one way only come to 0.67 and less. The metal cans
# come to 0.75: their pin 1 has the larger pad for a mark, and they go on both
# ways. Of two drawings of one land with equal ends, every edge up to a tenth of
# the pad elsewhere, the two ways never differed by 0.23.
ALIKE = 0.25


# ---- the two services ---------------------------------------------------------

def http_json(url: str, payload: dict | None = None) -> dict:
    """GET (or POST json) -> parsed json. curl first: the library service
    refuses Python's TLS client with 403. After many requests in a short time it
    refuses curl too, for a while, and asking again at once is of no use."""
    err: Exception | None = None
    curl = shutil.which("curl")
    for wait in (0, 2, 4, 6):
        time.sleep(wait)
        try:
            if curl:
                cmd = ["curl", "-sS", "-m", "30", "--fail", url]
                if payload is not None:
                    cmd += ["-X", "POST", "-H", "Content-Type: application/json",
                            "-d", json.dumps(payload)]
                p = subprocess.run(cmd, capture_output=True)
                if p.returncode:
                    raise OSError(p.stderr.decode(errors="replace").strip() or f"curl gave {p.returncode}")
                raw = p.stdout
            else:
                req = urllib.request.Request(
                    url, data=None if payload is None else json.dumps(payload).encode(),
                    headers={"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"})
                raw = urllib.request.urlopen(req, timeout=30).read()
            return json.loads(raw)
        except Exception as exc:        # noqa: BLE001 -- network: retry, then report
            err = exc
            if re.search(r"\b403\b", str(exc)):
                raise OSError(f"{url}: {exc}. " + (
                    "It refuses for a while after many requests. Run this again later: the library records "
                    "that were read are kept" if curl else "It refuses Python's own client: install curl"
                )) from None
    raise OSError(f"{url}: {err}")


def library_part(lcsc: str, cache: Path, offline: bool = False) -> dict | None:
    """The library's record of one part number (parse_library_part), or None
    when the library has no such part."""
    path = cache / f"{lcsc}.json"
    if path.exists() and (offline or time.time() - path.stat().st_mtime < CACHE_DAYS * 86400):
        d = json.loads(path.read_text(encoding="utf-8"))
    elif offline:
        raise OSError(f"{lcsc}: not in {cache} and --offline was given")
    else:
        d = http_json(LIB_URL.format(lcsc=lcsc))
        cache.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(d), encoding="utf-8")
    return parse_library_part(d)


def _num(fields: list[str], i: int) -> float:
    try:
        return float(fields[i])
    except (IndexError, ValueError):        # it is not there, or empty
        return 0.0


def parse_library_part(d: dict) -> dict | None:
    """{"name": package, "part": maker's number, "tags": what kind of part,
        "value" and "about": what it says of its value and of the part,
        "names": {pad number: pin name},
        "pads": [{num, x, y, w, h, hole: (width, length)}],
        "holes": [(x, y, diameter)] of the unplated ones,
        "body": (x1, y1, x2, y2) of its printed outline or None}."""
    res = d.get("result")
    if not res or not res.get("packageDetail"):
        return None
    ds = res["packageDetail"]["dataStr"]
    ox, oy = float(ds["head"]["x"]), float(ds["head"]["y"])
    symbol = res.get("dataStr") or {}
    para = (symbol.get("head") or {}).get("c_para") or {}
    names: dict[str, str] = {}
    for s in symbol.get("shape") or []:
        if s.startswith("P~"):
            f = s.split("^^")
            try:
                names[f[4].split("~")[4]] = f[3].split("~")[4]
            except IndexError:
                pass

    def here(x: float, y: float) -> tuple[float, float]:
        return (x - ox) * UNIT_MM, -(y - oy) * UNIT_MM

    pads, holes, silk = [], [], []
    for s in ds.get("shape") or []:
        f = s.split("~")
        if f[0] == "PAD" and len(f) >= 12:
            px, py, w, h = (float(v) for v in f[2:6])
            pts = [float(v) for v in f[10].split()] if f[1] == "POLYGON" else []
            if len(pts) >= 6:                  # drawn copper: the box round the drawing
                (px, w), (py, h) = ((min(v) / 2 + max(v) / 2, max(v) - min(v)) for v in (pts[0::2], pts[1::2]))
            elif abs((float(f[11] or 0) % 180) - 90) < 1:
                w, h = h, w
            w, h = w * UNIT_MM, h * UNIT_MM
            x, y = here(px, py)
            wide = 2 * _num(f, 9) * UNIT_MM
            pads.append({"num": f[8], "x": x, "y": y, "w": w, "h": h,
                         "hole": (wide, max(wide, _num(f, 13) * UNIT_MM)) if wide else None})
        elif f[0] == "HOLE" and len(f) >= 4:         # HOLE~x~y~radius: an unplated hole
            holes.append((*here(float(f[1]), float(f[2])), 2 * _num(f, 3) * UNIT_MM))
        elif f[0] == "TRACK" and len(f) >= 5 and f[2] == "3":      # drawn on the top silkscreen
            v = [float(n) for n in f[4].split()]
            silk += [here(a, b) for a, b in zip(v[0::2], v[1::2])]
    return {"name": (ds["head"].get("c_para") or {}).get("package", "?"),
            "part": str(para.get("Manufacturer Part") or para.get("name") or res.get("title") or ""),
            "tags": " ".join(str(t) for t in res.get("tags") or []),
            "value": str(para.get("Value") or ""), "about": str(res.get("description") or ""),
            "pads": pads, "names": names, "holes": holes,
            "body": (min(x for x, _ in silk), min(y for _, y in silk),
                     max(x for x, _ in silk), max(y for _, y in silk)) if silk else None}


# What the parts service calls the value of a part, and its unit here; and what a
# capacitor stands.
_VALUE = {"Inductance": "H", "Frequency": "Hz", "Capacitance": "F", "Resistance": "ohm",
          "Impedance @ Frequency": "ohm"}
_RATED = ("Voltage Rating", "Voltage - Rated", "Rated Voltage")
# How the two services file the parts that have a value.
_KINDS = (("ohm", r"resistor|\bbeads?\b|thermistor|potentiometer|trimmer"), ("F", r"capacitor"),
          ("H", r"inductor|\bcoil|\bchoke"), ("Hz", r"crystal|oscillator|resonator"))
# What a number of theirs says its volts by: BZT52C33 is 33 V, XC6206P332 is 3.3.
_BY_VOLTS = (("whole", r"diode|\bTVS\b|\bESD\b|surge|varistor"), ("tenths", r"regulator|\bLDO\b|voltage reference|DC-DC"))
_GIVES = "Output Voltage"           # the volts themselves, which the parts service has for those
_ONLY_OUT = re.compile(r"linear|\bLDO\b|voltage reference", re.I)       # beside a converter's name may stand what goes in
_REFERENCE = re.compile(r"voltage reference", re.I)


def _gives(says: dict[str, str]) -> tuple[float | None, str]:
    """(the one voltage that comes out of a part, and in words what does). 0 where it is to
    be set or there are several, None where the parts service does not say. `-5V、5V` is
    one, `1.25V~12V` is a range, and `1.8V、3.3V` are two."""
    text = says.get(_GIVES) or ""
    volts = sorted({round(v, 4) for s in _values.read(text) for v in s.means.get("V", ())})
    if "adjust" in (says.get("Output Type") or "").lower() or len(volts) > 1 and "~" in text:
        return 0.0, "volts to be set"
    return (volts[0] if len(volts) == 1 else 0.0 if volts else None,
            f"{', '.join(f'{v:g}' for v in volts)} V out" if volts else "")


def stock_of(lcsc: str) -> dict | None:
    """What the parts service says about one part number, or None."""
    d = http_json(STOCK_URL, {"keyword": lcsc, "currentPage": 1, "pageSize": 10})
    for c in ((d.get("data") or {}).get("componentPageInfo") or {}).get("list") or []:
        if c.get("componentCode") == lcsc:
            cls = ("basic" if c.get("componentLibraryType") == "base"
                   else "preferred" if c.get("preferredComponentFlag") else "extended")
            prices = c.get("componentPrices") or []
            return {"stock": int(c.get("stockCount") or 0), "class": cls,
                    "unit_usd": prices[0].get("productPrice") if prices else None,
                    "part": c.get("componentModelEn") or "", "type": c.get("componentTypeEn") or "",
                    "says": {str(a.get("attribute_name_en")): str(a.get("attribute_value_name") or "")
                             for a in c.get("attributes") or []}}
    return None


def sold_as(lib: dict | None, stock: dict | None) -> _values.Sold:
    """What the fab sells under a number, from what its two services say of it:
    first what the parts service lists, then the value in the library, then its
    description, where the kind of part says which of the numbers there it is."""
    lib, stock = lib or {}, stock or {}
    says, about = stock.get("says") or {}, lib.get("about") or ""
    filed = f"{lib.get('tags')} {stock.get('type')}"
    kind = next((unit for unit, words in _KINDS if re.search(words, filed, re.I)), "")
    texts = sorted(((says[name], unit) for name, unit in _VALUE.items() if name in says), key=lambda t: t[1] != kind)
    unit, value = next(((u, s.means[u][0]) for text, u in (*texts, (lib.get("value"), kind), (about, kind))
                        for s in _values.read(text or "") if u in s.means and not s.alone), ("", 0.0))
    if not unit:                # filed under no kind that has a value, and says one all the same
        unit, value = next(((u, v[0]) for s in _values.read(lib.get("value") or "")
                            for u, v in s.means.items() if len(s.means) == 1 and u in _values.VALUES), ("", 0.0))
    rated = [v for text in ([says[n] for n in _RATED if n in says] or [about])
             for s in _values.read(text) for v in s.means.get("V", ())]
    said = "tenths" if _GIVES in says else next((volts for volts, words in _BY_VOLTS if re.search(words, filed, re.I)), "")
    return _values.Sold(stock.get("part") or lib.get("part") or "", unit, value, max(rated, default=0.0),
                        bool(unit) and unit == kind, said, *_gives(says), said == "tenths" and not _ONLY_OUT.search(filed),
                        bool(_REFERENCE.search(filed)))


# ---- pads ---------------------------------------------------------------------------

class Fault(str):
    """What is wrong at one pad. `pin` is the number of that pad, "" for a peg or
    for a pad that has none, and `facts` what was found there, in numbers and
    names: the words may change from one version to the next, these do not."""
    pin = ""
    facts: tuple = ()
    moved = False               # a pin whose name is on another pad of the fab's

    def __new__(cls, text: str, pin: str = "", *facts, moved: bool = False) -> Fault:
        self = super().__new__(cls, text)
        self.pin, self.facts, self.moved = pin, facts, moved
        return self


def turn(x: float, y: float, deg: int) -> tuple[float, float]:
    c, s = round(math.cos(math.radians(deg))), round(math.sin(math.radians(deg)))
    return x * c - y * s, x * s + y * c


def turned(pads: list[dict], deg: int, dx: float = 0.0, dy: float = 0.0) -> list[dict]:
    """These pads after so many quarter turns, and moved."""
    out = []
    for p in pads:
        x, y = turn(p["x"], p["y"], deg)
        out.append(dict(p, x=x + dx, y=y + dy, w=p["h"] if deg % 180 else p["w"],
                        h=p["w"] if deg % 180 else p["h"]))
    return out


def _by_number(pads: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for p in pads:
        if p["num"]:
            out.setdefault(p["num"], []).append(p)
    return out


def _apart(a: dict, b: dict) -> float:
    return math.hypot(a["x"] - b["x"], a["y"] - b["y"])


class _Field:
    """Pads, to be asked for by place. A processor has two thousand of them, and
    each one held to all of the other side's takes minutes."""
    CELL_MM = 2.0

    def __init__(self, pads: list[dict]) -> None:
        self.pads = pads
        self.cells: dict[tuple[int, int], list[int]] = {}
        for n, p in enumerate(pads):
            for cell in self._under(p):
                self.cells.setdefault(cell, []).append(n)

    def _under(self, p: dict) -> list[tuple[int, int]]:
        (x0, x1), (y0, y1) = ([int((p[at] + way * (p[size] / 2 + 1e-6)) // self.CELL_MM) for way in (-1, 1)]
                              for at, size in (("x", "w"), ("y", "h")))
        return [(i, j) for i in range(x0, x1 + 1) for j in range(y0, y1 + 1)]

    def by(self, p: dict) -> list[dict]:
        """Those whose box meets the box of this one, and some that are near it,
        in the order they were given."""
        return [self.pads[n] for n in sorted({n for cell in self._under(p) for n in self.cells.get(cell, ())})]


def _middle(pads: list[dict]) -> tuple[float, float]:
    """The centre of the box round all of them."""
    xs = [v for p in pads for v in (p["x"] - p["w"] / 2, p["x"] + p["w"] / 2)]
    ys = [v for p in pads for v in (p["y"] - p["h"] / 2, p["y"] + p["h"] / 2)]
    return (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2


def align(kpads: list[dict], epads: list[dict], kholes: list[tuple] = (),
          eholes: list[tuple] = (), mirror: bool = False, by_place: bool = False,
          kbody: tuple | None = None, ebody: tuple | None = None) -> dict:
    """The quarter turn that lands the library footprint on ours.

    `mirror`: ours is on the bottom and its pads are given as seen from the
    top, so the library footprint is turned over (x negated) first. Without
    that no turn fits an asymmetric part, and the best of four bad fits comes
    out looking like an answer.

    Pads are paired by number where a number is there once on both sides. With
    fewer than two of those, by numbers that several pads share, as many of
    them on each side. Else, and with `by_place`, by nearest place. With that
    the turns that fit as well are those with which the pads cover each other
    as well (as_good): no two drawings of one land are quite alike.

    Pads decide the turn. The position is the first of these with which the pads
    go on: where both footprints have the same number of unplated holes, those
    on each other, for a locating peg goes in its hole or the part does not sit,
    while two libraries' pads for one part may be drawn longer on one side. Then
    the pairs, in the mean. Then the middle of the box round all of them: one
    large pad that is drawn off the middle must not take the leads off theirs.

    `kbody` and `ebody` are the boxes of the two bodies (points_away). Where
    the pads fit more than one way, a turn that points the body away from ours
    is left out, and so is one whose pegs do not go in: a connector with a thick
    peg at one end and a thin one at the other goes in one way.

    Returns theta (degrees to ADD to the CPL rotation) and at ({turn: origin}
    of every turn that fits as well), origin (the library origin in our
    footprint frame), placed (its pads there), err/mean (distance between pad
    centres), hole_shift, and what does not fit: away (its body points
    the other way), loose (loose_pegs), crossed and missed (misfits), and fits
    (neither of the last two).
    """
    if mirror:
        epads, eholes = [dict(p, x=-p["x"]) for p in epads], [(-x, *r) for x, *r in eholes]
    ours, theirs = _by_number(kpads), _by_number(epads)
    once = [n for n in ours if len(ours[n]) == 1 and len(theirs.get(n, ())) == 1]
    alike = [n for n in ours if len(ours[n]) == len(theirs.get(n, ()))]
    numbers = ([] if by_place else once if len(once) >= 2 else
               alike if sum(len(ours[n]) for n in alike) >= 2 else [])
    ks = [p for n in numbers for p in ours[n]] or kpads

    def off(pads: list[dict]) -> tuple[list[str], list[str]]:
        return misfits(kpads, pads) if numbers else ([], _strays(kpads, pads))

    def laid(th: int) -> dict:
        es = turned([p for n in numbers for p in theirs[n]] or epads, th)
        pegs = [(*turn(x, y, th), d) for x, y, d in eholes]
        middle = tuple(a - b for a, b in zip(_middle(ks), _middle(es)))
        by_pads = tuple(sum(p[c] for p in ks) / len(ks) - sum(p[c] for p in es) / len(es) for c in "xy") if numbers else middle
        ways = [by_pads, *([middle] if numbers else [])]
        by_pegs = None
        if pegs and len(pegs) == len(kholes):
            by_pegs = tuple(sum(h[i] - p[i] for h, p in zip(kholes, pegs)) / len(pegs) for i in (0, 1))
            ways.insert(0, by_pegs)
        at = next((way for way in ways if not any(off(turned(epads, th, *way)))), by_pads)
        (dx, dy), placed = at, turned(epads, th, *at)
        crossed, missed = off(placed)
        moved = turned(es, 0, *by_pads)
        those = _by_number(moved) if numbers else {}
        pairs = [(k, min(those[k["num"]] if numbers else moved, key=lambda e: _apart(e, k))) for k in ks]
        by = (dx - by_pads[0], dy - by_pads[1])
        return {"theta": th, "by": "number" if numbers else "place",
                "origin": at, "placed": placed, "mean": sum(_apart(*p) for p in pairs) / len(pairs),
                "err": max(_apart(k, dict(e, x=e["x"] + by[0], y=e["y"] + by[1])) for k, e in pairs),
                "hole_shift": math.hypot(*by) if at == by_pegs else 0.0,
                "away": points_away(kpads, kbody, placed, ebody, th, (dx, dy), mirror),
                "loose": loose_pegs(kpads, kholes, [(x + dx, y + dy, d) for x, y, d in pegs]),
                "crossed": crossed, "missed": missed, "fits": not crossed and not missed}

    found = [laid(th) for th in (0, 90, 180, 270)]
    going = [r for r in found if r["fits"]]
    if going:                   # the pads say which turns, the body and the pegs which of those
        sits = min((r["away"], bool(r["loose"])) for r in going)
        found = [r for r in going if (r["away"], bool(r["loose"])) == sits]
    if by_place:
        found = as_good(found, [p for p in kpads if p["num"]] or kpads)
        best = found[0]
    else:
        least = min(r["mean"] for r in found)
        found = [r for r in found if r["mean"] < least + 0.01]
        best = min(found, key=lambda r: (round(r["mean"], 6), r["theta"]))
    best["at"] = {r["theta"]: r["origin"] for r in found}
    return best


def covered(kpads: list[dict], placed: list[dict]) -> float:
    """How well these pads of ours and the fab's, once placed, cover each other,
    whatever their numbers: of each of ours what the two have in common over what
    either has, 0 to 1, in the mean."""
    field = _Field(placed)

    def alike(k: dict, e: dict) -> float:
        both = _common(k, e)
        return both / max(k["w"] * k["h"] + e["w"] * e["h"] - both, 1e-9)
    return sum(max((alike(k, e) for e in field.by(k)), default=0.0) for k in kpads) / max(len(kpads), 1)


def as_good(ways: list[dict], kpads: list[dict]) -> list[dict]:
    """Those of these alignments with which the pads cover these of ours as well as
    with any (ALIKE), the best one first."""
    lies = [round(covered(kpads, way["placed"]), 6) for way in ways]
    least = max(lies) - min(ALIKE, max(lies) / 2)       # one with nothing in common is never as good as one with something
    return [way for lie_, way in sorted(zip(lies, ways), key=lambda w: (-w[0], w[1]["theta"])) if lie_ >= least]


def _label(p: dict) -> str:
    return p["num"] or "pad without a number"


def _inside(e: dict, k: dict) -> bool:
    return abs(e["x"] - k["x"]) <= k["w"] / 2 and abs(e["y"] - k["y"]) <= k["h"] / 2


def _common(k: dict, e: dict) -> float:
    """The area that lies in both of these boxes."""
    w = min(k["x"] + k["w"] / 2, e["x"] + e["w"] / 2) - max(k["x"] - k["w"] / 2, e["x"] - e["w"] / 2)
    h = min(k["y"] + k["h"] / 2, e["y"] + e["h"] / 2) - max(k["y"] - k["h"] / 2, e["y"] - e["h"] / 2)
    return max(0.0, w) * max(0.0, h)


def _share(k: dict, e: dict) -> float:
    """How much of the smaller pad lies on the other one."""
    least = min(k["w"] * k["h"], e["w"] * e["h"])
    return _common(k, e) / least if least > 0 else 1.0


def _on(e: dict, k: dict) -> bool:
    """Does the fab's pad come down on this one of ours?"""
    return _inside(e, k) and _share(k, e) >= SHARE_MIN


def lie(pads: list[dict], digits: int) -> set[tuple]:
    """Where each number is, rounded to so many digits of a millimetre."""
    return {(p["num"], round(p["x"], digits) + 0.0, round(p["y"], digits) + 0.0) for p in pads}


def _places(*pads: dict) -> list[float]:
    """Where these are and how large, to a hundredth of a millimetre."""
    return [round(p[c], 2) + 0.0 for p in pads for c in ("x", "y", "w", "h")]


def misfits(kpads: list[dict], placed: list[dict]) -> tuple[list[Fault], list[Fault]]:
    """(the fab's pads that lie on another number of ours, and those that miss
    theirs), once placed. A number that is not there as often on both sides
    says nothing about which pad is meant: such a pad has to lie on one of ours,
    whichever it is, or a leg of the part stands on bare board."""
    ours, theirs, field = _by_number(kpads), _by_number(placed), _Field(kpads)
    crossed, missed = [], []
    for n, e in ((n, e) for n, es in theirs.items() if len(es) == len(ours.get(n, ())) for e in es):
        k = min(ours[n], key=lambda p: (not _on(e, p), _apart(p, e)))      # the one that it is on, or the nearest
        if _on(e, k):
            if k.get("hole") and e.get("hole") and _apart(k, e) > (
                    PIN_OFF_MM + max(0.0, k["hole"][0] - e["hole"][0]) / 2):
                missed.append(Fault(f"pin {n} is {_apart(k, e):.2f} mm from the middle of our hole", n, *_places(k, e)))
            continue
        other = min((p for p in field.by(e) if _on(e, p)), key=lambda p: _apart(p, e), default=None)
        if other:
            crossed.append(Fault(f"its {n} is on our {_label(other)}", n, other["num"]))
        else:
            missed.append(Fault(f"pad {n} is {_apart(k, e):.2f} mm from ours, {100 * _share(k, e):.0f} % on it", n,
                                *_places(k, e)))
    for e in placed:
        if not e["num"] or len(theirs[e["num"]]) != len(ours.get(e["num"], ())):
            # Or one of ours on it: a thermal pad that we draw in pieces.
            if not any(_inside(e, k) or _on(k, e) for k in field.by(e)):
                missed.append(Fault(f"its {_label(e)} is on no pad of ours", e["num"], *_places(e)))
    return crossed, missed


def as_ours(kpads: list[dict], placed: list[dict]) -> list[dict]:
    """The fab's pads, once placed, each with the number of ours that it is on."""
    return [dict(e, num=min(kpads, key=lambda p: _apart(p, e))["num"]) for e in placed]


def for_heat(name: str) -> bool:
    """Is that what the pad is called that takes a part's heat, and carries no signal of its own?"""
    return bool(_HEAT.match(name.strip().upper()))


def pad_on(kpads: list[dict], placed: list[dict], names: dict[str, str]) -> dict[str, str]:
    """{our pad number: the fab's that is on it}, of those of its pads that have one of the
    `names`. It may have one more than we, for the heat, beside ours or on one that is drawn
    long enough for both: then the name says which of the two is the pin, or else the nearer."""
    best: dict[str, tuple] = {}
    for e in placed:
        if e["num"] in names:
            k, name = min(kpads, key=lambda p: _apart(p, e)), names[e["num"]].strip().upper()
            rank = (bool(_NOTHING.match(name)) or for_heat(name), _apart(k, e))
            if k["num"] not in best or rank < best[k["num"]][0]:
                best[k["num"]] = rank, e["num"]
    return {n: num for n, (_, num) in best.items()}


def renumbered(kpads: list[dict], placed: list[dict]) -> list[Fault]:
    """Which of the fab's pads lie on a pad of ours with another number."""
    on = dict.fromkeys((e["num"], o["num"]) for e, o in zip(placed, as_ours(kpads, placed)) if e["num"])
    return [Fault(f"its {a} is on our {b or 'pad without a number'}", b, a) for a, b in on if a != b]


def _strays(kpads: list[dict], placed: list[dict]) -> list[Fault]:
    """Pads of either side that lie on none of the other, whatever their numbers."""
    def meet(e: dict, k: dict) -> bool:
        return _on(e, k) or _on(k, e)
    ours, theirs = _Field(kpads), _Field(placed)
    return ([Fault(f"its {_label(e)} is on no pad of ours", e["num"], *_places(e)) for e in placed
             if not any(meet(e, k) for k in ours.by(e))]
            + [Fault(f"our {k['num']} has none of its pads", k["num"], *_places(k)) for k in kpads
               if k["num"] and not any(meet(e, k) for e in theirs.by(k))])


def points_away(kpads: list[dict], ours: tuple | None, placed: list[dict], theirs: tuple | None,
                theta: int, origin: tuple, mirror: bool = False) -> bool:
    """Does the fab's body stand on the other side of the pads than ours?

    `ours` and `theirs` are the boxes of the two bodies, each in its own
    footprint's frame. A side-entry connector has its body beside its pins, so
    one that two libraries number from opposite ends fits pad on pad and points
    into the board. A body in the middle of its pads says nothing.
    """
    if not ours or not theirs:
        return False
    x, y = (theirs[0] + theirs[2]) / 2, (theirs[1] + theirs[3]) / 2
    x, y = turn(-x if mirror else x, y, theta)
    mine, its = _middle(kpads), _middle(placed)
    a = ((ours[0] + ours[2]) / 2 - mine[0], (ours[1] + ours[3]) / 2 - mine[1])
    b = (x + origin[0] - its[0], y + origin[1] - its[1])
    if min(math.hypot(*a), math.hypot(*b)) < BODY_OFF_MM:
        return False
    return a[0] * b[0] + a[1] * b[1] < -0.7 * math.hypot(*a) * math.hypot(*b)


def land_sizes(kpads: list[dict], placed: list[dict]) -> list[Fault]:
    """Pads whose copper area is out of proportion to the fab's footprint.

    Only pads whose number is unique on both sides are compared: a number
    shared by several pads does not say which one is which. A drawn pad is left
    out, because only the box round its copper is known here.
    """
    ours, theirs = _by_number(kpads), _by_number(placed)
    out = []
    for n in sorted(n for n in ours.keys() & theirs.keys() if len(ours[n]) == len(theirs[n]) == 1):
        k, e = ours[n][0], theirs[n][0]
        if k.get("custom") or min(k["w"], k["h"], e["w"], e["h"]) <= 0:
            continue
        ratio = k["w"] * k["h"] / (e["w"] * e["h"])
        if not LAND_AREA_MIN <= ratio <= LAND_AREA_MAX:
            out.append(Fault(f"pad {n} is {k['w']:.2f} x {k['h']:.2f} mm, JLC's {e['w']:.2f} x {e['h']:.2f} "
                             f"({ratio:.2f} of the area)", n, *(round(v, 2) for v in (k["w"], k["h"], e["w"], e["h"]))))
    return out


def _hole(size: tuple[float, float]) -> str:
    wide, long = (f"{v:.2f}" for v in size)
    return wide if wide == long else f"{wide} x {long}"


def loose_pegs(kpads: list[dict], kholes: list[tuple], pegs: list[tuple]) -> list[Fault]:
    """The fab's unplated holes, once placed, that have none of ours or one too
    small: the pegs of the part do not go in, and it does not sit. A plated hole
    takes a peg as well."""
    ours = [*kholes, *((p["x"], p["y"], p["hole"][0]) for p in kpads if p.get("hole"))]
    out = []
    for x, y, d in pegs:
        near = min(ours, key=lambda h: math.dist(h[:2], (x, y)), default=None)
        off = math.dist(near[:2], (x, y)) if near else 0.0
        facts = [round(v, 2) for v in (x, y, d, *(near or ()))]
        if near is None or off > max(d, near[2]):
            out.append(Fault(f"JLC's has a locating hole of {d:.2f} mm at ({x:.2f},{y:.2f}), ours none", "", *facts[:3]))
        elif off > PEG_TOL_MM + max(0.0, near[2] - d) / 2:
            out.append(Fault(f"a locating hole is {off:.2f} mm from JLC's", "", *facts))
        elif d - near[2] > min(HOLE_LESS_SHARE * d, HOLE_LESS_MM) + 1e-3:
            out.append(Fault(f"a locating hole is {near[2]:.2f} mm, JLC's {d:.2f}", "", *facts))
    return out


def pin_holes(kpads: list[dict], epads: list[dict]) -> list[Fault]:
    """Plated holes that the part's pins do not go into: clearly smaller than
    the fab's, or none where its footprint has one. And holes of ours for a pin
    that the part does not have: it is made to lie on its pads."""
    ours, theirs = _by_number(kpads), _by_number(epads)
    out = []
    for n in sorted(n for n in ours.keys() & theirs.keys() if len(ours[n]) == len(theirs[n]) == 1):
        k, e = ([h for h in (p.get("hole"),) if h and h[0] >= 0.4] for p in (ours[n][0], theirs[n][0]))
        if not k and not e:                 # a thinner one is a via under a thermal pad
            continue
        k, e = (ours[n][0].get("hole"), e and e[0])
        facts = [n, *(tuple(round(v, 2) for v in h) if h else None for h in (k, e))]
        if not e:
            out.append(Fault(f"pad {n} has a hole of {_hole(k)} mm, JLC's none", *facts))
        elif not k:
            out.append(Fault(f"pad {n} has no hole, JLC's one of {_hole(e)} mm", *facts))
        elif (e[0] - k[0] > min(HOLE_LESS_SHARE * e[0], HOLE_LESS_MM) + 1e-3
              or e[1] - k[1] > HOLE_LESS_SHARE * e[1] + 1e-3):
            out.append(Fault(f"pad {n} has a hole of {_hole(k)} mm, JLC's one of {_hole(e)} mm", *facts))
    return out


# ---- the size in a name -------------------------------------------------------------

# A chip part's size in hundredths of an inch, where a footprint is named by it:
# KiCad's R_0603_1608Metric, JLC's C0603 and LED0603-RD.
_CHIP = re.compile(rf"(?:[A-Za-z]+[_-]?)?({'|'.join(sorted(_values.CHIP_SIZES))})(?![0-9])")
# The body's length and width: SOIC-8_3.9x4.9mm and L_6.3x6.3_H3, but no 1x04 pins;
# 1608Metric and EIA-3528-21 in tenths of a millimetre; the fab's L3.2-W2.5 and
# CASE-B_3528. What stands behind EP is the thermal pad's. A can is named by its
# width and its height, so it is left out.
_BODIES = [re.compile(p) for p in (
    r"(?<![A-Za-z0-9.])(?P<a>\d+(?:\.\d+)?)x(?P<b>\d+(?:\.\d+)?)mm", r"_(?P<a>\d+\.\d+)x(?P<b>\d+\.\d+)(?![\d.]|mm)",
    r"(?<![A-Za-z0-9])L(?P<a>\d+(?:\.\d+)?)(?:mm)?[-_]W(?P<b>\d+(?:\.\d+)?)(?![\d.])",
    r"_(?P<aa>\d\d)(?P<bb>\d\d)Metric", r"EIA-(?P<aa>\d\d)(?P<bb>\d\d)-\d\d", r"CASE-[A-Z]_(?P<aa>\d\d)(?P<bb>\d\d)(?!\d)")]
BODY_LESS_MM, BODY_LESS_SHARE = 0.25, 0.12      # what two drawings of one body differ by


def chip_size(footprint: str) -> str | None:
    m = _CHIP.match(footprint.rpartition(":")[2])
    return m.group(1) if m else None


def body_size(footprint: str) -> tuple[float, float] | None:
    """(long side, short side) of a part's body, where the footprint's name says it."""
    name = re.split(r"EP(?=\d)", footprint.rpartition(":")[2])[0]
    if name.startswith(("CP_Elec", "C_Elec")):
        return None
    m = next((m for body in _BODIES if (m := body.search(name))), None)
    if m is None:
        return None
    said = m.groupdict()
    a, b = ((float(said["a"]), float(said["b"])) if "a" in said else (int(said["aa"]) / 10, int(said["bb"]) / 10))
    return max(a, b), min(a, b)


def another_size(ours: str, theirs: str) -> str | None:
    """What two footprint names say of the size of their parts, where that is
    not one size: `a 0603 part, ours is for 0805`."""
    a, b = chip_size(ours), chip_size(theirs)
    if a and b:
        return None if a == b else f"a {b} part, ours for {a}"
    one, two = body_size(ours), body_size(theirs)
    if one and two and any(abs(x - y) > max(BODY_LESS_MM, BODY_LESS_SHARE * max(x, y)) for x, y in zip(one, two)):
        return f"a part of {two[0]:g} x {two[1]:g} mm, ours for {one[0]:g} x {one[1]:g} mm"
    return None


# ---- pin names ------------------------------------------------------------------------

def polarity(name: str | None) -> str | None:
    n = (name or "").strip().upper()
    if n in ("K", "C", "CATHODE", "KATHODE", "-", "V-", "NEG", "NEGATIVE"):
        return "K"
    if n in ("A", "ANODE", "+", "V+", "POS", "POSITIVE"):
        return "A"
    return None


# Kinds of part that work one way round only, as the library files them, those
# with two pads that do not mind, and those whose pins go by the number the maker
# gave them. Of any other kind nothing here knows whether it does.
POLARISED = re.compile(r"diode|\bLED|light emitting|rectifier|\bESD\b|\bTVS\b|tantalum|niobium|electrolytic|\bpolymer\b|"
                       r"supercap|double[- ]layer|buzzer|microphone|\bbatter|phototrans|light sensor|infrared|"
                       r"ultraviolet|photovolt|solar", re.I)
NO_ENDS = re.compile(r"resistor|thermistor|varistor|capacitor|inductor|ferrite|\bbeads?\b|choke|\bcoils?\b|fuse|crystal|"
                     r"resonator|gas discharge|switch|button|jumper", re.I)
NUMBERED = re.compile(r"connector|terminal|header|socket", re.I)
# How the library ends the package of a part with two pads that goes either way
# round, a TVS diode that clamps both ways: SMB_L4.6-W3.6-LS5.3-BI. Ten of ten
# did, and none of two dozen one-way parts. The symbol of either may say A and K.
EITHER_WAY = re.compile(r"-BI(?![A-Za-z0-9])")
CRYSTAL = re.compile(r"^(?!.*oscillator).*crystal", re.I)


def by_number(tags: str) -> bool:
    """Do the pins of such a part go by the number that the maker gave them? `tags` is what
    each service files it under, " / " between them. The holder of a coin cell is a battery
    holder to one and a battery connector to the other: no number tells its ends then."""
    said = tags.split(" / ")
    return any(map(NUMBERED.search, said)) and not any(POLARISED.search(s) and not NUMBERED.search(s) for s in said)


# What says nothing about a pin, and a letter with a number, which may be what it
# does (address A1) or where it is (ball A1). Only another pad with the very same
# name tells these apart (wrong_names)...
_NOTHING = re.compile(r"^(|~|\d+|PIN[_ ]?\d+|N[./]?C\.?[_ ]?\d*|EP|PAD)$")
_NO_INFO = re.compile(rf"{_NOTHING.pattern}|^[A-Z]\d+$")
_IDLE = re.compile(r"^N[./]?C\.?[_ ]?\d*$")
# ... but between two of these the letter is all there is to go by: a gate is
# not a source, in a package with two transistors either.
_TRANSISTOR = re.compile(r"^[GDSBCE]\d$")
# What the pads beside the two ends of a part are called: the two inputs of a
# bridge rectifier, and the pad that takes the heat of an LED.
_INPUT = re.compile(r"^(AC|~)[ _]?\d?$")
_HEAT = re.compile(r"^(EPAD|EP|TP|TAB|THERMAL([ _]?PAD)?|HEAT[ _]?SINK)[ _]?\d?$")


def say_nothing(names) -> bool:
    """Is there no pin among these that a name says anything of?"""
    return all(_NOTHING.match((name or "").strip().upper()) for name in names)


def tell_apart(names) -> bool:
    """Does every one of these pins have a name that says which it is? Of two pins A1
    and A2 say nothing. Of three legs, two that are called A1 and A2 are not the K."""
    names = [(name or "").strip().upper() for name in names]
    return bool(names) and not any((_NO_INFO if len(names) == 2 else _NOTHING).match(name) for name in names)


def ends(names: dict[str, str]) -> dict[str, str] | None:
    """{pad number: "A" or "K"} of a part with two ends, where its pin names say
    which is which and any other pad has no name, or is an input or takes the
    heat. Of two pads one name is enough: the other one is the other end."""
    called = {n: (name or "").strip().upper() for n, name in names.items()}
    told = {n: r for n, r in ((n, polarity(name)) for n, name in called.items()) if r}
    rest = [n for n in called if n not in told]
    if len(told) == 1 and len(names) == 2 and _NO_INFO.match(called[rest[0]]):
        told[rest.pop()] = "K" if "A" in told.values() else "A"
    if sorted(told.values()) != ["A", "K"] or any(
            not (_NO_INFO.match(called[n]) or _INPUT.match(called[n]) or _HEAT.match(called[n])) for n in rest):
        return None
    return told


def by_ends(kpads: list[dict], ours: dict[str, str], knames: dict[str, str],
            epads: list[dict], theirs: dict[str, str], enames: dict[str, str]) -> tuple[list[dict], list[dict]]:
    """Both footprints with their pads called by what they are: A, K, and AC for
    the inputs of a bridge rectifier, which may change places. `ours` and
    `theirs` are the ends() of the names. Any other pad keeps its number."""
    def rest(pads: list[dict], told: dict, names: dict) -> tuple[list[str], bool]:
        """(the numbers beside the ends, does each of them have the name of an input)."""
        numbers = [n for n in _by_number(pads) if n not in told]
        return numbers, bool(numbers) and all(_INPUT.match((names.get(n) or "").strip().upper()) for n in numbers)
    (more_k, input_k), (more_e, input_e) = rest(kpads, ours, knames), rest(epads, theirs, enames)
    inputs = input_k or input_e

    def called(pads: list[dict], told: dict, more: list[str]) -> list[dict]:
        role = {**told, **(dict.fromkeys(more, "AC") if inputs else {})}
        return [dict(p, num=role.get(p["num"], p["num"])) for p in pads]
    return called(kpads, ours, more_k), called(epads, theirs, more_e)


# Different words for the same pin, as one maker and the next write them. Two words
# in one line are alike, which is less than the same: pins that changed places are
# found all the same (wrong_names).
_SYNONYMS = [frozenset(line.split()) for line in """
    GND VSS VEE V- VCC- VS- AGND DGND PGND SGND VSSA AVSS DVSS GNDA EPAD THERMAL GROUND SHIELD SHELL
    VDD VCC V+ VCC+ VS VS+ VIN
    VDD VCC 3V3
    VDD VCC 5V
    VDD VCC VBUS VUSB
    VDDIO VCCIO VIO IOVDD
    IN VIN VI INPUT
    OUT VOUT VO OUTPUT
    EN CE RUN ON CHIPEN CHIPPU
    SW LX PH PHASE VSW L
    BOOT BST BS CB CBOOT CBST VBST
    BYP BP BYPASS NR
    FLT FAULT FLAG FLG
    FB VFB ADJ VADJ VSENSE
    COMP VC ITH
    PG PGOOD PWRGD POK PWROK
    STAT CHRG CHG
    PROG ISET
    TS NTC TEMP
    RESET RST NRST RSTN NRESET RESETN RSTB RESETB
    INT IRQ NINT INTN INTB
    INT ALERT ALRT ALARM ALM
    CS SS NCS CSN CSB NSS CE NCE SCS
    SS SOFTSTART
    CLK SCK SCLK SCL
    SDA SDI SDIO
    DI SI MOSI SDI DIN IO0
    DO SO MISO SDO DOUT IO1
    WP WC IO2
    HOLD IO3
    SER DS SI DIN
    SRCLK SHCP SRCK SCK CLK
    RCLK STCP RCK LATCH LAT
    SRCLR MR CLR
    QHS Q7S SQH
    DIR AB
    DATA DQ DIO
    AD0 SA0 ADDR ADR
    WS LRCK LRCLK LRC
    BCLK BCK SCK
    TXD D
    RXD R
    DI D
    RO R
    S STB STBY
    XIN XI X1 XTAL1 XTALIN XTALP OSC1 OSCIN OSCI
    XOUT XO X2 XTAL2 XTALOUT XTALN OSC2 OSCOUT OSCO
    ANT RF RFOUT LNAIN FEED
    D+ UD+ USB+
    D- UD- USB-
    K C CATHODE
    A ANODE
    G GATE
    S SOURCE
    D DRAIN
    B BASE
    C COLLECTOR
    E EMITTER
    """.strip().splitlines()]
_XTAL_ENDS = frozenset().union(*(line for line in _SYNONYMS if line & {"XIN", "XOUT"}))
# What may be one pin or not: meant the opposite way, or only near it. Between a word
# of the one line and one of the other nothing is said.
_OPEN = [tuple(frozenset(side.split()) for side in line.split("|")) for line in (
    "EN ENABLE CE RUN ON CHIPEN | SHDN SD SHUTDOWN OFF DIS DISABLE INH INHIBIT STB STBY SLEEP", "ILIM | ISET IADJ PROG")]
_CATHODE, _ANODE = ("K", "C", "CATHODE", "KATHODE"), ("A", "ANODE")
# Pins that come in pairs, or once per channel: IN+, INP, 1IN+, IN1+, INA+ and
# D-, DM, DN1. Only behind these is a last letter read as a sign or a channel.
_STEM = r"IN|OUT|VIN|VOUT|D|USBD|TX|RX|CLK|REF|CS|SNS|SENSE|ISNS|ISENSE"
_PAIR = re.compile(rf"(\d?)({_STEM})([PNM])(\d?)")
_CHANNEL = re.compile(rf"(\d?)({_STEM}|EN|FB)(\d|[A-D])?")
_COLOUR = re.compile(r"([RGBWY])([AK])")
_SIGN = {"P": "+", "N": "-", "M": "-"}


def _names(name: str) -> set[str]:
    """The names of a pin that has several: `GPIO12/USB_D-` has two."""
    out = set()
    for tok in re.split(r"[/,()\[\]\s|]+", name.upper()):
        tok = re.sub(r"[^A-Z0-9+\-_]", "", re.sub(r"^(Q[A-H\d])'$", r"\1S", tok))       # QH' is the serial one, Q7S
        if re.fullmatch(rf"\d?(?:{_STEM})-[A-D\d]", tok) is None:
            tok = re.sub(r"(?<=[A-Z0-9])-(?=[A-Z0-9])", "_", tok)      # PC13-TAMPER
        if tok.strip("_"):
            out.add(tok.strip("_"))
    return out


def _parts(word: str) -> tuple[str, str, str]:
    """(name, sign, channel) of one word: 1IN+, IN1+, INA+ and +IN1 are all
    ("IN", "+", "1"), DP and USB_D+ differ only in the name."""
    word = re.sub(r"^U(?:S?ART)?(\d)([RT]XD?)$", r"\2\1", word.replace("_", ""))        # U0TXD is TXD0
    sign = next((c for c in word if c in "+-"), "")
    stem, channel = word.replace("+", "").replace("-", ""), ""
    if not sign:
        if m := _PAIR.fullmatch(stem):
            sign, stem = _SIGN[m[3]], m[1] + m[2] + m[4]
        elif m := _COLOUR.fullmatch(stem):
            sign, stem = "+" if m[2] == "A" else "-", m[1]
        elif stem in _CATHODE or stem in _ANODE:
            sign, stem = "-" if stem in _CATHODE else "+", ""
    elif stem in ("COM", "COMMON"):
        stem = ""
    stem = re.sub(r"^(\d)([A-Z]+)$", r"\2\1", stem)       # the inputs of a gate: 1A and A1
    m = _CHANNEL.fullmatch(stem)
    if m and bool(m[1]) != bool(m[3]):
        stem, channel = m[2], m[1] or (m[3] if m[3].isdigit() else str(" ABCD".index(m[3])))
    return stem, sign, channel


def _part_of(a: str, b: str) -> bool:
    """One is the start or the end of the other: FB and VFB, IO4 and GPIO4.
    Not GPIO1 and GPIO10, nor VS and VSS."""
    short, long = sorted((a, b), key=len)
    if len(short) < 2 or ("GND" in a or "VSS" in a) != ("GND" in b or "VSS" in b):
        return False
    return (long.startswith(short) and not (short[-1].isdigit() and long[len(short):][:1].isdigit())
            or long.endswith(short) and not (short[0].isdigit() and long[:-len(short)][-1:].isdigit()))


def _some_words(x: str, y: str) -> bool:
    """Is every word of `x` one of `y`: D+ of USB_DP, SDA of SDA_SSZ?"""
    return {_parts(w) for w in x.split("_")} <= {_parts(w) for w in y.split("_")}


SAME, LIKE = 2, 1


def _agreement(ours: str, theirs: str) -> int:
    """SAME name, LIKE it (a synonym, or one is a part of the other), or 0."""
    best = 0
    for x, y in itertools.product(_names(ours), _names(theirs)):
        (a, sa, ca), (b, sb, cb) = _parts(x), _parts(y)
        # Beside TD+, the last letter of TDN is a sign as well, and beside + a P alone.
        if sa and not sb and b[:-1] == a and b[-1] in _SIGN:
            b, sb = a, _SIGN[b[-1]]
        elif sb and not sa and a[:-1] == b and a[-1] in _SIGN:
            a, sa = b, _SIGN[a[-1]]
        if (a, sa, ca) == (b, sb, cb):
            return SAME
        if (sa and sb and sa != sb) or (ca and cb and ca != cb):
            continue                        # IN+ is not IN-, 1IN+ is not 2IN+, IN1 not VIN2
        if (any({x.replace("_", ""), y.replace("_", "")} <= g for g in _SYNONYMS)
                or a == b or (sa == sb and not (a and b))       # VS+ and VS, OUT+ and +
                or x.isalpha() and b == x + "1" or y.isalpha() and a == y + "1"         # Y and 1Y
                or _some_words(x, y) or _some_words(y, x) or _part_of(a, b)):
            best = LIKE
    return best


def names_agree(ours: str, theirs: str) -> bool | None:
    """True/False, or None when one of the two names says nothing by itself (a bare
    number, a letter with a number), or the two say nothing of each other (_OPEN)."""
    a, b = ours.strip().upper(), theirs.strip().upper()
    if _NOTHING.match(a) or _NOTHING.match(b):
        return None
    if (_NO_INFO.match(a) or _NO_INFO.match(b)) and not (_TRANSISTOR.match(a) and _TRANSISTOR.match(b)):
        return True if _agreement(a, b) == SAME else None
    if _TRANSISTOR.match(a) and _TRANSISTOR.match(b):
        return a == b
    return _agreement(a, b) > 0 or (None if any(
        one & _names(x) and two & _names(y) for one, two in _OPEN for x, y in ((a, b), (b, a))) else False)


def at_others(ours: dict[str, str], theirs: dict[str, str]) -> dict[str, str]:
    """{the fab's pad number: ours} by the names of the pins, where each of them has its
    name at exactly one pad of the fab's, and not all of them at their own. Else {}."""
    to = {}
    for n, name in ours.items():
        there = [m for m, other in theirs.items() if names_agree(name, other)]
        if len(there) != 1:
            return {}
        to[there[0]] = n
    return to if len(to) == len(ours) and any(m != n for m, n in to.items()) else {}


def _in_a_row(name: str) -> tuple[str, int] | None:
    """(word, number) of a name that is one of several: ("D", 0) of D0 and of 0D."""
    m = re.fullmatch(r"(.*?)(\d+)(\D*)", re.sub(r"[^A-Z0-9+\-]", "", name.upper()))
    return (m[1] + m[3], int(m[2])) if m else None


# The ports of a chip, which its maker has numbered: PA1 is another pin than PA0. An
# array of diodes has IO1 to IO4 as well, all alike, and beside them only these.
_PORT = re.compile(r"(?:GPIO|PIO|GP|IO|PORT|PT|P)[A-Z]?|R[A-H]|AN|ADC")
_RAIL = re.compile(r"(GND|VSS|VCC|VDD|VBUS|VP|VN|V?REF|COM(MON)?|E?PAD|EP|TAB|SHIELD|SHLD)\d?")


def _counted_alike(ours: dict[str, str], theirs: dict[str, str]) -> dict[str, str]:
    """Our names as the fab counts them: one library has D0 to D7 where another has
    1D to 8D. By the pins that both sides have in such a row, and only where one of
    the two counts from 0. Never the ports of a chip."""
    array = all((_in_a_row(name) or ("",))[0] == "IO" or say_nothing([name]) or _RAIL.fullmatch(name.strip().upper())
                for name in (*ours.values(), *theirs.values()))
    rows: list[dict[str, dict[str, int]]] = [{}, {}]
    for row, names in zip(rows, (ours, theirs)):
        for n, name in names.items():
            if at := _in_a_row(name):
                row.setdefault(at[0], {})[n] = at[1]
    out = dict(ours)
    for word in rows[0].keys() & rows[1].keys():
        a, b = rows[0][word], rows[1][word]
        apart = [b[n] - a[n] for n in a.keys() & b.keys()]
        by = max(apart, key=apart.count, default=0)
        if (by in (1, -1) and apart.count(by) > max(1, apart.count(0)) and (0 in a.values()) != (0 in b.values())
                and (array or not _PORT.fullmatch(word))):
            out.update({n: re.sub(r"\d+(?=\D*$)", str(a[n] + by), ours[n]) for n in a})
    return out


def either_end(names: dict[str, str]) -> dict[str, str]:
    """The names of a crystal's pins, with one for both of its ends: it goes on either
    way round, whatever the pins of the chip are called that they are named by."""
    return {n: "X" if {w.replace("_", "") for w in _names(name)} & _XTAL_ENDS else name for n, name in names.items()}


def wrong_names(ours: dict[str, str], theirs: dict[str, str], nets: dict[str, str] | None = None,
                crystal: bool = False) -> tuple[list[Fault], list[str]]:
    """(pins that have another name at the fab, pins compared), by pad number.

    Where the fab has our name on another pad, and that pad has another name with
    us, two pins have changed places. Then it does not count that the two names
    here are alike, or that one of them says little: `A1`, `NC`. But two pads that
    our board joins (`nets`: what each is on, NC for nothing) may change places. A
    pin that we use and the fab calls NC is wrong too, unless we only ground it.
    Which end of a `crystal` is which does not matter.
    """
    wrong, compared = [], []
    written = ours, theirs
    if crystal:
        ours, theirs = either_end(ours), either_end(theirs)
    nets, names = nets or {}, _counted_alike(ours, theirs)
    rows: dict[str, list[tuple]] = {}           # by our word: the word and the number of both sides, for each pin
    for n in ours.keys() & theirs.keys():
        if at := _in_a_row(ours[n]):
            rows.setdefault(at[0], []).append((*at, *(_in_a_row(theirs[n]) or ("", 0))))

    def moved(n: str, least: int) -> str | None:
        """The pad where the fab has the name that we have here, in place of another."""
        return next((m for m, name in sorted(theirs.items(), key=lambda t: (len(t[0]), t[0]))
                     if m != n and _agreement(names[n], name) >= least and _agreement(names.get(m, ""), name) < least
                     and not (nets.get(n) and nets.get(m) == nets.get(n))), None)

    def other_end(row: list[tuple]) -> bool:
        """Does the fab count this row from the other end, the whole of it?"""
        return len(row) > 3 and all(w == v for w, _a, v, _b in row) and len({a + b for _w, a, _v, b in row}) == 1

    def only_counted(n: str) -> bool:
        """Is that all there is to the other name of this pin: a row of four or more, which
        the fab counts from the other end, and so it does each row that goes with it? The
        inputs and the outputs of the second bank of a 74HC244 are such rows. With only its
        inputs a driver would switch other outputs, and a row alone has an order."""
        word = (_in_a_row(ours[n]) or ("",))[0]
        both = [row for other, row in rows.items() if len(row) == len(rows.get(word, ()))
                and re.sub(r"\D", "", other) == re.sub(r"\D", "", word)]       # the same bank: 2A and 2Y
        return len(both) > 1 and all(map(other_end, both)) and not _PORT.fullmatch(word)

    for n in sorted(ours.keys() & theirs.keys(), key=lambda s: (len(s), s)):
        said, b = ours[n].strip().upper(), theirs[n].strip().upper()
        if _NOTHING.match(said) or n in (said, b) and _NO_INFO.match(n):        # A1, and that is the name of the ball
            continue
        a = names[n].strip().upper()
        agree = names_agree(a, b)
        if agree and _agreement(a, b) == SAME:
            compared.append(n)
            continue
        idle = bool(_IDLE.match(b)) and not _NO_INFO.match(a)
        home = moved(n, SAME) or (moved(n, LIKE) if idle else None)
        if idle and nets.get(n, "NC") != "NC" and _agreement(a, "GND") == 0:
            agree = False
        if agree is None and not home:
            continue
        compared.append(n)
        if home or not agree:
            mine, its = (side[n] for side in written)
            wrong.append(Fault(f"{n}: ours {mine!r}, JLC {its!r}" + (f", with {written[1][home]!r} on {home}" if home else ""),
                               n, mine.strip().upper(), its.strip().upper(), moved=bool(home) and not only_counted(n)))
    return wrong, compared


def left_open(ours: dict[str, str], theirs: dict[str, str], nets: dict[str, str]) -> list[str]:
    """The pins that are called NC with us and are on nothing, and that do something at
    the fab: one with FB there is a part to be set, and not the fixed one that was meant."""
    return [f"{n}: {theirs[n]}" for n in sorted(ours.keys() & theirs.keys(), key=lambda s: (len(s), s))
            if nets.get(n) == "NC" and _IDLE.match(ours[n].strip().upper())
            and not re.match(rf"{_NO_INFO.pattern}|^(DNC|DNU|N/?U|RSVD?|RES(ERVED)?|TEST|TP|IC)\d*$", theirs[n].strip().upper())]


def library_numbers(pads: list[dict]) -> set[str]:
    """Pad numbers the library footprint offers. A USB-C library pad named
    `A1B12` is our A1 and our B12 joined, so its parts count too."""
    out = set()
    for p in pads:
        num = p["num"]
        if not num:
            continue
        out.add(num)
        parts = re.findall(r"[A-Z]+\d+", num.upper())
        if "".join(parts) == num.upper():
            out.update(parts)
    return out
