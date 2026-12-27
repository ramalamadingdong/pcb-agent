#!/usr/bin/env python3
"""The assembly files, checked against the fab's own data. A gate, like DRC.

Gerbers can pass every check while the placement file is wrong: the fab
places ITS library footprint at the CPL's position and rotation, and that
footprint is not always drawn the way round, or about the same origin, as
the KiCad one. A board that is electrically perfect and assembled with the
charger turned 90 degrees is still scrap. So the BOM and CPL get the same
treatment as copper: measured, against something this pipeline did not
generate, with a PASS/FAIL verdict that `make check` reads.

Four checks, each against an OUTSIDE source:

  placement  every assembled part against the footprint JLCPCB's library
             holds for its LCSC number (the JLCEDA/EasyEDA Official Library,
             which is what JLC's placement preview draws). The rotation and
             origin offset that land the library footprint on ours, pad
             number for pad number, must be what the CPL says. Two-pin
             polarised parts are paired by anode/cathode, not by pad number:
             the library numbers some LEDs 1 = anode and others 1 = cathode.
  pinout     the library footprint's pad numbers against ours, and the
             library symbol's pin names against the netlist's PinName column
             (or [[libs.symbols]] pins). A part whose library pinout is not
             the one the netlist was written from is the wrong part number.
  lands      each pad's copper area against the library footprint's. The two
             are drawn by different hands, so only a pad under half or over
             two and a half times the fab's fails; accept it (kind "lands")
             when the part's own land drawing is the reason.
  stock      JLCPCB's parts service: every BOM line must cover the batch
             ([fab.jlc] boards, or --boards).

Per-board evidence outranks the library. `[[fab.jlc.proven]]` (see
_assembly.py) names a placement that was built correctly on a real order;
the part is still measured and still printed, as `proven:`, and is not
failed for disagreeing with the library -- the library has been wrong about
parts that were assembled right. `[[fab.jlc.accept]]` does the same for a
pinout, lands or stock finding, with a reason; an entry that matches nothing fails.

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

import csv
import datetime
import hashlib
import itertools
import json
import math
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _assembly  # noqa: E402
import _boardtext  # noqa: E402
import _lib  # noqa: E402

LIB_URL = "https://easyeda.com/api/products/{lcsc}/components?version=6.4.19.5"
STOCK_URL = ("https://jlcpcb.com/api/overseas-pcb-order/v1/shoppingCart/smtGood/"
             "selectSmtComponentList")
UNIT_MM = 0.254             # the library's footprint unit is 10 mil
POS_TOL_MM = 0.02           # CPL position against the measured one
ORIGIN_DEADBAND_MM = 0.05   # a library origin this close to ours needs nothing
LAND_WARN_MM = 0.15         # pad-centre disagreement worth a note
# Our pad's copper area over the fab's. Two libraries' lands for one package
# differ: over 65 part numbers on two boards the ratio ran from 0.70 to 2.08
# wherever nothing was wrong. Outside these limits it is not a matter of taste.
LAND_AREA_MIN, LAND_AREA_MAX = 0.5, 2.5
HOLE_TOL_MM = 0.1           # a locating peg this far off its hole does not go in
VERDICT = "assembly.json"


def log(*a) -> None:
    print(*a, file=sys.stderr)


# ---- outside sources ----------------------------------------------------------

def _http_json(url: str, payload: dict | None = None) -> dict:
    """GET (or POST json) -> parsed json. curl first: the library service
    refuses Python's TLS client with 403."""
    err: Exception | None = None
    for attempt in range(4):
        try:
            if shutil.which("curl"):
                cmd = ["curl", "-sS", "-m", "30", "--fail", url]
                if payload is not None:
                    cmd += ["-X", "POST", "-H", "Content-Type: application/json",
                            "-d", json.dumps(payload)]
                raw = subprocess.run(cmd, capture_output=True, check=True).stdout
            else:
                req = urllib.request.Request(
                    url, data=None if payload is None else json.dumps(payload).encode(),
                    headers={"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"})
                raw = urllib.request.urlopen(req, timeout=30).read()
            return json.loads(raw)
        except Exception as exc:        # noqa: BLE001 -- network: retry, then report
            err = exc
            time.sleep(2 * (attempt + 1))
    raise OSError(f"{url}: {err}")


