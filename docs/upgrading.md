# Upgrading a board you already have

A newer version refuses things an older one let through. Pull, run `make
config` on your board and work down its list. It takes a second and needs no
KiCad, and each line says what is wrong and, where it can, what you meant. Then
`make build`.

## 2026-12-29: what you order is held to what you drew

Run `make config`, then `make assembly WRITE=1` once before `make check`, or
`make export` for a bare board. A package or a verdict from before says too
little to count, and some parts may need another angle than the file of
corrections has.

**Your entries need a part number and a code.** `[[fab.jlc.accept]]` needs
`lcsc`, the number that you looked at, and `finding`, the six characters in the
brackets behind what was found: for `[pin_name 51986c]` write
`kind = "pin_name"` and `finding = "51986c"`. They stand for what the check saw.
With another pin, another name, another size or another turn there are others,
and the finding is back. Only `stock` has none. `ref` is no longer needed, and
makes the entry count for that part alone. `[[fab.jlc.proven]]` needs `lcsc` as
well, the number that was built, and `pads`, six characters for the footprint it
was built on and for what `netlist.csv` calls its pins. Of a connector, by its ref
(`[connector_policy]`) or its footprint's name, only which of two ends is which counts:
the other names there are what is wired to it. `make assembly` says what is missing.
Some kinds have a new name, listed here.

**The assembly check** (`assembly_check.py`). These were a note, or were not
looked at:

- `package`: a part of another size. A pad of the fab's part is not on its own
  pad of ours, or the two names give two sizes, as 0402 and 0603 do. The size of
  a single pad is still `lands`.
- `holes`: a pin that does not go into our hole, or a locating peg without one.
- `numbering`: a connector that JLCPCB's library numbers from the other end. The
  message says which pin lies on which.
- A part with two pads has a right way round too. A battery connector half a
  turn off fails.
- `polarity`: a diode, an LED, a tantalum or electrolytic capacitor needs both
  sides to say which end is which, also in a package with three or four pads.
  - Name its pins `A` and `K` in the PinName column, at each pad the one that
    belongs on its net, or take a symbol that has the names. Then one entry does for
    all the parts of a number: a row of lamps is one look. Without names only the
    nets say how a part is wired, and an entry counts for that part and those on the
    same nets.
  - Where JLCPCB's library says nothing, compare the mark on the part's drawing with
    their preview and accept it at the turn it has there. With more pads than two the
    mark tells one of them: hold all to the drawing.
  - Their pad numbers do not say it, nor do pads that fit one way only. Those show how
    the part lies, and not at which of them its cathode is. The maker's drawing does.
    You are asked once the file of positions has that turn, after `make assembly
    WRITE=1`: their preview shows the part as that file has it.
  - Where only JLCPCB names the pins, the message says which of its names comes down
    where. That is a hint, for its library may have two of them changed over. What is
    asked is whether each pad has the pin that belongs on its net.
  - Where both sides name an `A` and a `K` and number them the other way round, the names
    decide how the part lies, and a note says which parts those are. Where the two pads
    are not alike and each name comes down on the other's, that is `lands`: the footprint
    is for another part, or one side has the two names changed over. Where the drawing
    says that it is JLCPCB, accept it, and the part goes by its pads.
  - Pins with names of their own, the `C` and `E` of a phototransistor or the four of a
    lamp with three colours, are compared when both sides have them. Where those of a part
    with up to four pins stand at different pads, and a turn brings them together, you are
    asked: JLCPCB may count from another corner, or it is another part, or one of the two
    has the names changed over. An entry for `pin_name` that you had for that is stale
    then: delete it. With more pins, on the back of the board, and where two pins share a
    name, it still is a `pin_name`. Accept that where JLCPCB has a name wrong, and not
    because it counts from another corner: the part goes by its pad numbers from then on,
    or as it was built where a `[[fab.jlc.proven]]` entry says so. A lamp or the like with
    a pin that is `NC` is asked about as if it had no names, unless the others are its `A`
    and its `K`, and on the back once it has such an entry.
  - A TVS diode that clamps both ways needs none of this: their package name ends in
    `-BI`. Of a two-pad part of a kind that the check does not know, a speaker or an
    antenna, a note says that somebody has to look which way it goes.
