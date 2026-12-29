# Settings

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


## `[board]`

What the board is called.

| Setting | Default | What it does |
|---|---|---|
| `name` |  | Name in titles and the default file prefix. |

## `[frame]`

The outline the finished board must have.

| Setting | Default | What it does |
|---|---|---|
| `outline_bbox` |  | Outline box in the board frame. |
| `tolerance_mm` | 0.5 | How far the measured outline may be off. |
| `cutouts` | 0 | How many cut-outs the board has inside its outline. A shape that strayed onto Edge.Cuts is milled out like one that was meant. |
| `v_cuts` | 0 | How many lines go straight across the board in the outline layer, to ask the fab for a V-cut there. KiCad's DRC calls such a line `invalid_outline`, which goes in [[drc.accept]]. |

## `[build]`

The blank board `make build` starts from.

| Setting | Default | What it does |
|---|---|---|
| `width_mm` | **required** | Board width. |
| `height_mm` | **required** | Board height. |
| `layers` |  | Copper layers: 2, 4 or 6. Needed by `make build` unless [layers] copper lists them. One of `2`, `4`, `6`. |
| `title` |  | Title block. Default: [board] name. |
| `revision` | `"1.0"` | Title block revision. |
| `company` |  | Title block company. |
| `spacing_mm` | 15 | Distance between the parts before placement. |
| `columns` |  | Columns the parts start in before placement. Default: as many as fit. |
| `margin_mm` | 3 | Room between the starting block of parts and the edge. |
| `mask_margin_mm` | 0 | How far an opening in the solder mask goes past its pad, on each side. Less than 0: the mask lies on the pad's rim. A pad or footprint that has a margin of its own keeps it. |
| `paste_margin_mm` | 0 | The same for the stencil. -0.05 takes 0.05 mm off each side. |
| `paste_margin_ratio` | 0 | The same as a part of the pad's size, on top of paste_margin_mm. -0.05 takes 5 % of the width off each side. |

## `[project]`

Where the project's own footprint library is.

| Setting | Default | What it does |
|---|---|---|
| `footprint_lib` |  | The .pretty folder make_libs writes. Leave it out: it is [libs] out_dir/name.pretty, and a different one is refused. |

## `[libs]`

The project library: every symbol and footprint the board uses is copied into it.

| Setting | Default | What it does |
|---|---|---|
| `name` | **required** | Library name. |
| `out_dir` | `"."` | Where it is written, relative to board.toml. |
| `vendor_dir` |  | Your own .kicad_mod files. Searched first. Not the library this pass writes. |
| `footprint_dirs` |  | Footprint libraries to search. Default: KiCad's. |
| `symbol_dirs` |  | Symbol libraries to search. Default: KiCad's. |
| `jlc_cache_dir` |  | An easyeda2kicad cache, searched last. |
| `extra_footprints` |  | Footprints to copy that no part in the netlist asks for. The mounting hole's is copied by itself. |

## `[[libs.symbols]]`

A symbol KiCad does not have, made from a pin table.

| Setting | Default | What it does |
|---|---|---|
| `name` | **required** | Symbol name. |
| `reference` | `"U"` | Reference prefix. |
| `value` |  | Default value. |
| `footprint` |  | Default footprint. |
| `description` |  | What the part is. |
| `datasheet` |  | The document the pins came from. |
| `keywords` |  | Search words. |

## `[[libs.symbols.pins]]`

One pin of that symbol.

| Setting | Default | What it does |
|---|---|---|
| `number` | **required** | Pad number in the footprint. |
| `name` |  | Pin name from the datasheet. |
| `type` | `"passive"` | Electrical type. |
| `pin_type` |  | Same as type. |
| `style` | `"line"` | How the pin is drawn. |
| `side` |  | Side of the box. Default: first half left, second half right. |
| `hidden` | `false` | Hide the pin on the schematic. |

## `[[libs.eagle]]`

A footprint converted from an Eagle library.

| Setting | Default | What it does |
|---|---|---|
| `lbr` | **required** | The .lbr file, relative to vendor_dir. |
| `package` | **required** | Package name inside it. |
| `name` | **required** | Name of the footprint that is written. |
| `description` |  | What it is and where it came from. |

## `[[part_rules]]`

Symbol and footprint for every part with one ref prefix.

| Setting | Default | What it does |
|---|---|---|
| `prefix` | **required** | The letters before the number: R, C, LED. |
| `symbol` |  | Schematic symbol, `Library:Name`. A bare name is one of [[libs.symbols]]. |
| `footprint` |  | Footprint, `Library:Name` or a bare name from vendor_dir. |
| `value` |  | Value printed on the schematic. Default: the BOM's, else the ref. |
| `dnp` | `false` | Not fitted: on the board, left out of the assembly files. |
| `properties` |  | Extra schematic fields, name = text. |

## `[parts.NAME]`

The same for one part, [parts.D1]. Wins over [[part_rules]].