def library_part(lcsc: str, cache: Path, offline: bool = False) -> dict | None:
    """The library's footprint and symbol for one LCSC number.

    {"name", "pads": [{num, x, y, w, h}], "names": {pad number: pin name}}
    in mm, footprint frame, Y up. None when the library has no such part.
    """
    path = cache / f"{lcsc}.json"
    if path.exists():
        d = json.loads(path.read_text(encoding="utf-8"))
    elif offline:
        raise OSError(f"{lcsc}: not in {cache} and --offline was given")
    else:
        d = _http_json(LIB_URL.format(lcsc=lcsc))
        cache.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(d), encoding="utf-8")
    return parse_library_part(d)


def parse_library_part(d: dict) -> dict | None:
    res = d.get("result")
    if not res or not res.get("packageDetail"):
        return None
    ds = res["packageDetail"]["dataStr"]
    ox, oy = float(ds["head"]["x"]), float(ds["head"]["y"])
    names: dict[str, str] = {}
    for s in (res.get("dataStr") or {}).get("shape") or []:
        if s.startswith("P~"):
            f = s.split("^^")
            try:
                names[f[4].split("~")[4]] = f[3].split("~")[4]
            except IndexError:
                pass
    pads = []
    for s in ds.get("shape") or []:
        f = s.split("~")
        if f[0] != "PAD" or len(f) < 12:
            continue
        px, py = float(f[2]), float(f[3])
        pts = [float(v) for v in f[10].split()] if f[1] == "POLYGON" else []
        if len(pts) >= 6:                  # drawn copper: the centre of the drawing
            px = (min(pts[0::2]) + max(pts[0::2])) / 2
            py = (min(pts[1::2]) + max(pts[1::2])) / 2
        w, h = float(f[4]) * UNIT_MM, float(f[5]) * UNIT_MM
        if abs((float(f[11] or 0) % 180) - 90) < 1:
            w, h = h, w
        pads.append({"num": f[8], "x": (px - ox) * UNIT_MM,
                     "y": -(py - oy) * UNIT_MM, "w": w, "h": h})
    holes = []
    for s in ds.get("shape") or []:
        f = s.split("~")
        if f[0] == "HOLE" and len(f) >= 4:         # HOLE~x~y~radius: an unplated hole
            holes.append(((float(f[1]) - ox) * UNIT_MM, -(float(f[2]) - oy) * UNIT_MM))
    return {"name": (ds["head"].get("c_para") or {}).get("package", "?"),
            "pads": pads, "names": names, "holes": holes}


def stock_of(lcsc: str) -> dict | None:
    d = _http_json(STOCK_URL, {"keyword": lcsc, "currentPage": 1, "pageSize": 10})
    for c in ((d.get("data") or {}).get("componentPageInfo") or {}).get("list") or []:
        if c.get("componentCode") == lcsc:
            cls = ("basic" if c.get("componentLibraryType") == "base"
                   else "preferred" if c.get("preferredComponentFlag") else "extended")
            prices = c.get("componentPrices") or []
            return {"stock": int(c.get("stockCount") or 0), "class": cls,
                    "unit_usd": prices[0].get("productPrice") if prices else None,
                    "part": c.get("componentModelEn", "")}
    return None


# ---- geometry -------------------------------------------------------------------

def _turn(x: float, y: float, deg: int) -> tuple[float, float]:
    c, s = round(math.cos(math.radians(deg))), round(math.sin(math.radians(deg)))
    return x * c - y * s, x * s + y * c


def _pair_holes(ours: list[tuple], theirs: list[tuple]) -> list[tuple] | None:
    """[(ours, theirs)], one to one, with the least total distance."""
    if not ours or len(ours) != len(theirs) or len(ours) > 6:
        return None
    best = min(itertools.permutations(theirs),
               key=lambda p: sum(math.dist(a, b) for a, b in zip(ours, p)))
    return list(zip(ours, best))


