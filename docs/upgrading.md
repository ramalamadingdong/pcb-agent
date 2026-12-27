# Upgrading a board you already have

A newer version refuses things an older one let through. Pull, run `make
config` on your board and work down its list. It takes a second and needs no
KiCad, and each line says what is wrong and, where it can, what you meant. Then
`make build`.

## 2026-12-27: settings and the netlist are held to what exists

A name in `board.toml` that nothing reads used to be ignored: write `[[keepout]]`
for `[[keepouts]]` and copper was poured under the antenna with every gate green.

**board.toml**

- A table or key that is not in [settings.md](settings.md) stops the build.
  Tables that only your own hook scripts read: name them in
  `[hooks] reads = ["my_table", "build.my_key"]`.
- `[build] layers` has no default any more. Some passes took two layers for it
  and others four. Say 2, 4 or 6.
- A part, net, pad or layer you name must exist, spelled as it is there,
  capitals included. `no_via_pads = ["U5.EP"]` for a pad the footprint calls 9
  protected nothing. Pads go by number: `"U5"` is every pad of U5, `"U5.9"` is
  one.
- A folder in `[libs]`, a script in `[hooks]` and a column of the BOM must be
  there too. With a slip in `vendor_dir`, the part got KiCad's footprint of the
  same name.
- One `[[part_rules]]` entry per prefix, and a prefix is the letters before the
  number. A second one for `R` was never read, nor was one for `R1`.
- No setting may ask a pass for less than the board's own rule:
  `[route.completion] clearance_mm` below `[route] clearance_mm` is refused.
- Numbers that contradict each other are refused: a minimum in `[rules]` above
  what `[route]` or `[[fanout.target]]` lays, a width in `[[route.critical]]`
  under the least width of its power net, a size in `[build]` that is not the
  one in `[frame]`, a `count` that is not the number of `positions`.
- A `[[route.critical]]` class without a limit is refused: its nets passed
  however they were laid.
- A line of the fab's BOM for a part that netlist.csv does not have is refused,
  unless scripts of your own may add it. A screw or a heat sink goes in
  `[[fab.jlc.not_assembled]]`, and its line stays out of the BOM the fab gets.
- A place that is off the board is refused: a keepout, a pour, a hole, a
  fiducial, a silkscreen text. Everything is in millimetres from the board's
  bottom left corner, Y up. Coordinates read off KiCad's page are not, and a
  keepout written with them kept nothing clear and was reported as kept.
- Two pours of different nets that overlap on one layer need two different
  `priority` values. With equal ones, which of the two survived changed from
  build to build. A pour that would come out empty is refused too: one with
  others over all of it, with no width, or with its corners out of order.
- `[libs] vendor_dir` cannot be the library `make_libs` writes. It used to
  delete the footprints you kept there.
- `[project] footprint_lib` and `[libs] extra_footprints` for the mounting hole
  can go: both follow from `[libs]` and `[mounting_holes]`.
- `BOOT0` on a microcontroller is no bootstrap pin, so nothing asks about its net
  any more and its `[[route.critical_accept]]` has to go. `BOOT1` and `PH1` on a
  regulator are asked about.

**What the passes lay**

Only on a board that does not write these down:

- `[route] clearance_mm`: KiCad's project was given 0.2 mm, while the passes laid
  copper at 0.15. Both have 0.15 now.
- `[route] power_track_width_mm`: the links laid after the router were 0.3 mm on
  every power net. They have the class width now, and where that does not fit,
  less, down to `[nets.power] min_width_mm`.
- `[rules] min_clearance_mm`: the fab's smallest gap, 0.1 mm on two layers and
  0.09 on more, so that a pad with a clearance of its own cannot go below it.
- `[rules] min_copper_edge_clearance_mm`: `[route] edge_clearance_mm`, where that
  is more than KiCad's 0.5. DRC did not hold the board to it.

And on one that has a keepout for pours alone (`allow_tracks` and `allow_vias`):
KiCad told the router that nothing may enter it. Tracks cross it now.

A net class that you made yourself in the KiCad project keeps its clearance and
via size. It used to be given the board's.

**No copper under an antenna**

Some footprints bring an area without copper of their own: under a module's
antenna, under a connector's metal shell. KiCad's library has 229 of them. The
area stayed at the corner of KiCad's page when the part was placed, and the
pours ran on under the antenna. Now it goes where the part goes, and tracks,
vias and pours stay out of it. A board that was made without a `[[keepouts]]`
of its own there has copper under the antenna: look at it.

- `make check` names each part of a board built before whose area is still at
  the corner of the page. `make build` puts it where it belongs.
- An area you do not want: keep a copy of the footprint without it in
  `[libs] vendor_dir`.
