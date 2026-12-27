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
import io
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

NON_COPPER_LAYERS = "F.Mask,B.Mask,F.Silkscreen,B.Silkscreen,F.Paste,B.Paste,Edge.Cuts"


def default_layers(cfg: dict) -> str:
    """Every copper layer the board has (see _lib.copper_layers), then the rest."""
    copper = [n.replace("_Cu", ".Cu") for n in _lib.copper_layers(cfg)]
    return ",".join(copper) + "," + NON_COPPER_LAYERS


# Written into the package directory: the sha256 of the board file the package
# was exported from, and of every file in it. validate_gerbers --board compares
# them, so a package left over from before the last re-route cannot pass `make
# check` on the strength of the board that replaced it.
SOURCE_STAMP = "source.json"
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
    """Fill every pour again. Returns the ones that this changed, as `net on layer`."""
    import pcbnew

    def marks() -> dict[tuple, tuple]:
        out = {}
        for z in board.Zones():
            for layer in z.GetLayerSet().CuStack():
                fill = z.GetFilledPolysList(layer)
                out[z.GetNetname() or z.GetZoneName() or "a zone", board.GetLayerName(layer),
                    z.m_Uuid.AsString()] = (fill.OutlineCount(), fill.FullPointCount(),
                                            round(fill.Area() / 1e12, 3))
        return out

    before = marks()
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    return sorted({f"{net} on {layer}" for (net, layer, uid), now in marks().items()
                   if before.get((net, layer, uid)) != now})