| Setting | Default | What it does |
|---|---|---|
| `symbol` |  | Schematic symbol, `Library:Name`. A bare name is one of [[libs.symbols]]. |
| `footprint` |  | Footprint, `Library:Name` or a bare name from vendor_dir. |
| `value` |  | Value printed on the schematic. Default: the BOM's, else the ref. |
| `dnp` | `false` | Not fitted: on the board, left out of the assembly files. |
| `properties` |  | Extra schematic fields, name = text. |

## `[[pin_alias]]`

A netlist pin that has another number in the library.

| Setting | Default | What it does |
|---|---|---|
| `ref` | **required** | Part. |
| `pin` | **required** | Pin as netlist.csv writes it. |
| `lib_pin` |  | Pin number in the symbol and footprint. |
| `skip` | `false` | This row is a second name for a pad that already has its row, on the same net. |

## `[[netlist.accept]]`

A net with a single pin that is meant to have one. Or, with `beside`, two nets that are meant to be apart, though their names are one in two spellings (`GND` and `G_ND`) or a letter off each other.

| Setting | Default | What it does |
|---|---|---|
| `net` | **required** | Net name. |
| `beside` |  | The net that it looks like and is not. Without this the entry says that `net` ends at one pin. |
| `reason` | **required** | Why, in words a reviewer would accept. |

## `[schematic]`

The generated schematic.

| Setting | Default | What it does |
|---|---|---|
| `title` |  | Title. Default: [board] name. |
| `revision` | `"A"` | Revision. |
| `date` |  | Date in the title block. |
| `company` |  | Company in the title block. |
| `comment1` |  | Title block comment. |
| `comment2` | `"Generated from netlist.csv - do not hand-edit"` | Title block comment. |
| `notes` |  | Lines of text written on the sheet. |
| `bom` |  | BOM file that values and fields are read from. |
| `bom_designator_column` | `"Designator"` | Its column of parts. |
| `bom_value_column` | `"Comment"` | Its column of values. |
| `bom_property_columns` |  | Schematic field = BOM column. |
| `featured_refs` |  | Big parts that get a row of their own. |
| `pwr_flag_nets` |  | Rails that arrive from outside (a connector, a battery): marked as driven, so ERC is quiet. |
| `uuid_seed` |  | Seed for the file's ids. Default: [board] name. |

## `[layers]`

What each copper layer is for. `In1_Cu` and `In1.Cu` are the same.

| Setting | Default | What it does |
|---|---|---|
| `planes` |  | Solid plane layers: the router stays off them, and any track there fails the check. |
| `copper` |  | All copper layers, top to bottom. Default: from [build] layers. |
| `front` | `"F_Cu"` | Top copper. |
| `back` | `"B_Cu"` | Bottom copper. |

## `[nets.power]`

The power nets: their own net class, and a width they are held to on the gerbers.

| Setting | Default | What it does |
|---|---|---|
| `patterns` |  | Net names, or patterns with * and ?. Upper and lower case count as the same. One that matches no net fails. |
| `class` | `"Power"` | Name of the net class. |
| `class_width_mm` |  | Track width of the class. |
| `min_width_mm` |  | Narrowest track the gerbers may hold on these nets. A link the router left open is laid down to this where the class width does not fit. |
| `plane_fed` |  | Power nets fed by a plane: a short pad-to-via stub may be narrower. |
| `stub_max_mm` | 3 | How long such a stub may be. |

## `[[nets.power.path]]`

A way a large current takes. The copper along it is measured on the filled board: all layers and parallel ways together, at the narrowest place. A pour has no width of its own to check.

| Setting | Default | What it does |
|---|---|---|
| `net` | **required** | Net. |
| `from` | **required** | Pads it comes from, `J1.1`. `J1` is all its pads on the net. Where the footprint has vias in a pad, it is the pad that is soldered, and they are part of the way. |
| `to` | **required** | Pads it goes to, which share it. |
| `min_width_mm` | **required** | How much copper there must be; less than 95 % of it fails. A via counts as wide as its barrel is round, and vias close together no wider than the copper round them all. |

## `[[nets.power.accept]]`

Thin copper on a power net that is thin for a reason.

| Setting | Default | What it does |
|---|---|---|
| `net` | **required** | Net. |
| `layer` |  | Only on this layer. |
| `min_width_mm` | **required** | The width it may go down to. |
| `reason` | **required** | Why, in words a reviewer would accept. |

## `[rules]`

Design rules written into the KiCad project, which DRC enforces. Leave them out and the via and track minimums follow [route] and [fanout]. The names without _mm work too.

| Setting | Default | What it does |
|---|---|---|
| `min_clearance_mm` |  | Copper to copper. |
| `min_track_width_mm` |  | Narrowest track. |
| `min_copper_edge_clearance_mm` |  | Copper to the board edge. Default: [route] edge_clearance_mm when that is more than KiCad's 0.5. |
| `min_hole_clearance_mm` |  | Copper to a hole of another net. |
| `min_hole_to_hole_mm` |  | Hole wall to hole wall. |
| `min_via_diameter_mm` |  | Smallest via. |
| `min_through_hole_diameter_mm` |  | Smallest drill. |
| `min_via_annular_width_mm` |  | Narrowest copper ring round a via hole. |

