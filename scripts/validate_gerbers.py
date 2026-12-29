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
import ast
import bisect
import csv
import dataclasses
import difflib
import functools
import hashlib
import importlib
import io
import itertools
import json
import math
import operator
import os
import re
import sys
import tomllib
import zipfile
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path, PureWindowsPath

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
# shapes
# --------------------------------------------------------------------------

Point = tuple[float, float]
# Copper, or an opening in the mask or the stencil: some points, and a radius to
# grow them by. One point is a disc, two are a track, more are a polygon.
Shape = tuple[list[Point], float]


def _turned(pts: list[Point], degrees: float) -> list[Point]:
    if not degrees:
        return pts
    ca, sa = math.cos(math.radians(degrees)), math.sin(math.radians(degrees))
    return [(x * ca - y * sa, x * sa + y * ca) for x, y in pts]


def _box(x: float, y: float, w: float, h: float) -> list[Point]:
    return [(x - w / 2, y - h / 2), (x + w / 2, y - h / 2),
            (x + w / 2, y + h / 2), (x - w / 2, y + h / 2)]


def _ngon(x: float, y: float, diameter: float, corners: int) -> list[Point]:
    return [(x + diameter / 2 * math.cos(2 * math.pi * k / corners),
             y + diameter / 2 * math.sin(2 * math.pi * k / corners)) for k in range(corners)]


def plain_shape(kind: str, p: list[float]) -> list[Shape]:
    """A standard aperture (circle, rectangle, obround, polygon) about its centre."""
    if kind == "C" and p:
        return [([(0.0, 0.0)], p[0] / 2)]
    if kind == "R" and len(p) >= 2:
        return [(_box(0, 0, p[0], p[1]), 0.0)]
    if kind == "O" and len(p) >= 2:
        r = min(p[0], p[1]) / 2
        return [([(r - p[0] / 2, r - p[1] / 2), (p[0] / 2 - r, p[1] / 2 - r)], r)]
    if kind == "P" and len(p) >= 2 and p[1] >= 3:
        return [(_turned(_ngon(0, 0, p[0], int(p[1])), p[2] if len(p) > 2 else 0.0), 0.0)]
    raise ValueError(f"aperture {kind} with {len(p)} parameter(s)")


def _macro_value(text: str, var: dict[int, float]) -> float:
    """A number in an aperture macro: 0.5, $1, or a sum such as 1.08239X$1."""
    try:
        return float(text)
    except ValueError:
        pass
    ops = {ast.Add: operator.add, ast.Sub: operator.sub,
           ast.Mult: operator.mul, ast.Div: operator.truediv}

    def of(node) -> float:
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            v = of(node.operand)
            return -v if isinstance(node.op, ast.USub) else v
        if isinstance(node, ast.BinOp) and type(node.op) in ops:
            return ops[type(node.op)](of(node.left), of(node.right))
        raise ValueError(text)

    plain = re.sub(r"\$(\d+)", lambda m: f"({var.get(int(m.group(1)), 0.0)!r})", text)
    try:
        return of(ast.parse(plain.strip().replace("X", "*").replace("x", "*"), mode="eval").body)
    except (SyntaxError, ZeroDivisionError) as exc:
        raise ValueError(text) from exc


def macro_shapes(body: list[str], args: list[float]) -> list[Shape]:
    """What an aperture macro draws with these arguments, about its origin.

    KiCad flashes every pad through one that is not a plain circle, box or
    oval: a rounded one, one on a part turned by 45 degrees, a pad of any
    outline. The points of the last kind stand in the macro itself. A part of
    a macro that erases is left out, so the shape is never less than the copper.
    Raises ValueError on what it cannot read.
    """
    var = {i + 1: a for i, a in enumerate(args)}
    lines = [ln for ln in body if ln and not re.match(r"0(?![\d.,])", ln)]     # 0 is a comment
    # KiCad's rounded rectangle is thirteen primitives; as four corners and a
    # radius it is one, and exact.
    if len(args) >= 9 and any(ln.replace(" ", "") == "1,1,$1+$1,$2,$3" for ln in lines):
        corners = [(args[i], args[i + 1]) for i in (1, 3, 5, 7)]
        return [(_turned(corners, args[9] if len(args) > 9 else 0.0), args[0])]
    out: list[Shape] = []
    for ln in lines:
        m = re.fullmatch(r"\$(\d+)\s*=\s*(.+)", ln)
        if m:
            var[int(m.group(1))] = _macro_value(m.group(2), var)
            continue
        f = [_macro_value(x, var) for x in ln.split(",")]
        code, p = int(f[0]), f[1:]
        need = {1: 4, 4: 6, 5: 6, 20: 7, 2: 7, 21: 6, 22: 6, 7: 6}.get(code)
        if need is None or len(p) < need:
            raise ValueError(f"macro primitive {ln[:30]!r}")
        if code == 7:       # a thermal: a ring in four pieces
            x, y, outer, inner, gap, turn = p[:6]
            for q in range(4):
                ring = []
                for d, way in ((outer, 1), (inner, -1)):
                    a = math.asin(min(1.0, gap / d)) if d > 0 else 0.0
                    arc = [a + (math.pi / 2 - 2 * a) * k / 8 + q * math.pi / 2 for k in range(9)]
                    ring += [(x + d / 2 * math.cos(t), y + d / 2 * math.sin(t)) for t in arc[::way]]
                out.append((_turned(ring, turn), 0.0))
            continue
        if not p[0]:        # exposure off: it erases
            continue
        if code == 1:
            out.append((_turned([(p[2], p[3])], p[4] if len(p) > 4 else 0.0), p[1] / 2))
        elif code == 4:
            n = int(p[1])
            if len(p) < 2 * n + 4:
                raise ValueError(f"macro outline of {n} corners with {len(p)} numbers")
            pts = [(p[2 + 2 * k], p[3 + 2 * k]) for k in range(n)]
            out.append((_turned(pts, p[2 * n + 4] if len(p) > 2 * n + 4 else 0.0), 0.0))
        elif code == 5:
            out.append((_turned(_ngon(p[2], p[3], p[4], max(3, int(p[1]))), p[5]), 0.0))
        elif code in (2, 20):
            w, x1, y1, x2, y2, turn = p[1:7]
            run = math.hypot(x2 - x1, y2 - y1)
            if run > 0:
                nx, ny = (y1 - y2) / run * w / 2, (x2 - x1) / run * w / 2
                out.append((_turned([(x1 + nx, y1 + ny), (x1 - nx, y1 - ny),
                                     (x2 - nx, y2 - ny), (x2 + nx, y2 + ny)], turn), 0.0))
        else:
            x, y = (p[3], p[4]) if code == 21 else (p[3] + p[1] / 2, p[4] + p[2] / 2)
            out.append((_turned(_box(x, y, p[1], p[2]), p[5]), 0.0))
    if not out:
        raise ValueError("a macro that draws nothing")
    return out


# --------------------------------------------------------------------------
# gerber parsing
# --------------------------------------------------------------------------


@dataclass
class Aperture:
    code: int
    shape: str
    params: list[float] = field(default_factory=list)       # mm, for C, R, O and P
    function: str | None = None
    shapes: list[Shape] = field(default_factory=list)       # mm, about the flash point

    @property
    def width(self) -> float | None:
        """Effective stroke width when this aperture is used for a draw."""
        if self.shape in ("C", "O") and self.params:
            return self.params[0]
        if self.shape == "R" and len(self.params) >= 2:
            return min(self.params[0], self.params[1])
        return None

    @functools.cached_property
    def reach(self) -> tuple[float, float]:
        """How far it goes from the flash point, sideways and up or down."""
        return (max((abs(x) + r for pts, r in self.shapes for x, _y in pts), default=0.0),
                max((abs(y) + r for pts, r in self.shapes for _x, y in pts), default=0.0))

    @functools.cached_property
    def spots(self) -> list[Point]:
        """An even spread of points on it, about the flash point: what share of a
        pad something covers is counted by them."""
        w, h = self.reach
        for n in (max(9, min(25, math.ceil(2 * max(w, h) / 0.15))), 50, 150):
            some = [p for p in _spread((-w, -h, w, h), n)
                    if any(point_to_shape_dist(*p, s) <= 0.0 for s in self.shapes)]
            if len(some) >= 9:          # else it is a thin frame, or a thin cross
                break
        return some or [p for pts, _r in self.shapes for p in pts] or [(0.0, 0.0)]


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
    component: str | None = None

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

    @property
    def shapes(self) -> list[Shape]:
        return [([(self.x + px, self.y + py) for px, py in pts], r)
                for pts, r in self.aperture.shapes]


class Region(list):
    """A filled outline (G36/G37), as its points, and whose copper it is."""

    net: str | None = None
    component: str | None = None
    pin: str | None = None

    @functools.cached_property
    def edges(self) -> Edges:
        return Edges(_ring(list(self)))


@dataclass
class GerberLayer:
    name: str
    path: Path
    draws: list[Draw] = field(default_factory=list)
    flashes: list[Flash] = field(default_factory=list)
    region_points: list[Point] = field(default_factory=list)
    # G36/G37 regions as closed contours (a pour, a custom pad). The flat
    # region_points list above cannot say whether a rectangle is COVERED by
    # copper, only whether a corner of the copper happens to fall inside it.
    regions: list[Region] = field(default_factory=list)
    attributes: dict[str, str] = field(default_factory=dict)    # X2 file attributes
    erases: int = 0             # objects of clear polarity: they take away, and are not kept
    problems: list[str] = field(default_factory=list)           # what could not be read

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

    def all_points(self) -> list[Point]:
        pts: list[Point] = []
        for d in self.draws:
            pts += [(d.x1, d.y1), (d.x2, d.y2)]
        for f in self.flashes:
            pts.append((f.x, f.y))
        pts += self.region_points
        return pts


_WORD = re.compile(r"([A-Z])([+-]?\d+)")
_POINT = re.compile(r"X([+-]?\d+)Y([+-]?\d+)D0?([123])")    # nearly every word of a large file
_NOTE = re.compile(r"\s*G0?4(?!\d)(.*)", re.S)
_ESCAPED = re.compile(r"\\u([0-9A-Fa-f]{4})")
ARC_ERROR_MM = 0.002        # a chord may leave its arc by this much


def _commands(text: str):
    """(is it a %...% block, its text) for everything in a gerber, in order."""
    i, n = 0, len(text)
    while i < n:
        if text[i].isspace() or text[i] == "*":
            i += 1
            continue
        block = text[i] == "%"
        end = text.find("%" if block else "*", i + 1)
        end = n if end < 0 else end
        yield block, text[i + 1 if block else i:end]
        i = end + 1


def arc_points(x0: float, y0: float, x1: float, y1: float, cx: float, cy: float,
               clockwise: bool) -> list[Point]:
    """The arc from one point to the other round a centre, ends included. The
    same point twice is a full circle."""
    rad = math.hypot(x0 - cx, y0 - cy)
    if rad <= 1e-9:
        return [(x0, y0), (x1, y1)]
    a0 = math.atan2(y0 - cy, x0 - cx)
    a1 = math.atan2(y1 - cy, x1 - cx)
    sweep = (a0 - a1 if clockwise else a1 - a0) % (2 * math.pi)
    if sweep < 1e-9 and math.hypot(x1 - x0, y1 - y0) < 1e-6:
        sweep = 2 * math.pi
    step = 2 * math.acos(1 - ARC_ERROR_MM / rad) if rad > ARC_ERROR_MM else math.pi / 4
    n = max(4, min(720, math.ceil(sweep / step)))
    way = -sweep if clockwise else sweep
    return [(x0, y0), *((cx + rad * math.cos(a0 + way * k / n), cy + rad * math.sin(a0 + way * k / n))
                        for k in range(1, n)), (x1, y1)]


