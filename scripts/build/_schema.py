#!/usr/bin/env python3
"""Every setting board.toml may hold: its table, type, default and meaning.

A misspelt table used to be a rule nobody applied: `[[keepout]]` for
`[[keepouts]]` poured copper under an antenna with every gate green, and
`rot = 270` where the key is `rotation` shipped a part at 0 degrees. So
board.toml is held to this list as it is read (_lib.load_config), and a name
that is not here stops the build with the nearest one that is.

    problems = _schema.check(cfg)          # [] when everything is known
    _schema.settings(cfg, "route")         # the table, defaults filled in
    python3 scripts/build/_schema.py       # prints docs/settings.md

THE ONE PLACE FOR DEFAULTS. A default written into two passes is two
defaults: clearance was 0.15 mm for the router and 0.2 for DRC, and a board
without `[build] layers` had two layers in one pass and four in the next. A
pass takes its table from `settings()`, or repeats the number here exactly
(test_schema.py compares every literal default in the code with this file).

SETTINGS OF YOUR OWN. A hook may keep its settings in board.toml too. Name
them, a whole table or one key, or the check cannot tell them from a slip:

    [hooks]
    reads = ["my_table", "build.corner_radius_mm"]

Pure Python, no KiCad: validate_gerbers.py imports it when it is there.
"""

from __future__ import annotations

import difflib
import sys
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Key:
    kind: str                       # see _TYPES
    default: object = None          # None: no default, the setting is off
    help: str = ""
    need: bool = False              # the table is refused without it
    choices: tuple = ()
    alias: str = ""                 # another spelling of this key
    # What the value stands for, which check_config.py holds it to:
    #   ref     a part            net   a net, by its whole name
    #   bom_ref a part, or a line of the fab's BOM that is no part of the board
    #   pad     `Ref.Pad`         nets  a net, or a pattern with * and ?
    #   pads    `Ref.Pad` or `Ref`, with * and ?
    #   own_pad a pad of the part this entry names in `ref`
    #   layer   a copper layer; area_layer: or a printed one; silk: printed
    #   track, gap, via, drill, ring   mm the fab has to make
    of: str = ""


@dataclass(frozen=True)
class Table:
    shape: str                      # "one" [t], "list" [[t]], "map" [t.NAME]
    help: str
    keys: dict[str, Key] = field(default_factory=dict)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _nums(v, n: int | None = None) -> bool:
    return isinstance(v, list) and all(_is_num(x) for x in v) and (n is None or len(v) == n)


def _strs(v) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def _pins(v) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) or (isinstance(x, int) and not isinstance(x, bool))
                                       for x in v)


# kind -> (what a person should write, does this value fit)
_TYPES = {
    "mm": ("a number of mm, 0 or more", lambda v: _is_num(v) and v >= 0),
    "num": ("a number", _is_num),
    "count": ("a whole number, 0 or more",
              lambda v: isinstance(v, int) and not isinstance(v, bool) and v >= 0),
    "bool": ("true or false", lambda v: isinstance(v, bool)),
    "text": ("text in quotes", lambda v: isinstance(v, str)),
    "pin": ('a pin or pad number, like "9"',
            lambda v: (isinstance(v, str) and v.strip() != "")
            or (isinstance(v, int) and not isinstance(v, bool))),
    "texts": ('a list in square brackets, like ["A", "B"]', _strs),
    "pins": ('a list in square brackets, like ["U1.9", "U2.4"]', _pins),
    "numbers": ('pad numbers in square brackets, like ["4", "5"]', _pins),
    "nums": ("a list of numbers", _nums),
    "xy": ("two numbers, [x, y]", lambda v: _nums(v, 2)),
    "box": ("four numbers, [x1, y1, x2, y2]", lambda v: _nums(v, 4)),
    "points": ("a list of points, [[x, y], [x, y]]",
               lambda v: isinstance(v, list) and all(_nums(p, 2) for p in v)),
    "command": ("a command, or a list of commands",
                lambda v: isinstance(v, str) or _strs(v)),
    "words": ("a table of text values", lambda v: isinstance(v, dict)
              and all(isinstance(x, (str, int, float)) for x in v.values())),
    "rungs": ("a list of numbers", _nums),
}


def _mm(default=None, help="", **kw) -> Key:
    return Key("mm", default, help, **kw)


def _xy(what: str) -> Key:
    return Key("num", None, what, need=True)


# A rectangle is four plain numbers in most tables. Board frame: origin at the
# bottom-left corner of the outline, X right, Y UP, mm.
_BOX = {"x1": _xy("Left, mm."), "y1": _xy("Bottom, mm."),
        "x2": _xy("Right, mm."), "y2": _xy("Top, mm.")}

_REASON = Key("text", None, "Why, in words a reviewer would accept.", need=True)

_PART = {
    "symbol": Key("text", None, "Schematic symbol, `Library:Name`. A bare name is one of "
                                "[[libs.symbols]]."),
    "footprint": Key("text", None, "Footprint, `Library:Name` or a bare name from vendor_dir."),
    "value": Key("text", None, "Value printed on the schematic. Default: the BOM's, else the ref."),
    "dnp": Key("bool", False, "Not fitted: on the board, left out of the assembly files."),
    "properties": Key("words", None, "Extra schematic fields, name = text."),
}

_LEDGER = {
    "kind": Key("text", None, "The violation type, as the report names it.", need=True),
    "refs": Key("texts", None, "The exact set of parts the violation names. [] for a via, a "
                               "track or board text, and then nets or items say which one.",
                of="ref"),
    "nets": Key("texts", None, "Nets that must all appear in the violation."),
    "items": Key("texts", None, "Texts that must each appear in the violation."),
    "count": Key("count", 1, "How many of them this entry covers in one run. Fewer also fails."),
    "reason": _REASON,
}

