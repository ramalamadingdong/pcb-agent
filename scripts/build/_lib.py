"""Shared helpers for build passes.

Every pass in this directory satisfies the same contract (CONTRACT.md):
takes --board (or --schematic) and --netlist, reads
generalized parameters from board.toml via --config, is idempotent, exits
non-zero on failure, and prints exactly one JSON line on success so the
agent can verify what changed rather than assume.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import NoReturn

import _netlist
import _schema


def pass_parser(
    name: str,
    *,
    board: bool = True,
    schematic: bool = False,
    netlist: bool = True,
) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog=name)
    if board:
        ap.add_argument("--board", required=True, help="path to .kicad_pcb")
    if schematic:
        ap.add_argument("--schematic", required=True, help="path to .kicad_sch")
    if netlist:
        ap.add_argument("--netlist", default="netlist.csv")
    ap.add_argument("--config", default="board.toml", help="board.toml with the generalized parameters")
    return ap


# Set by the tests and CI: a pass that asks for a setting _schema.py does not
# list raises, so the list cannot fall behind the code.
STRICT_ENV = "PCB_AGENT_STRICT_SETTINGS"


def read_text(path: str | Path) -> str:
    """A file a person wrote or saved. Another encoding than UTF-8 is refused
    by name, and a byte-order mark is no part of it."""
    try:
        return _netlist.decode(Path(path).read_bytes(), str(path))
    except _netlist.NetlistError as exc:
        fail(str(exc))


def load_config(path: str | Path) -> dict:
    """board.toml, held to the list of settings that exist (_schema.py).

    A name no pass reads used to be ignored, so one wrong letter switched a
    rule off and every gate stayed green.
    """
    p = Path(path)
    if not p.exists():
        # Not {}: every tunable and every ledger lives in this file, so a
        # typo'd --config turned each checker into "nothing configured,
        # nothing failed". A board with no rules has an empty board.toml.
        fail(f"{p}: config not found")
    try:
        cfg = tomllib.loads(read_text(p))
    except tomllib.TOMLDecodeError as exc:
        fail(f"{p}: not valid TOML ({exc})")
    _merge_auto_floorplan(cfg, p)
    _apply_overrides(cfg)
    problems = _schema.check(cfg)
    if problems:
        fail(f"{p}: {len(problems)} setting(s) nothing would read as written "
             f"(all of them are listed in docs/settings.md):\n  " + "\n  ".join(problems))
    return _schema.strict(cfg) if os.environ.get(STRICT_ENV) else cfg


# route.py's retry ladder re-runs the route with one input nudged. The nudge
# has to reach every pass it runs (and every hook), and each of those reads
# board.toml itself, so it travels in the environment and is folded in here,
# in the one reader. Tables merge key by key; anything else replaces.
OVERRIDE_ENV = "PCB_AGENT_CONFIG_OVERRIDES"


def _apply_overrides(cfg: dict) -> None:
    raw = os.environ.get(OVERRIDE_ENV)
    if not raw:
        return
    try:
        over = json.loads(raw)
    except json.JSONDecodeError as exc:
        fail(f"{OVERRIDE_ENV} is not valid JSON ({exc})")
    if not isinstance(over, dict):
        fail(f"{OVERRIDE_ENV} must be a JSON object of board.toml tables")

    def merge(dst: dict, src: dict) -> None:
        for k, v in src.items():
            if isinstance(v, dict) and isinstance(dst.get(k), dict):
                merge(dst[k], v)
            else:
                dst[k] = v

    merge(cfg, over)


def footprint_lib(cfg: dict, board: Path, config_path: str | Path | None = None) -> Path:
    """The vendored footprint library for this project.

    Resolution order:
      1. `[libs]`: `<out_dir>/<name>.pretty`, the one make_libs writes, relative
         to config_path's directory (board.parent when it is omitted).
      2. `[project] footprint_lib` in board.toml (relative to board.parent), for
         a board whose library make_libs did not write.
      3. The single `*.pretty` directory beside the board.

    Both settings may be there only if they name the same folder. When a copied
    board kept the old `footprint_lib`, the pads of a corrected footprint were
    put back where the old library had them, and the pad check, reading the
    same old library, passed them.
    """
    raw = (cfg.get("project") or {}).get("footprint_lib")
    libs = cfg.get("libs") or {}
    own = None
    if libs.get("name"):
        base = Path(config_path).resolve().parent if config_path else board.parent
        own = base / str(libs.get("out_dir", ".")) / f"{libs['name']}.pretty"
        if raw and (Path(raw).name != own.name or (
                base.resolve() == board.parent.resolve()
                and (board.parent / raw).resolve() != own.resolve())):
            fail(f"two settings name the footprint library and they differ: make_libs writes "
                 f"{own.name} ([libs]), [project] footprint_lib says {raw}. Delete footprint_lib")
        if own.is_dir():
            return own
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else (board.parent / p)
    found = sorted(q for q in board.parent.glob("*.pretty") if q.is_dir())
    if len(found) == 1:
        return found[0]
    if not found:
        fail(
            f"no *.pretty footprint library beside {board} — "
            "run make_libs first, or set [project] footprint_lib in board.toml"
        )
    fail(
        f"{len(found)} *.pretty libraries beside {board} "
        f"({', '.join(q.name for q in found)}) — name one in [project] footprint_lib"
    )


def footprint_files(root: Path, lib: str, name: str) -> list[Path]:
    """The .kicad_mod files under one search root whose library and footprint
    name match these glob patterns, best first."""
    hits = sorted(root.glob(f"{name}.kicad_mod")) if lib == "*" else []
    # <root>/<Lib>.pretty/<name>.kicad_mod — a stock library tree.
    hits += sorted(root.glob(f"{lib}.pretty/{name}.kicad_mod"))
    # <root>/<LCSC>/<LCSC>.pretty/<name>.kicad_mod — an easyeda2kicad cache.
    hits += sorted(root.glob(f"*/{lib}.pretty/{name}.kicad_mod"))
    return list(dict.fromkeys(hits))


def _merge_auto_floorplan(cfg: dict, config_path: Path) -> None:
    """Fold `[floorplan] auto_file` into `[[floorplan.place]]`.

    autoplace.py writes its placements to a file of their own, so a tool
    never rewrites the board.toml a person maintains. Merging here means
    every pass (floorplan, place, flip_sides, direct_connect, the checkers)
    sees one floorplan without knowing there are two files. An entry in
    board.toml wins over an auto entry for the same ref, and each merged
    entry carries `auto = true` so autoplace knows the part is its own to
    move again. No file yet is not an error: nothing has been placed yet.
    """
    fp = cfg.get("floorplan")
    if not isinstance(fp, dict) or not fp.get("auto_file"):
        return
    path = config_path.resolve().parent / str(fp["auto_file"])
    if not path.exists():
        return
    try:
        auto = tomllib.loads(read_text(path))
    except tomllib.TOMLDecodeError as exc:
        fail(f"{path}: not valid TOML ({exc}). Re-run `make autoplace`")
    place = fp.setdefault("place", [])
    if not isinstance(place, list):
        fail(f"{config_path}: [floorplan] place must be a list (use [[floorplan.place]])")
    have = {str(e.get("ref", "")).strip() for e in place if isinstance(e, dict)}
    for e in (auto.get("floorplan") or {}).get("place") or []:
        if not isinstance(e, dict):
            continue
        ref = str(e.get("ref", "")).strip()
        if ref and ref not in have:
            have.add(ref)
            place.append({**e, "auto": True})


def netlist_rows(path: str | Path) -> list[_netlist.Row]:
    """Every row of netlist.csv with its PinName, Direct and Note, validated."""
    try:
        return _netlist.load(path)
    except _netlist.NetlistError as exc:
        fail(str(exc))


def read_netlist(path: str | Path) -> list[tuple[str, str, str]]:
    """[(net, ref, pin)] from netlist.csv, validated. See _netlist.parse for
    what a netlist may not say."""
    return [(r.net, r.ref, r.pin) for r in netlist_rows(path)]


def netlist_pads(path: str | Path, cfg: dict) -> dict[tuple[str, str], _netlist.Row]:
    """{(ref, pad number): row}, [[pin_alias]] applied. For every pass that
    looks a netlist pin up on the board. See _netlist.by_pad."""
    try:
        return _netlist.by_pad(netlist_rows(path), cfg.get("pin_alias") or [])
    except _netlist.NetlistError as exc:
        fail(str(exc))


def part_spec(cfg: dict, ref: str) -> dict:
    """[parts.<REF>] over the [[part_rules]] entry for its prefix.

    The part's own entry wins key by key, so a board can give one capacitor
    another footprint without repeating the symbol. One function, because the
    library pass and the schematic pass each had a copy: had they parted, the
    board would carry one footprint and the schematic would name another.
    """
    spec = dict((cfg.get("parts") or {}).get(ref) or {})
    m = re.match(r"[A-Za-z_]+", ref)
    for rule in cfg.get("part_rules") or []:
        if m and rule.get("prefix") == m.group(0):
            for key, value in rule.items():
                if key != "prefix":
                    spec.setdefault(key, value)
            break
    return spec


def natural(s: str) -> list:
    """R2 before R10."""
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s)]


def some(names, n: int = 12) -> str:
    """The first few of these and how many more there are, for a message."""
    names = list(names)
    return ", ".join(names[:n]) + (f" and {len(names) - n} more" if len(names) > n else "")


def is_connector(cfg: dict, ref: str) -> bool:
    """Does this ref read as a connector ([connector_policy] prefixes)?"""
    prefixes = _schema.settings(cfg, "connector_policy")["prefixes"]
    return re.fullmatch(r"(?:" + "|".join(re.escape(str(p)) for p in prefixes)
                        + r")\d+[A-Za-z]?", ref) is not None


def fiducial_sites(cfg: dict) -> list[tuple[str, str, float, float]]:
    """[(ref, "top" or "bottom", x, y)] of the marks add_fiducials places, in
    board-frame mm. One numbering over both sides, the top first. (The mounting
    holes' list is add_mounting_holes.sites.)"""
    fd = cfg.get("fiducials") or {}
    at = [(side, float(p[0]), float(p[1]))
          for side, key in (("top", "positions"), ("bottom", "bottom_positions"))
          for p in fd.get(key) or []]
    return [(f"{fd.get('ref_prefix', 'FID')}{i}", *m) for i, m in enumerate(at, 1)]


def load_bom(path: Path, sc: dict | None = None, form: str = "") -> dict[str, dict]:
    """ref -> {value, properties, line} from an assembly BOM.

    `sc` is [schematic], which may name the columns: every distributor's
    export has its own, and a name it does not have is refused. One row may
    cover several parts, separated by spaces or commas. A part on two rows is
    refused: the fab fits one of them, and not even the BOM says which.
    `form` says what a BOM whose columns are fixed has to look like: the one that
    parts are ordered by, so a row in it with a part number and no part is refused.
    """
    if not path.is_file():
        fail(f"{path}: there is no such BOM")
    sc = sc or {}
    ref_col = str(sc.get("bom_designator_column", "Designator"))
    value_col = str(sc.get("bom_value_column", "Comment"))
    prop_cols: dict[str, str] = sc.get("bom_property_columns") or {}

    out: dict[str, dict] = {}
    twice: list[str] = []
    idle: list[str] = []
    reader = csv.DictReader(io.StringIO(read_text(path), newline=""), strict=True)
    try:
        # `Designator ` is what some programs write, and no setting can say that.
        have = reader.fieldnames = [name.strip() for name in reader.fieldnames or []]
        for key, col in (("bom_designator_column", ref_col),
                         ("bom_value_column", value_col if "bom_value_column" in sc else None),
                         *(("bom_property_columns", c) for c in prop_cols.values())):
            if col is not None and have.count(col) != 1:
                fail(f"{path}: {'more than one' if col in have else 'no'} {col!r} column (it has: "
                     f"{', '.join(have)}). " + (form or f"Set [schematic] {key}"))
        for row in reader:
            props = {k: (row.get(col) or "").strip() for k, col in prop_cols.items()}
            refs = [ref for ref in re.split(r"[,\s]+", row.get(ref_col) or "") if ref]
            if form and not refs and props.get("lcsc"):
                idle.append(f"line {reader.line_num} ({props['lcsc']})")
            for ref in refs:
                if ref in out:
                    twice.append(f"{ref} (line {out[ref]['line']} and line {reader.line_num})")
                    continue
                out[ref] = {"value": (row.get(value_col) or "").strip(),
                            "properties": {k: v for k, v in props.items() if v},
                            "line": reader.line_num}
    except csv.Error as exc:
        fail(f"{path}:{reader.line_num}: a quote in this row is not closed, or text follows "
             f"a closed one ({exc})")
    if twice:
        fail(f"{path}: on more than one row: {', '.join(twice)}. One row per part")
    if idle:
        fail(f"{path}: {some(idle)} has a part number and no {ref_col}. Write the parts it is for, or take the "
             f"row out: the fab fits what a designator names")
    return out


def kicad_cli() -> list[str]:
    """KiCad's command line tool, from $KICAD_CLI when that is set."""
    cli = shlex.split(os.environ.get("KICAD_CLI", "kicad-cli"))
    if shutil.which(cli[0]) is None:
        fail(f"{cli[0]}: not on PATH (set KICAD_CLI)")
    return cli


def kicad_netlist(sch: str | Path, out: str | Path) -> None:
    """KiCad's own netlist of a schematic, written to `out`."""
    out = Path(out)
    out.unlink(missing_ok=True)
    proc = subprocess.run(
        [*kicad_cli(), "sch", "export", "netlist", "--format", "kicadsexpr",
         "-o", str(out), str(sch)], capture_output=True, text=True)
    if proc.returncode != 0 or not out.exists():
        fail(f"KiCad could not read {sch} (exit {proc.returncode}): "
             f"{(proc.stderr or proc.stdout).strip()[-400:]}")


def schematic_nets(sch: str | Path) -> dict[tuple[str, str], str]:
    """{(ref, pin number): net} of a schematic as KiCad itself reads it. A pin
    that is joined to nothing is on a net called `unconnected-(...)`.

    KiCad, and not the library that wrote the file: a reader that shares the
    writer's idea of where a pin is agrees with it about a label that touches
    nothing.
    """
    import _boardtext

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "schematic.net"
        kicad_netlist(sch, out)
        tree = _boardtext.parse_sexp(out.read_text(encoding="utf-8"))
    nets: dict[tuple[str, str], str] = {}
    for group in _boardtext.kids(tree, "nets"):
        for net in _boardtext.kids(group, "net"):
            name = _boardtext.kids(net, "name")[0][1]
            for node in _boardtext.kids(net, "node"):
                pin = (_boardtext.kids(node, "ref")[0][1], _boardtext.kids(node, "pin")[0][1])
                nets[pin] = str(name)
    return nets


SUPPORTED_LAYER_COUNTS = (2, 4, 6)


def copper_layers(cfg: dict) -> list[str]:
    """The board's copper layers, top to bottom, in board.toml spelling.

    ``[layers] copper`` when it is written; otherwise derived from
    ``[build] layers`` (2, 4 or 6): F_Cu, In1_Cu .. In<n-2>_Cu, B_Cu. With
    neither, a refusal: one pass took two layers for the default and the rest
    four, so a board could lose the plane its own files asked for. Every pass
    that needs the list asks here, so a six-layer board is six layers to all
    of them.
    """
    given = [canon_layer(x) for x in (cfg.get("layers") or {}).get("copper") or []]
    n = (cfg.get("build") or {}).get("layers")
    if n is None and not given:
        fail("board.toml does not say how many copper layers the board has: "
             "[build] layers = 2, 4 or 6")
    n = len(given) if n is None else int(n)
    if n not in SUPPORTED_LAYER_COUNTS:
        fail(f"[build] layers must be one of {SUPPORTED_LAYER_COUNTS}, got {n}")
    names = ["F_Cu"] + [f"In{i}_Cu" for i in range(1, n - 1)] + ["B_Cu"]
    if given and given != names:
        fail(f"[layers] copper lists {', '.join(given)}, and a board of {n} layers has "
             f"{', '.join(names)}, top to bottom. Leave the list out")
    return names


def canon_layer(name: str) -> str:
    """`In1.Cu` and `In1_Cu` are one layer. Compare names in this form."""
    return str(name).strip().replace(".", "_")


def kicad_layer(name: str) -> str:
    """The same name as KiCad writes it."""
    return str(name).strip().replace("_", ".")


def plane_layers(cfg: dict) -> list[str]:
    """`[layers] planes`, in board.toml spelling and in the order written.

    Asked for here because the passes that compared the raw names took
    `In1.Cu` for a routing layer and laid tracks on the plane.
    """
    planes = [canon_layer(n) for n in (cfg.get("layers") or {}).get("planes") or []]
    if not planes:
        return []
    copper = copper_layers(cfg)
    unknown = [n for n in planes if n not in copper]
    if unknown:
        fail(f"[layers] planes names {', '.join(unknown)}, and this board has "
             f"{', '.join(copper)}")
    return planes


def emit(name: str, **changed) -> None:
    """The one JSON line. Everything else a pass prints goes to stderr."""
    print(json.dumps({"pass": name, **changed}))


def fail(msg: str, code: int = 1) -> NoReturn:
    print(msg, file=sys.stderr)
    raise SystemExit(code)


def assert_net_table(board_path: str | Path) -> int:
    """Fail loudly if a board write stripped the top-level net table.

    One KiCad operation rewrites the board into a stripped format that
    drops it. KiCad opens the file fine, DRC runs fine, every fab export
    works — and the router then reports "nets to route: 0" and does
    nothing, silently. Run this after every pass that writes the board.
    """
    text = Path(board_path).read_text(encoding="utf-8", errors="replace")
    # Two dialects exist:
    #   1. The top-level numbered table `(net <id> "<name>")` (kct and KiCad
    #      <= 9), at depth 1 (one tab or 1-4 spaces of indentation, id >= 1,
    #      non-empty name). Checking top-level depth prevents pad-level
    #      `(net 1 "GND")` or duplicate `(net 0 "")` from hiding a stripped
    #      top-level table.
    #   2. The name-only references `(net "<name>")` that pcbnew 10's
    #      SaveBoard writes (no top-level table at all). Count distinct
    #      non-empty, non-unconnected net names so `unconnected-...` alone
    #      cannot pass.
    numbered = {
        m.group(1)
        for m in re.finditer(r'^(?:\t| {1,4})\(net\s+([1-9]\d*)\s+"([^"]+)"\s*\)', text, re.M)
        if not m.group(2).startswith("unconnected-")
    }
    named = {
        m.group(1)
        for m in re.finditer(r'\(net\s+"([^"]+)"\s*\)', text)
        if not m.group(1).startswith("unconnected-")
    }
    if not numbered and not named:
        fail(
            f"{board_path}: net table is empty (0 numbered top-level, 0 named "
            "net entries) — a board write stripped it; the router would "
            "silently no-op"
        )
    return max(len(numbered), len(named))


def board_frame(board) -> tuple[float, float]:
    """(x_left, y_bottom) of the Edge.Cuts centerline bbox, in KiCad mm.

    board.toml speaks ONE coordinate frame everywhere: origin at the
    board's bottom-left corner, X right, Y UP — the frame of a drill
    file or gerber exported with the aux origin at that corner, and the
    frame `[frame].outline_bbox` asserts. KiCad pages run Y DOWN, so a
    pass consuming config coordinates converts:
        kicad_x = x_left + bx ; kicad_y = y_bottom - by
    Never write a config rectangle straight into pcbnew coordinates —
    the checker would then inspect the mirror image of where you drew.

    Uses GetBoardPolygonOutlines() rather than GetBoardEdgesBoundingBox():
    the latter inflates the box by half the Edge.Cuts stroke width (0.05 mm
    for a 0.1 mm line), shifting pcbnew passes relative to floorplan.py,
    add_mounting_holes.py, and _boardtext.py which all read centerlines.
    """
    import pcbnew

    ps = pcbnew.SHAPE_POLY_SET()
    if board.GetBoardPolygonOutlines(ps, True) and ps.OutlineCount() > 0:
        bbox = ps.BBox()
    else:
        bbox = board.GetBoardEdgesBoundingBox()
    if bbox.GetWidth() <= 0 or bbox.GetHeight() <= 0:
        fail("board has no Edge.Cuts outline — cannot establish board frame")
    return (
        pcbnew.ToMM(bbox.GetLeft()),
        pcbnew.ToMM(bbox.GetBottom()),
    )


def to_kicad_xy(frame: tuple[float, float], bx: float, by: float) -> tuple[float, float]:
    """Board-frame (bottom-left, Y-up) -> KiCad page mm (Y-down)."""
    x_left, y_bottom = frame
    return (x_left + bx, y_bottom - by)


def text_sha(path: str | Path) -> str:
    """The sha256 of a text, not of its line ends: git may write a checkout with
    others. Read in pieces, because a table may be larger than the memory."""
    sha, left = hashlib.sha256(), b""
    with open(path, "rb") as f:
        while piece := f.read(1 << 20):
            piece = left + piece
            left = b"\r" if piece.endswith(b"\r") else b""
            sha.update(piece[:len(piece) - len(left)].replace(b"\r\n", b"\n"))
    sha.update(left)
    return sha.hexdigest()


def write_text_atomic(path: str | Path, text: str) -> None:
    """Write a text build output so a crash leaves the old file, not half a file.

    Written to a sibling temp file and moved over the target with os.replace,
    which is atomic on one filesystem. newline="" so a Windows run cannot
    re-encode line endings (see repair_pads).

    For text writes only. pcbnew.SaveBoard can't be pointed at a temp name:
    it also writes <name>.kicad_pro / .kicad_prl beside it and stamps the temp
    name into the project's meta.filename (measured on KiCad 10.0.5).

    The file keeps the mode it had, and a new one gets the usual mode: a
    temporary file is readable by its owner only, and so were the boards.
    """
    p = Path(path)
    try:
        mode = stat.S_IMODE(p.stat().st_mode)
    except FileNotFoundError:
        mask = os.umask(0)
        os.umask(mask)
        mode = 0o666 & ~mask
    fd, tmp_name = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.", suffix=".partial")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, p)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def load_board(path: str | Path):
    """pcbnew.LoadBoard, or fail(). When a process loads its second board, and each
    one after that, wxWidgets says of a dozen kinds of pictures that it knows them
    already. That was a third of what `make route` prints, and is left out."""
    import pcbnew
    sys.stderr.flush()
    with tempfile.TemporaryFile() as said:
        stderr = os.dup(2)
        os.dup2(said.fileno(), 2)
        try:
            b = pcbnew.LoadBoard(str(path))
        finally:
            os.dup2(stderr, 2)
            os.close(stderr)
            said.seek(0)
            for line in said:
                if b"Debug: Adding duplicate image handler" not in line:
                    os.write(2, line)
    if b is None:
        fail(f"pcbnew could not load {path} (KiCad major mismatch?)")
    return b


def unrouted_nets(board_path: str | Path, clusters: bool = False) -> dict:
    """What is still unconnected, measured by pcbnew and not by the router.

    Zones are filled IN MEMORY first (nothing is saved): pads that reach each
    other only through a pour are connected, and an unfilled board would
    report every plane net as broken.

    Two numbers, because they count different things and both are real:
      * ``nets``: per net, pad clusters - 1, i.e. the links still missing
        between pads. Found by a transitive walk over GetConnectedItems.
        GetConnectedPads alone returns only pads touching directly, and
        called 113 links missing on a fully routed board.
      * ``ratsnest_unconnected``: GetUnconnectedCount, which also counts
        copper that belongs to no pad (a fanout via, a zone island).
    On the example's routed board both are 0. On its pre-route snapshot
    they are 89 and 93.

    ``clusters=True`` adds, per broken net, its islands of connected pads as
    lists of (ref, pad, x_mm, y_mm), for drawing a ratsnest.
    """
    import pcbnew

    b = load_board(board_path)
    pcbnew.ZONE_FILLER(b).Fill(b.Zones())
    b.BuildConnectivity()
    conn = b.GetConnectivity()

    by_net: dict[str, list] = {}
    for fp in b.GetFootprints():
        for p in fp.Pads():
            if p.GetNetCode() > 0:
                by_net.setdefault(p.GetNetname(), []).append(p)

    missing: dict[str, int] = {}
    islands: dict[str, list] = {}
    for net, pads in by_net.items():
        by_id = {p.m_Uuid.AsString(): p for p in pads}
        reached: set[str] = set()
        groups = []
        for p in pads:
            if p.m_Uuid.AsString() in reached:
                continue
            seen = {p.m_Uuid.AsString()}
            stack = [p]
            while stack:
                for q in conn.GetConnectedItems(stack.pop()):
                    k = q.m_Uuid.AsString()
                    if k not in seen:
                        seen.add(k)
                        stack.append(q)
            group = seen & by_id.keys()
            reached |= group
            groups.append(group)
        if len(groups) > 1:
            missing[net] = len(groups) - 1
            if clusters:
                islands[net] = [
                    [(by_id[k].GetParentFootprint().GetReference(), by_id[k].GetNumber(),
                      pcbnew.ToMM(by_id[k].GetPosition().x),
                      pcbnew.ToMM(by_id[k].GetPosition().y)) for k in sorted(g)]
                    for g in groups
                ]

    out = {
        "nets": dict(sorted(missing.items(), key=lambda t: (-t[1], t[0]))),
        "pad_links_missing": sum(missing.values()),
        "ratsnest_unconnected": conn.GetUnconnectedCount(False),
    }
    if clusters:
        out["clusters"] = islands
    return out


def off_angle(dx_mm: float, dy_mm: float, tol_deg: float = 0.5) -> bool:
    """True if a segment is not within tol of a multiple of 45 degrees."""
    import math

    if math.hypot(dx_mm, dy_mm) < 0.05:     # too short to have a direction
        return False
    ang = math.degrees(math.atan2(dy_mm, dx_mm)) % 45.0
    return min(ang, 45.0 - ang) > tol_deg


def track_stats(board) -> dict:
    """Via count, copper length, and segments not at a multiple of 45 deg.

    ``board`` is a loaded pcbnew BOARD. Freerouting emits 45-degree geometry;
    an off-angle segment was drawn by a completion pass (finish_routes) and
    is worth a look, not an error: it can be a legitimate short escape.
    """
    import math

    import pcbnew

    vias = 0
    length = 0.0
    off: list[dict] = []
    for t in board.GetTracks():
        if isinstance(t, pcbnew.PCB_VIA):
            vias += 1
            continue
        if isinstance(t, pcbnew.PCB_ARC):
            length += pcbnew.ToMM(t.GetLength())
            continue
        s, e = t.GetStart(), t.GetEnd()
        dx, dy = pcbnew.ToMM(e.x - s.x), pcbnew.ToMM(e.y - s.y)
        seg = math.hypot(dx, dy)
        length += seg
        if seg < 0.05:
            continue
        if off_angle(dx, dy):
            off.append({"net": t.GetNetname(), "layer": t.GetLayerName(),
                        "x": round(pcbnew.ToMM(s.x), 3), "y": round(pcbnew.ToMM(s.y), 3),
                        "length_mm": round(seg, 3)})
    return {"vias": vias, "track_length_mm": round(length, 2),
            "off_angle_segments": off}


def count_segments(board_path: str | Path) -> int:
    """Copper segment/arc count, for before/after router verification —
    a correct net list plus zero new copper is a silent no-op."""
    text = Path(board_path).read_text(encoding="utf-8", errors="replace")
    return len(re.findall(r"^\s*\((?:segment|arc)\s", text, re.M))


def sync_project_rules(doc: dict, cfg: dict) -> dict[str, float]:
    """Sync board.design_settings.rules in a .kicad_pro dict from board.toml.

    kct defaults .kicad_pro to 0.5 / 0.3 mm vias even when [rules] or
    [[fanout.target]] asks for 0.45 / 0.20 mm (guaranteed DRC errors on
    0.5 mm-pitch packages). Explicit [rules] entries win unconditionally;
    otherwise min_via_diameter, min_through_hole_diameter, min_track_width,
    and min_via_annular_width are lowered to accommodate the smallest
    configured values across [route], [[fanout.target]], [[fanout.thermal_vias]],
    and [fanout] auto-discovery.

    Two are raised instead. DRC's edge clearance follows [route]
    edge_clearance_mm above KiCad's 0.5, or the wider edge a board asks for
    is a wish. And min_clearance is the fab's smallest gap: a pad or a
    footprint may carry a clearance of its own, DRC takes it over the net
    class, and nothing else stops it from being smaller than can be made.
    min_hole_to_hole is the fab's too, not KiCad's 0.25: DRC fails on it,
    and it should fail what cannot be drilled.

    Returns a dict of the rule keys that were set or updated.
    """
    import _rules

    route_cfg = cfg.get("route") or {}
    fanout_cfg = cfg.get("fanout") or {}
    explicit = {k.removesuffix("_mm"): float(v)
                for k, v in _schema.settings(cfg, "rules").items()
                if k in _schema.TABLES["rules"].keys}

    via_sizes: list[float] = []
    via_drills: list[float] = []
    via_pairs: list[tuple[float, float]] = []
    track_widths: list[float] = []

    if route_cfg.get("via_size_mm") is not None:
        via_sizes.append(float(route_cfg["via_size_mm"]))
    if route_cfg.get("via_drill_mm") is not None:
        via_drills.append(float(route_cfg["via_drill_mm"]))
    if route_cfg.get("via_size_mm") is not None and route_cfg.get("via_drill_mm") is not None:
        via_pairs.append((float(route_cfg["via_size_mm"]), float(route_cfg["via_drill_mm"])))
    if route_cfg.get("track_width_mm") is not None:
        track_widths.append(float(route_cfg["track_width_mm"]))

    if route_cfg.get("small_via_size_mm") is not None and route_cfg.get("small_via_drill_mm") is not None:
        via_sizes.append(float(route_cfg["small_via_size_mm"]))
        via_drills.append(float(route_cfg["small_via_drill_mm"]))
        via_pairs.append((float(route_cfg["small_via_size_mm"]), float(route_cfg["small_via_drill_mm"])))

    for t in fanout_cfg.get("target") or []:
        if not isinstance(t, dict):
            continue
        vd = t.get("via_size_mm")
        vdr = t.get("via_drill_mm")
        tw = t.get("track_width_mm")
        if vd is not None:
            via_sizes.append(float(vd))
        if vdr is not None:
            via_drills.append(float(vdr))
        if vd is not None and vdr is not None:
            via_pairs.append((float(vd), float(vdr)))
        if tw is not None:
            track_widths.append(float(tw))

    for tv in fanout_cfg.get("thermal_vias") or []:
        if not isinstance(tv, dict):
            continue
        vd = tv.get("via_size_mm")
        vdr = tv.get("via_drill_mm")
        if vd is not None:
            via_sizes.append(float(vd))
        if vdr is not None:
            via_drills.append(float(vdr))
        if vd is not None and vdr is not None:
            via_pairs.append((float(vd), float(vdr)))

    if fanout_cfg.get("auto_pitch_below_mm") is not None:
        via_sizes.append(float(fanout_cfg.get("min_via_size_mm", 0.45)))
        via_drills.append(float(fanout_cfg.get("min_via_drill_mm", 0.20)))
        if fanout_cfg.get("default_track_width_mm") is not None:
            track_widths.append(float(fanout_cfg["default_track_width_mm"]))

    raised: dict[str, float] = {}
    edge = float(route_cfg.get("edge_clearance_mm") or 0.0)
    if edge > _rules.KICAD_EDGE_MM:
        raised["min_copper_edge_clearance"] = edge
    if (cfg.get("build") or {}).get("layers") or (cfg.get("layers") or {}).get("copper"):
        limits = _rules.fab_limits(cfg, len(copper_layers(cfg)))
        raised["min_clearance"] = limits["space_min_mm"]
        explicit.setdefault("min_hole_to_hole", limits["hole_to_hole_min_mm"])
    raised = {k: v for k, v in raised.items() if k not in explicit}

    if not (explicit or raised or via_sizes or via_drills or track_widths):
        return {}

    board_sec = doc.setdefault("board", {})
    if not isinstance(board_sec, dict):
        board_sec = {}
        doc["board"] = board_sec
    ds = board_sec.setdefault("design_settings", {})
    if not isinstance(ds, dict):
        ds = {}
        board_sec["design_settings"] = ds
    rules = ds.setdefault("rules", {})
    if not isinstance(rules, dict):
        rules = {}
        ds["rules"] = rules

    applied: dict[str, float] = {}
    for k, v in explicit.items():
        rules[k] = v
        applied[k] = v
    for k, v in raised.items():
        rules[k] = applied[k] = max(float(rules.get(k) or 0.0), v)

    if "min_via_diameter" not in explicit and via_sizes:
        cur = float(rules.get("min_via_diameter", 0.5))
        want = min(cur, min(via_sizes))
        rules["min_via_diameter"] = want
        applied["min_via_diameter"] = want

    if "min_through_hole_diameter" not in explicit and via_drills:
        cur = float(rules.get("min_through_hole_diameter", 0.3))
        want = min(cur, min(via_drills))
        rules["min_through_hole_diameter"] = want
        applied["min_through_hole_diameter"] = want

    if "min_track_width" not in explicit and track_widths:
        cur = float(rules.get("min_track_width", 0.2))
        want = min(cur, min(track_widths))
        if want < cur or "min_track_width" in rules:
            rules["min_track_width"] = want
            applied["min_track_width"] = want

    if "min_via_annular_width" not in explicit and via_pairs:
        annulars = [round((vd - vdr) / 2.0, 4) for vd, vdr in via_pairs if vd > vdr]
        if annulars:
            cur = float(rules.get("min_via_annular_width", 0.1))
            want = min(cur, min(annulars))
            if want < cur:
                rules["min_via_annular_width"] = want
                applied["min_via_annular_width"] = want

    return applied
