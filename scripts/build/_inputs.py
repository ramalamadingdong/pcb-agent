"""What the last `make build` was made from, so an old board is not taken for a new one.

A build that stops halfway leaves the previous board where it was. Route,
export and check then ran on it, went green, and the old board shipped beside
the new netlist. A part moved in board.toml after the build did the same.

So the build writes down what it read, in `pre_route.inputs.json` beside the
snapshot: begun() before the first step, finished() with the snapshot. compare()
is what `make route`, `make export` and `make check` ask. Only what a build step
reads counts: a new `[[drc.accept]]` needs no new build. A board without the
file (it was built before this existed, or copied) cannot be told apart, and
that is said and not refused.

What a board's own scripts read cannot be told from outside. So a plain rule says
which files count for them, and [hooks] files adds to those (hook_files).

Pure Python, no KiCad.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path

import _lib
import _netlist
import _schema
from _lib import text_sha as _sha

# Settings that no step of `make build` reads: a table, or one key. Everything
# else is taken to change the board. Left out of this list, a setting costs a
# build nobody needed; in it by mistake, it ships the old board.
LATER = (
    "connectors", "connector_footprints", "connector_policy", "enclosure", "netlist",
    "drc", "erc", "lands", "seams", "silkscreen.accept", "thermal_vias", "rf_budget",
    "nets.power.min_width_mm", "nets.power.plane_fed", "nets.power.stub_max_mm",
    "nets.power.accept",
    "fab.name", "fab.out_dir", "fab.layers", "fab.zip", "fab.jlc", "fab.limits.accept",
    "fab.limits.source", "hooks.post_route", "hooks.reads", "hooks.files",
    "route.completion", "route.critical", "route.critical_accept", "route.critical_none",
    "route.escapes", "route.islands", "route.pours", "route.retry", "route.routability",
    "route.via_retag", "route.passes", "route.timeout_s",
    "route.fixed_nets", "route.net_priority", "route.debug_nets", "route.astar_clearance_mm",
    "route.astar_max_pops", "route.astar_multilayer_max_pops", "route.net_budget_s",
    "route.grid_mm", "route.edge_margin_mm", "route.sliver_mm", "route.micro_bridge_max_mm",
    "route.pour_link_width_mm", "route.pour_stub_width_mm", "route.bond_probe_ring_mm",
    "route.max_via_drill_mm", "layers.planes", "mounting_holes.tolerance_mm",
)


FORMAT = 2      # of the record. Raise it when a field changes its meaning


def record_path(snapshot: str | Path) -> Path:
    return Path(snapshot).with_suffix(".inputs.json")


def _later(name: str) -> bool:
    return any(name == x or name.startswith(x + ".") for x in LATER)


@dataclass(frozen=True)
class Files:
    """What the steps of a build are given, in full."""
    board: Path
    snapshot: Path
    config: Path
    netlist: Path

    @classmethod
    def of(cls, args) -> "Files":
        return cls(*(Path(f).resolve() for f in (args.board, args.snapshot, args.config, args.netlist)))


# --------------------------------------------------------------------------
# the board's own scripts
# --------------------------------------------------------------------------

HERE = Path(__file__).resolve().parent
SCRIPTS = frozenset((".awk", ".bash", ".jl", ".js", ".lua", ".m", ".mjs", ".mk", ".pl", ".py", ".rb", ".sh", ".tcl"))
MAKEFILES = frozenset(("GNUmakefile", "Makefile", "makefile"))
# What the passes, the router and KiCad leave beside board.toml under names of their own.
WRITTEN = (r"(?:fp|sym)-lib-table|fp-info-cache|kicad_tools_pwr\.kicad_sym|floorplan\.auto\.toml|freerouting\.log|"
           r"board\.\d+\.(?:dsn|ses|(?:\w+\.)?kicad_\w+)|_autosave-.+|.+\.lck")
# ... and in the folders that they write in, by the path from there.
REPORTS = r"(?:route|score|placement-score|assembly)\.json|CPL\.kicad\.csv|(?:easyeda|route_keep)/.+"
PICTURES = r"placement\.svg|kicad/[^/]+\.svg|critical/(?:[^/]+\.svg|index\.html)"
PACKAGE = (r"[^/]+\.(?:gbr|drl|gbrjob|d356)|[^/]+-pos\.csv|source\.json|[^/]+_gerbers\.zip|"
           r"jlcpcb/[^/]+_(?:BOM|CPL)\.csv")


def _is_script(f: Path) -> bool:
    return f.suffix.lower() in SCRIPTS or f.name in MAKEFILES


def commands(cfg: dict, stage: str = "pre_snapshot") -> list[str]:
    cmds = (cfg.get("hooks") or {}).get(stage) or []
    return [c for c in ([cmds] if isinstance(cmds, str) else cmds) if c.strip()]


def _short(f: Path) -> Path:
    """The same file without a `..` on the way to it."""
    g = os.path.normpath(f)             # another file, when a link comes before the `..`
    return Path(g if os.path.exists(g) and os.path.samefile(f, g) else os.path.realpath(f))


def named(cmd: str, top: Path) -> list[Path]:
    """The files that a command names by a path from the board's folder, `top`, or
    from a folder that it names too: `cd tools && python3 rf.py`. An absolute path
    leads to the machine's files and not to the board's, unless it is below `top`."""
    cmd = re.sub(r"\{board_dir\}|\$\{?(?:PCB_BOARD_DIR|PWD)\b\}?", ".", cmd)
    words = re.split(r"[\s'\"=,:;&|()<>`]+", cmd)
    try:                                # one with such a sign in its name, --widths="my table.csv"
        words += (w for word in shlex.split(cmd) for w in (word, word.partition("=")[2]))
    except ValueError:
        pass
    words += [w[1:] for w in words if w[:1] == "@"]     # a file of arguments
    words = [w for w in dict.fromkeys(words) if w and (not os.path.isabs(w) or Path(w).is_relative_to(top))]
    folders = [top, *(top / w for w in words if os.path.isdir(top / w))]
    return list(dict.fromkeys(_short(d / w) for d in folders for w in words if os.path.isfile(d / w)))


def _in(folder: Path) -> list[Path]:
    """The files in a folder: none below it, no hidden one, no editor's copy."""
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    return [folder / n for n in names if n[0] != "." and n[-1] != "~" and os.path.isfile(folder / n)]


