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
common ([connector_policy] prefixes). Those are listed, and refused when the
name is another net's with two letters swapped (`GDN`), or a letter off a
supply (`GMD`): the contact that should carry the ground would carry nothing.
And two nets are refused, however many pins each has, when their names differ
only in what says nothing: `_`, `.`, a space, a leading `+`, upper and lower
case, `3.3V` for `3V3`. Two capacitors on `G_ND` are joined to each other and to
no ground. A net that is meant as it is gets accepted by name:

    [[netlist.accept]]
    net    = "ANT_TEST"
    reason = "a test pad for the probe, nothing else on it"

Pure Python: no KiCad, reads the board as text. Writes nothing.
"""

from __future__ import annotations

import math
import re
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _boardtext  # noqa: E402
import _inputs  # noqa: E402
import _lib  # noqa: E402
import _netlist  # noqa: E402
import _rules  # noqa: E402
import _schema  # noqa: E402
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


def _some(names, n: int = 12) -> str:
    names = list(names)
    return ", ".join(names[:n]) + (f" and {len(names) - n} more" if len(names) > n else "")


def _natural(s: str) -> list:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s)]


# --------------------------------------------------------------------------
# files
# --------------------------------------------------------------------------


class Names:
    """What there is to name: the board's parts, nets, pads and layers."""

    def __init__(self, cfg: dict, pads: Pads, copper: list[str]):
        self.pads, self.copper = pads, copper
        self.refs = {ref for ref, _pad in pads}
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
                if e.get("auto"):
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


def count_faults(cfg: dict) -> list[str]:
    """Two settings that say one thing, and do not say the same."""
    out = []
    build, frame = cfg.get("build") or {}, _schema.settings(cfg, "frame")
    box = frame.get("outline_bbox")
    if box and build.get("width_mm") and build.get("height_mm"):
        w, h = abs(box[2] - box[0]), abs(box[3] - box[1])
        if max(abs(w - build["width_mm"]), abs(h - build["height_mm"])) > frame["tolerance_mm"]:
            out.append(f"[build] makes a board of {build['width_mm']:g} x {build['height_mm']:g} mm, and "
                       f"[frame] outline_bbox says {w:g} x {h:g}")
    for table in ("mounting_holes", "fiducials"):
        t = cfg.get(table) or {}
        n = len(t.get("positions") or [])
        if t.get("count") is not None and t["count"] != n:
            out.append(f"[{table}] count = {t['count']}, and positions has {n}")
    return out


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


def plain(net: str) -> str:
    """A net's name without what says nothing. A mark between two digits does:
    P1_2 is not P12."""
    s = re.sub(r"(\d)[._](\d+)V", r"\1V\2", net, flags=re.I)
    s = re.sub(r"(?<=\d)[_ .](?=\d)", "|", s)
    return re.sub(r"[_ .]", "", s).casefold().removeprefix("+")


def swapped(a: str, b: str) -> bool:
    """GDN for GND: the same but for two neighbouring letters. 1V2 is not 12V."""
    odd = [i for i, (p, q) in enumerate(zip(a, b)) if p != q]
    if not len(a) == len(b) > 2 or len(odd) != 2 or odd[1] != odd[0] + 1:
        return False
    i, k = odd
    return a[i] == b[k] and a[k] == b[i] and (a[i] + a[k]).isalpha()


def letter_off(net: str, supply: str) -> bool:
    """GMD or GNBD for GND. A letter in front or behind makes a name of its own
    (AGND, VDDA), and so does a digit or a sign."""
    if len(net) == len(supply):
        odd = [p + q for p, q in zip(net, supply) if p != q]
        return len(odd) == 1 and odd[0].isalpha()
    few, more = sorted((net, supply), key=len)
    return len(more) - len(few) == 1 and any(
        more[:i] + more[i + 1:] == few and more[i].isalpha() for i in range(1, len(more) - 1))


def net_faults(cfg: dict, pads: Pads) -> tuple[list[str], list[str]]:
    """Nets that are one with another but for a slip. See the module docstring."""
    on: dict[str, list[tuple[str, str]]] = {}
    for (ref, pad), row in pads.items():
        if row.net != "NC":
            on.setdefault(row.net, []).append((ref, pad))
    twins: dict[str, list[str]] = {}
    for net in on:
        twins.setdefault(plain(net), []).append(net)
    poured = {str(z["net"]) for z in (cfg.get("zones") or {}).get("pour") or []}
    power = _schema.table(cfg, "nets.power").get("patterns")
    # Three letters are too few to say what one of them was, but for a ground.
    supplies = {plain(n) for n in on if (n in poured or _rules.net_matches(n, power))
                and ("GND" in n.upper() or len(plain(n)) > 3)}

    accepts = {str(e["net"]).strip(): e["reason"]
               for e in (cfg.get("netlist") or {}).get("accept") or []}
    bad, notes, spare = [], [], []

    def at(net: str) -> str:
        ref, pad = on[net][0]
        return (f"{net} ({ref}.{pad}" + (f" and {len(on[net]) - 1} more" if len(on[net]) > 1 else "")
                + f", line {pads[ref, pad].line})")

    for names in twins.values():
        if len(names) == 1 or min(len(on[n]) for n in names) == 1:
            continue                    # a net with one pin is said below
        line = f"netlist.csv has {' and '.join(at(n) for n in names)}"
        why = next((accepts[n] for n in names if n in accepts), None)
        if why is None:
            bad.append(f"{line}: one name spelled {len(names)} ways makes {len(names)} nets, and nothing "
                       f"joins them. Use one spelling, or say in [[netlist.accept]] why they are apart")
        else:
            notes.append(f"accepted: {line}, not joined -- {why}")
    for net, pins in on.items():
        others = [n for n in twins[plain(net)] if n != net]
        if len(pins) > 1:
            if net in accepts and not others:
                bad.append(f"[[netlist.accept]] {net}: the net has {len(pins)} pins now. Remove "
                           f"the entry, or it hides the day it has one")
            continue
        (ref, pad), = pins
        row = pads[ref, pad]
        me = plain(net)
        near = next(iter(others), None) or next((twins[p][0] for p in twins if swapped(me, p)), None)
        if near is None and _lib.is_connector(cfg, ref):
            near = next((twins[p][0] for p in twins if p in supplies and letter_off(me, p)), None)
        if net in accepts:
            notes.append(f"accepted: {net} ends at {ref}.{pad} -- {accepts[net]}")
        elif _lib.is_connector(cfg, ref) and near is None:
            like = next((twins[p][0] for p in twins if p != me and sorted(p) == sorted(me)), None)
            spare.append(f"{net} ({ref}.{pad}" + (f", and there is a net {like}" if like else "") + ")")
        else:
            near = near or _schema.nearest(net, sorted(set(on) - {net}))
            bad.append(f"netlist.csv line {row.line}: net {net} has one pin, {ref}.{pad}, so it "
                       f"joins nothing" + (f". Did you mean {near}?" if near else "")
                       + ". One that is meant to end there goes in [[netlist.accept]]; an unused "
                         "pin gets the net NC")
    if spare:
        notes.append(f"{len(spare)} connector contact(s) with a net of their own, joined to "
                     f"nothing: {_some(spare, 24)}")
    return bad, notes


