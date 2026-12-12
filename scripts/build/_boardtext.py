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

_TOKEN = re.compile(r'\(|\)|"(?:\\.|[^"\\])*"|[^\s()]+')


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
        else:
            stack[-1].append(t[1:-1].replace('\\"', '"') if t.startswith('"') else t)
    if len(stack) != 1 or not stack[0]:
        raise ValueError("unbalanced '(' in board file")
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
        pts = _first(g, "pts")
        return [(float(p[1]), float(p[2])) for p in kids(pts, "xy")] if pts else []
    if kind in ("fp_circle", "gr_circle"):
        c, e = _xy(_first(g, "center")), _xy(_first(g, "end"))
        if c and e:
            r = math.dist(c, e)
            return [(c[0] - r, c[1] - r), (c[0] + r, c[1] + r)]
    if kind in ("fp_arc", "gr_arc"):
        return [p for p in (_xy(_first(g, "start")), _xy(_first(g, "mid")),
                            _xy(_first(g, "end"))) if p]
    return []


def _layer_of(g: list) -> str:
    lay = _first(g, "layer")
    return lay[1] if lay and len(lay) > 1 else ""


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
    locked = _first(fp, "locked") is not None or "locked" in fp[1:4]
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
        through = "*.Cu" in layers or ("F.Cu" in layers and "B.Cu" in layers)
        part.pads.append(Pad(number=str(pad[1]), x=float(pat[1]), y=float(pat[2]),
                             w=w, h=h, net=str(net[-1]) if net and len(net) > 1 else "",
                             through=through))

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
            parts[part.ref] = part

    pts: list[tuple[float, float]] = []
    straight = 0
    edges = 0
    for g in tree:
        if isinstance(g, list) and g and str(g[0]).startswith("gr_") and _layer_of(g) == "Edge.Cuts":
            gp = _graphic_points(g)
            pts += gp
            edges += 1
            if g[0] == "gr_rect" or (g[0] == "gr_line" and len(gp) == 2
                                     and (abs(gp[0][0] - gp[1][0]) < 1e-6
                                          or abs(gp[0][1] - gp[1][1]) < 1e-6)):
                straight += 1
    if not pts:
        raise ValueError(f"{path}: no Edge.Cuts outline")
    outline = (min(p[0] for p in pts), min(p[1] for p in pts),
               max(p[0] for p in pts), max(p[1] for p in pts))
    # A rectangle drawn as one gr_rect or four axis-aligned lines on the bbox.
    on_bbox = all(abs(x - outline[0]) < 1e-6 or abs(x - outline[2]) < 1e-6
                  or abs(y - outline[1]) < 1e-6 or abs(y - outline[3]) < 1e-6 for x, y in pts)
    is_rect = straight == edges and on_bbox and edges in (1, 4)
    return Board(path=path, parts=parts, outline=outline, outline_is_rect=is_rect)


def track_ends(path: str | Path) -> dict[str, list[tuple[float, float]]]:
    """net -> every segment end and via position. For tests and reports."""
    tree = parse_sexp(Path(path).read_text(encoding="utf-8", errors="replace"))
    out: dict[str, list[tuple[float, float]]] = {}
    for seg in kids(tree, "segment") + kids(tree, "arc"):
        net = _first(seg, "net")
        name = str(net[-1]) if net else ""
        for key in ("start", "end"):
            p = _xy(_first(seg, key))
            if p:
                out.setdefault(name, []).append(p)
    for via in kids(tree, "via"):
        net = _first(via, "net")
        p = _xy(_first(via, "at"))
        if p:
            out.setdefault(str(net[-1]) if net else "", []).append(p)
    return out