## `[[zones.pour]]`

One pour: a whole layer, or a box or outline of it. One net's copper on a layer is one polygon.

| Setting | Default | What it does |
|---|---|---|
| `net` | **required** | Net. |
| `layer` | **required** | Copper layer. |
| `clearance_mm` | **required** | Gap to other nets. |
| `min_thickness_mm` | **required** | Narrowest neck the fill keeps. |
| `bbox` |  | Only inside this box. |
| `polygon` |  | Only inside this outline, 3 or more corners. |
| `priority` |  | Which of two overlapping pours wins: the higher. Two that overlap need different ones. |
| `thermal_gap_mm` |  | Gap of a pad's thermal relief. |
| `thermal_bridge_mm` |  | Width of its spokes. |
| `keep_tracks_out` | `false` | Keep the router's tracks out of the outline, so they cannot cut the pour. For a bbox or polygon pour. |

## `[fanout]`

Short tracks and vias laid out of fine-pitch parts before routing.

| Setting | Default | What it does |
|---|---|---|
| `clearance_mm` |  | Gap the escapes keep. Default: [route] clearance_mm, and never less. |
| `max_ring_steps` | 3 | Via steps outward before a pin is given up. |
| `eps_mm` | 0.001 | Rounding allowance. |
| `auto_pitch_below_mm` |  | Also escape every part whose pitch is below this. |
| `auto_min_pads` | 8 | ...and that has at least this many pads. |
| `default_track_width_mm` | 0.2 | Track of a part found that way. |
| `default_via_size_mm` | 0.6 | Its via. |
| `default_via_drill_mm` | 0.3 | Its drill. |
| `min_via_size_mm` | 0.45 | Smallest via it may shrink to. |
| `min_via_drill_mm` | 0.2 | Smallest drill it may shrink to. |
| `min_annular_ring_mm` | 0.1 | Copper ring it keeps round the hole. |

## `[[fanout.target]]`

One part to escape, and how.

| Setting | Default | What it does |
|---|---|---|
| `ref` | **required** | Part. |
| `track_width_mm` | **required** | Escape track. |
| `via_size_mm` | **required** | Via. |
| `via_drill_mm` | **required** | Drill. |
| `two_rings` | `false` | Stagger the vias in two rings. |
| `skip_pads` |  | Pads to leave alone. |

## `[[fanout.thermal_vias]]`

Vias in a pad, for heat or current.

| Setting | Default | What it does |
|---|---|---|
| `ref` | **required** | Part. |
| `pad` | **required** | Pad number. |
| `net` | **required** | Net the pad is on. |
| `count` | 1 | How many. |
| `pitch_mm` | 0 | Distance between them. |
| `grid` |  | Columns and rows, [4, 1]. Default: as square as count allows. |
| `offset_mm` |  | Shift from the pad centre, in the footprint's own axes. |
| `via_size_mm` | 0.6 | Via. |
| `via_drill_mm` | 0.3 | Drill. |

## `[direct]`

Parts marked Direct in netlist.csv, placed with a pad on the pin they serve.

| Setting | Default | What it does |
|---|---|---|
| `overlap_mm` | 0.1 | How far the pad reaches into the pin's pad. |
| `clearance_mm` |  | Gap to other nets. Default: [route] clearance_mm. |

## `[route]`

The routing rules, one set for the router, the finishing passes and the checks.

| Setting | Default | What it does |
|---|---|---|
| `clearance_mm` | 0.15 | Copper to copper: THE rule. |
| `router_margin_mm` | 0.01 | Added for the router, so rounding cannot break the rule. |
| `edge_clearance_mm` | 0 | Copper to the board edge and cut-outs. The retries widen it. 0 leaves the router without an edge rule. |
| `track_width_mm` | 0.25 | Signal track. |
| `power_track_width_mm` |  | Track the finishing passes lay on [nets.power] nets. Default: class_width_mm. |
| `via_size_mm` | 0.6 | Via. |
| `via_drill_mm` | 0.3 | Drill. |
| `small_via_size_mm` |  | Smaller via, only for tying a plane pad where the normal one does not fit. |
| `small_via_drill_mm` |  | Its drill. |
| `max_via_drill_mm` | 0.55 | The package check takes a plated hole up to this for a via. |
| `forbid_via_in_pad` | `true` | No via inside a pad that gets solder. |
| `allow_via_in_pad` |  | Pads where one is fine: `U1.9`, or `TP*`. |
| `no_via_pads` |  | Pads that must never hold one, whatever else allows it. |
| `passes` | 100 | Freerouting's pass limit. 5 to 10 on a large board. |
| `timeout_s` | 300 | Hard time limit on one router run, seconds. |
| `critical_none` |  | Says, in words, why no net on this board is critical. |
| `fixed_nets` |  | Nets a hook has laid: no later pass touches them. |
| `net_priority` |  | Nets the finishing pass links first, in this order. |
| `debug_nets` |  | Nets whose link search is written to the log. |
| `astar_clearance_mm` |  | Gap new links keep in post_route_fix. Default: clearance_mm + 0.03, and never below clearance_mm. |
| `astar_max_pops` | 200000 | Search effort per link, one layer. |
| `astar_multilayer_max_pops` | 1.2e+06 | Search effort per link, all layers. |
| `net_budget_s` | 180 | Seconds per net in post_route_fix. |
| `grid_mm` | 0.25 | Search grid of post_route_fix. |
| `edge_margin_mm` | 0.7 | Distance new links in post_route_fix keep from the edge. |
| `sliver_mm` | 0.02 | Gaps this small between a track end and its pad are closed. |
| `micro_bridge_max_mm` | 1.6 | Longest straight bridge laid without a search. |
| `pour_link_width_mm` | 0.4 | Track that joins two pieces of one pour. |
| `pour_stub_width_mm` | 0.25 | Track from a plane pad to its via. |
| `bond_probe_ring_mm` | 0.45 | Ring that must be filled for a via to count as bonded. |

