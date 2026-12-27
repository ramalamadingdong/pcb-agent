#!/usr/bin/env python3
"""make_libs — vendor every symbol and footprint this board needs into ONE project library.

`netlist.csv` names the parts. `board.toml` says which symbol and which
footprint each one uses. This pass resolves every one of those to a real file
and writes them into a single project-local library:

    <libs.out_dir>/<libs.name>.kicad_sym      generated symbols
    <libs.out_dir>/<libs.name>.pretty/*.kicad_mod   every footprint, vendored

Footprints are resolved from three sources, searched in this order:

    [libs] vendor_dir       hand-made and manufacturer-supplied .kicad_mod
    [libs] footprint_dirs   the stock KiCad footprint libraries
    [libs] jlc_cache_dir    an easyeda2kicad cache, <cache>/<LCSC>/<LCSC>.pretty/

plus footprints converted here from an Eagle .lbr ([[libs.eagle]]), and
symbols generated here from a pin table ([[libs.symbols]]) for the parts the
stock libraries do not carry. The mounting holes' footprint comes along by
itself: vendor_dir's `MountingHole_<d>mm`, else KiCad's for that diameter
(`MountingHole_3.2mm_M3`).

Two reasons everything ends up in one project library rather than referencing
the installed libraries in place: kicad-tools resolves footprints from a
single footprint directory, and — more importantly — a board that is going to
be manufactured should pin its exact pad geometry rather than inherit whatever
the local KiCad install happens to ship.

Deriving a hard package from a vendor/OSHW source rather than hand-typing pad
coordinates is deliberate: a transposed pad on an LGA is invisible in review
and fatal in assembly.

Fails non-zero when a footprint the netlist asks for cannot be resolved to a
real library entry. A footprint that silently does not exist is a part that
silently does not land on the board.

Idempotent: the generated symbol library and every .kicad_mod in the project
.pretty are deleted before the run rebuilds them, so a re-run is byte-identical
and a footprint dropped from the netlist does not linger. So a folder with
your own footprints cannot be the output: naming it in vendor_dir is refused.

Config consumed: [libs], [[libs.symbols]], [[libs.eagle]], [parts],
[[part_rules]], [mounting_holes]. Relative paths in [libs] resolve against the
directory holding board.toml, not the working directory.
"""

from __future__ import annotations

import glob
import math
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

# Running the script by path already puts this directory on sys.path; the
# insert only covers the isolated-mode / -P invocations where it does not.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _lib import (emit, fail, footprint_files, load_config, part_spec,  # noqa: E402
                  pass_parser, read_netlist, write_text_atomic)
from add_mounting_holes import hole_footprint  # noqa: E402

from kicad_tools.schematic.symbol_generator import (  # noqa: E402
    PinDef,
    PinSide,
    SymbolDef,
    generate_symbol_sexp,
)

# Stock library roots to fall back on when [libs] footprint_dirs is absent.
# Only the ones that exist are used.
DEFAULT_FOOTPRINT_DIRS = [
    "/usr/share/kicad/footprints",
    "/usr/local/share/kicad/footprints",
    "/Applications/KiCad/KiCad.app/Contents/SharedSupport/footprints",
]


def log(msg: str) -> None:
    """Progress goes to stderr. Exactly one JSON line goes to stdout."""
    print(msg, file=sys.stderr)


# =============================================================================
# parts
# =============================================================================


def split_fp_ref(value: str) -> tuple[str | None, str]:
    """Split a footprint reference into (source library or None, name).

    "Connector_USB:USB_C_Receptacle_..." pins the source library.
    "USB_C_Receptacle_..." searches every root by name.
    """
    if ":" in value:
        lib, name = value.split(":", 1)
        return (lib or None), name
    return None, value


# =============================================================================
# symbols
# =============================================================================


