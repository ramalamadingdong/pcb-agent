#!/usr/bin/env python3
"""
validate_gerbers.py - check a KiCad fab package against what you actually meant.

The gerbers are what the factory builds. Nothing else is. This script reads the
exported package (not the KiCad files) and fails loudly on the things that no
other check in the chain catches.

Zero dependencies. Python 3.11+ (needs tomllib).

    python3 validate_gerbers.py --init          # write a starter board.toml
    python3 validate_gerbers.py ./fab/          # check a fab package
    python3 validate_gerbers.py ./fab/ -c board.toml
    python3 validate_gerbers.py -c board.toml   # the package [fab] out_dir names

Exit code is non-zero if any check FAILs, so you can wire it straight into a
build or a pre-order gate.
"""

from __future__ import annotations

import argparse
import csv
import difflib
import importlib
import io
import json
import math
import os
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

# --------------------------------------------------------------------------
# results
# --------------------------------------------------------------------------

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"


@dataclass
class Result:
    status: str
    check: str
    detail: str = ""


class Report:
    def __init__(self) -> None:
        self.results: list[Result] = []

    def add(self, status: str, check: str, detail: str = "") -> None:
        self.results.append(Result(status, check, detail))

    def ok(self, check: str, detail: str = "") -> None:
        self.add(PASS, check, detail)

    def bad(self, check: str, detail: str = "") -> None:
        self.add(FAIL, check, detail)

    def skip(self, check: str, detail: str = "") -> None:
        self.add(SKIP, check, detail)

    @property
    def failed(self) -> int:
        return sum(1 for r in self.results if r.status == FAIL)

    def render(self, color: bool = True) -> str:
        def paint(s: str, c: str) -> str:
            if not color:
                return s
            codes = {"green": "32", "red": "31", "yellow": "33", "dim": "2"}
            return f"\033[{codes[c]}m{s}\033[0m"

        width = max((len(r.check) for r in self.results), default=10)
        lines = []
        for r in self.results:
            tag = {
                PASS: paint("PASS", "green"),
                FAIL: paint("FAIL", "red"),
                SKIP: paint("SKIP", "yellow"),
            }[r.status]
            line = f"{tag}  {r.check.ljust(width)}"
            if r.detail:
                line += "  " + paint(r.detail, "dim")
            lines.append(line)
        return "\n".join(lines)


# --------------------------------------------------------------------------
# gerber parsing
# --------------------------------------------------------------------------


@dataclass
class Aperture:
    code: int
    shape: str
    params: list[float] = field(default_factory=list)
    function: str | None = None

    @property
    def width(self) -> float | None:
        """Effective stroke width when this aperture is used for a draw."""
        if self.shape in ("C", "O") and self.params:
            return self.params[0]
        if self.shape == "R" and len(self.params) >= 2:
            return min(self.params[0], self.params[1])
        return None


@dataclass
class Draw:
    """A stroked segment (D01) — i.e. a trace."""

    x1: float
    y1: float
    x2: float
    y2: float
    width: float | None
    net: str | None
    in_region: bool

    @property
    def length(self) -> float:
        return math.hypot(self.x2 - self.x1, self.y2 - self.y1)


@dataclass
class Flash:
    """A pad or via placement (D03)."""

    x: float
    y: float
    aperture: Aperture
    net: str | None
    component: str | None = None
    pin: str | None = None


@dataclass
class GerberLayer:
    name: str
    path: Path
    draws: list[Draw] = field(default_factory=list)
    flashes: list[Flash] = field(default_factory=list)
    region_points: list[tuple[float, float]] = field(default_factory=list)
    # G36/G37 regions as closed contours (a pour, a custom pad). The flat
    # region_points list above cannot say whether a rectangle is COVERED by
    # copper, only whether a corner of the copper happens to fall inside it.
    regions: list[list[tuple[float, float]]] = field(default_factory=list)

    def bbox(self) -> tuple[float, float, float, float] | None:
        xs: list[float] = []
        ys: list[float] = []
        for d in self.draws:
            xs += [d.x1, d.x2]
            ys += [d.y1, d.y2]
        for f in self.flashes:
            xs.append(f.x)
            ys.append(f.y)
        for x, y in self.region_points:
            xs.append(x)
            ys.append(y)
        if not xs:
            return None
        return min(xs), min(ys), max(xs), max(ys)

    def all_points(self) -> list[tuple[float, float]]:
        pts: list[tuple[float, float]] = []
        for d in self.draws:
            pts += [(d.x1, d.y1), (d.x2, d.y2)]
        for f in self.flashes:
            pts.append((f.x, f.y))
        pts += self.region_points
        return pts


_EXT_CMD = re.compile(r"%(.+?)\*%", re.S)
_AD = re.compile(r"^ADD(\d+)([A-Za-z_$][\w.$]*|[CROP])[,]?(.*)$")
_COORD = re.compile(r"([XYIJ])([+-]?\d+)")


def parse_gerber(path: Path) -> GerberLayer:
    """A pragmatic RS-274X parser: enough to see traces, pads and nets."""
    text = path.read_text(errors="replace")
    layer = GerberLayer(name=path.name, path=path)

    x_int, x_dec = 4, 6
    y_int, y_dec = 4, 6
    scale_mm = 1.0  # multiplier applied after decimal placement
    apertures: dict[int, Aperture] = {}
    current_ap: Aperture | None = None
    current_net: str | None = None
    current_component: str | None = None
    current_pin: str | None = None
    pending_ap_function: str | None = None
    interpolation = "linear"  # "linear" | "cw" | "ccw"
    polarity_dark = True
    in_region = False
    cx = cy = 0.0
    have_pos = False
    contour: list[tuple[float, float]] = []

    def close_contour() -> None:
        nonlocal contour
        if len(contour) >= 3 and polarity_dark:
            layer.regions.append(contour)
        contour = []

    def sample_gerber_arc(x0: float, y0: float, x1: float, y1: float,
                          ci: float, cj: float, cw: bool) -> list[tuple[float, float]]:
        ox, oy = x0 + ci, y0 + cj
        rad = math.hypot(ci, cj)
        if rad <= 1e-9:
            return [(x0, y0), (x1, y1)]
        a0 = math.atan2(y0 - oy, x0 - ox)
        a1 = math.atan2(y1 - oy, x1 - ox)
        two_pi = 2.0 * math.pi
        if cw:
            sweep = -((a0 - a1) % two_pi)
            if abs(sweep) < 1e-9 and math.hypot(x1 - x0, y1 - y0) < 1e-6:
                sweep = -two_pi
        else:
            sweep = (a1 - a0) % two_pi
            if abs(sweep) < 1e-9 and math.hypot(x1 - x0, y1 - y0) < 1e-6:
                sweep = two_pi
        n = max(4, min(180, int(math.ceil(abs(sweep) / (math.pi / 18)))))
        pts = [(ox + rad * math.cos(a0 + sweep * k / n),
                oy + rad * math.sin(a0 + sweep * k / n)) for k in range(1, n)]
        return [(x0, y0), *pts, (x1, y1)]

    # Split into extended commands and word commands while preserving order.
    tokens: list[tuple[str, str]] = []
    pos = 0
    for m in _EXT_CMD.finditer(text):
        chunk = text[pos : m.start()]
        for word in chunk.split("*"):
            word = word.strip()
            if word:
                tokens.append(("word", word))
        tokens.append(("ext", m.group(1)))
        pos = m.end()
    for word in text[pos:].split("*"):
        word = word.strip()
        if word:
            tokens.append(("word", word))

    def to_units(raw: str, decimals: int) -> float:
        neg = raw.startswith("-")
        digits = raw.lstrip("+-")
        val = int(digits) if digits else 0
        if neg:
            val = -abs(val)
        return val / (10**decimals) * scale_mm

    for kind, tok in tokens:
        if kind == "ext":
            # extended commands may be stacked: FSLAX46Y46 / MOMM / ADD10C,0.1
            for sub in tok.split("*"):
                sub = sub.strip()
                if not sub:
                    continue
                if sub.startswith("FS"):
                    m = re.search(r"X(\d)(\d)Y(\d)(\d)", sub)
                    if m:
                        x_int, x_dec = int(m.group(1)), int(m.group(2))
                        y_int, y_dec = int(m.group(3)), int(m.group(4))
                elif sub.startswith("MO"):
                    scale_mm = 25.4 if "IN" in sub else 1.0
                elif sub == "LPC":
                    polarity_dark = False
                elif sub == "LPD":
                    polarity_dark = True
                elif sub.startswith("AD"):
                    m = _AD.match(sub)
                    if m:
                        code = int(m.group(1))
                        shape = m.group(2)
                        params = []
                        for p in m.group(3).split("X"):
                            p = p.strip()
                            try:
                                params.append(float(p) * scale_mm)
                            except ValueError:
                                pass
                        apertures[code] = Aperture(
                            code, shape, params, pending_ap_function
                        )
                elif sub.startswith("TA.AperFunction,"):
                    pending_ap_function = sub.split(",", 1)[1]
                elif sub.startswith("TO.N,"):
                    current_net = sub.split(",", 1)[1]
                elif sub.startswith("TO.C,"):
                    current_component = sub.split(",", 1)[1].strip() or None
                elif sub.startswith("TO.P,"):
                    parts = sub.split(",", 2)
                    if len(parts) >= 3:
                        current_component = parts[1].strip() or current_component
                        current_pin = parts[2].strip() or None
                elif sub.startswith("TD"):
                    target = sub[2:].strip()
                    if not target or target == ".N":
                        current_net = None
                    if not target or target == ".C":
                        current_component = None
                    if not target or target == ".P":
                        current_pin = None
                    if not target or target == ".AperFunction":
                        pending_ap_function = None
                elif sub.startswith("TO") or sub.startswith("TF"):
                    pass
            continue

        word = tok
        if word.startswith("G04"):
            continue
        if word.startswith("G36"):
            in_region = True
            contour = []
            continue
        if word.startswith("G37"):
            close_contour()
            in_region = False
            continue
        if word.startswith("G01"):
            interpolation = "linear"
            word = word[3:]
        elif word.startswith("G02"):
            interpolation = "cw"
            word = word[3:]
        elif word.startswith("G03"):
            interpolation = "ccw"
            word = word[3:]
        elif word.startswith("G75") or word.startswith("G74"):
            word = word[3:]

        dm = re.search(r"D0?([123])$", word)
        ap_m = re.fullmatch(r"D(\d+)", word)
        if ap_m and int(ap_m.group(1)) >= 10:
            current_ap = apertures.get(int(ap_m.group(1)))
            continue

        coords = dict(_COORD.findall(word))
        nx, ny = cx, cy
        if "X" in coords:
            nx = to_units(coords["X"], x_dec)
        if "Y" in coords:
            ny = to_units(coords["Y"], y_dec)

        if not dm:
            if coords:
                cx, cy, have_pos = nx, ny, True
            continue

        op = dm.group(1)
        if op == "1":  # draw
            is_arc = interpolation in ("cw", "ccw") and ("I" in coords or "J" in coords)
            if is_arc and have_pos:
                ci = to_units(coords["I"], x_dec) if "I" in coords else 0.0
                cj = to_units(coords["J"], y_dec) if "J" in coords else 0.0
                arc_pts = sample_gerber_arc(cx, cy, nx, ny, ci, cj, interpolation == "cw")
            else:
                arc_pts = None

            if in_region:
                if arc_pts:
                    for px, py in arc_pts[1:]:
                        if polarity_dark:
                            layer.region_points.append((px, py))
                        if not contour and have_pos:
                            contour.append((cx, cy))
                        contour.append((px, py))
                else:
                    if polarity_dark:
                        layer.region_points.append((nx, ny))
                    if not contour and have_pos:
                        contour.append((cx, cy))
                    contour.append((nx, ny))
            elif polarity_dark:
                width = current_ap.width if current_ap else None
                if arc_pts:
                    for k in range(len(arc_pts) - 1):
                        a, b_pt = arc_pts[k], arc_pts[k + 1]
                        layer.draws.append(
                            Draw(a[0], a[1], b_pt[0], b_pt[1], width, current_net, in_region)
                        )
                elif have_pos:
                    layer.draws.append(
                        Draw(cx, cy, nx, ny, width, current_net, in_region)
                    )
            cx, cy, have_pos = nx, ny, True
        elif op == "2":  # move
            if in_region:
                if polarity_dark:
                    layer.region_points.append((nx, ny))
                close_contour()  # D02 inside a region starts a new contour
                contour.append((nx, ny))
            cx, cy, have_pos = nx, ny, True
        elif op == "3":  # flash
            if current_ap and polarity_dark:
                layer.flashes.append(
                    Flash(nx, ny, current_ap, current_net, current_component, current_pin)
                )
            cx, cy, have_pos = nx, ny, True

    close_contour()
    _ = interpolation, x_int, y_int
    return layer


