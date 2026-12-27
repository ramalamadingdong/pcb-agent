"""One part as the fab's own library has it, and how ours compares with it.

The fab places ITS footprint for a part number at the position and angle of
the CPL. This module reads that footprint, its symbol and its value from the
library JLCPCB's placement preview draws (JLCEDA/EasyEDA), and compares them
with ours: pads, holes, body, pin names, value. It says what differs and by how
much. What of that is a fault is assembly_check.py's to decide.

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
        return float(fields[i] or 0)
    except (IndexError, ValueError):
        return 0.0


def parse_library_part(d: dict) -> dict | None:
    """{"name": package, "part": maker's number, "tags": what kind of part,
        "says": measures() of its value, "names": {pad number: pin name},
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
            px, py = float(f[2]), float(f[3])
            pts = [float(v) for v in f[10].split()] if f[1] == "POLYGON" else []
            if len(pts) >= 6:                  # drawn copper: the centre of the drawing
                px = (min(pts[0::2]) + max(pts[0::2])) / 2
                py = (min(pts[1::2]) + max(pts[1::2])) / 2
            w, h = float(f[4]) * UNIT_MM, float(f[5]) * UNIT_MM
            if abs((float(f[11] or 0) % 180) - 90) < 1:
                w, h = h, w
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
            "says": measures(f"{para.get('Value') or ''} {res.get('description') or ''}"),
            "pads": pads, "names": names, "holes": holes,
            "body": (min(x for x, _ in silk), min(y for _, y in silk),
                     max(x for x, _ in silk), max(y for _, y in silk)) if silk else None}


# The attributes of the parts service that say what a part is.
_RATINGS = ("Resistance", "Capacitance", "Inductance", "Frequency", "Voltage Rating",
            "Voltage - Rated", "Rated Voltage")


def stock_of(lcsc: str) -> dict | None:
    """What the parts service says about one part number, or None."""
    d = http_json(STOCK_URL, {"keyword": lcsc, "currentPage": 1, "pageSize": 10})
    for c in ((d.get("data") or {}).get("componentPageInfo") or {}).get("list") or []:
        if c.get("componentCode") == lcsc:
            cls = ("basic" if c.get("componentLibraryType") == "base"
                   else "preferred" if c.get("preferredComponentFlag") else "extended")
            prices = c.get("componentPrices") or []
            said = " ".join(str(a.get("attribute_value_name") or "") for a in c.get("attributes") or []
                            if str(a.get("attribute_name_en")) in _RATINGS)
            return {"stock": int(c.get("stockCount") or 0), "class": cls,
                    "unit_usd": prices[0].get("productPrice") if prices else None,
                    "part": c.get("componentModelEn") or "", "says": measures(said)}
    return None


# ---- pads ---------------------------------------------------------------------------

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


