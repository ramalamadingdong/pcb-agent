#!/usr/bin/env python3
"""check_config — board.toml held to netlist.csv, the layers and the fab, and
the board held to both.

A name in board.toml that fits nothing used to be skipped, and an entry that
applies to nothing is usually one that was meant to protect something:
`no_via_pads = ["U5.EP"]` for a pad the board calls 9 let the vias in, and
`[parts.R01]` for R1 left R1 with the default footprint. In netlist.csv the
same slip is a net with one pin, which joins nothing. And a board is what
board.toml says only if somebody compares them: a part moved in the file after
the last build shipped where it was.

  --stage files    (default) No board needed, a second. `make config`, and the
                   first step of `make build`:
                     * the rules do not contradict each other or ask for what
                       the fab cannot make ([fab.limits]);
                     * every part, net, pad and layer named in board.toml
                       exists, and every area, pour, hole and mark is on the
                       board;
                     * every net has two pins or more, or says why not;
                     * the BOM and [parts.X] dnp agree;
                     * the files it names are there.
  --stage board    The board against both files: every pad on the net its row
                   gives it, every part there with its own footprint, the
                   copper layers; every part, hole and mark where board.toml
                   puts it, on the side and at the angle it says; and nothing
                   the build reads was edited since (_inputs.py). `make route`
                   asks this of the snapshot, `make check` of the routed board,
                   and create_pcb the first half of the board it has made.

A slip in a net's name
----------------------
makes two nets of one. A net with one pin is one (`SDA_3V` for `SDA_3V3`)
unless the pin is on a connector, where a name for a contact nothing uses is
common ([connector_policy] prefixes). Those are listed.

Two nets are refused, however many pins each has, when their names differ only
in what says nothing: `_`, `.`, a space, the `+` of a voltage, `3.3V` for `3V3`,
`nRD` and `RD_N` for `RD#` (not where `RD_N` has an `RD_P`). Two capacitors on
`G_ND` are joined to each other and to no ground. So is a name in which the word
for a supply is broken: a ground's with a letter wrong (`GMD`), or any with two
letters swapped (`GDN`, `VBSU`). Another letter off a supply's name (`VBOS`,
`VAIN` beside `AVIN`, `GND_LFT` beside `GND_FLT`) is a note, and refused where it
is alone on a connector's contact: the one that should carry the supply would
carry nothing. `AGND`, `VDD_ADC` beside `VDD_DAC` and a name that board.toml has
as well are no slips.

What is meant as it is gets accepted by name: a net that ends at one pin, or two
that look like one, with `beside`. An entry is for that net or those two alone,
and one that answers no question is refused.

    [[netlist.accept]]
    net    = "ANT_TEST"
    reason = "a test pad for the probe, nothing else on it"

    [[netlist.accept]]
    net    = "G_ND"
    beside = "GND"
    reason = "the quiet side of L1"

Pure Python: no KiCad, reads the board as text. Writes nothing.
"""

from __future__ import annotations

import math
import re
import shlex
import sys
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _assembly  # noqa: E402
import _boardtext  # noqa: E402
import _inputs  # noqa: E402
import _lib  # noqa: E402
import _netlist  # noqa: E402
import _rules  # noqa: E402
import _schema  # noqa: E402
from _lib import natural as _natural, some as _some  # noqa: E402
from add_mounting_holes import hole_refs, sites  # noqa: E402

NAME = "check_config"
SILK = ("F_SilkS", "B_SilkS", "F_Silkscreen", "B_Silkscreen")
# Entries that a gate reads off the finished board. A script of the board's own
# may have put parts on it that netlist.csv does not list.
FINISHED = ("drc.accept", "erc.accept", "lands.accept", "connectors", "connector_policy.not_user_mated")
AT_MM, AT_DEG = 0.01, 0.05      # how far a part may be off its entry
MOUNT = "MP"                    # the KiCad library's name for a pad that only holds the part
# What some step of the build cannot do without, a minute or more into it.
NEEDED = (("build", "width_mm"), ("build", "height_mm"), ("libs", "name"),
          ("nets.power", "patterns"), ("nets.power", "class_width_mm"))

Pads = dict[tuple[str, str], _netlist.Row]


def log(*a) -> None:
    print(*a, file=sys.stderr)


# --------------------------------------------------------------------------
# files
# --------------------------------------------------------------------------


class Names:
    """What there is to name: the board's parts, nets, pads and layers."""

    def __init__(self, cfg: dict, pads: Pads, copper: list[str], bom: set[str] = frozenset()):
        self.pads, self.copper = pads, copper
        self.refs = {ref for ref, _pad in pads}
        self.bom = bom                  # what the fab's BOM lists
        self.added = {*hole_refs(cfg), *(s[0] for s in _lib.fiducial_sites(cfg))}
        self.nets = {row.net for row in pads.values()} - {"NC"}

    def _ref(self, v: str) -> str:
        letters = re.match(r"[A-Za-z]*", v).group(0)
        like = sorted((r for r in self.refs if re.match(r"[A-Za-z]*", r).group(0) == letters),
                      key=_natural)
        return f"netlist.csv has no part {v}" + (f". It has {_some(like)}" if like else "")

    def _net(self, v: str) -> str:
        near = _schema.nearest(v, sorted(self.nets))
        return f"netlist.csv has no net {v}" + (f". Did you mean {near}?" if near else "")

    def _pad(self, ref: str, pad: str) -> str:
        if ref not in self.refs:
            return self._ref(ref)
        have = sorted((p for r, p in self.pads if r == ref), key=_natural)
        return (f"netlist.csv has no row for pad {pad} of {ref}. Pads go by number, and the rows are "
                f"for {_some(have)}")

    def fault(self, of: str, v: str, e: dict) -> str | None:
        """What is wrong with one name, None when it fits (see _schema.Key.of)."""
        if of == "ref":
            return None if v in self.refs or v in self.added else self._ref(v)
        if of == "bom_ref":
            return None if v in self.refs or v in self.bom else self._ref(v)
        if of == "net":
            return None if v in self.nets else self._net(v)
        if of == "nets":
            return None if any(_rules.net_matches(n, [v]) for n in self.nets) else self._net(v)
        if of == "own_pad":
            ref = str(e.get("ref") or "").strip()
            return None if ref not in self.refs or (ref, v) in self.pads else self._pad(ref, v)
        if of == "pad":
            ref, _, pad = v.partition(".")
            return None if (ref, pad) in self.pads else self._pad(ref, pad)
        if of == "pads":
            if any(_rules.pad_matches(ref, pad, [v]) for ref, pad in self.pads):
                return None
            ref, dot, pad = v.partition(".")
            if re.search(r"[*?\[]", v):
                return f"{v} fits no pad on this board"
            if ref not in self.refs:
                return self._ref(ref)
            return self._pad(ref, pad) if pad else f"{v} fits no pad. Every pad of {ref} is {ref}"
        if of in ("layer", "area_layer", "silk"):
            have = (self.copper if of == "layer" else list(SILK[:2]) if of == "silk"
                    else self.copper + list(SILK[:2]))
            fits = [*have, *(SILK if of != "layer" else ())]
            name = _lib.canon_layer(v)
            if name in fits:
                return None
            near = next((n for n in fits if n.lower() == name.lower()), None)
            return (f"there is no layer {v} here. "
                    + (f"Did you mean {near}?" if near else f"It has {', '.join(have)}"))
        return None