def build_pins(pin_rows: list[dict], symbol_name: str) -> list[PinDef]:
    """Split a pin list down the middle: first half left, second half right.

    Keeps pin order monotonic down each side, which makes the generated symbol
    readable enough to review against the datasheet. A pin table that assigns
    its own `side` to any pin is passed through untouched instead.
    """
    pins = []
    seen: dict[str, str] = {}
    for i, row in enumerate(pin_rows):
        if "number" not in row:
            fail(f"[[libs.symbols]] {symbol_name}: pin {i} has no `number`")
        number, name = str(row["number"]).strip(), str(row.get("name") or "")
        if number in seen:
            fail(f"[[libs.symbols]] {symbol_name}: pin {number} is there twice "
                 f"({seen[number] or 'no name'} and {name or 'no name'}). KiCad joins only one of "
                 f"them, and a pin of the part is missing")
        seen[number] = name
        try:
            pins.append(PinDef.from_dict({**row, "number": number}))
        except ValueError as exc:  # unknown pin type / style
            fail(f"[[libs.symbols]] {symbol_name}: pin {row.get('number')}: {exc}")
    if not pins:
        fail(f"[[libs.symbols]] {symbol_name}: no pins")
    if any(p.side is not None for p in pins):
        return pins
    half = (len(pins) + 1) // 2
    for i, pin in enumerate(pins):
        pin.side = PinSide.LEFT if i < half else PinSide.RIGHT
    return pins


def build_symbols(cfg: dict, lib_name: str) -> list[SymbolDef]:
    out = []
    seen_names: set[str] = set()
    for entry in (cfg.get("libs") or {}).get("symbols") or []:
        name = entry.get("name")
        if not name:
            fail("[[libs.symbols]] entry has no `name`")
        if name in seen_names:
            fail(f"[[libs.symbols]] duplicate symbol name {name!r}")
        seen_names.add(name)
        fp = entry.get("footprint", "")
        if fp and ":" not in fp:
            # A bare footprint name means this project's library — everything
            # this pass vendors ends up there.
            fp = f"{lib_name}:{fp}"
        out.append(
            SymbolDef(
                name=name,
                pins=build_pins(entry.get("pins") or [], name),
                reference=entry.get("reference", "U"),
                value=entry.get("value", ""),
                footprint=fp,
                description=entry.get("description", ""),
                datasheet=entry.get("datasheet", ""),
                keywords=entry.get("keywords", ""),
            )
        )
    return out


def write_symbol_lib(path: Path, symbols: list[SymbolDef]) -> None:
    """Concatenate several single-symbol libraries into one multi-symbol lib.

    generate_symbol_sexp() emits a complete (kicad_symbol_lib ...) wrapper per
    symbol, so the wrapper is stripped from each and a single one re-applied.
    """
    header = None
    bodies = []
    for sym in symbols:
        sexp = generate_symbol_sexp(sym)
        start = sexp.index('\t(symbol "')
        if header is None:
            header = sexp[:start]
        # Drop the final ")\n" that closes kicad_symbol_lib
        body = sexp[start:].rstrip()
        if not body.endswith(")"):
            fail(f"{sym.name}: unexpected symbol library tail — generator output changed?")
        bodies.append(body[:-1].rstrip())

    write_text_atomic(path, header + "\n".join(bodies) + "\n)\n")
    log(f"  symbols -> {path.name}  ({len(symbols)} symbols)")


# =============================================================================
# footprints
# =============================================================================


# Eagle's numbers for the layers whose drawings are copper, mask, paste or a cut.
_EAGLE_DRAWN = {"1": "copper", "16": "copper", "29": "mask", "30": "mask",
                "31": "paste", "32": "paste", "20": "board outline", "46": "milling"}
# Its layers of areas without copper: KiCad's layers, and what stays out.
_EAGLE_BARE = {"41": ('"F.Cu"', "tracks vias copperpour"), "42": ('"B.Cu"', "tracks vias copperpour"),
               "43": ('"*.Cu"', "vias")}


_DRAWINGS = ("rectangle", "polygon", "circle", "wire")


def _arc(x1: float, y1: float, x2: float, y2: float,
         curve: float) -> tuple[float, float, float, float]:
    """(the centre, the radius, the angle it starts at) of an Eagle arc: from
    one point to the other through `curve` degrees, to the left when positive."""
    turn = math.tan(math.radians(curve) / 2)
    k = 1 / (2 * turn) if abs(turn) > 1e-9 else 0.0
    cx, cy = (x1 + x2) / 2 - (y2 - y1) * k, (y1 + y2) / 2 + (x2 - x1) * k
    return cx, cy, math.hypot(x1 - cx, y1 - cy), math.atan2(y1 - cy, x1 - cx)


def _along(cx: float, cy: float, r: float, start: float, sweep: float) -> list[tuple[float, float]]:
    """Points on a circle, from `start` through `sweep` radians, both ends
    included, 10 degrees apart or less."""
    steps = max(2, math.ceil(abs(math.degrees(sweep)) / 10 - 1e-6))
    return [(cx + r * math.cos(start + sweep * i / steps), cy + r * math.sin(start + sweep * i / steps))
            for i in range(steps + 1)]