class _GerberReader:
    """The state an RS-274X file is read with. See parse_gerber."""

    def __init__(self, layer: GerberLayer) -> None:
        self.layer = layer
        self.unit = 1.0                         # mm per file unit
        self.digits = {"X": (4, 6), "Y": (4, 6)}
        self.right_filled = False               # trailing zeros are left out, not leading ones
        self.relative = False
        self.macros: dict[str, list[str]] = {}
        self.apertures: dict[int, Aperture] = {}
        self.aperture: Aperture | None = None
        self.net = self.component = self.pin = self.function = None
        self.dark = True
        self.arc = 1                            # G01 straight, G02 clockwise, G03 the other way
        self.one_quadrant = False
        self.contour: list[Point] | None = None     # None outside G36/G37
        self.x = self.y = 0.0
        self.placed = False
        self.op: int | None = None
        self.repeat: tuple | None = None
        self.done = False

    def problem(self, text: str) -> None:
        if text not in self.layer.problems:
            self.layer.problems.append(text)

    # ---- %...% ----

    def block(self, text: str) -> None:
        if text.lstrip().startswith("AM"):
            name, *body = [" ".join(x.split()) for x in text.split("*")]
            self.macros[name[2:].strip()] = body
            return
        for cmd in text.split("*"):
            cmd = "".join(cmd.splitlines()).strip()
            if cmd:
                self.command(cmd[:2], cmd[2:])

    def command(self, code: str, rest: str) -> None:
        if code == "FS":
            m = re.match(r"([LTD]?)([AI]?)(?:N\d+)?(?:G\d+)?X(\d)(\d)Y(\d)(\d)", rest)
            if not m:
                self.problem(f"%FS{rest}%")
                return
            self.right_filled = m.group(1) == "T"
            self.relative = m.group(2) == "I"
            self.digits = {"X": (int(m.group(3)), int(m.group(4))),
                           "Y": (int(m.group(5)), int(m.group(6)))}
        elif code == "MO":
            self.unit = 25.4 if rest.startswith("IN") else 1.0
        elif code == "AD":
            self.define(rest)
        elif code == "LP":
            self.dark = not rest.startswith("C")
        elif code in ("TF", "TA", "TO", "TD"):
            self.attribute(code, rest)
        elif code == "SR":
            self.step_and_repeat(rest)
        elif code in ("IN", "LN", "IC"):        # names, and "this is ASCII"
            pass
        elif code in ("IP", "LM", "LR", "LS", "OF", "MI", "SF", "AS", "IR"):
            # Whole-image and per-aperture transforms. Written out by habit, and
            # nearly always as "none".
            numbers = [float(v) for v in re.findall(r"[+-]?\d*\.?\d+", rest)]
            idle = {"IP": rest.startswith("POS"), "LM": rest == "N", "AS": rest == "AXBY",
                    "SF": all(v == 1 for v in numbers), "LS": all(v == 1 for v in numbers)}
            if not idle.get(code, not any(numbers)):
                self.problem(f"%{code}{rest}%")
        else:
            self.problem(f"%{(code + rest)[:24]}%")

    def attribute(self, code: str, rest: str) -> None:
        name, _, value = rest.partition(",")
        name = name.strip()
        said = [_ESCAPED.sub(lambda m: chr(int(m.group(1), 16)), v).strip() for v in value.split(",")]
        if code == "TF":
            self.layer.attributes[name.lstrip(".")] = value
        elif code == "TA" and name == ".AperFunction":
            self.function = value
        elif code == "TO" and name == ".N":
            self.net = said[0] or None
        elif code == "TO" and name == ".C":
            self.component = said[0] or None
        elif code == "TO" and name == ".P" and len(said) >= 2:
            # .P,U1,17,EP: part, pad number, and what the pin is called
            self.component, self.pin = said[0] or self.component, said[1] or None
        elif code == "TD":
            if name in ("", ".N"):
                self.net = None
            if name in ("", ".C"):
                self.component = None
            if name in ("", ".P"):
                self.pin = None
            if name in ("", ".AperFunction"):
                self.function = None

    def define(self, rest: str) -> None:
        m = re.match(r"D(\d+)([^,]+),?(.*)$", rest)
        if not m:
            self.problem(f"%AD{rest[:24]}%")
            return
        code, name = int(m.group(1)), m.group(2).strip()
        try:
            args = [float(v) for v in m.group(3).split("X") if v.strip()]
            shapes = (macro_shapes(self.macros[name], args) if name in self.macros
                      else plain_shape(name, args))
        except (ValueError, IndexError, OverflowError) as exc:
            self.problem(f"aperture D{code}: {exc}")
            args, shapes = [], []
        u = self.unit
        self.apertures[code] = Aperture(
            code, name, [a * u for a in args], self.function,
            [([(x * u, y * u) for x, y in pts], r * u) for pts, r in shapes])

    def step_and_repeat(self, rest: str) -> None:
        """%SRX3Y2I10.0J20.0% draws what follows six times; %SR% ends it."""
        ly = self.layer
        kept = (ly.draws, ly.flashes, ly.regions, ly.region_points)
        if self.repeat:
            nx, ny, dx, dy, start = self.repeat
            drawn = [objs[s:] for objs, s in zip(kept, start)]
            for i, j in ((i, j) for i in range(nx) for j in range(ny) if i or j):
                ox, oy = i * dx, j * dy
                ly.draws += [dataclasses.replace(d, x1=d.x1 + ox, x2=d.x2 + ox, y1=d.y1 + oy,
                                                 y2=d.y2 + oy) for d in drawn[0]]
                ly.flashes += [dataclasses.replace(f, x=f.x + ox, y=f.y + oy) for f in drawn[1]]
                for reg in drawn[2]:
                    twin = Region((x + ox, y + oy) for x, y in reg)
                    twin.net, twin.component, twin.pin = reg.net, reg.component, reg.pin
                    ly.regions.append(twin)
                ly.region_points += [(x + ox, y + oy) for x, y in drawn[3]]
        got = {k: float(v) for k, v in re.findall(r"([XYIJ])(\d*\.?\d+)", rest)}
        nx, ny = int(got.get("X", 1)), int(got.get("Y", 1))
        self.repeat = (nx, ny, got.get("I", 0.0) * self.unit, got.get("J", 0.0) * self.unit,
                       [len(objs) for objs in kept]) if nx * ny > 1 else None

    # ---- words ----

    def word(self, text: str) -> None:
        point = _POINT.fullmatch(text)
        if point:
            self.go(int(point[3]), {"X": self.length(point[1], "X"), "Y": self.length(point[2], "Y")})
            return
        text = "".join(text.split())
        codes = _WORD.findall(text)
        if sum(len(a) + len(b) for a, b in codes) != len(text):
            self.problem(f"{text[:24]}*")
            return
        at: dict[str, float] = {}
        op = None
        for letter, raw in codes:
            n = int(raw)
            if letter in "XYIJ":
                at[letter] = self.length(raw, "X" if letter in "XI" else "Y")
            elif letter == "D" and n < 10:
                op = n
            elif letter == "D":
                self.aperture = self.apertures.get(n)
                if self.aperture is None:
                    self.problem(f"aperture D{n} is used and never defined")
            elif letter == "G":
                self.mode(n)
            elif letter == "M" and n in (0, 1, 2, 30):
                self.done = True
            elif letter != "N":                 # N is a line number
                self.problem(f"{text[:24]}*")
        if op is None:
            if not at:
                return
            op = self.op or 2       # a point with no D code does what the last one did
        elif op not in (1, 2, 3):
            self.problem(f"D{op}")
            return
        self.go(op, at)

    def go(self, op: int, at: dict[str, float]) -> None:
        """Draw, move or flash (D01, D02, D03) to a point."""
        self.op = op
        base = (self.x, self.y) if self.relative else (0.0, 0.0)
        x = base[0] + at["X"] if "X" in at else self.x
        y = base[1] + at["Y"] if "Y" in at else self.y
        if op == 1:
            self.draw(x, y, at)
        elif op == 2 and self.contour is not None:
            self.close()                        # D02 inside a region starts a new contour
        elif op == 3:
            self.flash(x, y)
        self.x, self.y, self.placed = x, y, True

    def length(self, raw: str, axis: str) -> float:
        whole, decimals = self.digits[axis]
        if self.right_filled:
            raw = raw.ljust(whole + decimals + (raw[0] in "+-"), "0")
        return int(raw) / 10 ** decimals * self.unit

    def mode(self, n: int) -> None:
        if n in (0, 1, 2, 3):
            self.arc = n or 1
        elif n == 36:
            self.contour = []
        elif n == 37:
            self.close()
            self.contour = None
        elif n in (70, 71):
            self.unit = 25.4 if n == 70 else 1.0
        elif n in (74, 75):
            self.one_quadrant = n == 74
        elif n in (90, 91):
            self.relative = n == 91
        elif n not in (54, 55):                 # "select" and "flash", said again by the D code
            self.problem(f"G{n:02d}")

    def close(self) -> None:
        pts, self.contour = self.contour or [], []
        if len(pts) < 3:
            return
        if not self.dark:
            self.layer.erases += 1
            return
        reg = Region(pts)
        reg.net, reg.component, reg.pin = self.net, self.component, self.pin
        self.layer.regions.append(reg)
        self.layer.region_points += pts

    def draw(self, x: float, y: float, at: dict[str, float]) -> None:
        pts = [(self.x, self.y), (x, y)]
        if self.arc in (2, 3) and ("I" in at or "J" in at):
            i, j = at.get("I", 0.0), at.get("J", 0.0)
            centres = [(self.x + i, self.y + j)]
            if self.one_quadrant:
                # The offsets carry no sign: of the four centres, the one that is as
                # far from both ends, with at most a quarter turn between them.
                centres = [(self.x + si * abs(i), self.y + sj * abs(j))
                           for si in (1, -1) for sj in (1, -1)]
                centres.sort(key=lambda c: (
                    _quarter_turn(self.x, self.y, x, y, *c, self.arc == 2),
                    abs(math.hypot(self.x - c[0], self.y - c[1]) - math.hypot(x - c[0], y - c[1]))))
            pts = arc_points(self.x, self.y, x, y, *centres[0], self.arc == 2)
        if self.contour is not None:
            if not self.contour and self.placed:
                self.contour.append(pts[0])
            self.contour += pts[1:]
        elif not self.dark:
            self.layer.erases += 1
        elif self.placed:
            if self.aperture is None:
                self.problem("a track with no aperture selected")
            width = self.aperture.width if self.aperture else None
            self.layer.draws += [Draw(*a, *b, width, self.net, False, self.component)
                                 for a, b in zip(pts, pts[1:])]

    def flash(self, x: float, y: float) -> None:
        if self.aperture is None:
            self.problem("a flash with no aperture selected")
        elif not self.dark:
            self.layer.erases += 1
        else:
            self.layer.flashes.append(Flash(x, y, self.aperture, self.net, self.component, self.pin))


def _quarter_turn(x0: float, y0: float, x1: float, y1: float, cx: float, cy: float,
                  clockwise: bool) -> bool:
    """False when the arc is at most a quarter turn (and so sorts first)."""
    a0, a1 = math.atan2(y0 - cy, x0 - cx), math.atan2(y1 - cy, x1 - cx)
    return (a0 - a1 if clockwise else a1 - a0) % (2 * math.pi) > math.pi / 2 + 1e-3


def parse_gerber(path: Path) -> GerberLayer:
    """An RS-274X file as the tracks, flashes and filled outlines it draws, each
    with its X2 net, part and pin.

    What this cannot read is named in `problems`, and the package then fails: a
    pad that was skipped is clear of every keepout.
    """
    layer = GerberLayer(name=path.name, path=path)
    reader = _GerberReader(layer)
    for block, text in _commands(path.read_text(encoding="utf-8", errors="replace")):
        if reader.done:
            break
        if block:
            reader.block(text)
            continue
        note = _NOTE.match(text)
        if not note:
            reader.word(text)
        elif "#@!" in note.group(1):
            # The attributes as comments, for readers that stop at X2 commands.
            reader.block(note.group(1).split("#@!", 1)[1].strip().strip("%"))
    if reader.contour:
        reader.close()
    if reader.repeat:
        reader.step_and_repeat("")
    return layer


# --------------------------------------------------------------------------
# excellon drill parsing
# --------------------------------------------------------------------------


@dataclass
class Hole:
    """A drilled hole, or a slot from (x, y) to (x2, y2)."""

    x: float
    y: float
    diameter: float
    plated: bool
    function: str | None = None
    x2: float | None = None
    y2: float | None = None
    # The copper layers it goes through, counted from the top: (1, 4). None when
    # the file does not say, and then it is all of them.
    span: tuple[int, int] | None = None
    told: bool = True           # False: nothing says whether it is plated, and it is taken to be

    @property
    def ends(self) -> tuple[Point, Point]:
        return (self.x, self.y), (self.x if self.x2 is None else self.x2,
                                  self.y if self.y2 is None else self.y2)

    @property
    def middle(self) -> Point:
        (x1, y1), (x2, y2) = self.ends
        return (x1 + x2) / 2, (y1 + y2) / 2


def _drill_function(said: str) -> tuple[bool | None, tuple[int, int] | None]:
    """(plated, layers) from `Plated,1,4,PTH` or `NonPlated,1,4,NPTH`."""
    f = [x.strip() for x in said.split(",")]
    plated = {"Plated": True, "NonPlated": False}.get(f[0])
    span = (int(f[1]), int(f[2])) if len(f) >= 3 and f[1].isdigit() and f[2].isdigit() else None
    return plated, span


def parse_drill(path: Path, problems: list[str] | None = None) -> list[Hole]:
    """The holes and slots of an Excellon file, in mm.

    `problems` collects what could not be read. The format says little about
    itself, and a header read wrongly puts every hole in another place.
    """
    text = path.read_text(encoding="utf-8", errors="replace")
    said = problems if problems is not None else []
    holes: list[Hole] = []

    # --- how numbers are written ---
    unit = 1.0 if re.search(r"^\s*(METRIC|M71)\b", text, re.M) else 25.4
    m = (re.search(r"FORMAT\s*=\s*\{?\s*(\d+)\s*[:.]\s*(\d+)", text)
         or re.search(r"^\s*(?:METRIC|INCH)[^;\n]*,(0+)\.(0+)", text, re.M))
    if m:
        whole, decimals = (int(g) if g.strip("0") else len(g) for g in m.groups())
    else:
        whole, decimals = (3, 3) if unit == 1.0 else (2, 4)
    # LZ: the leading zeros are there and the trailing ones left out.
    right_filled = bool(re.search(r"^\s*(?:METRIC|INCH)[^;\n]*,LZ|suppress trailing zeros", text,
                                  re.M))
    literal = re.search(r"^\s*(?:G0\d)?[XY][+-]?\d*\.\d", text, re.M) is not None

    def length(raw: str) -> float:
        if "." in raw or literal:
            return float(raw) * unit
        digits = raw.lstrip("+-")
        if right_filled:
            digits = digits.ljust(whole + decimals, "0")
        return (-1 if raw.startswith("-") else 1) * int(digits) / 10 ** decimals * unit

    # --- what the whole file is ---
    plated, span = None, None
    m = re.search(r"TF\.FileFunction,([^*\n]+)", text)
    if m:
        plated, span = _drill_function(m.group(1))
    told = plated is not None or "PTH" in path.name.upper()
    if plated is None:
        plated = "NPTH" not in path.name.upper()

    tools: dict[int, tuple[float, bool, str | None, bool]] = {}
    tool: tuple[float, bool, str | None, bool] | None = None
    function: str | None = None         # the X2 function of the tools that follow
    of_type: bool | None = None         # ;TYPE=PLATED / NON_PLATED, for the tools that follow
    in_body = not re.search(r"^\s*(%|M95)\s*$", text, re.M)
    x = y = 0.0
    relative = False
    routing = down = False

    def add(x1: float, y1: float, x2: float | None = None, y2: float | None = None) -> None:
        if tool is None or tool[0] <= 0:
            said.append("a hole with no tool size")
            return
        holes.append(Hole(x1, y1, *tool[:3], x2, y2, span, tool[3]))

    for line in text.splitlines():
        line = line.strip().rstrip("*")
        if line in ("%", "M95"):
            in_body = True
            continue
        if line.startswith(";"):
            m = re.match(r";\s*#@!\s*T([AD])(?:\.AperFunction,(.+))?", line)
            if m:
                function = m.group(2).strip() if m.group(1) == "A" and m.group(2) else None
            m = re.match(r";\s*TYPE\s*=\s*(NON_)?PLATED", line, re.I)
            if m:
                of_type = not m.group(1)
            continue
        m = re.match(r"T(\d+)(.*)$", line)
        if m:
            num, size = int(m.group(1)), re.search(r"C(\d*\.?\d+)", m.group(2))
            if size:
                by_tool = _drill_function(function)[0] if function else None
                this = next((p for p in (by_tool, of_type) if p is not None), None)
                tools[num] = (float(size.group(1)) * unit, plated if this is None else this,
                              function, told or this is not None)
            if in_body or not size:
                tool = tools.get(num)
            continue
        if not in_body or not line:
            continue
        m = re.fullmatch(r"(G0[01])?(?:X([+-]?[\d.]+))?(?:Y([+-]?[\d.]+))?"
                         r"(?:G85(?:X([+-]?[\d.]+))?(?:Y([+-]?[\d.]+))?)?", line)
        if m and any(m.groups()):
            go, *raw = m.groups()
            nx, ny, sx, sy = (length(v) if v else None for v in raw)
            x0, y0 = x, y
            x = x0 if nx is None else nx + (x0 if relative else 0.0)
            y = y0 if ny is None else ny + (y0 if relative else 0.0)
            if sx is not None or sy is not None:
                add(x, y, x if sx is None else sx, y if sy is None else sy)
            elif go == "G00":
                routing, down = True, False
            elif routing and down:
                add(x0, y0, x, y)
            elif not routing and go is None:
                add(x, y)
            continue
        m = re.fullmatch(r"R(\d+)(?:X([+-]?[\d.]+))?(?:Y([+-]?[\d.]+))?", line)
        if m:
            for _ in range(int(m.group(1))):
                x += length(m.group(2)) if m.group(2) else 0.0
                y += length(m.group(3)) if m.group(3) else 0.0
                add(x, y)
        elif line in ("M15", "M16", "M17"):
            down = line == "M15"
        elif line in ("G05", "G81"):
            routing = down = False
        elif line in ("G90", "G91"):
            relative = line == "G91"
        elif line in ("M71", "M72", "G71", "G70", "M30", "M00", "M48", "G40") \
                or re.match(r"(FMAT|METRIC|INCH|VER|DETECT|ATC|ICI,OFF|G93X0+Y0+$|M47|F\d|S\d)", line):
            pass
        elif not said or len(said) < 6:
            said.append(line[:30])
    if not holes and not tools and not re.search(r"^M48\b", text, re.M):
        said.append("nothing in it is a drill command")
    return holes


# --------------------------------------------------------------------------
# fab package discovery
# --------------------------------------------------------------------------

LAYER_ALIASES = {
    "f_cu": "F_Cu",
    "b_cu": "B_Cu",
    "f_mask": "F_Mask",
    "b_mask": "B_Mask",
    "f_paste": "F_Paste",
    "b_paste": "B_Paste",
    "f_silkscreen": "F_Silkscreen",
    "b_silkscreen": "B_Silkscreen",
    "f_silks": "F_Silkscreen",
    "b_silks": "B_Silkscreen",
    "edge_cuts": "Edge_Cuts",
    # Eagle's and Fusion's
    "copper_top": "F_Cu", "copper_bottom": "B_Cu", "soldermask_top": "F_Mask",
    "soldermask_bottom": "B_Mask", "solderpaste_top": "F_Paste", "solderpaste_bottom": "B_Paste",
    "silkscreen_top": "F_Silkscreen", "silkscreen_bottom": "B_Silkscreen", "profile": "Edge_Cuts",
}


# The per-layer ("Protel") extensions, for a file whose name says nothing.
LAYER_SUFFIXES = {
    ".gtl": "F_Cu", ".gbl": "B_Cu", ".gts": "F_Mask", ".gbs": "B_Mask", ".gtp": "F_Paste",
    ".gbp": "B_Paste", ".gto": "F_Silkscreen", ".gbo": "B_Silkscreen", ".gko": "Edge_Cuts",
}
# A mechanical layer: the outline of a package that has no other.
SPARE_OUTLINE = ".gm1"
# An inner plane of Protel and Altium. It is drawn as what is not copper.
PLANE_SUFFIX = re.compile(r"\.gp\d+$")
# Anything that may be a gerber: .gbr, .ger, .gtl, .g1 ... .g30, .gm1, .pho, .art.
# KiCad's 3D model of a board, .glb, is none.
GERBER_SUFFIX = re.compile(r"\.(?!gif|gz$|gvp|gpi|glb|gltf)(g[a-z0-9]{1,3}|pho|art)$")
DRILL_SUFFIXES = (".drl", ".xln", ".exc", ".drd", ".ncd")
# Names a drill file has as well: Altium's is .TXT.
MAYBE_DRILL = (".txt", ".tap", ".nc", ".cnc", ".drill", "")
HEAD_BYTES = 4096