TABLES: dict[str, Table] = {
    # ---- the board -----------------------------------------------------------
    "board": Table("one", "What the board is called.", {
        "name": Key("text", None, "Name in titles and the default file prefix."),
    }),
    "frame": Table("one", "The outline the finished board must have.", {
        "outline_bbox": Key("box", None, "Outline box in the board frame."),
        "tolerance_mm": _mm(0.5, "How far the measured outline may be off."),
        "cutouts": Key("count", 0, "How many cut-outs the board has inside its outline. A shape that "
                                   "strayed onto Edge.Cuts is milled out like one that was meant."),
        "v_cuts": Key("count", 0, "How many lines go straight across the board in the outline layer, to "
                                  "ask the fab for a V-cut there. KiCad's DRC calls such a line "
                                  "`invalid_outline`, which goes in [[drc.accept]]."),
    }),
    "build": Table("one", "The blank board `make build` starts from.", {
        "width_mm": _mm(None, "Board width.", need=True),
        "height_mm": _mm(None, "Board height.", need=True),
        "layers": Key("count", None, "Copper layers: 2, 4 or 6. Needed by `make build` unless "
                                     "[layers] copper lists them.", choices=(2, 4, 6)),
        "title": Key("text", None, "Title block. Default: [board] name."),
        "revision": Key("text", "1.0", "Title block revision."),
        "company": Key("text", None, "Title block company."),
        "spacing_mm": _mm(15.0, "Distance between the parts before placement."),
        "columns": Key("count", None, "Columns the parts start in before placement. Default: as "
                                      "many as fit."),
        "margin_mm": _mm(3.0, "Room between the starting block of parts and the edge."),
        "mask_margin_mm": Key("num", 0.0, "How far an opening in the solder mask goes past its pad, on each "
                                          "side. Less than 0: the mask lies on the pad's rim. A pad or "
                                          "footprint that has a margin of its own keeps it."),
        "paste_margin_mm": Key("num", 0.0, "The same for the stencil. -0.05 takes 0.05 mm off each side."),
        "paste_margin_ratio": Key("num", 0.0, "The same as a part of the pad's size, on top of "
                                              "paste_margin_mm. -0.05 takes 5 % of the width off each side."),
    }),
    "project": Table("one", "Where the project's own footprint library is.", {
        "footprint_lib": Key("text", None, "The .pretty folder make_libs writes. Leave it out: it "
                                           "is [libs] out_dir/name.pretty, and a different one is "
                                           "refused."),
    }),
    # ---- parts ---------------------------------------------------------------
    "libs": Table("one", "The project library: every symbol and footprint the board uses is "
                         "copied into it.", {
        "name": Key("text", None, "Library name.", need=True),
        "out_dir": Key("text", ".", "Where it is written, relative to board.toml."),
        "vendor_dir": Key("text", None, "Your own .kicad_mod files. Searched first. Not the "
                                        "library this pass writes."),
        "footprint_dirs": Key("texts", None, "Footprint libraries to search. Default: KiCad's."),
        "symbol_dirs": Key("texts", None, "Symbol libraries to search. Default: KiCad's."),
        "jlc_cache_dir": Key("text", None, "An easyeda2kicad cache, searched last."),
        "extra_footprints": Key("texts", None, "Footprints to copy that no part in the netlist asks "
                                               "for. The mounting hole's is copied by itself."),
    }),
    "libs.symbols": Table("list", "A symbol KiCad does not have, made from a pin table.", {
        "name": Key("text", None, "Symbol name.", need=True),
        "reference": Key("text", "U", "Reference prefix."),
        "value": Key("text", "", "Default value."),
        "footprint": Key("text", "", "Default footprint."),
        "description": Key("text", "", "What the part is."),
        "datasheet": Key("text", "", "The document the pins came from."),
        "keywords": Key("text", "", "Search words."),
    }),
    "libs.symbols.pins": Table("list", "One pin of that symbol.", {
        "number": Key("pin", None, "Pad number in the footprint.", need=True),
        "name": Key("text", "", "Pin name from the datasheet."),
        "type": Key("text", "passive", "Electrical type.", choices=(
            "input", "output", "bidirectional", "tri_state", "passive", "free", "unspecified",
            "power_in", "power_out", "open_collector", "open_emitter", "unconnected",
            "no_connect")),
        "pin_type": Key("text", None, "Same as type.", alias="type"),
        "style": Key("text", "line", "How the pin is drawn.", choices=(
            "line", "inverted", "clock", "inverted_clock", "input_low", "clock_low",
            "output_low", "edge_clock_high", "non_logic")),
        "side": Key("text", None, "Side of the box. Default: first half left, second half right.",
                    choices=("left", "right", "top", "bottom")),
        "hidden": Key("bool", False, "Hide the pin on the schematic."),
    }),
    "libs.eagle": Table("list", "A footprint converted from an Eagle library.", {
        "lbr": Key("text", None, "The .lbr file, relative to vendor_dir.", need=True),
        "package": Key("text", None, "Package name inside it.", need=True),
        "name": Key("text", None, "Name of the footprint that is written.", need=True),
        "description": Key("text", "", "What it is and where it came from."),
    }),
    "part_rules": Table("list", "Symbol and footprint for every part with one ref prefix.", {
        "prefix": Key("text", None, "The letters before the number: R, C, LED.", need=True),
        **_PART,
    }),
    "parts": Table("map", "The same for one part, [parts.D1]. Wins over [[part_rules]].", _PART),
    "pin_alias": Table("list", "A netlist pin that has another number in the library.", {
        "ref": Key("text", None, "Part.", need=True),
        "pin": Key("pin", None, "Pin as netlist.csv writes it.", need=True),
        "lib_pin": Key("pin", None, "Pin number in the symbol and footprint."),
        "skip": Key("bool", False, "This row is a second name for a pad that already has its row, "
                                   "on the same net."),
    }),
    "netlist": Table("one", "Exceptions to the checks on netlist.csv."),
    "netlist.accept": Table("list", "A net with a single pin that is meant to have one. Or, with `beside`, two "
                                    "nets that are meant to be apart, though their names are one in two "
                                    "spellings (`GND` and `G_ND`) or a letter off each other.", {
        "net": Key("text", None, "Net name.", need=True, of="net"),
        "beside": Key("text", None, "The net that it looks like and is not. Without this the entry says that "
                                    "`net` ends at one pin.", of="net"),
        "reason": _REASON,
    }),
    "schematic": Table("one", "The generated schematic.", {
        "title": Key("text", None, "Title. Default: [board] name."),
        "revision": Key("text", "A", "Revision."),
        "date": Key("text", "", "Date in the title block."),
        "company": Key("text", "", "Company in the title block."),
        "comment1": Key("text", "", "Title block comment."),
        "comment2": Key("text", "Generated from netlist.csv - do not hand-edit",
                        "Title block comment."),
        "notes": Key("texts", None, "Lines of text written on the sheet."),
        "bom": Key("text", None, "BOM file that values and fields are read from."),
        "bom_designator_column": Key("text", "Designator", "Its column of parts."),
        "bom_value_column": Key("text", "Comment", "Its column of values."),
        "bom_property_columns": Key("words", None, "Schematic field = BOM column."),
        "featured_refs": Key("texts", None, "Big parts that get a row of their own.", of="ref"),
        "pwr_flag_nets": Key("texts", None, "Rails that arrive from outside (a connector, a "
                                            "battery): marked as driven, so ERC is quiet.",
                             of="net"),
        "uuid_seed": Key("text", None, "Seed for the file's ids. Default: [board] name."),
    }),
    # ---- copper --------------------------------------------------------------
    "layers": Table("one", "What each copper layer is for. `In1_Cu` and `In1.Cu` are the same.", {
        "planes": Key("texts", None, "Solid plane layers: the router stays off them, and any track "
                                     "there fails the check."),
        "copper": Key("texts", None, "All copper layers, top to bottom. Default: from [build] "
                                     "layers."),
        "front": Key("text", "F_Cu", "Top copper."),
        "back": Key("text", "B_Cu", "Bottom copper."),
    }),
    "nets": Table("one", "Groups of nets."),
    "nets.power": Table("one", "The power nets: their own net class, and a width they are held to "
                               "on the gerbers.", {
        "patterns": Key("texts", None, "Net names, or patterns with * and ?. Upper and lower case "
                                       "count as the same. One that matches no net fails.",
                        of="nets"),
        "class": Key("text", "Power", "Name of the net class."),
        "class_width_mm": _mm(None, "Track width of the class.", of="track"),
        "min_width_mm": _mm(None, "Narrowest track the gerbers may hold on these nets. A link the "
                                  "router left open is laid down to this where the class width does "
                                  "not fit.", of="track"),
        "plane_fed": Key("texts", None, "Power nets fed by a plane: a short pad-to-via stub may be "
                                        "narrower.", of="nets"),
        "stub_max_mm": _mm(3.0, "How long such a stub may be."),
    }),
    "nets.power.path": Table("list", "A way a large current takes. The copper along it is measured on "
                                     "the filled board: all layers and parallel ways together, at the "
                                     "narrowest place. A pour has no width of its own to check.", {
        "net": Key("text", None, "Net.", need=True, of="net"),
        "from": Key("texts", None, "Pads it comes from, `J1.1`. `J1` is all its pads on the net. Where the "
                                   "footprint has vias in a pad, it is the pad that is soldered, and they "
                                   "are part of the way.", need=True, of="pads"),
        "to": Key("texts", None, "Pads it goes to, which share it.", need=True, of="pads"),
        "min_width_mm": _mm(None, "How much copper there must be; less than 95 % of it fails. A via "
                                  "counts as wide as its barrel is round, and vias close together no "
                                  "wider than the copper round them all.", need=True),
    }),
    "nets.power.accept": Table("list", "Thin copper on a power net that is thin for a reason.", {
        "net": Key("text", None, "Net.", need=True, of="nets"),
        "layer": Key("text", None, "Only on this layer.", of="layer"),
        "min_width_mm": _mm(None, "The width it may go down to.", need=True, of="track"),
        "reason": _REASON,
    }),
    "rules": Table("one", "Design rules written into the KiCad project, which DRC enforces. "
                          "Leave them out and the via and track minimums follow [route] and "
                          "[fanout]. The names without _mm work too.", {
        "min_clearance_mm": _mm(None, "Copper to copper."),
        "min_track_width_mm": _mm(None, "Narrowest track.", of="track"),
        "min_copper_edge_clearance_mm": _mm(None, "Copper to the board edge. Default: [route] "
                                                  "edge_clearance_mm when that is more than "
                                                  "KiCad's 0.5."),
        "min_hole_clearance_mm": _mm(None, "Copper to a hole of another net."),
        "min_hole_to_hole_mm": _mm(None, "Hole wall to hole wall."),
        "min_via_diameter_mm": _mm(None, "Smallest via.", of="via"),
        "min_through_hole_diameter_mm": _mm(None, "Smallest drill.", of="drill"),
        "min_via_annular_width_mm": _mm(None, "Narrowest copper ring round a via hole.",
                                        of="ring"),
        "min_via_drill_mm": _mm(None, "Same as min_through_hole_diameter_mm.",
                                alias="min_through_hole_diameter_mm"),
        **{k: _mm(None, f"Same as {k}_mm.", alias=f"{k}_mm") for k in (
            "min_clearance", "min_track_width", "min_copper_edge_clearance",
            "min_hole_clearance", "min_hole_to_hole", "min_via_diameter",
            "min_through_hole_diameter", "min_via_annular_width")},
    }),
    "zones": Table("one", "Copper pours."),
    "zones.pour": Table("list", "One pour: a whole layer, or a box or outline of it. One net's "
                                "copper on a layer is one polygon.", {
        "net": Key("text", None, "Net.", need=True, of="net"),
        "layer": Key("text", None, "Copper layer.", need=True),
        "clearance_mm": _mm(None, "Gap to other nets.", need=True, of="gap"),
        "min_thickness_mm": _mm(None, "Narrowest neck the fill keeps.", need=True, of="track"),
        "bbox": Key("box", None, "Only inside this box."),
        "polygon": Key("points", None, "Only inside this outline, 3 or more corners."),
        "priority": Key("count", None, "Which of two overlapping pours wins: the higher. Two that "
                                       "overlap need different ones."),
        "thermal_gap_mm": _mm(None, "Gap of a pad's thermal relief.", of="gap"),
        "thermal_bridge_mm": _mm(None, "Width of its spokes.", of="track"),
        "keep_tracks_out": Key("bool", False, "Keep the router's tracks out of the outline, so they "
                                              "cannot cut the pour. For a bbox or polygon pour."),
    }),
    "fanout": Table("one", "Short tracks and vias laid out of fine-pitch parts before routing.", {
        "clearance_mm": _mm(None, "Gap the escapes keep. Default: [route] clearance_mm, and "
                                  "never less."),
        "max_ring_steps": Key("count", 3, "Via steps outward before a pin is given up."),
        "eps_mm": _mm(0.001, "Rounding allowance."),
        "auto_pitch_below_mm": _mm(None, "Also escape every part whose pitch is below this."),
        "auto_min_pads": Key("count", 8, "...and that has at least this many pads."),
        "default_track_width_mm": _mm(0.2, "Track of a part found that way.", of="track"),
        "default_via_size_mm": _mm(0.6, "Its via.", of="via"),
        "default_via_drill_mm": _mm(0.3, "Its drill.", of="drill"),
        "min_via_size_mm": _mm(0.45, "Smallest via it may shrink to.", of="via"),
        "min_via_drill_mm": _mm(0.2, "Smallest drill it may shrink to.", of="drill"),
        "min_annular_ring_mm": _mm(0.1, "Copper ring it keeps round the hole.", of="ring"),
    }),
    "fanout.target": Table("list", "One part to escape, and how.", {
        "ref": Key("text", None, "Part.", need=True, of="ref"),
        "track_width_mm": _mm(None, "Escape track.", need=True, of="track"),
        "via_size_mm": _mm(None, "Via.", need=True, of="via"),
        "via_drill_mm": _mm(None, "Drill.", need=True, of="drill"),
        "two_rings": Key("bool", False, "Stagger the vias in two rings."),
        "skip_pads": Key("numbers", None, "Pads to leave alone.", of="own_pad"),
    }),
    "fanout.thermal_vias": Table("list", "Vias in a pad, for heat or current.", {
        "ref": Key("text", None, "Part.", need=True, of="ref"),
        "pad": Key("pin", None, "Pad number.", need=True, of="own_pad"),
        "net": Key("text", None, "Net the pad is on.", need=True, of="net"),
        "count": Key("count", 1, "How many."),
        "pitch_mm": _mm(0.0, "Distance between them."),
        "grid": Key("nums", None, "Columns and rows, [4, 1]. Default: as square as count allows."),
        "offset_mm": Key("xy", None, "Shift from the pad centre, in the footprint's own axes."),
        "via_size_mm": _mm(0.6, "Via.", of="via"),
        "via_drill_mm": _mm(0.3, "Drill.", of="drill"),
    }),
    "direct": Table("one", "Parts marked Direct in netlist.csv, placed with a pad on the pin "
                           "they serve.", {
        "overlap_mm": _mm(0.1, "How far the pad reaches into the pin's pad."),
        "clearance_mm": _mm(None, "Gap to other nets. Default: [route] clearance_mm."),
    }),
    # ---- the router ----------------------------------------------------------
    "route": Table("one", "The routing rules, one set for the router, the finishing passes and "
                          "the checks.", {
        "clearance_mm": _mm(0.15, "Copper to copper: THE rule."),
        "router_margin_mm": _mm(0.01, "Added for the router, so rounding cannot break the rule."),
        "edge_clearance_mm": _mm(0.0, "Copper to the board edge and cut-outs. The retries widen it. "
                                      "0 leaves the router without an edge rule."),
        "track_width_mm": _mm(0.25, "Signal track.", of="track"),
        "power_track_width_mm": _mm(None, "Track the finishing passes lay on [nets.power] nets. "
                                          "Default: class_width_mm.", of="track"),
        "via_size_mm": _mm(0.6, "Via.", of="via"),
        "via_drill_mm": _mm(0.3, "Drill.", of="drill"),
        "small_via_size_mm": _mm(None, "Smaller via, only for tying a plane pad where the normal "
                                       "one does not fit.", of="via"),
        "small_via_drill_mm": _mm(None, "Its drill.", of="drill"),
        "max_via_drill_mm": _mm(0.55, "The package check takes a plated hole up to this for a via."),
        "forbid_via_in_pad": Key("bool", True, "No via inside a pad that gets solder."),
        "allow_via_in_pad": Key("pins", None, "Pads where one is fine: `U1.9`, or `TP*`.",
                                of="pads"),
        "no_via_pads": Key("pins", None, "Pads that must never hold one, whatever else allows it.",
                           of="pads"),
        "passes": Key("count", 100, "Freerouting's pass limit. 5 to 10 on a large board."),
        "timeout_s": Key("num", 300, "Hard time limit on one router run, seconds."),
        "critical_none": Key("text", None, "Says, in words, why no net on this board is critical."),
        "fixed_nets": Key("texts", None, "Nets a hook has laid: no later pass touches them.",
                          of="net"),
        "net_priority": Key("texts", None, "Nets the finishing pass links first, in this order.",
                            of="net"),
        "debug_nets": Key("texts", None, "Nets whose link search is written to the log.", of="net"),
        "astar_clearance_mm": _mm(None, "Gap new links keep in post_route_fix. Default: "
                                        "clearance_mm + 0.03, and never below clearance_mm."),
        "astar_max_pops": Key("count", 200000, "Search effort per link, one layer."),
        "astar_multilayer_max_pops": Key("count", 1200000, "Search effort per link, all layers."),
        "net_budget_s": Key("num", 180.0, "Seconds per net in post_route_fix."),
        "grid_mm": _mm(0.25, "Search grid of post_route_fix."),
        "edge_margin_mm": _mm(0.7, "Distance new links in post_route_fix keep from the edge."),
        "sliver_mm": _mm(0.02, "Gaps this small between a track end and its pad are closed."),
        "micro_bridge_max_mm": _mm(1.6, "Longest straight bridge laid without a search."),
        "pour_link_width_mm": _mm(0.4, "Track that joins two pieces of one pour.", of="track"),
        "pour_stub_width_mm": _mm(0.25, "Track from a plane pad to its via.", of="track"),
        "bond_probe_ring_mm": _mm(0.45, "Ring that must be filled for a via to count as bonded."),
    }),
    "route.completion": Table("one", "finish_routes: links the router left open.", {
        "clearance_mm": _mm(None, "Gap its tracks keep. Default: clearance_mm + 0.01, and never "
                                  "below [route] clearance_mm."),
        "grid_mm": _mm(0.25, "Search grid."),
        "edge_margin_mm": _mm(0.5, "Distance to the edge. [route] edge_clearance_mm if that is "
                                   "more."),
        "max_pops": Key("count", 30000, "Search effort per link."),
        "total_budget_s": Key("num", 360.0, "Seconds for the whole pass."),
        "rounds": Key("count", 6, "Rounds over the open links."),
        "skip_nets": Key("texts", None, "Nets it leaves open.", of="net"),
        "rip_up": Key("bool", True, "A stuck net may move router-laid tracks of others, undone if "
                                    "they cannot be put back."),
        "rip_max_victims": Key("count", 2, "Nets one link may move."),
        "rip_tries": Key("count", 4, "Different sets of nets tried per link."),
        "rip_cost": Key("count", 12, "Cost of crossing a track that would have to move, in cells."),
        "use_front": Key("bool", True, "Try the front layer last."),
        "escape_max_mm": _mm(6.0, "Longest straight stub out of a pin row."),
        "multi_layer": Key("bool", True, "Last search: all routable layers at once."),
        "via_cost": Key("count", 20, "What one via costs that search, in cells."),
        "via_door_max_mm": _mm(2.0, "How far from a shut-in pad its way-out via may stand."),
    }),
    "route.critical": Table("list", "Nets the router is not trusted with: laid first, locked, and "
                                    "measured. A limit you leave out is not checked.", {
        "name": Key("text", None, "Class name.", need=True),
        "nets": Key("texts", None, "Net names or patterns.", need=True, of="nets"),
        "reason": _REASON,
        "width_mm": _mm(None, "Laid at this width; nothing thinner passes.", of="track"),
        "layers": Key("texts", None, "The only layers its tracks may use.", of="layer"),
        "max_vias": Key("count", None, "Vias per net."),
        "max_length_mm": _mm(None, "Track per net, all of it added up."),
        "clearance_mm": _mm(None, "Gap to other nets' tracks and vias..."),
        "escape_mm": _mm(None, "...beyond this distance from its own pads."),
        "max_skew_mm": _mm(None, "Two nets: how much their lengths may differ."),
    }),
    "route.critical.over_plane": Table("one", "The plane it must run over.", {
        "net": Key("text", None, "Net of the plane.", need=True, of="net"),
        "layer": Key("text", None, "Its layer.", need=True, of="layer"),
        "max_gap_mm": _mm(0.0, "Longest stretch without it."),
    }),
    "route.critical_accept": Table("list", "A pin whose name sounds critical and is not.", {
        "net": Key("text", None, "Its net.", need=True, of="net"),
        "reason": _REASON,
    }),
    "route.escapes": Table("one", "Before the router: does every pin of a fine-pitch part have "
                                  "copper leaving it?", {
        "refs": Key("texts", None, "Parts to look at. Default: every part that was fanned out.",
                    of="ref"),
        "accept": Key("pins", None, "Pins left to the router on purpose, `U7.12`.", of="pad"),
        "require": Key("bool", False, "Stop the route on a bare pin."),
    }),
    "route.islands": Table("one", "Limits on the pieces a pour may be cut into. Without them the "
                                  "count is only reported.", {
        "max_plane_islands": Key("count", None, "Pieces of one net on a plane layer."),
        "max_islands": Key("count", None, "Pieces of one net on any layer."),
        "min_area_mm2": Key("num", 0.5, "Smaller pieces are slivers and not counted."),
        "fail_floating": Key("bool", False, "Fail on a piece with no pad and no via."),
    }),
    "route.pours": Table("list", "How post_route_fix ties one pour net to its plane.", {
        "net": Key("text", None, "Net.", need=True, of="net"),
        "plane_layer": Key("text", None, "The layer its pads are tied to. Default: its plane.",
                           of="layer"),
        "island_removal_layers": Key("texts", None, "Layers where loose islands are removed. "
                                                    "Default: all of its layers.", of="layer"),
    }),
    "route.retry": Table("one", "`make route` tries again when a route fails, each time with a "
                                "slightly wider edge. Needs [route] edge_clearance_mm.", {
        "attempts": Key("count", 4, "Tries in all. 1 switches it off."),
        "edge_step_mm": _mm(0.02, "Added to the edge clearance each time."),
        "edge_clearance_mm": Key("rungs", None, "The edge clearance of each try, by hand."),
        "learn": Key("bool", False, "Route the nets the last try left open first."),
        "learn_max": Key("count", 3, "How many of them."),
        "timeout_retries": Key("count", 2, "Tries after a time-out, each with a fifth of the "
                                           "passes."),
    }),
    "route.routability": Table("one", "Where is the placement too tight? 1.0 is a full cell.", {
        "cell_mm": _mm(2.5, "Cell size."),
        "warn_over": Key("num", 0.8, "Warn above this."),
        "hot_over": Key("num", 1.0, "Call it hot above this."),
        "fail_over": Key("num", 0.0, "Refuse to route above this. 0: never."),
    }),
    "route.via_retag": Table("one", "Vias of one size are given another after routing.", {
        "tolerance_mm": _mm(0.01, "How close a via must be to `from`."),
    }),
    "route.via_retag.from": Table("one", "The size to change.", {
        "size_mm": _mm(None, "Via.", need=True), "drill_mm": _mm(None, "Drill.", need=True)}),
    "route.via_retag.to": Table("one", "The size it gets.", {
        "size_mm": _mm(None, "Via.", need=True, of="via"),
        "drill_mm": _mm(None, "Drill.", need=True, of="drill")}),
    # ---- placement -----------------------------------------------------------
    "floorplan": Table("one", "Where parts go.", {
        "auto_file": Key("text", None, "File `make autoplace` writes. Every pass reads it too."),
        "anchors": Key("texts", None, "More parts the placement loop must not move.", of="ref"),
    }),
    "floorplan.place": Table("list", "One part placed by hand.", {
        "ref": Key("text", None, "Part.", need=True, of="ref"),
        "x": _xy("Right from the board's left edge, mm."),
        "y": _xy("Up from the board's bottom edge, mm."),
        "rotation": Key("num", 0.0, "Degrees, counter-clockwise."),
        "side": Key("text", "top", "Side of the board.", choices=("top", "bottom")),
        "locked": Key("bool", True, "The placement loop may not move it."),
        "auto": Key("bool", False, "Written by autoplace on its own entries."),
    }),
    "placement": Table("one", "How a placement is scored and packed.", {
        "courtyard_gap_mm": _mm(0.2, "Room between courtyards, for a track."),
        "edge_clearance_mm": _mm(0.3, "Courtyard to the board edge."),
        "crossing_mm": _mm(4.0, "What one crossing of two connections costs, in mm."),
        "bypass_weight": Key("num", 1.0, "Weight of the distance from a capacitor to its chip."),
    }),
    "placement.keepout": Table("list", "Where the placer may not put a free part. Not a copper "
                                       "rule: nothing is drawn on the board.", {
        "name": Key("text", None, "What it is for."),
        **_BOX,
        "side": Key("text", "both", "Which side.", choices=("front", "back", "both")),
    }),
    "mounting_holes": Table("one", "Holes for screws.", {
        "count": Key("count", None, "How many. The drill file must hold exactly these."),
        "diameter_mm": _mm(None, "Hole."),
        "positions": Key("points", None, "Where."),
        "tolerance_mm": _mm(0.05, "How far a hole may be off."),
        "head_diameter_mm": _mm(6.0, "Screw head, kept clear of connectors."),
        "footprint": Key("text", None, "Footprint. Default: MountingHole_<diameter>mm from "
                                       "vendor_dir, else KiCad's for that diameter."),
        "ref_prefix": Key("text", "H", "Refs become H1, H2..."),
    }),
    "fiducials": Table("one", "Marks the assembly machine's camera looks for.", {
        "count": Key("count", None, "How many on the top."),
        "positions": Key("points", None, "Where, on the top."),
        "bottom_positions": Key("points", None, "Where, on the back, as seen from the top."),
        "min_collinear_deviation_mm": _mm(1.0, "How far from one straight line they must be."),
        "copper_dia_mm": _mm(1.0, "Copper dot."),
        "mask_dia_mm": _mm(2.0, "Opening in the solder mask."),
        "clearance_mm": _mm(0.6, "Ring kept free of copper."),
        "ref_prefix": Key("text", "FID", "Refs become FID1, FID2..."),
        "exclude_from_pos": Key("bool", True, "Leave them out of the placement file."),
    }),
    # ---- areas and connectors ------------------------------------------------
    "keepouts": Table("list", "An area without copper: no pours, tracks, vias or pads unless "
                              "allowed.", {
        "name": Key("text", None, "What it is for.", need=True),
        **_BOX,
        "layers": Key("texts", None, "Copper layers it covers. Default: all.", of="area_layer"),
        "allow_pours": Key("bool", False, "Pours may enter."),
        "allow_tracks": Key("bool", False, "Tracks may enter."),
        "allow_vias": Key("bool", False, "Vias may enter."),
        "allow_pads": Key("bool", False, "Pads may stand in it."),
        "keepout_silk": Key("side", None, "Keep silkscreen out too: true, \"front\" or \"back\"."),
    }),
    "keepouts_from_pad_clearance": Table("one", "Draw a pad's own clearance as an area too, so "
                                                "the router sees it.", {
        "enabled": Key("bool", False, "On or off."),
        "layers": Key("texts", None, "Layers. Default: the routable ones.", of="layer"),
    }),
    "connectors": Table("list", "A connector a person plugs into, and the room its plug needs.", {
        "ref": Key("text", None, "Part.", need=True, of="ref"),
        "mating": Key("text", "edge", "`edge`: from outside. `internal`: across the board. "
                                      "`vertical`: from above or below.",
                      choices=("edge", "internal", "vertical")),
        "face": Key("text", "auto", "The board edge the plug comes from.",
                    choices=("auto", "left", "right", "top", "bottom")),
        "mating_depth_mm": _mm(8.0, "Clear length the plug needs."),
        "lateral_margin_mm": _mm(0.5, "Extra width each side."),
        "keep_clear_mm": _mm(0.0, "Extra room behind the face."),
        "edge_offset_mm": _mm(0.5, "Largest gap from its face to the edge."),
        "mating_side": Key("text", "top", "For `vertical`: the side the plug comes from.",
                           choices=("top", "bottom")),
        "access_margin_mm": _mm(1.0, "For `vertical`: clear ring round it."),
        "enclosure_cutout": Key("bool", False, "The enclosure has a hole for it."),
        "external": Key("bool", None, "Same as enclosure_cutout.", alias="enclosure_cutout"),
        "accept_blockers": Key("texts", None, "Parts in the way that you have decided to live "
                                              "with. One that is not in the way fails.", of="ref"),
    }),
    "connector_footprints": Table("map", "Which way a connector's opening points in its library "
                                         "footprint, [connector_footprints.\"NAME\"].", {
        "opening": Key("text", None, "Direction in the footprint file.", need=True,
                       choices=("+x", "-x", "+y", "-y")),
    }),
    "connector_policy": Table("one", "Which parts count as connectors.", {
        "prefixes": Key("texts", ("J", "P", "CN", "USB"), "Ref prefixes, before the number."),
    }),
    "connector_policy.not_user_mated": Table("list", "One that nobody plugs into.", {
        "ref": Key("text", None, "Part.", need=True, of="ref"),
        "reason": _REASON,
    }),
    "enclosure": Table("one", "The box round the board.", {
        "cutout_faces": Key("texts", None, "Sides that are open."),
        "cutout_refs": Key("texts", None, "Connectors with a hole of their own.", of="ref"),
    }),
    "enclosure.edge_clearance_mm": Table("one", "Room between the board edge and the wall.", {
        "left": Key("num", None, "Left."), "right": Key("num", None, "Right."),
        "top": Key("num", None, "Top."), "bottom": Key("num", None, "Bottom."),
    }),
    # ---- silkscreen ----------------------------------------------------------
    "silk": Table("one", "Printed text and lines.", {
        "edge_margin_mm": _mm(None, "Distance to the board edge. Default: [silkscreen] margin_mm, "
                                    "else 0.3."),
        "keepout_margin_mm": _mm(0.3, "Distance to a silk keepout."),
        "pad_mask_margin_mm": _mm(0.1, "Distance to a pad's mask opening."),
        "text_tiers": Key("points", None, "Text sizes to try for refs, [[height, thickness], ...]."),
        "gaps_mm": Key("nums", None, "Distances from the part to try."),
        "char_width_factor": Key("num", 0.95, "Width of a letter as a part of its height."),
        "min_line_width_mm": _mm(0.0, "Widen thinner silk lines to this."),
    }),
    "silk.text": Table("list", "Text on the board.", {
        "text": Key("text", None, "The text.", need=True),
        "x": _xy("Centre, mm."), "y": _xy("Centre, mm."),
        "size": _mm(1.0, "Height."),
        "thickness_mm": _mm(None, "Line. Default: from the size."),
        "bold": Key("bool", False, "Bold."),
        "layer": Key("text", "F.SilkS", "F.SilkS, or B.SilkS for the back.", of="silk"),
    }),
    "silk.line": Table("list", "A line on the board.", {
        **_BOX, "width": _mm(0.2, "Width."),
        "layer": Key("text", "F.SilkS", "F.SilkS or B.SilkS.", of="silk"),
    }),
    "silkscreen": Table("one", "What the package check allows the printing to do.", {
        "margin_mm": _mm(0.0, "How far inside the edge it must stay."),
    }),
    "silkscreen.accept": Table("list", "An area where it may cross the edge: a connector that "
                                       "hangs over.", {
        "name": Key("text", None, "What it is."),
        **_BOX,
        "layer": Key("text", None, "Only this layer."),
        "reason": _REASON,
    }),
    # ---- the checks ----------------------------------------------------------
    "drc": Table("one", "KiCad's design rule check.", {
        "runs": Key("count", 5, "How often it is sampled. It is not deterministic."),
        "gate_warnings": Key("bool", False, "Warnings fail too."),
        "parity": Key("bool", True, "Compare with the schematic. false: there is none."),
    }),
    "drc.accept": Table("list", "One violation that is meant.", _LEDGER),
    "erc": Table("one", "KiCad's schematic check.", {
        "gate_warnings": Key("bool", False, "Warnings fail too."),
    }),
    "erc.accept": Table("list", "One violation that is meant.", _LEDGER),
    "lands": Table("one", "Pads against the footprint library."),
    "lands.accept": Table("list", "A part whose pads differ on purpose.", {
        "ref": Key("text", None, "Part.", need=True, of="ref"), "reason": _REASON}),
    "seams": Table("one", "Copper that only touches."),
    "seams.accept": Table("list", "A net where that is fine.", {
        "net": Key("text", None, "Net.", need=True, of="net"), "reason": _REASON}),
    "copper": Table("one", "The plotted copper: each net one piece, no two of them joined."),
    "copper.accept": Table("list", "Nets that are joined on purpose, or a net that is in pieces.", {
        "nets": Key("texts", None, "The nets of the joined copper, all of them. One: the net that "
                                   "is in pieces.", need=True, of="net"),
        "pieces": Key("count", 2, "For one net: into how many pieces. In another number of them it "
                                  "fails."), "reason": _REASON}),
    "mask": Table("one", "Openings in the solder mask."),
    "mask.accept": Table("list", "A pad that the mask covers on purpose.", {
        "ref": Key("text", None, "Part.", need=True, of="ref"),
        "pad": Key("pin", None, "Pad number. Default: every pad of the part.", of="own_pad"),
        "reason": _REASON}),
    "paste": Table("one", "Openings in the stencil."),
    "paste.accept": Table("list", "A placed part that gets no paste on purpose: it is soldered by hand, or "
                                  "pressed in.", {
        "ref": Key("text", None, "Part.", need=True, of="ref"), "reason": _REASON}),
    "thermal_vias": Table("list", "An area of the gerbers that must hold plated holes.", {
        "name": Key("text", "zone", "What it is."),
        **_BOX,
        "min_count": Key("count", None, "How many holes, at least.", need=True),
        "count": Key("count", None, "Same as min_count.", alias="min_count"),
    }),
    "rf_budget": Table("list", "Longest track a net may have on the gerbers.", {
        "net": Key("text", None, "Net.", need=True, of="nets"),
        "max_length_mm": _mm(None, "All its track added up.", need=True),
    }),
    # ---- the fab -------------------------------------------------------------
    "fab": Table("one", "The order files.", {
        "name": Key("text", None, "File prefix. Default: [board] name."),
        "out_dir": Key("text", "fab", "Folder, relative to board.toml. `make check` looks there."),
        "layers": Key("text", None, "Layers to plot, separated by commas. Default: all copper, "
                                    "mask, silk, paste and the outline."),
        "zip": Key("bool", True, "Also write the zip."),
    }),
    "fab.jlc": Table("one", "Assembly by JLCPCB.", {
        "bom_csv": Key("text", None, "BOM: Comment, Designator, Footprint, LCSC Part #. Its presence "
                                     "is what asks for assembly files. The Comment is what the part is: "
                                     "its value (`4k7`, `100nF 50V`) or the maker's number."),
        "corrections_file": Key("text", None, "Measured rotations, written by `make assembly "
                                              "WRITE=1`."),
        "rot180": Key("texts", None, "Parts to turn half a turn.", of="ref"),
        "boards": Key("count", 5, "Boards you order. Fewer parts in stock than they need is a "
                                  "warning."),
        "stock_max_age_days": Key("num", 30, "How old a stock check may be."),
    }),
    "fab.jlc.correction": Table("list", "A turn and shift by hand, in the footprint's axes, Y up.", {
        "ref": Key("text", None, "Part.", need=True, of="ref"),
        "rotation": Key("num", None, "Degrees added. Takes the place of the measured turn, so write "
                                     "it out, 0 included.", need=True),
        "dx": Key("num", 0.0, "Shift, mm."), "dy": Key("num", 0.0, "Shift, mm."),
        "reason": Key("text", None, "Why."),
    }),
    "fab.jlc.proven": Table("list", "A placement a built board has proven. Beats every "
                                    "measurement, so it needs its number written out.", {
        "ref": Key("text", None, "Part.", need=True, of="ref"),
        "lcsc": Key("text", None, "The part number that was on that board. With another one in the BOM the "
                                  "entry is refused.", need=True),
        "rotation": Key("num", None, "Degrees added on the board that worked, 0 included.",
                        need=True),
        "dx": Key("num", 0.0, "Shift, mm."), "dy": Key("num", 0.0, "Shift, mm."),
        "pads": Key("text", None, "Which footprint was on that board: six characters for where its pads are, how "
                                  "they are numbered, on which side, and which pin is at which of them by the names in "
                                  "`netlist.csv` (of a connector only its two ends). `make assembly` says them, and "
                                  "refuses the entry without them or when the part on the board has others."),
        "reason": Key("text", None, "Which order or board proved it.", need=True),
    }),
    "fab.jlc.accept": Table("list", "One finding of the assembly check that is meant. What to write stands in "
                                    "brackets behind the finding.", {
        "kind": Key("text", None, "What it is about: `pinout` (a pin has no pad), `polarity` (which end is "
                                  "which), `numbering` (other pad numbers), `pin_name`, `package` (it does not "
                                  "go on), `lands` (pad size), `holes`, `value` or `stock`.", need=True,
                    choices=("pinout", "polarity", "numbering", "pin_name", "package", "lands", "holes", "value",
                             "stock")),
        "lcsc": Key("text", None, "The fab's part number. With another one in the BOM the entry is for nothing.",
                    need=True),
        "finding": Key("text", None, "The six characters behind the kind. They stand for what was found: with another "
                                     "pin, another name, another turn or another word in the BOM there are others, and "
                                     "it is looked at again. Every kind but `stock` needs them."),
        "ref": Key("text", None, "The finding about this part alone, and not about every one with that number.", of="ref"),
        "reason": _REASON,
    }),
    "fab.jlc.not_assembled": Table("list", "A part you fit yourself, or a line of the BOM that is no "
                                           "part of the board: a screw, a heat sink. The fab's BOM "
                                           "goes without it.", {
        "ref": Key("text", None, "Part, or the designator on that line.", need=True, of="bom_ref"),
        "reason": _REASON}),
    "fab.limits": Table("one", "What the fab can make. Below a `min` fails, below a `free` or `rec` "
                               "is a note. The defaults are JLCPCB's published table, the row for "
                               "this board's layer count and copper weight.", {
        "source": Key("text", None, "Where your numbers came from, and when."),
        "copper_oz": Key("num", 1.0, "Outer copper weight you order. 2 raises the track, gap and "
                                     "ring limits."),
        "track_min_mm": _mm(None, "Track. Default at 1 oz: 0.10 on two layers, 0.09 on more."),
        "space_min_mm": _mm(None, "Copper to copper. Default: the same as the track."),
        "copper_to_edge_min_mm": _mm(0.2, "Copper to a routed edge. A V-cut edge needs 0.4."),
        "via_hole_min_mm": _mm(0.15, "Via hole."),
        "via_dia_min_mm": _mm(0.25, "Via."),
        "via_hole_free_mm": _mm(0.2, "Smallest hole without extra cost."),
        "via_dia_free_mm": _mm(0.45, "Smallest via without extra cost."),
        "via_ring_min_mm": _mm(0.05, "Ring round a via hole."),
        "pth_ring_min_mm": _mm(None, "Ring round a component hole. Default at 1 oz: 0.18 on two "
                                     "layers, 0.15 on more."),
        "pth_ring_rec_mm": _mm(None, "Recommended ring. Default at 1 oz: 0.25 on two layers, 0.20 "
                                     "on more."),
        "npth_min_mm": _mm(0.5, "Hole without plating."),
        "plated_slot_min_mm": _mm(None, "Width of a plated slot. Default: 0.5 on two layers, 0.35 "
                                        "on more."),
        "hole_to_hole_min_mm": _mm(0.2, "Hole wall to hole wall."),
        "hole_to_copper_min_mm": _mm(0.2, "Hole wall to copper of another net."),
        "hole_to_edge_rec_mm": _mm(0.4, "Hole wall to the board edge. The table has no number; "
                                        "this one is the fab's support staff's."),
        "silk_line_min_mm": _mm(0.15, "Printed line."),
        "silk_text_min_mm": _mm(1.0, "Printed letters."),
        "mark_edge_rec_mm": _mm(3.85, "Fiducial to the board edge."),
        "mark_clear_rec_mm": _mm(3.0, "Fiducial to anything drawn."),
        "smt_to_pin_rec_mm": _mm(5.0, "Part on the solder side to a through pin."),
        "vcut_to_cap_rec_mm": _mm(5.0, "Ceramic capacitor to a V-cut edge."),
    }),
    "fab.limits.accept": Table("list", "One limit that is exceeded on purpose.", {
        "check": Key("text", None, "The check's name in the message.", need=True),
        "match": Key("text", None, "Text the message must contain.", need=True),
        "reason": _REASON,
    }),
    # ---- hooks ---------------------------------------------------------------
    "hooks": Table("one", "Your own scripts, run inside the standard steps. A .py path is relative "
                          "to board.toml.", {
        "pre_snapshot": Key("command", None, "At the end of `make build`."),
        "post_route": Key("command", None, "After the finishing passes of `make route`."),
        "reads": Key("texts", None, "Settings in this file that only your scripts read: a table, "
                                    "or one key as `table.key`."),
        "files": Key("texts", None, "More files that `pre_snapshot` is made of: a file, a folder (what lies in it, "
                                    "not in folders below) or a pattern such as `rf/*.csv`. The files that its "
                                    "commands name and the scripts beside those count anyway. When one changes, "
                                    "`make route`, `make export` and `make check` ask for a new build. Where the "
                                    "tool writes too (`build`, `review`, the fab folder), list each file by itself."),
    }),
}