def _scripted(cfg: dict) -> bool:
    """Does the board have scripts of its own, which may add to it?"""
    hooks = cfg.get("hooks") or {}
    return bool(hooks.get("pre_snapshot") or hooks.get("post_route"))


def name_faults(cfg: dict, names: Names) -> tuple[list[str], list[str]]:
    """Every name in board.toml that is nothing on this board."""
    bad: list[str] = []
    notes: list[str] = []
    scripted = _scripted(cfg)
    for path, where, e in _schema.entries(cfg):
        for key, v in e.items():
            spec = _schema.TABLES[path].keys.get(key)
            if spec is None or not spec.of:
                continue
            for one in v if isinstance(v, list) else [v]:
                why = names.fault(spec.of, str(one).strip(), e)
                if why is None:
                    continue
                line = f"{where}: {why}" if key in ("ref", "net") else f"{where} {key}: {why}"
                if "auto" in _schema.TABLES[path].keys and e.get("auto"):
                    line += ". `make autoplace` wrote this entry: run it again"
                if spec.of == "ref" and scripted and path in FINISHED:
                    notes.append(line + ". One of your scripts may add it")
                else:
                    bad.append(line)
        if path == "fanout.thermal_vias":
            row = names.pads.get((str(e["ref"]).strip(), str(e["pad"]).strip()))
            if row is not None and row.net != str(e["net"]).strip():
                bad.append(f"{where}: pad {e['pad']} is on {row.net} (netlist.csv line {row.line}), "
                           f"not on {e['net']}")
    bad += [f"[parts.{ref}]: {names._ref(ref)}" for ref in cfg.get("parts") or {}
            if ref not in names.refs]
    asked: dict[str, int] = {}
    idle = []
    letters = {m.group(0) for m in (re.match(r"[A-Za-z_]+", r) for r in names.refs) if m}
    for i, rule in enumerate(cfg.get("part_rules") or [], 1):
        prefix = str(rule["prefix"])
        if not re.fullmatch(r"[A-Za-z_]+", prefix):
            bad.append(f"[[part_rules]] number {i}: {prefix} is no prefix. That is the letters before the "
                       f"number, so this rule is for no part" + (
                           f". One part has its own table, [parts.{prefix}]" if prefix in names.refs else ""))
        elif prefix in asked:
            bad.append(f"[[part_rules]] number {i}: {prefix} has a rule already, number {asked[prefix]}, "
                       f"and only the first is read")
        elif prefix not in letters:
            idle.append(prefix)
        asked.setdefault(prefix, i)
    if idle:
        notes.append(f"[[part_rules]] for {_some(idle)}, and no part here starts with that")
    used = {str(_lib.part_spec(cfg, r).get("footprint") or "").split(":")[-1] for r in names.refs}
    for name in cfg.get("connector_footprints") or {}:
        if name.split(":")[-1] not in used:
            near = _schema.nearest(name, sorted(used))
            bad.append(f"[connector_footprints.\"{name}\"]: no part here has that footprint"
                       + (f". Did you mean {near}?" if near else ""))
    bad += [f"netlist.csv has a part {r}, and [mounting_holes] or [fiducials] makes one of that "
            f"name too. Give theirs another ref_prefix" for r in sorted(names.refs & names.added)]
    return bad, notes


# What a size is for, the fab-limits check it belongs to, and the limit.
SIZES = {"track": ("track", "track_min_mm", "track"), "gap": ("spacing", "space_min_mm", "gap"),
         "via": ("via", "via_dia_min_mm", "via"),
         "drill": ("via", "via_hole_min_mm", "via hole"),
         "ring": ("via", "via_ring_min_mm", "ring round a via hole")}


def size_faults(cfg: dict, L: dict) -> list[tuple[str, str]]:
    """(fab-limits check, message) for each width, via and drill board.toml
    asks for that the fab does not make. [route]'s defaults count as written."""
    out = []
    tables = list(_schema.entries(cfg))
    if "route" not in cfg:
        tables.append(("route", "[route]", {}))
    for path, where, e in tables:
        full = _schema.entry(path, e)
        for key, spec in _schema.TABLES[path].keys.items():
            v = full.get(key)
            if spec.of not in SIZES or v is None:
                continue
            check, limit, what = SIZES[spec.of]
            if v < L[limit] - 1e-9:
                out.append((check, f"{where} {key} = {v:g}: the fab's smallest {what} is "
                                   f"{L[limit]:g} mm"))
            hole = full.get(key.replace("size", "drill")) if spec.of == "via" else None
            if hole is not None and "size" in key and (v - hole) / 2 < L["via_ring_min_mm"] - 1e-9:
                out.append((check, f"{where} {key} = {v:g} with a {hole:g} mm hole leaves a ring of "
                                   f"{(v - hole) / 2:g} mm: the fab needs {L['via_ring_min_mm']:g}"))
    return out


# The same sizes, and the minimum that [rules] gives DRC for each. Held against
# the tables that say what is laid; a pour's neck is no track to DRC.
DRC_MIN = {"track": "min_track_width_mm", "via": "min_via_diameter_mm",
           "drill": "min_through_hole_diameter_mm", "ring": "min_via_annular_width_mm"}
LAID = ("route", "route.critical", "route.via_retag.to", "fanout", "fanout.target",
        "fanout.thermal_vias", "nets.power")