- `pin_name`: names are compared closer. `IN+` is not `IN-` and `GPIO1` is not
  `GPIO10`. Two names that changed places are found, `A0` and `A1` too, and so
  is a pin that you use where the fab's part has nothing connected. Where
  PinName is empty, the names of your own symbol count. A symbol of KiCad's own
  may have other words for its pins, or count the inputs of a bank and its
  outputs from the other end, both of them, which is a note. It may not have
  drain and source the other way round. More words for one pin are known (`R_K`
  is `R-`, `EN` is `CE`, `SW` is `LX`), and a row that one side counts from 0
  and the other from 1 is the same row, but for the ports of a chip: `PA0` is
  never `PA1`. An entry you wrote for such a pair then matches nothing, which
  fails: delete it. The report lists the pins that it could not compare, `EN`
  beside `SHDN` for one, and a pin that you call `NC` and that is `FB` on the
  fab's part.
- `value`: the BOM's Comment is held to what the number is, `10k` on the line of
  a 5.1k resistor, `25V` on that of a 16 V capacitor, `AMS1117 5.0V` on
  AMS1117-3.3. It is read as people write it: `4k7`, `4.7 kOhm`, `472`, `0,1uF`,
  `104`, `12MHz`, or a maker's number or the start of one, `TLV702 3.3V` for
  TLV70233DBVR. What a regulator gives is what JLCPCB lists for it, since a 12
  in its number may be 1.2 V or 12, and one of 2.85 V is not a `2.8V`. Only a
  reference may be called by round volts, one of 4.096 V by `4.1V` or `4V`, but
  one of 1.25 V is no `1.2V` where its family has both. Volts beside the name of
  a converter may be what goes into it, the 5 of `B0512S 5V`, and so may others
  beside a whole number, as in `AMS1117-3.3 5V`. Such a line, and one that says
  none of this or less than the number does (`AMS1117`, or `BAT54-7-F` for a
  BAT54C-7-F), is listed for you to compare.
- `PCF8574` passes for a PCF8574T, and for a PCF8574AT as well, which answers at
  other addresses: nothing here knows what a maker means by a letter more. The
  lines that have only the start of a part's number are listed in a note of their
  own, those of a resistor or a coil where the value is what is missing. Look them
  over once, or write the whole number in the BOM. The value in such a number
  counts: `RC0402FR-074K7` is no name for a 10k of that series.
- A part on two lines of the BOM is refused, and so is a line with a part number
  and no designator.
- Too few in stock is a warning. A number that JLCPCB does not have still fails.
- A verdict is about the parts as they are wired, and as you accepted them. When a
  pin gets another net or another name, a footprint changes, or an entry in
  `[[fab.jlc.accept]]` or `[[fab.jlc.proven]]` does, `make check` asks for `make
  export` and `make assembly` again.

`[[fab.jlc.proven]]` covers how the library draws, numbers and places a part. Its
value, its pin names and the size of its pads are checked all the same. Which pin is
where, a built board proves too, but only while `netlist.csv` calls them as it did:
`pads` stands for the names as well, and when `K` and `A` change places there the entry
is refused. Without names there, nothing says how the part was wired then, and you are
asked to look at the board that was built. So you are, on top of the board, where three
or four pins, each with a name of its own, have them at other pads than with JLCPCB and a
turn brings them together. (Two of one name, a `K` beside a `C` too, and it is a
`pin_name`.)
`[[fab.jlc.correction]]` needs its `rotation` written out, 0 included: it takes
the place of the measured one.

**The export**

- The package remembers the BOM it was made from. Change `bom.csv` afterwards, and
  `make check` asks for an export instead of passing the old lines.
- A `bom_csv` in the folder that the export empties is refused. It was deleted,
  and then missed.
- A test point in `netlist.csv` counts as a part, as in `make config`: mark it
  `dnp`, by its prefix if you like, or list it in `[[fab.jlc.not_assembled]]`.
  Such an entry used to be called stale.
- A part of the BOM whose footprint is marked as kept out of position files is
  refused with the way out. The message was "missing from CPL".
- A value with a `"` in it put the rest of its line one column to the right.
- Nothing is written when the BOM and the board do not agree. The BOM in
  `[fab.jlc]` needs its four columns, and `make config` says so before the route.

**The package** (`validate_gerbers.py`)

- `source.json` lists every file of the package with its sum.

- `copper/nets`: from pad to pad, through every layer and every hole of the
  drill files, each net of `netlist.csv` is one piece and no piece is two nets.
  Two nets that are joined on purpose, or one that is in pieces, go under
  `[[copper.accept]]` with a reason. An entry for one net stands for two pieces;
  `pieces = 3` says three, and with any other number the net fails again. A net
  tie that draws the copper between its pads needs no entry, one whose pads lie
  on each other does. A track over a cut-out or an unplated hole fails too: the
  fab takes that copper away, and so does a pad that such a hole takes a good
  part of. Copper on no net that lies wholly beside the board, a title for one, is
  a note.
