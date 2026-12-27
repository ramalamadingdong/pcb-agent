#!/usr/bin/env python3
"""Is every pad on the board the pad its footprint library says it is?
And is each area a part keeps free of copper where the part is?

WHY
---
A pad of the wrong size or shape breaks no rule. It is on the right net, the
tracks reach it, the clearances around it are larger if anything, and DRC,
the gerber checks and the netlist all pass; the part then solders badly or
not at all. KiCad can compare a board with its library, but only when the
board's footprints name a library its project lists. The ones this pipeline
writes do not, so that comparison never ran.

This loads each part's .kicad_mod, puts it where the part is (side, position,
rotation) and compares pad by pad: number, type, position, size, shape,
layers, drill, and the margins that say how much wider or narrower than the
pad its mask opening and its paste are. Each board pad must have one library
pad equal to it, and the other way round. The areas without copper that some
footprints bring (under an antenna, under a bare shell) are compared the same
way: one that stayed behind when its part was placed keeps copper out of
nothing, and no other check says so.

A pad that says nothing about its mask and paste gets the board's own margins,
KiCad's Board Setup. One number there changes every opening on the board, so
it has to be what [build] in board.toml says.

It proves the board matches the library. Whether the library matches the part
is a different question: the pad sizes are held against the fab's own
footprint by assembly_check.py.

Writes nothing.

board.toml schema
-----------------
::

    [[lands.accept]]                # a part whose pads differ on purpose
    ref    = "U3"
    reason = "thermal pad enlarged by a hook, datasheet p.12"

A footprint that is no part of netlist.csv (the generated fiducials, a logo a
hook added) may have no .kicad_mod in the library, and is listed as not
compared. A part with none fails: "0 pads compared" used to be a pass.
Exit 0, or 1 when a pad differs, a part was not compared or an accept entry
matched nothing.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _lib  # noqa: E402
import _schema  # noqa: E402

NAME = "check_lands"
TOL_MM = 0.002
BOARD = "the board"         # in the place of a ref, for the margins the board itself has


def log(*a) -> None:
    print(*a, file=sys.stderr)


def _margins(pad, pcbnew) -> dict:
    """The mask and paste margins this pad has, its own or its footprint's.
    None: neither sets one, and the board's holds."""
    out = {}
    for name, get in (("mask margin", "GetLocalSolderMaskMargin"),
                      ("paste margin", "GetLocalSolderPasteMargin"),
                      ("paste ratio", "GetLocalSolderPasteMarginRatio")):
        v = next((v for v in (getattr(pad, get)(), getattr(pad.GetParentFootprint(), get)())
                  if v is not None), None)
        out[name] = v if v is None or name == "paste ratio" else pcbnew.ToMM(v)
    return out


def _describe(pad, pcbnew, board) -> dict:
    """What a pad is, in board coordinates, so two pads can be compared."""
    cu = [ly for ly in pad.GetLayerSet().CuStack()]
    ly = cu[0] if cu else pad.GetLayerSet().Seq()[0]
    size, drill, pos = pad.GetSize(ly), pad.GetDrillSize(), pad.GetPosition()
    box = pad.GetBoundingBox()
    mm = pcbnew.ToMM
    return {
        "number": pad.GetNumber(),
        "type": int(pad.GetAttribute()),
        "shape": int(pad.GetShape(ly)),
        # only the layers this board has: a through pad may name the rest or not
        "layers": sorted(ly for ly in pad.GetLayerSet().Seq() if board.IsLayerEnabled(ly)),
        "position": (mm(pos.x), mm(pos.y)),
        "size": (mm(size.x), mm(size.y)),
        "drill": (mm(drill.x), mm(drill.y)),
        # turned or custom copper: the outline's extent says what size cannot
        "extent": (mm(box.GetWidth()), mm(box.GetHeight())),
        **_margins(pad, pcbnew),
    }


def _differs(a: dict, b: dict) -> list[str]:
    out = [k for k in ("type", "shape", "layers") if a[k] != b[k]]
    out += [k for k in ("position", "size", "drill", "extent")
            if max(abs(p - q) for p, q in zip(a[k], b[k])) > TOL_MM]
    out += [k for k in ("mask margin", "paste margin", "paste ratio")
            if a[k] != b[k] and (a[k] is None or b[k] is None or abs(a[k] - b[k]) > TOL_MM)]
    return out