_TYPES["side"] = ('true, false, "front" or "back"',
                  lambda v: isinstance(v, bool) or (isinstance(v, str) and v.strip().lower() in (
                      "front", "top", "f", "back", "bottom", "b")))

# Settings that are gone, and what to do instead.
GONE = {
    ("fab.jlc", "library_check"):
        "it switched the whole assembly check off without a reason. Accept the one finding you "
        "mean in [[fab.jlc.accept]]",
    ("fab.jlc", "rot_verified"):
        "a sentence cannot prove a rotation. `make assembly` measures it, and a built board is "
        "[[fab.jlc.proven]]",
    ("fiducials", "side"): "marks on the back go in bottom_positions",
}

# Free text for the reader, allowed anywhere.
NOTES = ("note", "source", "comment")

_CHILDREN: dict[str, dict[str, str]] = {}
for _p in TABLES:
    _head, _, _leaf = _p.rpartition(".")
    _CHILDREN.setdefault(_head, {})[_leaf] = _p


def _header(path: str, name: str = "") -> str:
    t = TABLES.get(path)
    if t is not None and t.shape == "list":
        return f"[[{path}]]"
    if t is not None and t.shape == "map" and name:
        return f"[{path}.{name}]"
    return f"[{path}]"


def _entry(path: str, i: int, e: dict) -> str:
    """How a person finds one entry of a list: its name, else its number."""
    for k in ("name", "ref", "net", "prefix", "text"):
        if k in TABLES[path].keys and isinstance(e.get(k), str) and e[k].strip():
            return f"[[{path}]] {e[k]}"
    return f"[[{path}]] number {i}"


