"""What the last `make build` was made from, so an old board is not taken for a new one.

A build that stops halfway leaves the previous board where it was. Route,
export and check then ran on it, went green, and the old board shipped beside
the new netlist. A part moved in board.toml after the build did the same.

So the build writes down what it read, in `pre_route.inputs.json` beside the
snapshot: begun() before the first step, finished() with the snapshot. compare()
is what `make route` and `make check` ask. Only what a build step reads counts:
a new `[[drc.accept]]` needs no new build. A board without the file (it was
built before this existed, or copied) cannot be told apart, and that is said and
not refused.

What a script of the board's own opens while it runs is not known here: its
file, the modules beside it and its settings are.

Pure Python, no KiCad.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import shlex
from pathlib import Path

import _lib
import _netlist
import _schema

# Settings that no step of `make build` reads: a table, or one key. Everything
# else is taken to change the board. Left out of this list, a setting costs a
# build nobody needed; in it by mistake, it ships the old board.
LATER = (
    "connectors", "connector_footprints", "connector_policy", "enclosure", "netlist",
    "drc", "erc", "lands", "seams", "silkscreen.accept", "thermal_vias", "rf_budget",
    "nets.power.min_width_mm", "nets.power.plane_fed", "nets.power.stub_max_mm",
    "nets.power.accept",
    "fab.name", "fab.out_dir", "fab.layers", "fab.zip", "fab.jlc", "fab.limits.accept",
    "fab.limits.source", "hooks.post_route", "hooks.reads",
    "route.completion", "route.critical", "route.critical_accept", "route.critical_none",
    "route.escapes", "route.islands", "route.pours", "route.retry", "route.routability",
    "route.via_retag", "route.passes", "route.timeout_s",
    "route.fixed_nets", "route.net_priority", "route.debug_nets", "route.astar_clearance_mm",
    "route.astar_max_pops", "route.astar_multilayer_max_pops", "route.net_budget_s",
    "route.grid_mm", "route.edge_margin_mm", "route.sliver_mm", "route.micro_bridge_max_mm",
    "route.pour_link_width_mm", "route.pour_stub_width_mm", "route.bond_probe_ring_mm",
    "route.max_via_drill_mm", "layers.planes", "mounting_holes.tolerance_mm",
)


def record_path(snapshot: str | Path) -> Path:
    return Path(snapshot).with_suffix(".inputs.json")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _later(name: str) -> bool:
    return any(name == x or name.startswith(x + ".") for x in LATER)


def _is_file(f: Path) -> bool:
    try:
        return f.is_file()
    except OSError:                     # a word of a command too long for a name
        return False


def _leads_to(script: Path, top: Path, cfg_dir: Path) -> list[tuple[Path, Path]]:
    """What a script runs of the board's own, and where the imports of each
    start: the scripts it names, in the board's folder or its own, and the
    modules a Python file imports, which start at `top`."""
    text = script.read_text(encoding="utf-8", errors="replace")
    named, modules = re.findall(r"[\w./-]+\.(?:py|sh)\b", text), []
    if script.suffix == ".py":
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return []
        named = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
                 and n.value.endswith((".py", ".sh"))]
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                modules += [(top, a.name) for a in n.names]
            elif isinstance(n, ast.ImportFrom):
                at = script.parents[min(n.level, len(script.parents)) - 1] if n.level else top
                modules += [(at, ".".join(filter(None, (n.module, a.name)))) for a in n.names]
    out = [(f, f.parent) for name in named for f in (cfg_dir / name, script.parent / name.lstrip("/"))]
    for at, name in modules:
        for part in name.split("."):
            at = at / part
            out += [(f, top) for f in (at.with_name(part + ".py"), at / "__init__.py")]
    return out


def hook_files(cfg: dict, cfg_dir: Path, stage: str) -> dict[str, Path]:
    """{name: file} of the scripts that one stage of [hooks] runs."""
    commands = (cfg.get("hooks") or {}).get(stage) or []
    todo: list[tuple[Path, Path]] = []
    for cmd in [commands] if isinstance(commands, str) else commands:
        try:
            words = shlex.split(cmd)
        except ValueError:                      # the shell will say so
            words = cmd.split()
        files = [cfg_dir / w.replace("{board_dir}", str(cfg_dir)) for w in words
                 if w.endswith((".py", ".sh"))]
        todo += [(f, f.parent) for f in files]
    out: dict[str, Path] = {}
    while todo:
        f, top = todo.pop()
        name = str(f.relative_to(cfg_dir) if f.is_relative_to(cfg_dir) else f)
        if name not in out and _is_file(f):
            out[name] = f
            todo += _leads_to(f, top, cfg_dir)
    return out


def _own_files(cfg: dict, cfg_dir: Path, rows: list[_netlist.Row]) -> dict[str, Path]:
    """{name: file} of the footprints, symbols and scripts the board keeps itself.

    A library folder written as a relative path is the board's own. The others
    are KiCad's, which are pinned with KiCad. Of a folder only the footprints
    and symbol libraries this board uses count: the parts', the extra ones, the
    mounting holes'. The library make_libs writes is no source.
    """
    libs, holes = cfg.get("libs") or {}, cfg.get("mounting_holes") or {}
    specs = [_lib.part_spec(cfg, ref) for ref in {r.ref for r in rows}]
    used = [spec.get("footprint") for spec in specs]
    used += libs.get("extra_footprints") or []
    used += [holes.get("footprint") or "MountingHole_*"] if holes else []
    names = {str(u or "").split(":")[-1] for u in used}

    out: dict[str, Path] = {}
    vendor = libs.get("vendor_dir")
    dirs = [d for d in [*(libs.get("footprint_dirs") or []), libs.get("jlc_cache_dir")]
            if d and not Path(d).is_absolute()]
    made = cfg_dir / str(libs.get("out_dir", ".")) / f"{libs.get('name')}.pretty"
    for d in dict.fromkeys(([vendor] if vendor else []) + dirs):
        root = cfg_dir / d
        for f in _lib.footprint_files(root, "*", "*"):
            if f.parent.resolve() != made.resolve() and (
                    f.stem in names or "MountingHole_*" in names and f.stem.startswith("MountingHole_")):
                out[f"{d}/{f.relative_to(root).as_posix()}"] = f
    for e in libs.get("eagle") or []:
        name = f"{vendor}/{e['lbr']}" if vendor else str(e["lbr"])
        out[name] = cfg_dir / name
    own = {lib for spec in specs for lib, colon, _name in [str(spec.get("symbol") or "").partition(":")] if colon}
    out.update({f"{d}/{lib}.kicad_sym": cfg_dir / d / f"{lib}.kicad_sym" for lib in own
                for d in libs.get("symbol_dirs") or [] if not Path(d).is_absolute()})
    out.update(hook_files(cfg, cfg_dir, "pre_snapshot"))
    return {name: f for name, f in sorted(out.items()) if f.is_file()}


def _bom(cfg: dict, cfg_dir: Path, rows: list[_netlist.Row]) -> dict[str, list]:
    """{ref: [value, fields]} that the schematic takes from [schematic] bom."""
    sc = cfg.get("schematic") or {}
    path = cfg_dir / str(sc.get("bom") or "")
    if not sc.get("bom") or not path.is_file():
        return {}
    refs = {r.ref for r in rows}
    return {ref: [e["value"], e["properties"]] for ref, e in _lib.load_bom(path, sc).items() if ref in refs}


def inputs(cfg: dict, cfg_dir: Path, rows: list[_netlist.Row]) -> dict:
    """Everything a build reads, as JSON can hold it.

    settings  {how a person finds the table: [its settings, one per table]}
    own       settings only the board's own scripts read ([hooks] reads)
    netlist   {"R5.2": [net, Direct]}
    files     {name: sha256}, see _own_files
    bom       {ref: [value, fields]}, what the schematic prints of the BOM
    """
    settings: dict[str, list] = {}
    for path, where, e in _schema.entries(cfg):
        read = {k: v for k, v in e.items()
                if k in _schema.TABLES[path].keys and not _later(f"{path}.{k}")}
        if read:
            settings.setdefault(where, []).append(read)

    own = {}
    for name in _schema.hook_settings(cfg):
        table, _, key = name.rpartition(".")
        own[name] = _schema.table(cfg, table).get(key) if table else cfg.get(name)

    doc = {"settings": settings, "own": own,
           "files": {name: _sha(f) for name, f in _own_files(cfg, cfg_dir, rows).items()},
           "bom": _bom(cfg, cfg_dir, rows),
           "netlist": {f"{r.ref}.{r.pin}": [r.net, r.cols.get("Direct", "")] for r in rows}}
    return json.loads(json.dumps(doc))      # the lists and numbers a later read will hold


def _write(snapshot: str | Path, doc: dict) -> None:
    _lib.write_text_atomic(record_path(snapshot), json.dumps(doc, indent=1, sort_keys=True) + "\n")


def begun(snapshot: str | Path, cfg: dict, cfg_dir: Path, rows: list[_netlist.Row]) -> None:
    """A build starts: the last snapshot goes, so nothing can route it by mistake."""
    Path(snapshot).unlink(missing_ok=True)
    _write(snapshot, {"finished": False, **inputs(cfg, cfg_dir, rows)})


def finished(snapshot: str | Path, cfg: dict, cfg_dir: Path,
             rows: list[_netlist.Row]) -> list[str]:
    """The snapshot is there. Returns what was edited while the build ran:
    the first steps read one thing and the last another, so it is no build."""
    now = inputs(cfg, cfg_dir, rows)
    rec = record_path(snapshot)
    was = json.loads(rec.read_text(encoding="utf-8")) if rec.exists() else {}
    if was.get("finished") is False:            # else it is an earlier build's
        changed = _changes(was, now)
        if changed:
            return changed
    _write(snapshot, {"finished": True, "snapshot_sha256": _sha(Path(snapshot)), **now})
    return []


def _show(v) -> str:
    s = json.dumps(v, ensure_ascii=False)
    return s if len(s) <= 60 else s[:57] + "..."


def _changes(was: dict, now: dict) -> list[str]:
    """What is new, gone or different, one line each."""
    out = []
    old, new = was.get("settings") or {}, now["settings"]
    for where in sorted(old.keys() | new.keys()):
        a, b = old.get(where, []), new.get(where, [])
        if a == b:
            continue
        if not a or not b:
            out.append(f"{where} is {'new' if b else 'gone'}")
        elif len(a) == len(b) == 1:
            for k in sorted(a[0].keys() | b[0].keys()):
                p, q = a[0].get(k), b[0].get(k)
                if p != q:
                    out.append(f"{where}: {k} was {_show(p)}, is {_show(q)}" if p is not None
                               and q is not None else
                               f"{where}: {k} = {_show(q if p is None else p)} is "
                               f"{'new' if p is None else 'gone'}")
        else:
            out.append(f"{where} changed")
    old, new = was.get("netlist") or {}, now["netlist"]
    for pin in sorted(old.keys() | new.keys()):
        a, b = old.get(pin), new.get(pin)
        if a is None or b is None:
            out.append(f"netlist.csv: {pin} on {(b or a)[0]} is {'new' if b else 'gone'}")
        elif a[0] != b[0]:
            out.append(f"netlist.csv: {pin} was on {a[0]}, is on {b[0]}")
        elif a != b:
            out.append(f"netlist.csv: {pin}: Direct was {_show(a[1])}, is {_show(b[1])}")
    old, new = was.get("files") or {}, now["files"]
    out += [f"{name} changed" for name in sorted(old.keys() | new.keys())
            if old.get(name) != new.get(name)]
    return out


def compare(snapshot: str | Path, cfg: dict, cfg_dir: Path,
            rows: list[_netlist.Row]) -> tuple[list[str], list[str]]:
    """(why the board is not what board.toml and netlist.csv say now, notes)."""
    rec = record_path(snapshot)
    try:
        was = json.loads(rec.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], [f"no {rec.name} beside the snapshot, so nothing tells whether board.toml or "
                    f"netlist.csv changed after the build. `make build` writes it"]
    except ValueError:
        return [f"{rec} cannot be read. Run `make build`"], []
    if not was.get("finished"):
        return ["the last `make build` stopped before its end, so what is here is an older "
                "board. Run it again and read where it stops"], []
    now = inputs(cfg, cfg_dir, rows)
    changed = _changes(was, now)
    notes = []
    differ = sorted(k for k in was.get("own", {}).keys() | now["own"].keys()
                    if was.get("own", {}).get(k) != now["own"].get(k))
    # A setting that only the board's scripts read counts when one that ran in
    # the build has its name in it.
    texts = [f.read_text(encoding="utf-8", errors="replace")
             for f in hook_files(cfg, cfg_dir, "pre_snapshot").values()] if differ else []
    for name in differ:
        word = re.compile(rf"\b{re.escape(name.rpartition('.')[2])}\b")
        if any(word.search(text) for text in texts):
            changed.append(f"{name} changed, which a pre_snapshot script reads")
        else:
            notes.append(f"{name} changed since the build. No pre_snapshot script names it, so the "
                         f"board is taken not to depend on it")
    new = [ref for ref, e in now["bom"].items() if was.get("bom") is not None and was["bom"].get(ref) != e]
    if new:
        notes.append(f"the BOM says something new about {', '.join(new[:12])}"
                     + (f" and {len(new) - 12} more" if len(new) > 12 else "")
                     + ": the schematic still prints what it said at the last build")
    snap = Path(snapshot)
    if snap.exists() and _sha(snap) != was.get("snapshot_sha256"):
        notes.append(f"{snap.name} is not the file the last build wrote")
    if changed:
        more = f"\n    ... and {len(changed) - 12} more" if len(changed) > 12 else ""
        return [f"{len(changed)} thing(s) changed after the last `make build`, so the board does "
                f"not have them. Run it again:\n    " + "\n    ".join(changed[:12]) + more], notes
    return [], notes