## `[route.completion]`

finish_routes: links the router left open.

| Setting | Default | What it does |
|---|---|---|
| `clearance_mm` |  | Gap its tracks keep. Default: clearance_mm + 0.01, and never below [route] clearance_mm. |
| `grid_mm` | 0.25 | Search grid. |
| `edge_margin_mm` | 0.5 | Distance to the edge. [route] edge_clearance_mm if that is more. |
| `max_pops` | 30000 | Search effort per link. |
| `total_budget_s` | 360 | Seconds for the whole pass. |
| `rounds` | 6 | Rounds over the open links. |
| `skip_nets` |  | Nets it leaves open. |
| `rip_up` | `true` | A stuck net may move router-laid tracks of others, undone if they cannot be put back. |
| `rip_max_victims` | 2 | Nets one link may move. |
| `rip_tries` | 4 | Different sets of nets tried per link. |
| `rip_cost` | 12 | Cost of crossing a track that would have to move, in cells. |
| `use_front` | `true` | Try the front layer last. |
| `escape_max_mm` | 6 | Longest straight stub out of a pin row. |
| `multi_layer` | `true` | Last search: all routable layers at once. |
| `via_cost` | 20 | What one via costs that search, in cells. |
| `via_door_max_mm` | 2 | How far from a shut-in pad its way-out via may stand. |

## `[[route.critical]]`

Nets the router is not trusted with: laid first, locked, and measured. A limit you leave out is not checked.

| Setting | Default | What it does |
|---|---|---|
| `name` | **required** | Class name. |
| `nets` | **required** | Net names or patterns. |
| `reason` | **required** | Why, in words a reviewer would accept. |
| `width_mm` |  | Laid at this width; nothing thinner passes. |
| `layers` |  | The only layers its tracks may use. |
| `max_vias` |  | Vias per net. |
| `max_length_mm` |  | Track per net, all of it added up. |
| `clearance_mm` |  | Gap to other nets' tracks and vias... |
| `escape_mm` |  | ...beyond this distance from its own pads. |
| `max_skew_mm` |  | Two nets: how much their lengths may differ. |

## `[route.critical.over_plane]`

The plane it must run over.

| Setting | Default | What it does |
|---|---|---|
| `net` | **required** | Net of the plane. |
| `layer` | **required** | Its layer. |
| `max_gap_mm` | 0 | Longest stretch without it. |

## `[[route.critical_accept]]`

A pin whose name sounds critical and is not.

| Setting | Default | What it does |
|---|---|---|
| `net` | **required** | Its net. |
| `reason` | **required** | Why, in words a reviewer would accept. |

## `[route.escapes]`

Before the router: does every pin of a fine-pitch part have copper leaving it?

| Setting | Default | What it does |
|---|---|---|
| `refs` |  | Parts to look at. Default: every part that was fanned out. |
| `accept` |  | Pins left to the router on purpose, `U7.12`. |
| `require` | `false` | Stop the route on a bare pin. |

## `[route.islands]`

Limits on the pieces a pour may be cut into. Without them the count is only reported.

| Setting | Default | What it does |
|---|---|---|
| `max_plane_islands` |  | Pieces of one net on a plane layer. |
| `max_islands` |  | Pieces of one net on any layer. |
| `min_area_mm2` | 0.5 | Smaller pieces are slivers and not counted. |
| `fail_floating` | `false` | Fail on a piece with no pad and no via. |

## `[[route.pours]]`

How post_route_fix ties one pour net to its plane.

| Setting | Default | What it does |
|---|---|---|
| `net` | **required** | Net. |
| `plane_layer` |  | The layer its pads are tied to. Default: its plane. |
| `island_removal_layers` |  | Layers where loose islands are removed. Default: all of its layers. |

## `[route.retry]`

`make route` tries again when a route fails, each time with a slightly wider edge. Needs [route] edge_clearance_mm.

