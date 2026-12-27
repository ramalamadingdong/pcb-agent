#!/usr/bin/env python3
"""Inject the mounting holes declared in board.toml.

board.toml always specified the holes, but nothing in the pipeline ever
created them — two revisions shipped with no way to bolt the board into an
enclosure.  Like the fiducials, holes are not netlist objects, so they are
injected as footprints from the vendored footprint library.

Unlike the fiducials this MUST run BEFORE the placement loop: the screw-head
courtyard is an obstacle the optimiser has to pack around, and the pour
clearance ring changes the copper.  The holes are injected `(locked yes)` and
their refs belong in the placement loop's anchor list (`kct placement fix
--strategy anchor` moves ANY part absent from that list, locked or not) —
`place.py` builds that list from the same board.toml section, via the
``hole_refs()`` helper below, so the two cannot drift.

Positions are BOARD-FRAME millimetres: origin at the board's BOTTOM-LEFT
corner of the Edge.Cuts outline, X right, Y UP — the same frame every other
coordinate in board.toml uses, and the frame ``scripts/validate_gerbers.py``
checks.  KiCad pages run Y DOWN, so they are converted on the way in; see
``_lib.board_frame``.  Keep them clear of any antenna keepout band: a steel
screw inside the band detunes the module antenna, which is exactly what the
band exists to prevent.

Idempotent: previously injected holes are stripped before adding, and every
value written (position, ref, uuid) is derived from board.toml, so a re-run
reproduces the file byte for byte.  This pass splices a complete block copied
from a library `.kicad_mod`; it never does coordinate arithmetic on existing
board geometry.

board.toml schema
-----------------
::

    [mounting_holes]
    count        = 4        # cross-checked against positions; the gerber
                            # checker counts holes in the drill file
    diameter_mm  = 3.2
    tolerance_mm = 0.05     # gerber checker only, unused here
    positions    = [[5.0, 12.0], [50.0, 12.0], [5.0, 85.0], [50.0, 85.0]]
                            # board-frame mm (bottom-left origin, Y up)
    ref_prefix   = "H"                  # optional, default "H" -> H1..Hn
    footprint    = "MountingHole_3.2mm" # optional, see hole_footprint()

No [mounting_holes] section at all means "this board has none": the pass
reports 0 placed and exits 0.  A section that declares holes but no
`positions` is a failure — the drill-file check downstream would fail anyway,
and it fails here with something you can act on.

Not ported: the source's per-hole rationale comments (which parts each hole
had to clear) are board-specific — keep them next to the coordinates in
board.toml.

--netlist is accepted for contract uniformity and unused.
"""

from __future__ import annotations

import re
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _boardtext  # noqa: E402
import _lib  # noqa: E402

NAME = "add_mounting_holes"


def hole_footprint(cfg: dict, files: list[Path]) -> Path | None:
    """The first of these footprint files that fits [mounting_holes]: the name
    given there, else `MountingHole_<d>mm`, else KiCad's name for a diameter
    that belongs to a screw, `MountingHole_3.2mm_M3`. The variants with a pad
    or a flat head have longer names and are never picked unasked.

    make_libs copies the file into the project library by this rule, and this
    pass finds it there by the same one.
    """
    mh = cfg.get("mounting_holes") or {}
    if mh.get("footprint"):
        names = [re.escape(str(mh["footprint"]).split(":")[-1])]
    elif mh.get("diameter_mm") is None:
        _lib.fail("[mounting_holes] needs diameter_mm (or an explicit footprint = ...)")
    else:
        plain = re.escape(f"MountingHole_{float(mh['diameter_mm']):g}mm")
        names = [plain, plain + r"_M[\d.]+"]
    return next((f for n in names for f in files if re.fullmatch(n, f.stem)), None)


def hole_refs(cfg: dict) -> list[str]:
    """Refs this pass will create, in order.  Imported by place.py so the
    anchor list and the injected holes cannot drift apart."""
    mh = cfg.get("mounting_holes") or {}
    prefix = str(mh.get("ref_prefix", "H"))
    n = len(mh.get("positions") or [])
    return [f"{prefix}{i}" for i in range(1, n + 1)]