def align(kpads: list[dict], epads: list[dict], kholes: list[tuple] = (),
          eholes: list[tuple] = (), mirror: bool = False) -> dict:
    """The quarter turn that lands the library footprint on ours.

    `mirror`: ours is on the bottom and its pads are given as seen from the
    top, so the library footprint is turned over (x negated) first. Without
    that no turn fits an asymmetric part, and the best of four bad fits comes
    out looking like an answer.

    Pads decide the turn. Where both footprints have the same number of
    unplated holes, the holes then decide the position: a locating peg goes
    in its hole or the part does not sit, while two libraries' pads for one
    part may differ in length on one side only. `hole_err` is how far the
    worst peg stays from its hole, None without holes to compare.

    Pads are paired by number where a number is unique on both sides, by
    nearest position otherwise. Returns theta (degrees to ADD to the CPL
    rotation), origin (the library origin in our footprint frame, mm, Y up),
    err/mean (pad-centre disagreement once aligned) and dsize.
    """
    if mirror:
        epads = [dict(p, x=-p["x"]) for p in epads]
        eholes = [(-x, y) for x, y in eholes]
    knum: dict[str, list] = {}
    for p in kpads:
        knum.setdefault(p["num"], []).append(p)
    best = None
    for th in (0, 90, 180, 270):
        ep = []
        for p in epads:
            x, y = _turn(p["x"], p["y"], th)
            ep.append(dict(p, x=x, y=y, w=p["h"] if th % 180 else p["w"],
                           h=p["w"] if th % 180 else p["h"]))
        enum: dict[str, list] = {}
        for p in ep:
            enum.setdefault(p["num"], []).append(p)
        pairs = [(knum[n][0], enum[n][0]) for n in knum
                 if n and n in enum and len(knum[n]) == 1 and len(enum[n]) == 1]
        by = "number"
        if len(pairs) < 2:
            pairs, by = None, "position"
        ks = [k for k, _ in pairs] if pairs else kpads
        es = [e for _, e in pairs] if pairs else ep
        tx = sum(p["x"] for p in ks) / len(ks) - sum(p["x"] for p in es) / len(es)
        ty = sum(p["y"] for p in ks) / len(ks) - sum(p["y"] for p in es) / len(es)
        if pairs is None:
            pairs = [(k, min(ep, key=lambda e: math.hypot(e["x"] + tx - k["x"],
                                                          e["y"] + ty - k["y"])))
                     for k in kpads]
        fit = [math.hypot(e["x"] + tx - k["x"], e["y"] + ty - k["y"]) for k, e in pairs]
        turned = [_turn(x, y, th) for x, y in eholes]
        hp = _pair_holes(list(kholes), [(x + tx, y + ty) for x, y in turned])
        hole_err = shift = None
        if hp:
            sx = sum(a[0] - b[0] for a, b in hp) / len(hp)
            sy = sum(a[1] - b[1] for a, b in hp) / len(hp)
            tx, ty, shift = tx + sx, ty + sy, math.hypot(sx, sy)
            hole_err = max(math.dist(a, (b[0] + sx, b[1] + sy)) for a, b in hp)
        errs = [math.hypot(e["x"] + tx - k["x"], e["y"] + ty - k["y"]) for k, e in pairs]
        dsz = [max(abs(e["w"] - k["w"]), abs(e["h"] - k["h"])) for k, e in pairs]
        r = {"theta": th, "by": by, "n": len(pairs), "err": max(errs),
             "mean": sum(fit) / len(fit), "dsize": max(dsz), "origin": (tx, ty),
             "hole_err": hole_err, "hole_shift": shift}
        if best is None or r["mean"] < best["mean"] - 1e-6:
            best = r
    return best


def land_sizes(kpads: list[dict], epads: list[dict], theta: int) -> list[str]:
    """Pads whose copper area is out of proportion to the fab's footprint.

    Only pads whose number is unique on both sides are compared: a number
    shared by several pads does not say which one is which. A custom pad is
    left out, because the size in its file is its anchor's, not its copper's.
    """
    def unique(pads):
        seen: dict[str, list] = {}
        for p in pads:
            seen.setdefault(p["num"], []).append(p)
        return {n: v[0] for n, v in seen.items() if n and len(v) == 1}
    ours, theirs = unique(kpads), unique(epads)
    out = []
    for n in sorted(ours.keys() & theirs.keys()):
        k, e = ours[n], theirs[n]
        w, h = (e["h"], e["w"]) if theta % 180 else (e["w"], e["h"])
        if k.get("custom") or min(k["w"], k["h"], w, h) <= 0:
            continue
        ratio = k["w"] * k["h"] / (w * h)
        if not LAND_AREA_MIN <= ratio <= LAND_AREA_MAX:
            out.append(f"pad {n} is {k['w']:.2f} x {k['h']:.2f} mm, JLC's {w:.2f} x {h:.2f} "
                       f"({ratio:.2f} of the area)")
    return out