class _Tools:
    """What is not the owner's: the files that the tool, the router or KiCad write,
    and those that the board is held to in another way, as to board.toml and
    netlist.csv by what they say."""

    def __init__(self, cfg: dict, on: Files):
        self.top = top = on.config.parent
        fab, libs = cfg.get("fab") or {}, cfg.get("libs") or {}

        def its(*names) -> list[Path]:
            return [Path(os.path.realpath(top / str(n))) for n in names if n]
        board, snap = re.escape(on.board.stem), re.escape(on.snapshot.stem)
        self.folders = [(d, re.compile(own)) for name, own in (
            ("build", REPORTS), ("review", rf"{PICTURES}|{board}-[^/]+\.(?:png|svg)"), (fab.get("out_dir") or "fab", PACKAGE))
            for d in its(name) if not top.is_relative_to(d)]
        self.files = {on.board, on.snapshot, on.config, on.netlist,
                      *its((fab.get("jlc") or {}).get("corrections_file"), (cfg.get("floorplan") or {}).get("auto_file"),
                           libs.get("name") and f"{libs.get('out_dir', '.')}/{libs['name']}.kicad_sym")}
        self.names = re.compile(rf"{WRITTEN}|{board}(?:\.fill|\.best)?\.kicad_\w+|{board}-netlist\.kicad_net|"
                                rf"{snap}\.(?:kicad_\w+|inputs\.json)")

    def has(self, f: Path, named_: bool) -> bool:
        """Is it one of them? In a folder where the tool writes, another file is the
        owner's when it is `named_`, by a command or by itself in [hooks] files, and
        is not when only its folder or a pattern brings it in."""
        real = Path(os.path.realpath(f))
        return (real in self.files or f.parent == self.top and self.names.fullmatch(f.name) is not None
                or any(not named_ or own.fullmatch(real.relative_to(d).as_posix())
                       for d, own in self.folders if real.is_relative_to(d)))


def listed(cfg: dict, top: Path) -> dict[str, list[Path]]:
    """{an entry of [hooks] files: what it stands for}: one file, those in a
    folder, or those that a pattern fits. An editor's copy, rf.py~, has to be meant."""
    out: dict[str, list[Path]] = {}
    for text in (cfg.get("hooks") or {}).get("files") or []:
        f = top / text
        out[text] = ([_short(f)] if os.path.isfile(f) else _in(_short(f)) if os.path.isdir(f) else
                     [_short(top / g) for g in sorted(glob.glob(text, root_dir=top))
                      if os.path.isfile(top / g) and (g[-1] != "~" or text[-1] == "~")])
    return out


