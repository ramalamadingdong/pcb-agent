#!/usr/bin/env python3
"""
Restore footprint-local pad coordinates after `kct optimize-placement`.

BUG THIS WORKS AROUND
---------------------
`kct optimize-placement` writes ABSOLUTE board coordinates into each footprint's
FOOTPRINT-LOCAL ``(pad ... (at x y))`` node.  KiCad interprets those as offsets
from the footprint origin, so every pad lands far from where it belongs, and
both pads of a two-pad passive collapse onto the *same* point:

    after create-pcb        C17 pads: [('1', '-0.775', '0'), ('2', '0.775', '0')]   correct
    after optimize-placement C17 pads: [('1', '142.598061', '92.091833'),
                                        ('2', '142.598061', '92.091833')]           corrupt

kicad-tools' own Pad model documents the invariant it breaks: "``position`` is
stored footprint-local and must be rotated by ``footprint.rotation`` to reach
board coordinates".  Assigning an absolute value mirrors straight through
``Pad.__setattr__`` into the S-expression, so ``PCB.save`` writes it out.

Consequences on a board that has been through the optimiser:
  * ~200 DRC `shorting_items`, one per two-pad passive, pads stacked
  * hundreds of bogus `clearance` violations
  * the autorouter cannot escape ANY pad, because the pad geometry it is
    routing to is fiction

This pass rewrites every pad's ``(at ...)`` from the footprint library that pad
came from, which is the authoritative source.  A board pad is paired with its
library pad by what it is (number, type, shape, size, layers, drill, drawn
outline) and never
by its place in the file: see pair_pads().  Placement (the footprint's own
``(at ...)``) is untouched -- that part of the optimiser's output is correct.

Run immediately after any `kct optimize-placement` / `kct placement fix` cycle.
`place.py` does exactly that, every round.

Idempotent: every pad is rewritten from the library, so a second run over a
repaired board writes the same bytes and reports 0 repaired footprints.

board.toml schema
-----------------
::

    [project]
    footprint_lib = "myboard.pretty"   # optional, see footprint_lib()

--netlist is accepted for contract uniformity and unused.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _lib  # noqa: E402

NAME = "repair_pads"

PAD_AT = re.compile(r'(\(pad\s+"[^"]*"[\s\S]{0,400}?\(at\s+)([-\d.]+\s+[-\d.]+(?:\s+[-\d.]+)?)(\s*\))')


def footprint_lib(cfg: dict, board: Path, config_path: str | Path | None = None) -> Path:
    return _lib.footprint_lib(cfg, board, config_path=config_path)


def sexp_blocks(text: str, token: str):
    """Yield (start, end) spans of every `(token ...)` block, respecting quoted strings."""
    i = 0
    n = len(text)
    while True:
        j = text.find(f"({token} ", i)
        if j < 0:
            return
        depth = 0
        in_str = False
        esc = False
        k = j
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
                        k += 1
                        break
            k += 1
        yield j, k
        i = k


def _drawn(blk: str) -> tuple:
    """The outline of a custom pad, as rounded coordinates; () for any other.
    Its (size ...) is only the anchor's, so two custom pads of one size may be
    different copper or paste."""
    i = blk.find("(primitives")
    if i < 0:
        return ()
    # Sorted, and an arc's two ends not told apart: a KiCad save may write the
    # same arc from its other end.
    pts = re.findall(r'\((xy|start|mid|end|center)\s+([-\d.]+)\s+([-\d.]+)\)', blk[i:])
    return tuple(sorted(("end" if k == "start" else k, round(float(x), 3) + 0.0,
                         round(float(y), 3) + 0.0) for k, x, y in pts))


def _pad_keys(text: str) -> list[tuple[tuple, tuple, tuple]]:
    """One entry per pad of a footprint body, in file order: three keys, from
    the most to the least particular, that say which pad it is without using
    where it is (the position is the thing under repair). Every key carries
    the drawn outline: pads that differ in it are never interchangeable."""
    out = []
    for s, e in sexp_blocks(text, "pad"):
        blk = text[s:e]
        head = re.match(r'\(pad\s+"([^"]*)"\s+(\S+)\s+(\S+)', blk)
        if not head:
            out.append((("?", s), ("?", s), ("?", s)))
            continue
        drawn = _drawn(blk)
        num, kind, shape = head.groups()
        size_m = re.search(r'\(size\s+([-\d.]+)\s+([-\d.]+)\)', blk)
        size = (round(float(size_m.group(1)), 4), round(float(size_m.group(2)), 4)) if size_m else ()
        lay_m = re.search(r'\(layers\s+([^)]*)\)', blk)
        layers = tuple(sorted(a or b for a, b in re.findall(r'"([^"]+)"|(\S+)', lay_m.group(1)))) if lay_m else ()
        drill_m = re.search(r'\(drill\s+([^)]*)\)', blk)
        drill = " ".join(drill_m.group(1).split()) if drill_m else ""
        out.append(((num, kind, shape, size, layers, drill, drawn), (num, size, drawn), (num, drawn)))
    return out


def pair_pads(board_fp: str, lib_fp: str) -> list[int] | None:
    """For each pad of the board footprint, in file order, the index of the
    library pad it is.

    Pads are paired by what they are (number, type, shape, size, layers,
    drill, drawn outline), never by their place in the file. KiCad writes a footprint's
    pads sorted, unnumbered ones first, and a library lists them in drawing
    order, so once any KiCad save has touched the board the two orders differ
    on every footprint that has unnumbered pads (paste apertures, thermal
    vias). Pairing by index then hands each pad the position of a different
    pad: the board is self-consistent, passes every check that reads only
    the board, and has copper on the wrong pins.

    Pads that share a key are interchangeable (same number, so same net, and
    same copper), and take the library's positions for that key in order.
    Returns None when no key pairs every pad one to one.
    """
    bk, lk = _pad_keys(board_fp), _pad_keys(lib_fp)
    if len(bk) != len(lk):
        return None
    for level in range(3):
        slots: dict[tuple, list[int]] = {}
        for i, k in enumerate(lk):
            slots.setdefault(k[level], []).append(i)
        want: dict[tuple, int] = {}
        for k in bk:
            want[k[level]] = want.get(k[level], 0) + 1
        if {k: len(v) for k, v in slots.items()} != want:
            continue
        taken: dict[tuple, int] = {}
        order = []
        for k in bk:
            n = taken.get(k[level], 0)
            taken[k[level]] = n + 1
            order.append(slots[k[level]][n])
        return order
    return None


def library_footprint(lib: Path, fp_name: str) -> str | None:
    path = lib / f"{fp_name.split(':')[-1]}.kicad_mod"
    if not path.exists():
        return None
    return path.read_text(encoding="utf-8")


def library_pad_coords(lib_text: str) -> list[str | None]:
    """The `(at ...)` payload of every library pad, in file order."""
    out: list[str | None] = []
    for s, e in sexp_blocks(lib_text, "pad"):
        m = PAD_AT.search(lib_text[s:e])
        out.append(m.group(2) if m else None)
    return out


def main() -> int:
    ap = _lib.pass_parser(NAME)
    args = ap.parse_args()

    board = Path(args.board)
    if not board.exists():
        _lib.fail(f"{board} not found")
    cfg = _lib.load_config(args.config)
    lib = footprint_lib(cfg, board, config_path=args.config)
    if not lib.exists():
        _lib.fail(f"missing footprint library {lib} -- run make_libs first")

    text = board.read_text(encoding="utf-8")

    out: list[str] = []
    cursor = 0
    repaired = fps = skipped = 0
    unpaired: list[str] = []

    for start, end in sexp_blocks(text, "footprint"):
        out.append(text[cursor:start])
        block = text[start:end]
        cursor = end
        fps += 1

        name_m = re.match(r'\(footprint\s+"([^"]+)"', block)
        lib_text = library_footprint(lib, name_m.group(1)) if name_m else None
        coords = library_pad_coords(lib_text) if lib_text else None
        if not coords:
            skipped += 1
            out.append(block)
            continue
        order = pair_pads(block, lib_text)
        if order is None:
            ref_m = re.search(r'\(property\s+"Reference"\s+"([^"]*)"', block)
            unpaired.append(f"{ref_m.group(1) if ref_m else '?'} ({name_m.group(1)})")
            out.append(block)
            continue

        changed = 0

        # Pad angles in the board file are stored as footprint rotation + pad-local
        # rotation.  The library is the unrotated frame, so its angle term must be
        # offset by this footprint's own rotation or a rotated footprint's pads
        # come out axis-aligned (adjacent pads on a rotated fine-pitch connector
        # short at 1.1 mm pitch). Match BOTH tabs and spaces: kct serialises
        # with space indentation, and matching `\t+` alone left fp_rot = 0.0
        # and stripped every rotated pad angle.
        fp_rot = 0.0
        rot_m = re.search(
            r'\(footprint\s+"[^"]+"[\s\S]{0,600}?\n[ \t]+\(at\s+'
            r'[-\d.]+\s+[-\d.]+(?:\s+([-\d.]+))?\)',
            block,
        )
        if rot_m and rot_m.group(1):
            fp_rot = float(rot_m.group(1))

        def sub(m: re.Match, want: str) -> str:
            nonlocal changed
            parts = want.split()
            lib_ang = float(parts[2]) if len(parts) > 2 else 0.0
            ang = (lib_ang + fp_rot) % 360
            want_out = f"{parts[0]} {parts[1]}" + (f" {ang:g}" if ang else "")
            if m.group(2).split() != want_out.split():
                changed += 1
            return m.group(1) + want_out + m.group(3)

        pieces: list[str] = []
        at = 0
        for n, (ps, pe) in enumerate(sexp_blocks(block, "pad")):
            pieces.append(block[at:ps])
            pad = block[ps:pe]
            want = coords[order[n]]
            if want is not None:
                pad = PAD_AT.sub(lambda m, w=want: sub(m, w), pad, count=1)
            pieces.append(pad)
            at = pe
        pieces.append(block[at:])
        block = "".join(pieces)
        if changed:
            repaired += 1
        out.append(block)

    out.append(text[cursor:])
    if unpaired:
        # Nothing is written. A pad that cannot be told apart from the
        # library's is not given a position on a guess.
        _lib.fail(
            f"repair_pads: {len(unpaired)} footprint(s) whose pads do not pair with "
            f"the library's by number, size and layers: {', '.join(unpaired[:12])}. "
            f"The board footprint and {lib.name} disagree about which pads exist; "
            f"rebuild the library or the board.")
    # newline="" so the write cannot re-encode line endings. Without it a
    # Windows run turns every LF in the board into CRLF while the mounting-hole
    # pass turns them back, and neither is ever byte-stable.
    _lib.write_text_atomic(board, "".join(out))
    nets = _lib.assert_net_table(board)

    print(
        f"Pad repair: {repaired}/{fps} footprints had corrupt pad coordinates restored",
        file=sys.stderr,
    )
    if skipped:
        print(f"  ({skipped} footprint(s) not found in {lib.name}, left untouched)", file=sys.stderr)

    _lib.emit(
        NAME,
        board=str(board),
        footprints=fps,
        repaired=repaired,
        skipped=skipped,
        library=str(lib),
        nets=nets,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