def rule_faults(cfg: dict, rules: _rules.Rules) -> tuple[list[str], list[str]]:
    """Numbers in board.toml that cannot both be kept: what one pass lays, a
    check refuses, hours later and with every other net in the way."""
    bad, notes = [], []
    drc = _schema.settings(cfg, "rules")
    floor = drc.get("min_clearance_mm")
    if floor is not None and floor > rules.clearance_mm + 1e-9:
        bad.append(f"[rules] min_clearance_mm = {floor:g} is more than [route] clearance_mm = "
                   f"{rules.clearance_mm:g}: the router and every pass keep the second, and DRC "
                   f"refuses what is closer than the first")
    route = _schema.settings(cfg, "route")
    used = {**(cfg.get("route") or {}),         # these three are used, written or not
            **{k: route[k] for k in ("track_width_mm", "via_size_mm", "via_drill_mm")}}
    for path, where, e in [*_schema.entries(cfg), ("route", "[route]", used)]:
        if path not in LAID or path == "route" and e is not used:
            continue
        for key, v in e.items():
            spec = _schema.TABLES[path].keys.get(key) if key != "min_width_mm" else None
            least = drc.get(DRC_MIN.get(spec.of, "")) if spec is not None else None
            if least is not None and v < least - 1e-9:
                bad.append(f"{where} {key} = {v:g} is under [rules] {DRC_MIN[spec.of]} = {least:g}: "
                           f"DRC refuses every one that is laid")
            hole = e.get(key.replace("size", "drill")) if spec is not None and spec.of == "via" else None
            ring = drc.get("min_via_annular_width_mm")
            if ring is not None and hole is not None and "size" in key and (v - hole) / 2 < ring - 1e-9:
                bad.append(f"{where} {key} = {v:g} with a {hole:g} mm hole leaves a ring of "
                           f"{(v - hole) / 2:g} mm, under [rules] min_via_annular_width_mm = {ring:g}")
    edge = drc.get("min_copper_edge_clearance_mm")
    if edge is not None and edge > _rules.KICAD_EDGE_MM and not rules.edge_clearance_mm:
        notes.append(f"[rules] min_copper_edge_clearance_mm = {edge:g} is for DRC alone. The router "
                     f"learns it from [route] edge_clearance_mm = {edge:g}, which is not there")
    if (cfg.get("route") or {}).get("islands", {}).get("max_plane_islands") is not None \
            and not _lib.plane_layers(cfg):
        bad.append("[route.islands] max_plane_islands counts the pieces on the layers in [layers] "
                   "planes, and there are none, so it limits nothing. max_islands counts every layer")
    return bad, notes


# What a class can ask of its nets. `escape_mm` only says where one of them starts.
LIMITS = ("width_mm", "layers", "max_vias", "max_length_mm", "clearance_mm", "over_plane", "max_skew_mm")


def class_faults(cfg: dict, rules: _rules.Rules, names: Names) -> tuple[list[str], list[str]]:
    """[[route.critical]] classes that a later check has to refuse."""
    bad, notes = [], []
    poured = {(str(z["net"]), _lib.canon_layer(z["layer"]))
              for z in (cfg.get("zones") or {}).get("pour") or []}
    for path, where, e in _schema.entries(cfg):
        if path == "route.critical" and not any(k in e for k in LIMITS):
            bad.append(f"{where} sets no limit, so its nets would pass however they are laid. Give it "
                       f"one or more of {', '.join(LIMITS)}")
        if path == "route.critical" and e.get("width_mm"):
            length = float(e.get("max_length_mm", math.inf))
            thin = {n: min(rules.least_width_mm(n, length, on) for on in e.get("layers") or names.copper)
                    for n in sorted(names.nets) if _rules.net_matches(n, e["nets"])}
            thin = {n: mm for n, mm in thin.items() if e["width_mm"] < mm - 1e-9}
            if thin:
                bad.append(f"{where} width_mm = {e['width_mm']:g}: "
                           + ", ".join(f"{n} is a power net and needs {mm:g}" for n, mm in thin.items())
                           + " ([nets.power] min_width_mm). Lay it wider, or say why it may be thin in "
                             "[[nets.power.accept]]")
        elif path == "route.critical.over_plane" \
                and (str(e["net"]), _lib.canon_layer(e["layer"])) not in poured:
            line = f"{where}: no [[zones.pour]] puts {e['net']} on {e['layer']}, so there is no plane to run over"
            (notes if (cfg.get("hooks") or {}).get("pre_snapshot") else bad).append(line)
    return bad, notes


# Tables with a rectangle that means nothing unless some of it is on the board.
AREAS = ("keepouts", "placement.keepout", "thermal_vias")


def stray_faults(cfg: dict) -> list[str]:
    """Areas, holes, marks and print that lie beside the board.

    Coordinates copied from KiCad are the page's, an offset of 100 mm and
    upside down. The keepout for an antenna was drawn beside the board that
    way, kept nothing out, and every gate found it clear.
    """
    box = _rules.board_box(cfg)
    if box is None:
        return []
    out = []

    def reach(x1: float, y1: float, x2: float, y2: float) -> float:
        """How far the area reaches into the board. Negative: how far off it is."""
        (x1, x2), (y1, y2) = sorted((x1, x2)), sorted((y1, y2))
        return min(min(x2, box[2]) - max(x1, box[0]), min(y2, box[3]) - max(y1, box[1]))

    for path, where, e in _schema.entries(cfg):
        if path == "silk.text":
            on = reach(e["x"], e["y"], e["x"], e["y"]) >= 0
        elif "x1" not in _schema.TABLES[path].keys:
            continue
        elif path in AREAS and (e["x1"] == e["x2"] or e["y1"] == e["y2"]):
            out.append(f"{where} has no width or no height, so it is no area at all")
            continue
        else:
            into = reach(e["x1"], e["y1"], e["x2"], e["y2"])
            on = into > AT_MM if path in AREAS else into >= 0
        if not on:
            out.append(f"{where} is {_rules.off_board(box)}")
    mh = _schema.settings(cfg, "mounting_holes")
    spots = [("[mounting_holes]", ref, x, y, float(mh.get("diameter_mm") or 0.0) / 2)
             for ref, (x, y) in zip(hole_refs(cfg), mh.get("positions") or [])]
    spots += [("[fiducials]", ref, x, y, 0.0) for ref, _side, x, y in _lib.fiducial_sites(cfg)]
    out += [f"{where} {ref} at ({x:g}, {y:g}) is {_rules.off_board(box)}"
            for where, ref, x, y, r in spots if reach(x - r, y - r, x + r, y + r) < 0]
    return out