def eagle_outline(el: ET.Element) -> list[list[tuple[float, float]]]:
    """A rectangle, polygon, circle or line of an Eagle package as outlines (the
    first, less the others), in KiCad's axes (Y down)."""
    def num(e: ET.Element, *names: str) -> list[float]:
        return [float(e.get(n) or 0) for n in names]

    def flip(points) -> list[tuple[float, float]]:
        return [(x, -y) for x, y in points]

    if el.tag == "rectangle":
        x1, y1, x2, y2 = num(el, "x1", "y1", "x2", "y2")
        cx, cy, a = (x1 + x2) / 2, (y1 + y2) / 2, math.radians(eagle_rot(el.get("rot")))
        return [flip((cx + (x - cx) * math.cos(a) - (y - cy) * math.sin(a),
                      cy + (x - cx) * math.sin(a) + (y - cy) * math.cos(a))
                     for x, y in ((x1, y1), (x2, y1), (x2, y2), (x1, y2)))]
    if el.tag == "circle":
        # drawn with a pen of no width it is a disc, else a ring
        x, y, r, w = num(el, "x", "y", "radius", "width")
        return [flip(_along(x, y, q, 0.0, 2 * math.pi)[:-1])
                for q in ([r + w / 2, r - w / 2] if 0 < w < 2 * r else [r + w / 2])]
    if el.tag == "wire":
        x1, y1, x2, y2, w, curve = num(el, "x1", "y1", "x2", "y2", "width", "curve")
        if curve and (x1, y1) != (x2, y2):
            cx, cy, r, start = _arc(x1, y1, x2, y2, curve)
            cap = math.copysign(w / 2 / r, curve)       # half its width past the ends, like a straight one
            sweep = max(-2 * math.pi, min(2 * math.pi, math.radians(curve) + 2 * cap))
            outer, inner = (_along(cx, cy, q, start - cap, sweep) for q in (r + w / 2, max(0.0, r - w / 2)))
            return [flip(outer + inner[::-1])]
        n = math.hypot(x2 - x1, y2 - y1) or 1.0
        ux, uy = (x2 - x1) / n * w / 2, (y2 - y1) / n * w / 2
        return [flip(((x1 - ux + uy, y1 - uy - ux), (x2 + ux + uy, y2 + uy - ux),
                      (x2 + ux - uy, y2 + uy + ux), (x1 - ux - uy, y1 - uy + ux)))]
    corners = [num(v, "x", "y", "curve") for v in el.iter("vertex")]
    out = []
    for (x1, y1, curve), (x2, y2, _c) in zip(corners, corners[1:] + corners[:1]):
        out.append((x1, y1))
        if curve:                       # an arc to the next corner
            out += _along(*_arc(x1, y1, x2, y2, curve), math.radians(curve))[1:-1]
    return [flip(out)] if len(out) > 2 else []


def _size(points: list[tuple[float, float]]) -> float:
    """The area inside an outline."""
    return abs(sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1]))) / 2


def eagle_rot(raw: str | None) -> float:
    m = re.search(r"R([+-]?[\d.]+)", (raw or "R0").upper())
    return float(m.group(1)) % 360.0 if m else 0.0