def sites(cfg: dict) -> list[tuple[str, float, float]]:
    """(ref, board-frame x, board-frame y) for each declared hole.

    Board frame = origin at the outline's bottom-left corner, Y UP; the caller
    converts to KiCad page mm.  See ``_lib.board_frame``.
    """
    mh = cfg.get("mounting_holes") or {}
    positions = mh.get("positions")
    if positions is None:
        _lib.fail(
            "[mounting_holes] declares holes but no positions — add "
            "positions = [[x, y], ...] in board-frame mm. "
            "Nothing else in the pipeline emits mounting holes."
        )
    out: list[tuple[str, float, float]] = []
    for ref, p in zip(hole_refs(cfg), positions):
        if len(p) != 2:
            _lib.fail(f"[mounting_holes] positions entry for {ref} must be [x, y], got {p!r}")
        out.append((ref, float(p[0]), float(p[1])))
    want = mh.get("count")
    if want is not None and int(want) != len(out):
        _lib.fail(
            f"[mounting_holes] count = {int(want)} but positions lists {len(out)} — "
            "the gerber checker counts holes in the drill file and would fail on the mismatch"
        )
    return out


def board_bbox(pcb_text: str) -> tuple[float, float, float, float]:
    """Outline centerline bounding box, handling gr_line, gr_rect, gr_poly, gr_circle, gr_arc."""
    tree = _boardtext.parse_sexp(pcb_text)
    pts: list[tuple[float, float]] = []
    for g in tree:
        if isinstance(g, list) and g and str(g[0]).startswith("gr_") and _boardtext._layer_of(g) == "Edge.Cuts":
            pts += _boardtext._graphic_points(g)
    if not pts:
        _lib.fail("no Edge.Cuts outline found -- cannot place mounting holes")
    return (
        min(p[0] for p in pts),
        min(p[1] for p in pts),
        max(p[0] for p in pts),
        max(p[1] for p in pts),
    )


def _end_of_sexp(text: str, start: int) -> int:
    """Index just after the closing ')' matching text[start] == '(', respecting quotes."""
    depth = 0
    in_str = False
    esc = False
    k = start
    n = len(text)
    while k < n:
        ch = text[k]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return k + 1
        k += 1
    return n


def strip_existing(pcb_text: str, fp_name: str | None = None) -> tuple[str, int]:
    """Remove previously injected mounting-hole footprints (tab or space indented)."""
    if fp_name:
        pat = re.compile(r'^[ \t]+\(footprint\s+"' + re.escape(fp_name) + r'"', re.M)
    else:
        pat = re.compile(r'^[ \t]+\(footprint\s+"MountingHole_[^"]*"', re.M)
    out, removed = [], 0
    pos = 0
    while True:
        m = pat.search(pcb_text, pos)
        if not m:
            out.append(pcb_text[pos:])
            break
        out.append(pcb_text[pos : m.start()])
        paren = pcb_text.find("(", m.start())
        k = _end_of_sexp(pcb_text, paren)
        while k < len(pcb_text) and pcb_text[k] in "\r\n":
            k += 1
        pos = k
        removed += 1
    return "".join(out), removed