def _owners(cfg: dict, on: Files) -> dict[str, list[Path]]:
    """listed(), without what the tool writes."""
    top, tools = on.config.parent, _Tools(cfg, on)
    return {text: [f for f in files if not tools.has(f, os.path.isfile(top / text))]
            for text, files in listed(cfg, top).items()}


def hook_files(cfg: dict, on: Files) -> dict[str, str]:
    """{name: sha256} of the files that the board is held to for its pre_snapshot
    hooks. What a hook reads cannot be told from outside, so this is a plain rule:

    - the files that its command names (named);
    - the scripts in the folder of such a file, not those below it. Of a link also
      those beside the file it leads to: that is where Python looks for modules;
    - what [hooks] files lists beside these, such as tables.

    The tool's own passes are no files of the board's, nor is what they write: a
    list of nets from the last build/route.json is another one after each route. A
    file of the owner's in the folders where they write counts when it is named or
    listed by itself.
    """
    top, cmds, tools = on.config.parent, commands(cfg), _Tools(cfg, on)
    if not cmds:
        return {}
    found, folders = {}, {}
    for f in (f for cmd in cmds for f in named(cmd, top)):
        real = Path(os.path.realpath(f))
        if f not in found and not real.is_relative_to(HERE) and not tools.has(f, True):
            found[f] = folders[f.parent] = None
            if _is_script(f) and str(real.parent) != os.path.realpath(f.parent):
                folders[real.parent] = None
    found.update(dict.fromkeys(g for d in folders for g in _in(d) if _is_script(g)))
    found.update(dict.fromkeys(f for files in _owners(cfg, on).values() for f in files))
    out = {}
    for f in found:
        try:
            sha = _sha(f)
        except OSError:
            sha = "cannot be read"
        out[Path(os.path.relpath(f, top)).as_posix()] = sha
    return dict(sorted(out.items()))


def unseen(cfg: dict, on: Files) -> list[str]:
    """What to say of a pre_snapshot command that names no file (`make -C tools`),
    unless the owner has said in [hooks] files what counts; and of an entry there
    that fits files, and none of the owner's. board.toml and netlist.csv count
    without one."""
    top, tools = on.config.parent, _Tools(cfg, on)
    if (cfg.get("hooks") or {}).get("files") is not None:
        its = _owners(cfg, on)
        return [f"[hooks] files: {text} brings in no file of yours, only what the tool writes or may have written. "
                f"List each of yours by its own name" for text, fits in listed(cfg, top).items()
                if commands(cfg) and not its[text]
                and {Path(os.path.realpath(f)) for f in fits} - {on.config, on.netlist}]
    return [f"[hooks] pre_snapshot: `{cmd}` names no file by a path from the board's folder, so nothing tells when "
            f"what it runs changes. List that in [hooks] files, or set `files = []` when there is nothing to list"
            for cmd in commands(cfg) if all(tools.has(f, True) for f in named(cmd, top))]


def _own_files(cfg: dict, cfg_dir: Path, rows: list[_netlist.Row]) -> dict[str, Path]:
    """{name: file} of the footprints and symbols the board keeps itself.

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

    format    FORMAT
    settings  [[path of the table, how a person finds it, its settings]], every
              one, those in LATER too: which count is for the reader to say, and
              a newer version of these scripts may say it otherwise
    own       settings only the board's own scripts read ([hooks] reads)
    netlist   {"R5.2": [net, Direct]}
    files     {name: sha256}, see _own_files
    bom       {ref: [value, fields]}, what the schematic prints of the BOM

    and once the pre_snapshot hooks have run
    hooks     {name: sha256} of what they are made of, see hook_files
    made      those of them that the hooks wrote themselves, the post_route ones too
    after     those that the post_route hooks were the first to write, or that
              somebody edited while they ran: nothing tells which it was

    while the build runs also
    wrote     {name: sha256} of what the hooks had written in the last one
    """
    settings = [[path, where, {k: v for k, v in e.items() if k in _schema.TABLES[path].keys}]
                for path, where, e in _schema.entries(cfg)]
    own = {}
    for name in _schema.hook_settings(cfg):
        table, _, key = name.rpartition(".")
        own[name] = _schema.table(cfg, table).get(key) if table else cfg.get(name)

    doc = {"format": FORMAT, "settings": settings, "own": own,
           "files": {name: _sha(f) for name, f in _own_files(cfg, cfg_dir, rows).items()},
           "bom": _bom(cfg, cfg_dir, rows),
           "netlist": {f"{r.ref}.{r.pin}": [r.net, r.cols.get("Direct", "")] for r in rows}}
    return json.loads(json.dumps(doc))      # the lists and numbers a later read will hold