def polarity(name: str | None) -> str | None:
    n = (name or "").strip().upper()
    if n in ("K", "C", "CATHODE", "-", "KATHODE"):
        return "K"
    if n in ("A", "ANODE", "+"):
        return "A"
    return None


_NO_INFO = re.compile(r"^(|~|\d+|[A-Z]?\d+|NC|N/C|EP|PAD)$")


# Different words for the same pin. Deliberately short: a synonym table that
# grows until everything agrees is a check that passes forever.
_SYNONYMS = [{"GND", "VSS", "AGND", "DGND", "PGND", "EPAD", "THERMAL", "GROUND"},
             {"VDD", "VCC"}, {"DO", "SO", "MISO", "SDO"}, {"DI", "SI", "MOSI", "SDI"},
             {"K", "C", "CATHODE"}, {"A", "ANODE"}, {"CS", "SS", "NCS", "CSN"},
             {"CLK", "SCK", "SCLK"}]
# Pads that hold a part down rather than carry a signal; libraries number
# them however they like (MP, SH, 3/4, 5/6).
_MECHANICAL = re.compile(r"^(MP\d*|SH\d*|SHIELD\d*|S\d+|MH\d*|G\d+|EP|PAD|TAB)$", re.I)


def _tokens(name: str) -> set[str]:
    out = set()
    for tok in re.split(r"[/,()\[\]\s|]+", name.upper()):
        tok = re.sub(r"[^A-Z0-9+\-]", "", tok)
        if tok:
            out.add(tok)
            for group in _SYNONYMS:
                if tok in group:
                    out |= group
    return out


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


def names_agree(ours: str, theirs: str) -> bool | None:
    """True/False, or None when either side says nothing (a bare number)."""
    a, b = (ours or "").strip().upper(), (theirs or "").strip().upper()
    if _NO_INFO.match(a) or _NO_INFO.match(b):
        return None
    ta, tb = _tokens(a), _tokens(b)
    if ta & tb:
        return True
    fa, fb = re.sub(r"[^A-Z0-9]", "", a), re.sub(r"[^A-Z0-9]", "", b)
    if len(fa) >= 2 and len(fb) >= 2 and (fa in fb or fb in fa):
        return True
    return False


# ---- inputs -----------------------------------------------------------------------

def pin_names(netlist: Path, cfg: dict) -> dict[tuple[str, str], tuple[str, str]]:
    """(ref, library pad number) -> (net, pin name), from netlist.csv."""
    return {pad: (r.net, r.name) for pad, r in _lib.netlist_pads(netlist, cfg).items()}


def board_pads(part: _boardtext.Part) -> list[dict]:
    """Our footprint's numbered pads, footprint frame, mm, Y up, each at the
    centre of its copper. A bottom-side part's are as seen from the top."""
    return [{"num": p.number, "x": (p.centre or (p.x, p.y))[0],
             "y": -(p.centre or (p.x, p.y))[1], "w": p.w, "h": p.h, "net": p.net,
             "custom": p.custom}
            for p in part.pads if p.number]


def board_holes(part: _boardtext.Part) -> list[tuple[float, float]]:
    """Our footprint's unplated holes, in the same frame as board_pads."""
    return [(p.x, -p.y) for p in part.pads if p.peg_mm]