def nearest(name: str, known) -> str | None:
    """The known name this was meant to be: a slip of a letter, or cut short."""
    low = name.lower()
    hit = difflib.get_close_matches(low, [k.lower() for k in known], 1, 0.7)
    if not hit and len(low) >= 3:
        hit = [k.lower() for k in known if k.lower().startswith(low)][:1]
    return next((k for k in known if k.lower() == hit[0]), None) if hit else None


# Text for a person, or to look for in a message. Every other text is a name, a
# file or a word some pass compares, and none of those ends in a space.
PROSE = {*NOTES, "reason", "title", "revision", "company", "comment1", "comment2", "date", "notes",
         "description", "datasheet", "keywords", "value", "text", "items", "match", "critical_none"}


def _spaced(key: str, v) -> str | None:
    """A name with a space at one of its ends. Half the passes cut it off and
    half did not: the check of the names passed, and `"U1 "` got no vias."""
    if key in PROSE:
        return None
    return next((x for x in (v if isinstance(v, list) else [v])
                 if isinstance(x, str) and x != x.strip()), None)


def _elsewhere(key: str, here: str) -> list[str]:
    return [p for p, t in TABLES.items() if p != here and key in t.keys]


def _unknown(path: str, key: str, known: list[str], where: str) -> str:
    if (path, key) in GONE:
        return f"{where}: {key} is no longer a setting: {GONE[(path, key)]}"
    near = nearest(key, known)
    other = _elsewhere(key, path)
    msg = f"{where}: there is no setting called {key!r}. "
    if near:
        return msg + f"Did you mean {near!r}?"
    if key in _CHILDREN.get("", {}):
        return msg + f"It is a table of its own, {_header(key)}"
    if 1 <= len(other) <= 3:
        return msg + "It belongs in " + " or ".join(_header(p) for p in other)
    if known:
        msg += "It takes " + ", ".join(sorted(known)) + ". "
    return msg + (f"If one of your own scripts reads it, say so: "
                  f"[hooks] reads = [\"{path}.{key}\"]")


