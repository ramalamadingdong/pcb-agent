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
  rot180      = ["Q1", "U4"]    # KiCad pin-1 upper-left vs LCSC lower-left family
"""

from __future__ import annotations

import csv
import os
import re
import shlex
import subprocess
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import _lib  # noqa: E402

DEFAULT_LAYERS = (
    "F.Cu,In1.Cu,In2.Cu,B.Cu,F.Mask,B.Mask,"
    "F.Silkscreen,B.Silkscreen,F.Paste,B.Paste,Edge.Cuts"
)


# Written into the package directory: the sha256 of the board file the
# package was exported from. validate_gerbers --board compares it, so a
# package left over from before the last re-route cannot pass `make check`
# on the strength of the board that replaced it.
SOURCE_STAMP = "source.json"


# Footprints notorious for KiCad-vs-JLCPCB 180-degree rotation mismatches.
# Matched case-insensitively against both the KiCad Package and BOM Footprint.
JLC_ROT_SUSPECT_RE = re.compile(r"(?:^|[^A-Za-z0-9])(SOT[-_]?23|SOD[-_]?\d|LED[-_])", re.I)


def check_jlc_rotations(
    kept: list[list],
    bom_footprints: dict[str, str],
    rot180: set[str],
    rot_verified: bool = False,
) -> list[str]:
    """Return rotation-check warnings for notorious KiCad-vs-JLC footprint families."""
    if rot_verified:
        return []
    suspects: list[tuple[str, str]] = []
    for row in kept:
        ref = str(row[0])
        pkg = str(row[2])
        bom_fp = bom_footprints.get(ref, "")
        if JLC_ROT_SUSPECT_RE.search(pkg) or JLC_ROT_SUSPECT_RE.search(bom_fp):
            suspects.append((ref, pkg or bom_fp))
    if not suspects:
        return []
    warnings: list[str] = []
    if not rot180:
        shown = ", ".join(f"{r} ({fp})" for r, fp in suspects[:8])
        more = f" (+{len(suspects) - 8} more)" if len(suspects) > 8 else ""
        warnings.append(
            f"[fab.jlc] rot180 is empty, but board contains {len(suspects)} part(s) "
            f"in notorious KiCad-vs-JLC rotation families (SOT-23*/SOD-*/LED_*): "
            f"{shown}{more} — verify in JLC's DFM preview and add affected refs to "
            f"rot180 (or set rot_verified = true if confirmed)"
        )
    else:
        unrotated = [(r, fp) for r, fp in suspects if r not in rot180]
        if unrotated:
            shown = ", ".join(f"{r} ({fp})" for r, fp in unrotated[:8])
            more = f" (+{len(unrotated) - 8} more)" if len(unrotated) > 8 else ""
            warnings.append(
                f"[fab.jlc] {len(unrotated)} part(s) in notorious KiCad-vs-JLC rotation "
                f"families are not in rot180: {shown}{more} — verify in JLC's DFM "
                f"preview (or set rot_verified = true once confirmed)"
            )
    return warnings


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
    args = ap.parse_args()

    cfg = _lib.load_config(args.config)
    fab_cfg = cfg.get("fab", {})
    cfg_dir = Path(args.config).resolve().parent
    board_path = Path(args.board)
    name = fab_cfg.get("name") or cfg.get("board", {}).get("name") or board_path.stem
    out_dir = Path(args.out) if args.out else cfg_dir / fab_cfg.get("out_dir", "fab")
    out_dir.mkdir(parents=True, exist_ok=True)
    # Strip, then rebuild. A file left from an earlier export (another layer
    # set, another board name) would be zipped and shipped with this one, and
    # the checker would read it as part of the package.
    stale = [f for f in out_dir.iterdir() if f.is_file() and (
        f.suffix.lower() in (".gbr", ".drl", ".gbrjob", ".d356")
        or f.name.endswith("-pos.csv") or f.name == SOURCE_STAMP)]
    if (out_dir / "jlcpcb").is_dir():
        stale += [f for f in (out_dir / "jlcpcb").iterdir()
                  if f.name.endswith(("_BOM.csv", "_CPL.csv"))]
    for f in stale:
        f.unlink()
    if stale:
        log(f"removed {len(stale)} file(s) from the previous export in {out_dir}")
    layers = fab_cfg.get("layers", DEFAULT_LAYERS)
    kcli = shlex.split(os.environ.get("KICAD_CLI", "kicad-cli"))

    # --- 1. pin the aux origin to the outline bottom-left (idempotent) ---
    import pcbnew

    board = pcbnew.LoadBoard(str(board_path))
    if board is None:
        _lib.fail(f"pcbnew returned None loading {board_path} — KiCad older than the board format?")
    x_left, y_bottom = _lib.board_frame(board)
    origin = pcbnew.VECTOR2I(pcbnew.FromMM(x_left), pcbnew.FromMM(y_bottom))
    ds = board.GetDesignSettings()
    if ds.GetAuxOrigin() != origin:
        ds.SetAuxOrigin(origin)
        pcbnew.SaveBoard(str(board_path), board)
        log(f"aux origin -> board bottom-left ({x_left:.3f}, {y_bottom:.3f}) kicad-mm")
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

    # --- 3. optional JLC assembly BOM/CPL ---
    jlc = fab_cfg.get("jlc")
    jlc_files = []
    rot_warnings: list[str] = []
    if jlc and jlc.get("bom_csv"):
        jdir = out_dir / "jlcpcb"
        jdir.mkdir(exist_ok=True)
        rot180 = set(jlc.get("rot180", []))
        rot_verified = bool(jlc.get("rot_verified", False))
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
        rows = list(csv.DictReader(open(bom_src, encoding="utf-8-sig")))
        bom_refs: set[str] = set()
        bom_footprints: dict[str, str] = {}
        bom_out = jdir / f"{name}_BOM.csv"
        with open(bom_out, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["Comment", "Designator", "Footprint", "LCSC Part #"])
            for r in rows:
                refs = r["Designator"].replace(",", " ").split()
                bom_refs.update(refs)
                for ref in refs:
                    bom_footprints[ref] = r.get("Footprint", "")
                w.writerow([r["Comment"], ",".join(refs), r["Footprint"], r["LCSC Part #"]])
        pos = list(csv.DictReader(open(pos_csv, encoding="utf-8")))
        kept, dropped = [], []
        for r in pos:
            ref = r["Ref"]
            if ref not in bom_refs:
                dropped.append(ref)  # CPL orphans (fiducials, holes) make fabs reject orders
                continue
            rot = float(r["Rot"])
            side_raw = (r.get("Side") or "top").strip().lower()
            layer = "bottom" if side_raw in ("bottom", "back") else "top"
            if ref in rot180:
                rot = (rot + 180.0) % 360.0
            kept.append([ref, r["Val"], r["Package"], r["PosX"], r["PosY"], f"{rot:g}", layer])
        cpl_out = jdir / f"{name}_CPL.csv"
        with open(cpl_out, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["Designator", "Comment", "Footprint", "Mid X", "Mid Y", "Rotation", "Layer"])
            w.writerows(kept)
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
        # Declared do-not-populate in board.toml ([parts.J5] dnp = true) ...
        dnp_refs = {str(ref) for ref, spec in (cfg.get("parts") or {}).items()
                    if isinstance(spec, dict) and spec.get("dnp")}
        dnp_in_bom = sorted(dnp_refs & bom_refs)
        if dnp_in_bom:
            _lib.fail(f"marked [parts.<ref>] dnp = true in board.toml but present in "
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
        stale_na = sorted(not_assembled_refs - set(dropped))
        if stale_na:
            _lib.fail(f"[fab.jlc] not_assembled names {stale_na}, not dropped from CPL "
                      f"(in bom.csv or not on board) -- remove stale entry")
        excused |= not_assembled_refs
        orphans = sorted(set(dropped) - built - excused)
        if orphans:
            _lib.fail(f"on the board but not in {bom_src.name}: {orphans}. They would "
                      f"be left out of the BOM and the CPL and not be assembled. Add "
                      f"them to {bom_src.name}, mark them [parts.<ref>] dnp = true, or "
                      f"list each under [fab.jlc] "
                      f"not_assembled = [{{ ref = \"...\", reason = \"...\" }}]")
        rot_warnings = check_jlc_rotations(kept, bom_footprints, rot180, rot_verified)
        for wmsg in rot_warnings:
            log(f"WARNING: {wmsg}")
        jlc_files = [bom_out.name, cpl_out.name]

    import hashlib
    import json
    (out_dir / SOURCE_STAMP).write_text(json.dumps({
        "board": board_path.name,
        "sha256": hashlib.sha256(board_path.read_bytes()).hexdigest(),
    }) + "\n", encoding="utf-8")

    # --- 4. zip ---
    zip_name = None
    if fab_cfg.get("zip", True):
        zip_path = out_dir / f"{name}_gerbers.zip"
        zip_path.unlink(missing_ok=True)
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted(out_dir.iterdir()):
                if f.suffix.lower() in (".gbr", ".drl", ".gbrjob", ".d356"):
                    z.write(f, f.name)
            n = len(z.namelist())
        log(f"zipped {n} files -> {zip_path.name}")
        zip_name = zip_path.name

    _lib.emit("export_fab", out_dir=str(out_dir), zip=zip_name, jlc=jlc_files,
              aux_origin=[x_left, y_bottom], rot_warnings=rot_warnings)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