def eagle_package_to_kicad_mod(lbr: Path, package: str, name: str, descr: str) -> str:
    """Convert one Eagle <package> (SMD pads, THT pads, and holes) into a KiCad footprint.

    Eagle's Y axis points up and KiCad's points down, so Y is negated. Eagle
    rot attributes (e.g. R90, R270, MR90, R45) are converted cleanly: 90/270
    swaps dx/dy for axis-aligned pads and arbitrary angles emit `(at x y rot)`.
    A pad on Eagle's bottom layer lands on the bottom, and `stop` and `cream`
    decide its mask and paste openings. An area the maker keeps free of copper
    (tRestrict, bRestrict, vRestrict) comes along as KiCad's rule area.

    What is not converted is refused by name: copper, mask or paste that is
    drawn rather than a pad, and a cut in the board. It used to vanish without a
    word, and with it the half of an antenna or the paste under a chip.
    """
    if not lbr.exists():
        fail(f"[[libs.eagle]] {name}: {lbr} not found")
    root = ET.parse(lbr).getroot()
    pkg = next((p for p in root.iter("package") if p.get("name") == package), None)
    if pkg is None:
        have = sorted(p.get("name") or "" for p in root.iter("package"))
        fail(f"{lbr.name}: no <package> named {package!r} (has: {', '.join(have)})")

    drawn: dict[str, int] = {}
    for el in pkg:
        what = _EAGLE_DRAWN.get(el.get("layer") or "")
        if what and el.tag != "smd":
            key = f"{el.tag} on layer {el.get('layer')} ({what})"
            drawn[key] = drawn.get(key, 0) + 1
    drawn.update({f"pad {el.get('name')} of shape offset": 1
                  for el in pkg.iter("pad") if (el.get("shape") or "") == "offset"})
    drawn.update({f"smd {el.get('name')} on layer {el.get('layer')}": 1
                  for el in pkg.iter("smd") if el.get("layer") not in ("1", "16")})
    if drawn:
        fail(f"{lbr.name}, package {package}: "
             + ", ".join(f"{n} x {k}" for k, n in sorted(drawn.items()))
             + " cannot be converted here. KiCad opens an Eagle library itself (Manage Footprint "
               "Libraries): save the footprint from there into your [libs] vendor_dir")

    # Some Eagle packages name pads "P$1".."P$14" or "P1".."P14" while the
    # symbol numbers its pins "1".."14". Only strip a leading alpha/$ prefix
    # when every alpha-prefixed pad shares ONE prefix and stripping produces
    # no collisions — preserving BGA (A1/B1) and USB-C (A1..A12, B1..B12).
    raw_names = [
        (el.get("name") or "")
        for el in (*pkg.iter("smd"), *pkg.iter("pad"))
    ]
    prefixes = {
        m.group(1)
        for rn in raw_names
        if (m := re.fullmatch(r"([A-Za-z]+\$?)(\d+)", rn))
    }
    stripped_names = [
        m.group(2) if (m := re.fullmatch(r"([A-Za-z]+\$?)(\d+)", rn)) else rn
        for rn in raw_names
    ]
    strip_prefix = len(prefixes) == 1 and len(set(stripped_names)) == len(stripped_names)

    def pad_number(raw: str | None) -> str:
        raw = raw or ""
        if strip_prefix:
            m = re.fullmatch(r"([A-Za-z]+\$?)(\d+)", raw)
            if m:
                return m.group(2)
        return raw

    smd_pads = []
    tht_pads = []
    holes = []
    xs, ys = [], []
    for smd in pkg.iter("smd"):
        x = float(smd.get("x"))
        y = -float(smd.get("y"))  # Eagle Y-up -> KiCad Y-down
        dx = float(smd.get("dx"))
        dy = float(smd.get("dy"))
        ang = eagle_rot(smd.get("rot"))
        emit_ang = 0.0
        if abs((ang % 180.0) - 90.0) < 1e-6:
            dx, dy = dy, dx
        elif abs(ang % 180.0) > 1e-6:
            emit_ang = ang
        side = "B" if smd.get("layer") == "16" else "F"
        layers = [f'"{side}.Cu"'] + [f'"{side}.{what}"' for what, key in (("Paste", "cream"),
                                                                          ("Mask", "stop"))
                                     if smd.get(key) != "no"]
        # Eagle: percent of half the short side. KiCad: of the short side.
        smd_pads.append((pad_number(smd.get("name")), x, y, dx, dy, emit_ang,
                         float(smd.get("roundness") or 0) / 200.0, layers))
        rad_a = math.radians(emit_ang)
        ex = (abs(dx * math.cos(rad_a)) + abs(dy * math.sin(rad_a))) / 2.0
        ey = (abs(dx * math.sin(rad_a)) + abs(dy * math.cos(rad_a))) / 2.0
        xs += [x - ex, x + ex]
        ys += [y - ey, y + ey]

    for pad in pkg.iter("pad"):
        x = float(pad.get("x"))
        y = -float(pad.get("y"))
        drill = float(pad.get("drill"))
        diam = float(pad.get("diameter") or 0.0)
        if diam <= drill:
            diam = max(drill + 0.5, drill * 1.5)
        shape_raw = (pad.get("shape") or "round").lower()
        ang = eagle_rot(pad.get("rot"))
        if shape_raw == "long":
            dx, dy = diam * 2.0, diam
            shape = "oval"
        elif shape_raw == "square":
            dx, dy = diam, diam
            shape = "rect"
        else:
            dx, dy = diam, diam
            shape = "circle"
        emit_ang = 0.0
        if abs((ang % 180.0) - 90.0) < 1e-6:
            dx, dy = dy, dx
        elif abs(ang % 180.0) > 1e-6:
            emit_ang = ang
        tht_pads.append((pad_number(pad.get("name")), shape, x, y, dx, dy, drill, emit_ang,
                         pad.get("stop") != "no"))
        xs += [x - dx / 2, x + dx / 2]
        ys += [y - dy / 2, y + dy / 2]

    for hole in pkg.iter("hole"):
        x = float(hole.get("x"))
        y = -float(hole.get("y"))
        drill = float(hole.get("drill"))
        holes.append((x, y, drill))
        xs += [x - drill / 2, x + drill / 2]
        ys += [y - drill / 2, y + drill / 2]

    if not smd_pads and not tht_pads and not holes:
        fail(f"no pads or holes found in {lbr.name}:{package}")

    # Courtyard 0.25 mm outside the pad extents; silk outline just outside that.
    cx0, cx1 = min(xs) - 0.25, max(xs) + 0.25
    cy0, cy1 = min(ys) - 0.25, max(ys) + 0.25
    sx0, sy0, sx1, sy1 = cx0 - 0.15, cy0 - 0.15, cx1 + 0.15, cy1 + 0.15

    attr = "through_hole" if tht_pads else "smd"
    safe_descr = descr.replace('"', "'")
    lines = [
        f'(footprint "{name}"',
        "  (version 20221018)",
        '  (generator "make_libs")',
        '  (layer "F.Cu")',
        f'  (descr "{safe_descr}")',
        f"  (attr {attr})",
        f'  (fp_text reference "REF**" (at 0 {sy0 - 1:.3f} 0) (layer "F.SilkS")'
        "    (effects (font (size 1 1) (thickness 0.15))))",
        f'  (fp_text value "{name}" (at 0 {sy1 + 1:.3f} 0) (layer "F.Fab")'
        "    (effects (font (size 1 1) (thickness 0.15))))",
    ]

    # Courtyard rectangle
    lines.append(
        f"  (fp_rect (start {cx0:.3f} {cy0:.3f}) (end {cx1:.3f} {cy1:.3f})"
        '    (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))'
    )
    # Fabrication outline
    lines.append(
        f"  (fp_rect (start {cx0:.3f} {cy0:.3f}) (end {cx1:.3f} {cy1:.3f})"
        '    (stroke (width 0.1) (type solid)) (fill none) (layer "F.Fab"))'
    )
    # Silkscreen outline
    lines.append(
        f"  (fp_rect (start {sx0:.3f} {sy0:.3f}) (end {sx1:.3f} {sy1:.3f})"
        '    (stroke (width 0.12) (type solid)) (fill none) (layer "F.SilkS"))'
    )
    # Pin-1 marker placed outside the silk outline nearest pad "1" so it never
    # lands on an adjacent pad in fine-pitch vertical pin rows.
    all_numbered = [(n, x, y) for n, x, y, *_ in smd_pads] + [
        (n, x, y) for n, _sh, x, y, *_ in tht_pads
    ]
    p1 = next((p for p in all_numbered if p[0] == "1"), None)
    if p1 is None:
        log(f"  note: {name} has no pad \"1\" — no pin-1 silk marker drawn")
    else:
        mx = sx0 - 0.45 if abs(p1[1] - sx0) <= abs(p1[1] - sx1) else sx1 + 0.45
        my = p1[2]
        lines.append(
            f"  (fp_circle (center {mx:.3f} {my:.3f})"
            f" (end {mx + 0.2:.3f} {my:.3f})"
            '    (stroke (width 0.12) (type solid)) (fill solid) (layer "F.SilkS"))'
        )

    for num, x, y, dx, dy, emit_ang, corner, layers in smd_pads:
        at = f"{x:.4f} {y:.4f}" + (f" {emit_ang:g}" if emit_ang else "")
        shape, ratio = ("roundrect", f" (roundrect_rratio {corner:.4f})") if corner else ("rect", "")
        lines.append(
            f'  (pad "{num}" smd {shape} (at {at}) (size {dx:.4f} {dy:.4f})'
            f'    (layers {" ".join(layers)}){ratio})'
        )
    for num, shape, x, y, dx, dy, drill, emit_ang, open_mask in tht_pads:
        at = f"{x:.4f} {y:.4f}" + (f" {emit_ang:g}" if emit_ang else "")
        layers = '"*.Cu" "*.Mask"' if open_mask else '"*.Cu"'
        lines.append(
            f'  (pad "{num}" thru_hole {shape} (at {at}) (size {dx:.4f} {dy:.4f})'
            f' (drill {drill:.4f}) (layers {layers}))'
        )
    for x, y, drill in holes:
        lines.append(
            f'  (pad "" np_thru_hole circle (at {x:.4f} {y:.4f}) (size {drill:.4f} {drill:.4f})'
            f' (drill {drill:.4f}) (layers "*.Cu" "*.Mask"))'
        )
    for el in pkg:
        if (el.get("layer") or "") not in _EAGLE_BARE or el.tag not in _DRAWINGS:
            continue
        where, stays_out = _EAGLE_BARE[el.get("layer")]
        outlines = eagle_outline(el)
        if not outlines or _size(outlines[0]) < 1e-6:
            log(f"  note: {name}: the {el.tag} on layer {el.get('layer')} has no width, so it keeps nothing "
                f"free. Give it one, or draw the area in a copy of the footprint in vendor_dir")
        else:
            lines.append(
                f"  (zone (net 0) (net_name \"\") (layers {where}) (hatch edge 0.5)"
                " (connect_pads (clearance 0)) (min_thickness 0.25) (keepout "
                + " ".join(f"({k} {'not_' if k in stays_out.split() else ''}allowed)"
                           for k in ("tracks", "vias", "pads", "copperpour", "footprints"))
                + ") (fill (thermal_gap 0.5) (thermal_bridge_width 0.5))"
                + "".join(" (polygon (pts " + " ".join(f"(xy {x:.4f} {y:.4f})" for x, y in points) + "))"
                          for points in outlines) + ")")

    # tPlace, tKeepout and tDocu: the body as the maker drew it.
    body = [q for el in pkg if el.get("layer") in ("21", "39", "51") and el.tag in _DRAWINGS
            for points in eagle_outline(el) for q in points]
    over = max((cx0 - min(x for x, _y in body), max(x for x, _y in body) - cx1,
                cy0 - min(y for _x, y in body), max(y for _x, y in body) - cy1)) if body else 0.0
    if over > 0.25:
        log(f"  note: {name}: the maker draws the part up to {over:.2f} mm beyond the courtyard made "
            f"here, which goes by the pads. Keep others away in the floorplan, or draw the courtyard "
            f"in a copy of the footprint in vendor_dir")

    lines.append(")")
    return "\n".join(lines) + "\n"