def file_kind(name: str, head: bytes) -> str | None:
    """What a file of a package is to the fab, by its name and how it starts:
    "gerber", "drill", "netlist" or "job". None: nothing the fab reads.

    The folder and the zip are read with the same eyes. With a list of
    extensions for each, a drill file called .TXT was in the zip and missed
    there, and a stray one in it was not seen.
    """
    path = PureWindowsPath(name)            # takes / and \ for what they are
    suffix = path.suffix.lower()
    if path.name.startswith("._") or "__MACOSX" in path.parts:      # a Mac's notes about a file
        return None
    if suffix in (".d356", ".ipc", ".356"):
        return "netlist"
    if suffix == ".gbrjob":
        return "job"
    text = head[:HEAD_BYTES].decode("ascii", errors="replace")
    if suffix in DRILL_SUFFIXES and "%FS" not in text:
        return "drill"
    if suffix in MAYBE_DRILL and re.search(r"^M48\s*$", text, re.M):
        return "drill"
    return "gerber" if suffix in DRILL_SUFFIXES or GERBER_SUFFIX.fullmatch(suffix) else None


def canonical_layer(filename: str) -> str | None:
    stem = Path(filename).stem.lower()
    for key, val in LAYER_ALIASES.items():
        if stem.endswith(key):
            return val
    m = re.search(r"(in\d+_cu)$", stem)
    if m:
        return m.group(1).replace("in", "In").replace("_cu", "_Cu")
    m = re.search(r"copper_(top|inner|bottom)_l(\d+)$", stem)      # Eagle's, over two layers
    if m:
        return {"top": "F_Cu", "bottom": "B_Cu"}.get(m.group(1), f"In{int(m.group(2)) - 1}_Cu")
    return None


def layer_from_function(function: str | None) -> str | None:
    """The layer a gerber says it is: `Copper,L2,Inr`, `Soldermask,Top`."""
    f = [x.strip() for x in (function or "").split(",")]
    side = next(({"Top": "F", "Bot": "B"}[x] for x in f if x in ("Top", "Bot")), None)
    if f[0] == "Copper":
        n = re.fullmatch(r"L(\d+)", f[1]) if len(f) > 1 else None
        return f"{side}_Cu" if side else f"In{int(n.group(1)) - 1}_Cu" if n else None
    if f[0] == "Profile":
        return "Edge_Cuts"
    kind = {"Soldermask": "Mask", "Legend": "Silkscreen", "Paste": "Paste"}.get(f[0])
    return f"{side}_{kind}" if side and kind else None


def layer_of(path: Path, function: str | None = None) -> str | None:
    """Name first, then what the file says it is, then its extension."""
    suffix = path.suffix.lower()
    inner = re.fullmatch(r"\.g(\d+)", suffix)
    return (canonical_layer(path.name) or layer_from_function(function)
            or LAYER_SUFFIXES.get(suffix) or (f"In{int(inner.group(1))}_Cu" if inner else None))


@dataclass
class FabPackage:
    root: Path
    copper: dict[str, GerberLayer] = field(default_factory=dict)
    mask: dict[str, GerberLayer] = field(default_factory=dict)
    paste: dict[str, GerberLayer] = field(default_factory=dict)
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
    # "file: what" for everything in it that could not be read, or that
    # contradicts the file's own name
    problems: list[str] = field(default_factory=list)
    # every gerber, drill, job and netlist file: what a fab is sent
    files: list[Path] = field(default_factory=list)
    # copper layers that are drawn as what is not copper
    negatives: list[Path] = field(default_factory=list)

    @property
    def layers(self) -> dict[str, GerberLayer]:
        found = {**self.copper, **self.mask, **self.paste, **self.silk}
        return {**found, "Edge_Cuts": self.outline} if self.outline else found

    @functools.cached_property
    def joined(self) -> Joined:
        return Joined(self)

    @functools.cached_property
    def edge(self) -> BoardEdge | None:
        """The board's outline, when there is one and it is closed."""
        edge = BoardEdge(self.outline) if self.outline else None
        return edge if edge and edge.lines and not edge.loose else None

    @functools.cached_property
    def box(self) -> tuple[float, float, float, float] | None:
        """The board's own box: a V-cut line may go past it."""
        if not self.edge:
            return self.outline.bbox() if self.outline else None
        xs, ys = zip(*(p for line in self.edge.lines for p in line))
        return min(xs), min(ys), max(xs), max(ys)

    @property
    def stack(self) -> list[str]:
        """The copper layers from the top down."""
        def depth(name: str) -> int:
            m = re.fullmatch(r"In(\d+)_Cu", name)
            return int(m.group(1)) if m else 0 if name == "F_Cu" else 999
        return sorted(self.copper, key=depth)


def load_package(root: Path) -> FabPackage:
    pkg = FabPackage(root=root)
    spare: list[tuple[Path, GerberLayer]] = []
    for p in sorted(p for p in root.rglob("*") if p.is_file()):
        with p.open("rb") as fh:
            kind = file_kind(p.relative_to(root).as_posix(), fh.read(HEAD_BYTES))
        if kind is None:
            continue
        pkg.files.append(p)
        if kind == "netlist":
            pkg.ipc356.append(p)
        elif kind == "job":
            try:
                pkg.job = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            except ValueError:          # there is an older kind, written as a gerber
                pass
        elif kind == "drill":
            pkg.drill_files.append(p)
            said: list[str] = []
            pkg.holes += parse_drill(p, said)
            if said:
                pkg.problems.append(f"{p.name}: " + ", ".join(dict.fromkeys(said)))
        else:
            _load_gerber(pkg, p, spare)
    if pkg.outline is None and len(spare) == 1:
        pkg.outline = spare[0][1]
        pkg.problems += [f"{spare[0][0].name}: {what}" for what in pkg.outline.problems]
    else:
        pkg.unknown += [p for p, _layer in spare]
    return pkg


def _load_gerber(pkg: FabPackage, p: Path, spare: list[tuple[Path, GerberLayer]]) -> None:
    layer = parse_gerber(p)
    function = layer.attributes.get("FileFunction")
    name = layer_of(p, function)
    if name is None and (function or "").startswith(("Plated", "NonPlated")):
        # A drill file written as a gerber: the holes are its flashes.
        plated, span = _drill_function(function or "")
        pkg.drill_files.append(p)
        for f in layer.flashes:
            pkg.holes.append(Hole(f.x, f.y, 2 * min(f.aperture.reach), bool(plated),
                                  f.aperture.function, span=span))
        for d in layer.draws:
            pkg.holes.append(Hole(d.x1, d.y1, d.width or 0.0, bool(plated), None, d.x2, d.y2, span))
        pkg.problems += [f"{p.name}: {what}" for what in layer.problems]
        return
    polarity = layer.attributes.get("FilePolarity", "")
    if (name or "").endswith("_Cu") and polarity.startswith("Neg") or name is None and not polarity.startswith(
            "Pos") and PLANE_SUFFIX.fullmatch(p.suffix.lower()):
        pkg.negatives.append(p)
        pkg.problems += [f"{p.name}: {what}" for what in layer.problems]
        return
    if name is None and p.suffix.lower() == SPARE_OUTLINE:
        spare.append((p, layer))
        return
    if name is None:
        pkg.unknown.append(p)
        return
    layer.name = name
    pkg.problems += [f"{p.name}: {what}" for what in layer.problems]
    said = layer_from_function(function)
    if said and said != name:
        pkg.problems.append(f"{p.name}: says inside that it is {said}")
    prev = pkg.layers.get(name)
    if prev is not None:
        pkg.duplicates.append(f"{name}: {prev.path.name}, {p.name}")
    if name == "Edge_Cuts":
        pkg.outline = layer
    else:
        group = {"_Cu": pkg.copper, "_Mask": pkg.mask, "_Paste": pkg.paste}
        group.get(name[name.rindex("_"):], pkg.silk)[name] = layer


# --------------------------------------------------------------------------
# geometry helpers
# --------------------------------------------------------------------------

EPS = 1e-6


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


def point_to_shape_dist(px: float, py: float, shape: Shape) -> float:
    """Distance from a point to a disc, a track or a polygon (0 if inside)."""
    pts, r = shape
    if len(pts) == 1:
        d = math.hypot(px - pts[0][0], py - pts[0][1])
    elif len(pts) == 2:
        d = _pt_seg_dist(px, py, *pts[0], *pts[1])
    else:
        d = point_to_polygon_dist(px, py, pts)
    return max(0.0, d - r)


def point_to_flash_dist(px: float, py: float, f: Flash, beyond: float = math.inf) -> float:
    """Distance from (px, py) to the copper (or opening) of flash f, 0 inside it.

    Exact below `beyond`. From there on the distance to its box will do, which
    is never more than the real one, and most of a board is far away.
    """
    w, h = f.aperture.reach
    box = math.hypot(max(abs(px - f.x) - w, 0.0), max(abs(py - f.y) - h, 0.0))
    if box >= beyond or not f.aperture.shapes:
        return box
    return min(point_to_shape_dist(px - f.x, py - f.y, s) for s in f.aperture.shapes)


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
    w, h = f.aperture.reach
    if not f.aperture.shapes:
        return in_rect(f.x, f.y, r)
    if not (f.x + w > x1 and f.x - w < x2 and f.y + h > y1 and f.y - h < y2):
        return False            # bounding boxes apart: cannot touch
    # A turned pad's bounding box is bigger than its copper; measure the copper.
    for pts, rad in f.shapes:
        if len(pts) > 2 and region_hits_rect(pts, r):
            return True
        n = len(pts)
        edges = [(pts[i], pts[(i + 1) % n]) for i in range(n if n > 2 else 1)]
        if any(seg_rect_distance(a[0], a[1], b[0], b[1], r) < rad for a, b in edges):
            return True
    return False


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
# what is joined to what
# --------------------------------------------------------------------------
#
# The copper as the fab will make it, followed from pad to pad with nothing but
# the gerbers and the drill file: what overlaps on a layer is joined, and a
# plated hole joins the layers it goes through. The idea of deciding this on
# the plotted files, and holding it to the netlist, is Backplane's (MIT,
# https://github.com/BackplaneWorks/Backplane); the code is not.

JOINT_MM = 0.0005       # copper that overlaps by less than this only touches
CELL_MM = 1.0
LONG_MM = 4.0           # an edge of a pour that is longer than this is one of few