def count_faults(cfg: dict) -> tuple[list[str], list[str]]:
    """Two settings that say one thing, and do not say the same."""
    out, notes = [], []
    build, frame = cfg.get("build") or {}, _schema.settings(cfg, "frame")
    box = frame.get("outline_bbox")
    if box and build.get("width_mm") and build.get("height_mm"):
        w, h = abs(box[2] - box[0]), abs(box[3] - box[1])
        if max(abs(w - build["width_mm"]), abs(h - build["height_mm"])) > frame["tolerance_mm"]:
            line = (f"[build] makes a board of {build['width_mm']:g} x {build['height_mm']:g} mm, and "
                    f"[frame] outline_bbox says {w:g} x {h:g}")
            if (cfg.get("hooks") or {}).get("pre_snapshot"):
                notes.append(line + ". A pre_snapshot script may draw the rest, and `make check` measures it")
            else:
                out.append(line)
    for table in ("mounting_holes", "fiducials"):
        t = cfg.get(table) or {}
        n = len(t.get("positions") or [])
        if t.get("count") is not None and t["count"] != n:
            out.append(f"[{table}] count = {t['count']}, and positions has {n}")
    return out, notes


def fab_faults(cfg: dict, rules: _rules.Rules, layers: int) -> tuple[list[str], list[str]]:
    """The rules and sizes against [fab.limits], its accept entries honoured."""
    try:
        L = _rules.fab_limits(cfg, layers)
    except _rules.RuleError as exc:
        return [str(exc)], []
    asked = _rules.finer_than_fab({"Default": rules.clearance_mm},
                                  _lib.sync_project_rules({}, cfg), L)
    if _schema.settings(cfg, "rules").get("min_clearance_mm") == 0:
        asked.append(("spacing", f"[rules] min_clearance_mm = 0 lets a pad with a clearance of its own "
                                 f"go down to nothing (minimum {L['space_min_mm']:g}). Leave it out"))
    bad, notes = [], []
    waived = {str(a.get("check")) for a in L.get("accept") or []}
    for check, msg in asked + size_faults(cfg, L):
        if _rules.limit_accept(cfg, check, msg) or check in waived:
            # What the entry covers is judged on the board, place by place.
            notes.append(f"{msg} ([[fab.limits.accept]] has an entry for {check})")
        else:
            bad.append(msg)
    return bad, notes


# The word a supply is known by. A name in which it is broken is no name.
SUPPLY = re.compile(r"gndd?|vddd?|vinn?|v(?:cc|ss|ee|bus|bat|out|sys|ref)")
# Words of net names that are one slip from another such word: ADC and DAC.
USUAL = frozenset("a ac adc ap bst c cam cap ch com cp cpu d da dac dio gnss gpu i io iso lcd led mcu mot "
                  "mpu o p pa ref reg rf s sens sh shd shld sns sys tref ttref".split())
# The mark of a signal that acts when it is low, as it is written in a name. An
# nRF52 is a chip.
LOW = re.compile(r"(?<![A-Za-z\d])(?:n(?=[A-Z])(?!RF(?![A-Za-z]))|[nN]_(?=[A-Za-z\d]))"     # nRST, LCD_nRST, N_RST
                 r"|(?:(?<=[A-Z\d])n|_[nN])(?=\d*(?![A-Za-z\d]))"                            # RSTn, RST_N, CSn1
                 r"|~\{|\}|[#~]")                                                            # ~{RST}, RST#
# Signals that do so. Of another, the N may as well be one of a pair or a neutral.
ACTS_LOW = frozenset("ack alert boot busy cas cd ce clr cs det dis drdy en err fault flt hold int irq kill ldac "
                     "load lock mr mute nmi oe off ok on pd pdn pg pgood pwdn pwron ras rd rdy ready req reset rst sd "
                     "shdn shutdown sleep slp srst ss standby start stby stop sync trst wake we wp wr".split())


def plain(net: str) -> str:
    """A net's name without what says nothing: SPI_CLK is SPI-CLK and spi_clk. What
    does say something stays: a mark between two digits (P1_2 is not P12), a sign at
    an end (IN+, D-, -12V), a plus before a word (+IN)."""
    s = re.sub(r"(?<=\d)[-_ .](?=\d)", "|", net)
    s = re.sub(r"[_ .]|(?<=[A-Za-z\d])-(?=[A-Za-z]{2})", "", s.casefold())
    return re.sub(r"^\+(?=\d|v|bat)", "", s)


def meant(net: str, low: bool | None = None) -> str:
    """The same of what the name says: +3.3V and 3V30 are 3V3, and nRST, RST_N
    and ~{RST} are RST#. SLOT1_12V is no 1.12 V. `low`: is an N before or behind
    a name that mark? None: where the signal is one that has it."""
    s, marks = LOW.subn("", net)
    if low is False or low is None and not any(
            w in ACTS_LOW or re.search(r"rst|reset", w) for w in re.findall(r"[a-z]+", s.casefold())):
        s, marks = net, 0
    s = re.sub(r"(\d)\.(\d+)V", r"\1V\2", s, flags=re.I)
    s = re.sub(r"^(\+?\d)_(\d+V)$", lambda m: f"{m[1]}V{m[2][:-1]}", s, flags=re.I)
    s = re.sub(r"(\dV\d*?)0+(?!\d)", r"\1", s, flags=re.I)
    return plain(s) + ("#" if marks else "")


def as_written(net: str) -> str:
    """In its own capitals, with one mark between its words, whichever it was."""
    return re.sub(r"[-_ .]+", "_", net)


def one_of_pair(net: str, known: set[str]) -> bool:
    """Is there a P for its N: IN_P beside IN_N? PWR is none for nWR, nor for N_WR.
    `known`: every net's name as_written."""
    other = LOW.sub(lambda m: m[0].translate({ord("n"): "p", ord("N"): "P"}), net)
    return other != net and as_written(other) in known


def spellings(nets) -> dict[str, list[str]]:
    """{net: every net of the same name, itself too, in the order given}."""
    known = {as_written(n) for n in nets}
    out: dict[str, list[str]] = {}
    by: dict[str, list[str]] = {}
    keys = {n: (plain(n), meant(n, False if one_of_pair(n, known) else None)) for n in nets}
    for net in nets:
        names = list(dict.fromkeys(n for key in keys[net] for n in by.get(key, [])))
        names.append(net)
        for n in names:
            out[n] = by[keys[n][0]] = by[keys[n][1]] = names
    return out


def swapped(a: str, b: str) -> bool:
    """GDN for GND: the same but for two neighbouring letters. 1V2 is not 12V."""
    odd = [i for i, (p, q) in enumerate(zip(a, b)) if p != q]
    if not len(a) == len(b) > 2 or len(odd) != 2 or odd[1] != odd[0] + 1:
        return False
    i, k = odd
    return a[i] == b[k] and a[k] == b[i] and (a[i] + a[k]).isalpha()