def _middle(pads: list[dict]) -> tuple[float, float]:
    """The centre of the box round all of them."""
    xs = [v for p in pads for v in (p["x"] - p["w"] / 2, p["x"] + p["w"] / 2)]
    ys = [v for p in pads for v in (p["y"] - p["h"] / 2, p["y"] + p["h"] / 2)]
    return (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2


def _pair_holes(ours: list[tuple], theirs: list[tuple]) -> list[tuple]:
    """[(ours, theirs)], one to one, with the least total distance. Of more than
    six each takes the nearest that is left."""
    if not ours or len(ours) != len(theirs):
        return []
    if len(ours) > 6:
        left, out = list(theirs), []
        for a in ours:
            out.append((a, left.pop(min(range(len(left)), key=lambda i: math.dist(a[:2], left[i][:2])))))
        return out
    best = min(itertools.permutations(theirs),
               key=lambda p: sum(math.dist(a[:2], b[:2]) for a, b in zip(ours, p)))
    return list(zip(ours, best))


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
    them on each side. Else, and with `by_place`, by nearest place, with the
    footprints laid middle on middle.

    Pads decide the turn. Where both footprints have the same number of
    unplated holes, the holes then decide the position: a locating peg goes in
    its hole or the part does not sit, while two libraries' pads for one part
    may be drawn longer on one side. A shift that takes the pads off ours is
    not that, and is not made.

    `kbody` and `ebody` are the boxes of the two bodies (points_away). Where
    the pads fit more than one way, a turn that points the body away from ours
    is left out, and so is one whose pegs do not go in: a connector with a thick
    peg at one end and a thin one at the other goes in one way.

    Returns theta (degrees to ADD to the CPL rotation) and at ({turn: origin}
    of every turn that fits as well), origin (the library origin in our
    footprint frame), placed (its pads there), err/mean (distance between pad
    centres), dsize, hole_shift, and what does not fit: away (its body points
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
        if numbers:
            dx = sum(p["x"] for p in ks) / len(ks) - sum(p["x"] for p in es) / len(es)
            dy = sum(p["y"] for p in ks) / len(ks) - sum(p["y"] for p in es) / len(es)
        else:
            dx, dy = (a - b for a, b in zip(_middle(ks), _middle(es)))
        es = turned(es, 0, dx, dy)
        pairs = [(k, min((e for e in es if not numbers or e["num"] == k["num"]),
                         key=lambda e: _apart(e, k))) for k in ks]
        mean = sum(_apart(*p) for p in pairs) / len(pairs)
        placed = turned(epads, th, dx, dy)
        pegs = [(*turn(x, y, th), d) for x, y, d in eholes]
        shift = 0.0
        hp = _pair_holes(list(kholes), [(x + dx, y + dy, d) for x, y, d in pegs])
        if hp:
            sx = sum(a[0] - b[0] for a, b in hp) / len(hp)
            sy = sum(a[1] - b[1] for a, b in hp) / len(hp)
            moved = turned(placed, 0, sx, sy)
            if not any(off(moved)):
                placed, dx, dy, shift = moved, dx + sx, dy + sy, math.hypot(sx, sy)
                pairs = [(k, dict(e, x=e["x"] + sx, y=e["y"] + sy)) for k, e in pairs]
        crossed, missed = off(placed)
        return {"theta": th, "by": "number" if numbers else "place", "n": len(pairs),
                "origin": (dx, dy), "placed": placed, "mean": mean,
                "err": max(_apart(*p) for p in pairs),
                "dsize": max(max(abs(e["w"] - k["w"]), abs(e["h"] - k["h"])) for k, e in pairs),
                "hole_shift": shift,
                "away": points_away(kpads, kbody, placed, ebody, th, (dx, dy), mirror),
                "loose": loose_pegs(kpads, kholes, [(x + dx, y + dy, d) for x, y, d in pegs]),
                "crossed": crossed, "missed": missed, "fits": not crossed and not missed}

    found = [laid(th) for th in (0, 90, 180, 270)]
    going = [r for r in found if r["fits"]]
    if going:                   # the pads say which turns, the body and the pegs which of those
        sits = min((r["away"], bool(r["loose"])) for r in going)
        found = [r for r in going if (r["away"], bool(r["loose"])) == sits]
    least = min(r["mean"] for r in found)
    found = [r for r in found if r["mean"] < least + 0.01]
    best = min(found, key=lambda r: (round(r["mean"], 6), r["theta"]))
    best["at"] = {r["theta"]: r["origin"] for r in found}
    return best


def _label(p: dict) -> str:
    return p["num"] or "pad without a number"


def _inside(e: dict, k: dict) -> bool:
    return abs(e["x"] - k["x"]) <= k["w"] / 2 and abs(e["y"] - k["y"]) <= k["h"] / 2


def _share(k: dict, e: dict) -> float:
    """How much of the smaller pad lies on the other one."""
    w = min(k["x"] + k["w"] / 2, e["x"] + e["w"] / 2) - max(k["x"] - k["w"] / 2, e["x"] - e["w"] / 2)
    h = min(k["y"] + k["h"] / 2, e["y"] + e["h"] / 2) - max(k["y"] - k["h"] / 2, e["y"] - e["h"] / 2)
    least = min(k["w"] * k["h"], e["w"] * e["h"])
    return max(0.0, w) * max(0.0, h) / least if least > 0 else 1.0


def _on(e: dict, k: dict) -> bool:
    """Does the fab's pad come down on this one of ours?"""
    return _inside(e, k) and _share(k, e) >= SHARE_MIN


def misfits(kpads: list[dict], placed: list[dict]) -> tuple[list[str], list[str]]:
    """(the fab's pads that lie on another number of ours, and those that miss
    theirs), once placed. A number that is not there as often on both sides
    says nothing about which pad is meant: such a pad has to lie on one of ours,
    whichever it is, or a leg of the part stands on bare board."""
    ours, theirs = _by_number(kpads), _by_number(placed)
    crossed, missed = [], []
    for n, e in ((n, e) for n, es in theirs.items() if len(es) == len(ours.get(n, ())) for e in es):
        k = min(ours[n], key=lambda p: _apart(p, e))
        if _on(e, k):
            if k.get("hole") and e.get("hole") and _apart(k, e) > (
                    PIN_OFF_MM + max(0.0, k["hole"][0] - e["hole"][0]) / 2):
                missed.append(f"pin {n} is {_apart(k, e):.2f} mm from the middle of our hole")
            continue
        near = min(kpads, key=lambda p: _apart(p, e))
        if near["num"] != n and _apart(near, e) < _apart(k, e) - 0.05:
            crossed.append(f"its {n} is on our {_label(near)}")
        elif not k.get("custom"):           # the size of a custom pad is only its anchor's
            missed.append(f"pad {n} is {_apart(k, e):.2f} mm from ours, {100 * _share(k, e):.0f} % on it")
    for e in placed:
        if not e["num"] or len(theirs[e["num"]]) != len(ours.get(e["num"], ())):
            if not (any(_inside(e, k) for k in kpads)
                    or min(kpads, key=lambda p: _apart(p, e)).get("custom")):
                missed.append(f"its {_label(e)} is on no pad of ours")
    return crossed, missed


def as_ours(kpads: list[dict], placed: list[dict]) -> list[dict]:
    """The fab's pads, once placed, each with the number of ours that it is on."""
    return [dict(e, num=min(kpads, key=lambda p: _apart(p, e))["num"]) for e in placed]


def renumbered(kpads: list[dict], placed: list[dict]) -> list[str]:
    """Which of the fab's pads lie on a pad of ours with another number."""
    on = dict.fromkeys((e["num"], _label(o)) for e, o in zip(placed, as_ours(kpads, placed)) if e["num"])
    return [f"its {a} is on our {b}" for a, b in on if a != b]


def _strays(kpads: list[dict], placed: list[dict]) -> list[str]:
    """Pads of either side that lie on none of the other, whatever their numbers."""
    return ([f"its {_label(e)} is on no pad of ours" for e in placed if not any(_on(e, k) for k in kpads)]
            + [f"our {k['num']} has none of its pads" for k in kpads
               if k["num"] and not any(_on(e, k) or _on(k, e) for e in placed)])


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


def land_sizes(kpads: list[dict], epads: list[dict], theta: int) -> list[str]:
    """Pads whose copper area is out of proportion to the fab's footprint.

    Only pads whose number is unique on both sides are compared: a number
    shared by several pads does not say which one is which. A custom pad is
    left out, because the size in its file is its anchor's, not its copper's.
    """
    ours, theirs = _by_number(kpads), _by_number(turned(epads, theta))
    out = []
    for n in sorted(n for n in ours.keys() & theirs.keys() if len(ours[n]) == len(theirs[n]) == 1):
        k, e = ours[n][0], theirs[n][0]
        if k.get("custom") or min(k["w"], k["h"], e["w"], e["h"]) <= 0:
            continue
        ratio = k["w"] * k["h"] / (e["w"] * e["h"])
        if not LAND_AREA_MIN <= ratio <= LAND_AREA_MAX:
            out.append(f"pad {n} is {k['w']:.2f} x {k['h']:.2f} mm, JLC's {e['w']:.2f} x {e['h']:.2f} "
                       f"({ratio:.2f} of the area)")
    return out


def _hole(size: tuple[float, float]) -> str:
    return f"{size[0]:.2f}" if size[1] - size[0] < 0.01 else f"{size[0]:.2f} x {size[1]:.2f}"


def loose_pegs(kpads: list[dict], kholes: list[tuple], pegs: list[tuple]) -> list[str]:
    """The fab's unplated holes, once placed, that have none of ours or one too
    small: the pegs of the part do not go in, and it does not sit. A plated hole
    takes a peg as well."""
    ours = [*kholes, *((p["x"], p["y"], p["hole"][0]) for p in kpads if p.get("hole"))]
    out = []
    for x, y, d in pegs:
        near = min(ours, key=lambda h: math.dist(h[:2], (x, y)), default=None)
        off = math.dist(near[:2], (x, y)) if near else 0.0
        if near is None or off > max(d, near[2]):
            out.append(f"JLC's has a locating hole of {d:.2f} mm at ({x:.2f},{y:.2f}), ours none")
        elif off > PEG_TOL_MM + max(0.0, near[2] - d) / 2:
            out.append(f"a locating hole is {off:.2f} mm from JLC's")
        elif d - near[2] > min(HOLE_LESS_SHARE * d, HOLE_LESS_MM) + 1e-3:
            out.append(f"a locating hole is {near[2]:.2f} mm, JLC's {d:.2f}")
    return out


def pin_holes(kpads: list[dict], epads: list[dict]) -> list[str]:
    """Plated holes that the part's pins do not go into: clearly smaller than
    the fab's, or none where its footprint has one."""
    ours, theirs = _by_number(kpads), _by_number(epads)
    out = []
    for n in sorted(n for n in ours.keys() & theirs.keys() if len(ours[n]) == len(theirs[n]) == 1):
        k, e = ours[n][0].get("hole"), theirs[n][0].get("hole")
        if not e or e[0] < 0.4:             # no pin: a via under a thermal pad
            continue
        if not k:
            out.append(f"pad {n} has no hole, JLC's one of {_hole(e)} mm")
        elif (e[0] - k[0] > min(HOLE_LESS_SHARE * e[0], HOLE_LESS_MM) + 1e-3
              or e[1] - k[1] > HOLE_LESS_SHARE * e[1] + 1e-3):
            out.append(f"pad {n} has a hole of {_hole(k)} mm, JLC's one of {_hole(e)} mm")
    return out


# A chip part's size in hundredths of an inch, where a footprint is named by it:
# KiCad's R_0603_1608Metric, JLC's C0603 and LED0603-RD.
_CHIP = re.compile(r"(?:[A-Za-z]+[_-]?)?(01005|0201|0402|0603|0805|1206|1210|1812|2010|2512)(?![0-9])")


def chip_size(footprint: str) -> str | None:
    m = _CHIP.match(footprint.rpartition(":")[2])
    return m.group(1) if m else None


# ---- pin names ------------------------------------------------------------------------

def polarity(name: str | None) -> str | None:
    n = (name or "").strip().upper()
    if n in ("K", "C", "CATHODE", "-", "KATHODE"):
        return "K"
    if n in ("A", "ANODE", "+"):
        return "A"
    return None


# Kinds of part that work one way round only, as the library files them, and
# those whose pins go by the number the maker gave them.
POLARISED = re.compile(r"diode|\bLED|light emitting|tantalum|electrolytic|\bpolymer\b|supercap", re.I)
NUMBERED = re.compile(r"connector|terminal|header|socket", re.I)
# How the library ends the package of a part with two pads that goes either way
# round, a TVS diode that clamps both ways: SMB_L4.6-W3.6-LS5.3-BI. Ten of ten
# did, and none of two dozen one-way parts. The symbol of either may say A and K.
EITHER_WAY = re.compile(r"-BI(?![A-Za-z0-9])")

# What says nothing about a pin: a number, with a letter before it or not...
_NO_INFO = re.compile(r"^(|~|\d+|[A-Z]?\d+|PIN[_ ]?\d+|NC|N/C|EP|PAD)$")
# ... but between two of these the letter is all there is to go by: a gate is
# not a source, in a package with two transistors either.
_TRANSISTOR = re.compile(r"^[GDSBCE]\d$")


def ends(names: dict[str, str]) -> dict[str, str] | None:
    """{pad number: "A" or "K"} of a part with two ends, where its pin names say
    which is which and any other pad has no name. Of two pads one name is
    enough: the other one is the other end."""
    told = {n: r for n, r in ((n, polarity(name)) for n, name in names.items()) if r}
    rest = [n for n in names if n not in told]
    if len(told) == 1 and len(names) == 2 and _NO_INFO.match((names[rest[0]] or "").strip().upper()):
        told[rest.pop()] = "K" if "A" in told.values() else "A"
    if sorted(told.values()) != ["A", "K"] or any(
            not _NO_INFO.match((names[n] or "").strip().upper()) for n in rest):
        return None
    return told


# Different words for the same pin. Deliberately short: a synonym table that
# grows until everything agrees is a check that passes forever.
_GROUND = {"GND", "VSS", "VEE", "V-", "VCC-", "VS-", "AGND", "DGND", "PGND", "EPAD", "THERMAL",
           "GROUND"}
_SYNONYMS = [_GROUND, {"VDD", "VCC", "V+", "VCC+"}, {"DO", "SO", "MISO", "SDO"},
             {"DI", "SI", "MOSI", "SDI"}, {"K", "C", "CATHODE"}, {"A", "ANODE"},
             {"CS", "SS", "NCS", "CSN"}, {"CLK", "SCK", "SCLK"}]
_CATHODE, _ANODE = ("K", "C", "CATHODE", "KATHODE"), ("A", "ANODE")
# Pins that come in pairs, or once per channel: IN+, INP, 1IN+, IN1+, INA+ and
# D-, DM, DN1. Only behind these is a last letter read as a sign or a channel.
_STEM = r"IN|OUT|VIN|VOUT|D|USBD|TX|RX|CLK|REF|CS|SNS|SENSE|ISNS|ISENSE"
_PAIR = re.compile(rf"(\d?)({_STEM})([PNM])(\d?)")
_CHANNEL = re.compile(rf"(\d?)({_STEM}|EN|FB)(\d|[A-D])?")
_COLOUR = re.compile(r"([RGBWY])([AK])")


def _names(name: str) -> set[str]:
    """The names of a pin that has several: `GPIO12/USB_D-` has two."""
    out = set()
    for tok in re.split(r"[/,()\[\]\s|]+", name.upper()):
        tok = re.sub(r"[^A-Z0-9+\-_]", "", tok)
        if re.fullmatch(rf"\d?(?:{_STEM})-[A-D\d]", tok) is None:
            tok = re.sub(r"(?<=[A-Z0-9])-(?=[A-Z0-9])", "_", tok)      # PC13-TAMPER
        if tok.strip("_"):
            out.add(tok.strip("_"))
    return out


def _parts(word: str) -> tuple[str, str, str]:
    """(name, sign, channel) of one word: 1IN+, IN1+, INA+ and +IN1 are all
    ("IN", "+", "1"), DP and USB_D+ differ only in the name."""
    word = word.replace("_", "")
    sign = next((c for c in word if c in "+-"), "")
    stem, channel = word.replace("+", "").replace("-", ""), ""
    if not sign:
        if m := _PAIR.fullmatch(stem):
            sign, stem = "+" if m[3] == "P" else "-", m[1] + m[2] + m[4]
        elif m := _COLOUR.fullmatch(stem):
            sign, stem = "+" if m[2] == "A" else "-", m[1]
        elif stem in _CATHODE or stem in _ANODE:
            sign, stem = "-" if stem in _CATHODE else "+", ""
    elif stem in ("COM", "COMMON"):
        stem = ""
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


def _agreement(ours: str, theirs: str) -> int:
    """3 the same name, 2 a synonym, 1 a part of the other, 0 neither."""
    best = 0
    for x, y in itertools.product(_names(ours), _names(theirs)):
        (a, sa, ca), (b, sb, cb) = _parts(x), _parts(y)
        if x.replace("_", "") == y.replace("_", "") or ((a, sa, ca) == (b, sb, cb)):
            return 3
        if (sa and sb and sa != sb) or (a == b and ca and cb and ca != cb):
            continue                        # IN+ is not IN-, 1IN+ is not 2IN+
        if any(x in g and y in g for g in _SYNONYMS):
            best = 2
        elif (a == b or (sa and sa == sb and not (a and b))         # VS and VS+, A and COM+
              or _some_words(x, y) or _some_words(y, x) or _part_of(a, b)):
            best = max(best, 1)
    return best


def names_agree(ours: str, theirs: str) -> bool | None:
    """True/False, or None when either side says nothing (a bare number)."""
    a, b = (ours or "").strip().upper(), (theirs or "").strip().upper()
    if _TRANSISTOR.match(a) and _TRANSISTOR.match(b):
        return a == b
    if _NO_INFO.match(a) or _NO_INFO.match(b):
        return None
    return _agreement(a, b) > 0


def wrong_names(ours: dict[str, str], theirs: dict[str, str]) -> tuple[list[str], int]:
    """(pins that have another name at the fab, pins compared), by pad number.

    A loose match, a synonym or a part of the name, does not count when the fab
    has exactly our name on another pin and we do not: that is two pins swapped.
    """
    def exact(a: str, b: str) -> bool:
        return names_agree(a, b) is True and _agreement(a, b) == 3
    wrong, compared = [], 0
    for n in sorted(ours.keys() & theirs.keys(), key=lambda s: (len(s), s)):
        agree = names_agree(ours[n], theirs[n])
        if agree is None:
            continue
        compared += 1
        if agree and exact(ours[n], theirs[n]):
            continue
        home = next((m for m, name in sorted(theirs.items()) if m != n and exact(ours[n], name)
                     and not (m in ours and exact(ours[m], name))), None)
        if not agree or home:
            wrong.append(f"{n}: ours {ours[n]!r}, JLC {theirs[n]!r}"
                         + (f", with {ours[n]!r} on {home}" if home else ""))
    return wrong, compared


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
        if len(parts) > 1 and "".join(parts) == num.upper():
            out.update(parts)
    return out


# ---- values ------------------------------------------------------------------------------

_PREFIX = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9, "": 1.0}
_OHM = "Ω"             # Greek capital omega; the ohm sign U+2126 is made into it
_UNIT = {_OHM: "ohm", "OHM": "ohm", "OHMS": "ohm", "R": "ohm", "F": "F", "H": "H", "HZ": "Hz", "V": "V"}
_VALUE = re.compile(rf"(\d+(?:\.\d+)?)([pnumkKMG]?)({_OHM}|ohms?|OHMS?|R|F|H|Hz|HZ|hz|V)?")
_LETTER_AS_POINT = re.compile(rf"(\d*)([RrkKMmunp])(\d+)({_OHM}|F|H)?")


def measures(text: str) -> dict[str, list[float]]:
    """The values written in a line, by unit, in their order: {"F": [4.7e-6],
    "V": [50.0]} for `4.7uF 50V`.

    Under "" are those without a unit that have a prefix, `10K` or `2u2`: they
    fit whatever the other side is. A bare `104` or `0603` says nothing.
    """
    out: dict[str, list[float]] = {}
    for sign, plain in (("Ω", _OHM), ("µ", "u"), ("μ", "u")):     # ohm, micro, mu
        text = (text or "").replace(sign, plain)
    for tok in re.split(r"[\s/,;()|_@]+", text):
        tok = tok.strip("±~")                                   # plus-minus
        if m := _VALUE.fullmatch(tok):
            number, prefix, unit = m.groups()
            if not prefix and not unit:
                continue
            value = float(number) * _PREFIX[prefix]
        elif m := _LETTER_AS_POINT.fullmatch(tok):
            whole, prefix, part, unit = m.groups()
            if not whole and (prefix not in "Rr" or len(part) < 2):
                continue                # K7, M3, U1 and R1 are names; R05 is a value
            value = float(f"{whole or 0}.{part}") * (1.0 if prefix in "Rr" else _PREFIX[prefix])
            unit = unit or ("R" if prefix in "Rr" else "")
        else:
            continue
        out.setdefault(_UNIT.get((unit or "").upper(), ""), []).append(value)
    return out


def _written(value: float, unit: str) -> str:
    for letter, size in (("G", 1e9), ("M", 1e6), ("k", 1e3), ("", 1.0), ("m", 1e-3), ("u", 1e-6),
                         ("n", 1e-9), ("p", 1e-12)):
        if value >= size * 0.9995:
            return f"{value / size:.4g} {letter}{unit}"
    return f"{value:g} {unit}"


def value_of(comment: str, says: dict[str, list[float]]) -> tuple[bool, str | None]:
    """(could it be compared, how a BOM line contradicts the part its number is).

    The first value of the line is the part's own; `10uH 3A 20mR` is an
    inductor. The voltage of a capacitor must be covered by its rating.
    """
    ours = measures(comment)
    unit = next((u for u in ours if u != "V"), None)
    theirs = [u for u in says if u != "V"]
    if unit is None or not theirs:
        return False, None
    want = ours[unit][0]
    against = theirs if unit == "" else [unit] if unit in theirs else []
    if not any(math.isclose(want, v, rel_tol=0.01, abs_tol=1e-15) for u in against for v in says[u]):
        have = against[0] if against else theirs[0]
        return True, (f"the BOM says {_written(want, unit or have)}, "
                      f"the part is {_written(says[have][0], have)}")
    if says.get("F") and ours.get("V") and says.get("V") and max(ours["V"]) > max(says["V"]) * 1.001:
        return True, f"the BOM says {max(ours['V']):g} V, the part is rated {max(says['V']):g} V"
    return True, None


def _plain(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", text.upper())


def same_part(comment: str, part: str) -> bool | None:
    """Does a BOM line name this part? True: `TPS54331` for TPS54331DDAR.
    False: a relative, `AO3401A` for AO3400A, which is the usual slip in a part
    number. None: it names nothing like it."""
    ours, theirs = _plain(comment), _plain(part)
    if not ours or not theirs:
        return None
    if ours in theirs or theirs in ours:
        return True
    words = [w for w in (_plain(t) for t in re.split(r"[\s,;()]+", comment))
             if len(w) >= 4 and re.search(r"\d", w) and re.search(r"[A-Z]", w)]
    if any(w in theirs or theirs in w for w in words):
        return True
    if any(w[:4] == theirs[:4] and re.search(r"[A-Z]", w[:4]) for w in words):
        return False
    return None