def reject_legacy_dialect(path: Path) -> None:
    """Refuse a footprint written in the legacy `(module ...)` dialect.

    kct copies a footprint file verbatim into the board, and kicad_tools then
    cannot read a legacy-dialect one back — the part loads in KiCad and looks
    placed, while every pass that resolves a reference reports it missing
    ("refs not on board"). EasyEDA/JLC exports are the usual source. Convert
    it to a modern (footprint ...) block and vendor that instead.
    """
    head = path.read_text(encoding="utf-8-sig", errors="replace")[:4096].lstrip()
    if head.startswith("(module"):
        fail(
            f"{path}: legacy `(module ...)` footprint dialect. kct copies it into the "
            "board verbatim and kicad_tools then cannot resolve the reference. "
            "Convert it to a modern (footprint ...) block first."
        )


def footprint_candidates(root: Path, lib: str | None, name: str) -> list[Path]:
    """Every file in one search root that could be this footprint, best first."""
    return footprint_files(root, glob.escape(lib) if lib else "*", glob.escape(name))


def resolve_footprint(spec: str, roots: list[Path], own: Path) -> Path:
    """The file a footprint reference means. `own` is the library this pass
    writes, which is never a source: what is in it is about to be replaced."""
    lib, name = split_fp_ref(spec)
    for root in roots:
        hits = [p for p in footprint_candidates(root, lib, name)
                if p.resolve().parent != own.resolve()]
        if len({p.read_bytes() for p in hits}) > 1:
            listed = "\n    ".join(str(p) for p in hits)
            fail(
                f"{spec}: {len(hits)} different footprints of that name under {root}:\n"
                f"    {listed}\n"
                "  Qualify it as Library:Name in board.toml so the geometry is not a coin toss."
            )
        if hits:
            return hits[0]
    listed = ", ".join(str(r) for r in roots) or "(no search roots configured)"
    mine = (f". There is one in {own.name}, but this pass writes that folder new on every run. "
            f"Keep your own footprints in another folder, and name it in [libs] vendor_dir"
            if (own / f"{name}.kicad_mod").is_file() else "")
    fail(f"footprint not found: {spec} — searched {listed}{mine}")