def letter_off(net: str, supply: str) -> bool:
    """GMD or GNBD for GND, VBS for VBUS: one letter inside a word. At either
    end of one it makes another name (AGND, VDDA, SBUS, VA_SNS and VB_SNS), and
    so does a digit or a sign anywhere."""
    if len(net) == len(supply):
        odd = [i for i, (p, q) in enumerate(zip(net, supply)) if p != q]
        i = odd[0] if len(odd) == 1 else 0
        return i > 0 and (net[i - 1:i + 2] + supply[i]).isalpha() and i + 1 < len(net)
    few, more = sorted((net, supply), key=len)
    return len(more) - len(few) == 1 and len(net) > 2 and any(
        more[:i] + more[i + 1:] == few and more[i - 1:i + 2].isalpha() for i in range(1, len(more) - 1))


def slip_of(net: str, supplies: list[str]) -> tuple[str | None, bool]:
    """(the supply that `net` looks like, is it bound to be a slip of it). It is
    when the word for a supply is broken in it. GND_LFT beside GND_FLT may be a
    slip or two grounds, and VDD_ADC beside VDD_DAC is two supplies."""
    def bare(s: str) -> str:
        return re.sub(r"[-_ .]+", "_", s).casefold().lstrip("+")

    def words(s: str, whole: bool) -> set[str]:
        return {w for w in re.split("_" if whole else f"_|({SUPPLY.pattern})", s) if w}

    def usual(w: str) -> bool:
        return (len(w) == 1 or w in USUAL or w[0] == "v" and w[1:] in USUAL
                or re.fullmatch(f"[a-z]?(?:{SUPPLY.pattern})|.?end", w) is not None)

    def short(w: str, of: str) -> bool:         # VC_MCU beside VCC_MCU
        return (SUPPLY.fullmatch(of) is not None and SUPPLY.fullmatch(w) is None
                and w in {of[:i] + of[i + 1:] for i in range(len(of))})

    def before(w: str, of: str) -> bool:        # VAIN beside AVIN: a V stands before what it is for, or behind
        return w[0] == "v" and w[1:2] == of[0] and SUPPLY.fullmatch(of[1:]) is not None

    me, maybe = bare(net), None
    for supply in supplies:
        s = bare(supply)
        swap = swapped(me, s)
        # AGNDD, but GNDD is a digital ground.
        twice = me == s + s[-1:] and SUPPLY.fullmatch(me.rpartition("_")[2]) is None
        if supply == net or not (swap or twice or letter_off(me, s)):
            continue
        mine, its = words(me, swap) - words(s, swap), words(s, swap) - words(me, swap)
        if mine and its and all(map(usual, mine | its)) and not (
                twice or any(short(w, of) for w in mine for of in its)):
            continue
        # With a letter less it may be a word of its own: PGD is `power good`.
        if len(SUPPLY.findall(me)) < len(SUPPLY.findall(s)) and (
                swap and not any(before(w, of) for w in mine for of in its) or "gnd" in s and len(me) >= len(s)):
            return supply, True
        maybe = maybe or supply
    return maybe, False


def net_faults(cfg: dict, pads: Pads) -> tuple[list[str], list[str]]:
    """Nets that are one with another but for a slip. See the module docstring."""
    on: dict[str, list[tuple[str, str]]] = {}
    for (ref, pad), row in pads.items():
        if row.net != "NC":
            on.setdefault(row.net, []).append((ref, pad))
    twins, known = spellings(on), {as_written(n) for n in on}
    poured = {str(z["net"]) for z in (cfg.get("zones") or {}).get("pour") or []}
    power = _schema.table(cfg, "nets.power").get("patterns")
    # Three letters are too few to say what one of them was, but for a ground.
    supplies = sorted((n for n in on if "GND" in n.upper() or len(plain(n)) > 3 and (
        n in poured or _rules.net_matches(n, power))), key=lambda n: (-len(on[n]), n))
    # A name that board.toml has too was not mistyped in netlist.csv.
    written = {str(one).strip() for path, _where, e in _schema.entries(cfg) if path != "netlist.accept"
               for key, v in e.items() if getattr(_schema.TABLES[path].keys.get(key), "of", "") in ("net", "nets")
               for one in (v if isinstance(v, list) else [v])}
    joined = {n for n in on if len(on[n]) > 1}
    # Of two names a letter apart, the slip is the one in which a supply's word is
    # broken, or else the one on fewer pins: first come those.
    typed = sorted((n for n in on if n in joined and n not in written), key=lambda n: len(on[n]))
    bad, notes, spare, alike = [], [], [], []

    def at(net: str) -> str:
        ref, pad = on[net][0]
        return (f"{net} ({ref}.{pad}" + (f" and {len(on[net]) - 1} more" if len(on[net]) > 1 else "")
                + f", line {pads[ref, pad].line})")

    def entry(a: str, b: str) -> str:
        """What to write of two nets, the odd one first."""
        a, b = sorted((a, b), key=lambda n: (re.fullmatch(f"[a-z]?(?:{SUPPLY.pattern})", n.casefold().lstrip("+"))
                                             is not None, len(on[n])))
        return f'[[netlist.accept]] net = "{a}", beside = "{b}"'

    def low_alike(a: str, b: str) -> bool:      # N_IN and IN_N
        return meant(a, True) == meant(b, True) and not (one_of_pair(a, known) or one_of_pair(b, known))

    # Which two nets that join something look like one, and is that bound to be a slip?
    one_name = [[n for n in names if n in joined] for names in {id(names): names for names in twins.values()}.values()]
    asked = {frozenset(two): (*two, True) for names in one_name for two in combinations(names, 2)}
    spelled = set(asked)
    for i, net in enumerate(typed):
        for other in (n for n in supplies if n in joined):
            near, sure = slip_of(net, [other])
            if near:
                back = slip_of(other, [net])[1]
                asked.setdefault(frozenset((net, other)), (other, net, True) if back else (net, other, sure))
        for other in typed[i + 1:] if LOW.search(net) else []:
            if low_alike(net, other):
                asked.setdefault(frozenset((net, other)), (net, other, False))

    # What the file says to that. An entry is for the two it names, or for a net
    # that ends at one pin, and it is refused when nobody asked.
    ends: dict[str, str] = {}                   # {a net that ends at one pin: why}
    apart: set[frozenset] = set()
    for e in (cfg.get("netlist") or {}).get("accept") or []:
        net, beside = str(e["net"]).strip(), str(e.get("beside") or "").strip()
        if not beside:
            ends[net] = e["reason"]
        elif frozenset((net, beside)) in asked:
            apart.add(frozenset((net, beside)))
            notes.append(f"accepted: {at(net)} is not joined to {at(beside)} -- {e['reason']}")
        elif net in on and beside in on:        # else name_faults says so
            alone = next((n for n in (net, beside) if n not in joined), None)
            bad.append(f"[[netlist.accept]] {net} beside {beside}: " + (
                f"{alone} has one pin. That it ends there is said by an entry without `beside`" if alone else
                "nothing takes one for the other. Remove the entry"))

    left = {two: asked[two] for two in asked if two not in apart}
    for names in one_name:
        pairs = [two for two in combinations(names, 2) if frozenset(two) in left]
        names = [n for n in names if any(n in two for two in pairs)]
        if pairs:
            bad.append(f"netlist.csv has {' and '.join(map(at, names))}: one name spelled {len(names)} ways makes "
                       f"{len(names)} nets, and nothing joins them. Use one spelling, or say why they are apart: "
                       + " and ".join(entry(*two) for two in pairs))
    for net, near, sure in (left[two] for two in left if two not in spelled):
        (bad if sure else notes).append(
            f"netlist.csv has {at(net)} and {at(near)}: two nets "
            + ("whose names say the same" if low_alike(net, near) else "a letter apart")
            + ", and nothing joins them. " + (
                f"Use one name, or say why they are apart: {entry(net, near)}" if sure else
                f"Is one a slip of the other? If not, say so: {entry(net, near)}"))

    # The same letters in another order, SAD for SDA. IO12 is no slip of IO21.
    letters = {n: (sorted(re.sub(r"\d", "", plain(n))), re.sub(r"\D", "", n)) for n in on}
    for net in (n for n in on if n not in joined):
        (ref, pad), = on[net]
        near, sure = slip_of(net, supplies)
        # The slip may be in the other: VSYS on a contact, and VYSS on two parts.
        broken = [(n, slip_of(n, [net])) for n in typed] if net in supplies else []
        like = next((n for n in on if n not in twins[net] and letters[n] == letters[net]), None)
        if near and len(net) < len(near) and not sure:
            near, like = None, near
        near = (next((n for n in twins[net] if n != net), None) or near
                or next((n for n, (hit, sure) in broken if hit and sure), None))
        like = like or next((n for n, (hit, _sure) in broken if hit), None)
        if net in ends:
            notes.append(f"accepted: {net} ends at {ref}.{pad} -- {ends[net]}")
        elif _lib.is_connector(cfg, ref) and near is None:
            (alike if like else spare).append(
                f"{net} ({ref}.{pad}" + (f", and there is a net {like}" if like else "") + ")")
        else:
            near = near or like or _schema.nearest(net, sorted(set(on) - {net}))
            bad.append(f"netlist.csv line {pads[ref, pad].line}: net {net} has one pin, {ref}.{pad}, so it "
                       f"joins nothing" + (f". Did you mean {near}?" if near else "")
                       + ". One that is meant to end there goes in [[netlist.accept]]; an unused "
                         "pin gets the net NC")
    for net in (n for n in ends if n in joined):
        other = next((next(iter(two - {net})) for two in left if net in two), None)
        bad.append(f"[[netlist.accept]] {net}: the net has {len(on[net])} pins, so it ends nowhere. Remove the "
                   f"entry, or it hides the day it does" + (
                       f'. That it is not {other} is said with beside = "{other}"' if other else ""))
    if alike or spare:                          # each that may be a slip, and some of the others
        notes.append(f"{len(alike) + len(spare)} connector contact(s) with a net of their own, joined to "
                     f"nothing: {_some(alike + spare, max(24, len(alike)))}")
    return bad, notes


