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
import io
import json
import os
import re
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import NoReturn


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


def load_config(path: str | Path) -> dict:
    p = Path(path)
    if not p.exists():
        # Not {}: every tunable and every ledger lives in this file, so a
        # typo'd --config turned each checker into "nothing configured,
        # nothing failed". A board with no rules has an empty board.toml.
        fail(f"{p}: config not found")
    try:
        cfg = tomllib.loads(p.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        fail(f"{p}: not valid TOML ({exc})")
    _merge_auto_floorplan(cfg, p)
    _apply_overrides(cfg)
    return cfg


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
      1. `[project] footprint_lib` in board.toml (relative to board.parent).
      2. `[libs]` (`out_dir` + `name` -> `<name>.pretty`), resolved relative to
         config_path's directory (or board.parent when config_path is omitted),
         if that directory exists.
      3. The single `*.pretty` directory beside the board.
    """
    raw = (cfg.get("project") or {}).get("footprint_lib")
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else (board.parent / p)
    libs = cfg.get("libs") or {}
    if isinstance(libs, dict) and libs.get("name"):
        base = Path(config_path).resolve().parent if config_path else board.parent
        cand = base / str(libs.get("out_dir", ".")) / f"{libs['name']}.pretty"
        if cand.is_dir():
            return cand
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
        auto = tomllib.loads(path.read_text(encoding="utf-8"))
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


# Spellings of "no connect" that are NOT the one the pipeline understands.
# Every pass treats exactly `NC` as "leave this pin floating"; anything else
# is a net name, so `nc,U2,7` and `nc,U5,3` would be wired TOGETHER.
_NC_LOOKALIKES = {"NC", "N/C", "N.C.", "N.C", "DNC", "NOCONNECT", "NO_CONNECT",
                  "NO-CONNECT", "NO CONNECT"}


def read_netlist(path: str | Path) -> list[tuple[str, str, str]]:
    """[(net, ref, pin)] from netlist.csv, validated. The one reader.

    netlist.csv is the source of truth, so what it says is checked once,
    here, rather than differently in each pass:

      * read with the csv module (utf-8-sig, handling BOM and quoted multiline
        notes), so a quoted field means the same thing to every pass;
      * the header is the row whose first three fields are Net,RefDes,Pin --
        not any line starting "Net,", which silently dropped a net named Net;
      * Net, RefDes and Pin must all be present;
      * a pin appears on ONE row. Two rows for the same (RefDes, Pin) put
        two labels on one pin and short the nets, and no later check objects;
      * "no connect" is spelled `NC`, exactly.
    """
    p = Path(path)
    if not p.exists():
        fail(f"{p}: netlist not found")
    rows: list[tuple[str, str, str]] = []
    seen: dict[tuple[str, str], tuple[int, str]] = {}
    errors: list[str] = []
    text = p.read_text(encoding="utf-8-sig")
    reader = csv.reader(io.StringIO(text, newline=""))
    for raw_f in reader:
        lineno = reader.line_num
        if not raw_f or not any(c.strip() for c in raw_f):
            continue
        if raw_f[0].lstrip().startswith("#"):
            continue
        f = [x.strip() for x in raw_f]
        if [x.lower() for x in f[:3]] == ["net", "refdes", "pin"]:
            continue
        if len(f) < 3 or not f[0] or not f[1] or not f[2]:
            fail(f"{p}:{lineno}: expected at least Net,RefDes,Pin — got {','.join(raw_f)!r}")
        net, ref, pin = f[0], f[1], f[2]
        if net != "NC" and net.upper() in _NC_LOOKALIKES:
            errors.append(f"{p}:{lineno}: net {net!r} on {ref}.{pin} — a no-connect is "
                          f"spelled NC exactly; as written this is a real net that "
                          f"ties every {net!r} pin together")
        if (ref, pin) in seen:
            first_line, first_net = seen[(ref, pin)]
            what = ("the same row twice" if first_net == net
                    else f"on {first_net!r} (line {first_line}) and {net!r}")
            errors.append(f"{p}:{lineno}: {ref}.{pin} has more than one row: {what}. "
                          f"One row per pin")
        else:
            seen[(ref, pin)] = (lineno, net)
        rows.append((net, ref, pin))
    if errors:
        fail("\n".join(errors[:20])
             + (f"\n... and {len(errors) - 20} more" if len(errors) > 20 else ""))
    if not rows:
        fail(f"{p}: no netlist rows")
    return rows


SUPPORTED_LAYER_COUNTS = (2, 4, 6)


def copper_layers(cfg: dict) -> list[str]:
    """The board's copper layers, top to bottom, in board.toml spelling.

    ``[layers] copper`` when it is written; otherwise derived from
    ``[build] layers`` (2, 4 or 6): F_Cu, In1_Cu .. In<n-2>_Cu, B_Cu. With
    neither, four layers, which is what every pass assumed before there was
    one place to ask. Every pass that needs the list asks here, so a
    six-layer board is six layers to all of them.
    """
    lay = cfg.get("layers") or {}
    if lay.get("copper"):
        return [str(n) for n in lay["copper"]]
    n = (cfg.get("build") or {}).get("layers")
    if n is None:
        n = 4
    n = int(n)
    if n not in SUPPORTED_LAYER_COUNTS:
        fail(f"[build] layers must be one of {SUPPORTED_LAYER_COUNTS}, got {n}")
    return ["F_Cu"] + [f"In{i}_Cu" for i in range(1, n - 1)] + ["B_Cu"]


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


def write_text_atomic(path: str | Path, text: str) -> None:
    """Write a text build output so a crash leaves the old file, not half a file.

    Written to a sibling temp file and moved over the target with os.replace,
    which is atomic on one filesystem. newline="" so a Windows run cannot
    re-encode line endings (see repair_pads).

    For text writes only. pcbnew.SaveBoard can't be pointed at a temp name:
    it also writes <name>.kicad_pro / .kicad_prl beside it and stamps the temp
    name into the project's meta.filename (measured on KiCad 10.0.5).
    """
    p = Path(path)
    fd, tmp_name = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.", suffix=".partial")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.replace(tmp, p)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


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

    b = pcbnew.LoadBoard(str(board_path))
    if b is None:
        fail(f"pcbnew could not load {board_path} (KiCad major mismatch?)")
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


_EXPLICIT_RULE_ALIASES: list[tuple[str, tuple[str, ...]]] = [
    ("min_via_diameter", ("min_via_diameter_mm", "min_via_diameter")),
    ("min_through_hole_diameter", ("min_through_hole_diameter_mm", "min_through_hole_diameter", "min_via_drill_mm")),
    ("min_via_annular_width", ("min_via_annular_width_mm", "min_via_annular_width")),
    ("min_track_width", ("min_track_width_mm", "min_track_width")),
    ("min_copper_edge_clearance", ("min_copper_edge_clearance_mm", "min_copper_edge_clearance")),
    ("min_hole_clearance", ("min_hole_clearance_mm", "min_hole_clearance")),
    ("min_hole_to_hole", ("min_hole_to_hole_mm", "min_hole_to_hole")),
    ("min_clearance", ("min_clearance_mm", "min_clearance")),
]


def sync_project_rules(doc: dict, cfg: dict) -> dict[str, float]:
    """Sync board.design_settings.rules in a .kicad_pro dict from board.toml.

    kct defaults .kicad_pro to 0.5 / 0.3 mm vias even when [rules] or
    [[fanout.target]] asks for 0.45 / 0.20 mm (guaranteed DRC errors on
    0.5 mm-pitch packages). Explicit [rules] entries win unconditionally;
    otherwise min_via_diameter, min_through_hole_diameter, min_track_width,
    and min_via_annular_width are lowered to accommodate the smallest
    configured values across [route], [[fanout.target]], [[fanout.thermal_vias]],
    and [fanout] auto-discovery.

    Returns a dict of the rule keys that were set or updated.
    """
    rules_cfg = cfg.get("rules") or {}
    route_cfg = cfg.get("route") or {}
    fanout_cfg = cfg.get("fanout") or {}

    explicit: dict[str, float] = {}
    for kicad_key, aliases in _EXPLICIT_RULE_ALIASES:
        for alias in aliases:
            if alias in rules_cfg and rules_cfg[alias] is not None:
                explicit[kicad_key] = float(rules_cfg[alias])
                break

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

    if not explicit and not via_sizes and not via_drills and not track_widths:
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