# --------------------------------------------------------------------------
# excellon drill parsing
# --------------------------------------------------------------------------


@dataclass
class Hole:
    x: float
    y: float
    diameter: float
    plated: bool
    function: str | None = None


def parse_drill(path: Path) -> list[Hole]:
    text = path.read_text(errors="replace")
    holes: list[Hole] = []
    tools: dict[int, float] = {}
    tool_funcs: dict[int, str | None] = {}
    pending_func: str | None = None
    current = 0.0
    current_func: str | None = None
    metric = "METRIC" in text or "M71" in text
    scale = 1.0 if metric else 25.4
    plated = "TZ" not in text  # refined below by header
    if re.search(r";\s*TYPE=NON_PLATED", text, re.I) or "NPTH" in path.name.upper():
        plated = False
    else:
        plated = True

    decimals = 3 if metric else 4
    fmt = re.search(r"FORMAT=(\d+):(\d+)", text)
    if fmt:
        decimals = int(fmt.group(2))
    has_decimal_point = "." in text.split("%")[-1][:4000]

    in_body = False
    for line in text.splitlines():
        line = line.strip()
        if line in ("%", "M95"):
            in_body = True
            continue
        fm = re.match(r"^;\s*#@!\s*TA\.AperFunction,(.+)$", line)
        if fm:
            pending_func = fm.group(1).strip()
            continue
        m = re.match(r"^T(\d+)C([\d.]+)", line)
        if m:
            tnum = int(m.group(1))
            tools[tnum] = float(m.group(2)) * scale
            tool_funcs[tnum] = pending_func
            pending_func = None
            continue
        m = re.fullmatch(r"T(\d+)", line)
        if m:
            tnum = int(m.group(1))
            current = tools.get(tnum, 0.0)
            current_func = tool_funcs.get(tnum)
            continue
        m = re.match(r"^X([+-]?[\d.]+)Y([+-]?[\d.]+)", line)
        if m and in_body:
            def val(raw: str) -> float:
                if "." in raw or has_decimal_point:
                    return float(raw) * scale
                return int(raw) / (10**decimals) * scale

            holes.append(Hole(val(m.group(1)), val(m.group(2)), current, plated, current_func))
    return holes


# --------------------------------------------------------------------------
# fab package discovery
# --------------------------------------------------------------------------

LAYER_ALIASES = {
    "f_cu": "F_Cu",
    "b_cu": "B_Cu",
    "f_mask": "F_Mask",
    "b_mask": "B_Mask",
    "f_silkscreen": "F_Silkscreen",
    "b_silkscreen": "B_Silkscreen",
    "f_silks": "F_Silkscreen",
    "b_silks": "B_Silkscreen",
    "edge_cuts": "Edge_Cuts",
}


# The per-layer ("Protel") extensions, for a file whose name says nothing.
LAYER_SUFFIXES = {
    ".gtl": "F_Cu", ".gbl": "B_Cu", ".gts": "F_Mask", ".gbs": "B_Mask",
    ".gto": "F_Silkscreen", ".gbo": "B_Silkscreen", ".gm1": "Edge_Cuts", ".gko": "Edge_Cuts",
}
# Anything that may be a gerber: .gbr, .ger, .gtl, .g1 ... .g30, .gm1, .pho, .art.
GERBER_SUFFIX = re.compile(r"\.(g[a-z0-9]{1,3}|pho|art)$")


def canonical_layer(filename: str) -> str | None:
    stem = Path(filename).stem.lower()
    for key, val in LAYER_ALIASES.items():
        if stem.endswith(key):
            return val
    m = re.search(r"(in\d+_cu)$", stem)
    if m:
        return m.group(1).replace("in", "In").replace("_cu", "_Cu")
    return None


def layer_from_attribute(path: Path) -> str | None:
    """The layer a gerber says it is, from its X2 file attribute:
    `%TF.FileFunction,Copper,L2,Inr*%` (or the `G04 #@! TF...` comment form)."""
    with path.open(errors="replace") as fh:
        head = fh.read(8192)
    m = re.search(r"TF\.FileFunction,([^*]+)\*", head)
    if not m:
        return None
    f = [x.strip() for x in m.group(1).split(",")]
    side = {"Top": "F", "Bot": "B"}.get(f[-1])
    if f[0] == "Copper" and len(f) >= 3:
        n = re.fullmatch(r"L(\d+)", f[1])
        side = {"Top": "F", "Bot": "B"}.get(f[2])
        return f"{side}_Cu" if side else f"In{int(n.group(1)) - 1}_Cu" if n else None
    if f[0] == "Profile":
        return "Edge_Cuts"
    if side and f[0] in ("Soldermask", "Legend"):
        return f"{side}_{'Mask' if f[0] == 'Soldermask' else 'Silkscreen'}"
    return None


def layer_of(path: Path) -> str | None:
    """Name first, then what the file says it is, then its extension."""
    suffix = path.suffix.lower()
    inner = re.fullmatch(r"\.g(\d+)", suffix)
    return (canonical_layer(path.name) or layer_from_attribute(path)
            or LAYER_SUFFIXES.get(suffix) or (f"In{int(inner.group(1))}_Cu" if inner else None))


@dataclass
class FabPackage:
    root: Path
    copper: dict[str, GerberLayer] = field(default_factory=dict)
    mask: dict[str, GerberLayer] = field(default_factory=dict)
    silk: dict[str, GerberLayer] = field(default_factory=dict)
    outline: GerberLayer | None = None
    holes: list[Hole] = field(default_factory=list)
    drill_files: list[Path] = field(default_factory=list)
    job: dict | None = None
    unknown: list[Path] = field(default_factory=list)
    # None = not configured, True = outline matched, False = mismatch.
    # Coordinate-based checks must not report PASS unless this is True.
    frame_verified: bool | None = None
    # IPC-D-356 netlist(s) in the package, and the netlist.csv to hold them to
    ipc356: list[Path] = field(default_factory=list)
    netlist_csv: Path | None = None
    # the .kicad_pcb this package claims to be the export of (--board)
    board: Path | None = None
    # the directory board.toml lives in: build/assembly.json is beside it
    config_dir: Path | None = None
    # "layer: a.gbr, b.gbr" for every layer that two files claimed
    duplicates: list[str] = field(default_factory=list)


def load_package(root: Path) -> FabPackage:
    pkg = FabPackage(root=root)
    files = sorted(p for p in root.rglob("*") if p.is_file())
    for p in files:
        suffix = p.suffix.lower()
        if suffix in (".d356", ".ipc", ".356"):
            pkg.ipc356.append(p)
            continue
        if suffix == ".gbrjob":
            try:
                pkg.job = json.loads(p.read_text(errors="replace"))
            except Exception:
                pass
            continue
        if suffix in (".drl", ".xln", ".txt") and "drl" in p.name.lower() or suffix == ".drl":
            pkg.drill_files.append(p)
            pkg.holes += parse_drill(p)
            continue
        if not GERBER_SUFFIX.fullmatch(suffix):
            continue
        name = layer_of(p)
        if name is None:
            pkg.unknown.append(p)
            continue
        layer = parse_gerber(p)
        layer.name = name
        prev = (pkg.outline if name == "Edge_Cuts"
                else pkg.copper.get(name) or pkg.mask.get(name) or pkg.silk.get(name))
        if prev is not None:
            pkg.duplicates.append(f"{name}: {prev.path.name}, {p.name}")
        if name == "Edge_Cuts":
            pkg.outline = layer
        elif name.endswith("_Cu"):
            pkg.copper[name] = layer
        elif name.endswith("_Mask"):
            pkg.mask[name] = layer
        elif "Silk" in name:
            pkg.silk[name] = layer
    return pkg


# --------------------------------------------------------------------------
# geometry helpers
# --------------------------------------------------------------------------


def in_rect(x: float, y: float, r: dict) -> bool:
    x1, x2 = sorted((float(r["x1"]), float(r["x2"])))
    y1, y2 = sorted((float(r["y1"]), float(r["y2"])))
    return x1 <= x <= x2 and y1 <= y <= y2


def _rect(r: dict) -> tuple[float, float, float, float]:
    x1, x2 = sorted((float(r["x1"]), float(r["x2"])))
    y1, y2 = sorted((float(r["y1"]), float(r["y2"])))
    return x1, y1, x2, y2


def _segs_cross(p1, p2, p3, p4) -> bool:
    def orient(a, b, c) -> float:
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    def on(a, b, c) -> bool:
        return (min(a[0], b[0]) <= c[0] <= max(a[0], b[0])
                and min(a[1], b[1]) <= c[1] <= max(a[1], b[1]))

    d1, d2 = orient(p3, p4, p1), orient(p3, p4, p2)
    d3, d4 = orient(p1, p2, p3), orient(p1, p2, p4)
    if ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0)) and d1 and d2 and d3 and d4:
        return True
    return ((d1 == 0 and on(p3, p4, p1)) or (d2 == 0 and on(p3, p4, p2))
            or (d3 == 0 and on(p1, p2, p3)) or (d4 == 0 and on(p1, p2, p4)))


def _pt_seg_dist(px, py, ax, ay, bx, by) -> float:
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    t = 0.0 if L2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def seg_rect_distance(ax, ay, bx, by, r: dict) -> float:
    """Exact distance from a segment to a rectangle; 0 if they touch."""
    x1, y1, x2, y2 = _rect(r)
    if (x1 <= ax <= x2 and y1 <= ay <= y2) or (x1 <= bx <= x2 and y1 <= by <= y2):
        return 0.0
    corners = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
    edges = list(zip(corners, corners[1:] + corners[:1]))
    if any(_segs_cross((ax, ay), (bx, by), c, d) for c, d in edges):
        return 0.0
    best = min(_pt_seg_dist(cx, cy, ax, ay, bx, by) for cx, cy in corners)
    for (cx1, cy1), (cx2, cy2) in edges:
        best = min(best, _pt_seg_dist(ax, ay, cx1, cy1, cx2, cy2),
                   _pt_seg_dist(bx, by, cx1, cy1, cx2, cy2))
    return best


def point_in_polygon(x: float, y: float, poly: list[tuple[float, float]]) -> bool:
    """Even-odd rule. KiCad plots a pour with holes as ONE fractured contour
    (the hole joined to the outside by a zero-width slit), which even-odd
    reads correctly: a point in the hole is outside."""
    inside = False
    n = len(poly)
    for i in range(n):
        xa, ya = poly[i]
        xb, yb = poly[(i + 1) % n]
        if (ya > y) != (yb > y):
            if x < xa + (y - ya) * (xb - xa) / (yb - ya):
                inside = not inside
    return inside


def region_hits_rect(poly: list[tuple[float, float]], r: dict) -> bool:
    """True if a filled contour puts copper inside the rectangle.

    Three ways in, and the vertex test alone sees only the first: a vertex
    inside the rectangle, an edge crossing it, or the rectangle sitting
    wholly inside the copper (a pour flooded straight across a keepout has
    every vertex out at the board outline).
    """
    x1, y1, x2, y2 = _rect(r)
    if any(x1 <= px <= x2 and y1 <= py <= y2 for px, py in poly):
        return True
    n = len(poly)
    for i in range(n):
        a, b = poly[i], poly[(i + 1) % n]
        if seg_rect_distance(a[0], a[1], b[0], b[1], r) == 0.0:
            return True
    return point_in_polygon((x1 + x2) / 2, (y1 + y2) / 2, poly)


