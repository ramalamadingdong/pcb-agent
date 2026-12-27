#!/usr/bin/env python3
"""export_fab — board -> fab package (gerbers + drill + pos + IPC-D-356 [+ JLC BOM/CPL]).

The export pins the coordinate contract the whole repo depends on: the
board's aux (drill/place) origin is set to the Edge.Cuts BOTTOM-LEFT
corner, and every artifact is exported against it. That makes gerber and
drill coordinates equal to the canonical board frame (origin bottom-left,
X right, Y up) that board.toml's [frame], [[keepouts]], positions — and
scripts/validate_gerbers.py — all speak. Never export without the aux
origin: KiCad then uses page coordinates with Y negated, every rectangle
in board.toml points at the wrong place, and only the [frame] check
stands between that and a keepout that "passes" on empty space.

The pours are filled again before anything is plotted, and the board is saved
when that changed one. KiCad plots the fill the file holds, and DRC judges a
freshly filled copy: a hole moved after the last fill went through two planes
in the gerbers, with every gate green.

`source.json` is written last. It names the board this package is the export
of, and every file of it with its sha256, so `make check` can tell a package
that was changed, or half written, from a whole one.

X2 attributes stay ON (kicad-cli default): net names and the fiducial
AperFunction ride in them, and without them the checker's net-aware and
fiducial checks go blind.

Config (board.toml):
  [fab]
  name        = "my-board"      # file prefix; default: board file stem
  out_dir     = "fab"           # relative to board.toml
  layers      = "F.Cu,In1.Cu,In2.Cu,B.Cu,F.Mask,B.Mask,F.Silkscreen,B.Silkscreen,F.Paste,B.Paste,Edge.Cuts"
  zip         = true
  [fab.jlc]                     # optional: JLCPCB assembly BOM/CPL
  bom_csv     = "bom.csv"       # JLC-format source BOM (Comment/Designator/Footprint/LCSC Part #)
  rot180      = ["Q1", "U4"]    # shorthand for a 180-degree correction
  corrections_file = "jlc_offsets.json"   # measured by assembly_check.py
  [[fab.jlc.correction]]        # any angle, plus an origin offset
  [[fab.jlc.proven]]            # a placement proven on a built board
See _assembly.py for the correction schema and its precedence.

With --snapshot, which `make export` gives, a board of an older build is not
packed: board.toml or netlist.csv was edited since, or the last build stopped
halfway (_inputs.py).

The CPL is rewritten from KiCad's position file on every export with the
corrections applied, and the uncorrected rows are kept in
`build/CPL.kicad.csv`, outside the package, so they cannot be uploaded by
mistake. No-connect pads are written as `N/C` in the IPC-D-356 file.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import _assembly  # noqa: E402
import _boardtext  # noqa: E402
import _inputs  # noqa: E402
import _lib  # noqa: E402
import assembly_check  # noqa: E402
from add_mounting_holes import hole_refs  # noqa: E402

NON_COPPER_LAYERS = "F.Mask,B.Mask,F.Silkscreen,B.Silkscreen,F.Paste,B.Paste,Edge.Cuts"


def default_layers(cfg: dict) -> str:
    """Every copper layer the board has (see _lib.copper_layers), then the rest."""
    copper = [n.replace("_Cu", ".Cu") for n in _lib.copper_layers(cfg)]
    return ",".join(copper) + "," + NON_COPPER_LAYERS


# Written into the package directory: the sha256 of the board file the package
# was exported from, and of every file in it. validate_gerbers --board compares
# them, so a package left over from before the last re-route cannot pass `make
# check` on the strength of the board that replaced it. With assembly it has the
# sha256 of the BOM that the fab's was made from, too.
SOURCE_STAMP = _assembly.SOURCE_STAMP
GERBERS = (".gbr", ".drl", ".gbrjob", ".d356")      # what goes in the zip


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def strip_package(out_dir: Path, name: str) -> list[str]:
    """Take away what an earlier export left, and return the names.

    A file from another layer set or another board name would be zipped and
    shipped with this one, and an old zip beside a failed export is still an
    order waiting to be uploaded. A zip goes only when an export wrote it: this
    board's, or the one the last stamp names. Another one may be an order that
    somebody keeps.
    """
    try:
        last = json.loads((out_dir / SOURCE_STAMP).read_text(encoding="utf-8")).get("zip")
    except (OSError, ValueError, AttributeError):
        last = None
    zips = {f"{name}_gerbers.zip", *([Path(last).name] if isinstance(last, str) else [])}
    stale = [f for f in out_dir.iterdir() if f.is_file() and (
        f.suffix.lower() in GERBERS or f.name.endswith("-pos.csv") or f.name == SOURCE_STAMP
        or f.name in zips)]
    if (out_dir / "jlcpcb").is_dir():
        stale += [f for f in (out_dir / "jlcpcb").iterdir()
                  if f.name.endswith(("_BOM.csv", "_CPL.csv"))]
    for f in stale:
        f.unlink()
    return sorted(f.name for f in stale)


def refill(board) -> list[str]:
    """Fill every zone again. Returns the ones that this changed, as `net on layer`.

    A fill is its corners: one that moved sideways has as many of them, and the
    same area. An opening in the mask can be drawn as a zone, so it is not only
    copper. KiCad fills one board the same way every time.
    """
    import pcbnew

    def corners() -> dict[tuple, list]:
        out = {}
        for z in (z for z in board.Zones() if not z.GetIsRuleArea()):
            for layer in z.GetLayerSet().Seq():
                fill = z.GetFilledPolysList(layer)
                rings = [ring for i in range(fill.OutlineCount()) for ring in
                         (fill.COutline(i), *(fill.CHole(i, h) for h in range(fill.HoleCount(i))))]
                out[z.GetNetname() or z.GetZoneName() or "a zone", board.GetLayerName(layer),
                    z.m_Uuid.AsString()] = [[(ring.CPoint(k).x, ring.CPoint(k).y)
                                             for k in range(ring.PointCount())] for ring in rings]
        return out

    before = corners()
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    return sorted({f"{net} on {layer}" for (net, layer, uid), now in corners().items()
                   if before[net, layer, uid] != now})


# Footprint families that JLCPCB's library often draws half a turn from KiCad's
# way. Matched against KiCad's package name and the BOM's.
JLC_ROT_SUSPECT_RE = re.compile(r"(?:^|[^A-Za-z0-9])(SOT[-_]?23|SOD[-_]?\d|LED[-_])", re.I)


def _some(refs) -> str:
    return _lib.some(sorted(refs, key=_lib.natural))


def _side(row: dict) -> str:
    return "bottom" if row["Side"].strip().lower() == "bottom" else "top"


def unmeasured_turns(kept: list[list], bom_footprints: dict[str, str],
                     corrected: set[str]) -> str | None:
    """A reminder for a board nobody has measured yet: the parts of those
    families that no correction covers. None when there are none."""
    loose = [f"{ref} ({pkg or bom_footprints.get(ref, '')})" for ref, _val, pkg, *_ in kept
             if ref not in corrected and any(JLC_ROT_SUSPECT_RE.search(str(fp))
                                             for fp in (pkg, bom_footprints.get(ref, "")))]
    if not loose:
        return None
    more = f" and {len(loose) - 8} more" if len(loose) > 8 else ""
    return (f"{', '.join(loose[:8])}{more}: JLCPCB often draws these half a turn from KiCad's way, "
            f"and nothing here says they were measured. Set [fab.jlc] corrections_file and run "
            f"`make assembly WRITE=1`")


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def run(cmd: list[str]) -> None:
    log("  $ " + " ".join(cmd))
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.stdout.strip():
        log(p.stdout.strip())
    if p.returncode != 0:
        _lib.fail(f"command failed ({p.returncode}): {p.stderr.strip() or p.stdout.strip()}")


def fitted_faults(cfg: dict, bom: set[str], bom_name: str, placed: set[str], board: set[str],
                  listed: set[str], loose: set[str]) -> list[str]:
    """What is wrong between the BOM and the parts on the board, both ways.

    `placed` are the parts in KiCad's position file, `listed` those of
    netlist.csv, `loose` what the BOM lists that is no part of the board and that
    not_assembled names. A part that is on the board and not in the BOM would be
    left out of the order without a word, unless board.toml says who fits it.
    The marks and holes that the build adds are no parts.
    """
    out = []
    if bom - board:
        out.append(f"{bom_name} lists {_some(bom - board)}, and the board has no such part")
    hidden = (bom & board) - placed
    if hidden:
        out.append(f"{bom_name} lists {_some(hidden)}, and KiCad leaves them out of its position file: "
                   f"their footprints carry `exclude_from_pos_files`. Keep a copy of the footprint "
                   f"without that word in [libs] vendor_dir, or take the part out of {bom_name}")
    parts = (placed | listed) & board
    dnp = {ref for ref in bom | parts if _lib.part_spec(cfg, ref).get("dnp")}
    if dnp & bom:
        out.append(f"{bom_name} lists {_some(dnp & bom)}, marked dnp = true in board.toml. Take them out "
                   f"of {bom_name}, or clear dnp")
    by_hand = {str(e["ref"]) for e in cfg["fab"]["jlc"].get("not_assembled") or []}
    stale = by_hand & bom | by_hand - board - loose
    if stale:
        out.append(f"[[fab.jlc.not_assembled]] names {_some(stale)}: a part that {bom_name} lists for the fab, "
                   f"or one that is neither on the board nor in {bom_name}. Take the entry out")
    marks = {r for r in board if r.startswith("FID")} | {s[0] for s in _lib.fiducial_sites(cfg)} | set(hole_refs(cfg))
    left = parts - bom - marks - dnp - by_hand
    if left:
        out.append(f"on the board but not in {bom_name}: {_some(left)}. They would be left out of the BOM and "
                   f"the CPL and not be assembled. Add them to {bom_name}, mark them [parts.<ref>] dnp = "
                   f"true, or list each in [[fab.jlc.not_assembled]] with the reason")
    return out


def assembly_files(cfg: dict, cfg_dir: Path, jdir: Path, name: str, pos_text: str, board: set[str],
                   listed: set[str]) -> tuple[list[Path], set[str], list[str]]:
    """Write the BOM and the CPL for JLCPCB's assembly. Returns the files, the
    parts that are in them, and what to look at.

    `pos_text` is KiCad's position file, `board` the parts on the board,
    `listed` those of netlist.csv. Nothing is written when anything is wrong.
    """
    jlc = cfg["fab"]["jlc"]
    warnings: list[str] = []
    bom_src = cfg_dir / jlc["bom_csv"]
    if not bom_src.is_file():
        # The gerbers are on disk already and valid without this. An assembly
        # order with no BOM is not a package a fab will build all the same.
        _lib.fail(f"[fab.jlc] bom_csv names {bom_src.name}, which does not exist. Gerbers and drill are "
                  f"exported to {jdir.parent}; the BOM and CPL are not. Build {bom_src.name} (Comment, "
                  f"Designator, Footprint, LCSC Part #) from sourced part numbers -- the bom skill -- or "
                  f"drop the [fab.jlc] block until parts are chosen.")
    lines = _assembly.bom_lines(bom_src)
    # A line that is no part of the netlist, a screw or a heat sink, stays in that
    # BOM and out of the fab's, where not_assembled names it. (A screw's hole may be
    # in KiCad's position file.)
    named = {str(e["ref"]) for e in jlc.get("not_assembled") or []}
    loose = (named - listed) & {ref for line in lines for ref in line["refs"]}
    lines = [{**line, "refs": refs} for line in lines
             if (refs := [ref for ref in line["refs"] if ref not in loose])]
    footprints = {ref: line["footprint"] for line in lines for ref in line["refs"]}
    bom = set(footprints)
    try:
        corrections = _assembly.load_corrections(cfg, cfg_dir)
        placed = _assembly.positions(pos_text)
    except _assembly.AssemblyConfigError as exc:
        _lib.fail(str(exc))

    bad = fitted_faults(cfg, bom, bom_src.name, {r["Ref"] for r in placed}, board, listed, loose)
    strays = {ref: c.source for ref, c in corrections.items() if ref not in bom}
    by_hand = {ref for ref, source in strays.items() if source != "file"}
    if by_hand:
        bad.append(f"[fab.jlc] says how to place {_some(by_hand)}, not in {bom_src.name}: a slip in the name, "
                   f"or an entry for a part that is gone. Mend it, or take it out")
    bad += _assembly.wrong_evidence(cfg, lines).values()
    if bad:
        _lib.fail("; ".join(bad))

    offsets = jlc.get("corrections_file")
    if strays:
        warnings.append(f"{offsets} has rows for {_some(strays)}, not in {bom_src.name}: ignored. `make "
                        f"assembly WRITE=1` rewrites the file without them")
    if offsets and not (cfg_dir / offsets).is_file():
        warnings.append(f"[fab.jlc] corrections_file names {offsets}, which is not there, so no placement is "
                        f"corrected. `make assembly WRITE=1` measures them and writes it")
    ignored = _assembly.drop_measured_for_back(corrections, {r["Ref"] for r in placed if _side(r) == "bottom"})
    if ignored:
        warnings.append(f"{offsets} has rows for bottom-side part(s) {_some(ignored)}. A measured correction "
                        f"is only sound for the top side; these were NOT applied. `make assembly WRITE=1` "
                        f"rewrites the file without them")
    bare = _assembly.without_number(lines)
    if bare:
        warnings.append(f"{bom_src.name} has no part number of JLCPCB's (C and digits) for {_some(bare)}: "
                        f"`make assembly` will not pass without")

    kept, raw, applied = [], [], {}
    for r in placed:
        if r["Ref"] not in bom:
            continue
        corr = corrections.get(r["Ref"], _assembly.IDENTITY)
        x, y, rot = _assembly.apply(float(r["PosX"]), float(r["PosY"]), float(r["Rot"]), corr)
        raw.append([r["Ref"], r["Val"], r["Package"], r["PosX"], r["PosY"], f"{float(r['Rot']):g}", _side(r)])
        kept.append(raw[-1] if corr.is_identity else
                    [*raw[-1][:3], f"{x:.6f}", f"{y:.6f}", f"{rot:g}", _side(r)])
        if not corr.is_identity:
            applied[r["Ref"]] = corr
    reminder = None if offsets else unmeasured_turns(kept, footprints, set(corrections))
    if reminder:
        warnings.append(reminder)

    def table(path: Path, head: list[str], rows: list[list]) -> Path:
        path.parent.mkdir(exist_ok=True)
        with open(path, "w", newline="", encoding="utf-8") as fh:
            csv.writer(fh).writerows([head, *rows])
        return path
    where = ["Designator", "Comment", "Footprint", "Mid X", "Mid Y", "Rotation", "Layer"]
    files = [table(jdir / f"{name}_BOM.csv", ["Comment", "Designator", "Footprint", "LCSC Part #"],
                   [[ln["comment"], ",".join(ln["refs"]), ln["footprint"], ln["lcsc"]] for ln in lines]),
             table(jdir / f"{name}_CPL.csv", where, kept)]
    # KiCad's own rows, for assembly_check to measure the corrections against.
    # Kept in build/, not in the package, so they cannot be uploaded by mistake.
    table(cfg_dir / "build" / "CPL.kicad.csv", where, raw)
    if applied:
        log(f"CPL: {len(applied)} placement(s) corrected for the fab's footprint orientation/origin: "
            + ", ".join(f"{ref} {c.rot:+g}°" + (f" ({c.dx:+.3f},{c.dy:+.3f})" if c.dx or c.dy else "")
                        + f" [{c.source}]" for ref, c in sorted(applied.items())))
    log(f"JLC BOM {len(lines)} lines / {len(bom)} placements; CPL kept {len(kept)}, left out "
        f"{_some({r['Ref'] for r in placed} - bom) or 'none'}")
    for w in warnings:
        log(f"WARNING: {w}")
    return files, bom, warnings


def main() -> int:
    ap = _lib.pass_parser("export_fab", netlist=True)
    ap.add_argument("--out", default=None, help="output dir (default [fab].out_dir or 'fab' beside the config)")
    ap.add_argument("--snapshot", help="hold the record of the build beside it to the files as they are "
                                       "now, and pack no board of an older one")
    args = ap.parse_args()

    cfg = _lib.load_config(args.config)
    fab_cfg = cfg.get("fab", {})
    cfg_dir = Path(args.config).resolve().parent
    if args.snapshot:
        old, notes = _inputs.compare(cfg, _inputs.Files.of(args), _lib.netlist_rows(args.netlist))
        for n in notes:
            log(f"  note: {n}")
        if old:
            _lib.fail("; ".join(old))
    board_path = Path(args.board)
    name = fab_cfg.get("name") or cfg.get("board", {}).get("name") or board_path.stem
    out_dir = Path(args.out) if args.out else cfg_dir / fab_cfg.get("out_dir", "fab")
    bom_csv = (fab_cfg.get("jlc") or {}).get("bom_csv")
    if bom_csv and (gone := _assembly.overwritten(cfg_dir / bom_csv, out_dir)):
        _lib.fail(gone)
    out_dir.mkdir(parents=True, exist_ok=True)
    stale = strip_package(out_dir, name)        # strip, then rebuild
    if stale:
        log(f"removed {len(stale)} file(s) from the previous export in {out_dir}")
    layers = fab_cfg.get("layers") or default_layers(cfg)
    kcli = _lib.kicad_cli()

    # --- 1. the board as it will be plotted: the aux origin on the outline's
    #        bottom-left, and the pours filled. Both idempotent ---
    import pcbnew

    board = pcbnew.LoadBoard(str(board_path))
    if board is None:
        _lib.fail(f"pcbnew returned None loading {board_path} — KiCad older than the board format?")
    on_board = {fp.GetReference() for fp in board.GetFootprints()}
    x_left, y_bottom = _lib.board_frame(board)
    origin = pcbnew.VECTOR2I(pcbnew.FromMM(x_left), pcbnew.FromMM(y_bottom))
    ds = board.GetDesignSettings()
    changed = ds.GetAuxOrigin() != origin
    if changed:
        ds.SetAuxOrigin(origin)
        log(f"aux origin -> board bottom-left ({x_left:.3f}, {y_bottom:.3f}) kicad-mm")
    refilled = refill(board)
    if refilled:
        log(f"the board held an old fill, or none, for {', '.join(refilled[:8])}"
            + (f" and {len(refilled) - 8} more" if len(refilled) > 8 else "")
            + ": filled again and saved. `make check` looks at it as it is now")
    if changed or refilled:
        pcbnew.SaveBoard(str(board_path), board)
    _lib.assert_net_table(board_path)

    # --- 2. gerbers (X2 on by default — required), drill, pos ---
    run(kcli + ["pcb", "export", "gerbers", str(board_path), "-o", f"{out_dir}/",
                "--layers", layers, "--no-protel-ext", "--use-drill-file-origin"])
    run(kcli + ["pcb", "export", "drill", str(board_path), "-o", f"{out_dir}/",
                "--format", "excellon", "--drill-origin", "plot",
                "--excellon-separate-th", "--excellon-units", "mm"])
    pos_csv = out_dir / f"{name}-pos.csv"
    run(kcli + ["pcb", "export", "pos", str(board_path), "-o", str(pos_csv),
                "--format", "csv", "--units", "mm", "--side", "both",
                "--use-drill-file-origin"])
    # IPC-D-356: the netlist a fab's electrical test probes against. It ships
    # in the zip, and validate_gerbers' check_netlist holds it to netlist.csv,
    # so level 0 runs on the package and not only on the schematic.
    d356 = out_dir / f"{name}.d356"
    run(kcli + ["pcb", "export", "ipcd356", str(board_path), "-o", str(d356)])
    # No-connect pads go out as N/C, the name an e-test reader expects, not
    # as KiCad's per-pad `unconnected-(...)` nets.
    nc_nodes = {pad for pad, row in _lib.netlist_pads(args.netlist, cfg).items()
                if row.net == "NC"}
    d356_text, n_nc = _assembly.mark_no_connects(
        d356.read_text(encoding="utf-8", errors="replace"), nc_nodes)
    _lib.write_text_atomic(d356, d356_text)
    log(f"IPC-D-356: {n_nc} no-connect pad(s) marked N/C (netlist.csv lists {len(nc_nodes)})")

    # --- 3. optional JLC assembly BOM/CPL ---
    jlc_files, judged, warnings = [], None, []
    if bom_csv:
        jlc_files, fitted, warnings = assembly_files(
            cfg, cfg_dir, out_dir / "jlcpcb", name, pos_csv.read_text(encoding="utf-8"), on_board,
            {row.ref for row in _lib.netlist_rows(args.netlist)})
        judged = assembly_check.judged_sha(
            _boardtext.load_board(board_path),
            assembly_check.pin_names(Path(args.netlist), cfg, cfg_dir, board_path.with_suffix(".kicad_sch")), fitted)

    # --- 4. zip ---
    made = sorted(f for f in out_dir.iterdir() if f.suffix.lower() in GERBERS)
    zip_name = None
    if fab_cfg.get("zip", True):
        zip_path = out_dir / f"{name}_gerbers.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            for f in made:
                z.write(f, f.name)
        log(f"zipped {len(made)} files -> {zip_path.name}")
        zip_name = zip_path.name

    # --- 5. the stamp, last: a package without one is not a whole package ---
    _lib.write_text_atomic(out_dir / SOURCE_STAMP, json.dumps({
        "board": board_path.name,
        "sha256": sha256(board_path),
        "zip": zip_name,
        **({"assembly": judged, "bom": {"name": bom_csv, "sha256": _lib.text_sha(cfg_dir / bom_csv)}} if judged else {}),
        "files": {f.relative_to(out_dir).as_posix(): sha256(f)
                  for f in [*made, pos_csv, *jlc_files]},
    }, indent=1) + "\n")

    _lib.emit("export_fab", out_dir=str(out_dir), zip=zip_name, jlc=[f.name for f in jlc_files],
              aux_origin=[x_left, y_bottom], refilled=refilled, warnings=warnings)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