def _read(snapshot: str | Path) -> dict:
    rec = record_path(snapshot)
    return json.loads(rec.read_text(encoding="utf-8")) if rec.exists() else {}


def _write(snapshot: str | Path, doc: dict) -> None:
    _lib.write_text_atomic(record_path(snapshot), json.dumps(doc, indent=1, sort_keys=True) + "\n")


def begun(cfg: dict, on: Files, rows: list[_netlist.Row]) -> None:
    """A build starts: the last snapshot goes, so nothing can route it by mistake.
    What the hooks wrote for that one is kept: a hook that writes a file only when it
    is missing, or would be another, does not touch it in this build."""
    try:
        was = _read(on.snapshot)
    except ValueError:
        was = {}
    hooks = was.get("hooks", {})
    wrote = {**was.get("wrote", {}), **{n: hooks[n] for n in was.get("made", []) if n in hooks}}
    on.snapshot.unlink(missing_ok=True)
    _write(on.snapshot, {"finished": False, "wrote": wrote, **inputs(cfg, on.config.parent, rows)})


def hooks_ran(cfg: dict, on: Files, was: dict[str, str], since: int) -> dict[str, str]:
    """The hooks of a stage have run, from `since` on (time.time_ns); `was` is what
    hook_files said before. The record of the build gets their files as they are
    now, and so does the caller.

    After the router it gets those that these hooks wrote: a list of track lengths
    is another one after each route, and asks for no new build. One that a hook
    writes may also be gone later: a log that is not in git is, in the next clone.
    An edit of the owner's in that time looks the same, so what the hooks were not
    known to write is kept for a note."""
    hooks = hook_files(cfg, on)

    def its_own(name: str) -> bool:
        try:
            return hooks.get(name) != was.get(name) or os.stat(on.config.parent / name).st_ctime_ns >= since
        except OSError:
            return True
    made = sorted(n for n in hooks.keys() | was.keys() if its_own(n))
    doc = _read(on.snapshot)
    if doc.get("finished") is False:
        same = {n for n, sha in doc.get("wrote", {}).items() if hooks.get(n) == sha}
        _write(on.snapshot, {**doc, "hooks": hooks, "made": sorted({*made, *same})})
    elif made and doc.get("format") == FORMAT:
        first = {n for n in made if n in hooks and hooks[n] != doc["hooks"].get(n) and n not in doc["made"]}
        doc["hooks"].update({n: hooks[n] for n in made if n in hooks})
        _write(on.snapshot, {**doc, "made": sorted({*doc["made"], *made}),
                             "after": sorted({*doc.get("after", []), *first})})
    return hooks


def finished(cfg: dict, on: Files, rows: list[_netlist.Row]) -> list[str]:
    """The snapshot is there. Returns what was edited while the build ran:
    the first steps read one thing and the last another, so it is no build."""
    now = {**inputs(cfg, on.config.parent, rows), "hooks": hook_files(cfg, on), "made": []}
    was = _read(on.snapshot)
    if was.get("finished") is False:            # else it is an earlier build's
        was = {"hooks": now["hooks"], "made": [], **was}        # none ran
        changed = (_changes(was, now) + _hook_changes(was, now, on) + _own_changes(was, now, on)[0]
                   if was.get("format") == FORMAT else ["these scripts themselves were updated"])
        if changed:
            return changed
        now["hooks"], now["made"] = was["hooks"], was["made"]
    _write(on.snapshot, {"finished": True, "snapshot_sha256": _sha(on.snapshot), **now})
    return []


def _show(v) -> str:
    s = json.dumps(v, ensure_ascii=False)
    return s if len(s) <= 60 else s[:57] + "..."


def _counting(doc: dict) -> dict[str, list]:
    """{where: [the settings of each table there that a build reads]}"""
    out: dict[str, list] = {}
    for path, where, e in doc["settings"]:
        read = {k: v for k, v in e.items() if not _later(f"{path}.{k}")}
        if read:
            out.setdefault(where, []).append(read)
    return out