def flash_half_extent(ap: Aperture) -> tuple[float, float]:
    """Half width/height of a flashed aperture, including KiCad's RoundRect macro."""
    if ap.shape == "C" and ap.params:
        return ap.params[0] / 2, ap.params[0] / 2
    if ap.shape in ("R", "O") and len(ap.params) >= 2:
        return ap.params[0] / 2, ap.params[1] / 2
    if ap.shape == "P" and ap.params:
        return ap.params[0] / 2, ap.params[0] / 2
    if ap.shape.lower().startswith("roundrect") and len(ap.params) >= 9:
        r = ap.params[0]
        corners = [
            (ap.params[1], ap.params[2]),
            (ap.params[3], ap.params[4]),
            (ap.params[5], ap.params[6]),
            (ap.params[7], ap.params[8]),
        ]
        if len(ap.params) >= 10 and ap.params[9] != 0.0:
            ang = math.radians(ap.params[9])
            ca, sa = math.cos(ang), math.sin(ang)
            corners = [(x * ca - y * sa, x * sa + y * ca) for x, y in corners]
        hw = max(abs(x) for x, _ in corners) + r
        hh = max(abs(y) for _, y in corners) + r
        return hw, hh
    shape = flash_outline(ap)
    if shape:
        pts, r = shape
        return (max(abs(x) for x, _ in pts) + r, max(abs(y) for _, y in pts) + r)
    return 0.0, 0.0


def flash_outline(ap: Aperture) -> tuple[list[tuple[float, float]], float] | None:
    """(polygon, inflate radius) of a KiCad macro aperture, aperture-local mm.

    KiCad flashes any pad that is not an axis-aligned circle/rect/oval through
    one of four macros, and a pad on a part turned to 30 or 45 degrees is
    exactly that. Read as "unknown shape" such a pad was a bare point: a
    keepout it overlapped by half a pad passed.

      RoundRect  radius, four corners, rotation      (corners already turned)
      RotRect    width, height, rotation
      HorizOval  width, start x/y, end x/y           (a stroked segment)
      FreePolyN  x/y pairs ..., rotation
    """
    name, p = ap.shape.lower(), ap.params

    def turn(pts, deg):
        if not deg:
            return pts
        ca, sa = math.cos(math.radians(deg)), math.sin(math.radians(deg))
        return [(x * ca - y * sa, x * sa + y * ca) for x, y in pts]

    if name.startswith("roundrect") and len(p) >= 9:
        pts = [(p[1], p[2]), (p[3], p[4]), (p[5], p[6]), (p[7], p[8])]
        return turn(pts, p[9] if len(p) >= 10 else 0.0), p[0]
    if name.startswith("rotrect") and len(p) >= 3:
        hw, hh = p[0] / 2, p[1] / 2
        return turn([(-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)], p[2]), 0.0
    if name.startswith("horizoval") and len(p) >= 5:
        return [(p[1], p[2]), (p[3], p[4])], p[0] / 2
    if name.startswith("freepoly") and len(p) >= 7:
        body = p[:-1] if len(p) % 2 else p
        pts = list(zip(body[0::2], body[1::2]))
        return turn(pts, p[-1] if len(p) % 2 else 0.0), 0.0
    return None


def point_to_flash_dist(px: float, py: float, f: Flash) -> float:
    """Exact distance from (px, py) to the boundary of flash f (0 if inside)."""
    ap = f.aperture
    if ap.shape == "C" and ap.params:
        return max(0.0, math.hypot(px - f.x, py - f.y) - ap.params[0] / 2.0)
    hw, hh = flash_half_extent(ap)
    if ap.shape.lower().startswith("roundrect") and len(ap.params) >= 9:
        r = ap.params[0]
        ihw, ihh = max(0.0, hw - r), max(0.0, hh - r)
        dx = max(abs(px - f.x) - ihw, 0.0)
        dy = max(abs(py - f.y) - ihh, 0.0)
        return max(0.0, math.hypot(dx, dy) - r)
    dx = max(abs(px - f.x) - hw, 0.0)
    dy = max(abs(py - f.y) - hh, 0.0)
    return math.hypot(dx, dy)


def point_to_polygon_dist(px: float, py: float, poly: list[tuple[float, float]]) -> float:
    """Distance from (px, py) to a filled polygon (0 if inside)."""
    if point_in_polygon(px, py, poly):
        return 0.0
    n = len(poly)
    if n == 0:
        return float("inf")
    return min(
        _pt_seg_dist(px, py, poly[i][0], poly[i][1], poly[(i + 1) % n][0], poly[(i + 1) % n][1])
        for i in range(n)
    )


def flash_hits_rect(f: Flash, r: dict) -> bool:
    x1, y1, x2, y2 = _rect(r)
    hw, hh = flash_half_extent(f.aperture)
    if not (hw or hh):
        return in_rect(f.x, f.y, r)
    if f.aperture.shape == "C":
        return seg_rect_distance(f.x, f.y, f.x, f.y, r) < hw
    if not (f.x + hw > x1 and f.x - hw < x2 and f.y + hh > y1 and f.y - hh < y2):
        return False            # bounding boxes apart: cannot touch
    shape = flash_outline(f.aperture)
    if shape is None:
        return True
    # A rotated pad's bounding box is bigger than its copper; measure the copper.
    pts, rad = shape
    poly = [(f.x + px, f.y + py) for px, py in pts]
    if len(poly) >= 3 and region_hits_rect(poly, r):
        return True
    n = len(poly)
    edges = [(poly[i], poly[(i + 1) % n]) for i in range(n if n > 2 else n - 1)]
    return any(seg_rect_distance(a[0], a[1], b[0], b[1], r) < rad for a, b in edges)


def draw_hits_rect(d: Draw, r: dict) -> bool:
    """A track is copper as wide as its aperture, not a centreline."""
    dist = seg_rect_distance(d.x1, d.y1, d.x2, d.y2, r)
    return dist == 0.0 or dist < (d.width or 0.0) / 2


def config_layer(name: str) -> str:
    """board.toml layer name -> the name the package is keyed by. `F.Cu`
    and `F_Cu` are the same layer; a spelling the package does not know is
    returned unchanged so the caller can FAIL on it."""
    return str(name).strip().replace(".", "_")


def worst_collinear_deviation(pts: list[tuple[float, float]]) -> float:
    """How far from a line the best-spread triple of points is.

    For each triple: its smallest altitude, i.e. twice the area over the
    LONGEST side. Dividing by whichever two points happen to be listed first
    makes the answer depend on the order of the list.
    """
    worst = 0.0
    for i in range(len(pts)):
        for j in range(i + 1, len(pts)):
            for k in range(j + 1, len(pts)):
                a, b, c = pts[i], pts[j], pts[k]
                area2 = abs((b[0] - a[0]) * (c[1] - a[1]) - (c[0] - a[0]) * (b[1] - a[1]))
                base = max(math.dist(a, b), math.dist(b, c), math.dist(a, c))
                worst = max(worst, area2 / base if base else 0.0)
    return worst


def net_matches(net: str | None, patterns: list[str]) -> bool:
    if not net:
        return False
    for pat in patterns:
        regex = "^" + re.escape(pat).replace(r"\*", ".*").replace(r"\?", ".") + "$"
        if re.match(regex, net, re.I):
            return True
    return False


# --------------------------------------------------------------------------
# checks
# --------------------------------------------------------------------------


def pipeline_module(name: str):
    """A module of the build pipeline, when this file still sits beside it.
    None when it was copied out to be used alone."""
    build = Path(__file__).resolve().parent / "build"
    if not (build / f"{name}.py").is_file():
        return None
    if str(build) not in sys.path:
        sys.path.insert(0, str(build))
    return importlib.import_module(name)


# The settings this checker reads, by table. Used alone, it cannot know every
# name another tool keeps in board.toml, but it knows when one is nearly its own.
READS = {
    "": "board build frame layers nets silkscreen mounting_holes fiducials keepouts "
        "thermal_vias rf_budget pin_alias route fanout fab",
    "board": "name",
    "build": "layers",
    "frame": "outline_bbox tolerance_mm",
    "layers": "planes",
    "nets": "power",
    "nets.power": "patterns min_width_mm plane_fed stub_max_mm accept",
    "nets.power.accept": "net layer min_width_mm reason",
    "silkscreen": "margin_mm accept",
    "silkscreen.accept": "name x1 y1 x2 y2 layer reason",
    "mounting_holes": "count diameter_mm tolerance_mm",
    "fiducials": "count bottom_positions min_collinear_deviation_mm",
    "keepouts": "name x1 y1 x2 y2 layers allow_pads allow_vias allow_tracks allow_pours",
    "thermal_vias": "name x1 y1 x2 y2 min_count count",
    "rf_budget": "net max_length_mm",
    "pin_alias": "ref pin lib_pin skip",
    "route": "forbid_via_in_pad allow_via_in_pad no_via_pads max_via_drill_mm critical "
             "critical_none",
    "fanout": "thermal_vias",
    "fanout.thermal_vias": "ref pad",
    "fab": "out_dir jlc",
    "fab.jlc": "bom_csv stock_max_age_days",
}
# Settings of the build that look like one of those and are not a slip.
NOT_SLIPS = {"": "netlist silk", "mounting_holes": "head_diameter_mm", "fiducials": "positions",
             "route": "critical_accept via_drill_mm small_via_drill_mm"}


def misread(cfg: dict, path: str = "") -> list[str]:
    """Names in board.toml that are nearly a setting of this checker."""
    known = READS[path].split()
    others = NOT_SLIPS.get(path, "").split()
    out = []
    for key, v in cfg.items():
        if key in known:
            child = f"{path}.{key}" if path else key
            if child in READS:
                for e in v if isinstance(v, list) else [v]:
                    if isinstance(e, dict):
                        out += misread(e, child)
                    else:
                        out.append(f"{child} should be a table")
        if key in known or key in others:
            continue
        near = (difflib.get_close_matches(key.lower(), known, 1, 0.7)
                or [k for k in known if len(key) >= 3 and k.startswith(key.lower())])
        if near:
            out.append(f"[{path}] {key}: did you mean {near[0]}?" if path else
                       f"[{key}]: did you mean [{near[0]}]?")
    return out