def _check_table(path: str, val, where: str, out: list[str], mine: set[str]) -> None:
    """One table (a dict) against TABLES[path]."""
    t = TABLES[path]
    kids = _CHILDREN.get(path, {})
    known = [k for k in t.keys] + list(kids)
    for key, v in val.items():
        if key in kids:
            _check_value(kids[key], v, out, mine)
            continue
        spec = t.keys.get(key)
        if spec is None:
            if key not in NOTES and f"{path}.{key}" not in mine:
                out.append(_unknown(path, key, known, where))
            continue
        want, fits = _TYPES[spec.kind]
        if not fits(v):
            out.append(f"{where}: {key} = {_show(v)} should be {want}")
        elif spec.need and v == [] or isinstance(v, str) and spec.need and not v.strip():
            out.append(f"{where}: {key} is empty. {spec.help}")
        elif spec.kind != "command" and _spaced(key, v) is not None:
            out.append(f"{where}: {key} = {_show(_spaced(key, v))} has a space at one end, so it is "
                       f"no name that anything here has")
        elif spec.choices and v not in spec.choices:
            out.append(f"{where}: {key} = {_show(v)} should be one of "
                       + ", ".join(_show(c) for c in spec.choices))
    for key, spec in t.keys.items():
        if spec.alias and key in val and spec.alias in val:
            out.append(f"{where}: {key} and {spec.alias} are the same setting; keep one")
        if spec.need and key not in val and not any(
                k in val for k, s in t.keys.items() if s.alias == key):
            out.append(f"{where}: {key} is missing. {spec.help}")