| Setting | Default | What it does |
|---|---|---|
| `attempts` | 4 | Tries in all. 1 switches it off. |
| `edge_step_mm` | 0.02 | Added to the edge clearance each time. |
| `edge_clearance_mm` |  | The edge clearance of each try, by hand. |
| `learn` | `false` | Route the nets the last try left open first. |
| `learn_max` | 3 | How many of them. |
| `timeout_retries` | 2 | Tries after a time-out, each with a fifth of the passes. |

## `[route.routability]`

Where is the placement too tight? 1.0 is a full cell.

| Setting | Default | What it does |
|---|---|---|
| `cell_mm` | 2.5 | Cell size. |
| `warn_over` | 0.8 | Warn above this. |
| `hot_over` | 1 | Call it hot above this. |
| `fail_over` | 0 | Refuse to route above this. 0: never. |

## `[route.via_retag]`

Vias of one size are given another after routing.

| Setting | Default | What it does |
|---|---|---|
| `tolerance_mm` | 0.01 | How close a via must be to `from`. |

## `[route.via_retag.from]`

The size to change.

| Setting | Default | What it does |
|---|---|---|
| `size_mm` | **required** | Via. |
| `drill_mm` | **required** | Drill. |

## `[route.via_retag.to]`

The size it gets.

| Setting | Default | What it does |
|---|---|---|
| `size_mm` | **required** | Via. |
| `drill_mm` | **required** | Drill. |

## `[floorplan]`

Where parts go.

| Setting | Default | What it does |
|---|---|---|
| `auto_file` |  | File `make autoplace` writes. Every pass reads it too. |
| `anchors` |  | More parts the placement loop must not move. |

## `[[floorplan.place]]`

One part placed by hand.

| Setting | Default | What it does |
|---|---|---|
| `ref` | **required** | Part. |
| `x` | **required** | Right from the board's left edge, mm. |
| `y` | **required** | Up from the board's bottom edge, mm. |
| `rotation` | 0 | Degrees, counter-clockwise. |
| `side` | `"top"` | Side of the board. One of `top`, `bottom`. |
| `locked` | `true` | The placement loop may not move it. |
| `auto` | `false` | Written by autoplace on its own entries. |

## `[placement]`

How a placement is scored and packed.

| Setting | Default | What it does |
|---|---|---|
| `courtyard_gap_mm` | 0.2 | Room between courtyards, for a track. |
| `edge_clearance_mm` | 0.3 | Courtyard to the board edge. |
| `crossing_mm` | 4 | What one crossing of two connections costs, in mm. |
| `bypass_weight` | 1 | Weight of the distance from a capacitor to its chip. |

## `[[placement.keepout]]`

Where the placer may not put a free part. Not a copper rule: nothing is drawn on the board.

| Setting | Default | What it does |
|---|---|---|
| `name` |  | What it is for. |
| `x1` | **required** | Left, mm. |
| `y1` | **required** | Bottom, mm. |
| `x2` | **required** | Right, mm. |
| `y2` | **required** | Top, mm. |
| `side` | `"both"` | Which side. One of `front`, `back`, `both`. |

## `[mounting_holes]`

Holes for screws.

| Setting | Default | What it does |
|---|---|---|
| `count` |  | How many. The drill file must hold exactly these. |
| `diameter_mm` |  | Hole. |
| `positions` |  | Where. |
| `tolerance_mm` | 0.05 | How far a hole may be off. |
| `head_diameter_mm` | 6 | Screw head, kept clear of connectors. |
| `footprint` |  | Footprint. Default: MountingHole_<diameter>mm from vendor_dir, else KiCad's for that diameter. |
| `ref_prefix` | `"H"` | Refs become H1, H2... |

## `[fiducials]`

Marks the assembly machine's camera looks for.

| Setting | Default | What it does |
|---|---|---|
| `count` |  | How many on the top. |
| `positions` |  | Where, on the top. |
| `bottom_positions` |  | Where, on the back, as seen from the top. |
| `min_collinear_deviation_mm` | 1 | How far from one straight line they must be. |
| `copper_dia_mm` | 1 | Copper dot. |
| `mask_dia_mm` | 2 | Opening in the solder mask. |
| `clearance_mm` | 0.6 | Ring kept free of copper. |
| `ref_prefix` | `"FID"` | Refs become FID1, FID2... |
| `exclude_from_pos` | `true` | Leave them out of the placement file. |

## `[[keepouts]]`

An area without copper: no pours, tracks, vias or pads unless allowed.

| Setting | Default | What it does |
|---|---|---|
| `name` | **required** | What it is for. |
| `x1` | **required** | Left, mm. |
| `y1` | **required** | Bottom, mm. |
| `x2` | **required** | Right, mm. |
| `y2` | **required** | Top, mm. |
| `layers` |  | Copper layers it covers. Default: all. |
| `allow_pours` | `false` | Pours may enter. |
| `allow_tracks` | `false` | Tracks may enter. |
| `allow_vias` | `false` | Vias may enter. |
| `allow_pads` | `false` | Pads may stand in it. |
| `keepout_silk` |  | Keep silkscreen out too: true, "front" or "back". |

## `[keepouts_from_pad_clearance]`

Draw a pad's own clearance as an area too, so the router sees it.