@dataclass(frozen=True)
class Bom:
    name: str
    refs: set[str]
    ordered: bool                   # [fab.jlc] bom_csv, which the fab fits the parts from
    bare: frozenset[str] = frozenset()      # ... and the parts it has no number for


def read_boms(cfg: dict, cfg_dir: Path) -> tuple[list[Bom], list[str]]:
    """(the BOMs that board.toml names, what is wrong with them besides their
    parts). One file may be both; then it is read as the export reads it."""
    sc = cfg.get("schematic") or {}
    jlc = (cfg.get("fab") or {}).get("jlc") or {}
    boms: dict[Path, Bom] = {}
    bad = []
    for where, name in (("[schematic] bom", sc.get("bom")), ("[fab.jlc] bom_csv", jlc.get("bom_csv"))):
        path = (cfg_dir / str(name)).resolve()
        if name and not path.is_file():
            bad.append(f"{where} names {name}, which is not there")
        elif name and "jlc" in where:
            lines = _assembly.bom_lines(path)
            lost = _assembly.overwritten(path, cfg_dir / str((cfg.get("fab") or {}).get("out_dir", "fab")))
            bad += [*([lost] if lost else []), *_assembly.wrong_evidence(cfg, lines).values()]
            boms[path] = Bom(str(name), {ref for line in lines for ref in line["refs"]}, True,
                             frozenset(_assembly.without_number(lines)))
        elif name:
            boms[path] = Bom(str(name), set(_lib.load_bom(path, sc)), False)
    return list(boms.values()), bad


def bom_faults(refs: set[str], cfg: dict, bom: Bom) -> tuple[list[str], list[str]]:
    """The parts of netlist.csv and [parts.X] dnp against a BOM, both ways.

    Marked not fitted and still in the BOM, the fab fits it. Fitted and not in
    the BOM, the boards come back without it, unless [[fab.jlc.not_assembled]]
    says who fits it. In the BOM and no part of this board, it is the line of
    another one: a slip, or a BOM that was not kept up. A screw or a heat sink
    is no slip, and not_assembled says that too.
    """
    out, notes = [], []
    dnp = {r for r in refs if _lib.part_spec(cfg, r).get("dnp")}
    jlc = (cfg.get("fab") or {}).get("jlc") or {}
    by_hand = {str(e.get("ref") or "").strip() for e in jlc.get("not_assembled") or []}
    remarks = {r for r in bom.refs - refs if not re.fullmatch(r"[\w.]+", r)}

    def say(them: set[str], why: str, to: list[str] = out) -> None:
        if them:
            to.append(f"{bom.name} {why.format(_some(sorted(them, key=_natural)))}")

    say(remarks, "has {} among the designators, and that is no part. Name each part, and put a remark in "
                 "another column")
    say(dnp & bom.refs, "lists {}, which board.toml marks dnp = true. Take them out of one or the other")
    say(refs - dnp - by_hand - bom.refs, "does not have {}. Add them, mark them [parts.X] dnp = true, or "
                                         "list each in [[fab.jlc.not_assembled]]")
    strange = bom.refs - refs - remarks - by_hand
    if not bom.ordered:
        say(strange, "lists {}, and netlist.csv has no such part, so the schematic does not show it", notes)
        return out, notes
    say(by_hand & bom.refs & refs, "lists {}, and [[fab.jlc.not_assembled]] says the fab does not fit it. "
                                   "Take it out of one or the other")
    say(strange, "lists {}, and netlist.csv has no such part. " + (
        "One of your scripts may add it" if _scripted(cfg) else
        "What the fab does not fit, a screw or a heat sink, goes in [[fab.jlc.not_assembled]]"),
        notes if _scripted(cfg) else out)
    say(set(bom.bare & refs - by_hand), "has no part number of JLCPCB's (C and digits) for {}: `make assembly` will "
                                        "not pass without", notes)
    return out, notes