def judged_sha(board: _boardtext.Board, names: dict, refs) -> str:
    """What a verdict rests on besides the BOM and the CPL: the side, pads and
    holes of every assembled part, and what the netlist calls its pins.

    The exporter stamps the package with the same number. A pad made smaller in
    the library leaves the BOM and the CPL as they were, and the verdict from
    before the change went on passing.
    """
    out = []
    for ref in sorted(set(refs) & board.parts.keys()):
        part = board.parts[ref]
        pads = sorted((p["num"], *(round(p[k], 4) for k in ("x", "y", "w", "h")), p["custom"])
                      for p in board_pads(part))
        pins = sorted((num, name) for (r, num), (_net, name) in names.items() if r == ref)
        pegs = sorted((round(p.x, 4), round(p.y, 4), p.peg_mm) for p in part.pads if p.peg_mm)
        out.append([ref, part.back, pads, pins, pegs])
    return hashlib.sha256(json.dumps(out).encode()).hexdigest()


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


def rows_to_write(need: dict, corrections: dict, back: set[str]) -> dict:
    """The corrections_file: every measured placement that needs moving, but
    never a bottom-side part, a proven one, or one corrected by hand."""
    return {r: v for r, v in sorted(need.items())
            if r not in back
            and (v["rot"] or math.hypot(v["dx"], v["dy"]) > ORIGIN_DEADBAND_MM)
            and not corrections.get(r, _assembly.IDENTITY).proven
            and corrections.get(r, _assembly.IDENTITY).source != "correction"}


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Accept:
    """[[fab.jlc.accept]]: a finding that is explained, downgraded, never hidden."""

    def __init__(self, cfg: dict) -> None:
        self.entries = []
        for e in ((cfg.get("fab") or {}).get("jlc") or {}).get("accept") or []:
            kind = str(e.get("kind") or "").strip()
            key = str(e.get("ref") or e.get("lcsc") or "").strip()
            if kind not in ("pinout", "pin_name", "stock", "lands", "holes") or not key:
                _lib.fail("[[fab.jlc.accept]] needs kind (pinout / pin_name / stock / "
                          "lands / holes) and a ref or lcsc")
            if not str(e.get("reason") or "").strip():
                _lib.fail(f"[[fab.jlc.accept]] {kind} {key} has no reason")
            self.entries.append({"kind": kind, "key": key, "reason": str(e["reason"]),
                                 "used": False})

    def match(self, kind: str, *keys: str) -> str | None:
        for e in self.entries:
            if e["kind"] == kind and e["key"] in keys:
                e["used"] = True
                return e["reason"]
        return None

    def stale(self) -> list[str]:
        return [f"{e['kind']} {e['key']}" for e in self.entries if not e["used"]]


# ---- the check ------------------------------------------------------------------------