def main() -> int:
    ap = _lib.pass_parser(NAME)
    args = ap.parse_args()

    board = Path(args.board)
    if not board.exists():
        _lib.fail(f"{board} not found — run create-pcb first")
    cfg = _lib.load_config(args.config)

    if not cfg.get("mounting_holes"):
        text = board.read_text(encoding="utf-8")
        cleaned, removed = strip_existing(text)
        if removed:
            _lib.write_text_atomic(board, cleaned)
            _lib.assert_net_table(board)
            print(f"  stripped {removed} stale mounting hole(s)", file=sys.stderr)
        print("no [mounting_holes] section in board.toml — nothing to place", file=sys.stderr)
        _lib.emit(NAME, board=str(board), placed=0, stripped=removed, skipped="no [mounting_holes] section")
        return 0

    lib = _lib.footprint_lib(cfg, board, config_path=args.config)
    fp_file = hole_footprint(cfg, sorted(lib.glob("*.kicad_mod")))
    if fp_file is None:
        _lib.fail(f"{lib.name} has no footprint for the mounting holes -- run make_libs first")
    fp_name = fp_file.stem

    site_list = sites(cfg)
    board_name = str((cfg.get("board") or {}).get("name") or board.stem)

    text = board.read_text(encoding="utf-8")
    text, removed = strip_existing(text, fp_name)
    if removed:
        print(f"  stripped {removed} existing mounting hole(s)", file=sys.stderr)

    min_x, _, _, max_y = board_bbox(text)
    # config is board-frame (bottom-left, Y-up) — see _lib.board_frame.  This
    # pass has no pcbnew board object, so the frame comes from the same
    # Edge.Cuts scan above: bottom-left is (min x, MAX y) on a Y-down page.
    frame = (min_x, max_y)

    mod = fp_file.read_text(encoding="utf-8").rstrip()
    layer_re = re.compile(r'\(layer\s+"?F\.Cu"?\)')
    ref_prop_re = re.compile(r'(\(property\s+"Reference"\s+")[^"]*(")')
    ref_text_re = re.compile(r'(\(fp_text\s+reference\s+")[^"]*(")')
    uuid_re = re.compile(r'\(uuid\s+"[^"]*"\)')
    blocks = []
    for ref, bx, by in site_list:
        x, y = _lib.to_kicad_xy(frame, bx, by)
        # Re-mint every embedded child (uuid "...") deterministically per hole
        # so N instances never share duplicate child UUIDs.
        child_idx = 0

        def _next_uuid(_m: re.Match) -> str:
            nonlocal child_idx
            child_idx += 1
            return f'(uuid "{uuid.uuid5(uuid.NAMESPACE_DNS, f"{board_name}-{ref}-child-{child_idx}")}")'

        b = uuid_re.sub(_next_uuid, mod)
        b, n_layer = layer_re.subn(
            f'(locked yes)\n\t(layer "F.Cu")\n\t(uuid "{uuid.uuid5(uuid.NAMESPACE_DNS, f"{board_name}-{ref}")}")'
            f"\n\t(at {x} {y})",
            b,
            count=1,
        )
        if not n_layer:
            _lib.fail(f"{fp_file}: could not locate (layer \"F.Cu\") to splice hole pose")
        b, n_ref = ref_prop_re.subn(rf"\g<1>{ref}\g<2>", b, count=1)
        if not n_ref:
            b, n_ref = ref_text_re.subn(rf"\g<1>{ref}\g<2>", b, count=1)
        if not n_ref:
            _lib.fail(f"{fp_file}: could not locate Reference property/fp_text to set {ref}")
        blocks.append("\n".join("\t" + ln if ln.strip() else ln for ln in b.splitlines()))

    stripped = text.rstrip()
    if not stripped.endswith(")"):
        _lib.fail("unexpected board file tail -- refusing to edit")
    head = stripped[: stripped.rfind(")")]
    if head and not head.endswith("\n"):
        head += "\n"
    new = head + "\n".join(blocks) + "\n)\n"
    _lib.write_text_atomic(board, new)
    nets = _lib.assert_net_table(board)

    for ref, bx, by in site_list:
        kx, ky = _lib.to_kicad_xy(frame, bx, by)
        print(
            f"  {ref}: board-frame ({bx:.1f}, {by:.1f})  KiCad ({kx:.1f}, {ky:.1f})",
            file=sys.stderr,
        )
    dia = (cfg.get("mounting_holes") or {}).get("diameter_mm")
    print(
        f"Placed {len(site_list)} mounting holes "
        f"(Ø{dia} mm NPTH, locked; copper clearance comes from {fp_name})",
        file=sys.stderr,
    )

    _lib.emit(
        NAME,
        board=str(board),
        placed=len(site_list),
        stripped=removed,
        footprint=fp_name,
        refs=[r for r, _, _ in site_list],
        # The board-frame origin in KiCad page mm: the outline's bottom-left.
        origin_mm=[round(frame[0], 3), round(frame[1], 3)],
        nets=nets,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