- DRC may report `items_not_allowed` for the part's own pads. Ten footprints in
  KiCad's library, the Pico W's among them, have pads inside their own area.
  That is a `[[drc.accept]]` with the part and this reason.
- Six have a pad with a number that lies wholly in areas which keep out tracks,
  vias and pours, so nothing can join it. The build names it when its net has
  another pad, and says what may still join a pad that only tracks cannot reach.
  Where the maker's layout has copper there, let it into the area in such a copy.
- A package from an Eagle library brings its areas along as well. One with a
  board edge or a cut drawn in it is refused.

**netlist.csv**

- `Pin` is the pad number. `D1,K` is refused with the number to write; the name
  goes in `PinName`.
- Every numbered pad of every footprint has a row, `NC` with a `Note` for one
  that is left open. The metal pad under a chip came out on no net when its
  symbol did not show it. Mounting pads (`MP`) without a row are only listed.
- A net with one pin is refused, unless the pin is on a connector or
  `[[netlist.accept]]` says why it ends there. On a connector it is refused when
  the name is a slip of another net's (`GDN`, `+VCC`), and listed when not.
- Two spellings of one name are two nets: `GND` and `G_ND`, `3V3` and `3.3V`,
  `nRST`, `RST_N` and `RST#`. They are refused, however many pins each has. So is
  a supply's name in which that word is broken (`GDN`, `GMD`, `VBSU`). Two that
  are meant to be apart get a `[[netlist.accept]]` with `net` and `beside`, for
  those two alone; the message says what to write. `GND` and `gnd` are always
  refused.
- A name cannot hold a `/`, a `|`, a `"`, a `` ` `` or a letter outside Latin-1,
  and a net's name cannot be a number (`5`, `1e3`). The router or KiCad cannot
  read those back, and stopped or left them out without a word.
- The first line is the header, each pin has one row, and every quote is closed
  before the next row. A column whose name is a letter off one the passes read
  (`Direkt`) is refused, unless that one is there too.
- The file is UTF-8, and so are `board.toml` and the BOM. A spreadsheet calls
  that `CSV UTF-8`.
- A net on a pin that the symbol marks as not connected stops `make build`:
  KiCad left it out of the net. So does a net on a pad the symbol has no pin
  for, such as the metal pad under a chip. Name a symbol that has it, or
  declare your own in `[[libs.symbols]]`.
- A part with nothing but `NC` rows is on the board now. Give it a place.
- `[[pin_alias]]` with `skip = true` names the pad its row is folded into
  (`lib_pin`), and the two rows are on one net.

**The gates**

- `make build` writes `pre_route.inputs.json` beside the snapshot: what the
  board was built from. `make route`, `make export` and `make check` stop when
  that has changed since, or when the last build did not finish. Your own
  footprints and symbols count. A board from before has no such file and gets a
  note. Commit it with `pre_route.kicad_pcb`.
- Your `pre_snapshot` scripts count as well, by a plain rule: the files that a
  command names, the scripts in the same folder as those, and the settings in
  `[hooks] reads` that one of these names. **A table that a script reads, and a
  script in any other folder, counts only when you list it**: `[hooks] files =
  ["rf/widths.csv", "rf/shapes"]`, with files, folders (what lies in them, not
  below) and patterns. The tool writes in `build`, `review` and the fab folder, so
  a file of yours there counts when a command names it or the list has it by its
  own path; a report of the tool's, such as `build/route.json`, never does. The
  build prints what it holds the board to. A command that names no
  file, like `make -C rf`, gets a note until you list what it runs. A script that
  is no part of the build costs one when you edit it; give it a folder of its own.
- What your hooks write themselves asks for no new build: a table of lengths that
  `post_route` makes, or a log that git ignores and a fresh clone does not have.
  After the first route a note names what those hooks wrote: a table that you edit
  while they run looks the same, and the board does not have it.
- `make check` holds the board to `board.toml` and `netlist.csv`: footprints,
  pads, nets, places, sides, angles.
- `fab_limits` uses the fab's row for the board's layer count and copper weight
  (`[fab.limits] copper_oz`), names every pad and every pair of holes and not
  only the worst, and reads the clearances DRC works with. Its messages changed,
  so a `[[fab.limits.accept]] match` may need new words. It is read as whole
  words now: `J3.1` does not cover J3.11.
- The stub that ties a pad to its plane is as wide as `[nets.power]
  min_width_mm` asks, unless the net is in `plane_fed`.
- A footprint that is not in the project library fails the two pad gates. They
  used to compare nothing and pass. `[[lands.accept]]` is the way out for a
  part you mean to draw yourself.