def check_settings(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    """A misspelt name is a rule that nothing applies.

    [[keepout]] for [[keepouts]] left an antenna area full of copper with
    every check here green, and the SKIP line looked like any other.
    """
    if not cfg:
        rep.skip("settings", "no board.toml")
        return
    schema = pipeline_module("_schema")
    wrong = schema.check(cfg) if schema else misread(cfg)
    if wrong:
        rep.bad("settings", f"{len(wrong)} in board.toml that no check applies as written: "
                            + "; ".join(wrong[:6]) + (" ..." if len(wrong) > 6 else ""))
    else:
        rep.ok("settings", "every name in board.toml is one that is read" if schema else
               "no name in board.toml is a slip of one that is read here")


def check_package_sane(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    if not pkg.copper:
        rep.bad("package/copper", f"no copper gerbers found in {pkg.root}")
        return
    want = (cfg.get("build") or {}).get("layers")
    names = ", ".join(sorted(pkg.copper))
    if pkg.duplicates:
        rep.bad("package/duplicates",
                "more than one file for the same layer (a stale export left "
                "in the directory?): " + "; ".join(pkg.duplicates[:4]))
    if want is None:
        rep.ok("package/copper", f"{len(pkg.copper)} layers: {names}")
        rep.skip("package/layer-count",
                 "no [build] layers in config — nothing says how many copper "
                 "layers this board should have")
    elif len(pkg.copper) != int(want):
        rep.bad("package/copper",
                f"{len(pkg.copper)} copper layers ({names}), [build] layers says {want}")
    else:
        rep.ok("package/copper", f"{len(pkg.copper)} layers: {names}")
    # The export's own job file says how many copper layers it wrote.
    try:
        said = int(pkg.job["GeneralSpecs"]["LayerNumber"])
    except (KeyError, TypeError, ValueError):
        said = None
    if said is not None and said != len(pkg.copper):
        rep.bad("package/job", f"the .gbrjob says {said} copper layers, {len(pkg.copper)} were "
                               f"read ({names}): a layer is missing or was not recognised")
    if pkg.outline is None:
        rep.bad("package/outline", "no Edge_Cuts gerber — fab has no board shape")
    else:
        bb = pkg.outline.bbox()
        if bb:
            rep.ok("package/outline", f"{bb[2]-bb[0]:.1f} x {bb[3]-bb[1]:.1f} mm")
        else:
            rep.bad("package/outline", "Edge_Cuts is empty")
    if not pkg.drill_files:
        rep.bad("package/drill", "no drill file in the package")
    else:
        rep.ok("package/drill", f"{len(pkg.holes)} holes in {len(pkg.drill_files)} file(s)")
    if pkg.unknown:
        rep.skip(
            "package/unrecognised",
            f"{len(pkg.unknown)} file(s) not matched to a layer: "
            + ", ".join(p.name for p in pkg.unknown[:4]),
        )


def check_source(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    """Is this package the export of the board that was just checked?

    Every other gate in `make check` reads the board; this one reads a
    directory that an earlier `make export` filled. Re-route or rebuild
    without exporting again and the two no longer describe the same board,
    while every check here still passes -- on the old one.
    """
    if pkg.board is None:
        rep.skip("package/source", "no --board given: nothing ties this package "
                                   "to a board file")
        return
    stamp = pkg.root / "source.json"
    if not stamp.exists():
        rep.bad("package/source", f"no source.json in {pkg.root}: cannot tell which "
                                  "board this package came from. Re-export")
        return
    import hashlib
    try:
        want = json.loads(stamp.read_text(encoding="utf-8")).get("sha256")
    except Exception:
        want = None
    if not pkg.board.exists():
        rep.bad("package/source", f"{pkg.board}: board not found")
    elif want != hashlib.sha256(pkg.board.read_bytes()).hexdigest():
        rep.bad("package/source", f"{pkg.board.name} has changed since this package "
                                  "was exported. The gerbers are of an older board. "
                                  "Re-export, then check again")
    else:
        rep.ok("package/source", f"exported from {pkg.board.name} as it is now")


def check_frame(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    """Confirm the gerbers sit in the coordinate frame the config assumes.

    Every rectangle in board.toml — keepouts, thermal via zones — is written in
    absolute board coordinates. If the export lands the board somewhere else,
    those rectangles point at empty space, find no copper, and report PASS. A
    keepout that passes because the checker looked in the wrong place is worse
    than no keepout check at all, so nothing coordinate-based is allowed to
    pass until the frame is confirmed.
    """
    frame = cfg.get("frame", {})
    expected = frame.get("outline_bbox")
    if not expected:
        pkg.frame_verified = None
        rep.skip(
            "frame/origin",
            "no [frame] outline_bbox — coordinate checks can't be trusted",
        )
        return
    if pkg.outline is None:
        pkg.frame_verified = False
        rep.bad("frame/origin", "no Edge_Cuts to check the frame against")
        return
    bb = pkg.outline.bbox()
    if bb is None:
        pkg.frame_verified = False
        rep.bad("frame/origin", "Edge_Cuts is empty")
        return
    tol = float(frame.get("tolerance_mm", 0.5))
    exp = [float(v) for v in expected]
    delta = [abs(a - b) for a, b in zip(bb, exp)]
    if max(delta) <= tol:
        pkg.frame_verified = True
        rep.ok("frame/origin", f"outline matches within {max(delta):.3f}mm")
    else:
        pkg.frame_verified = False
        rep.bad(
            "frame/origin",
            f"outline is ({bb[0]:.2f},{bb[1]:.2f})-({bb[2]:.2f},{bb[3]:.2f}), "
            f"config assumes ({exp[0]:.2f},{exp[1]:.2f})-({exp[2]:.2f},{exp[3]:.2f}). "
            "Every keepout and via-zone rectangle is pointing at the wrong place.",
        )


def _frame_note(pkg: FabPackage) -> str | None:
    if pkg.frame_verified is True:
        return None
    if pkg.frame_verified is False:
        return "frame mismatch — this region is not where the config thinks"
    return "frame unverified — set [frame] outline_bbox to trust this"


def check_planes_clean(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    planes = cfg.get("layers", {}).get("planes", [])
    if not planes:
        rep.skip("planes/no-signal", "no plane layers declared in config")
        return
    for pname in planes:
        cname = config_layer(pname)
        layer = pkg.copper.get(cname)
        if layer is None:
            rep.bad("planes/no-signal", f"{pname} declared a plane but not in the package")
            continue
        offenders: dict[str, int] = {}
        for d in layer.draws:
            if d.length <= 0:
                continue
            key = d.net or "(no net)"
            offenders[key] = offenders.get(key, 0) + 1
        if offenders:
            total = sum(offenders.values())
            top = ", ".join(sorted(offenders)[:6])
            rep.bad(
                f"planes/{pname}",
                f"{total} track segments across {len(offenders)} nets on a plane layer: {top}",
            )
        else:
            rep.ok(f"planes/{pname}", "no signal draws")


def check_power_widths(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    pw = cfg.get("nets", {}).get("power", {})
    patterns = pw.get("patterns", [])
    min_w = pw.get("min_width_mm")
    if not patterns or not min_w:
        rep.skip("power/width", "no power net rule in config")
        return
    # Nets fed by an inner plane have legitimately thin SURFACE copper — a
    # pad escape into a via is a few mm at pad width. plane_fed exempts
    # those. The discriminator is the CONNECTED CHAIN of thin copper, not
    # segment count: escapes are short isolated stubs, while a routed run —
    # even one drawn as many short segments — links into one long chain.
    # Chains up to stub_max_mm are exempt; longer chains are routed runs
    # and still held to min_width_mm.
    plane_fed = pw.get("plane_fed", [])
    stub_max = float(pw.get("stub_max_mm", 3.0))
    seen: set[str] = set()
    thin: dict[str, float] = {}
    fed_thin: dict[str, list[Draw]] = {}
    for lname, layer in pkg.copper.items():
        for d in layer.draws:
            if not net_matches(d.net, patterns) or d.width is None:
                continue
            assert d.net
            seen.add(d.net)
            if d.width < min_w - 1e-6:
                key = f"{d.net}@{lname}"
                if net_matches(d.net, plane_fed):
                    fed_thin.setdefault(key, []).append(d)
                else:
                    thin[key] = min(thin.get(key, 9e9), d.width)

    stub_note: dict[str, tuple[int, float]] = {}
    for key, draws in fed_thin.items():
        # union-find over shared endpoints (snapped to a 0.05 mm grid)
        parent = list(range(len(draws)))

        def find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        node: dict[tuple[int, int], int] = {}
        for i, d in enumerate(draws):
            for px, py in ((d.x1, d.y1), (d.x2, d.y2)):
                k = (round(px / 0.05), round(py / 0.05))
                if k in node:
                    a, b = find(node[k]), find(i)
                    parent[a] = b
                else:
                    node[k] = i
        chains: dict[int, float] = {}
        for i, d in enumerate(draws):
            r = find(i)
            chains[r] = chains.get(r, 0.0) + d.length
        worst = max(chains.values())
        if worst > stub_max:
            thin[key] = min(d.width for d in draws)
            thin[key + f" (chain {worst:.1f}mm)"] = thin.pop(key)
        else:
            stub_note[key] = (len(chains), sum(chains.values()))

    if not seen:
        rep.bad(
            "power/width",
            f"no traces matched {patterns} — check your netclass patterns match real net names",
        )
        return
    # The ledger: [[nets.power.accept]] net, layer (optional), min_width_mm,
    # reason. Thin copper on a power net that is thin for a reason someone
    # will stand behind (a sense tap, a part whose pad is narrower than the
    # rule). It names the net and a floor, so it cannot hide a thinner trace
    # or another net, and an entry that matches nothing fails as stale.
    ledger = pw.get("accept") or []
    used = [False] * len(ledger)
    accepted: list[str] = []
    for key in sorted(thin):
        net_layer = key.split(" ")[0]
        net, _, lname = net_layer.partition("@")
        for i, a in enumerate(ledger):
            if not str(a.get("reason", "")).strip() or a.get("min_width_mm") is None:
                rep.bad("power/width", f"[[nets.power.accept]] #{i + 1} needs net, "
                                       f"min_width_mm and a reason")
                return
            if not net_matches(net, [str(a.get("net", ""))]):
                continue
            if a.get("layer") and str(a["layer"]).replace(".", "_") != lname.replace(".", "_"):
                continue
            if thin[key] < float(a["min_width_mm"]) - 1e-6:
                continue
            used[i] = True
            accepted.append(f"{key} {thin[key]:.3f}mm ({a['reason']})")
            del thin[key]
            break
    stale = [str(a.get("net")) for a, u in zip(ledger, used) if not u]
    if stale:
        rep.bad("power/width", f"[[nets.power.accept]] entries match nothing on this "
                               f"board: {', '.join(stale)} -- remove them, or the thin "
                               f"copper they covered is gone or thinner than they allow")
        return
    if thin:
        detail = ", ".join(f"{k} {v:.3f}mm" for k, v in sorted(thin.items())[:6])
        rep.bad("power/width", f"below {min_w}mm: {detail}")
    else:
        note = ""
        if accepted:
            note += f"; accepted: {'; '.join(accepted[:4])}"
        if stub_note:
            n_chains = sum(c for c, _ in stub_note.values())
            total = sum(t for _, t in stub_note.values())
            note += (f"; {n_chains} plane-fed escape stub(s) exempted "
                     f"({total:.1f}mm, all chains <= {stub_max}mm)")
        rep.ok("power/width", f"{len(seen)} power nets all >= {min_w}mm{note}")


def check_silk_inside(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    if pkg.outline is None or not pkg.silk:
        rep.skip("silk/inside-outline", "need Edge_Cuts and a silkscreen layer")
        return
    bb = pkg.outline.bbox()
    if bb is None:
        rep.skip("silk/inside-outline", "empty outline")
        return
    margin = float(cfg.get("silkscreen", {}).get("margin_mm", 0.0))
    x1, y1, x2, y2 = bb[0] + margin, bb[1] + margin, bb[2] - margin, bb[3] - margin
    # The ledger: [[silkscreen.accept]] x1, y1, x2, y2 (board frame mm, may
    # reach past the outline), reason, layer (optional). For a part whose
    # body overhangs the edge by design (an edge connector, a jack): its
    # outline is drawn where the part is, and the fab clipping it is
    # expected. A rectangle, so it cannot excuse silk anywhere else, and an
    # entry with no silk in it fails as stale.
    ledger = cfg.get("silkscreen", {}).get("accept") or []
    used = [False] * len(ledger)
    for i, a in enumerate(ledger):
        if not str(a.get("reason", "")).strip() or not all(k in a for k in ("x1", "y1", "x2", "y2")):
            rep.bad("silk/accept", f"[[silkscreen.accept]] #{i + 1} needs x1, y1, x2, y2 "
                                   f"and a reason")
            return

    def excused(lname: str, px: float, py: float) -> bool:
        for i, a in enumerate(ledger):
            if a.get("layer") and str(a["layer"]).replace(".", "_") != lname.replace(".", "_"):
                continue
            ax1, ax2 = sorted((float(a["x1"]), float(a["x2"])))
            ay1, ay2 = sorted((float(a["y1"]), float(a["y2"])))
            if ax1 <= px <= ax2 and ay1 <= py <= ay2:
                used[i] = True
                return True
        return False

    for lname, layer in pkg.silk.items():
        beyond = [
            (px, py)
            for px, py in layer.all_points()
            if not (x1 <= px <= x2 and y1 <= py <= y2)
        ]
        outside = [pt for pt in beyond if not excused(lname, *pt)]
        n_acc = len(beyond) - len(outside)
        if outside:
            sample = ", ".join(f"({px:.2f},{py:.2f})" for px, py in outside[:3])
            rep.bad(
                f"silk/{lname}",
                f"{len(outside)} points outside the board outline — fab will clip: {sample}",
            )
        else:
            rep.ok(f"silk/{lname}", "all inside outline" if not n_acc else
                   f"inside the outline but for {n_acc} point(s) in accepted overhang area(s)")
    stale = [str(a.get("name") or f"#{i + 1}") for i, (a, u) in enumerate(zip(ledger, used)) if not u]
    if stale:
        rep.bad("silk/accept", f"[[silkscreen.accept]] entries with no silk past the "
                               f"outline in them: {', '.join(stale)} -- remove them")


def check_mounting_holes(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    mh = cfg.get("mounting_holes", {})
    want = mh.get("count")
    dia = mh.get("diameter_mm")
    if not want or not dia:
        rep.skip("drill/mounting-holes", "no mounting hole rule in config")
        return
    tol = float(mh.get("tolerance_mm", 0.05))
    found = [h for h in pkg.holes if abs(h.diameter - float(dia)) <= tol]
    if len(found) == int(want):
        rep.ok("drill/mounting-holes", f"{len(found)} x {dia}mm")
    else:
        sizes = sorted({round(h.diameter, 3) for h in pkg.holes})
        rep.bad(
            "drill/mounting-holes",
            f"expected {want} at {dia}mm, found {len(found)}. "
            f"Drill sizes present: {sizes[:10]}",
        )


def check_fiducials(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    fd = cfg.get("fiducials", {})
    want = fd.get("count")
    if not want:
        rep.skip("fiducials", "no fiducial rule in config")
        return
    fids: list[tuple[str, Flash]] = []
    for lname, layer in pkg.copper.items():
        for f in layer.flashes:
            if f.aperture.function and "fiducial" in f.aperture.function.lower():
                fids.append((lname, f))
    pts: list[tuple[float, float]] = [(f.x, f.y) for _ln, f in fids]
    if not pts:
        rep.bad(
            "fiducials/count",
            "none found. KiCad tags these via X2 AperFunction — "
            "confirm you exported with X2 attributes on",
        )
        return
    # Each assembled side is registered on its own marks. With
    # `bottom_positions` given, `count` is the top's; without it `count` is
    # every mark on the board, as it always was.
    on = {side: [(f.x, f.y) for ln, f in fids if ln == cu]
          for side, cu in (("top", "F_Cu"), ("bottom", "B_Cu"))}
    n_bottom = len(fd.get("bottom_positions") or [])
    tally = f"{len(on['top'])} on the top, {len(on['bottom'])} on the bottom"
    if n_bottom:
        good = len(on["top"]) == int(want) and len(on["bottom"]) == n_bottom
        asked = f"{want} on the top and {n_bottom} on the bottom"
    else:
        good, asked = len(pts) == int(want), str(want)
    if not good:
        hint = ("" if n_bottom or not on["bottom"] else
                ". Marks on the bottom are declared with [fiducials] bottom_positions")
        rep.bad("fiducials/count", f"expected {asked}, found {tally}{hint}")
    else:
        rep.ok("fiducials/count", tally)

    judged = {s: p for s, p in on.items() if len(p) >= 3} or ({"board": pts} if len(pts) >= 3 else {})
    if judged:
        min_dev = float(fd.get("min_collinear_deviation_mm", 1.0))
        dev = {s: worst_collinear_deviation(p) for s, p in judged.items()}
        flat = {s: d for s, d in dev.items() if d < min_dev}
        if flat:
            rep.bad(
                "fiducials/collinear",
                "; ".join(f"{s}: most off-axis triple deviates only {d:.2f}mm"
                          for s, d in flat.items())
                + f" (need {min_dev}mm) — assembly can't resolve rotation",
            )
        else:
            rep.ok("fiducials/collinear",
                   ", ".join(f"{s} {d:.2f}mm off-axis" for s, d in dev.items()))

    if cfg.get("keepouts"):
        note = _frame_note(pkg)
        if note:
            rep.skip("fiducials/keepout", f"cannot check fiducials against keepouts: {note}")
        else:
            for ko in cfg.get("keepouts", []):
                if bool(ko.get("allow_pads", False)):
                    continue
                ko_layers = {config_layer(n) for n in (ko.get("layers") or list(pkg.copper))}
                inside = [
                    f for lname, f in fids
                    if lname in ko_layers and flash_hits_rect(f, ko)
                ]
                if inside:
                    rep.bad(
                        "fiducials/keepout",
                        f"{len(inside)} fiducial(s) inside keepout '{ko.get('name','?')}' "
                        "(keepout rules ban pours/tracks/vias, not pads)",
                    )


def flash_kind(f: Flash) -> str | None:
    """'pad', 'via', or None when the gerber carries no X2 attribute to say."""
    fn = (f.aperture.function or "").lower()
    if "viapad" in fn:
        return "via"
    if f.component or "pad" in fn:
        return "pad"
    return None


def check_keepouts(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    keepouts = cfg.get("keepouts", [])
    if not keepouts:
        rep.skip("keepouts", "none declared in config")
        return
    for ko in keepouts:
        name = ko.get("name", "keepout")
        layers = [config_layer(n) for n in ko.get("layers") or list(pkg.copper)]
        # Test the strict INTERIOR: a pour correctly carved around the
        # keepout leaves polygon vertices exactly ON the boundary line,
        # and flagging those would fail every fill that did the right
        # thing. Copper 1 um inside still fails.
        eps = 1e-3
        x1, x2 = sorted((float(ko["x1"]), float(ko["x2"])))
        y1, y2 = sorted((float(ko["y1"]), float(ko["y2"])))
        inner = {"x1": x1 + eps, "y1": y1 + eps, "x2": x2 - eps, "y2": y2 - eps}
        hits: dict[str, int] = {}
        # A layer the keepout names that is not in the package was never
        # looked at. That is a FAIL, not "clear": a typo'd layer name or a
        # dropped gerber would otherwise pass forever.
        absent = [lname for lname in layers if lname not in pkg.copper]
        if absent:
            rep.bad(f"keepouts/{name}",
                    f"layer(s) not in the package, so not checked: {', '.join(absent)} "
                    f"(package has {', '.join(sorted(pkg.copper)) or 'no copper'})")
            continue
        # The same opt-outs add_keepouts.py and check_placement.py honour.
        # A flash is a pad or a via and the X2 attributes say which; without
        # them it is counted as whatever is NOT allowed, never waved through.
        allow = {k: bool(ko.get(f"allow_{k}", False))
                 for k in ("pads", "vias", "tracks", "pours")}
        named: list[str] = []
        for lname in layers:
            layer = pkg.copper[lname]
            n = 0
            if not allow["tracks"]:
                n += sum(1 for d in layer.draws if draw_hits_rect(d, inner))
            for f in layer.flashes:
                kind = flash_kind(f)
                if kind and allow[kind + "s"]:
                    continue
                if kind is None and allow["pads"] and allow["vias"]:
                    continue
                if flash_hits_rect(f, inner):
                    n += 1
                    if f.component:
                        named.append(f"{f.component}.{f.pin or '?'}")
            if not allow["pours"]:
                n += sum(1 for poly in layer.regions if region_hits_rect(poly, inner))
            if n:
                hits[lname] = n
        if hits:
            detail = ", ".join(f"{k}:{v}" for k, v in hits.items())
            if named:
                detail += " (pads " + ", ".join(sorted(set(named))[:6]) + ")"
            rep.bad(f"keepouts/{name}", f"copper found on {detail}")
            continue
        note = _frame_note(pkg)
        if note:
            rep.skip(f"keepouts/{name}", f"no copper found, but {note}")
        else:
            rep.ok(f"keepouts/{name}", f"clear on {len(layers)} layer(s)")


def check_thermal_vias(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    zones = cfg.get("thermal_vias", [])
    if not zones:
        rep.skip("thermal-vias", "none declared in config")
        return
    for z in zones:
        name = z.get("name", "zone")
        want = z.get("min_count", z.get("count"))
        if want is None:
            rep.bad(f"thermal-vias/{name}", "no min_count: how many holes must be there?")
            continue
        want = int(want)
        found = sum(1 for h in pkg.holes if h.plated and in_rect(h.x, h.y, z))
        if found < want:
            rep.bad(f"thermal-vias/{name}", f"only {found}, need {want}")
            continue
        note = _frame_note(pkg)
        if note:
            rep.skip(f"thermal-vias/{name}", f"{found} found, but {note}")
        else:
            rep.ok(f"thermal-vias/{name}", f"{found} (need {want})")


def check_rf_budget(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    budgets = cfg.get("rf_budget", [])
    if not budgets:
        rep.skip("rf/length", "no RF budget in config")
        return
    for b in budgets:
        net = b["net"]
        limit = float(b["max_length_mm"])
        total = 0.0
        for layer in pkg.copper.values():
            for d in layer.draws:
                if net_matches(d.net, [net]):
                    total += d.length
        if total == 0:
            rep.bad(f"rf/{net}", "no copper found for this net — check the name")
        elif total > limit:
            rep.bad(f"rf/{net}", f"{total:.1f}mm routed, budget {limit}mm")
        else:
            rep.ok(f"rf/{net}", f"{total:.1f}mm of {limit}mm")


IPC_NC = "N/C"
IPC_NET_WIDTH = 14


def parse_ipc356(path: Path) -> tuple[dict[tuple[str, str], set[str]], dict[str, str]]:
    """(ref, pin) -> nets, from the 317/327 records of an IPC-D-356 file.

    Fixed columns (IPC-D-356A): record type 1-3, net 4-17, refdes 21-26,
    '-' 27, pin 28-31. Vias (refdes VIA) carry no pin and are skipped; 367
    records are non-plated holes. A net name longer than 14 characters does
    not fit its field; `P  NNAMEn <full name>` parameter records alias it,
    and are honoured when present.
    """
    nodes: dict[tuple[str, str], set[str]] = {}
    alias: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("P "):
            m = re.match(r"P\s+(NNAME\d+)\s+(\S.*)$", line)
            if m:
                alias[m.group(1)] = m.group(2).strip()
            continue
        if line[:3] not in ("317", "327") or len(line) < 28:
            continue
        ref = line[20:26].strip()
        if not ref or ref == "VIA" or line[26] != "-":
            continue
        net = line[3:17].strip()
        pin = line[27:31].strip()
        nodes.setdefault((ref, pin), set()).add(alias.get(net, net))
    return nodes, alias


# Spellings of "no connect" that are not the one netlist.csv uses. As written
# each is a net that ties its pins together.
_NC_LOOKALIKES = {"NC", "N/C", "N.C.", "N.C", "DNC", "NOCONNECT", "NO_CONNECT",
                  "NO-CONNECT", "NO CONNECT"}


def _utf8(path: Path) -> str:
    """The text of a file a person saved. ValueError when it is not UTF-8."""
    raw = path.read_bytes()
    try:
        if b"\0" in raw:
            raise ValueError
        return raw.decode("utf-8-sig")
    except ValueError:                  # UnicodeDecodeError is one
        raise ValueError(f"{path.name} is not UTF-8 text. Save it as UTF-8 (a spreadsheet calls "
                         f"that `CSV UTF-8`)") from None


def _reads_as_row(line: str) -> bool:
    """Is this line, inside a quoted note, a row of its own: a net, a part and
    a pin? Not a list of parts, `R4, R5, R6`. Where a space follows a comma, all
    three have to be one word and the part has to have a number, or a sentence
    with commas in it would be one, and so would `R4, C5, D6`."""
    m = re.match(r"([^,]*[^,\s])\s*,(\s*)([A-Za-z_]+)(\d?)[\w.]*\s*,(\s*)([^,]*[^,\s])", line)
    if m is None:
        return False
    net, gap, letters, number, gap2, pin = m.groups()
    numbered = re.compile(letters + r"\d")
    if gap or gap2:
        return bool(number) and not numbered.match(pin) and not re.search(r"\s", net.strip() + pin) \
            and re.fullmatch(r"(\s*[A-Za-z]{1,3}\d+\s*,){3}", ",".join(line.split(",")[:3]) + ",") is None
    return not (number and numbered.match(pin) and numbered.match(net.split()[-1]))


def read_netlist(path: Path, aliases: list[dict]) -> tuple[dict[tuple[str, str], str], list[str]]:
    """({(ref, pad): net}, faults) of netlist.csv, [[pin_alias]] applied.

    Strict: a quote that is opened and not closed takes the rows after it with
    it, and a pin nobody reads is a pin nobody checks. The build has a reader
    of its own (_netlist.py). This one is separate, so a fault in that one is
    seen here; test_netlist.py gives both the same files.
    """
    rows: dict[tuple[str, str], tuple[str, int]] = {}
    faults: list[str] = []
    try:
        reader = csv.reader(io.StringIO(_utf8(path), newline=""), strict=True)
    except ValueError as exc:
        return {}, [str(exc)]
    start = 1
    header = False
    while True:
        try:
            raw = next(reader)
        except StopIteration:
            break
        except csv.Error as exc:
            return {}, [f"line {start}: a quote is not closed, or text follows a closed one ({exc})"]
        line, start = start, reader.line_num + 1
        taken = [ln for x in raw for ln in x.splitlines()[1:] if _reads_as_row(ln)]
        if taken:
            return {}, [f"line {line}: a quote opened here takes in the row {taken[0].strip()!r}"]
        f = [x.strip() for x in raw]
        if not any(f) or f[0].startswith("#"):
            continue
        if [x.lower() for x in f[:3]] == ["net", "refdes", "pin"]:
            header = True
            continue
        if not header:
            return {}, [f"line {line}: the first line must be the header, Net,RefDes,Pin"]
        if len(f) < 3 or not all(f[:3]):
            faults.append(f"line {line}: a row needs Net, RefDes and Pin")
            continue
        net, ref, pin = f[:3]
        if net != "NC" and net.upper() in _NC_LOOKALIKES:
            faults.append(f"line {line}: a no-connect is spelled NC exactly, not {net!r}")
        if not (net + ref + pin).isprintable():
            faults.append(f"line {line}: {ref}.{pin} on {net!r} holds an invisible character")
        if (ref, pin) in rows:
            faults.append(f"line {line}: {ref}.{pin} has a row already (line {rows[ref, pin][1]})")
        rows.setdefault((ref, pin), (net, line))
    if not rows and not faults:
        faults.append("no rows")

    to: dict[tuple[str, str], tuple[str, bool]] = {}
    for e in aliases:
        node = (str(e.get("ref") or "").strip(), str(e.get("pin") or "").strip())
        if node not in rows or node in to or not e.get("lib_pin"):
            faults.append(f"[[pin_alias]] {'.'.join(node)}: "
                          + ("there is no such row" if node not in rows else
                             "it is there twice" if node in to else "lib_pin is missing"))
            continue
        to[node] = str(e["lib_pin"]).strip(), bool(e.get("skip"))
    pads: dict[tuple[str, str], str] = {}
    for (ref, pin), (net, _line) in rows.items():
        pad, skip = to.get((ref, pin), (pin, False))
        if skip:
            continue
        if (ref, pad) in pads:
            faults.append(f"two rows of {ref} are pad {pad}")
        pads.setdefault((ref, pad), net)
    for (ref, pin), (pad, skip) in to.items():
        if skip and pads.get((ref, pad)) != rows[ref, pin][0]:
            faults.append(f"{ref}.{pin} on {rows[ref, pin][0]} is one pad with {ref}.{pad} on "
                          f"{pads.get((ref, pad), 'nothing')}")
    return pads, faults


# Where a name is cut to its field: refdes six characters, pin four.
IPC_REF_WIDTH, IPC_PIN_WIDTH = 6, 4
# KiCad gives a pad that is joined to nothing a net of its own,
# `unconnected-(J1-NAME-Pad1)`, and the file has room for its tail.
IPC_LONE_PAD = re.compile(r"^UNCONNECTED-|PAD[^)]*\)(#\d+)?$", re.I)


def _ipc_fits(said: str, net: str) -> bool:
    """Can `said` be how an IPC-D-356 file writes this net?

    A name over 14 characters does not fit its field. KiCad keeps the tail,
    upper-cased, with `?` for what is not plain ASCII, and tells two names with
    one tail apart by a number (`AKER_OUT_P#1`). Others keep the head.
    """
    if said.upper() in (net.upper(), net[:IPC_NET_WIDTH].upper()):
        return True
    plain = "".join(c if "!" <= c <= "~" else "?" for c in net).upper()
    tail = plain[-IPC_NET_WIDTH:]
    return said.upper() == tail or re.fullmatch(
        re.escape(tail[-10:]) + r"#\d+", said.upper()) is not None


def _both(names) -> str:
    return " and ".join(sorted(names))


def _one_name_each(groups: list[tuple[str, set[str], set[str]]],
                   called: dict[str, set[str]]) -> list[str]:
    """What is wrong with pins the file cannot tell apart, group by group.

    A group is (its pins, the nets netlist.csv puts them on, the names the file
    has for them). Which pin has which name cannot be read, but a net has one
    name and a name is one net's: as many names as nets, and a way to give them
    out that agrees with every other pin. `called` is what the pins that stand
    alone already say, net -> its names.
    """
    out = [f"{pins}: package says {_both(names)}, netlist.csv says {_both(nets)}: {len(names)} "
           f"name(s) for {len(nets)} nets" for pins, nets, names in groups if len(names) != len(nets)]
    groups = [g for g in groups if len(g[1]) == len(g[2])]
    may: dict[str, set[str]] = {}               # net -> the names it can have
    for _pins, nets, names in groups:
        for net in nets:
            fits = {n for n in names if _ipc_fits(n, net)}
            may[net] = may.get(net, called.get(net) or fits) & fits
    owner = {name: net for net, names in called.items() for name in names}
    todo = True
    while todo:                                 # a name that must be one net's is no other's
        for net, names in may.items():
            names -= {n for n in names if owner.get(n, net) != net}
        todo = [(n, net) for net, names in may.items() if len(names) == 1
                for n in names if n not in owner]
        owner.update(todo[:1])

    def give(net: str, names: set[str], given: dict[str, str], tried: set[str]) -> bool:
        for n in sorted((may[net] & names) - tried):
            tried.add(n)
            if n not in given or give(given[n], names, given, tried):
                given[n] = net
                return True
        return False

    for pins, nets, names in groups:
        given: dict[str, str] = {}
        if not all(give(net, names, given, set()) for net in sorted(nets)):
            out.append(f"{pins}: package says {_both(names)}, netlist.csv says {_both(nets)}, and "
                       f"one of these names is another net's elsewhere")
    return out


def netlist_problems(pads: dict[tuple[str, str], str],
                     actual: dict[tuple[str, str], set[str]]) -> tuple[list[str], str]:
    """(what is wrong, a remark) with a package's pins, against netlist.csv's.

    Names are cut to fit the file, so a pin's net is judged by its name and by
    its company: two nets of netlist.csv under one name in the file are joined,
    however alike they look when cut.
    """
    out: list[str] = []
    # The pins behind each name the file has room for: more than one when
    # CONNECTOR1 and CONNECTOR2 both became CONNEC.
    cut: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for ref, pad in pads:
        cut.setdefault((ref[:IPC_REF_WIDTH], pad[:IPC_PIN_WIDTH]), []).append((ref, pad))
    lists_nc = any(g == IPC_NC or IPC_LONE_PAD.search(g) for nets in actual.values() for g in nets)
    called: dict[str, dict[str, str]] = {}      # name in the file -> {net: a pin on it}
    groups: list[tuple[str, set[str], set[str]]] = []
    for node, pins in sorted(cut.items()):
        nets, got = {pads[p] for p in pins}, actual.get(node, set())
        label = "/".join(f"{ref}.{pad}" for ref, pad in pins)
        if nets == {"NC"}:
            out += [f"{label}: package says {g}, netlist.csv says NC" for g in sorted(got)
                    if g != IPC_NC and not IPC_LONE_PAD.search(g)]
            continue
        if not got:
            out.append(f"{label} ({_both(nets)}): not in the package")
            continue
        spare = {g for g in got if g == IPC_NC or ("NC" in nets and IPC_LONE_PAD.search(g))}
        match = {g: [n for n in sorted(nets) if n != "NC" and _ipc_fits(g, n)] for g in got}
        wrong = {g for g in got - spare if not match[g]}
        absent = {n for n in nets - {"NC"} if not any(n in m for m in match.values())}
        # With pins on no net in the group, one of its names must be that.
        if wrong or absent or bool(spare) != ("NC" in nets and (lists_nc or bool(spare))):
            out.append(f"{label}: package says {_both(got)}, netlist.csv says {_both(nets)}")
        elif len(nets) == 1 and len(got) == 1:
            called.setdefault(*got, {}).setdefault(*nets, label)
        else:
            groups.append((label, nets - {"NC"}, got - spare))
    split: dict[str, set[str]] = {}
    for name, nets in sorted(called.items()):
        if len(nets) > 1:
            out.append(f"{_both(nets)} are one net in the package, {name} "
                       f"({', '.join(sorted(nets.values()))})")
        for net in nets:
            split.setdefault(net, set()).add(name)
    out += [f"{net} is {len(names)} nets in the package, {_both(names)}"
            for net, names in sorted(split.items()) if len(names) > 1]
    out += _one_name_each(groups, split)

    parts = {ref for ref, _pad in cut}
    mounts = []
    for (ref, pad), nets in sorted(actual.items()):
        if (ref, pad) in cut:
            continue
        if not all(n == IPC_NC or IPC_LONE_PAD.search(n) for n in nets):
            out.append(f"{ref}.{pad} on {_both(nets)}: not in netlist.csv")
        elif pad == "MP":
            mounts.append(ref)
        elif ref in parts:
            # Nobody decided about this pad. The metal pad under a chip came
            # out on no net this way, with every other check green.
            out.append(f"{ref}.{pad}: on no net, and netlist.csv has no row for it")
    alike = sum(len(p) for p in cut.values() if len(p) > 1)
    said = [f"{alike} pins whose names are alike when cut were compared as groups"] if alike else []
    said += [f"mounting pads on no net: {', '.join(mounts[:12])}"] if mounts else []
    return out, "; ".join(said)


def check_netlist(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    """Level 0, run on what ships: the package's netlist against netlist.csv.

    The round-trip diff in the build proves the SCHEMATIC matches
    netlist.csv. Fifteen passes rewrite the board after that. This proves
    the netlist the fab will e-test against (the IPC-D-356 export) still
    says what netlist.csv says: every pin on its net, nothing extra, and no
    pad of a listed part left out. `[[pin_alias]]` entries are applied the way
    the build applies them.
    """
    if not pkg.ipc356:
        rep.skip("netlist", "no IPC-D-356 netlist (.d356/.ipc) in the package -- "
                            "nothing proves the shipped copper matches netlist.csv")
        return
    if pkg.netlist_csv is None or not pkg.netlist_csv.exists():
        rep.skip("netlist", "no netlist.csv given (--netlist, or beside the config)")
        return
    pads, faults = read_netlist(pkg.netlist_csv, cfg.get("pin_alias") or [])
    if faults:
        rep.bad("netlist", f"{pkg.netlist_csv.name} cannot be read as one row per pin: "
                           + "; ".join(faults[:6]) + (" ..." if len(faults) > 6 else ""))
        return
    wired = sum(1 for n in pads.values() if n != "NC")
    for path in pkg.ipc356:
        problems, remark = netlist_problems(pads, parse_ipc356(path)[0])
        if problems:
            rep.bad(f"netlist/{path.name}", f"{len(problems)} mismatch(es): "
                    + "; ".join(problems[:8]) + (" ..." if len(problems) > 8 else ""))
        else:
            rep.ok(f"netlist/{path.name}", f"{wired} netlist.csv pins all on their nets, none extra"
                                           + (f"; {remark}" if remark else ""))


def _pad_pattern_match(ref: str | None, pin: str | None, patterns: list[str]) -> bool:
    """Match a pad (ref, pin) against 'Ref.Pad' or 'Ref' glob patterns."""
    if not ref:
        return False
    from fnmatch import fnmatch

    full = f"{ref}.{pin}" if pin else None
    for raw in patterns:
        pat = str(raw).strip()
        if not pat:
            continue
        if "." in pat:
            if full is not None and fnmatch(full, pat):
                return True
        elif fnmatch(ref, pat):
            return True
    return False


def check_vias_in_pads(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    """Flag any non-exempt via whose copper/drill encroaches on an SMD mask opening.

    Reads the exported drill file(s), F_Mask / B_Mask gerbers, and copper ViaPad
    flashes (to get each via's exact outer copper radius). Catches both same-side
    via-in-pad and cross-layer collisions (e.g. a via under an opposite-side SMD
    pad or fiducial).
    """
    if not pkg.mask or not pkg.drill_files:
        rep.skip("vias/in-pad", "need solder mask (F_Mask/B_Mask) and drill file")
        return
    route_cfg = cfg.get("route") or {}
    if route_cfg.get("forbid_via_in_pad") is False:
        rep.skip("vias/in-pad", "forbid_via_in_pad = false in config")
        return

    # Collect ViaPad flashes from outer copper layers so we know each via's
    # true copper diameter (a board can mix 0.45 mm fanout vias and 0.6 mm vias).
    via_cu_flashes: list[Flash] = []
    for cname in ("F_Cu", "B_Cu"):
        clayer = pkg.copper.get(cname)
        if not clayer:
            continue
        for f in clayer.flashes:
            if f.aperture.function and "via" in f.aperture.function.lower():
                via_cu_flashes.append(f)

    # Identify which holes are vias vs component/mounting holes.
    has_drill_x2 = any(h.function for h in pkg.holes)
    via_holes: list[Hole] = []
    comp_holes: list[Hole] = []
    max_via_drill = float(route_cfg.get("max_via_drill_mm", 0.55))
    for h in pkg.holes:
        if not h.plated:
            comp_holes.append(h)
            continue
        if has_drill_x2:
            if h.function and "via" in h.function.lower():
                via_holes.append(h)
            else:
                comp_holes.append(h)
        elif via_cu_flashes:
            if any(math.hypot(h.x - vf.x, h.y - vf.y) <= 0.05 for vf in via_cu_flashes):
                via_holes.append(h)
            else:
                comp_holes.append(h)
        else:
            if h.diameter <= max_via_drill:
                via_holes.append(h)
            else:
                comp_holes.append(h)

    if not via_holes:
        rep.ok("vias/in-pad", "0 vias to check")
        return

    # Resolve each via's copper radius (outer pad if found in F_Cu/B_Cu, else drill).
    vias: list[tuple[Hole, float]] = []
    for h in via_holes:
        cu_r = h.diameter / 2.0
        for vf in via_cu_flashes:
            if math.hypot(h.x - vf.x, h.y - vf.y) <= 0.05:
                hw, hh = flash_half_extent(vf.aperture)
                cu_r = max(cu_r, hw, hh)
                break
        else:
            # No X2 ViaPad tag: look for a concentric circular copper flash sized
            # like a via annular ring on F_Cu/B_Cu.
            for cname in ("F_Cu", "B_Cu"):
                clayer = pkg.copper.get(cname)
                if not clayer:
                    continue
                for cf in clayer.flashes:
                    if (
                        cf.aperture.shape == "C"
                        and cf.aperture.params
                        and math.hypot(h.x - cf.x, h.y - cf.y) <= 0.05
                        and h.diameter <= cf.aperture.params[0] <= h.diameter + 0.6
                    ):
                        cu_r = max(cu_r, cf.aperture.params[0] / 2.0)
                        break
        vias.append((h, cu_r))

    allow_pats = [str(x) for x in (route_cfg.get("allow_via_in_pad") or [])]
    no_via_pats = [str(x) for x in (route_cfg.get("no_via_pads") or [])]
    fanout_thermals = {
        (str(tv.get("ref", "")), str(tv.get("pad", "")))
        for tv in ((cfg.get("fanout") or {}).get("thermal_vias") or [])
        if isinstance(tv, dict) and tv.get("ref") and tv.get("pad") is not None
    }
    thermal_rects = cfg.get("thermal_vias") or []

    def is_exempt(h: Hole, ref: str | None, pin: str | None) -> bool:
        if _pad_pattern_match(ref, pin, no_via_pats):
            return False
        if _pad_pattern_match(ref, pin, allow_pats):
            return True
        if ref and pin and (ref, pin) in fanout_thermals:
            return True
        if any(in_rect(h.x, h.y, r) for r in thermal_rects):
            return True
        return False

    violations: list[str] = []
    exempt: dict[str, int] = {}         # pad -> vias in it that the config allows
    for mname in sorted(pkg.mask):
        mlayer = pkg.mask[mname]
        cu_pair = pkg.copper.get("F_Cu" if mname == "F_Mask" else "B_Cu")
        cu_pins: list[tuple[float, float, str, str | None]] = []
        if cu_pair:
            for cf in cu_pair.flashes:
                if cf.component:
                    cu_pins.append((cf.x, cf.y, cf.component, cf.pin))

        for mf in mlayer.flashes:
            if mf.aperture.function and "via" in mf.aperture.function.lower():
                continue
            # Skip THT / NPTH pads (their own component/mounting drill sits here).
            if any(math.hypot(mf.x - ch.x, mf.y - ch.y) <= 0.05 for ch in comp_holes):
                continue
            ref, pin = mf.component, mf.pin
            if ref is None or pin is None:
                for cx, cy, cref, cpin in cu_pins:
                    if math.hypot(mf.x - cx, mf.y - cy) <= 0.05:
                        if ref is None:
                            ref = cref
                        if pin is None and (ref == cref):
                            pin = cpin
                        break
            for h, cu_r in vias:
                d = point_to_flash_dist(h.x, h.y, mf)
                if d < cu_r - 1e-4:
                    label = f"{ref}.{pin}" if (ref and pin) else (ref or "pad")
                    if is_exempt(h, ref, pin):
                        exempt[label] = exempt.get(label, 0) + 1
                        continue
                    kind = "drill" if d < h.diameter / 2.0 - 1e-4 else "copper"
                    violations.append(
                        f"{mname} {label} ({h.x:.2f},{h.y:.2f} {kind})"
                    )
        for poly in mlayer.regions:
            for h, cu_r in vias:
                d = point_to_polygon_dist(h.x, h.y, poly)
                if d < cu_r - 1e-4:
                    if is_exempt(h, None, None):
                        key = f"{mname} opening at {h.x:.1f},{h.y:.1f}"
                        exempt[key] = exempt.get(key, 0) + 1
                        continue
                    kind = "drill" if d < h.diameter / 2.0 - 1e-4 else "copper"
                    violations.append(f"{mname} region ({h.x:.2f},{h.y:.2f} {kind})")

    if violations:
        shown = "; ".join(violations[:6])
        more = f" (+{len(violations) - 6} more)" if len(violations) > 6 else ""
        rep.bad(
            "vias/in-pad",
            f"{len(violations)} via(s) encroach on SMD solder mask opening(s): {shown}{more}",
        )
    else:
        layers = "/".join(sorted(pkg.mask))
        if exempt:
            pads = sorted(exempt, key=lambda k: (-exempt[k], k))
            shown = ", ".join(f"{k} x{exempt[k]}" for k in pads[:12])
            more = f" (+{len(pads) - 12} more pads)" if len(pads) > 12 else ""
            rep.ok(
                "vias/in-pad",
                f"{len(via_holes)} via(s), none in an SMD mask opening on {layers} but these, "
                f"allowed in board.toml: {shown}{more}. Solder drains through an open via: "
                f"order them filled and capped, or be sure each pad can spare it",
            )
        else:
            rep.ok("vias/in-pad", f"{len(via_holes)} via(s) clear of SMD mask openings on {layers}")


def check_assembly(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    """The BOM and CPL carry a verdict from the fab's own data, for these bytes.

    assembly_check.py compares every placement with the footprint JLCPCB's
    library holds for the part, the pinout with its symbol, and the stock
    with the batch, and writes build/assembly.json. A package whose assembly
    files were never checked, failed, or were re-exported since, is not one
    to order: the gerbers passing says nothing about which way round the
    charger goes on.
    """
    jlc = (cfg.get("fab") or {}).get("jlc") or {}
    if not jlc.get("bom_csv"):
        rep.skip("assembly", "no [fab.jlc] in config: bare boards only")
        return
    import hashlib

    jdir = pkg.root / "jlcpcb"
    bom = sorted(jdir.glob("*_BOM.csv")) if jdir.is_dir() else []
    cpl = sorted(jdir.glob("*_CPL.csv")) if jdir.is_dir() else []
    if len(bom) != 1 or len(cpl) != 1:
        rep.bad("assembly", f"[fab.jlc] is declared but {jdir} holds {len(bom)} BOM and "
                            f"{len(cpl)} CPL file(s) -- run `make export`")
        return
    verdict_path = (pkg.config_dir or pkg.root.parent) / "build" / "assembly.json"
    if not verdict_path.exists():
        rep.bad("assembly", "the BOM/CPL have no verdict: rotation, origin, pinout and "
                            "stock were never checked against JLC's own data -- run "
                            "`make assembly` (needs the network)")
        return
    try:
        v = json.loads(verdict_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        rep.bad("assembly", f"{verdict_path.name} is not valid JSON ({exc})")
        return

    def digest(p: Path) -> str:
        return hashlib.sha256(p.read_bytes()).hexdigest()

    if v.get("bom_sha256") != digest(bom[0]) or v.get("cpl_sha256") != digest(cpl[0]):
        rep.bad("assembly", "the BOM/CPL changed since they were checked (the verdict "
                            "is for different bytes) -- run `make assembly` again")
        return
    if not v.get("passed"):
        fails, person = v.get("failures") or [], v.get("needs_person") or []
        why = (f"{len(fails)} wrong: " if fails else "") + "; ".join(fails[:3]) \
            + (" ..." if len(fails) > 3 else "")
        if person:
            why += (("; " if why else "nothing found wrong, but ")
                    + f"{len(person)} placement(s) only a person can confirm: "
                    + ", ".join(p.split(" ")[0].rstrip(":") for p in person[:8])
                    + (" ..." if len(person) > 8 else ""))
        if not v.get("stock_checked", True):
            why = (why + "; " if why else "") + "stock was not checked"
        rep.bad("assembly", f"assembly check FAILED: {why}")
        return
    import datetime

    max_age = float(jlc.get("stock_max_age_days", 30))
    try:
        age = (datetime.datetime.now(datetime.timezone.utc)
               - datetime.datetime.fromisoformat(v["checked_at"])).total_seconds() / 86400
    except (KeyError, ValueError):
        rep.bad("assembly", "verdict carries no readable checked_at date")
        return
    if age > max_age:
        rep.bad("assembly", f"stock was checked {age:.0f} days ago (limit "
                            f"{max_age:g}, [fab.jlc] stock_max_age_days) -- run "
                            f"`make assembly` again before ordering")
        return
    acc = len(v.get("accepted") or [])
    rep.ok("assembly", f"{v.get('placements')} placement(s) match JLC's library, pinouts "
                       f"agree, stock covers {v.get('boards')} board(s) "
                       f"({v['checked_at'][:10]})" + (f"; {acc} accepted" if acc else ""))


def check_critical_nets(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    """[[route.critical]] held against the copper the fab will plot.

    The board-side gate (scripts/build/critical_nets.py) reads the .kicad_pcb;
    this reads the gerbers, with its own geometry, so the two can disagree.
    A net's tracks are the stroked draws carrying its net attribute, its
    vias the via-pad flashes, its pads the flashes that name a component.
    The plane test asks whether ANY region on the named layer lies under the
    track: a gerber region does not say which net it is.
    """
    route = cfg.get("route") or {}
    if not route.get("critical") and not route.get("critical_none"):
        rep.skip("critical/nets", "no [[route.critical]] class and no [route] critical_none")
        return
    if route.get("critical_none") and not route.get("critical"):
        rep.ok("critical/nets", f"none declared: {route['critical_none']}")
        return
    if pkg.netlist_csv is None:
        rep.bad("critical/nets", "needs netlist.csv (--netlist) to resolve the class patterns")
        return
    _critical = pipeline_module("_critical")
    if _critical is None:
        rep.bad("critical/nets", "this file was copied out alone, and the class rules are in "
                                 "scripts/build/_critical.py")
        return
    try:
        crit = _critical.load(cfg, _critical.net_names(pkg.netlist_csv))
    except ValueError as exc:       # a class, or netlist.csv itself
        rep.bad("critical/nets", str(exc))
        return

    STEP = 0.1
    length: dict[str, float] = {}
    for c in crit.classes:
        allowed = {_critical.canon_layer(x) for x in (c.layers or [])}
        plane = None
        if c.over_plane:
            plane = pkg.copper.get(_critical.canon_layer(c.over_plane["layer"]))
        for net in c.nets:
            tag = f"critical/{c.name}/{net}"
            draws = [(ln, d) for ln, layer in pkg.copper.items() for d in layer.draws
                     if d.net == net and not d.in_region]
            vias = {(round(fl.x, 3), round(fl.y, 3))
                    for layer in pkg.copper.values() for fl in layer.flashes
                    if fl.net == net and "viapad" in (fl.aperture.function or "").lower()}
            own_pads = [(ln, fl) for ln, layer in pkg.copper.items() for fl in layer.flashes
                        if fl.net == net and fl.component]
            total = sum(d.length for _ln, d in draws)
            length[net] = total
            if not draws:
                if len(own_pads) > 1:
                    rep.bad(tag, "no track carries this net in the gerbers")
                else:
                    rep.skip(tag, "no track and at most one pad in the gerbers")
                continue
            bad: list[str] = []
            widths = [d.width for _ln, d in draws if d.width is not None]
            if c.width_mm is not None and widths and min(widths) < c.width_mm - 1e-6:
                bad.append(f"a track is {min(widths):.3f} mm wide (class {c.width_mm:g})")
            used = {_critical.canon_layer(ln) for ln, _d in draws}
            if allowed and used - allowed:
                bad.append(f"tracks on {sorted(used - allowed)} (class allows {sorted(allowed)})")
            if c.max_vias is not None and len(vias) > c.max_vias:
                bad.append(f"{len(vias)} via(s) (class allows {c.max_vias})")
            if c.max_length_mm is not None and total > c.max_length_mm + 1e-6:
                bad.append(f"{total:.2f} mm of track (class allows {c.max_length_mm:g})")
            min_clear, clear_to = None, ""
            worst_gap = 0.0
            if c.over_plane and plane is None:
                bad.append(f"no {c.over_plane['layer']} gerber to run over")
            boxes = []
            if plane is not None:
                for poly in plane.regions:
                    xs = [p[0] for p in poly]
                    ys = [p[1] for p in poly]
                    boxes.append((min(xs), min(ys), max(xs), max(ys), poly))
            for ln, d in draws:
                n = max(1, int(math.ceil(d.length / STEP)))
                step = d.length / n
                hw = (d.width or 0.0) / 2.0
                run = 0.0
                layer = pkg.copper[ln]
                for k in range(n + 1):
                    x = d.x1 + (d.x2 - d.x1) * k / n
                    y = d.y1 + (d.y2 - d.y1) * k / n
                    if c.clearance_mm is not None and not any(
                            pl == ln and point_to_flash_dist(x, y, fl) <= c.escape_mm
                            for pl, fl in own_pads):
                        for o in layer.draws:
                            if o.net == net or o.in_region or o.width is None:
                                continue
                            dist = _pt_seg_dist(x, y, o.x1, o.y1, o.x2, o.y2) - hw - o.width / 2.0
                            if min_clear is None or dist < min_clear:
                                min_clear, clear_to = dist, f"track of {o.net or '(no net)'}"
                        for o in layer.flashes:
                            if o.net == net:
                                continue
                            dist = point_to_flash_dist(x, y, o) - hw
                            if min_clear is None or dist < min_clear:
                                min_clear, clear_to = dist, (f"pad {o.component}.{o.pin}" if o.component
                                                             else f"via of {o.net or '(no net)'}")
                    if plane is not None:
                        over = any(bx0 <= x <= bx1 and by0 <= y <= by1 and point_in_polygon(x, y, poly)
                                   for bx0, by0, bx1, by1, poly in boxes)
                        if over:
                            run = 0.0
                        else:
                            run = run + step if k > 0 else 0.0
                            worst_gap = max(worst_gap, run)
            if c.clearance_mm is not None and min_clear is not None \
                    and min_clear < c.clearance_mm - 1e-6:
                bad.append(f"{min_clear:.3f} mm from a {clear_to} (class wants {c.clearance_mm:g})")
            if plane is not None and worst_gap > c.over_plane["max_gap_mm"] + 1e-6:
                bad.append(f"{worst_gap:.2f} mm of track with no copper under it on "
                           f"{c.over_plane['layer']} (class allows {c.over_plane['max_gap_mm']:g})")
            said = [f"{total:.2f} mm", f"{len(vias)} via(s)", "/".join(sorted(used))]
            if widths:
                said.append(f"w>={min(widths):.2f}")
            if min_clear is not None:
                said.append(f"clear {min_clear:.2f}")
            if plane is not None:
                said.append(f"plane gap {worst_gap:.2f}")
            if bad:
                rep.bad(tag, "; ".join(bad))
            else:
                rep.ok(tag, ", ".join(said))
        if c.max_skew_mm is not None and all(n in length for n in c.nets):
            a, b_ = c.nets
            skew = abs(length[a] - length[b_])
            if skew > c.max_skew_mm + 1e-6:
                rep.bad(f"critical/{c.name}/skew", f"{a} and {b_} differ by {skew:.2f} mm "
                                                    f"(class allows {c.max_skew_mm:g})")
            else:
                rep.ok(f"critical/{c.name}/skew", f"{skew:.2f} mm")


CHECKS = [
    check_settings,
    check_package_sane,
    check_source,
    check_netlist,
    check_frame,
    check_planes_clean,
    check_power_widths,
    check_silk_inside,
    check_mounting_holes,
    check_fiducials,
    check_keepouts,
    check_thermal_vias,
    check_vias_in_pads,
    check_rf_budget,
    check_critical_nets,
    check_assembly,
]


# --------------------------------------------------------------------------
# starter config
# --------------------------------------------------------------------------

STARTER = '''\
# board.toml — what this board is supposed to be.
# Every rule you add here is one you never have to remember again.
# Anything you catch by hand, add as a rule. That is the whole point.

[board]
name = "my-board"

[layers]
# Inner layers you declared solid planes. Any track on these is a FAIL:
# a signal here breaks the reference plane for everything above it.
planes = ["In1_Cu", "In2_Cu"]

[nets.power]
# The generated netclass patterns (VCC*, VDD*, +*V) match none of the usual
# names, so power traces come out at default width and nothing errors.
patterns = ["VBUS", "VSYS", "VBAT", "+3V3", "+5V", "GND", "VDD*", "VCC*"]
min_width_mm = 0.30
# Nets fed by an inner plane have legitimately thin surface stubs (a pad
# escape into a via). Listing them here exempts CONNECTED CHAINS of thin
# copper up to stub_max_mm; longer chains are routed runs — even chopped
# into short segments they stay connected — and still fail min_width_mm.
# plane_fed = ["GND", "+3V3"]
# stub_max_mm = 3.0

[frame]
# Guards against the checker inspecting the wrong region. Every rectangle
# below is in absolute board coordinates; if the export lands the board
# somewhere else, they point at empty space and report PASS. Fill in the
# Edge_Cuts bounding box you expect. Without this, keepout and via-zone
# checks report SKIP rather than PASS — a check that looked in the wrong
# place is not a check that passed.
# outline_bbox = [0.0, 0.0, 68.58, 53.34]
# tolerance_mm = 0.5

[silkscreen]
# Fab clips anything past the outline, so it just prints bare.
margin_mm = 0.0

[mounting_holes]
# Not netlist objects — nothing emits them and nothing checks them.
count = 4
diameter_mm = 3.2
tolerance_mm = 0.05

[fiducials]
count = 3
min_collinear_deviation_mm = 1.0

# Keepouts ban pours, tracks and vias — but not pads. Declare them here and
# this checks all layers, pads included.
# [[keepouts]]
# name = "antenna"
# x1 = 100.0
# y1 = 80.0
# x2 = 112.0
# y2 = 88.0
# layers = ["F_Cu", "In1_Cu", "In2_Cu", "B_Cu"]

# [[thermal_vias]]
# name = "module_exposed_pad"
# x1 = 120.0
# y1 = 90.0
# x2 = 130.0
# y2 = 98.0
# min_count = 9

# [[rf_budget]]
# net = "ANT"
# max_length_mm = 25.0
'''


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="validate_gerbers",
        description="Check a KiCad fab package against what you meant to build.",
    )
    ap.add_argument("package", nargs="?",
                    help="directory containing the exported gerbers (default: [fab] out_dir of "
                         "the config, else fab/ beside it)")
    ap.add_argument("-c", "--config", default=None,
                    help="rules file (default: board.toml, optional; one you NAME must exist)")
    ap.add_argument("--netlist", default=None,
                    help="netlist.csv to hold the package's IPC-D-356 netlist to "
                         "(default: netlist.csv beside the config, if present)")
    ap.add_argument("--board", default=None,
                    help="the .kicad_pcb this package was exported from; FAIL if it "
                         "has changed since (export_fab.py stamps the package)")
    ap.add_argument("--init", action="store_true", help="write a starter board.toml and exit")
    ap.add_argument("--no-color", action="store_true")
    args = ap.parse_args(argv)

    if args.init:
        dest = Path(args.config or "board.toml")
        if dest.exists():
            print(f"{dest} already exists — not overwriting.", file=sys.stderr)
            return 1
        dest.write_text(STARTER)
        print(f"Wrote {dest}. Edit it, then run:\n  python3 {sys.argv[0]} ./fab/")
        return 0

    cfg: dict = {}
    cfg_path = Path(args.config or "board.toml")
    if args.config and not cfg_path.exists():
        # Asked for by name and not there: every rule would SKIP and the gate
        # would go green on a typo. Only the implicit default is optional.
        print(f"Config not found: {cfg_path}", file=sys.stderr)
        return 2
    if cfg_path.exists():
        try:
            cfg = tomllib.loads(_utf8(cfg_path))
        except tomllib.TOMLDecodeError as exc:
            print(f"{cfg_path}: not valid TOML ({exc})", file=sys.stderr)
            return 2
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
    elif not args.package:
        ap.print_help()
        return 2
    else:
        print(
            f"No {cfg_path} found — running structural checks only.\n"
            f"Run with --init to create one.\n",
            file=sys.stderr,
        )

    # The folder export writes to is a setting. A gate with a folder of its own
    # passed the package of an older order.
    fab = cfg.get("fab")
    root = Path(args.package) if args.package else cfg_path.parent / str(
        (fab if isinstance(fab, dict) else {}).get("out_dir", "fab"))
    if not root.is_dir():
        print(f"Not a directory: {root}" + ("" if args.package else
              " -- run `make export`, or name the package"), file=sys.stderr)
        return 2
    pkg = load_package(root)
    if args.netlist:
        netlist = Path(args.netlist)
        if not netlist.exists():
            print(f"Netlist not found: {netlist}", file=sys.stderr)
            return 2
        pkg.netlist_csv = netlist
    else:
        netlist = cfg_path.parent / "netlist.csv"
        pkg.netlist_csv = netlist if netlist.exists() else None
    pkg.board = Path(args.board) if args.board else None
    pkg.config_dir = cfg_path.resolve().parent if cfg_path.exists() else None
    rep = Report()
    for check in CHECKS:
        try:
            check(pkg, cfg, rep)
        except Exception as exc:  # a broken check must not hide the others
            rep.bad(check.__name__, f"checker crashed: {exc!r}")

    color = not args.no_color and sys.stdout.isatty() and os.environ.get("TERM") != "dumb"
    name = cfg.get("board", {}).get("name", root.name)
    print(f"\n{name} — {root}\n")
    print(rep.render(color=color))
    passed = sum(1 for r in rep.results if r.status == PASS)
    skipped = sum(1 for r in rep.results if r.status == SKIP)
    parts = [f"{passed} passed"]
    if skipped:
        parts.append(f"{skipped} not checked")
    parts.append(f"{rep.failed} failed")
    print("\n" + ", ".join(parts) + "\n")
    if skipped and not rep.failed:
        print("Some checks did not run. A rule you never configured is not a\n"
              "rule that passed — see the SKIP lines above.\n")
    return 1 if rep.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