def _show(v) -> str:
    if isinstance(v, str):
        return f'"{v}"'
    if isinstance(v, bool):
        return str(v).lower()
    s = str(v)
    return s if len(s) <= 60 else s[:57] + "..."


def _check_value(path: str, v, out: list[str], mine: set[str]) -> None:
    t = TABLES[path]
    if t.shape == "one":
        if not isinstance(v, dict):
            out.append(f"{path} should be a table, [{path}]"
                       + (", not a list: use single brackets" if isinstance(v, list) else ""))
            return
        _check_table(path, v, f"[{path}]", out, mine)
    elif t.shape == "list":
        if not isinstance(v, list) or not all(isinstance(e, dict) for e in v):
            out.append(f"{path} should be a list of tables: use double brackets, [[{path}]]")
            return
        for i, e in enumerate(v, 1):
            _check_table(path, e, _entry(path, i, e), out, mine)
    else:
        if not isinstance(v, dict):
            out.append(f"{path} should be a table per name, [{path}.NAME]")
            return
        for name, e in v.items():
            if not isinstance(e, dict):
                out.append(f"[{path}] {name}: settings go in a table of their own, "
                           f"[{path}.{name}]")
                continue
            _check_table(path, e, f"[{path}.{name}]", out, mine)


def hook_settings(cfg: dict) -> set[str]:
    """Tables, and `table.key` settings, this board keeps for its own hooks."""
    h = cfg.get("hooks")
    names = h.get("reads") if isinstance(h, dict) else None
    return {str(n) for n in names} if isinstance(names, list) else set()


