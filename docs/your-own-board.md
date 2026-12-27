# Your own board, start to fab package

The example (`examples/unoq-power-shield/`) is the reference
implementation — every section named here exists there, filled in with
cited values. Build it once before trusting any of this with your own
design. This page is the map; the example is the territory.

A board you built with an earlier version: [upgrading.md](upgrading.md) lists
what has changed for it.

## 0. Preflight

```bash
python3 scripts/doctor.py     # names every missing piece and the fix
make setup                    # or install natively per the doctor
```

## 1. Plan and netlist — `/new-board`

Run the `/new-board` command (in Claude Code) or follow
`commands/new-board.md` by hand. It ends with two artifacts in your board
directory: a plan doc with every choice cited, and `netlist.csv` — one row
per pin, every pin of every IC. The rule that governs it: **no pin number
that didn't come from a document read in-session and cited.** The
schematic generator's round-trip diff will hold you to the CSV; nothing
holds the CSV to reality except that rule.

Pins go by pad number, and every pad of every part has a row, the metal pad
under a chip included. A row `NC` with the reason in `Note` is a pin left open
on purpose; a missing row stops the build.

## 2. The build config — board.toml, section by section

One file drives both the build passes and the gerber checker. **One
coordinate frame everywhere: origin at the board's bottom-left corner,
X right, Y up** — the frame of a drill file exported with the aux origin
at that corner. `export_fab.py` pins the aux origin there, so your
config's rectangles and the checker's gerber coordinates are the same
numbers. Never write a KiCad page coordinate into board.toml.

Start from `templates/board.example.toml` and `templates/netlist.csv`: a small
regulator board that builds, routes and checks as it is. **Every setting there
is, with its default, is in [settings.md](settings.md).** A name that is not on
that page stops the build, with the nearest one that is.

```bash
make config BOARD_DIR=path/to/yours    # a second, no KiCad, no board yet
```

holds the two files to each other: every part, net, pad, layer and file you
name exists, no net ends at one pin by a slip in its name, no pass is told to
ignore a rule another one follows, and the fab can make the sizes. Run it after
every edit; `make build` starts with it.