def missing_script(cmd: str, cfg_dir: Path) -> str | None:
    """The script of a plain hook command that is not there: `tools/rf.py`, or
    `python3 -u tools/rf.py {board}`. Whatever else a shell can make of a line is
    the shell's to judge, and it says so at the end of `make build`."""
    try:
        words = shlex.split(cmd)
    except ValueError:
        return None
    plain = re.compile(r"(?:\{board_dir\}/)?[^;&|<>`$(){}*?\[\]~]+")
    while words and re.match(r"\w+=", words[0]):
        words = words[1:]
    if re.fullmatch(r"\S+\.py", cmd):           # the board's own, whatever its name (run_hooks.py)
        script = cmd
    elif re.search(r"[;&|<>`$()]", cmd) or not words:
        return None
    elif re.fullmatch(r"\{python\}|(?:\S*/)?(?:python[\d.]*|(?:ba|da|z|k)?sh)", words[0]):
        rest = words[1:]
        while rest and re.fullmatch(r"-[uBEIsSOexv]+", rest[0]):
            rest = rest[1:]
        script = rest[0] if rest and not rest[0].startswith("-") else ""
    else:                                       # a program without a folder is looked for on the PATH
        script = words[0] if "/" in words[0] else ""
    if not plain.fullmatch(script) or (cfg_dir / script.replace("{board_dir}", ".")).exists():
        return None
    return script


def file_faults(cfg: dict, cfg_dir: Path) -> list[str]:
    """The library folders and the scripts that would otherwise fail an hour in,
    and an entry that would hold the board to nothing."""
    out: list[str] = []
    libs = cfg.get("libs") or {}
    for key in ("vendor_dir", "footprint_dirs", "symbol_dirs"):
        given = libs.get(key) or []
        # KiCad's own folders are written in full, and are in the container only.
        out += [f"[libs] {key} names {d}, which is not there"
                for d in ([given] if isinstance(given, str) else given)
                if not Path(d).is_absolute() and not (cfg_dir / d).is_dir()]
    from run_hooks import STAGES, parse_hook_list
    for stage in STAGES:
        for script in filter(None, (missing_script(cmd, cfg_dir) for cmd in parse_hook_list(cfg, stage))):
            out.append(f"[hooks] {stage} names {script}, which is not there")
    out += [f"[hooks] files: {name}: `**` does not look into folders below here. Name each folder" if "**" in name else
            f"[hooks] files: {name} fits no file"
            for name, found in _inputs.listed(cfg, cfg_dir).items() if "**" in name or not found]
    return out


def check_files(cfg: dict, cfg_dir: Path, rows: list[_netlist.Row]) -> tuple[list[str], list[str]]:
    """Everything that can be known before there is a board."""
    copper = _lib.copper_layers(cfg)
    planes = _lib.plane_layers(cfg)
    bad = [f"[{path}] {key} is missing. {_schema.TABLES[path].keys[key].help}"
           for path, key in NEEDED if _schema.table(cfg, path).get(key) in (None, "", [])]
    notes: list[str] = []

    def add(found: tuple[list[str], list[str]]) -> None:
        bad.extend(found[0])
        notes.extend(found[1])

    rules = None
    try:
        rules = _rules.load(cfg)
        add(fab_faults(cfg, rules, len(copper)))
        add(rule_faults(cfg, rules))
    except _rules.RuleError as exc:
        bad.append(str(exc))
    bad += stray_faults(cfg)
    add(count_faults(cfg))
    pours = (cfg.get("zones") or {}).get("pour") or []
    add(_rules.pour_faults(pours, copper, _rules.board_box(cfg)))
    bare = [p for p in planes if p not in {_lib.canon_layer(z["layer"]) for z in pours}]
    if bare:
        line = (f"[layers] planes: nothing is poured on {', '.join(bare)}, so it is an empty layer "
                f"that no track may use. Give it a [[zones.pour]]")
        (notes if (cfg.get("hooks") or {}).get("pre_snapshot") else bad).append(line)
    try:
        pads = _netlist.by_pad(rows, cfg.get("pin_alias") or [])
    except _netlist.NetlistError as exc:
        return bad + str(exc).split("\n"), notes
    spare = _netlist.spare_columns(rows)
    if spare:
        notes.append(f"netlist.csv has a column no pass reads: {_some(spare)}")
    boms, wrong = read_boms(cfg, cfg_dir)
    names = Names(cfg, pads, copper, {ref for bom in boms if bom.ordered for ref in bom.refs})
    add(name_faults(cfg, names))
    if rules is not None:
        add(class_faults(cfg, rules, names))
    add(net_faults(cfg, pads))
    bad += wrong
    for bom in boms:
        add(bom_faults(names.refs, cfg, bom))
    bad += file_faults(cfg, cfg_dir)
    return bad, notes


# --------------------------------------------------------------------------
# the board
# --------------------------------------------------------------------------