def hole_source(cfg: dict, roots: list[Path], own: Path) -> Path:
    """The file for the mounting holes ([mounting_holes])."""
    given = (cfg.get("mounting_holes") or {}).get("footprint")
    if given:
        return resolve_footprint(str(given), roots, own)
    files = [p for root in roots for p in footprint_files(root, "*", "MountingHole_*")
             if p.resolve().parent != own.resolve()]
    hit = hole_footprint(cfg, files)
    if hit is None:
        have = sorted({m.group(1) for p in files
                       if (m := re.match(r"MountingHole_([\d.]+)mm", p.stem))}, key=float)
        fail(f"no footprint for a {float(cfg['mounting_holes']['diameter_mm']):g} mm mounting hole "
             f"— there are ones for {', '.join(have) or 'none'} mm. Draw it and put it in "
             f"[libs] vendor_dir, or name one in [mounting_holes] footprint")
    return hit


# =============================================================================
# main
# =============================================================================


def resolve_dirs(cfg_dir: Path, libs: dict, own: Path) -> list[Path]:
    """Search roots, highest priority first: vendor, stock, JLC cache."""

    def rel(p: str) -> Path:
        q = Path(p)
        return q if q.is_absolute() else (cfg_dir / q)

    def named(key: str, p: str) -> Path:
        """A folder board.toml names. Passed over when it is not there, a slip
        in vendor_dir gave the part KiCad's footprint of the same name."""
        if not rel(p).is_dir():
            fail(f"[libs] {key} names {p}, which is not there")
        return rel(p)

    roots: list[Path] = []
    if libs.get("vendor_dir"):
        roots.append(named("vendor_dir", libs["vendor_dir"]))

    configured = libs.get("footprint_dirs")
    if configured:
        roots += [named("footprint_dirs", p) for p in configured]
    else:
        env = os.environ.get("KICAD_FOOTPRINT_DIR")
        roots += [Path(p) for p in ([env] if env else []) + DEFAULT_FOOTPRINT_DIRS]

    if libs.get("jlc_cache_dir"):
        roots.append(rel(libs["jlc_cache_dir"]))

    for r in roots:
        if not r.is_dir():
            log(f"  note: search root does not exist, skipped: {r}")
        elif r.resolve() == own.resolve():
            fail(f"[libs]: {r.name} is the library this pass writes. It is made new on every run, "
                 f"and footprints of your own in it would be gone. Move them to another folder, "
                 f"and name that one in vendor_dir")
    return [r for r in roots if r.is_dir()]