| Setting | Default | What it does |
|---|---|---|
| `enabled` | `false` | On or off. |
| `layers` |  | Layers. Default: the routable ones. |

## `[[connectors]]`

A connector a person plugs into, and the room its plug needs.

| Setting | Default | What it does |
|---|---|---|
| `ref` | **required** | Part. |
| `mating` | `"edge"` | `edge`: from outside. `internal`: across the board. `vertical`: from above or below. One of `edge`, `internal`, `vertical`. |
| `face` | `"auto"` | The board edge the plug comes from. One of `auto`, `left`, `right`, `top`, `bottom`. |
| `mating_depth_mm` | 8 | Clear length the plug needs. |
| `lateral_margin_mm` | 0.5 | Extra width each side. |
| `keep_clear_mm` | 0 | Extra room behind the face. |
| `edge_offset_mm` | 0.5 | Largest gap from its face to the edge. |
| `mating_side` | `"top"` | For `vertical`: the side the plug comes from. One of `top`, `bottom`. |
| `access_margin_mm` | 1 | For `vertical`: clear ring round it. |
| `enclosure_cutout` | `false` | The enclosure has a hole for it. |
| `external` |  | Same as enclosure_cutout. |
| `accept_blockers` |  | Parts in the way that you have decided to live with. One that is not in the way fails. |

## `[connector_footprints.NAME]`

Which way a connector's opening points in its library footprint, [connector_footprints."NAME"].

| Setting | Default | What it does |
|---|---|---|
| `opening` | **required** | Direction in the footprint file. One of `+x`, `-x`, `+y`, `-y`. |

## `[connector_policy]`

Which parts count as connectors.

| Setting | Default | What it does |
|---|---|---|
| `prefixes` | `J`, `P`, `CN`, `USB` | Ref prefixes, before the number. |

## `[[connector_policy.not_user_mated]]`

One that nobody plugs into.

| Setting | Default | What it does |
|---|---|---|
| `ref` | **required** | Part. |
| `reason` | **required** | Why, in words a reviewer would accept. |

## `[enclosure]`

The box round the board.

| Setting | Default | What it does |
|---|---|---|
| `cutout_faces` |  | Sides that are open. |
| `cutout_refs` |  | Connectors with a hole of their own. |

## `[enclosure.edge_clearance_mm]`

Room between the board edge and the wall.

| Setting | Default | What it does |
|---|---|---|
| `left` |  | Left. |
| `right` |  | Right. |
| `top` |  | Top. |
| `bottom` |  | Bottom. |

## `[silk]`

Printed text and lines.

| Setting | Default | What it does |
|---|---|---|
| `edge_margin_mm` |  | Distance to the board edge. Default: [silkscreen] margin_mm, else 0.3. |
| `keepout_margin_mm` | 0.3 | Distance to a silk keepout. |
| `pad_mask_margin_mm` | 0.1 | Distance to a pad's mask opening. |
| `text_tiers` |  | Text sizes to try for refs, [[height, thickness], ...]. |
| `gaps_mm` |  | Distances from the part to try. |
| `char_width_factor` | 0.95 | Width of a letter as a part of its height. |
| `min_line_width_mm` | 0 | Widen thinner silk lines to this. |

## `[[silk.text]]`

Text on the board.

| Setting | Default | What it does |
|---|---|---|
| `text` | **required** | The text. |
| `x` | **required** | Centre, mm. |
| `y` | **required** | Centre, mm. |
| `size` | 1 | Height. |
| `thickness_mm` |  | Line. Default: from the size. |
| `bold` | `false` | Bold. |
| `layer` | `"F.SilkS"` | F.SilkS, or B.SilkS for the back. |

## `[[silk.line]]`

A line on the board.

| Setting | Default | What it does |
|---|---|---|
| `x1` | **required** | Left, mm. |
| `y1` | **required** | Bottom, mm. |
| `x2` | **required** | Right, mm. |
| `y2` | **required** | Top, mm. |
| `width` | 0.2 | Width. |
| `layer` | `"F.SilkS"` | F.SilkS or B.SilkS. |

## `[silkscreen]`

What the package check allows the printing to do.

| Setting | Default | What it does |
|---|---|---|
| `margin_mm` | 0 | How far inside the edge it must stay. |

## `[[silkscreen.accept]]`

An area where it may cross the edge: a connector that hangs over.

| Setting | Default | What it does |
|---|---|---|
| `name` |  | What it is. |
| `x1` | **required** | Left, mm. |
| `y1` | **required** | Bottom, mm. |
| `x2` | **required** | Right, mm. |
| `y2` | **required** | Top, mm. |
| `layer` |  | Only this layer. |
| `reason` | **required** | Why, in words a reviewer would accept. |

## `[drc]`

KiCad's design rule check.

| Setting | Default | What it does |
|---|---|---|
| `runs` | 5 | How often it is sampled. It is not deterministic. |
| `gate_warnings` | `false` | Warnings fail too. |
| `parity` | `true` | Compare with the schematic. false: there is none. |

## `[[drc.accept]]`