# Footprint families that JLCPCB's library often draws half a turn from KiCad's
# way. Matched against KiCad's package name and the BOM's.
JLC_ROT_SUSPECT_RE = re.compile(r"(?:^|[^A-Za-z0-9])(SOT[-_]?23|SOD[-_]?\d|LED[-_])", re.I)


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
    jlc = fab_cfg.get("jlc")
    jlc_files: list[Path] = []
    judged = None
    rot_warnings: list[str] = []
    if jlc and jlc.get("bom_csv"):
        jdir = out_dir / "jlcpcb"
        jdir.mkdir(exist_ok=True)
        try:
            corrections = _assembly.load_corrections(cfg, cfg_dir)
        except _assembly.AssemblyConfigError as exc:
            _lib.fail(str(exc))
        bom_src = cfg_dir / jlc["bom_csv"]
        if not bom_src.is_file():
            # The gerbers and drill files above are already on disk and are
            # valid without this; only the assembly package is missing. Say
            # exactly that instead of a FileNotFoundError traceback, and still
            # exit non-zero -- [fab.jlc] declares an assembly order, and an
            # assembly order with no BOM is not a package a fab will build.
            _lib.fail(f"[fab.jlc] bom_csv names {bom_src.name}, which does not exist. "
                 f"Gerbers/drill are exported to {out_dir}; the JLC BOM/CPL are "
                 f"not. Build {bom_src.name} (Comment, Designator, Footprint, "
                 f"LCSC Part #) from sourced part numbers -- the bom skill -- "
                 f"or drop the [fab.jlc] block until parts are chosen.")
        reader = csv.DictReader(io.StringIO(_lib.read_text(bom_src), newline=""), restval="")
        # `Designator ` is what some programs write, and check_config reads it too.
        reader.fieldnames = [column.strip() for column in reader.fieldnames or []]
        lost = [c for c in ("Comment", "Designator", "Footprint", "LCSC Part #") if c not in reader.fieldnames]
        if lost:
            _lib.fail(f"[fab.jlc] bom_csv: {bom_src.name} has no column {', '.join(lost)} (it has: "
                      f"{', '.join(reader.fieldnames)})")
        rows = list(reader)
        pos = list(csv.DictReader(open(pos_csv, encoding="utf-8")))
        # A line that is no part of the netlist, a screw or a heat sink, stays in
        # that BOM and out of the fab's, where not_assembled names it. A screw's
        # hole may be in KiCad's position file.
        parts = {r.ref for r in _lib.netlist_rows(args.netlist)}
        loose = {str(e.get("ref") or "").strip() for e in jlc.get("not_assembled") or []} - parts
        listed = {ref for r in rows for ref in r["Designator"].replace(",", " ").split()}
        bom_refs: set[str] = set()
        bom_footprints: dict[str, str] = {}
        bom_out = jdir / f"{name}_BOM.csv"
        with open(bom_out, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["Comment", "Designator", "Footprint", "LCSC Part #"])
            for r in rows:
                refs = [ref for ref in r["Designator"].replace(",", " ").split() if ref not in loose]
                if not refs and r["Designator"].strip():
                    continue
                bom_refs.update(refs)
                for ref in refs:
                    bom_footprints[ref] = r.get("Footprint", "")
                w.writerow([r["Comment"], ",".join(refs), r["Footprint"], r["LCSC Part #"]])
        back = {r["Ref"] for r in pos
                if (r.get("Side") or "top").strip().lower() in ("bottom", "back")}
        ignored = _assembly.drop_measured_for_back(corrections, back)
        if ignored:
            log(f"WARNING: {jlc.get('corrections_file')} has rows for bottom-side part(s) "
                f"{ignored}. A measured correction is only sound for the top side; these were "
                f"NOT applied. `make assembly WRITE=1` rewrites the file without them")
        kept, dropped, raw_rows, applied = [], [], [], {}
        for r in pos:
            ref = r["Ref"]
            if ref not in bom_refs:
                dropped.append(ref)  # CPL orphans (fiducials, holes) make fabs reject orders
                continue
            rot = float(r["Rot"])
            side_raw = (r.get("Side") or "top").strip().lower()
            layer = "bottom" if side_raw in ("bottom", "back") else "top"
            raw_rows.append([ref, r["Val"], r["Package"], r["PosX"], r["PosY"], f"{rot:g}", layer])
            corr = corrections.get(ref, _assembly.IDENTITY)
            if corr.is_identity:
                kept.append(list(raw_rows[-1]))
                continue
            x, y, rot = _assembly.apply(float(r["PosX"]), float(r["PosY"]), rot, corr)
            applied[ref] = {"rot": corr.rot, "dx": corr.dx, "dy": corr.dy, "source": corr.source}
            kept.append([ref, r["Val"], r["Package"], f"{x:.6f}", f"{y:.6f}", f"{rot:g}", layer])
        cpl_out = jdir / f"{name}_CPL.csv"
        with open(cpl_out, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["Designator", "Comment", "Footprint", "Mid X", "Mid Y", "Rotation", "Layer"])
            w.writerows(kept)
        # KiCad's own rows, for assembly_check to measure the corrections
        # against. Kept in build/, not in the package.
        raw_dir = cfg_dir / "build"
        raw_dir.mkdir(exist_ok=True)
        with open(raw_dir / "CPL.kicad.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["Designator", "Comment", "Footprint", "Mid X", "Mid Y", "Rotation", "Layer"])
            w.writerows(raw_rows)
        stale_corr = sorted(set(corrections) - {k[0] for k in kept})
        if stale_corr:
            _lib.fail(f"[fab.jlc] placement corrections name parts that are not in the "
                      f"CPL: {stale_corr}. A correction (or a `proven` entry) for a part "
                      f"that is gone is stale -- remove it, or re-measure with "
                      f"`make assembly WRITE=1`")
        if applied:
            log(f"CPL: {len(applied)} placement(s) corrected for the fab's footprint "
                f"orientation/origin: " + ", ".join(
                    f"{r} {'+%g' % a['rot']}°" + (f" ({a['dx']:+.3f},{a['dy']:+.3f})"
                                                   if a['dx'] or a['dy'] else "")
                    + f" [{a['source']}]" for r, a in sorted(applied.items())))
        log(f"JLC BOM {len(rows)} lines / {len(bom_refs)} placements; CPL kept {len(kept)}, dropped {sorted(dropped)}")
        missing = bom_refs - {k[0] for k in kept}
        if missing:
            _lib.fail(f"BOM refs missing from CPL: {sorted(missing)}")
        # The other direction. Fiducials and mounting holes belong out of the
        # CPL; a real part that is on the board but not in bom.csv does not --
        # it would be left off the BOM and the CPL both, and the boards would
        # come back without it. Anything dropped must be something the build
        # added, a part marked dnp, or listed in [fab.jlc] not_assembled.
        from add_mounting_holes import hole_refs  # text-only module, no pcbnew
        built = {r for r in dropped if r.startswith("FID")} | set(hole_refs(cfg))
        # Declared do-not-populate in board.toml: [parts.J5] dnp = true, or the
        # same in the [[part_rules]] entry of its prefix ...
        dnp_refs = {ref for ref in bom_refs | {r["Ref"] for r in pos}
                    if _lib.part_spec(cfg, ref).get("dnp")}
        dnp_in_bom = sorted(dnp_refs & bom_refs)
        if dnp_in_bom:
            _lib.fail(f"marked dnp = true in board.toml but present in "
                      f"{bom_src.name}: {dnp_in_bom}. Remove them from {bom_src.name} "
                      f"or clear dnp = true.")
        excused = set(dnp_refs)
        # ... or excused here, by name, with a reason (empty reason is refused,
        # and stale entries are flagged).
        not_assembled_refs: set[str] = set()
        for e in jlc.get("not_assembled") or []:
            eref = str(e.get("ref") or "").strip()
            if not eref:
                _lib.fail("[fab.jlc] not_assembled entry has no ref")
            if not str(e.get("reason") or "").strip():
                _lib.fail(f"[fab.jlc] not_assembled {eref!r} has no reason")
            not_assembled_refs.add(eref)
        stale_na = sorted(not_assembled_refs - set(dropped) - (loose & listed))
        if stale_na:
            _lib.fail(f"[fab.jlc] not_assembled names {stale_na}: a part that {bom_src.name} lists "
                      f"for the fab, or one that is neither on the board nor in {bom_src.name}. Remove "
                      f"the stale entry")
        excused |= not_assembled_refs
        orphans = sorted(set(dropped) - built - excused)
        if orphans:
            _lib.fail(f"on the board but not in {bom_src.name}: {orphans}. They would "
                      f"be left out of the BOM and the CPL and not be assembled. Add "
                      f"them to {bom_src.name}, mark them [parts.<ref>] dnp = true, or "
                      f"list each under [fab.jlc] "
                      f"not_assembled = [{{ ref = \"...\", reason = \"...\" }}]")
        reminder = None if jlc.get("corrections_file") else unmeasured_turns(
            kept, bom_footprints, set(corrections))
        if reminder:
            rot_warnings.append(reminder)
            log(f"WARNING: {reminder}")
        jlc_files = [bom_out, cpl_out]
        judged = assembly_check.judged_sha(
            _boardtext.load_board(board_path),
            assembly_check.pin_names(Path(args.netlist), cfg), bom_refs)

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
        **({"assembly": judged} if judged else {}),
        "files": {f.relative_to(out_dir).as_posix(): sha256(f)
                  for f in [*made, pos_csv, *jlc_files]},
    }, indent=1) + "\n")

    _lib.emit("export_fab", out_dir=str(out_dir), zip=zip_name, jlc=[f.name for f in jlc_files],
              aux_origin=[x_left, y_bottom], refilled=refilled, rot_warnings=rot_warnings)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