def main() -> int:
    ap = pass_parser("make_libs", board=False, netlist=True)
    args = ap.parse_args()

    cfg = load_config(args.config)
    if not cfg:
        fail(f"{args.config}: config not found or empty")
    cfg_dir = Path(args.config).resolve().parent

    libs = cfg.get("libs") or {}
    lib_name = libs.get("name")
    if not lib_name:
        fail("board.toml needs [libs] name — the project library everything is vendored into")

    out_dir = Path(libs.get("out_dir", "."))
    if not out_dir.is_absolute():
        out_dir = cfg_dir / out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    sym_out = out_dir / f"{lib_name}.kicad_sym"
    fp_out = out_dir / f"{lib_name}.pretty"

    roots = resolve_dirs(cfg_dir, libs, fp_out)

    refs = sorted({ref for _net, ref, _pin in read_netlist(args.netlist)},
                  key=lambda r: (r[0], len(r), r))

    # --- what this board needs -------------------------------------------
    required: dict[str, list[str]] = {}  # footprint spec -> refs asking for it
    for ref in refs:
        spec = part_spec(cfg, ref)
        fp = spec.get("footprint")
        if not fp:
            fail(
                f"no footprint mapping for {ref} — add [parts.{ref}] footprint = \"...\" "
                "or a [[part_rules]] entry for its prefix"
            )
        required.setdefault(fp, []).append(ref)

    # Fiducials and other bare pads are not netlist objects, so nothing else
    # in the pipeline asks for their footprints.
    for fp in libs.get("extra_footprints") or []:
        required.setdefault(fp, []).append("(extra)")

    # --- validate and prepare everything BEFORE stripping existing outputs ---
    symbols = build_symbols(cfg, lib_name)

    vendor_dir = libs.get("vendor_dir")
    vendor_root = (
        (Path(vendor_dir) if Path(vendor_dir).is_absolute() else cfg_dir / vendor_dir)
        if vendor_dir
        else cfg_dir
    )
    eagle_outputs: dict[str, tuple[str, str]] = {}
    for job in libs.get("eagle") or []:
        for key in ("lbr", "package", "name"):
            if not job.get(key):
                fail(f"[[libs.eagle]] entry missing `{key}`")
        ename = str(job["name"])
        if ename in eagle_outputs:
            fail(f"[[libs.eagle]] duplicate footprint name {ename!r}")
        lbr = Path(job["lbr"])
        if not lbr.is_absolute():
            lbr = vendor_root / lbr
        text = eagle_package_to_kicad_mod(
            lbr, job["package"], ename, job.get("description", "")
        )
        eagle_outputs[ename] = (text, lbr.name)

    # Every source is read here, before the first file is written. Two source
    # libraries can carry one footprint name with different pad geometry: both
    # would be written to one file, and the survivor is whichever ran last.
    sources: dict[str, tuple[Path, bytes]] = {}

    def take(src: Path) -> None:
        reject_legacy_dialect(src)
        data = src.read_bytes()
        first = sources.setdefault(src.stem, (src, data))
        if first[1] != data:
            fail(f"two different footprints are called {src.stem}: {first[0]} and {src}. They "
                 f"cannot both be in one library; use one of them, or rename yours")

    for spec in sorted(required):
        if split_fp_ref(spec)[1] not in eagle_outputs:
            take(resolve_footprint(spec, roots, fp_out))
    holes = cfg.get("mounting_holes") or {}
    if holes and split_fp_ref(str(holes.get("footprint") or ""))[1] not in eagle_outputs:
        take(hole_source(cfg, roots, fp_out))

    # --- write, then remove what no longer belongs ---------------------------
    # The symbol library may be a hand-made one of the same name.
    ours = '(generator "create_symbol.py")'
    foreign = sym_out.exists() and ours not in sym_out.read_text(encoding="utf-8",
                                                                 errors="replace")[:400]
    if symbols and foreign:
        fail(f"{sym_out.name} was last written by another program, and this pass would replace "
             f"it with the [[libs.symbols]] of board.toml. If it is yours, give it another name "
             f"and refer to its symbols as Name:Symbol; if it is an edited copy of the generated "
             f"one, put the change in board.toml and delete it")
    fp_out.mkdir(exist_ok=True)
    if symbols:
        write_symbol_lib(sym_out, symbols)
    else:
        log("  symbols -> none declared ([[libs.symbols]] empty); stock symbols only")

    for ename, (text, lbr_name) in eagle_outputs.items():
        write_text_atomic(fp_out / f"{ename}.kicad_mod", text)
        log(f"  footprint -> {ename}.kicad_mod ({text.count('(pad ')} pads, from {lbr_name})")
    for name, (_src, data) in sources.items():
        (fp_out / f"{name}.kicad_mod").write_bytes(data)
    log(f"  footprints -> {len(sources)} vendored, {len(eagle_outputs)} generated")

    removed = 0
    if not symbols and sym_out.exists() and not foreign:
        sym_out.unlink()
        removed += 1
    for old in sorted(fp_out.glob("*.kicad_mod")):
        if old.stem in sources or old.stem in eagle_outputs:
            continue
        if any(footprint_candidates(r, None, old.stem) for r in roots):
            old.unlink()        # an earlier copy of a library footprint nothing asks for now
            removed += 1
        else:
            log(f"  note: {old.name} is in {fp_out.name} and in no library that is searched, so "
                f"it is left alone. If it is yours, keep it in [libs] vendor_dir")

    emit(
        "make_libs",
        library=lib_name,
        symbol_lib=str(sym_out) if symbols else None,
        symbols=len(symbols),
        footprint_lib=str(fp_out),
        footprints=len(sources) + len(eagle_outputs),
        vendored=sorted(sources),
        generated=sorted(eagle_outputs),
        refs=len(refs),
        stripped=removed,
        search_roots=[str(r) for r in roots],
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