def _area_layers(fp, board) -> list[list[int]]:
    """The copper layers of each of a part's own areas, those that this board has."""
    return [[ly for ly in z.GetLayerSet().CuStack() if board.IsLayerEnabled(ly)] for z in fp.Zones()]


def _areas(fp, pcbnew, layers: list[list[int]]) -> list[tuple[str, list[tuple[float, float]]]]:
    """[(its kind, its layers and what stays out, the corners)] of a part's own areas."""
    flags = ("DoNotAllowTracks", "DoNotAllowVias", "DoNotAllowZoneFills", "DoNotAllowPads",
             "DoNotAllowFootprints")
    out = []
    for z, on in zip(fp.Zones(), layers):
        o = z.Outline()
        rims = [o.COutline(0), *(o.CHole(0, h) for h in range(o.HoleCount(0)))] if o.OutlineCount() else []
        out.append((f"{sorted(on)} "
                    f"{[bool(getattr(z, 'Get' + k)()) for k in flags] if z.GetIsRuleArea() else 'copper'}",
                    [(pcbnew.ToMM(r.CPoint(k).x), pcbnew.ToMM(r.CPoint(k).y))
                     for r in rims for k in range(r.PointCount())]))
    return out


def _same_corners(a: list, b: list) -> bool:
    return len(a) == len(b) and all(
        any(abs(p[0] - q[0]) <= TOL_MM and abs(p[1] - q[1]) <= TOL_MM for q in b) for p in a)


def compare(board_path: str | Path, lib: Path, build: dict | None = None
            ) -> tuple[dict[str, list[str]], list[str], int]:
    """({ref: [what differs]}, refs with no library footprint, pads compared).
    `build` is [build] of board.toml, for the board's own margins. None: they
    are not looked at."""
    import pcbnew
    # Library parts are laid out on a board of their own: KiCad 10 crashes
    # flipping a footprint that belongs to no board. It is made before the
    # other one is loaded: made after it, SaveBoard can crash.
    bench = pcbnew.BOARD()
    b = pcbnew.LoadBoard(str(board_path))
    if b is None:
        _lib.fail(f"pcbnew could not load {board_path}")
    wrong: dict[str, list[str]] = {}
    no_lib: list[str] = []
    looked = 0
    if build is not None:
        own = b.GetDesignSettings()
        has = {"mask_margin_mm": pcbnew.ToMM(own.m_SolderMaskExpansion),
               "paste_margin_mm": pcbnew.ToMM(own.m_SolderPasteMargin),
               "paste_margin_ratio": own.m_SolderPasteMarginRatio}
        off = [f"{k} is {v:g} in its board setup and {build[k]:g} in [build] of board.toml"
               for k, v in has.items() if abs(v - build[k]) > (1e-4 if k.endswith("ratio") else TOL_MM / 2)]
        if off:
            wrong[BOARD] = off + ["every pad without a margin of its own gets that. Write it in board.toml if "
                                  "it is meant, else run `make build`"]
    bench.SetCopperLayerCount(b.GetCopperLayerCount())
    for fp in b.GetFootprints():
        ref = fp.GetReference()
        name = str(fp.GetFPID().GetLibItemName())
        if not (lib / f"{name}.kicad_mod").exists():
            no_lib.append(ref)
            continue
        want_fp = pcbnew.FootprintLoad(str(lib), name)
        if want_fp is None:
            wrong[ref] = [f"{name}.kicad_mod could not be read"]
            continue
        bench.Add(want_fp)
        want_fp.SetPosition(fp.GetPosition())
        want_on = _area_layers(want_fp, b)
        if fp.IsFlipped():
            want_fp.Flip(want_fp.GetPosition(), pcbnew.FLIP_DIRECTION_TOP_BOTTOM)
            # Layer by layer: with the part, KiCad turns a layer that the board
            # does not have (In3 on a board of four) into one that it has.
            want_on = [[b.FlipLayer(ly) for ly in on] for on in want_on]
        want_fp.SetOrientation(fp.GetOrientation())
        have = [_describe(p, pcbnew, b) for p in fp.Pads()]
        want = [_describe(p, pcbnew, b) for p in want_fp.Pads()]
        looked += len(have)
        left = list(want)
        odd = []
        for h in have:
            twin = next((w for w in left if w["number"] == h["number"] and not _differs(h, w)), None)
            if twin is None:
                odd.append(h)
            else:
                left.remove(twin)
        notes = []
        for h in odd:
            near = [w for w in left if w["number"] == h["number"]]
            label = f"pad {h['number'] or '(unnumbered)'}"
            if not near:
                notes.append(f"{label} is not in the library footprint")
                continue
            w = min(near, key=lambda q: (len(_differs(h, q)),
                                         abs(q["position"][0] - h["position"][0])
                                         + abs(q["position"][1] - h["position"][1])))
            left.remove(w)
            keys = _differs(h, w)
            if "size" in keys:
                notes.append(f"{label} is {h['size'][0]:.3f} x {h['size'][1]:.3f} mm, library "
                             f"{w['size'][0]:.3f} x {w['size'][1]:.3f}")
            else:
                notes.append(f"{label} differs in " + ", ".join(
                    f"{k} ({h[k]}, library {w[k]})" if "margin" in k or k == "paste ratio" else k
                    for k in keys))
        notes += [f"library pad {w['number'] or '(unnumbered)'} is missing from the board"
                  for w in left]
        have_a = _areas(fp, pcbnew, _area_layers(fp, b))
        want_a = _areas(want_fp, pcbnew, want_on)
        lost = [w for w in want_a
                if not any(w[0] == h[0] and _same_corners(w[1], h[1]) for h in have_a)]
        if lost or len(have_a) != len(want_a):
            notes.append(f"{len(lost) or abs(len(have_a) - len(want_a))} of its {len(want_a)} area(s) "
                         f"not where the library has them, or not what they are there. Run `make build`")
        if notes:
            wrong[ref] = notes
    return wrong, sorted(no_lib), looked