def bom_faults(refs: set[str], cfg: dict, bom: set[str], name: str) -> list[str]:
    """The parts of netlist.csv and [parts.X] dnp against a BOM, both ways.

    Marked not fitted and still in the BOM, the fab fits it. Fitted and not in
    the BOM, the boards come back without it, unless [[fab.jlc.not_assembled]]
    says who fits it. In the BOM and no part of this board, it is the line of
    another one: a slip, or a BOM that was not kept up.
    """
    dnp = {r for r in refs if _lib.part_spec(cfg, r).get("dnp")}
    jlc = (cfg.get("fab") or {}).get("jlc") or {}
    by_hand = {str(e.get("ref") or "").strip() for e in jlc.get("not_assembled") or []}
    out = []
    if dnp & bom:
        out.append(f"{name} lists {_some(sorted(dnp & bom, key=_natural))}, which board.toml marks "
                   f"dnp = true. Take them out of one or the other")
    missing = sorted(refs - dnp - by_hand - bom, key=_natural)
    if missing:
        out.append(f"{name} does not have {_some(missing)}. Add them, mark them [parts.X] dnp = "
                   f"true, or list each in [[fab.jlc.not_assembled]]")
    marks = {*hole_refs(cfg), *(s[0] for s in _lib.fiducial_sites(cfg))}
    strange = sorted(bom - refs - marks, key=_natural)
    if strange and not _scripted(cfg):          # a script of the board's own may add parts
        out.append(f"{name} lists {_some(strange)}, and netlist.csv has no such part")
    return out


def missing_script(cmd: str, cfg_dir: Path) -> str | None:
    """The script of a plain hook command that is not there. A command with
    shell in it is the shell's to read."""
    if re.search(r"[;&|<>`$()]", cmd):
        return None
    try:
        words = shlex.split(cmd)
    except ValueError:
        return None
    script = next((w for w in words if w.endswith((".py", ".sh"))), None)
    if script is None or "{" in script.replace("{board_dir}", ""):
        return None
    return None if (cfg_dir / script.replace("{board_dir}", str(cfg_dir))).is_file() else script


def file_faults(cfg: dict, cfg_dir: Path, refs: set[str]) -> list[str]:
    """The BOMs, the library folders, and the scripts that would otherwise fail
    an hour in."""
    out: list[str] = []
    libs = cfg.get("libs") or {}
    for key in ("vendor_dir", "footprint_dirs", "symbol_dirs"):
        given = libs.get(key) or []
        # KiCad's own folders are written in full, and are in the container only.
        out += [f"[libs] {key} names {d}, which is not there"
                for d in ([given] if isinstance(given, str) else given)
                if not Path(d).is_absolute() and not (cfg_dir / d).is_dir()]
    sc = cfg.get("schematic") or {}
    jlc = (cfg.get("fab") or {}).get("jlc") or {}
    boms: dict[Path, tuple[str, dict]] = {}
    for where, name, columns in (("[schematic] bom", sc.get("bom"), sc),
                                 ("[fab.jlc] bom_csv", jlc.get("bom_csv"), {})):
        if not name:
            continue
        path = cfg_dir / str(name)
        if not path.is_file():
            out.append(f"{where} names {name}, which is not there")
        elif path.resolve() not in boms:
            boms[path.resolve()] = (str(name), columns)
    for path, (name, columns) in boms.items():
        out += bom_faults(refs, cfg, set(_lib.load_bom(path, columns)), name)
    from run_hooks import STAGES, parse_hook_list
    for stage in STAGES:
        for script in filter(None, (missing_script(cmd, cfg_dir) for cmd in parse_hook_list(cfg, stage))):
            out.append(f"[hooks] {stage} names {script}, which is not there")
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
    bad += stray_faults(cfg) + count_faults(cfg)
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
    names = Names(cfg, pads, copper)
    add(name_faults(cfg, names))
    if rules is not None:
        add(class_faults(cfg, rules, names))
    add(net_faults(cfg, pads))
    bad += file_faults(cfg, cfg_dir, names.refs)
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
            old, said = _inputs.compare(args.snapshot, cfg, cfg_dir, rows)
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