class Edges:
    """The edges of a filled outline, kept by the rows of the board they cross.
    A pour has thousands of them and is asked about thousands of times."""

    def __init__(self, edges: list[tuple[Point, Point]]) -> None:
        xs, ys = [p[0] for e in edges for p in e], [p[1] for e in edges for p in e]
        self.left, self.right = min(xs, default=0.0), max(xs, default=0.0)
        self.step = max(0.25, (max(ys) - min(ys)) / 400) if ys else 1.0
        # row -> its edges, by where they begin; those that are long lie apart,
        # so that no other begins further back than LONG_MM from where it is met.
        self.rows: dict[int, list[tuple[float, Point, Point]]] = {}
        self.long: dict[int, list[tuple[float, Point, Point]]] = {}
        for x, a, b in sorted((min(a[0], b[0]), a, b) for a, b in edges):
            rows = self.long if abs(a[0] - b[0]) > LONG_MM else self.rows
            lo, hi = (a[1], b[1]) if a[1] < b[1] else (b[1], a[1])
            for k in range(int(lo // self.step), int(hi // self.step) + 1):
                rows.setdefault(k, []).append((x, a, b))

    def _row(self, k: int, x0: float, x1: float = math.inf):
        """The edges of a row, without most of those that are not between x0 and x1."""
        row = self.rows.get(k, ())
        yield from row[bisect.bisect_left(row, (x0 - LONG_MM,)):bisect.bisect_right(row, (x1, (math.inf,)))]
        yield from self.long.get(k, ())

    def inside(self, x: float, y: float) -> bool:
        """Even-odd, as point_in_polygon."""
        if not self.left <= x <= self.right:
            return False
        odd = False
        for _x, (xa, ya), (xb, yb) in self._row(int(y // self.step), x):
            if (ya > y) != (yb > y) and x < xa + (y - ya) * (xb - xa) / (yb - ya):
                odd = not odd
        return odd

    def within(self, x0: float, y0: float, x1: float, y1: float):
        """The edges that may come into this box, some of them twice."""
        for k in range(int(y0 // self.step), int(y1 // self.step) + 1):
            for _x, a, b in self._row(k, x0, x1):
                if (a[0] >= x0 or b[0] >= x0) and (a[0] <= x1 or b[0] <= x1) \
                        and (a[1] >= y0 or b[1] >= y0) and (a[1] <= y1 or b[1] <= y1):
                    yield a, b

    def distance(self, x: float, y: float, limit: float) -> float:
        """From a point to the nearest edge, or inf when that is over `limit`."""
        near = min((_pt_seg_dist(x, y, *a, *b)
                    for a, b in self.within(x - limit, y - limit, x + limit, y + limit)),
                   default=math.inf)
        return near if near <= limit else math.inf


def _ring(pts: list[Point]) -> list[tuple[Point, Point]]:
    return list(zip(pts, pts[1:] + pts[:1]))


def _seg_dist(a: Point, b: Point, c: Point, d: Point) -> float:
    if a != b and c != d and _segs_cross(a, b, c, d):
        return 0.0
    return min(_pt_seg_dist(*a, *c, *d), _pt_seg_dist(*b, *c, *d),
               _pt_seg_dist(*c, *a, *b), _pt_seg_dist(*d, *a, *b))


class Copper:
    """One piece of copper on one layer, as it was drawn."""

    def __init__(self, shape: Shape, owner: int, net: str | None = None,
                 component: str | None = None, pin: str | None = None) -> None:
        self.pts, self.r = shape
        self.owner = owner              # the pieces of one pad share it
        self.net, self.component, self.pin = None if net == "N/C" else net, component, pin
        self.alone = net == "N/C" and bool(component and pin)       # a pad that is on no net
        xs, ys = [p[0] for p in self.pts], [p[1] for p in self.pts]
        self.box = (min(xs) - self.r, min(ys) - self.r, max(xs) + self.r, max(ys) + self.r)
        self.filled = len(self.pts) > 2
        self.drawing = component is not None and pin is None     # a part's, and no pad

    @functools.cached_property
    def edges(self) -> Edges:
        return self.pts.edges if isinstance(self.pts, Region) else Edges(_ring(self.pts))

    def cells(self) -> set[tuple[int, int]]:
        """The squares of a grid it may be in."""
        x0, y0, x1, y1 = self.box
        c = CELL_MM
        if len(self.pts) != 2 or (x1 - x0) * (y1 - y0) < 25 * c * c:
            return {(i, j) for i in range(int(x0 // c), int(x1 // c) + 1)
                    for j in range(int(y0 // c), int(y1 // c) + 1)}
        (ax, ay), (bx, by) = self.pts       # a long slanted track: only along it
        n, reach, out = math.ceil(math.dist(*self.pts) / (c / 2)), self.r + c / 2, set()
        for k in range(n + 1):
            x, y = ax + (bx - ax) * k / n, ay + (by - ay) * k / n
            out |= {(i, j) for i in range(int((x - reach) // c), int((x + reach) // c) + 1)
                    for j in range(int((y - reach) // c), int((y + reach) // c) + 1)}
        return out

    @functools.cached_property
    def just_inside(self) -> list[tuple[Point, Point]]:
        """Every edge of the outline, moved into the copper by a hair."""
        way = JOINT_MM if sum(a[0] * b[1] - b[0] * a[1] for a, b in _ring(self.pts)) > 0 else -JOINT_MM
        out = []
        for a, b in _ring(self.pts):
            run = math.dist(a, b)
            if run > 2 * JOINT_MM:
                ux, uy = (b[0] - a[0]) / run, (b[1] - a[1]) / run
                out.append(((a[0] + ux * JOINT_MM - uy * way, a[1] + uy * JOINT_MM + ux * way),
                            (b[0] - ux * JOINT_MM - uy * way, b[1] - uy * JOINT_MM + ux * way)))
        return out


def overlap(a: Copper, b: Copper) -> float:
    """How far one piece of copper reaches into the other, in mm: over JOINT_MM
    is joined, 0 is two edges that only touch, less is a gap."""
    if len(a.pts) > len(b.pts):
        a, b = b, a
    r = a.r + b.r
    if not b.filled:
        return r - _seg_dist(a.pts[0], a.pts[-1], b.pts[0], b.pts[-1])
    if a.filled and r <= JOINT_MM:
        # Two outlines with sharp edges have no radius to reach with, and an
        # edge that they share is not a joint.
        for p, q in a.just_inside:
            if b.edges.inside(*p) or any(_segs_cross(p, q, c, d) for c, d in b.edges.within(
                    min(p[0], q[0]), min(p[1], q[1]), max(p[0], q[0]), max(p[1], q[1]))):
                return 2 * JOINT_MM
        if b.just_inside and a.edges.inside(*b.just_inside[0][0]):
            return 2 * JOINT_MM
    elif b.edges.inside(*a.pts[0]) or (a.filled and a.edges.inside(*b.pts[0])):
        return max(r, 2 * JOINT_MM)
    near, reach = math.inf, r + 0.01
    for p, q in (_ring(a.pts) if a.filled else [(a.pts[0], a.pts[-1])]):
        for c, d in b.edges.within(min(p[0], q[0]) - reach, min(p[1], q[1]) - reach,
                                   max(p[0], q[0]) + reach, max(p[1], q[1]) + reach):
            near = min(near, _seg_dist(p, q, c, d))
            if near == 0.0:
                return r
    return r - near


def _near(items: list[Copper]):
    """Every two pieces that share a square of the grid, once."""
    cells: dict[tuple[int, int], list[int]] = {}
    for i, o in enumerate(items):
        met: set[int] = set()
        for c in o.cells():
            met.update(cells.setdefault(c, []))
            cells[c].append(i)
        for j in sorted(met):
            yield items[j], o


class Groups:
    """Union-find: which numbers belong together."""

    def __init__(self, n: int) -> None:
        self.parent = list(range(n))

    def of(self, i: int) -> int:
        while self.parent[i] != i:
            self.parent[i] = self.parent[self.parent[i]]
            i = self.parent[i]
        return i

    def join(self, i: int, j: int) -> None:
        self.parent[self.of(i)] = self.of(j)


class Joined:
    """All the copper of a package, and which of it is one piece.

    `joined` is by what overlaps, `touching` also by what only shares an edge: a
    net has to hold together by the first and keep apart by the second.
    """

    def __init__(self, pkg: FabPackage) -> None:
        self.stack = pkg.stack
        self.layers: dict[str, list[Copper]] = {}
        self.ties: dict[str, set[str]] = {}     # part -> its nets that its own copper joins
        self.owner: dict[int, int] = {}         # id() of a flash -> its number
        # (net, net, layer, x, y, part) where copper of two nets meets. The part,
        # where it is two of its pads
        self.clashes: list[tuple[str, str, str, float, float, str]] = []
        # (net, part, layer, x, y) where a net lies on what a part draws to join others
        self.strays: list[tuple[str, str, str, float, float]] = []
        n = 0
        for name in self.stack:
            layer, items = pkg.copper[name], []
            for d in layer.draws:
                items.append(Copper(([(d.x1, d.y1), (d.x2, d.y2)], (d.width or 0.0) / 2), n, d.net,
                                    d.component))
                n += 1
            for f in layer.flashes:
                items += [Copper(s, n, f.net, f.component, f.pin) for s in f.shapes]
                self.owner[id(f)] = n
                n += 1
            for reg in layer.regions:
                items.append(Copper((reg, 0.0), n, reg.net, reg.component, reg.pin))
                n += 1
            self.layers[name] = items
        plated = [h for h in pkg.holes if h.plated and h.diameter > 0]
        self.barrels = dict(enumerate(plated, n))
        self.barrel_net: dict[int, str] = {}
        n += len(plated)
        self.joined, self.touching = Groups(n), Groups(n)
        for depth, name in enumerate(self.stack, 1):
            through = [Copper((list(dict.fromkeys(h.ends)), h.diameter / 2), i)
                       for i, h in self.barrels.items()
                       if h.span is None or h.span[0] <= depth <= h.span[1]]
            self._follow(name, self.layers[name] + through)

    def _follow(self, layer: str, items: list[Copper]) -> None:
        """Join what meets on one layer."""
        big: list[Copper] = []
        small: list[Copper] = []
        for o in items:
            x0, y0, x1, y1 = o.box
            (big if o.filled and (x1 - x0) * (y1 - y0) > 100 * CELL_MM ** 2 else small).append(o)
        later: list[tuple[Copper, Copper, float]] = []

        def meet(a: Copper, b: Copper) -> None:
            if (a.box[0] > b.box[2] or b.box[0] > a.box[2] or a.box[1] > b.box[3]
                    or b.box[1] > a.box[3] or self.joined.of(a.owner) == self.joined.of(b.owner)):
                return
            deep = overlap(a, b)
            if deep >= -EPS:
                if a.drawing or b.drawing:
                    later.append((a, b, deep))
                else:
                    self._join(layer, a, b, deep)

        for a, b in _near(small):
            meet(a, b)
        for n, o in enumerate(big):
            for other in itertools.chain(small, big[n + 1:]):
                meet(o, other)

        # Copper that a part brings and that is not one of its pads may be there
        # to join two of its nets: a net tie, a printed antenna. Such a piece is
        # what it is, and joins nothing here.
        same = Groups(len(self.joined.parent))
        for a, b, _deep in later:
            if a.drawing and b.drawing and a.component == b.component:
                same.join(a.owner, b.owner)
        between: dict[int, set[str]] = {}
        for a, b, _deep in later:
            for me, pad in ((a, b), (b, a)):
                if me.drawing and pad.pin and pad.component == me.component and pad.net:
                    between.setdefault(same.of(me.owner), set()).add(pad.net)
        for a, b, deep in later:
            tie = next((o for o in (a, b) if o.drawing
                        and len(between.get(same.of(o.owner), ())) > 1), None)
            if tie is None:
                self._join(layer, a, b, deep)
                continue
            tied, other = between[same.of(tie.owner)], b if tie is a else a
            self.ties.setdefault(tie.component or "", set()).update(tied)
            if other.net and other.net not in tied:
                self.strays.append((other.net, tie.component or "", layer, *_middle(tie, other)))

    def _join(self, layer: str, a: Copper, b: Copper, deep: float) -> None:
        if deep > JOINT_MM:
            self.joined.join(a.owner, b.owner)
        self.touching.join(a.owner, b.owner)
        # A hole has no name of its own: it goes by the first copper it meets.
        nets = [o.net or self.barrel_net.get(o.owner) for o in (a, b)]
        for o, other in ((a, nets[1]), (b, nets[0])):
            if o.owner in self.barrels and other:
                self.barrel_net.setdefault(o.owner, other)
        if nets[0] and nets[1] and nets[0] != nets[1]:
            own = a.component if a.pin and b.pin and a.component == b.component else None
            self.clashes.append((*sorted(nets), layer, *_middle(a, b), own or ""))


def _middle(a: Copper, b: Copper) -> Point:
    """Where two pieces meet, about: the middle of the smaller one."""
    o = min((a, b), key=lambda o: (o.box[2] - o.box[0]) * (o.box[3] - o.box[1]))
    return (o.box[0] + o.box[2]) / 2, (o.box[1] + o.box[3]) / 2


class BoardEdge:
    """The outline as drawn on Edge_Cuts: is it closed, and what is inside it?"""

    CLOSED_MM = 0.02        # the gap a fab's reader (and KiCad) closes by itself

    def __init__(self, layer: GerberLayer) -> None:
        lines = [((d.x1, d.y1), (d.x2, d.y2)) for d in layer.draws if d.length > 0]
        for reg in layer.regions:
            lines += _ring(list(reg))
        # A line that is there twice is one line. Counted as two, every point of
        # the board has an even number of them beside it, and is off the board.
        lines = list({frozenset((round(x, 4), round(y, 4)) for x, y in line): line
                      for line in lines}.values())
        ends: dict[Point, int] = {}
        for x, y in (p for line in lines for p in line):
            at = (round(x, 4), round(y, 4))
            ends[at] = ends.get(at, 0) + 1
        # Two loose ends within half the pen's width are one corner as it is drawn.
        pen = min((d.width for d in layer.draws if d.width), default=0.0)
        tol = max(self.CLOSED_MM, pen / 2)
        cells: dict[tuple[int, int], list[Point]] = {}
        for p in (p for p, n in ends.items() if n % 2):
            i, j = int(p[0] // tol), int(p[1] // tol)
            near = min(((math.dist(p, q), q, (i + di, j + dj)) for di in (-1, 0, 1)
                        for dj in (-1, 0, 1) for q in cells.get((i + di, j + dj), ())), default=None)
            if near and near[0] <= tol:
                lines.append((p, near[1]))
                cells[near[2]].remove(near[1])
            else:
                cells.setdefault((i, j), []).append(p)
        self.loose = [p for cell in cells.values() for p in cell]
        self.cuts = self._straight_across(lines, tol) if self.loose else []
        lines = [line for line in lines if line not in self.cuts]
        self.lines, self.edges = lines, Edges(lines)

    def _straight_across(self, lines: list[tuple[Point, Point]], tol: float) -> list[tuple[Point, Point]]:
        """The lines that go straight across the board, from rim to rim or past
        it: a V-cut is asked for so. Their ends are no longer loose ones."""
        def key(p: Point) -> Point:
            return round(p[0], 4), round(p[1], 4)
        loose = {key(p) for p in self.loose}
        found = [line for line in lines if {key(p) for p in line} <= loose and math.dist(*line) > 10 * tol]
        out = []
        for line in found if len(found) <= 40 else ():
            (ax, ay), (bx, by) = line
            ux, uy = ((b - a) / math.dist(*line) for a, b in zip(*line))
            others = [o for o in lines if o is not line]

            def meets(x: float, y: float, dx: float, dy: float) -> bool:
                """Is there another line that way?"""
                return any(_segs_cross((x + 2 * tol * dx, y + 2 * tol * dy), (x + 1e5 * dx, y + 1e5 * dy), *o)
                           for o in others)

            def ends(x: float, y: float, way: int) -> bool:
                return min(_pt_seg_dist(x, y, *a, *b) for a, b in others) <= tol or not meets(x, y, way * ux, way * uy)
            mx, my = (ax + bx) / 2, (ay + by) / 2
            if others and meets(mx, my, -uy, ux) and meets(mx, my, uy, -ux) and ends(ax, ay, -1) and ends(bx, by, 1):
                out.append(line)
        done = {key(p) for line in out for p in line}
        self.loose = [p for p in self.loose if key(p) not in done]
        return out

    def holds(self, x: float, y: float) -> bool:
        return self.edges.inside(x, y) or self.edges.distance(x, y, 0.001) <= EPS

    @functools.cached_property
    def cutouts(self) -> list[tuple[float, float, float, float]]:
        """The boxes of what is milled out of the board."""
        spots: dict[Point, int] = {}
        ends = [[spots.setdefault((round(x, 4), round(y, 4)), len(spots)) for x, y in line]
                for line in self.lines]
        same = Groups(len(spots))
        for a, b in ends:
            same.join(a, b)
        rings: dict[int, list[tuple[Point, Point]]] = {}
        for line, (a, _b) in zip(self.lines, ends):
            rings.setdefault(same.of(a), []).append(line)
        drawn = [(ring, Edges(ring)) for ring in rings.values()]
        out = []
        for ring, edges in drawn:
            if sum(e.inside(*ring[0][0]) for _r, e in drawn if e is not edges) % 2:
                xs, ys = [p[0] for line in ring for p in line], [p[1] for line in ring for p in line]
                out.append((min(xs), min(ys), max(xs), max(ys)))
        return sorted(out)

    def cutouts_said(self) -> str:
        """"2 cut-outs: 5.0 x 3.0 mm at (33.5, 61.5), ...", or nothing."""
        n = len(self.cutouts)
        return f"{n} cut-out{'s' if n > 1 else ''}: " + ", ".join(
            f"{x1 - x0:.1f} x {y1 - y0:.1f} mm at ({(x0 + x1) / 2:.1f}, {(y0 + y1) / 2:.1f})"
            for x0, y0, x1, y1 in self.cutouts[:4]) + (" ..." if n > 4 else "") if n else ""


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
        "thermal_vias rf_budget pin_alias route fanout fab zones mask paste copper",
    "board": "name",
    "build": "layers",
    "frame": "outline_bbox tolerance_mm cutouts v_cuts",
    "layers": "planes",
    "nets": "power",
    "nets.power": "patterns min_width_mm plane_fed stub_max_mm accept",
    "nets.power.accept": "net layer min_width_mm reason",
    "silkscreen": "margin_mm accept",
    "silkscreen.accept": "name x1 y1 x2 y2 layer reason",
    "mounting_holes": "count diameter_mm tolerance_mm positions",
    "fiducials": "count bottom_positions min_collinear_deviation_mm",
    "keepouts": "name x1 y1 x2 y2 layers allow_pads allow_vias allow_tracks allow_pours",
    "thermal_vias": "name x1 y1 x2 y2 min_count count",
    "rf_budget": "net max_length_mm",
    "pin_alias": "ref pin lib_pin skip",
    "route": "forbid_via_in_pad allow_via_in_pad no_via_pads max_via_drill_mm critical "
             "critical_none",
    "fanout": "thermal_vias",
    "fanout.thermal_vias": "ref pad",
    "fab": "out_dir zip jlc",
    "fab.jlc": "bom_csv stock_max_age_days accept proven",
    "zones": "pour",
    "zones.pour": "net layer bbox polygon priority clearance_mm min_thickness_mm thermal_gap_mm "
                  "thermal_bridge_mm keep_tracks_out",
    "mask": "accept",
    "mask.accept": "ref pad reason",
    "paste": "accept",
    "paste.accept": "ref reason",
    "copper": "accept",
    "copper.accept": "nets pieces reason",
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
    # A board that is only checked here needs none of what `make build` needs.
    wrong = [w for w in (schema.check(cfg) if schema else misread(cfg))
             if not re.match(r"\[build\]: \w+ is missing", w)]
    if wrong:
        rep.bad("settings", f"{len(wrong)} in board.toml that no check applies as written: "
                            + "; ".join(wrong[:6]) + (" ..." if len(wrong) > 6 else ""))
    else:
        rep.ok("settings", "every name in board.toml is one that is read" if schema else
               "no name in board.toml is a slip of one that is read here")


def check_package_sane(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    if not pkg.copper:
        rep.bad("package/copper", f"no copper gerbers found in {pkg.root}"
                + (f". Of these {len(pkg.unknown)} files it cannot be told which layer they are: "
                   f"{', '.join(p.name for p in pkg.unknown[:6])}. A layer is known by KiCad's file "
                   f"names, by the X2 attribute .FileFunction, or by the extension (.gtl, .gbl, .g1)"
                   if pkg.unknown else ""))
        return
    want = (cfg.get("build") or {}).get("layers")
    planes = [p.name for p in pkg.negatives]
    names, count = ", ".join([*pkg.stack, *planes]), len(pkg.copper) + len(planes)
    if pkg.problems:
        # What was skipped is copper, or a hole, that no check below has seen.
        rep.bad("package/reading", "not read in full: " + "; ".join(pkg.problems[:5])
                + (f" (+{len(pkg.problems) - 5} more)" if len(pkg.problems) > 5 else ""))
    if pkg.duplicates:
        rep.bad("package/duplicates",
                "more than one file for the same layer (a stale export left "
                "in the directory?): " + "; ".join(pkg.duplicates[:4]))
    if want is None:
        rep.ok("package/copper", f"{count} layers: {names}")
        rep.skip("package/layer-count",
                 "no [build] layers in config — nothing says how many copper "
                 "layers this board should have")
    elif count != int(want):
        rep.bad("package/copper",
                f"{count} copper layers ({names}), [build] layers says {want}")
    else:
        rep.ok("package/copper", f"{count} layers: {names}")
    if planes:
        rep.skip("package/planes", f"{', '.join(planes)}: drawn as what is not copper. Counted as a "
                                   f"layer, and no check below looks at the copper of it")
    # The export's own job file says what it wrote.
    job = pkg.job if isinstance(pkg.job, dict) else {}
    try:
        said = int(job["GeneralSpecs"]["LayerNumber"])
    except (KeyError, TypeError, ValueError):
        said = None
    if said is not None and said != count:
        rep.bad("package/job", f"the .gbrjob says {said} copper layers, {count} were "
                               f"read ({names}): a layer is missing or was not recognised")
    have = {p.name for p in pkg.files}
    gone = [f["Path"] for f in job.get("FilesAttributes") or []
            if isinstance(f, dict) and f.get("Path") and Path(str(f["Path"])).name not in have]
    if gone:
        rep.bad("package/files", f"the .gbrjob lists {', '.join(gone[:6])}, and the package has no "
                                 f"such file")
    if pkg.outline is None:
        rep.bad("package/outline", "no Edge_Cuts gerber — fab has no board shape")
    else:
        edge, bb = BoardEdge(pkg.outline), pkg.box
        cuts = int((cfg.get("frame") or {}).get("v_cuts") or 0)
        if not bb or not edge.lines:
            rep.bad("package/outline", "Edge_Cuts is empty")
        elif edge.loose:
            at = ", ".join(f"({x:.2f}, {y:.2f})" for x, y in edge.loose[:4])
            rep.bad("package/outline", f"{pkg.outline.path.name} is not closed: {len(edge.loose)} "
                                       f"loose end(s), at {at}. The fab cannot tell what is board "
                                       f"and what is not")
        elif len(edge.cuts) != cuts:
            at = "; ".join(f"({p[0]:.2f}, {p[1]:.2f}) to ({q[0]:.2f}, {q[1]:.2f})" for p, q in edge.cuts[:3])
            rep.bad("package/outline", f"{len(edge.cuts)} lines go straight across the board"
                    + (f", from {at}" if at else "") + f", and [frame] v_cuts is {cuts}. A V-cut is asked "
                    f"for so: if the fab is to cut there, write v_cuts = {len(edge.cuts)}. KiCad's DRC "
                    f"calls it invalid_outline, which then goes in [[drc.accept]]")
        else:
            rep.ok("package/outline", f"closed, {bb[2]-bb[0]:.1f} x {bb[3]-bb[1]:.1f} mm"
                                      + (f", {edge.cutouts_said()}" if edge.cutouts else "")
                                      + (f", {len(edge.cuts)} V-cut(s)" if edge.cuts else ""))
    if not pkg.drill_files:
        rep.bad("package/drill", "no drill file in the package")
    else:
        slots = sum(1 for h in pkg.holes if h.x2 is not None)
        rep.ok("package/drill", f"{len(pkg.holes)} holes in {len(pkg.drill_files)} file(s)"
                                + (f", {slots} of them slots" if slots else ""))
    if pkg.unknown:
        rep.skip(
            "package/unrecognised",
            f"{len(pkg.unknown)} file(s) not matched to a layer: "
            + ", ".join(p.name for p in pkg.unknown[:4]),
        )


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _stamp(pkg: FabPackage) -> dict:
    """What export_fab.py wrote beside the gerbers about them, or {}."""
    try:
        doc = json.loads((pkg.root / "source.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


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
    if not (pkg.root / "source.json").exists():
        rep.bad("package/source", f"no source.json in {pkg.root}: cannot tell which "
                                  "board this package came from. Re-export")
        return
    want, listed = _stamp(pkg).get("sha256"), _stamp(pkg).get("files")
    if not pkg.board.exists():
        rep.bad("package/source", f"{pkg.board}: board not found")
        return
    if want != _sha256(pkg.board):
        rep.bad("package/source", f"{pkg.board.name} has changed since this package "
                                  "was exported. The gerbers are of an older board. "
                                  "Re-export, then check again")
        return
    if not isinstance(listed, dict):
        rep.ok("package/source", f"exported from {pkg.board.name} as it is now")
        rep.skip("package/files", "source.json does not list the files of the export: whether "
                                  "one was changed since cannot be told. Re-export")
        return
    have = {p.relative_to(pkg.root).as_posix() for p in pkg.files}
    wrong = [f"{n} is gone" for n in sorted(listed) if not (pkg.root / n).is_file()]
    wrong += [f"{n} was changed" for n, was in sorted(listed.items())
              if (pkg.root / n).is_file() and _sha256(pkg.root / n) != was]
    wrong += [f"{n} was not in it" for n in sorted(have - set(listed))]
    if wrong:
        rep.bad("package/source", f"{len(wrong)} file(s) are not as `make export` left them: "
                                  + "; ".join(wrong[:6]) + ". Re-export")
    else:
        rep.ok("package/source", f"exported from {pkg.board.name} as it is now, and none of its "
                                 f"{len(listed)} files changed since")


def check_zip(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    """The zip is what gets uploaded, and every other check reads the files
    beside it. After a new [fab] name there were two, one of them the last
    board's, and nothing said so."""
    fab = cfg.get("fab") if isinstance(cfg.get("fab"), dict) else {}
    of: dict[str, dict[str, list[bytes]]] = {}
    for z in sorted(pkg.root.glob("*.zip")):
        inside: dict[str, list[bytes]] = {}
        kinds = set()
        try:
            with zipfile.ZipFile(z) as zf:
                for entry in zf.infolist():
                    data = b"" if entry.is_dir() else zf.read(entry)
                    kind = file_kind(entry.filename, data)
                    if kind:
                        inside.setdefault(PureWindowsPath(entry.filename).name, []).append(data)
                        kinds.add(kind)
        except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError) as exc:
            rep.bad("package/zip", f"{z.name} cannot be opened ({exc})")
            return
        if "gerber" in kinds:
            of[z.name] = inside
    if not of:
        if pkg.board is not None and fab.get("zip", True):
            rep.bad("package/zip", f"no zip of the gerbers in {pkg.root}. Re-export")
        else:
            rep.skip("package/zip", "no zip of the gerbers here: the loose files were checked")
        return
    if len(of) > 1:
        rep.bad("package/zip", f"{len(of)} zips of gerbers, {', '.join(of)}: one of them is of "
                               f"another export. Delete the one you are not ordering")
        return
    (name, inside), = of.items()
    loose: dict[str, set[bytes]] = {}
    for p in pkg.files:
        loose.setdefault(p.name, set()).add(p.read_bytes())
    wrong = [f"{n} is in it {len(d)} times" for n, d in sorted(inside.items()) if len(d) > 1]
    wrong += [f"{n} is not in it" for n in sorted(loose.keys() - inside.keys())]
    wrong += [f"its {n} is not in the folder" for n in sorted(inside.keys() - loose.keys())]
    wrong += [f"its {n} is another version" for n in sorted(loose.keys() & inside.keys())
              if len(inside[n]) == 1 and loose[n] != set(inside[n])]
    if wrong:
        rep.bad("package/zip", f"{name} is not what was checked here: " + "; ".join(wrong[:6]))
    else:
        rep.ok("package/zip", f"{name} holds the same {len(inside)} files, byte for byte")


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
    # A shape that strayed onto Edge.Cuts is milled out of the board. The box
    # of the outline is the same with it, and it breaks no other rule.
    want = int(frame.get("cutouts") or 0)
    if pkg.edge and (expected or "cutouts" in frame) and len(pkg.edge.cutouts) != want:
        rep.bad("frame/cutouts", (pkg.edge.cutouts_said() or "no cut-out") + f", and board.toml has "
                f"[frame] cutouts = {want}. If that is what the board needs, change the number")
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
    bb = pkg.box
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


def _spread(box: tuple[float, float, float, float], n: int = 48):
    """An even spread of points over a rectangle."""
    x0, y0, x1, y1 = box
    for i in range(n):
        for j in range(n):
            yield x0 + (i + 0.5) * (x1 - x0) / n, y0 + (j + 0.5) * (y1 - y0) / n


# A plane, or a pour, that covers less than this of where it should be is not
# there: what is left is its neighbours' and its pads'.
PLANE_LEAST = 0.10
HOLE_PLACE_MM = 0.1     # a mounting hole this far from its position is in another place
POUR_LEAST = 0.02


def check_planes_clean(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    planes = cfg.get("layers", {}).get("planes", [])
    if not planes:
        rep.skip("planes/no-signal", "no plane layers declared in config")
        return
    for pname in planes:
        cname = config_layer(pname)
        layer = pkg.copper.get(cname)
        if layer is None and pkg.negatives:
            rep.skip(f"planes/{pname}", f"nothing says which of {', '.join(p.name for p in pkg.negatives)} it "
                                        f"is, and they are drawn as what is not copper")
            continue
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
            continue
        # A board saved with its pours unfilled plots a plane layer with the
        # pads on it and no plane, and "no signal draws" was all this said.
        bb = pkg.box or layer.bbox()
        fills = [r.edges for r in layer.regions]
        spots = [p for p in _spread(bb) if pkg.edge is None or pkg.edge.holds(*p)] if bb else []
        share = sum(any(f.inside(*p) for f in fills) for p in spots) / max(1, len(spots))
        if share < PLANE_LEAST:
            rep.bad(f"planes/{pname}", f"copper on {100 * share:.0f} % of the board: this layer is "
                                       f"declared a plane and there is none. Were the pours filled?")
        else:
            rep.ok(f"planes/{pname}", f"no signal draws, copper on {100 * share:.0f} % of the board")


def check_pours(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    """Every pour board.toml declares is in the gerbers, with its net on it.

    A pour that is missing breaks no rule: its net still hangs together on the
    router's thin tracks, and the current it was drawn for goes through those.
    """
    zones = cfg.get("zones")
    pours = (zones.get("pour") if isinstance(zones, dict) else None) or []
    if not pours:
        rep.skip("pours", "no [[zones.pour]] in config")
        return
    note = _frame_note(pkg)
    if note:
        rep.skip("pours", f"cannot look where they should be: {note}")
        return
    whole = pkg.box
    bad, least = [], (2.0, "")

    def corners(z: dict) -> list[Point] | None:
        if z.get("polygon"):
            return [(float(x), float(y)) for x, y in z["polygon"]]
        box = z.get("bbox") or whole
        if not box:
            return None
        x0, x1 = sorted((float(box[0]), float(box[2])))
        y0, y1 = sorted((float(box[1]), float(box[3])))
        return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]

    for z in pours:
        net, lname, pts = str(z.get("net")), config_layer(z.get("layer")), corners(z)
        layer = pkg.copper.get(lname)
        label = f"{net} on {lname}"
        if layer is None or pts is None:
            bad.append(f"{label}: no such layer in the package")
            continue
        shape = Edges(_ring(pts))
        # Where a pour of another net has the better claim, this one is not missed.
        above = [Edges(_ring(corners(o) or [])) for o in pours
                 if o is not z and config_layer(o.get("layer")) == lname and str(o.get("net")) != net
                 and int(o.get("priority") or 0) > int(z.get("priority") or 0) and corners(o)]
        box = (min(x for x, _ in pts), min(y for _, y in pts),
               max(x for x, _ in pts), max(y for _, y in pts))
        for n in (48, 240):             # the finer one for a strip that runs across its box
            spots = [p for p in _spread(box, n)
                     if shape.inside(*p) and (pkg.edge is None or pkg.edge.holds(*p))]
            if spots:
                break
        free = [p for p in spots if not any(o.inside(*p) for o in above)]
        if not free:
            bad.append(f"{label}: " + ("pours of other nets with a higher priority cover all of it"
                                       if spots else "no part of its outline is on the board"))
            continue
        # Copper with no name counts only where nothing on the layer has one:
        # a pour that lost its net is copper that carries nothing.
        named = any(o.net for o in itertools.chain(layer.draws, layer.flashes, layer.regions))
        fills = [r.edges for r in layer.regions if r.net == net or (r.net is None and not named)]
        share = sum(any(f.inside(*p) for f in fills) for p in free) / len(free)
        least = min(least, (share, label))
        if share < POUR_LEAST:
            others = sorted({r.net or "no net" for r in layer.regions if r.net != net})
            bad.append(f"{label}: copper of its net on {100 * share:.0f} % of its outline"
                       + (f" (this layer has pours of {', '.join(others[:4])})" if others else
                          " (nothing is poured on this layer)"))
    if bad:
        rep.bad("pours", f"{len(bad)} of {len(pours)} declared pours are not there: "
                         + "; ".join(bad[:5]))
    else:
        rep.ok("pours", f"{len(pours)} declared, all there"
                        + (f"; the one that fills least of its outline is {least[1]}, "
                           f"{100 * least[0]:.0f} %" if least[1] else ""))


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
        there = {o.net for ly in pkg.copper.values()
                 for o in itertools.chain(ly.draws, ly.flashes, ly.regions) if o.net}
        idle = [p for p in patterns if not any(net_matches(n, [p]) for n in there)]
        if idle:
            note += f"; no net here is called {', '.join(idle)}"
        rep.ok("power/width", f"{len(seen)} power nets all >= {min_w}mm{note}")


def check_silk_inside(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    if pkg.outline is None or not pkg.silk:
        rep.skip("silk/inside-outline", "need Edge_Cuts and a silkscreen layer")
        return
    bb = pkg.box
    if bb is None:
        rep.skip("silk/inside-outline", "empty outline")
        return
    margin = float(cfg.get("silkscreen", {}).get("margin_mm", 0.0))
    x1, y1, x2, y2 = bb[0] + margin, bb[1] + margin, bb[2] - margin, bb[3] - margin

    def prints(px: float, py: float) -> bool:
        """On the board, by its real shape: a notch or a slot has no silk."""
        if not (x1 <= px <= x2 and y1 <= py <= y2):
            return False
        return pkg.edge is None or (pkg.edge.holds(px, py) and (
            not margin or pkg.edge.edges.distance(px, py, margin) >= margin - EPS))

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
            if not prints(px, py)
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
    if len(found) != int(want):
        sizes = sorted({round(h.diameter, 3) for h in pkg.holes})
        rep.bad(
            "drill/mounting-holes",
            f"expected {want} at {dia}mm, found {len(found)}. "
            f"Drill sizes present: {sizes[:10]}",
        )
        return
    # Counted and not located, a hole 2 mm from its boss passed.
    places = [p for p in mh.get("positions") or [] if isinstance(p, (list, tuple)) and len(p) == 2]
    off = [p for p in places if not any(
        math.dist(h.middle, (float(p[0]), float(p[1]))) <= HOLE_PLACE_MM for h in found)]
    if off and pkg.frame_verified is not False:
        rep.bad("drill/mounting-holes", "no hole where board.toml has one: "
                + ", ".join(f"({float(x):.2f}, {float(y):.2f})" for x, y in off[:6])
                + "; the drill file has them at "
                + ", ".join(f"({h.middle[0]:.2f}, {h.middle[1]:.2f})" for h in found[:6]))
        return
    rep.ok("drill/mounting-holes", f"{len(found)} x {dia}mm"
                                   + (", each in its place" if places else ""))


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


@dataclass
class TestPoint:
    """A pad or a via as an IPC-D-356 file has it: where, and with what hole."""

    ref: str                    # VIA for a via
    pin: str
    net: str
    x: float                    # mm
    y: float
    hole: float | None
    plated: bool
    side: int                   # the layer it is reached on: 1 is the top, 0 is both


_IPC_PLACE = re.compile(r"(?:D(\d{4})([PU]))?\s*A(\d\d)X([+-]\d{6})Y([+-]\d{6})")


def ipc356_points(path: Path) -> list[TestPoint]:
    """The places in it: 317 and 367 are plated and unplated holes, 327 pads
    without one, 307 the vias that do not go all the way through."""
    text = path.read_text(encoding="utf-8", errors="replace")
    # CUST 0 is 0.0001 inch, 1 is 0.001 mm.
    unit = 0.001 if re.search(r"^P\s+UNITS\s+CUST\s+1", text, re.M) else 0.00254
    out = []
    for line in text.splitlines():
        m = _IPC_PLACE.search(line, 31) if re.match(r"3\d7", line) else None
        if m:
            out.append(TestPoint(line[20:26].strip(), line[27:31].strip(), line[3:17].strip(),
                                 int(m.group(4)) * unit, int(m.group(5)) * unit,
                                 int(m.group(1)) * unit if m.group(1) else None,
                                 m.group(2) != "U", int(m.group(3))))
    return out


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


# ---- the files against each other -------------------------------------------

NEAR_MM = 0.05          # a hole this far from the middle of its pad belongs to another drawing
HOLE_SIZE_MM = 0.02


class Places:
    """Points, or things at a point, to be found by place."""

    def __init__(self, things: list, at) -> None:
        self.things = things
        self.cells: dict[tuple[int, int], list[tuple[int, float, float]]] = {}
        for n, thing in enumerate(things):
            x, y = at(thing)
            self.cells.setdefault((int(x // CELL_MM), int(y // CELL_MM)), []).append((n, x, y))

    def within(self, x0: float, y0: float, x1: float, y1: float) -> list:
        """Those in this box, in the order they came in."""
        return [self.things[n] for n in sorted(
            n for i in range(int(x0 // CELL_MM), int(x1 // CELL_MM) + 1)
            for j in range(int(y0 // CELL_MM), int(y1 // CELL_MM) + 1)
            for n, x, y in self.cells.get((i, j), ()) if x0 <= x <= x1 and y0 <= y <= y1)]

    def near(self, x: float, y: float) -> list:
        """Those at this point, as near as two files say the same place."""
        cells = ((int((x + a) // CELL_MM), int((y + b) // CELL_MM)) for a in (-NEAR_MM, NEAR_MM)
                 for b in (-NEAR_MM, NEAR_MM))
        return [self.things[n] for n in sorted({n for c in cells for n, px, py in self.cells.get(c, ())
                                                if math.hypot(px - x, py - y) <= NEAR_MM})]


class Pads:
    """The flashes of one layer, to be found by place."""

    def __init__(self, layer: GerberLayer | None) -> None:
        self.cells: dict[tuple[int, int], list[Flash]] = {}
        self.known: dict[tuple, list[bool]] = {}
        self.draws = layer.draws if layer else []
        self.regions = layer.regions if layer else []
        for f in layer.flashes if layer else ():
            w, h = f.aperture.reach
            for i in range(int((f.x - w) // CELL_MM), int((f.x + w) // CELL_MM) + 1):
                for j in range(int((f.y - h) // CELL_MM), int((f.y + h) // CELL_MM) + 1):
                    self.cells.setdefault((i, j), []).append(f)

    def over(self, x: float, y: float) -> list[Flash]:
        """The flashes whose copper is at this point."""
        return [f for f in self.cells.get((int(x // CELL_MM), int(y // CELL_MM)), ())
                if point_to_flash_dist(x, y, f, EPS) <= 0.0]

    def centred(self, x: float, y: float) -> list[Flash]:
        return [f for f in self.cells.get((int(x // CELL_MM), int(y // CELL_MM)), ())
                if math.hypot(f.x - x, f.y - y) <= NEAR_MM]

    def beside(self, x0: float, y0: float, x1: float, y1: float) -> list[Flash]:
        """The flashes whose box meets this one."""
        met = {id(f): f for i in range(int(x0 // CELL_MM), int(x1 // CELL_MM) + 1)
               for j in range(int(y0 // CELL_MM), int(y1 // CELL_MM) + 1) for f in self.cells.get((i, j), ())}
        return [f for f in met.values() for w, h in [f.aperture.reach]
                if f.x - w < x1 and f.x + w > x0 and f.y - h < y1 and f.y + h > y0]

    def on(self, pad: Flash) -> list[bool]:
        """For each spot of a pad (Aperture.spots): is there anything on this
        layer? A pad with the same flashes about it has the same answer, and a
        board has thousands of those."""
        x, y, (w, h) = pad.x, pad.y, pad.aperture.reach
        box = x - w, y - h, x + w, y + h
        near = self.beside(*box)
        drawn = any(a < box[2] and c > box[0] and b < box[3] and d > box[1] for a, b, c, d in self.boxes) or any(
            (i, j) in self.strokes for i in range(int(box[0] // CELL_MM), int(box[2] // CELL_MM) + 1)
            for j in range(int(box[1] // CELL_MM), int(box[3] // CELL_MM) + 1))
        key = (id(pad.aperture), *sorted((id(o.aperture), round(o.x - x, 4), round(o.y - y, 4)) for o in near))
        if drawn or key not in self.known:
            some = [any(point_to_flash_dist(x + a, y + b, o, EPS) <= 0.0 for o in near)
                    or drawn and self.filled(x + a, y + b) for a, b in pad.aperture.spots]
            if drawn:
                return some
            self.known[key] = some
        return self.known[key]

    @functools.cached_property
    def fills(self) -> list[Edges]:
        return [r.edges for r in self.regions]

    @functools.cached_property
    def boxes(self) -> list[tuple[float, float, float, float]]:
        return [(min(x for x, _y in r), min(y for _x, y in r), max(x for x, _y in r), max(y for _x, y in r))
                for r in self.regions if r]

    @functools.cached_property
    def strokes(self) -> dict[tuple[int, int], list[Draw]]:
        cells: dict[tuple[int, int], list[Draw]] = {}
        for d in self.draws:
            for c in Copper(([(d.x1, d.y1), (d.x2, d.y2)], (d.width or 0.0) / 2), 0).cells():
                cells.setdefault(c, []).append(d)
        return cells

    def filled(self, x: float, y: float) -> bool:
        """In a filled outline or under a stroke: some tools draw their pads so."""
        return (any(e.inside(x, y) for e in self.fills)
                or any(_pt_seg_dist(x, y, d.x1, d.y1, d.x2, d.y2) <= (d.width or 0.0) / 2
                       for d in self.strokes.get((int(x // CELL_MM), int(y // CELL_MM)), ())))


def _said(f: Flash | None, what: str) -> bool:
    return f is not None and what in (f.aperture.function or "").lower()


def _at(places: list[Point], n: int = 3) -> str:
    return ", ".join(f"({x:.2f}, {y:.2f})" for x, y in places[:n]) + (" ..." if len(places) > n else "")


def check_drill(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    """The drill file against the copper: the same board, in the same place.

    They are separate files, and nothing in either says that they belong
    together. A drill file drawn from another origin, a missing one, or 30
    holes gone from it, used to pass.

    A hole may be off the middle of its pad by design: that is how the half
    moons at a module's edge are drawn. Then its neighbours are not, or are off
    another way, or the netlist has it in that place too.
    """
    if not pkg.copper or not pkg.drill_files:
        rep.skip("drill/copper", "need copper and a drill file")
        return
    stack = pkg.stack
    depth = len(stack) + len(pkg.negatives)
    pads = {name: Pads(pkg.copper[name]) for name in stack}
    plated = [h for h in pkg.holes if h.plated]
    # The netlist the fab tests by has every hole too, with its size.
    known = [p for path in pkg.ipc356 for p in ipc356_points(path) if p.hole]
    in_netlist = Places(known, lambda p: (p.x, p.y))
    bad: list[str] = []
    aside: dict[Point, Point] = {}  # component holes off the middle of their pad: where, and how far
    bare: dict[str, list[Point]] = {}
    shifted: list[Point] = []
    open_holes: list[Hole] = []     # no copper at either end, and nothing says they are plated
    ringless = 0                    # vias with no ring on an outer layer, which they do not use
    drilled: dict[str, set[int]] = {stack[0]: set(), stack[-1]: set()}  # the flashes with a hole in them
    for h in plated:
        a, b = h.span if h.span and 1 <= h.span[0] < h.span[1] <= depth else (1, depth)
        # With a plane that is drawn as a negative, only the outer layers have a number.
        ends = (stack[a - 1], stack[b - 1]) if depth == len(stack) else \
            [stack[0]] * (a == 1) + [stack[-1]] * (b == depth)
        x, y = h.middle
        without = []
        for name, met in drilled.items():
            met.update(id(f) for f in pads[name].over(x, y))
        for name in dict.fromkeys(ends):
            if pads[name].centred(x, y):
                continue
            over = pads[name].over(x, y)
            if not over and not pads[name].filled(x, y):
                without.append(name)
            elif "via" in (h.function or "").lower() or any(_said(f, "viapad") for f in over):
                shifted.append((x, y))
            elif over:
                f = min(over, key=lambda f: math.dist((f.x, f.y), (x, y)))
                aside.setdefault((x, y), (f.x - x, f.y - y))
        if without and sum(any(not _said(f, "componentpad") for f in pads[name].centred(x, y))
                           for name in stack[a - 1:b]) > 1:
            ringless += 1           # KiCad's "connected layers only": it joins the others
        elif len(without) == 2 and not h.told:
            open_holes.append(h)
        else:
            for name in without:
                bare.setdefault(name, []).append((x, y))
    if len(open_holes) > len(plated) // 2:
        bare = {name: at + [h.middle for h in open_holes] for name, at in
                {stack[0]: [], stack[-1]: [], **bare}.items()}
        open_holes = []
    for name, at in bare.items():
        bad.append(f"{len(at)} of {len(plated)} plated holes come out on {name} where there is no "
                   f"copper, at {_at(at)}")
    if shifted:
        bad.append(f"{len(shifted)} via holes are not in the middle of their pad, at {_at(shifted)}")
    seated = len(plated) - len(open_holes) - ringless - len({at for some in bare.values() for at in some})
    dx, dy = next(iter(aside.values()), (0.0, 0.0))
    if len(aside) > 3 and len(aside) == seated and all(
            math.dist(off, (dx, dy)) <= NEAR_MM for off in aside.values()) and not all(
            in_netlist.near(*at) for at in aside):
        bad.append(f"all {len(aside)} holes are off the middle of their pads by the same "
                   f"({dx:+.2f}, {dy:+.2f}) mm, at {_at(list(aside))}")
    # The other way round, where the gerbers say what a flash is.
    empty: dict[str, set[Point]] = {"via pads": set(), "through pads": set()}
    for name, met in drilled.items():
        for f in pkg.copper[name].flashes:
            via = _said(f, "viapad")
            if id(f) not in met and (via or _said(f, "componentpad") or _said(f, "castellatedpad")):
                empty["via pads" if via else "through pads"].add((round(f.x, 3), round(f.y, 3)))
    bad += [f"{len(at)} {what} have no plated hole, at {_at(sorted(at))}"
            for what, at in empty.items() if at]
    if bad:
        rep.bad("drill/copper", "; ".join(bad) + ". The drill file and the gerbers are not of one "
                                                 "export, or not drawn from one origin")
    elif not plated:
        rep.ok("drill/copper", "no plated holes, and no pad that says it wants one")
    else:
        rep.ok("drill/copper", f"{len(plated) - len(open_holes)} plated holes, each in its pad on "
                               f"both sides" + (f" ({len(aside)} off its middle)" if aside else "")
                               + (f"; {ringless} via(s) have no ring on an outer layer they do not use"
                                  if ringless else "")
                               + (f"; {len(open_holes)} more have no copper at either end, and the "
                                  f"drill file does not say what is plated: taken for unplated"
                                  if open_holes else ""))

    if not known:
        rep.skip("drill/sizes", "no IPC-D-356 netlist with hole sizes to compare with")
        return
    odd: list[str] = []
    there: dict[int, list[Hole]] = {}
    for h in pkg.holes:
        for p in in_netlist.near(*h.middle):
            there.setdefault(id(p), []).append(h)
    if len(there) < len(known) / 2:
        rep.bad("drill/sizes", f"{len(known) - len(there)} of the {len(known)} holes that the IPC-D-356 "
                               f"netlist has are not in the drill file at those places: it is of another "
                               f"board, or drawn from another origin")
        return
    for p in known:
        near = there.get(id(p), [])
        name = "a via" if p.ref == "VIA" else f"{p.ref}.{p.pin}".rstrip(".")
        if not near:
            odd.append(f"{name} at ({p.x:.2f}, {p.y:.2f}) has no hole")
        elif not any(abs(h.diameter - (p.hole or 0)) <= HOLE_SIZE_MM and (h.plated == p.plated or not h.told)
                     for h in near):
            h = near[0]
            odd.append(f"{name} at ({p.x:.2f}, {p.y:.2f}) is drilled {h.diameter:.2f} mm"
                       f"{'' if h.plated else ' unplated'}, the netlist says {p.hole:.2f} mm"
                       f"{'' if p.plated else ' unplated'}")
    met = {id(h) for near in there.values() for h in near} | {id(h) for h in open_holes}
    extra = [h.middle for h in plated if id(h) not in met]
    if extra:
        odd.append(f"{len(extra)} plated holes are not in it, at {_at(extra)}")
    if odd:
        rep.bad("drill/sizes", f"{len(odd)} differences from the IPC-D-356 netlist: "
                               + "; ".join(odd[:5]) + (" ..." if len(odd) > 5 else ""))
    else:
        rep.ok("drill/sizes", f"{len(known)} holes as the IPC-D-356 netlist has them")


def _pins(pkg: FabPackage) -> tuple[dict[tuple[str, str], set[int]], dict[tuple[str, str], str], str]:
    """({(part, pad): its pieces of copper}, {(part, pad): net}, where from).

    From the X2 attributes, or where a tool writes none, from the places the
    IPC-D-356 netlist gives.
    """
    cu = pkg.joined
    pins: dict[tuple[str, str], set[int]] = {}
    nets: dict[tuple[str, str], str] = {}
    for items in cu.layers.values():
        for o in items:
            if o.component and o.pin:
                pins.setdefault((o.component, o.pin), set()).add(o.owner)
                if o.net:
                    nets[o.component, o.pin] = o.net
    if pins:
        return pins, nets, ""
    points = [p for path in pkg.ipc356 for p in ipc356_points(path) if p.ref != "VIA" and p.plated]
    if not points:
        return {}, {}, ""
    top, bottom = cu.stack[0], cu.stack[-1]
    pads = {name: Pads(pkg.copper[name]) for name in {top, bottom}}
    lost = 0
    for p in points:
        found = {cu.owner[id(f)] for name in {0: (top, bottom), 1: (top,)}.get(p.side, (bottom,))
                 for f in pads[name].over(p.x, p.y)}
        if not found:
            lost += 1
            continue
        pins.setdefault((p.ref, p.pin), set()).update(found)
        if p.net != IPC_NC:
            nets[p.ref, p.pin] = p.net
    if lost > len(points) // 10:
        return {}, {}, f"{lost} of the {len(points)} places the IPC-D-356 netlist names have no copper"
    return pins, nets, "by their places in the IPC-D-356 netlist"


def _copies(pkg: FabPackage) -> int:
    """How many times each pad is there: more than once in a panel of one board."""
    count: dict[tuple, int] = {}
    for name in pkg.stack:
        for f in pkg.copper[name].flashes:
            if f.component and f.pin:
                count[name, f.component, f.pin] = count.get((name, f.component, f.pin), 0) + 1
    return math.gcd(*count.values()) if len({part for _name, part, _pin in count}) > 1 else 1


def _bored(f: Flash, bores: list[Hole]) -> tuple[Hole, float] | None:
    """The unplated hole that takes a pad's copper away, and how much of it. Half
    of the pad, or a fifth where the hole is not in its middle: the ring round a
    screw's own hole is drawn so, and KiCad's footprints lose 6 % at the most."""
    w, h = f.aperture.reach
    for hole in bores:
        (ax, ay), (bx, by), r = *hole.ends, hole.diameter / 2
        if min(ax, bx) - r >= f.x + w or max(ax, bx) + r <= f.x - w or min(ay, by) - r >= f.y + h \
                or max(ay, by) + r <= f.y - h:
            continue
        spots = f.aperture.spots
        lost = sum(_pt_seg_dist(f.x + x, f.y + y, ax, ay, bx, by) < r for x, y in spots) / len(spots)
        if lost >= 0.5 or lost >= 0.2 and math.dist(hole.middle, (f.x, f.y)) > 0.05:
            return hole, lost
    return None


def _cut_through(pkg: FabPackage, held: set[int]) -> tuple[list[str], dict[str, int]]:
    """The tracks and pads that the fab takes away again: off the board, over a
    slot in it, or under a hole that is not plated. A pour that a slot cuts in
    two is not looked at.

    And {layer: lines beside the board that are no part of it}: clear of the
    outline, on no net, and on none of the pieces that have a pad (`held`). A
    title or a note that somebody wrote there in copper is no fault.
    """
    out = []
    aside: dict[str, int] = {}
    edge, cu = pkg.edge, pkg.joined
    bores = [h for h in pkg.holes if not h.plated and h.diameter > 0]
    for name in pkg.stack:
        layer = pkg.copper[name]
        for f in (f for f in layer.flashes if f.component and f.pin):
            w, h = f.aperture.reach
            if edge and not edge.holds(f.x, f.y) and edge.edges.distance(f.x, f.y, max(w, h)) >= min(w, h) - EPS:
                out.append(f"{f.component}.{f.pin} on {name} is off the board at ({f.x:.2f}, {f.y:.2f})")
            elif bores and not _said(f, "componentpad") and not _said(f, "washerpad") and (gone := _bored(f, bores)):
                out.append(f"{f.component}.{f.pin} on {name} is drilled through at ({gone[0].middle[0]:.2f}, "
                           f"{gone[0].middle[1]:.2f}): {gone[0].diameter:.2f} mm, not plated, and {100 * gone[1]:.0f} % "
                           f"of the pad is gone")
        for d, drawn in zip(layer.draws, cu.layers[name]):     # there too, a layer's draws come first
            width = d.width or 0.0
            if d.component or width <= 0:
                continue
            p, q = (d.x1, d.y1), (d.x2, d.y2)
            what = f"{d.net or 'a track'} on {name}"
            box = min(p[0], q[0]), min(p[1], q[1]), max(p[0], q[0]), max(p[1], q[1])
            if edge:
                gone = [x for x in (p, q) if not edge.holds(*x) and edge.edges.distance(*x, 0.01) > 0.01]
                over = [] if gone else [(a, b) for a, b in edge.edges.within(*box) if _segs_cross(p, q, a, b)
                                        and all(_pt_seg_dist(*x, *a, *b) > 0.01 for x in (p, q))]
                if len(gone) == 2 and not d.net and cu.touching.of(drawn.owner) not in held and all(
                        _seg_dist(p, q, a, b) >= width / 2 for a, b in edge.edges.within(*drawn.box)):
                    aside[name] = aside.get(name, 0) + 1
                elif gone:
                    out.append(f"{what} runs off the board at ({gone[0][0]:.2f}, {gone[0][1]:.2f})")
                elif over:
                    (ax, ay), (bx, by) = over[0]
                    out.append(f"{what} runs over a slot or a notch beside ({(ax + bx) / 2:.2f}, "
                               f"{(ay + by) / 2:.2f})")
            for h in bores:
                r = h.diameter / 2
                if not (box[0] - r <= max(h.ends[0][0], h.ends[1][0]) and box[2] + r >= min(h.ends[0][0], h.ends[1][0])
                        and box[1] - r <= max(h.ends[0][1], h.ends[1][1])
                        and box[3] + r >= min(h.ends[0][1], h.ends[1][1])):
                    continue
                away = _seg_dist(p, q, *h.ends)
                if max(0.0, away + width / 2 - r) + max(0.0, width / 2 - away - r) < width / 2:
                    out.append(f"{what} is drilled through at ({h.middle[0]:.2f}, {h.middle[1]:.2f}): "
                               f"{h.diameter:.2f} mm, not plated")
    return list(dict.fromkeys(out)), aside


def check_nets_joined(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    """Each net is one piece of copper and no piece is two nets, in the files
    the fab gets.

    DRC says so of the board, before it was plotted. A pour that was not
    filled, a layer that was not written or a hole that is not in the drill file
    leaves every other check here green. The nets are those of netlist.csv, so
    this follows the copper from pad to pad and asks what it was meant to be.
    """
    if not pkg.copper:
        return
    erased = [name for name, ly in pkg.copper.items() if ly.erases]
    if erased:
        rep.skip("copper/nets", f"{', '.join(sorted(erased))} draws copper and takes some of it away "
                                f"again (clear polarity), which this does not follow")
        return
    if pkg.negatives:
        rep.skip("copper/nets", f"{', '.join(p.name for p in pkg.negatives)} is drawn as what is not copper, "
                                f"which this does not follow")
        return
    if len(pkg.copper) > 1 and not pkg.drill_files:
        rep.skip("copper/nets", "no drill file: nothing says where the layers are joined")
        return
    copies = _copies(pkg)
    if copies > 1:
        rep.skip("copper/nets", f"every pad is there {copies} times: a panel of one board, and nothing says which "
                                f"copy a pad belongs to. Check the single board")
        return
    cu = pkg.joined
    pins, nets, by = _pins(pkg)
    if not pins:
        rep.skip("copper/nets", by or "the gerbers do not say which pad is which: export them with "
                                      "X2 attributes, or an IPC-D-356 netlist beside them")
        return
    meant, lost = nets, []
    if pkg.netlist_csv is not None and pkg.netlist_csv.exists():
        rows, faults = read_netlist(pkg.netlist_csv, cfg.get("pin_alias") or [])
        if not faults:          # a netlist that cannot be read fails under its own name
            meant = rows
            # The names in an IPC-D-356 netlist are cut short, and check_netlist
            # has compared them.
            lost = [f"{'.'.join(pin)} ({net})" for pin, net in sorted(rows.items())
                    if net != "NC" and pin not in pins] if not by else []
    if not any(net and net != "NC" for net in meant.values()):
        rep.skip("copper/nets", "nothing here names a net: neither the gerbers nor a netlist.csv")
        return

    ledger = [(frozenset(str(n) for n in a.get("nets") or []), a, []) for a in
              ((cfg.get("copper") or {}).get("accept") or [] if isinstance(cfg.get("copper"), dict) else [])]
    if any(not names or not str(a.get("reason") or "").strip() for names, a, _used in ledger):
        rep.bad("copper/nets", "[[copper.accept]] needs nets and a reason")
        return

    def excused(names: set[str], pieces: int = 0) -> bool:
        """`pieces`: that many of one net. An entry stands for the number that
        somebody looked at, two when it does not say."""
        hit = [used for listed, a, used in ledger if listed == names
               and (not pieces or pieces == int(a.get("pieces") or 2))]
        for used in hit:
            used.append(1)
        return bool(hit)

    bad: list[str] = []
    notes: list[str] = []
    if lost:
        bad.append(f"{len(lost)} pins of netlist.csv have no pad in the gerbers: "
                   + ", ".join(lost[:6]) + (" ..." if len(lost) > 6 else ""))
    cut, aside = _cut_through(pkg, {cu.touching.of(i) for owners in pins.values() for i in owners})
    bad += cut
    notes += [f"{n} line{'s' * (n > 1)} on {name} beside the board, on no net: not of this board"
              for name, n in aside.items()]
    bad += [f"{net} lies on the copper with which {part} joins {' and '.join(sorted(cu.ties[part]))}, on "
            f"{layer} at ({x:.2f}, {y:.2f})" for net, part, layer, x, y in cu.strays]

    # --- one net, one piece ---
    pieces: dict[str, dict[int, set[str]]] = {}
    for pin, owners in pins.items():
        net = meant.get(pin)
        if net and net != "NC":
            for i in owners:
                pieces.setdefault(net, {}).setdefault(cu.joined.of(i), set()).add(".".join(pin))
    apart = 0
    for net, held in sorted(pieces.items()):
        if len(held) < 2:
            continue
        # Pads with one number are one terminal of the part: a shield with four
        # tabs may be the only thing that joins what is soldered to it.
        inside = Groups(len(held))
        first: dict[str, int] = {}
        for n, labels in enumerate(held.values()):
            for label in labels:
                inside.join(n, first.setdefault(label, n))
        whole: dict[int, set[str]] = {}
        for n, labels in enumerate(held.values()):
            whole.setdefault(inside.of(n), set()).update(labels)
        if len(whole) == 1:
            shared = sorted(la for la in first if sum(la in labels for labels in held.values()) > 1)
            notes.append(f"{net} is joined only inside {', '.join(shared[:3])}")
            continue
        apart += 1
        if excused({net}, len(whole)):
            continue
        parts = sorted(whole.values(), key=len)
        shown = " | ".join(", ".join(sorted(p)[:4]) + (f" (+{len(p) - 4})" if len(p) > 4 else "")
                           for p in parts[:3]) + (" | ..." if len(parts) > 3 else "")
        only = len({cu.touching.of(i) for i in held}) == 1
        said = [a for names, a, _used in ledger if names == {net}]
        bad.append(f"{net} is {len(whole)} pieces: {shown}"
                   + (" (they touch along an edge, which is not a joint)" if only else "")
                   + (f". [[copper.accept]] is for {int(said[0].get('pieces') or 2)}" if said else ""))

    # --- one piece, one net ---
    together: dict[int, dict[str, set[str]]] = {}
    loners: dict[int, set[str]] = {}
    for pin, owners in pins.items():
        net = meant.get(pin)
        for i in owners:
            piece = cu.touching.of(i)
            if net == "NC":
                loners.setdefault(piece, set()).add(".".join(pin))
            elif net:
                together.setdefault(piece, {}).setdefault(net, set()).add(".".join(pin))
    named: dict[int, set[str]] = {}
    for items in cu.layers.values():
        for o in items:
            if o.net and not o.net.startswith("unconnected-("):
                named.setdefault(cu.touching.of(o.owner), set()).add(o.net)
            elif (o.net or o.alone) and o.component and o.pin and (o.component, o.pin) not in meant:
                loners.setdefault(cu.touching.of(o.owner), set()).add(f"{o.component}.{o.pin}")
    place = {frozenset(c[:2]): c[2:] for c in cu.clashes}
    for piece in sorted({*together, *loners, *named}):
        held = together.get(piece, {})
        names = set(held) if len(held) > 1 else named.get(piece, set())
        if len(names) > 1 and not excused(names):
            spot = next((v for k, v in place.items() if k <= names or k <= named.get(piece, set())), None)
            label = [f"{n} ({', '.join(sorted(held[n])[:3])})" if n in held else n
                     for n in sorted(names)]
            bad.append(" and ".join(label[:4]) + " are one piece"
                       + (f", where they meet on {spot[0]} at ({spot[1]:.2f}, {spot[2]:.2f})"
                          if spot else "")
                       + (f". Two pads of {spot[3]} lie on each other there: if it is made to join them, that "
                          f"goes in [[copper.accept]]" if spot and spot[3] else ""))
        alone, others = loners.get(piece, set()), set(held) or named.get(piece, set())
        if alone and (others or len(alone) > 1):
            bad.append(f"{', '.join(sorted(alone)[:4])}, meant to be on no net, "
                       + (f"joined to {', '.join(sorted(others))}" if others else "joined together"))

    unused = [", ".join(sorted(names)) for names, _a, used in ledger if not used]
    if unused:
        bad.append(f"[[copper.accept]] {'; '.join(unused)} matched nothing: remove the stale entry")
    for part, tied in sorted(cu.ties.items()):
        notes.append(f"{part}'s own copper joins {' and '.join(sorted(tied))}")
    if ledger:
        notes += [f"accepted: {' and '.join(sorted(names))} "
                  + (f"in {int(a.get('pieces') or 2)} pieces" if len(names) == 1 else "joined")
                  + f" ({a['reason']})" for names, a, used in ledger if used]
    if by:
        notes.append(f"pads found {by}")
    if bad:
        rep.bad("copper/nets", f"{len(bad)} fault(s) in the plotted copper: " + "; ".join(bad[:6])
                               + (f" (+{len(bad) - 6} more)" if len(bad) > 6 else ""))
    else:
        rep.ok("copper/nets", f"{len(pins)} pads on {len(pieces)} nets followed through "
                              f"{len(cu.stack)} layers and {len(cu.barrels)} plated holes: each net "
                              f"one piece, no two joined" + ("; " + "; ".join(notes[:6]) if notes else ""))


# ---- mask and paste -----------------------------------------------------------

OPEN_LEAST = 0.4        # of a pad, for solder to reach it
OPEN_PASTED = 0.2       # ...where all the paste that is put on it falls in the opening
PASTED_LEAST = 0.2      # of a placed part's best pad


def _is_pad(f: Flash) -> bool:
    """A pad or a mark: it has a part and a number, or, from a tool that does not
    write those, it says what it is for."""
    said = (f.aperture.function or "").lower()
    return bool(f.component and f.pin) or "pad" in said and not said.startswith(("viapad", "thermalrelief", "antipad"))


def _open_share(f: Flash, openings: Pads, paste: Pads | None = None) -> float:
    """How much of a pad lies in an opening.

    All of it, where the paste says so: the copper of an exposed pad is often
    drawn far larger than the part, to spread its heat, and opened only where
    the part is. There the stencil opens the same place. Paste that would land
    on the mask is the sign of an opening that is too small.
    """
    free = openings.on(f)
    share = sum(free) / len(free)
    if paste and OPEN_PASTED <= share < OPEN_LEAST:
        wet = paste.on(f)
        if any(wet) and not any(w and not o for w, o in zip(wet, free)):
            return 1.0
    return share


def _moved(pads: list[Flash], openings: Pads) -> str:
    """How far a whole layer of openings lies beside its pads, if it does: it was
    drawn from another origin, or is of another board. No pad need be shut for
    that, half a millimetre leaves half of it open."""
    def alike(f: Flash, o: Flash) -> bool:
        return all(0.5 * a <= b <= 1.5 * a for a, b in zip(f.aperture.reach, o.aperture.reach))

    def held(some: list[Flash], dx: float, dy: float) -> int:
        """Of these pads, how many have an opening of about their size there."""
        return sum(any(alike(f, o) for o in openings.centred(f.x + dx, f.y + dy)) for f in some)

    if len(pads) < 3 or 2 * held(pads, 0, 0) >= len(pads):
        return ""
    # The step is one from a pad to an opening. The sizes that are there least
    # often leave the fewest to try.
    count: dict[tuple, int] = {}
    size = {id(f): tuple(round(r, 2) for r in f.aperture.reach) for f in pads}
    for s in size.values():
        count[s] = count.get(s, 0) + 1
    rare = sorted(pads, key=lambda f: count[size[id(f)]])[:6]
    every = {id(o): o for cell in openings.cells.values() for o in cell}.values()
    steps = {(round(o.x - f.x, 3), round(o.y - f.y, 3)) for f in rare for o in every if alike(f, o)}
    some = pads[::len(pads) // 40 + 1]
    dx, dy = max(sorted(steps), key=lambda step: held(some, *step), default=(0.0, 0.0))
    n = held(pads, dx, dy)
    return f"({dx:+.2f}, {dy:+.2f}) mm beside {n} of {len(pads)} pads" if n >= 3 and 2 * n > len(pads) else ""


OTHER_ORIGIN = ". It is of another export, or drawn from another origin"


def _ledger(cfg: dict, table: str) -> list[tuple[str, str, str, list]]:
    """[(part, pad or "", reason, [what used it])] of [[mask.accept]] or [[paste.accept]]."""
    held = cfg.get(table)
    return [(str(a.get("ref") or ""), str(a.get("pad") or ""), str(a.get("reason") or "").strip(), [])
            for a in ((held.get("accept") or []) if isinstance(held, dict) else [])]


def check_mask(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    """A pad under solder mask cannot be soldered, and every other check of it
    passes: the copper is there, on its net, at its place."""
    sides = {mname: [f for f in pkg.copper[cname].flashes if _is_pad(f)]
             for mname, cname in (("F_Mask", "F_Cu"), ("B_Mask", "B_Cu")) if cname in pkg.copper}
    sides = {mname: pads for mname, pads in sides.items() if pads}
    if not sides:
        rep.skip("mask/openings", "no flash in the copper gerbers says that it is a pad (X2 attributes)")
        return
    ledger = _ledger(cfg, "mask")
    if any(not ref or not reason for ref, _pad, reason, _used in ledger):
        rep.bad("mask/openings", "[[mask.accept]] needs ref and a reason")
        return
    for mname, pads in sides.items():
        if mname not in pkg.mask:
            rep.bad(f"mask/{mname}", f"no {mname} gerber, and {len(pads)} pads on {mname[0]}_Cu: the fab "
                                     f"would cover them or leave the mask out")
    erased = [mname for mname in sides if mname in pkg.mask and pkg.mask[mname].erases]
    if erased:
        rep.skip("mask/openings", f"{', '.join(erased)} draws openings and takes some of it away again "
                                  f"(clear polarity), which this does not follow")
        return
    ties = pkg.joined.ties if not any(ly.erases for ly in pkg.copper.values()) else {}
    # A pin is open when solder can reach it. One with copper on both sides, or
    # with thermal vias in it, has flashes that are covered on purpose, so it is
    # the pin that is judged: a through pin on each side, any other once.
    pins: dict[tuple[str, str], list[tuple[str, bool, float, Flash]]] = {}
    marks: list[tuple[str, Flash, float]] = []
    shut: list[str] = []
    count = 0
    for mname, pads in sides.items():
        cname = f"{mname[0]}_Cu"
        if mname not in pkg.mask:
            continue
        openings = Pads(pkg.mask[mname])
        beside = _moved(pads, openings)
        if beside:
            rep.bad(f"mask/{mname}", f"its openings lie {beside} of {cname}{OTHER_ORIGIN}")
            continue
        paste = Pads(pkg.paste.get(mname.replace("Mask", "Paste")))
        for f in pads:
            named, mark = f.component and f.pin, _said(f, "fiducial")
            count += bool(named or mark)
            if mark:
                marks.append((cname, f, _open_share(f, openings, paste)))
            elif named:
                pins.setdefault((f.component or "", f.pin or ""), []).append(
                    (cname, _said(f, "componentpad"), _open_share(f, openings, paste), f))
    partly: list[str] = []
    for (ref, pin), its in sorted(pins.items()):
        if ref in ties:             # a net tie: copper, and nothing to solder
            continue
        surface = [s for s in its if not s[1]]
        closed = ([] if any(s[2] >= OPEN_LEAST for s in surface) else surface) if surface else \
            [s for s in its if s[2] < OPEN_LEAST]
        for cname in sorted({s[0] for s in surface}) if not closed else ():
            # Four tabs of one number are one pin, and one that is open is enough
            # to call it that. But somebody may count on all four.
            free = [s[3] for s in surface if s[0] == cname and s[2] >= OPEN_LEAST]
            away = [s[3] for s in surface if s[0] == cname and s[2] < OPEN_LEAST and free
                    and not any(_meets(s[3], f) for f in free)]
            if away:
                partly.append(f"{ref}.{pin} on {cname}, {len(away)} of its {len(away) + len(free)} pads")
        if not closed:
            continue
        hit = [used for r, p, _why, used in ledger if r == ref and p in ("", pin)]
        for used in hit:
            used.append(1)
        if not hit:
            best = max(s[2] for s in closed)
            shut.append(f"{ref}.{pin} on {closed[0][0]}" + (f" ({100 * best:.0f} % open)" if best else ""))
    way_out = "; one that is covered on purpose goes in [[mask.accept]]" if shut else ""
    shut += [f"the fiducial at ({f.x:.2f}, {f.y:.2f}) on {cname}" for cname, f, share in marks
             if share < OPEN_LEAST]
    bad = [f"{len(shut)} pads under solder mask: " + ", ".join(shut[:8])
           + (" ..." if len(shut) > 8 else "") + way_out] if shut else []
    stale = [f"{ref}{'.' + pad if pad else ''}" for ref, pad, _why, used in ledger if not used]
    if stale and pins:
        bad.append(f"[[mask.accept]] {', '.join(stale)} covers nothing: remove the stale entry")
    if bad:
        rep.bad("mask/openings", ". ".join(bad))
    elif count:
        if pins:
            rep.ok("mask/openings", f"{count} pads and marks, every pin open in the mask"
                                    + (f"; covered: {', '.join(partly[:4])}" if partly else "")
                                    + (f"; accepted: {', '.join(r for r, *_ in ledger)}" if ledger else ""))
        else:
            rep.ok("mask/openings", f"{count} fiducials, each open in the mask")
    if not any(f.component and f.pin for pads in sides.values() for f in pads):
        rep.skip("mask/pads", "the gerbers say what is a pad, and not of which part (X2 attribute .P): a pad "
                              "that the mask covers by mistake looks like one that it covers on purpose")


def _meets(f: Flash, g: Flash) -> bool:
    """Do these two pads touch?"""
    return any(overlap(Copper(a, 0), Copper(b, 0)) >= -EPS for a in f.shapes for b in g.shapes)


def placed_parts(pkg: FabPackage) -> tuple[dict[str, str], str, bool]:
    """({part: "F_Cu" or "B_Cu"}, the placement file that says so, was it made
    for a fab?).

    KiCad's own placement file is in every export, with every part of the board
    in it. It does not say that anybody solders them.
    """
    kinds: dict[bool, tuple[dict[str, str], list[str]]] = {True: ({}, []), False: ({}, [])}
    for path in sorted(p for p in pkg.root.rglob("*") if p.suffix.lower() == ".csv" and p.is_file()):
        with path.open(encoding="utf-8-sig", errors="replace", newline="") as fh:
            table = csv.reader(fh)
            head = [c.strip().lower() for c in next(table, [])]
            for fab, ref, side, turn in ((True, "designator", "layer", "rotation"), (False, "ref", "side", "rot")):
                if not {ref, side, turn} <= set(head):
                    continue
                parts, files = kinds[fab]
                files.append(path.name)
                for row in table:
                    cell = dict(zip(head, (c.strip() for c in row)))
                    if cell.get(ref):
                        parts[cell[ref]] = "B_Cu" if cell.get(side, "").lower().startswith("b") else "F_Cu"
    for fab in (True, False):
        parts, files = kinds[fab]
        if parts:
            return parts, ", ".join(files), fab
    return {}, "", False


def check_paste(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    """The stencil of a board that is assembled: paste for every part that is
    placed, and no opening that runs over pads of two nets."""
    placed, listed, fab = placed_parts(pkg)
    ledger = _ledger(cfg, "paste")
    if any(not ref or not reason for ref, _pad, reason, _used in ledger):
        rep.bad("paste/openings", "[[paste.accept]] needs ref and a reason")
        return
    if not pkg.paste and not fab:
        rep.skip("paste/openings", "no stencil in the package, and no placement file made for a fab: right for "
                                   "bare boards" + (f". Whoever solders the {len(placed)} parts of {listed} with "
                                                    f"paste needs one" if placed else ""))
        return
    erased = [name for name, ly in pkg.paste.items() if ly.erases]
    if erased:
        rep.skip("paste/openings", f"{', '.join(sorted(erased))} draws openings and takes some of it away again "
                                   f"(clear polarity), which this does not follow")
        return
    cu = pkg.joined if not any(ly.erases for ly in pkg.copper.values()) else None

    def one(f: Flash, g: Flash) -> bool:
        """Two pads of one net, or two that are one piece of copper already."""
        return f.net == g.net or cu is not None and cu.touching.of(cu.owner[id(f)]) == cu.touching.of(cu.owner[id(g)])

    bad: list[str] = []
    dry: list[str] = []
    parts = openings = 0
    for cname, pname in (("F_Cu", "F_Paste"), ("B_Cu", "B_Paste")):
        layer = pkg.copper.get(cname)
        lands = [f for f in layer.flashes if f.component and f.pin and not (
            _said(f, "componentpad") or _said(f, "viapad") or _said(f, "castellated"))] if layer else []
        leaded = {f.component for f in layer.flashes if _said(f, "componentpad")} if layer else set()
        pads: dict[str, list[Flash]] = {}
        for f in lands:             # by where the pad is: a part placed on the top has its pads there
            if placed.get(f.component or "") == cname:
                pads.setdefault(f.component or "", []).append(f)
        if pname not in pkg.paste:
            if pads and fab:
                bad.append(f"no {pname} gerber, and {len(pads)} parts are soldered on {cname}")
            continue
        parts += len(pads)
        paste = Pads(pkg.paste[pname])
        beside = _moved(lands, paste)
        if beside:
            bad.append(f"the openings of {pname} lie {beside} of {cname}{OTHER_ORIGIN}")
            continue
        for ref, flashes in sorted(pads.items()):
            wet: dict[str, float] = {}
            for f in flashes:
                wet[f.pin or ""] = max(wet.get(f.pin or "", 0.0), _open_share(f, paste))
            none, best = sorted(pin for pin, share in wet.items() if share <= 0.05), max(wet.values())
            if best < PASTED_LEAST and ref not in leaded:
                hit = [used for r, _p, _why, used in ledger if r == ref]
                for used in hit:
                    used.append(1)
                if not hit and fab:
                    bad.append(f"{ref} on {cname} gets " + (f"paste on {100 * best:.0f} % of its best pad" if best > 0.05
                                                            else "no paste at all")
                               + ". One that is soldered by hand goes in [[paste.accept]]")
                    continue
            if none:
                dry.append(f"{ref}.{'/'.join(none[:4])}")
        # One opening over two pads of different nets is a bridge, and so are
        # two that run into each other: 0.12 mm of paste margin for the whole
        # board does that to a part of 0.5 mm pitch.
        where = Pads(layer)
        spans = [(f.shapes, (f.x - w, f.y - h, f.x + w, f.y + h),
                  [(f.x, f.y), *((f.x + x, f.y + y) for x, y in f.aperture.spots)],
                  lambda x, y, f=f: point_to_flash_dist(x, y, f, EPS) <= 0.0)
                 for f in pkg.paste[pname].flashes for w, h in [f.aperture.reach]]
        for r, e in zip(paste.regions, paste.fills):
            box = min(x for x, _ in r), min(y for _, y in r), max(x for x, _ in r), max(y for _, y in r)
            spans.append(([(list(r), 0.0)], box, [p for p in _spread(box, 15) if e.inside(*p)], e.inside))
        openings += len(spans)
        pieces: list[Copper] = []
        whose: dict[int, Flash] = {}
        for n, (shapes, box, spots, opens) in enumerate(spans):
            # Asked from both sides: either may be so much larger than the other
            # that none of its spots falls on it.
            under = {(f.component or "", f.pin or ""): f for f in where.beside(*box) if f.component and f.pin
                     and (any(point_to_flash_dist(x, y, f, EPS) <= 0.0 for x, y in spots)
                          or any(opens(f.x + x, f.y + y) for x, y in f.aperture.spots))}
            on_nets = [f for _pin, f in sorted(under.items()) if f.net]
            if any(not one(on_nets[0], f) for f in on_nets[1:]):
                bad.append("one opening of the stencil covers "
                           + " and ".join(f"{r}.{p}" for r, p in sorted(under)[:4]))
            elif under:
                whose[n] = under[min(under)]
                pieces += [Copper(s, n) for s in shapes]
        runs = {tuple(sorted(f"{f.component}.{f.pin}" for f in (whose[a.owner], whose[b.owner])))
                for a, b in _near(pieces) if a.owner != b.owner and not one(whose[a.owner], whose[b.owner])
                and overlap(a, b) >= -EPS}
        bad += [f"the stencil's openings for {a} and {b} run into each other" for a, b in sorted(runs)]
    stale = [ref for ref, _pad, _why, used in ledger if not used]
    if stale and fab:
        bad.append(f"[[paste.accept]] {', '.join(stale)} is for no placed part without paste: remove the stale entry")
    note = f"; pads without any: {', '.join(dry[:8])}" if dry else ""
    named = any(f.net for cname in ("F_Cu", "B_Cu") if cname in pkg.copper
                for f in pkg.copper[cname].flashes if f.component and f.pin)
    if openings and not named:
        rep.skip("paste/nets", "no pad in the gerbers names its net: nothing says whether an opening lies over two")
    if bad:
        rep.bad("paste/openings", "; ".join(bad[:6]) + (f" (+{len(bad) - 6} more)" if len(bad) > 6 else ""))
    elif parts and fab:
        rep.ok("paste/openings", f"paste for {parts} placed parts" + note)
    elif openings:
        rep.ok("paste/openings", f"{openings} openings" + (", none over two nets" if named else "")
                                 + (note if parts else ""))
        rep.skip("paste/parts", "no placement file made for a fab, so nothing says which parts need paste")
    else:
        rep.skip("paste/openings", "no surface-mount pad of a placed part on the copper layers")


def pad_matches(ref: str | None, pin: str | None, patterns) -> bool:
    """Match a pad against 'Ref.Pad' or 'Ref' glob patterns (case-sensitive).

    `U1.*` is every pad of U1, one without a number too. The same as in the
    pipeline's _rules.py: this file also ships alone, and test_rules.py holds
    the two together.
    """
    if not ref:
        return False
    for raw in patterns or ():
        pat = str(raw).strip()
        if pat and fnmatch(f"{ref}.{pin or ''}" if "." in pat else ref, pat):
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

    # The copper about each hole on the outer layers: its ViaPad flash says that
    # it is a via, and how wide (a board can mix 0.45 mm fanout vias and 0.6 mm ones).
    outer = [Pads(pkg.copper.get(name)) for name in ("F_Cu", "B_Cu")]
    tagged = any(_said(f, "via") for name in ("F_Cu", "B_Cu") if name in pkg.copper
                 for f in pkg.copper[name].flashes)

    def about(h: Hole) -> list[Flash]:
        return [f for pads in outer for f in pads.centred(h.x, h.y)]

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
        elif tagged:
            if any(_said(f, "via") for f in about(h)):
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
        flashes = about(h)
        # No ViaPad tag: a round flash about as wide as a via's ring will be it.
        rings = [f for f in flashes if _said(f, "via")] or [
            f for f in flashes if f.aperture.shape == "C" and f.aperture.params
            and h.diameter <= f.aperture.params[0] <= h.diameter + 0.6]
        vias.append((h, max([h.diameter / 2.0] + [r for f in rings for r in f.aperture.reach])))
    places, widest = Places(vias, lambda v: v[0].middle), max(r for _h, r in vias)
    of_parts = Places(comp_holes, lambda h: h.middle)

    def near(x0: float, y0: float, x1: float, y1: float) -> list[tuple[Hole, float]]:
        """The vias whose copper may come into this box."""
        return places.within(x0 - widest, y0 - widest, x1 + widest, y1 + widest)

    allow_pats = [str(x) for x in (route_cfg.get("allow_via_in_pad") or [])]
    no_via_pats = [str(x) for x in (route_cfg.get("no_via_pads") or [])]
    fanout_thermals = {
        (str(tv.get("ref", "")), str(tv.get("pad", "")))
        for tv in ((cfg.get("fanout") or {}).get("thermal_vias") or [])
        if isinstance(tv, dict) and tv.get("ref") and tv.get("pad") is not None
    }
    thermal_rects = cfg.get("thermal_vias") or []

    def is_exempt(h: Hole, ref: str | None, pin: str | None) -> bool:
        if pad_matches(ref, pin, no_via_pats):
            return False
        if pad_matches(ref, pin, allow_pats):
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
            if of_parts.near(mf.x, mf.y):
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
            w, tall = mf.aperture.reach
            for h, cu_r in near(mf.x - w, mf.y - tall, mf.x + w, mf.y + tall):
                d = point_to_flash_dist(h.x, h.y, mf, cu_r)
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
            for h, cu_r in near(min(x for x, _y in poly), min(y for _x, y in poly),
                                max(x for x, _y in poly), max(y for _x, y in poly)):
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


def _entries(jlc: dict) -> list[str]:
    """What [[fab.jlc.accept]] and [[fab.jlc.proven]] say, without the words that
    are for the reader, as a verdict keeps them (scripts/build/_assembly.py)."""
    return sorted(f"{kind} " + json.dumps({k: v for k, v in e.items() if k not in ("reason", "note", "source", "comment")},
                                          sort_keys=True, default=str)       # a date
                  for kind in ("accept", "proven") for e in jlc.get(kind) or [] if isinstance(e, dict))


def check_assembly(pkg: FabPackage, cfg: dict, rep: Report) -> None:
    """The BOM and CPL carry a verdict from the fab's own data, for these bytes.

    assembly_check.py compares every placement with the footprint JLCPCB's
    library holds for the part, the pinout with its symbol, the BOM's values
    with what the numbers are, and writes build/assembly.json. A package whose
    assembly files were never checked, failed, or were re-exported since, is not
    one to order: the gerbers passing says nothing about which way round the
    charger goes on. Too few parts in stock is said, and is no fault of the
    package: it changes by the hour.
    """
    jlc = (cfg.get("fab") or {}).get("jlc") or {}
    if not jlc.get("bom_csv"):
        rep.skip("assembly", "no [fab.jlc] in config: bare boards only")
        return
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

    # Your BOM, and not only the copy in the package: edited after the export, it
    # still orders the old parts. (An export from before 2026-12-29 does not say.)
    source, made_from = (pkg.config_dir or pkg.root.parent) / str(jlc["bom_csv"]), _stamp(pkg).get("bom")
    if isinstance(made_from, dict):
        now = (hashlib.sha256(source.read_bytes().replace(b"\r\n", b"\n")).hexdigest() if source.is_file() else None)
        if now != made_from.get("sha256"):
            rep.bad("assembly", f"{source.name} {'has changed since the export' if now else 'is not there'}: the "
                                f"BOM in this package was made from another one -- run `make export` and "
                                f"`make assembly` again")
            return
    if v.get("bom_sha256") != _sha256(bom[0]) or v.get("cpl_sha256") != _sha256(cpl[0]):
        rep.bad("assembly", "the BOM/CPL changed since they were checked (the verdict "
                            "is for different bytes) -- run `make assembly` again")
        return
    # The verdict is about pads, holes, pin names and nets too, and those are not
    # in the BOM or the CPL. The export stamps the package with a sha256 of them.
    now, then = _stamp(pkg).get("assembly"), v.get("judged_sha256")
    if (now or then) and now != then:
        rep.bad("assembly", "the verdict is not for the pads, pin names and nets this package has now: "
                            "a footprint or netlist.csv changed since, or one of the two is from "
                            "an older version of this tool -- run `make export` and `make "
                            "assembly` again")
        return
    if "entries" in v and v["entries"] != _entries(jlc):
        rep.bad("assembly", "[[fab.jlc.accept]] or [[fab.jlc.proven]] in board.toml is not what the verdict "
                            "was given with -- run `make assembly` again")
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
    acc, short = len(v.get("accepted") or []), v.get("short") or []
    rep.ok("assembly", f"{v.get('placements')} placement(s) match JLC's library, pinouts agree"
                       + ("" if short else f", stock covers {v.get('boards')} board(s)")
                       + f" ({v['checked_at'][:10]})" + (f"; {acc} accepted" if acc else "")
                       + (f". NOT ENOUGH IN STOCK: {'; '.join(short[:4])}"
                          + (f" and {len(short) - 4} more" if len(short) > 4 else "") if short else ""))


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
                            pl == ln and point_to_flash_dist(x, y, fl, c.escape_mm + EPS) <= c.escape_mm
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
                            dist = point_to_flash_dist(
                                x, y, o, math.inf if min_clear is None else min_clear + hw) - hw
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
    check_zip,
    check_netlist,
    check_frame,
    check_drill,
    check_nets_joined,
    check_planes_clean,
    check_pours,
    check_power_widths,
    check_silk_inside,
    check_mounting_holes,
    check_fiducials,
    check_mask,
    check_paste,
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
# cutouts = 0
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