def board_faults(cfg: dict, pads: Pads,
                 board: _boardtext.Board) -> tuple[list[str], list[str]]:
    """The board against netlist.csv: parts, footprints, pads, nets, layers.

    A pad of a footprint that no symbol pin stands for, such as the metal pad
    under a chip, comes out on no net, and every later check takes the board's
    word for it. Only a mounting pad may do without a row: it is listed.
    """
    out: list[str] = []
    loose: list[str] = []
    copper = [_lib.canon_layer(n) for n in board.copper]
    if copper != _lib.copper_layers(cfg):
        out.append(f"the board has the copper layers {', '.join(copper)}, and board.toml asks for "
                   f"{', '.join(_lib.copper_layers(cfg))}")
    rows: dict[str, dict[str, _netlist.Row]] = {}
    for (ref, pad), row in pads.items():
        rows.setdefault(ref, {})[pad] = row
    gone = sorted(rows.keys() - board.parts.keys(), key=_natural)
    if gone:
        out.append(f"not on the board: {_some(gone)}")
    # load_board calls the second of a name `U1#2`.
    twice = sorted({r.partition("#")[0] for r in board.parts if "#" in r} & rows.keys(), key=_natural)
    if twice:
        out.append(f"on the board more than once: {_some(twice)}")
    for ref in sorted(rows.keys() & board.parts.keys(), key=_natural):
        part = board.parts[ref]
        want = str(_lib.part_spec(cfg, ref).get("footprint") or "").split(":")[-1]
        have = part.footprint.split(":")[-1]
        if want and have != want:
            out.append(f"{ref} has the footprint {have}, and board.toml gives it {want}")
        on: dict[str, set[str]] = {}
        for p in part.pads:
            if p.copper and p.number:
                on.setdefault(p.number, set()).add("" if p.net.startswith("unconnected-") else p.net)
        bare = sorted(on.keys() - rows[ref].keys(), key=_natural)
        if MOUNT in bare:
            bare.remove(MOUNT)
            loose.append(ref)
        if bare:
            out.append(f"{ref}: no row in netlist.csv for pad(s) {_some(bare)} of {have}. Give each "
                       f"its net, or NC and the reason in Note")
        none = sorted(rows[ref].keys() - on.keys(), key=_natural)
        if none:
            out.append(f"{ref}: netlist.csv has pin(s) {_some(none)}, and {have} has no such pad")
        for pad in sorted(on.keys() & rows[ref].keys(), key=_natural):
            net = rows[ref][pad].net
            if on[pad] != {"" if net == "NC" else net}:
                got = " and ".join(sorted(n or "no net" for n in on[pad]))
                out.append(f"{ref}.{pad} is on {got}, and netlist.csv says {net}")
    return out, [f"mounting pads ({MOUNT}) with no row, so on no net: {_some(loose, 24)}"] if loose else []


def _off(where: str, x: float, y: float, rot: float | None, back: bool,
         part: _boardtext.Part, board: _boardtext.Board) -> str | None:
    """How a part stands elsewhere than its entry says, None when it is there."""
    px, py = board.to_frame(part.x, part.y)
    odd = []
    if math.hypot(px - x, py - y) > AT_MM:
        odd.append(f"at ({px:.2f}, {py:.2f}), not ({x:.2f}, {y:.2f})")
    if rot is not None and abs((part.rot - rot + 180.0) % 360.0 - 180.0) > AT_DEG:
        odd.append(f"turned {part.rot % 360:g} degrees, not {rot % 360:g}")
    if part.back != back:
        odd.append(f"on the {'bottom' if part.back else 'top'}, not the {'bottom' if back else 'top'}")
    return f"{where}: on the board it is {', '.join(odd)}" if odd else None


def _on_board(part: _boardtext.Part, board: _boardtext.Board) -> bool:
    """Is some pad of it, or a hole, inside the outline's box?"""
    x1, y1, x2, y2 = board.outline
    for p in part.pads:
        x, y = _boardtext.local_to_page(part.x, part.y, part.rot, p.x, p.y)
        r = max(p.w, p.h, p.peg_mm) / 2
        if x1 - r < x < x2 + r and y1 - r < y < y2 + r:
            return True
    return False


def place_faults(cfg: dict, board: _boardtext.Board) -> list[str]:
    """Every locked part, hole and mark against its place in board.toml."""
    want = [(f"[[floorplan.place]] {e['ref']}", str(e["ref"]).strip(), float(e["x"]), float(e["y"]),
             float(e.get("rotation", 0.0)), e.get("side", "top") == "bottom")
            for e in (cfg.get("floorplan") or {}).get("place") or [] if e.get("locked", True)]
    if (cfg.get("mounting_holes") or {}).get("positions"):
        want += [(f"[mounting_holes] {ref}", ref, x, y, None, False) for ref, x, y in sites(cfg)]
    want += [(f"[fiducials] {ref}", ref, x, y, None, side == "bottom")
             for ref, side, x, y in _lib.fiducial_sites(cfg)]
    out = []
    for where, ref, x, y, rot, back in want:
        part = board.parts.get(ref)
        out.append(f"{where}: not on the board" if part is None
                   else _off(where, x, y, rot, back, part, board))
    return [f for f in out if f]


def check_board(cfg: dict, rows: list[_netlist.Row], path: Path,
                placed: bool = True) -> tuple[list[str], list[str]]:
    """The board at `path` against both files. placed=False: it was only just
    made, and its parts do not stand anywhere yet."""
    try:
        pads = _netlist.by_pad(rows, cfg.get("pin_alias") or [])
        board = _boardtext.load_board(path)
    except ValueError as exc:                   # NetlistError is one
        return [str(exc)], []
    bad, notes = board_faults(cfg, pads, board)
    if not placed:
        return bad, notes
    bad += place_faults(cfg, board)
    parts = {ref for ref, _pad in pads}
    own = parts | set(hole_refs(cfg)) | {s[0] for s in _lib.fiducial_sites(cfg)}
    extra = sorted((r for r in board.parts.keys() - own if r.partition("#")[0] not in parts),
                   key=_natural)
    beside = sorted((r for r, p in board.parts.items() if p.pads and not _on_board(p, board)), key=_natural)
    if beside:
        bad.append(f"beside the board, not on it: {_some(beside)}")
    line = f"on the board and in neither netlist.csv nor board.toml: {_some(extra)}"
    if extra and _scripted(cfg):
        notes.append(line + ". Added by your own scripts?")
    elif extra:
        bad.append(line)
    return bad, notes


# --------------------------------------------------------------------------


def main() -> int:
    ap = _lib.pass_parser(NAME, board=False)
    ap.add_argument("--board", help="the board, for --stage board")
    ap.add_argument("--snapshot", help="with --stage board: hold the record of the build "
                                       "beside it to the files as they are now")
    ap.add_argument("--stage", choices=("files", "board"), default="files")
    args = ap.parse_args()
    cfg = _lib.load_config(args.config)
    cfg_dir = Path(args.config).resolve().parent
    rows = _lib.netlist_rows(args.netlist)

    if args.stage == "files":
        bad, notes = check_files(cfg, cfg_dir, rows)
    else:
        path = Path(args.board or "")
        if not path.is_file():
            _lib.fail(f"{path}: no board -- run `make build` first")
        bad, notes = check_board(cfg, rows, path)
        if args.snapshot:
            old, said = _inputs.compare(cfg, _inputs.Files.of(args), rows)
            bad, notes = old + bad, said + notes

    for n in notes:
        log(f"  note  config: {n}")
    for f in bad:
        log(f"  FAIL  config: {f}")
    if not bad:
        log("  PASS  config: " + (
            "every name in board.toml is one on this board, and the fab can make it"
            if args.stage == "files" else
            "the board is the one board.toml and netlist.csv describe"))
    _lib.emit(NAME, stage=args.stage, ok=not bad, failures=bad, notes=notes)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
