"""Read what placement needs out of a .kicad_pcb, as text. No pcbnew, no kct.

The placement score and the placer (score_placement.py, autoplace.py) only
READ the board: where each footprint is, where its pads are and which net
each carries, how big its courtyard is, and where the outline is. That is
all in the file, so they run on any machine and in a fraction of a second,
which is the point: a placement can be judged without building, exporting
and routing it.

Coordinates here are KiCad page millimetres (Y down), as in the file.
`Board.frame` converts to and from board.toml's frame (see _lib.board_frame).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path

import _geom

_TOKEN = re.compile(r'\(|\)|"(?:\\.|[^"\\])*"|[^\s()]+')
_UNESCAPE_RE = re.compile(r'\\(.)')
_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}


def _unescape(tok: str) -> str:
    if len(tok) < 2 or not tok.endswith('"'):
        raise ValueError(f"unclosed string literal in board file: {tok[:40]!r}")
    return _UNESCAPE_RE.sub(lambda m: _ESCAPES.get(m.group(1), m.group(1)), tok[1:-1])


def parse_sexp(text: str) -> list:
    """A .kicad_pcb as nested lists; quoted strings lose their quotes."""
    stack: list[list] = [[]]
    for m in _TOKEN.finditer(text):
        t = m.group(0)
        if t == "(":
            node: list = []
            stack[-1].append(node)
            stack.append(node)
        elif t == ")":
            if len(stack) == 1:
                raise ValueError("unbalanced ')' in board file")
            stack.pop()
        elif t.startswith('"'):
            stack[-1].append(_unescape(t))
        else:
            stack[-1].append(t)
    if len(stack) != 1 or len(stack[0]) != 1:
        raise ValueError("unbalanced '(' or trailing tokens in board file")
    return stack[0][0]


def kids(node: list, name: str) -> list[list]:
    return [c for c in node if isinstance(c, list) and c and c[0] == name]


def _first(node: list, name: str) -> list | None:
    for c in node:
        if isinstance(c, list) and c and c[0] == name:
            return c
    return None


def _xy(node: list | None) -> tuple[float, float] | None:
    return (float(node[1]), float(node[2])) if node and len(node) >= 3 else None


@dataclass
class Pad:
    number: str
    x: float            # footprint-local, mm
    y: float
    w: float            # extent along local x / local y, pad rotation applied
    h: float
    net: str            # "" when the pad carries no net
    through: bool       # on every copper layer (a through-hole pad)
    custom: bool = False  # drawn copper: w and h are only its anchor's
    # The box round a custom pad's copper, footprint-local: centre, width, height.
    drawn: tuple[float, float, float, float] | None = None
    peg_mm: float = 0.0   # an unplated hole: its drill, else 0
    copper: bool = True   # carries copper: not a peg, not a paste opening
    hole: tuple[float, float] | None = None     # a plated hole: width, length


@dataclass
class Part:
    ref: str
    footprint: str
    x: float            # KiCad page mm
    y: float
    rot: float          # degrees, KiCad sense
    back: bool          # on B.Cu
    locked: bool
    pads: list[Pad] = field(default_factory=list)
    # courtyard in footprint-local mm (x1, y1, x2, y2); pad extents + margin
    # when the footprint draws none
    courtyard: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    has_courtyard: bool = False

    @property
    def through(self) -> bool:
        return any(p.through for p in self.pads)


@dataclass
class Board:
    path: Path
    parts: dict[str, Part]
    outline: tuple[float, float, float, float]      # x1, y1, x2, y2 page mm
    outline_is_rect: bool
    copper: list[str] = field(default_factory=list)  # F.Cu, In1.Cu .. B.Cu

    def to_page(self, bx: float, by: float) -> tuple[float, float]:
        """board.toml frame (bottom-left origin, Y up) -> page mm."""
        return self.outline[0] + bx, self.outline[3] - by

    def to_frame(self, x: float, y: float) -> tuple[float, float]:
        return x - self.outline[0], self.outline[3] - y


def local_to_page(x: float, y: float, rot: float, lx: float, ly: float) -> tuple[float, float]:
    """A footprint-local point on the page, for a footprint at (x, y, rot).

    KiCad's sense: positive rotation is counter-clockwise ON SCREEN, and the
    page runs Y down, so the matrix is the transpose of the textbook one.
    test_placement.py holds this to the example's routed board: every routed
    pad must have a track end or via on it where this says the pad is.
    """
    t = math.radians(rot)
    c, s = math.cos(t), math.sin(t)
    return x + lx * c + ly * s, y - lx * s + ly * c


_COURTYARD_PAD_MARGIN = 0.25


def _graphic_points(g: list) -> list[tuple[float, float]]:
    kind = g[0]
    if kind in ("fp_line", "fp_rect", "gr_line", "gr_rect"):
        return [p for p in (_xy(_first(g, "start")), _xy(_first(g, "end"))) if p]
    if kind in ("fp_poly", "gr_poly"):
        pts_node = _first(g, "pts")
        if not pts_node:
            return []
        out: list[tuple[float, float]] = []
        for c in pts_node[1:]:
            if not isinstance(c, list) or not c:
                continue
            if c[0] == "xy" and len(c) >= 3:
                out.append((float(c[1]), float(c[2])))
            elif c[0] == "arc":
                s, m, e = _xy(_first(c, "start")), _xy(_first(c, "mid")), _xy(_first(c, "end"))
                if s and m and e:
                    out.extend(_geom.arc_points(s, m, e, 0.05))
        return out
    if kind in ("fp_circle", "gr_circle"):
        c, e = _xy(_first(g, "center")), _xy(_first(g, "end"))
        if c and e:
            r = math.dist(c, e)
            return [(c[0] - r, c[1] - r), (c[0] + r, c[1] + r)]
    if kind in ("fp_arc", "gr_arc"):
        s, m, e = _xy(_first(g, "start")), _xy(_first(g, "mid")), _xy(_first(g, "end"))
        if s and m and e:
            return _geom.arc_points(s, m, e, 0.05)
        return [p for p in (s, m, e) if p]
    return []


def _layer_of(g: list) -> str:
    lay = _first(g, "layer")
    return lay[1] if lay and len(lay) > 1 else ""


def _custom_box(pad: list, x: float, y: float, w: float, h: float,
                deg: float) -> tuple[float, float, float, float]:
    """The box round a custom pad in the footprint, as centre, width and height:
    its anchor and every drawn primitive, turned by the pad's angle there."""
    t = math.radians(deg)
    cs, sn = math.cos(t), math.sin(t)
    xs, ys = [x - w / 2, x + w / 2], [y - h / 2, y + h / 2]
    for g in (_first(pad, "primitives") or [])[1:]:
        if not isinstance(g, list) or not g:
            continue
        wn = _first(g, "width")
        half = (float(wn[1]) if wn and len(wn) > 1 else 0.0) / 2.0
        points = _graphic_points(g)
        if g[0] in ("gr_rect", "gr_circle") and len(points) == 2:       # two corners of its box
            (x1, y1), (x2, y2) = points
            points = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
            if g[0] == "gr_circle":
                points, half = [((x1 + x2) / 2, (y1 + y2) / 2)], half + (x2 - x1) / 2
        for px, py in points:
            gx, gy = x + px * cs + py * sn, y - px * sn + py * cs      # page Y runs down
            xs += [gx - half, gx + half]
            ys += [gy - half, gy + half]
    return (min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0, max(xs) - min(xs), max(ys) - min(ys)


def _part(fp: list) -> Part | None:
    ref = ""
    for p in kids(fp, "property"):
        if len(p) > 2 and p[1] == "Reference":
            ref = p[2]
    if not ref:                                   # KiCad <= 7: (fp_text reference "R1" ...)
        for t in kids(fp, "fp_text"):
            if len(t) > 2 and t[1] == "reference":
                ref = t[2]
    at = _first(fp, "at")
    if not ref or at is None:
        return None
    rot = float(at[3]) if len(at) > 3 else 0.0
    layer = _layer_of(fp)
    lk = _first(fp, "locked")
    # KiCad <= 7: bare token `locked` after footprint name (index >= 2) or `(locked)`.
    # KiCad 8+: `(locked yes)` / `(locked no)`.
    locked = ((lk is not None and (len(lk) == 1 or lk[1] == "yes"))
              or "locked" in fp[2:4])
    part = Part(ref=ref, footprint=str(fp[1]), x=float(at[1]), y=float(at[2]),
                rot=rot, back=layer.startswith("B."), locked=locked)

    for pad in kids(fp, "pad"):
        pat = _first(pad, "at")
        size = _first(pad, "size")
        if pat is None or size is None:
            continue
        w, h = float(size[1]), float(size[2])
        # The pad's (at ... angle) is ABSOLUTE: it already includes the
        # footprint's rotation. Its angle in the footprint is the difference.
        pad_rot = (float(pat[3]) if len(pat) > 3 else 0.0) - rot
        if round(pad_rot) % 180 == 90:
            w, h = h, w
        elif round(pad_rot) % 90 != 0:            # any other angle: its bounding box
            t = math.radians(pad_rot)
            w, h = (abs(w * math.cos(t)) + abs(h * math.sin(t)),
                    abs(w * math.sin(t)) + abs(h * math.cos(t)))
        net = _first(pad, "net")
        layers = _first(pad, "layers") or []
        pad_type = str(pad[2]) if len(pad) > 2 else ""
        through = (pad_type in ("thru_hole", "np_thru_hole")
                   or "*.Cu" in layers or "F&B.Cu" in layers
                   or ("F.Cu" in layers and "B.Cu" in layers))
        custom = "custom" in pad[3:4]
        px, py = float(pat[1]), float(pat[2])
        drill = [float(v) for v in (_first(pad, "drill") or [])[1:]
                 if isinstance(v, str) and v.replace(".", "", 1).isdigit()]
        peg = (drill[0] if drill else w) if pad_type == "np_thru_hole" else 0.0
        part.pads.append(Pad(number=str(pad[1]), x=px, y=py,
                             w=w, h=h, net=str(net[-1]) if net and len(net) > 1 else "",
                             through=through, custom=custom, peg_mm=peg,
                             hole=(min(drill), max(drill)) if drill and pad_type == "thru_hole" else None,
                             copper=(pad_type != "np_thru_hole"
                                     and any(str(n).endswith(".Cu") for n in layers[1:])),
                             drawn=_custom_box(pad, px, py, w, h, pad_rot) if custom else None))

    pts: list[tuple[float, float]] = []
    for g in fp:
        if isinstance(g, list) and g and str(g[0]).startswith("fp_") and _layer_of(g).endswith(".CrtYd"):
            pts += _graphic_points(g)
    if pts:
        part.has_courtyard = True
    else:
        m = _COURTYARD_PAD_MARGIN
        for p in part.pads:
            pts += [(p.x - p.w / 2 - m, p.y - p.h / 2 - m), (p.x + p.w / 2 + m, p.y + p.h / 2 + m)]
    if pts:
        part.courtyard = (min(p[0] for p in pts), min(p[1] for p in pts),
                          max(p[0] for p in pts), max(p[1] for p in pts))
    return part


def load_board(path: str | Path) -> Board:
    path = Path(path)
    tree = parse_sexp(path.read_text(encoding="utf-8", errors="replace"))
    if not tree or tree[0] != "kicad_pcb":
        raise ValueError(f"{path}: not a .kicad_pcb")
    parts: dict[str, Part] = {}
    for fp in kids(tree, "footprint") + kids(tree, "module"):
        part = _part(fp)
        if part is not None:
            ref = part.ref
            if ref in parts:
                # Never silently overwrite an existing part (e.g., duplicate
                # unannotated logos/fiducials), or it vanishes from collisions.
                n = 2
                while f"{ref}#{n}" in parts:
                    n += 1
                ref = f"{ref}#{n}"
                part.ref = ref
            parts[ref] = part

    pts: list[tuple[float, float]] = []
    straight = 0
    edges = 0
    rect_like = False
    for g in tree:
        if isinstance(g, list) and g and str(g[0]).startswith("gr_") and _layer_of(g) == "Edge.Cuts":
            gp = _graphic_points(g)
            pts += gp
            edges += 1
            if g[0] == "gr_rect":
                straight += 1
                rect_like = True
            elif g[0] == "gr_line" and len(gp) == 2 and (
                abs(gp[0][0] - gp[1][0]) < 1e-6 or abs(gp[0][1] - gp[1][1]) < 1e-6
            ):
                straight += 1
            elif g[0] == "gr_poly" and len(gp) in (4, 5):
                # Closed 4-corner axis-aligned polygon
                verts = gp[:-1] if len(gp) == 5 and gp[0] == gp[-1] else gp
                if len(verts) == 4 and all(
                    abs(verts[i][0] - verts[(i + 1) % 4][0]) < 1e-6
                    or abs(verts[i][1] - verts[(i + 1) % 4][1]) < 1e-6
                    for i in range(4)
                ):
                    straight += 1
                    rect_like = True
    if not pts:
        raise ValueError(f"{path}: no Edge.Cuts outline")
    outline = (min(p[0] for p in pts), min(p[1] for p in pts),
               max(p[0] for p in pts), max(p[1] for p in pts))
    # A rectangle drawn as one gr_rect/4-corner gr_poly or four axis-aligned lines on the bbox.
    corners = {(round(outline[0], 4), round(outline[1], 4)),
               (round(outline[2], 4), round(outline[1], 4)),
               (round(outline[2], 4), round(outline[3], 4)),
               (round(outline[0], 4), round(outline[3], 4))}
    if edges == 1 and rect_like:
        is_rect = straight == 1
    elif edges == 4 and straight == 4:
        seen_pts = {(round(x, 4), round(y, 4)) for x, y in pts}
        is_rect = seen_pts == corners
    else:
        is_rect = False
    copper = [str(ly[1]) for ly in _first(tree, "layers") or []
              if isinstance(ly, list) and len(ly) > 1 and str(ly[1]).endswith(".Cu")]
    return Board(path=path, parts=parts, outline=outline, outline_is_rect=is_rect, copper=copper)


def symbol_pins(path: str | Path) -> dict[str, tuple[str, dict[str, str]]]:
    """{ref: (its symbol's library, {pin number: pin name})} of a .kicad_sch, from
    the symbols it was drawn with. {} when there is no such file."""
    if not Path(path).is_file():
        return {}
    tree = parse_sexp(Path(path).read_text(encoding="utf-8", errors="replace"))

    def pins(node: list) -> dict[str, str]:
        """Its own and those of its units."""
        out = {str(num[1]): str(name[1]) for num, name in (
            (_first(p, "number"), _first(p, "name")) for p in kids(node, "pin")) if num and name}
        for unit in kids(node, "symbol"):
            out.update(pins(unit))
        return out

    drawn = {str(s[1]): pins(s) for s in kids(_first(tree, "lib_symbols") or [], "symbol")}
    out: dict[str, tuple[str, dict[str, str]]] = {}
    for s in kids(tree, "symbol"):
        ref = next((str(p[2]) for p in kids(s, "property") if len(p) > 2 and p[1] == "Reference"), "")
        lib = _first(s, "lib_id")
        if ref and lib:
            out.setdefault(ref, (str(lib[1]).partition(":")[0], {}))[1].update(drawn.get(str(lib[1]), {}))
    return out


def track_ends(path: str | Path) -> dict[str, list[tuple[float, float]]]:
    """net -> every segment end and via position. For tests and reports."""
    tree = parse_sexp(Path(path).read_text(encoding="utf-8", errors="replace"))
    # KiCad <= 9 stores numeric net IDs on segments/vias (`(net 3)`) while
    # pads carry `(net 3 "GND")`. Resolve through the top-level net table.
    net_by_id = {str(n[1]): str(n[2]) for n in kids(tree, "net") if len(n) >= 3}

    def net_name(item: list) -> str:
        net = _first(item, "net")
        if not net or len(net) < 2:
            return ""
        raw = str(net[-1])
        return net_by_id.get(raw, raw)

    out: dict[str, list[tuple[float, float]]] = {}
    for seg in kids(tree, "segment") + kids(tree, "arc"):
        name = net_name(seg)
        for key in ("start", "end"):
            p = _xy(_first(seg, key))
            if p:
                out.setdefault(name, []).append(p)
    for via in kids(tree, "via"):
        p = _xy(_first(via, "at"))
        if p:
            out.setdefault(net_name(via), []).append(p)
    return out


_UUID_RE = re.compile(r'\(uuid "?([0-9a-fA-F-]{36})"?\)')


def unique_uuids(text: str, seed: str) -> tuple[str, int]:
    """Give every repeated (uuid ...) in a board its own id; the first keeps it.

    A library footprint that carries uuids on its pads (one saved out of a
    board, or written by an import tool) is copied as it is for every part
    made from it, so all those parts share pad ids. Measured on a large
    board: 227 ids shared, one of them by 21 test points. KiCad looks items
    up by id: its DRC report then names the wrong pad, and an exclusion
    keyed by id can land on a different part.

    Deterministic (uuid5 of seed, old id and occurrence), so a rebuild writes
    the same file, and a second run changes nothing."""
    import uuid as _uuid
    seen: dict[str, int] = {}
    changed = 0

    def sub(m: re.Match) -> str:
        nonlocal changed
        old = m.group(1).lower()
        n = seen.get(old, 0)
        seen[old] = n + 1
        if n == 0:
            return m.group(0)
        changed += 1
        return f'(uuid "{_uuid.uuid5(_uuid.NAMESPACE_URL, f"{seed}/{old}/{n}")}")'
    return _UUID_RE.sub(sub, text), changed