def few(names: list[str], n: int = 12) -> str:
    return ", ".join(names[:n]) + (f" and {len(names) - n} more" if len(names) > n else "")


def _hook_changes(was: dict, now: dict, on: Files) -> list[str]:
    """What is another, new or gone among the hooks' files, one line each. One that
    no command and no list names any more, and that is still there, is neither. Nor
    is one gone that the hooks write."""
    a, b, made = was["hooks"], now["hooks"], was["made"]
    return [f"{n} {'is gone' if n not in b else 'is new' if n not in a else 'changed'}"
            for n in sorted(a.keys() | b.keys())
            if a.get(n) != b.get(n) and (n in b or n not in made and not os.path.isfile(on.config.parent / n))]


def _own_changes(was: dict, now: dict, on: Files) -> tuple[list[str], list[str]]:
    """(the settings in [hooks] reads that changed and that one of the hooks' files
    names, notes on the others)."""
    out, notes = [], []

    def text(name: str) -> bytes:
        try:
            return (on.config.parent / name).read_bytes()
        except OSError:
            return b""
    for name in sorted(was["own"].keys() | now["own"].keys()):
        if was["own"].get(name) == now["own"].get(name):
            continue
        word = re.compile(rb"\b" + re.escape(name.rpartition(".")[2]).encode() + rb"\b")
        by = next((n for n in now["hooks"] if word.search(text(n))), None)
        if by:
            out.append(f"{name} changed, and {by} names it")
        else:
            notes.append(f"{name} changed since the build, and no file that pre_snapshot is made of names it. If "
                         f"one reads it all the same, run `make build`; else `make route` is enough")
    return out, notes


def _changes(was: dict, now: dict) -> list[str]:
    """What is new, gone or different, one line each."""
    out = []
    old, new = _counting(was), _counting(now)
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
    out += [f"{name} {'is gone' if name not in new else 'is new' if name not in old else 'changed'}"
            for name in sorted(old.keys() | new.keys()) if old.get(name) != new.get(name)]
    return out


def compare(cfg: dict, on: Files, rows: list[_netlist.Row]) -> tuple[list[str], list[str]]:
    """(why the board is not what board.toml and netlist.csv say now, notes)."""
    rec, cfg_dir = record_path(on.snapshot), on.config.parent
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
    now = {**inputs(cfg, cfg_dir, rows), "hooks": hook_files(cfg, on), "made": []}
    notes = []
    if was.get("format") != FORMAT:
        # Pins and files mean the same in every version, where both know them.
        notes.append(f"{rec.name} was written by another version of these scripts, so nothing tells "
                     f"whether a setting in board.toml changed after the build. `make build` writes a "
                     f"new one")
        files = was.get("files") or {}
        there = {n: _sha(cfg_dir / n) for n in files if (cfg_dir / n).is_file()}
        now["files"] = {**now["files"], **there}
        was = {**now, "netlist": was.get("netlist") or now["netlist"],
               "files": {**now["files"], **{n: files[n] for n in there}},
               "snapshot_sha256": was.get("snapshot_sha256")}
    lines, said = _own_changes(was, now, on)
    changed = _changes(was, now) + [f"{line} (it counts for the pre_snapshot hooks)"
                                    for line in _hook_changes(was, now, on)] + lines
    notes += said + unseen(cfg, on)
    after = [n for n in was.get("after", []) if now["hooks"].get(n) == was["hooks"].get(n)]
    if after:
        notes.append(f"{few(after)}: written while the hooks after the router ran, so after the board was built. If "
                     f"that was you and not a hook, run `make build`")
    new = [ref for ref, e in now["bom"].items() if was["bom"].get(ref) != e]
    if new:
        notes.append(f"the BOM says something new about {few(new)}: the schematic still prints what it said "
                     f"at the last build")
    if on.snapshot.exists() and _sha(on.snapshot) != was.get("snapshot_sha256"):
        notes.append(f"{on.snapshot.name} is not the file the last build wrote")
    if changed:
        more = f"\n    ... and {len(changed) - 12} more" if len(changed) > 12 else ""
        return [f"{len(changed)} thing(s) changed after the last `make build`, so the board does "
                f"not have them. Run it again:\n    " + "\n    ".join(changed[:12]) + more], notes
    return [], notes
