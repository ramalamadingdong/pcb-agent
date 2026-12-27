#!/usr/bin/env python3
"""create_pcb — .kicad_sch -> .kicad_pcb with every net assigned.

kicad_tools makes the board, from the netlist KiCad itself exports of the
schematic (kept beside it, <name>-netlist.kicad_net). Board size, layer count
and the title block come from [build] in board.toml.

NOT `kct create-pcb`, which does nearly the same: when KiCad lists fewer parts
than the sheet has symbols it drops KiCad's netlist for one it works out
itself. A dual op amp is one part and three symbols, and the board got three
footprints called U1, two of them joined to nothing.

Two checks end the pass: that the net table survived (assert_net_table), and
that the board is what netlist.csv says, pad by pad. A pad without a net is
only counted by kicad_tools, and a chip whose metal pad is missing from its
symbol came out with that pad on nothing, every later check green.

Idempotent: the board and its project files are removed before the run, so
nothing from a previous (or a failed) run survives into this one. The board's
uuids are new each time.

Config consumed: [build] (width_mm, height_mm, layers, title, revision, and
optionally company, spacing_mm, columns, margin_mm, mask_margin_mm,
paste_margin_mm, paste_margin_ratio), with [board] name as the title fallback;
[libs] out_dir.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

# Running the script by path already puts this directory on sys.path; the
# insert only covers the isolated-mode / -P invocations where it does not.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import _boardtext  # noqa: E402
import _schema  # noqa: E402
from _lib import (assert_net_table, copper_layers, emit, fail, kicad_netlist,  # noqa: E402
                  load_config, netlist_rows, pass_parser, sync_project_rules, write_text_atomic)
from check_config import check_board  # noqa: E402


def log(msg: str) -> None:
    """Progress goes to stderr. Exactly one JSON line goes to stdout."""
    print(msg, file=sys.stderr)


WIDEN_SRC = """
import sys, pcbnew
path, want = sys.argv[1], int(sys.argv[2])
b = pcbnew.LoadBoard(path)
b.SetCopperLayerCount(want)
# The stackup block kicad_tools wrote describes four copper layers. pcbnew does not
# expose the stackup editor, and a stackup nobody checked is a claim, so it
# is dropped rather than left wrong: the board carries its thickness, and
# the layer build-up is the fab's, chosen and recorded when ordering.
b.GetDesignSettings().m_HasStackup = False
pcbnew.SaveBoard(path, b)
got = [b.GetLayerName(l) for l in pcbnew.LoadBoard(path).GetEnabledLayers().CuStack()]
print(",".join(got))
"""


def widen_stack(board: Path, layers: int) -> None:
    """Give the board `layers` copper layers, through KiCad's own API.

    Fresh interpreter: see the note on stale SWIG wrappers in zones.py.
    """
    proc = subprocess.run([sys.executable, "-c", WIDEN_SRC, str(board), str(layers)],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        fail(f"could not widen the board to {layers} layers: {proc.stderr.strip()[-300:]}")
    got = proc.stdout.strip().splitlines()[-1].split(",") if proc.stdout.strip() else []
    want = ["F.Cu"] + [f"In{i}.Cu" for i in range(1, layers - 1)] + ["B.Cu"]
    if got != want:
        fail(f"asked KiCad for {layers} copper layers ({want}) and the board has {got}")
    log(f"  widened to {layers} copper layers: {', '.join(got)}")


MARGINS_SRC = """
import sys, pcbnew
b = pcbnew.LoadBoard(sys.argv[1])
mask, paste, ratio = map(float, sys.argv[2:])
own = b.GetDesignSettings()
own.m_SolderMaskExpansion = pcbnew.FromMM(mask)
own.m_SolderPasteMargin = pcbnew.FromMM(paste)
own.m_SolderPasteMarginRatio = ratio
pcbnew.SaveBoard(sys.argv[1], b)
"""


def set_margins(board: Path, build: dict) -> None:
    """Give the board the solder mask and paste margins board.toml asks for.
    kicad_tools writes 0 for the mask and nothing for the paste, which is 0."""
    want = [float(build[k]) for k in ("mask_margin_mm", "paste_margin_mm", "paste_margin_ratio")]
    if not any(want):
        return
    if not -0.5 < want[2] < 0.5:
        fail(f"[build] paste_margin_ratio = {want[2]:g}: it is a part of the pad's size, taken off (or put on) "
             f"each side, so 5 % off is -0.05 and -0.5 leaves nothing")
    proc = subprocess.run([sys.executable, "-c", MARGINS_SRC, str(board), *map(str, want)],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        fail(f"could not set the mask and paste margins: {proc.stderr.strip()[-300:]}")
    log(f"  margins: mask {want[0]:g} mm, paste {want[1]:g} mm and {want[2]:.0%} of the pad")


def lay_out(sch: Path, parts, board: Path, cfg: dict, layers: int, title: str,
            revision: str) -> None:
    """The bare board: the outline, every part of the netlist in a grid, and
    its nets. `parts` is a kicad_tools Netlist."""
    from kicad_tools.workflow import PCBFromSchematic

    class Flow(PCBFromSchematic):
        netlist = parts                 # KiCad's, and never one worked out here

    build = _schema.settings(cfg, "build")
    flow = Flow(sch)
    flow.create_pcb(width=float(build["width_mm"]), height=float(build["height_mm"]), layers=layers,
                    title=title, revision=revision, company=str(build.get("company") or ""))
    placed = flow.place_all_components(spacing=float(build["spacing_mm"]),
                                       margin=float(build["margin_mm"]),
                                       columns=build.get("columns"))
    for w in placed.warnings:
        log(f"  note: {w}")
    if placed.failed:
        fail("no footprint on the board for " + ", ".join(f"{ref} ({why})" for ref, why in placed.failed))
    nets = flow.assign_nets()
    flow.save(board)
    log(f"  {placed.success_count} part(s), {nets.success_count} pad(s) joined")


def main() -> int:
    ap = pass_parser("create_pcb", board=True, schematic=True, netlist=True)
    args = ap.parse_args()

    cfg = load_config(args.config)
    if not cfg:
        fail(f"{args.config}: config not found or empty")

    build = cfg.get("build") or {}
    for key in ("width_mm", "height_mm"):
        if build.get(key) is None:
            fail(f"board.toml needs [build] {key}")
    layers = len(copper_layers(cfg))
    # kicad_tools makes 2 or 4 copper layers. A six-layer board is created as
    # four and widened by KiCad itself below (widen_stack).
    made = min(layers, 4)

    sch = Path(args.schematic)
    if not sch.exists():
        fail(f"{sch}: schematic not found — run generate_schematic first")
    board = Path(args.board)
    board.parent.mkdir(parents=True, exist_ok=True)

    title = build.get("title") or (cfg.get("board") or {}).get("name") or sch.stem
    revision = str(build.get("revision", "1.0"))

    # Strip before rebuilding: a stale .kicad_pro left behind would carry a
    # previous run's netclass edits into a board they no longer describe.
    removed = []
    for path in (board, board.with_suffix(".kicad_pro"), board.with_suffix(".kicad_prl")):
        if path.exists():
            path.unlink()
            removed.append(str(path))

    # kicad_tools resolves footprints from ONE footprint directory, named by
    # KICAD_FOOTPRINT_DIR — the directory make_libs vendored the project
    # library into.  Point it there rather than relying on the caller's
    # environment: unset, every footprint reference fails to resolve and the
    # board comes out with nothing on it.  An explicit [libs] out_dir wins so
    # the two passes cannot disagree about where the library is.
    libs = cfg.get("libs") or {}
    if libs:
        lib_dir = Path(libs.get("out_dir", "."))
        if not lib_dir.is_absolute():
            lib_dir = Path(args.config).resolve().parent / lib_dir
        os.environ["KICAD_FOOTPRINT_DIR"] = str(lib_dir)
        os.environ.setdefault("KICAD_SYMBOL_DIR", str(lib_dir))

    netlist = sch.with_name(f"{sch.stem}-netlist.kicad_net")
    kicad_netlist(sch, netlist)
    from kicad_tools.operations.netlist import Netlist
    lay_out(sch, Netlist.load(netlist), board, cfg, made, str(title), revision)

    if layers != made:
        widen_stack(board, layers)
    set_margins(board, _schema.settings(cfg, "build"))
    # Library footprints that carry their own pad uuids are copied verbatim
    # for every part, so the parts share ids. Make them unique before any
    # other pass or KiCad itself reads the board.
    text = board.read_text(encoding="utf-8")
    text, reminted = _boardtext.unique_uuids(text, board.stem)
    if reminted:
        write_text_atomic(board, text)
        log(f"  {reminted} repeated uuid(s) given their own id")

    # Assert the net table is non-empty after the board write.  One KiCad
    # operation rewrites the board into a stripped format that drops the
    # top-level net table.  KiCad reads it fine, DRC reads it fine, every fab
    # export reads it fine — and the router then reports "nets to route: 0"
    # and does nothing, silently.  Run this after every pass that writes the
    # board, this one included: a board with no nets is not a board.
    net_entries = assert_net_table(board)
    bad, notes = check_board(cfg, netlist_rows(args.netlist), board, placed=False)
    for n in notes:
        log(f"  note: {n}")
    if bad:
        fail(f"{board.name} is not what netlist.csv describes:\n  " + "\n  ".join(bad))

    design_rules: dict[str, float] = {}
    pro = board.with_suffix(".kicad_pro")
    if pro.exists():
        doc = json.loads(pro.read_text(encoding="utf-8"))
        design_rules = sync_project_rules(doc, cfg)
        if design_rules:
            write_text_atomic(pro, json.dumps(doc, indent=2) + "\n")
            log("  design rules: " + ", ".join(f"{k}={v}" for k, v in sorted(design_rules.items())))

    emit(
        "create_pcb",
        board=str(board),
        schematic=str(sch),
        width_mm=float(build["width_mm"]),
        height_mm=float(build["height_mm"]),
        layers=layers,
        title=str(title),
        revision=revision,
        net_entries=net_entries,
        stripped=removed,
        uuids_reminted=reminted,
        design_rules=design_rules,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