| Section | Consumed by | What it is |
| --- | --- | --- |
| `[board]`, `[frame]` | checker + passes | name; the outline bbox every coordinate rule is anchored to |
| `[build]` | create_pcb, check_lands, every pass that needs the layer list | width/height/layers/title/revision. `layers` has no default: say 2, 4 or 6. `mask_margin_mm`, `paste_margin_mm` and `paste_margin_ratio` are the openings of every pad whose footprint does not set its own, 0 when not written |
| `[libs]`, `[[libs.symbols]]` | make_libs, generate_schematic | project library name, `vendor_dir` for your own `.kicad_mod` files (copied into `<libs.name>.pretty`, which is written new on every build and so cannot be that folder), and pin tables for ICs with no stock symbol — pin numbers from the datasheet's land drawing |
| `[parts.<REF>]`, `[[part_rules]]` | make_libs, generate_schematic | symbol + footprint per refdes (rules by prefix for jellybeans, per-ref overrides for everything else) |
| `[[pin_alias]]` | everything that reads netlist.csv | a pin that has two names: the netlist's and the footprint's pad number. `skip = true` for one the footprint folds into another pin, which it names (`lib_pin`) and whose net it must share |
| `[[netlist.accept]]` | check_config | a net that ends at one pin on purpose, or with `beside` two that are apart though their names are one in two spellings or a letter off each other, with the reason. Any other is refused: it is nearly always a slip in the name. A connector may have contacts with a net of their own: those are listed, and refused when the name is a letter off a supply's |
| `[schematic]` | generate_schematic | title, revision, optional `bom` CSV for part values, `featured_refs`, `pwr_flag_nets` |
| `[floorplan]`, `[[floorplan.place]]` | floorplan, place, autoplace | hand placements, locked; optional `[floorplan] auto_file = "floorplan.auto.toml"` merges `make autoplace` output; see the loop below |
| `[direct]` | direct_connect | `overlap_mm` / `clearance_mm` for `Direct`-tagged netlist rows: parts placed pad-on-pad against a pin already on their net. Every pair shows up in DRC as an expected `courtyards_overlap`, listed in the pass's JSON; the DRC gate accepts exactly those pairs (tagged part against one of its own netlist targets) without a ledger entry |
| `[mounting_holes]`, `[fiducials]` | passes AND checker | positions place them (`bottom_positions` for the back); count/diameter checks them in the gerbers, fiducials side by side |
| `[[keepouts]]` | add_keepouts, silk, router passes, both checkers | one rectangle feeds the rule area, the silk dodge, the router fences, the board check and the gerber check. An area without copper that a footprint brings itself, as antenna modules do, goes where the part goes and needs no entry |
| `[[connectors]]`, `[connector_footprints]`, `[connector_policy]` | check_placement | every part a person plugs into. Edge connectors: the room the plug and cable need, **and which way the part actually faces**, derived from its rotation against the footprint's datasheet opening. Vertical/stacking headers: a clear access ring on the mating side. An undeclared J/P/CN/USB ref fails |
| `[drc]`, `[[drc.accept]]`, `[[erc.accept]]` | drc_sample, erc_check | the ledger of explained violations: exact refs plus a reason. Anything else fails route and check, and so does an entry that stops matching |
| `[[zones.pour]]`, `[layers] planes` | zones, export_dsn, checker | pours; plane layers are routing-banned and gerber-checked for stray tracks. A bounded pour takes `bbox` or `polygon`, and `keep_tracks_out` to stop the router cutting it |
| `[[placement.keepout]]` | autoplace | where the placer may not put a free part (plug access, reserved areas). Not a copper rule; fiducial rings, the copper-to-edge rule and stray mounting pegs are avoided automatically |
| `[[silkscreen.accept]]`, `[[nets.power.accept]]` | checker | reasoned exceptions: silk past the edge under an overhanging part, thin copper on a power net |
| `[nets.power]` | apply_netclasses + checker | patterns pin nets to the power netclass BY NAME; `min_width_mm` is the checker floor; `plane_fed` exempts short pad-escape chains on plane-backed nets |
| `[[nets.power.path]]` | power_paths | a way a large current takes, from pads to pads, and the copper it must find: measured on the filled board, all layers together, at the narrowest place. Without one nobody looks at how thin a pour gets |
| `[[copper.accept]]`, `[[mask.accept]]`, `[[paste.accept]]` | checker | nets joined on purpose (two grounds under one shield), a net in pieces, a pad the solder mask covers on purpose, a part of the assembly order that gets no paste |
| `[[fanout.target]]`, `[[fanout.thermal_vias]]` | fanout | dogbone pad escapes for fine-pitch ICs; thermal/bonding vias at named pads (`count` + `pitch_mm` for a grid on one pad) — exposed pads, and any pour island the DRC shows floating |
| `[route]`, `[route.completion]`, `[[route.pours]]` | route chain | widths, via, clearance, edge clearance, and per-net pour island removal layers. One rule for every pass: the completion passes may keep more than `clearance_mm`, and a setting that asks for less is refused |
| `[[silk.text]]` | silk_finish | board-level silkscreen text markings (checked against pad mask openings and keepouts) |
| `[fab]`, `[fab.jlc]` | export_fab, assembly_check | output naming; optional JLC BOM/CPL generation (`bom_csv`, `not_assembled`); placement corrections measured from JLC's library (`corrections_file`, `[[fab.jlc.correction]]`), evidence from built boards (`[[fab.jlc.proven]]`), what the check found and you mean (`[[fab.jlc.accept]]`: the kind and the code stand in brackets behind the finding). Each is about one part number, and about what was built or found then |
| `[fab.limits]` | fab_limits | the fab's published capability table, with its source |
| `[hooks]` | run_hooks, check_config | your own scripts, run before the snapshot or after the router. `reads` names the tables they keep in board.toml, or those tables are refused as misspelt. After an edit of a script of the first kind, or of one in the same folder, the board needs a new build; `files` lists what else counts, such as tables |
| `[route.retry]` | route | the retry ladder: attempts, edge-margin step, `learn`, `timeout_retries` |
| `[route.routability]` | routability, route | cell size and thresholds of the pre-route congestion estimate |

Three traps that cost this repo real debugging time, so you don't pay
them again:

- **Footprints come from land drawings, not text**, and a vendored
  `.kicad_mod` must be strict KiCad syntax — `(layer …)` goes *outside*
  `(stroke …)`. The lenient parser in the toolchain will accept the wrong
  nesting and pcbnew will reject the whole board with an error pointing
  at an unrelated line.
- **Pin-header strips run downward from pin 1** at rotation 0 (KiCad Y
  runs down, our frame runs up). Check where pin N lands before locking a
  connector next to something else. The example shorted an LED to a
  header pin this way.
- **Netclass clearance must equal your DRC minimum.** A smaller netclass
  clearance reaches the DSN, freerouting routes to it, and every squeeze
  becomes a DRC violation you then chase one at a time.

## 3. The build loop

```bash
make build BOARD_DIR=path/to/yours     # config → libs → schematic → board → place → zones → marks → silk
```