def main() -> int:
    ap = _lib.pass_parser("assembly_check")
    ap.add_argument("--boards", type=int, default=None,
                    help="batch size for the stock check (default [fab.jlc] boards, else 5)")
    ap.add_argument("--write-offsets", action="store_true",
                    help="write the measured corrections to [fab.jlc] corrections_file")
    ap.add_argument("--no-stock", action="store_true",
                    help="skip the stock check (the verdict then says so and does not pass)")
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
    accept = Accept(cfg)
    board = _boardtext.load_board(args.board)
    names = pin_names(Path(args.netlist), cfg)
    back = {r for r, part in board.parts.items() if part.back}
    ignored = _assembly.drop_measured_for_back(corrections, back)
    if ignored:
        log(f"WARNING: {jlc.get('corrections_file')} has rows for bottom-side part(s) "
            f"{ignored}; they are ignored here and by the exporter. `make assembly "
            f"WRITE=1` rewrites the file without them")
    bom = list(csv.DictReader(open(bom_path, encoding="utf-8")))
    cpl = {r["Designator"]: r for r in csv.DictReader(open(cpl_path, encoding="utf-8"))}
    raw = {r["Designator"]: r for r in csv.DictReader(open(raw_path, encoding="utf-8"))}
    cache = cfg_dir / "build" / "easyeda"

    rows: list[dict] = []
    fails: list[str] = []
    person: list[str] = []        # not wrong as far as can be told; nothing here can tell
    uncorrected: list[str] = []   # placement FAILs --write-offsets would fix
    accepted: list[str] = []
    notes: list[str] = []
    need: dict[str, dict] = {}
    stock_rows: list[dict] = []
    bottom_seen = False

    def finding(kind: str, msg: str, *keys: str) -> None:
        why = accept.match(kind, *keys)
        if why:
            accepted.append(f"{msg} -- {why}")
        else:
            fails.append(msg)

    for line in bom:
        lcsc = line["LCSC Part #"].strip()
        refs = [r.strip() for r in line["Designator"].replace(",", " ").split()]
        try:
            lib = library_part(lcsc, cache, args.offline)
        except OSError as exc:
            _lib.fail(f"could not read JLC's library for {lcsc}: {exc}. Nothing was "
                      f"verified; no verdict written")
        if lib is None or not lib["pads"]:
            for ref in refs:
                if not corrections.get(ref, _assembly.IDENTITY).proven:
                    person.append(f"{ref} {lcsc}: no footprint in JLC's library -- cannot "
                                 f"verify its placement")
            continue

        for ref in refs:
            part = board.parts.get(ref)
            if part is None or ref not in cpl or ref not in raw:
                fails.append(f"{ref} {lcsc}: in the BOM but not on the board / in the CPL")
                continue
            corr = corrections.get(ref, _assembly.IDENTITY)
            kp, ep = board_pads(part), lib["pads"]

            # -- pinout: pad numbers, then pin names ---------------------------
            knums = {p["num"] for p in kp}
            enums = library_numbers(ep)
            wired = {p["num"] for p in kp if (ref, p["num"]) in names}
            mech = {n for n in wired - enums if _MECHANICAL.match(n)}
            if mech:
                notes.append(f"{ref}: mechanical pad(s) {sorted(mech)} are numbered "
                             f"differently in JLC's {lib['name']}; not compared")
                wired -= mech
            if not wired <= enums:
                finding("pinout", f"{ref} {lcsc}: netlist pins {sorted(wired - enums)} have "
                        f"no pad in JLC's footprint {lib['name']} (pads "
                        f"{sorted(enums)[:12]}{'...' if len(enums) > 12 else ''})", ref, lcsc)
            elif knums != enums:
                notes.append(f"{ref}: pad numbers differ from JLC's {lib['name']} "
                             f"(ours only {sorted(knums - enums)}, theirs only "
                             f"{sorted(enums - knums)}); every netlist pin is present")
            wrong = []
            for num in sorted(wired & set(lib["names"])):
                ours = names[(ref, num)][1]
                if names_agree(ours, lib["names"][num]) is False:
                    wrong.append(f"{num}: ours {ours!r}, JLC {lib['names'][num]!r}")
            twopin = len(kp) == 2 and len(ep) == 2
            by_role = False
            if twopin:
                kr = {p["num"]: polarity(names.get((ref, p["num"]), ("", ""))[1]) for p in kp}
                er = {p["num"]: polarity(lib["names"].get(p["num"])) for p in ep}
                if set(kr.values()) == {"A", "K"} and set(er.values()) == {"A", "K"}:
                    # paired by polarity below, so a differing pad NUMBER is not a fault
                    kp = [dict(p, num=kr[p["num"]]) for p in kp]
                    ep = [dict(p, num=er[p["num"]]) for p in ep]
                    by_role, wrong = True, []
                elif set(kr.values()) == {"A", "K"}:
                    finding("pinout", f"{ref} {lcsc}: polarised in the netlist but JLC's "
                            f"pins are named {sorted(lib['names'].values())} -- which end "
                            f"is the cathode cannot be read from the library", ref, lcsc)
            if wrong:
                finding("pin_name", f"{ref} {lcsc}: pin names disagree with JLC's symbol "
                        f"({'; '.join(wrong[:6])}{' ...' if len(wrong) > 6 else ''})",
                        ref, lcsc)

            # -- placement -------------------------------------------------------
            al = align(kp, ep, board_holes(part), lib.get("holes") or [], mirror=part.back)
            if al["hole_err"] is not None and al["hole_err"] > HOLE_TOL_MM:
                finding("holes", f"{ref} {lcsc}: a locating hole is {al['hole_err']:.2f} mm from "
                        f"where JLC's {lib['name']} has it: the peg does not go in. Check the "
                        f"land drawing", ref, lcsc)
            elif al["hole_shift"] and al["hole_shift"] > ORIGIN_DEADBAND_MM:
                notes.append(f"{ref}: placed by its locating holes; its pads alone would have put "
                             f"it {al['hole_shift']:.2f} mm away")
            theta = al["theta"]
            if twopin and not by_role and theta >= 180:
                theta -= 180              # an unpolarised two-pad part is the same turned 180
            ox, oy = al["origin"]
            if math.hypot(ox, oy) <= ORIGIN_DEADBAND_MM:
                ox = oy = 0.0
            want = _assembly.Correction(rot=float(theta), dx=round(ox, 3), dy=round(oy, 3))
            if not part.back:
                need[ref] = {"rot": theta, "dx": want.dx, "dy": want.dy}
            rx, ry, rrot = (float(raw[ref]["Mid X"]), float(raw[ref]["Mid Y"]),
                            float(raw[ref]["Rotation"]))
            judged = corr if corr.proven else want
            ex, ey, erot = _assembly.apply(rx, ry, rrot, judged)
            gx, gy, grot = (float(cpl[ref]["Mid X"]), float(cpl[ref]["Mid Y"]),
                            float(cpl[ref]["Rotation"]) % 360.0)
            drot = abs((grot - erot + 180.0) % 360.0 - 180.0)
            if twopin and not by_role and not corr.proven:
                drot = min(drot, abs(drot - 180.0))
            ok = drot < 0.01 and math.hypot(gx - ex, gy - ey) < POS_TOL_MM
            applied = (grot - rrot) % 360.0
            agrees = (abs((want.rot - corr.rot + 180) % 360 - 180) < 0.01
                      and math.hypot(want.dx - corr.dx, want.dy - corr.dy) < POS_TOL_MM)
            status = "ok"
            if part.back and not corr.proven:
                status = "person"
                t = math.radians(rrot)
                lx = rx + ox * math.cos(t) - oy * math.sin(t)
                ly = ry + ox * math.sin(t) + oy * math.cos(t)
                off = math.hypot(gx - lx, gy - ly)
                bottom_seen = True
                person.append(f"{ref} {lcsc}: bottom-side part, not judged. By the pads JLC's "
                             f"origin belongs at ({lx:.3f},{ly:.3f}) seen from the top; the CPL "
                             f"has it {off:.2f} mm from there. For the website preview the angle "
                             f"would be {preview_angle_below(rrot, al['theta']):g}; the CPL "
                             f"says {grot:g}")
            elif corr.proven:
                status = "proven"
                if not ok:
                    status = "FAIL"
                    fails.append(f"{ref} {lcsc}: [[fab.jlc.proven]] says +{corr.rot:g} "
                                 f"({corr.dx:+.3f},{corr.dy:+.3f}) but the CPL has "
                                 f"+{applied:g} -- re-run `make export`")
                elif not agrees:
                    accepted.append(
                        f"proven: {ref} {lcsc} kept at +{corr.rot:g} ({corr.dx:+.3f},"
                        f"{corr.dy:+.3f}); JLC's library {lib['name']} asks for "
                        f"+{want.rot:g} ({want.dx:+.3f},{want.dy:+.3f}) -- {corr.reason}")
            elif not ok:
                status = "FAIL"
                uncorrected.append(ref)
                fails.append(f"{ref} {lcsc}: CPL has +{applied:g} deg at ({gx:.3f},{gy:.3f}); "
                             f"JLC's footprint {lib['name']} needs +{want.rot:g} deg, "
                             f"origin ({want.dx:+.3f},{want.dy:+.3f}) -> ({ex:.3f},{ey:.3f})")
            sizes = land_sizes(kp, ep, al["theta"])
            if sizes:
                finding("lands", f"{ref} {lcsc}: pad size out of proportion to JLC's "
                        f"{lib['name']}: {'; '.join(sizes[:4])}"
                        f"{' ...' if len(sizes) > 4 else ''}. Check the land drawing", ref, lcsc)
            if al["err"] > LAND_WARN_MM and not accept.match("lands", ref, lcsc):
                notes.append(f"{ref}: pad centres differ from JLC's {lib['name']} by up to "
                             f"{al['err']:.2f} mm once aligned -- compare the lands")
            rows.append({"ref": ref, "lcsc": lcsc, "kicad": part.footprint,
                         "jlc": lib["name"], "pads": [len(kp), len(ep)], "by":
                         "polarity" if by_role else al["by"], "need": need.get(ref),
                         "applied_rot": applied, "status": status,
                         "pos_err": round(al["err"], 3), "dsize": round(al["dsize"], 3)})

    # -- stock ---------------------------------------------------------------------
    if not no_stock:
        for line in bom:
            lcsc = line["LCSC Part #"].strip()
            n = len(line["Designator"].replace(",", " ").split())
            try:
                s = stock_of(lcsc)
            except OSError as exc:
                _lib.fail(f"could not reach JLC's parts service for {lcsc}: {exc}. "
                          f"No verdict written")
            if s is None:
                finding("stock", f"{lcsc} ({line['Comment']}): not in JLC's assembly "
                        f"library", lcsc)
                stock_rows.append({"lcsc": lcsc, "per_board": n, "stock": None})
                continue
            stock_rows.append({"lcsc": lcsc, "per_board": n, **s})
            if s["stock"] < n * boards:
                finding("stock", f"{lcsc} ({line['Comment']}): stock {s['stock']}, "
                        f"{boards} boards need {n * boards}", lcsc)

    for e in accept.stale():
        fails.append(f"[[fab.jlc.accept]] {e} matched nothing -- remove the stale entry")

    # -- report ---------------------------------------------------------------------
    log(f"{'ref':7}{'lcsc':11}{'pads k/j':9}{'by':9}{'need':>6}{'cpl':>6}  {'status':7}"
        f"{'poserr':>7}  jlc footprint")
    for r in rows:
        log(f"{r['ref']:7}{r['lcsc']:11}{str(r['pads'][0]) + '/' + str(r['pads'][1]):9}"
            f"{r['by']:9}{(format(r['need']['rot'], '.0f') if r['need'] else '-'):>6}"
            f"{r['applied_rot']:6.0f}  {r['status']:7}"
            f"{r['pos_err']:7.2f}  {r['jlc']}")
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
    for n_ in notes:
        log(f"note: {n_}")
    for a in accepted:
        log(f"accepted: {a}")
    # What is wrong goes last, where it is read: on a board with parts on both
    # sides a real fault used to sit among dozens of lines saying "not judged".
    for p_ in person:
        log(f"PERSON  {p_}")
    if bottom_seen:
        log(f"\n{BOTTOM_NOTE}")
    if fails:
        log(f"\n{len(fails)} WRONG:")
    for f_ in fails:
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
        keep = rows_to_write(need, corrections, back)
        wrote = cfg_dir / str(fname)
        _lib.write_text_atomic(wrote, json.dumps(keep, indent=1) + "\n")
        log(f"wrote {len(keep)} placement correction(s) to {wrote} -- re-run `make "
            f"export`, then this check")

    passed = not fails and not person and not no_stock
    verdict = {
        "passed": passed,
        "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "boards": boards,
        "stock_checked": not no_stock,
        "bom_sha256": sha(bom_path),
        "cpl_sha256": sha(cpl_path),
        "judged_sha256": judged_sha(board, names, cpl),
        "placements": len(rows),
        "failures": fails,
        "needs_person": person,
        "accepted": accepted,
        "notes": notes,
        "rows": rows,
        "stock": stock_rows,
    }
    (cfg_dir / "build").mkdir(exist_ok=True)
    _lib.write_text_atomic(cfg_dir / "build" / VERDICT, json.dumps(verdict, indent=1) + "\n")
    log(f"\nassembly_check: {len(rows)} placement(s), {len(fails)} wrong, "
        f"{len(person)} for a person to confirm, "
        f"{len(accepted)} accepted, {len(notes)} note(s)"
        + ("" if not no_stock else "; STOCK NOT CHECKED -- not a passing verdict")
        + f" -> {'PASS' if passed else 'FAIL'}")
    _lib.emit("assembly_check", passed=passed, placements=len(rows), failures=fails,
              needs_person=person, accepted=accepted, notes=notes, boards=boards, stock_checked=not no_stock,
              wrote_offsets=str(wrote) if wrote else None)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