- `drill/copper` and `drill/sizes`: every plated hole is in its pad on both
  sides and as large as the IPC-D-356 netlist says, and every pad that wants a
  hole has one.
- `mask/openings`: every pad and fiducial is open in the mask, 40 % of it at
  least, or 20 % where all of its paste falls into the opening: some makers draw
  a chip's metal pad that way. `[[mask.accept]]` is for a pad you mean to cover.
- `paste/openings`: every placed part gets paste, on a fifth of its best pad or
  more. No opening of the stencil covers pads of two nets, and no two of them
  run into each other. A part that gets none because it is soldered by hand or
  pressed in goes in `[[paste.accept]]`. Which parts are placed comes from the
  file `make export` writes for the assembler (`[fab.jlc]`), not from KiCad's
  list of all parts.
- A mask or a stencil that lies beside its pads fails: it was plotted from
  another origin.
- `pours` and `planes`: each `[[zones.pour]]` is there with its net on it, and
  a plane layer has a plane.
- `package/outline`: the outline is closed. A gap that the pen covers is none. A
  line straight across the board, for a V-cut, is one that you announce:
  `[frame] v_cuts` says how many there are. KiCad's DRC calls such a line a
  fault of the outline, which you accept with

  ```toml
  [[drc.accept]]
  kind = "invalid_outline"
  refs = []
  items = ["Segment on Edge.Cuts"]
  reason = "the line across the board is the V-cut that [frame] v_cuts announces"
  ```
- `frame/cutouts`: with `[frame] outline_bbox` or `cutouts` in `board.toml`, the
  board has as many cut-outs as `cutouts` says, and none when it says nothing.
- `package/zip`: the zip holds the files that were checked, each of them once.
  `make export` takes away the zip an older `[fab] name` left; any other you
  delete yourself.
- `drill/mounting-holes`: with `[mounting_holes] positions`, the holes are in
  those places and not only the right number.

**The board**

- DRC and ERC go by what KiCad ships as an error, whatever severity the project
  gives it. One set to Ignore, in the project or by a rule in `.kicad_dru`,
  fails: KiCad does not look for it then, and its report cannot say so. So does
  one that somebody excluded in KiCad. What you mean to keep goes in
  `[[drc.accept]]` or `[[erc.accept]]`.
- Settings that take an error away without that word fail as well: parts that
  may stand on each other (`courtyard_clearance` below 0), pads that may hang on
  one spoke (`min_resolved_spokes` below 2), mask openings of one part that may
  run together, two outputs that may meet (ERC's Pin Conflicts Map).
- A footprint can bring a tick of its own for the last of these openings, *Allow
  bridged solder mask apertures*. Where two of its pads get paste, DRC is asked
  without it, and what it finds goes in `[[drc.accept]]` like the rest. A jumper
  that is closed by hand gets no paste, and keeps its tick.
- A rule in `.kicad_dru` that sets how large the openings of the mask or the
  stencil are (`solder_mask_expansion`, `solder_paste_abs_margin`,
  `solder_paste_rel_margin`) fails. KiCad plots by it, and no check that compares
  the pads sees it. `[build] mask_margin_mm`, `paste_margin_mm` and
  `paste_margin_ratio` are for the board, the margins of a footprint are for one
  part.
- One slip in `.kicad_dru`, such as a length without its unit, and KiCad works
  with none of its rules and does not say so. `make check` does.
- Two holes drilled into each other fail. KiCad ships that as a warning.
- DRC uses the fab's own hole spacing (0.2 mm at JLCPCB) in place of KiCad's
  0.25. A rule in `.kicad_dru` that asks for less than the fab can do fails.
- `make export` fills the pours again, and saves the board if that changed one
  of them. A board that is saved without its pours fails `make check`.
- `check_lands` compares the mask and paste margins of every pad with the
  library's, and those of the board itself with `[build] mask_margin_mm`,
  `paste_margin_mm` and `paste_margin_ratio`. All three are 0 when you write
  nothing, and that is how `make build` always made them. If a script of yours
  sets others, write them there and drop the script.
- New: `[[nets.power.path]]` names a way a large current takes. `power_paths`
  measures the copper along it at its narrowest place, over all layers, round
  every pad and through every via, and fails below 95 % of the width you ask for.
  It ends where a part is soldered: the vias that a footprint has in its thermal
  pad are part of the way. Without one nothing looks at how thin a pour gets.
- `fab_limits` lists holes nearer than 0.4 mm to the board edge. It is a note:
  the fab publishes no limit for that.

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