def _has(path: str) -> bool:
    """Is there such a table, or such a setting in one?"""
    head, _, key = path.rpartition(".")
    return path in TABLES or (head in TABLES and key in TABLES[head].keys)


def check(cfg: dict) -> list[str]:
    """Everything in board.toml that no pass would read, or would misread."""
    out: list[str] = []
    top = _CHILDREN[""]
    mine = hook_settings(cfg)
    for name in sorted(n for n in mine if _has(n)):
        out.append(f"[hooks] reads: {name} is one of the tool's own settings")
    for name, v in cfg.items():
        if name in mine:
            continue
        if name in top:
            _check_value(top[name], v, out, mine)
            continue
        # A leaf written at the top, or a table under the wrong parent.
        near = nearest(name, top)
        homes = [p for p in TABLES if p.rpartition(".")[2] == name]
        if not isinstance(v, (dict, list)):
            other = _elsewhere(name, "")
            hint = (" It belongs in " + " or ".join(_header(p) for p in other[:3]) + "."
                    if other else "")
            out.append(f"{name} stands above the first table.{hint}")
        elif near:
            out.append(f"[{name}]: there is no such table. Did you mean {_header(top[near])}?")
        elif homes:
            out.append(f"[{name}]: there is no such table. Did you mean "
                       + " or ".join(_header(p) for p in homes[:3]) + "?")
        else:
            out.append(f"[{name}]: there is no such table. If one of your own scripts reads it, "
                       f"say so: [hooks] reads = [\"{name}\"]")
    return out