One violation that is meant.

| Setting | Default | What it does |
|---|---|---|
| `kind` | **required** | The violation type, as the report names it. |
| `refs` |  | The exact set of parts the violation names. [] for a via, a track or board text, and then nets or items say which one. |
| `nets` |  | Nets that must all appear in the violation. |
| `items` |  | Texts that must each appear in the violation. |
| `count` | 1 | How many of them this entry covers in one run. Fewer also fails. |
| `reason` | **required** | Why, in words a reviewer would accept. |

## `[erc]`

KiCad's schematic check.

| Setting | Default | What it does |
|---|---|---|
| `gate_warnings` | `false` | Warnings fail too. |

## `[[erc.accept]]`

One violation that is meant.

| Setting | Default | What it does |
|---|---|---|
| `kind` | **required** | The violation type, as the report names it. |
| `refs` |  | The exact set of parts the violation names. [] for a via, a track or board text, and then nets or items say which one. |
| `nets` |  | Nets that must all appear in the violation. |
| `items` |  | Texts that must each appear in the violation. |
| `count` | 1 | How many of them this entry covers in one run. Fewer also fails. |
| `reason` | **required** | Why, in words a reviewer would accept. |

## `[[lands.accept]]`

A part whose pads differ on purpose.

| Setting | Default | What it does |
|---|---|---|
| `ref` | **required** | Part. |
| `reason` | **required** | Why, in words a reviewer would accept. |

## `[[seams.accept]]`

A net where that is fine.

| Setting | Default | What it does |
|---|---|---|
| `net` | **required** | Net. |
| `reason` | **required** | Why, in words a reviewer would accept. |

## `[[copper.accept]]`

Nets that are joined on purpose, or a net that is in pieces.

| Setting | Default | What it does |
|---|---|---|
| `nets` | **required** | The nets of the joined copper, all of them. One: the net that is in pieces. |
| `pieces` | 2 | For one net: into how many pieces. In another number of them it fails. |
| `reason` | **required** | Why, in words a reviewer would accept. |

## `[[mask.accept]]`

A pad that the mask covers on purpose.

| Setting | Default | What it does |
|---|---|---|
| `ref` | **required** | Part. |
| `pad` |  | Pad number. Default: every pad of the part. |
| `reason` | **required** | Why, in words a reviewer would accept. |

## `[[paste.accept]]`

A placed part that gets no paste on purpose: it is soldered by hand, or pressed in.

| Setting | Default | What it does |
|---|---|---|
| `ref` | **required** | Part. |
| `reason` | **required** | Why, in words a reviewer would accept. |

## `[[thermal_vias]]`

An area of the gerbers that must hold plated holes.

| Setting | Default | What it does |
|---|---|---|
| `name` | `"zone"` | What it is. |
| `x1` | **required** | Left, mm. |
| `y1` | **required** | Bottom, mm. |
| `x2` | **required** | Right, mm. |
| `y2` | **required** | Top, mm. |
| `min_count` | **required** | How many holes, at least. |
| `count` |  | Same as min_count. |

## `[[rf_budget]]`

Longest track a net may have on the gerbers.

| Setting | Default | What it does |
|---|---|---|
| `net` | **required** | Net. |
| `max_length_mm` | **required** | All its track added up. |

## `[fab]`

The order files.

| Setting | Default | What it does |
|---|---|---|
| `name` |  | File prefix. Default: [board] name. |
| `out_dir` | `"fab"` | Folder, relative to board.toml. `make check` looks there. |
| `layers` |  | Layers to plot, separated by commas. Default: all copper, mask, silk, paste and the outline. |
| `zip` | `true` | Also write the zip. |

## `[fab.jlc]`

Assembly by JLCPCB.

| Setting | Default | What it does |
|---|---|---|
| `bom_csv` |  | BOM: Comment, Designator, Footprint, LCSC Part #. Its presence is what asks for assembly files. The Comment is what the part is: its value (`4k7`, `100nF 50V`) or the maker's number. |
| `corrections_file` |  | Measured rotations, written by `make assembly WRITE=1`. |
| `rot180` |  | Parts to turn half a turn. |
| `boards` | 5 | Boards you order. Fewer parts in stock than they need is a warning. |
| `stock_max_age_days` | 30 | How old a stock check may be. |

## `[[fab.jlc.correction]]`

A turn and shift by hand, in the footprint's axes, Y up.

| Setting | Default | What it does |
|---|---|---|
| `ref` | **required** | Part. |
| `rotation` | **required** | Degrees added. Takes the place of the measured turn, so write it out, 0 included. |
| `dx` | 0 | Shift, mm. |
| `dy` | 0 | Shift, mm. |
| `reason` |  | Why. |

## `[[fab.jlc.proven]]`

A placement a built board has proven. Beats every measurement, so it needs its number written out.