It ends with `pre_route.kicad_pcb`, which `make route` starts from, and
`pre_route.inputs.json`: what the build read, the footprints, symbols and
scripts of your own included. When one of those has changed since, `make
route`, `make export` and `make check` stop and say which. Commit both. A data
file that one of your scripts opens is not known: build again when you change
it. A board built before this record existed gets a note instead.

Placement is a loop, not a step. After every build:

```bash
./run.sh kct placement check path/to/yours/your-board.kicad_pcb
```

Fix the **errors** by editing `[[floorplan.place]]` coordinates and
rebuilding — the pass is idempotent, re-runs are cheap. The example went
26 → 10 → 6 → warnings-only over four iterations; that's normal, not
failure. Warning-class items (edge-connector overhang, screw-head
courtyard grazes) are judgment calls the report describes precisely.

## 4. Route and check

```bash
make route BOARD_DIR=path/to/yours     # snapshot → freerouting → completion → DRC ×5, gated
make export BOARD_DIR=path/to/yours    # gerbers, drill, pos, IPC-D-356, JLC BOM + CPL
make assembly BOARD_DIR=path/to/yours QTY=100   # each part vs what JLC has for its number (network)
make check BOARD_DIR=path/to/yours     # ERC, pad angles, DRC ×5, placement, fab package
make render BOARD_DIR=path/to/yours    # review/*.png: look at it
```

**Two, four or six layers.** `[build] layers` sets the copper count and every
pass takes its layer list from it; `[layers] planes` names the ones that are
solid pours, and the rest are routed. On four layers a power layer that also
has to carry signals gets cut into islands by them (the router does not see
pours). Six layers with `planes = ["In1_Cu", "In4_Cu"]` keeps ground and
power whole and leaves two inner layers for signals. Through vias only. The
dielectric build-up is not in the board file: pick the fab's stackup when
ordering and record which one.

**Declare the critical nets first.** `make build` and `make route` stop on a
board that has not said which nets are critical (`[[route.critical]]` in
board.toml: a switch node, a feedback node, a crystal, a pair, an antenna
feed) or, in words, why none is. Each class is laid before the autorouter
runs, locked, and measured against its limits on the board and on the
gerbers; `make render` puts one picture per critical net in
`review/critical/index.html`. Look at every one. A critical net that cannot
be laid inside its class is a placement to change: the router is not
started. These are rules of thumb measured, not a simulation.

Read the route JSON line, not the router's mood:
- `segments_after_router` must be well above `segments_before`. A silent
  no-op is detected and fails, but look anyway.
- `unrouted_after_router` is what Freerouting left, counted by pcbnew
  before completion.
- `unfixed` names nets the completion couldn't finish.
- `ripped` lists nets the completion routed by moving another net's trace,
  and which nets it moved.
- `routability` is the pre-route estimate: the places where more tracks
  want to cross than fit, with the parts and nets there. If the route
  fails, `unfinished_in_tight_areas` names the unfinished nets that cross
  one. Open those areas up in the floorplan before trying again.
- `attempts` shows each try of the retry ladder: what it changed, which
  nets it routed first because an earlier try left them open, and why it
  failed.
- The `drc` block lists every violation not in your `[[drc.accept]]` ledger.
  The route fails if there is any.

The first route of a new board will fail the DRC gate. That is expected.
For each violation, either fix it (almost always in the floorplan) or,
when it is a real exception, add a `[[drc.accept]]` entry naming its refs
and the reason a reviewer would accept.

Nets the completion leaves unfixed usually mean a congested corner:
give the parts room in the floorplan rather than fighting the router.
`/improve-placement` does that as measured trials. It looks at the render,
proposes floorplan edits, rebuilds and re-routes each one in a scratch
copy, and keeps only what `score_route.py` measures as better. Then it
stops for your sign-off.
A DRC "zones not connected" usually means a pour island holding a pad
with no via — inspect the DRC report's unconnected items to identify the pad,
then give it a `[[fanout.thermal_vias]]` entry or list its layer in
`[[route.pours]] island_removal_layers`.

## 5. Gates

Your plan doc ends with the gate list. Nothing ships until:

- schematic round-trip diff clean (the build fails otherwise)
- ERC clean, DRC ×5 with zero errors and explained warnings: `make check`
  enforces both, against the ledger in board.toml
- `make check` green — SKIPs investigated, not counted
- every ledger entry's reason re-read. An acceptance is a claim.
- every part re-verified in stock at order time
- the exact ordered files committed byte-for-byte

Anything you catch by hand on the way becomes a line in board.toml, so
the checker catches it next time. That is the whole point.