def entries(cfg: dict):
    """(path, how a person finds it, the table) for every table in the file,
    the ones inside a list entry included. After check(): the shapes are right."""
    def walk(path: str, v, inside: str):
        shape = TABLES[path].shape
        if shape == "list":
            found = [(_entry(path, i, e), e) for i, e in enumerate(v, 1)]
        elif shape == "map":
            found = [(f"[{path}.{name}]", e) for name, e in v.items()]
        else:
            found = [(f"{inside} {path.rpartition('.')[2]}" if inside else f"[{path}]", v)]
        for where, e in found:
            yield path, where, e
            for leaf, child in _CHILDREN.get(path, {}).items():
                if leaf in e:
                    yield from walk(child, e[leaf], "" if shape == "one" else where)

    for name, v in cfg.items():
        if name in _CHILDREN[""]:
            yield from walk(name, v, "")


def named(cfg: dict):
    """(how a person finds it, key, what it names, the value, its table) for
    every value that names something: see Key.of. A list gives one each."""
    for path, where, e in entries(cfg):
        for key, v in e.items():
            spec = TABLES[path].keys.get(key)
            if spec is not None and spec.of:
                for one in v if isinstance(v, list) else [v]:
                    yield where, key, spec.of, one, e


def defaults(path: str) -> dict:
    """The table's settings that have a default."""
    return {k: s.default for k, s in TABLES[path].keys.items()
            if s.default is not None and not s.alias}


def settings(cfg: dict, path: str) -> dict:
    """The table `path` as board.toml has it, with every default filled in.

    Another spelling of a key arrives under its proper name. A key with no
    default and no value is absent: `.get()` it.
    """
    return entry(path, table(cfg, path))


def table(cfg: dict, path: str) -> dict:
    """The table at a dotted path, {} when board.toml does not have it."""
    node: object = cfg
    for part in path.split("."):
        node = node.get(part) if isinstance(node, dict) else None
        if node is None:
            return {}
    return node if isinstance(node, dict) else {}


def entry(path: str, e: dict) -> dict:
    """One table or list entry with its defaults filled in and aliases resolved."""
    keys = TABLES[path].keys
    out = defaults(path)
    for k, v in e.items():
        spec = keys.get(k)
        out[spec.alias if spec is not None and spec.alias else k] = v
    return out


# --------------------------------------------------------------------------
# strict reading, for the tests: a pass that asks for a setting this file
# does not have is reading something no board can set without being refused.
# --------------------------------------------------------------------------


class Strict(dict):
    """A table that raises when it is asked for a setting that does not exist."""

    def __init__(self, data: dict, path: str, own: set[str] = frozenset()):
        super().__init__()
        self._path, self._own = path, own
        for k, v in data.items():
            super().__setitem__(k, _strict(v, f"{path}.{k}" if path else k, own))

    def _known(self, key) -> None:
        t = TABLES.get(self._path)
        if (not self._path and (key in _CHILDREN[""] or key in self._own)) or (
                f"{self._path}.{key}" in self._own) or (
                t is not None and (key in t.keys or key in _CHILDREN.get(self._path, {})
                                   or key in NOTES)):
            return
        raise KeyError(f"_schema.py has no [{self._path}] {key}: add it there, or no board "
                       f"can set it")

    def get(self, key, default=None):
        self._known(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self._known(key)
        return super().__getitem__(key)

    def __contains__(self, key):
        self._known(key)
        return super().__contains__(key)


def _strict(v, path: str, own: set[str]):
    t = TABLES.get(path)
    if t is None:
        return v
    if t.shape == "one" and isinstance(v, dict):
        return Strict(v, path, own)
    if t.shape == "list" and isinstance(v, list):
        return [Strict(e, path, own) if isinstance(e, dict) else e for e in v]
    if t.shape == "map" and isinstance(v, dict):
        return {k: Strict(e, path, own) if isinstance(e, dict) else e for k, e in v.items()}
    return v


def strict(cfg: dict) -> Strict:
    return Strict(cfg, "", hook_settings(cfg))


# --------------------------------------------------------------------------
# the reference
# --------------------------------------------------------------------------

HEAD = """# Settings

Every setting `board.toml` can hold. This file is written by
`python3 scripts/build/_schema.py > docs/settings.md`; edit the list in
`scripts/build/_schema.py`, not here.

- A name that is not on this page stops the build, with the nearest name that is.
- Coordinates are in the board frame: origin at the bottom-left corner of the
  outline, X right, Y up, millimetres.
- `[table]` appears once. `[[table]]` is written again for every entry.
- `note`, `source` and `comment` may be added to any table; nothing reads them.
- Layer names may be written `In1_Cu` or `In1.Cu`.
- Your own scripts may keep settings here too: name them in `[hooks] reads`.
"""


def _default_text(s: Key) -> str:
    if s.need:
        return "**required**"
    if s.default is None or s.default == "":
        return ""
    if isinstance(s.default, tuple):
        return ", ".join(f"`{x}`" for x in s.default)
    return f"`{_show(s.default)}`" if isinstance(s.default, (str, bool)) else f"{s.default:g}"


def markdown() -> str:
    out = [HEAD]
    for path, t in TABLES.items():
        if not t.keys:
            continue
        head = {"one": f"[{path}]", "list": f"[[{path}]]", "map": f"[{path}.NAME]"}[t.shape]
        out.append(f"\n## `{head}`\n\n{t.help}\n")
        out.append("| Setting | Default | What it does |\n|---|---|---|")
        for k, s in t.keys.items():
            if s.alias and path == "rules":
                continue            # said once in the table's own text
            text = s.help
            if s.choices and path != "libs.symbols.pins":
                text += " One of " + ", ".join(f"`{c}`" for c in s.choices) + "."
            out.append(f"| `{k}` | {_default_text(s)} | {text} |")
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    sys.stdout.write(markdown())