def main() -> int:
    ap = _lib.pass_parser(NAME)
    args = ap.parse_args()
    board = Path(args.board)
    if not board.exists():
        _lib.fail(f"{board} not found")
    cfg = _lib.load_config(args.config)
    lib = _lib.footprint_lib(cfg, board, config_path=args.config)
    if not lib.exists():
        _lib.fail(f"missing footprint library {lib} -- run make_libs first")
    accept: dict[str, str] = {}
    for i, e in enumerate((cfg.get("lands") or {}).get("accept") or [], 1):
        if not e.get("ref") or not str(e.get("reason") or "").strip():
            _lib.fail(f"[[lands.accept]] #{i} needs ref and reason")
        accept[str(e["ref"])] = str(e["reason"])

    wrong, no_lib, looked = compare(board, lib, _schema.settings(cfg, "build"))
    fails = []
    for ref, notes in sorted(wrong.items()):
        text = f"{ref}: " + "; ".join(notes[:4]) + (f" (+{len(notes) - 4} more)" if len(notes) > 4 else "")
        if ref in accept:
            log(f"  accepted: {text} -- {accept[ref]}")
        else:
            fails.append(text)
    parts = {r.ref for r in _lib.netlist_rows(args.netlist)}
    blind = [ref for ref in no_lib if ref in parts and ref not in accept]
    if blind:
        fails.append(f"{lib.name} has no footprint file for {', '.join(blind)}, so their pads were "
                     f"compared with nothing. Run `make build`, or find out why the board and the "
                     f"library differ")
    elif not looked:
        fails.append(f"no pad on the board was compared with {lib.name}")
    fails += [f"[[lands.accept]] {ref} matched nothing: remove the stale entry"
              for ref in sorted(set(accept) - set(wrong) - set(no_lib))]
    for f in fails:
        log(f"  FAIL  lands: {f}")
    if not fails:
        log(f"  PASS  lands: {looked} pad(s) compared with {lib.name}")
    other = [ref for ref in no_lib if ref not in blind]
    if other:
        log(f"  SKIP  lands NOT compared on {len(other)} footprint(s) with no library file: "
            f"{', '.join(other)}")
    _lib.emit(NAME, board=str(board), ok=not fails, failures=fails, pads=looked,
              accepted=sorted(set(accept) & set(wrong)), not_compared=no_lib)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