| Setting | Default | What it does |
|---|---|---|
| `ref` | **required** | Part. |
| `lcsc` | **required** | The part number that was on that board. With another one in the BOM the entry is refused. |
| `rotation` | **required** | Degrees added on the board that worked, 0 included. |
| `dx` | 0 | Shift, mm. |
| `dy` | 0 | Shift, mm. |
| `pads` |  | Which footprint was on that board: six characters for where its pads are, how they are numbered, on which side, and which pin is at which of them by the names in `netlist.csv` (of a connector only its two ends). `make assembly` says them, and refuses the entry without them or when the part on the board has others. |
| `reason` | **required** | Which order or board proved it. |

## `[[fab.jlc.accept]]`

One finding of the assembly check that is meant. What to write stands in brackets behind the finding.

| Setting | Default | What it does |
|---|---|---|
| `kind` | **required** | What it is about: `pinout` (a pin has no pad), `polarity` (which end is which), `numbering` (other pad numbers), `pin_name`, `package` (it does not go on), `lands` (pad size), `holes`, `value` or `stock`. One of `pinout`, `polarity`, `numbering`, `pin_name`, `package`, `lands`, `holes`, `value`, `stock`. |
| `lcsc` | **required** | The fab's part number. With another one in the BOM the entry is for nothing. |
| `finding` |  | The six characters behind the kind. They stand for what was found: with another pin, another name, another turn or another word in the BOM there are others, and it is looked at again. Every kind but `stock` needs them. |
| `ref` |  | The finding about this part alone, and not about every one with that number. |
| `reason` | **required** | Why, in words a reviewer would accept. |

## `[[fab.jlc.not_assembled]]`

A part you fit yourself, or a line of the BOM that is no part of the board: a screw, a heat sink. The fab's BOM goes without it.

| Setting | Default | What it does |
|---|---|---|
| `ref` | **required** | Part, or the designator on that line. |
| `reason` | **required** | Why, in words a reviewer would accept. |

## `[fab.limits]`

What the fab can make. Below a `min` fails, below a `free` or `rec` is a note. The defaults are JLCPCB's published table, the row for this board's layer count and copper weight.

| Setting | Default | What it does |
|---|---|---|
| `source` |  | Where your numbers came from, and when. |
| `copper_oz` | 1 | Outer copper weight you order. 2 raises the track, gap and ring limits. |
| `track_min_mm` |  | Track. Default at 1 oz: 0.10 on two layers, 0.09 on more. |
| `space_min_mm` |  | Copper to copper. Default: the same as the track. |
| `copper_to_edge_min_mm` | 0.2 | Copper to a routed edge. A V-cut edge needs 0.4. |
| `via_hole_min_mm` | 0.15 | Via hole. |
| `via_dia_min_mm` | 0.25 | Via. |
| `via_hole_free_mm` | 0.2 | Smallest hole without extra cost. |
| `via_dia_free_mm` | 0.45 | Smallest via without extra cost. |
| `via_ring_min_mm` | 0.05 | Ring round a via hole. |
| `pth_ring_min_mm` |  | Ring round a component hole. Default at 1 oz: 0.18 on two layers, 0.15 on more. |
| `pth_ring_rec_mm` |  | Recommended ring. Default at 1 oz: 0.25 on two layers, 0.20 on more. |
| `npth_min_mm` | 0.5 | Hole without plating. |
| `plated_slot_min_mm` |  | Width of a plated slot. Default: 0.5 on two layers, 0.35 on more. |
| `hole_to_hole_min_mm` | 0.2 | Hole wall to hole wall. |
| `hole_to_copper_min_mm` | 0.2 | Hole wall to copper of another net. |
| `hole_to_edge_rec_mm` | 0.4 | Hole wall to the board edge. The table has no number; this one is the fab's support staff's. |
| `silk_line_min_mm` | 0.15 | Printed line. |
| `silk_text_min_mm` | 1 | Printed letters. |
| `mark_edge_rec_mm` | 3.85 | Fiducial to the board edge. |
| `mark_clear_rec_mm` | 3 | Fiducial to anything drawn. |
| `smt_to_pin_rec_mm` | 5 | Part on the solder side to a through pin. |
| `vcut_to_cap_rec_mm` | 5 | Ceramic capacitor to a V-cut edge. |

## `[[fab.limits.accept]]`

One limit that is exceeded on purpose.

| Setting | Default | What it does |
|---|---|---|
| `check` | **required** | The check's name in the message. |
| `match` | **required** | Text the message must contain. |
| `reason` | **required** | Why, in words a reviewer would accept. |

## `[hooks]`

Your own scripts, run inside the standard steps. A .py path is relative to board.toml.

| Setting | Default | What it does |
|---|---|---|
| `pre_snapshot` |  | At the end of `make build`. |
| `post_route` |  | After the finishing passes of `make route`. |
| `reads` |  | Settings in this file that only your scripts read: a table, or one key as `table.key`. |
| `files` |  | More files that `pre_snapshot` is made of: a file, a folder (what lies in it, not in folders below) or a pattern such as `rf/*.csv`. The files that its commands name and the scripts beside those count anyway. When one changes, `make route`, `make export` and `make check` ask for a new build. Where the tool writes too (`build`, `review`, the fab folder), list each file by itself. |
