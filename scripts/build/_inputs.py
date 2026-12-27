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

Pure Python, no KiCad.
"""

from __future__ import annotations

import hashlib
import json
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
    "route.max_via_drill_mm",
)


def record_path(snapshot: str | Path) -> Path:
    return Path(snapshot).with_suffix(".inputs.json")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _later(name: str) -> bool:
    return any(name == x or name.startswith(x + ".") for x in LATER)


def _own_files(cfg: dict, cfg_dir: Path, rows: list[_netlist.Row]) -> dict[str, Path]:
    """{name: file} of the footprints and scripts the board keeps itself.

    A library folder written as a relative path is the board's own. The others
    are KiCad's, which are pinned with KiCad. Of a folder only the footprints
    this board uses count: the parts', the extra ones, the mounting holes'. The
    library make_libs writes is no source.
    """
    libs, holes = cfg.get("libs") or {}, cfg.get("mounting_holes") or {}
    used = [_lib.part_spec(cfg, ref).get("footprint") for ref in {r.ref for r in rows}]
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
    hooks = (cfg.get("hooks") or {}).get("pre_snapshot") or []
    for cmd in [hooks] if isinstance(hooks, str) else hooks:
        out.update({word: cfg_dir / word for word in cmd.split() if word.endswith(".py")})
    return {name: f for name, f in sorted(out.items()) if f.is_file()}


def inputs(cfg: dict, cfg_dir: Path, rows: list[_netlist.Row]) -> dict:
    """Everything a build reads, as JSON can hold it.

    settings  {how a person finds the table: [its settings, one per table]}
    own       settings only the board's own scripts read ([hooks] reads)
    netlist   {"R5.2": [net, Direct]}
    files     {name: sha256}, see _own_files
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
    if was.get("own") != now["own"]:
        differ = sorted(k for k in was.get("own", {}).keys() | now["own"].keys()
                        if was.get("own", {}).get(k) != now["own"].get(k))
        notes.append(f"{', '.join(differ)} changed since the build. If a pre_snapshot script "
                     f"reads it, run `make build`")
    snap = Path(snapshot)
    if snap.exists() and _sha(snap) != was.get("snapshot_sha256"):
        notes.append(f"{snap.name} is not the file the last build wrote")
    if changed:
        more = f"\n    ... and {len(changed) - 12} more" if len(changed) > 12 else ""
        return [f"{len(changed)} thing(s) changed after the last `make build`, so the board does "
                f"not have them. Run it again:\n    " + "\n    ".join(changed[:12]) + more], notes
    return [], notes
