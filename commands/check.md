---
description: Validate the schematic, the board and its exported fab package against board.toml. Run after every export, and always before ordering.
---

`make check` runs twelve gates. Each one runs even if an earlier one fails,
and `check` fails at the end if any did. They read different artifacts and
fail differently, so no one of them passing excuses skipping another.

| gate | reads | catches |
| --- | --- | --- |
| `check_config.py --stage board` | board, `board.toml`, `netlist.csv` | a board that is not what the two files say now: a footprint, pad, net or place that differs, a build that did not finish, a snapshot older than its inputs |
| `erc_check.py` | schematic | ERC errors not in `[[erc.accept]]` (level 1) |
| `fix_pad_angles.py --check` | board | pads not at footprint rotation + library angle: the "pads on a rotated part lie along its axis" fault |
| `check_lands.py` | board, footprint library | a pad whose size, shape, layers, drill, position, mask or paste margin is not the library's, and mask or paste margins of the board itself that are not those in `[build]`. DRC cannot see it: a wrong-sized pad breaks no rule |
| `drc_sample.py` | board (a filled **copy**) | DRC ×5: any error not in `[[drc.accept]]`, holes drilled into each other, any unconnected item, any parity issue about connectivity, any GUI exclusion, any of these set to Ignore or let through by another setting of the project or its `.kicad_dru`, a `.kicad_dru` that KiCad did not read, any stale ledger entry (level 2) |
| `check_placement.py` | board | connectors a person can't use, and copper in keepouts |
| `fab_limits.py` | board | the fab's **published** limits (`[fab.limits]`): via, hole, ring, track, slot, and the clearances DRC works with. DRC only knows the project's own rules |
| `critical_nets.py` | board | each `[[route.critical]]` net against the limits of its class |
| `check_seams.py` | board | a net joined only where shapes touch without overlapping. DRC calls it connected; the gerber specification says a reader may not |
| `pour_islands.py` | board | pours cut into pieces, over `[route.islands]` when it sets a limit; a board whose pours are not filled |
| `power_paths.py` | board (as filled) | too little copper along a `[[nets.power.path]]`, all layers and parallel ways together |
| `validate_gerbers.py` | the fab package, as text | what the fab will plot, **held to netlist.csv pin by pin**: each net one piece of copper and no two joined, holes on their pads, mask and paste openings, pours, the outline, the zip against the files beside it (levels 0 and 4 on what ships). Fails if the board has changed since the package was exported: re-export first |

(`make erc`, `make check-lands`, `make drc`, `make check-placement` and `make fab-limits` run
one gate each.)

**Bottom-side parts are never corrected by measurement.** `make assembly`
says where JLC's origin belongs by the pads and which angle would make the
website preview look right, and still fails the part: JLC's preview and its
engineers have read bottom angles differently. Compare the placement picture
JLC sends to confirm after its engineer has programmed the board, not the
upload preview, then record it under `[[fab.jlc.proven]]`.

**A board with `[fab.jlc]` needs `make assembly` first** (it needs the
network). It lays the footprint JLCPCB's library holds for each part number on
ours, compares placement, pads, holes, pin names and the BOM's value, and
writes `build/assembly.json`. `validate_gerbers.py` then fails the package if
that verdict is missing, failed, more than `[fab.jlc] stock_max_age_days` old,
or was written for a different BOM/CPL or for other pads, holes and pin names
than the package has. It fails one whose `bom.csv` changed since the export,
too. Too few parts in stock is said and fails nothing.

If a placement fails, `make assembly WRITE=1` measures the corrections, writes
them to `[fab.jlc] corrections_file` and re-exports. Don't answer a failed
placement by editing the number until it passes: a placement that hardware
has proven goes under `[[fab.jlc.proven]]` with the part number, the code of its
footprint and of the pin at each pad (the check prints it) and the order that
proved it, and anything else is the library telling you something.

`polarity` is a question for a person: `netlist.csv` or JLC's library does not
name the ends, and neither pad numbers nor unequal pads say which is which. The
message says what has to be so, "its K is at our pad 1 and its A is at our pad 2",
and where to look. Accept the finding when it is so.

- **Two ends** are told apart by the mark (band, dot, `+`) in JLC's preview of the
  part as the CPL has it now. Look in the maker's drawing which end has it: with some
  LEDs it is the anode. A part with **more pins** has its mark at one of them, and
  makers count the others either way round: hold every pin in the drawing to
  `netlist.csv`, and don't stop at the mark.
- When it is not so, never look for a turn that passes: put another of the turns that
  the message names in `[[fab.jlc.correction]]`, export, and look again. Where there
  is only one, or none is right, the footprint or `netlist.csv` is wrong.
- Where the message says that `netlist.csv` does not name the ends, name them there
  first (PinName, `A` and `K` or `+` and `-`): at each pad the end that belongs on its
  net. Don't go by the numbers in a drawing or in JLC's library: 1 is the `K` of one
  part and the `A` of the next. Then the names are compared, or one entry does for all
  the parts of that number.
- What the message tells by JLC's names is a hint. Its library may have two of them
  changed over, and nothing here can tell. Don't answer by the hint. Look at the mark and
  in the maker's drawing, and ask of each pad whether the pin there belongs on its net: the
  schematic says that. Where the drawing says otherwise than the hint, look twice, and put
  it in the reason.
- Where both sides have names and these stand at different pads, look first whether it is
  the part you meant. A sister of it may have its pins turned round, and turned round it
  lies right by the nets: the maker's drawing for that part number says which it is, and
  no preview. With the right part often nobody is wrong, and JLC only counts from another
  end than our footprint. So never change a name in `netlist.csv` because a drawing has it
  at another number. It is wrong only where it stands on a net that belongs to another
  pin: the schematic says that.
- A part that goes on one way only is asked about once the CPL has that turn, which
  `make assembly WRITE=1` sees to: the preview shows what the CPL says.

The other findings (`pinout`, `numbering`, `pin_name`, `package`, `value`,
`lands`, `holes`) nearly always mean a wrong part number. Open the part's
drawing before you write a `[[fab.jlc.accept]]` entry, and put what it says in
the reason. The kind and the code for the entry stand in brackets behind the
finding. When a finding comes back although it has an entry, something is not as
it was: look at the part again before you change the code.

Once a `pin_name` is accepted, the part goes by its pad numbers. Accept it where
JLC has a name wrong, but not because JLC counts the pins from another corner: by
its numbers the part would lie the wrong way round. Give the footprint and
`netlist.csv` JLC's numbers then. A part with a `[[fab.jlc.proven]]` entry keeps the
turn that was built, and there the entry for its names is all it needs.

- **`check_placement.py`** reads the BOARD through pcbnew and can name what
  it found (`R12 pad 2`, `via GND at 41.20,18.05`). For every
  `[[connectors]]` part it checks:
  - **which way it actually faces.** This is derived from its rotation by
    fitting the part's pads to the library footprint, then comparing the
    footprint's datasheet opening (`[connector_footprints]`) with the
    declared face. A connector rotated 180° at the right edge passes every
    clearance test while its opening points into the board.
  - **whether its mating face reaches the outline,** and whether the
    corridor the plug and cable need is clear. Mounting holes count at the
    screw head's size.
  - **for vertical and stacking headers,** whether an access ring on the
    mating side is clear.
  - **whether every connector-looking ref (J/P/CN/USB) is declared** at all.
- **`validate_gerbers.py`** reads the exported bytes as text, with no
  dependencies and no KiCad. It cannot name anything beyond apertures and
  flashes, but those are the bytes the fab will plot.

A PASS on the board and a FAIL on the package means the **export** moved
something. That case is why both exist.

Report every line. Then:

- **Any FAIL:** fix it in the pipeline, never in the board file. Re-run the
  build, re-export, re-check. A fix made by hand is wiped by the next
  rebuild. A connector failure is usually a floorplan fix
  (`[[floorplan.place]]`), not a routing one.
- **A ledger entry (`[[drc.accept]]`, `[[erc.accept]]`, `accept_blockers`)
  is a claim, and it needs a reason a reviewer would accept.** Never add one
  just to turn a gate green. If you can't write down why the violation is
  fine, it isn't.
- **Any SKIP:** that is a check nobody wrote. Say so plainly. A rule you
  never configured is not a rule that passed.
- **Warnings** (DRC silk, parity lib-nickname mismatches, ERC footprint
  links) are printed but don't gate. Read them anyway. Don't wave off a
  warning because a gate stayed green.
- **All PASS:** good, and still not evidence the board works. Done and clean
  and fabricated isn't the same as working.

Then look at the board: `make render` writes one PNG per copper layer to
`review/`. Read them. That's level 3, and it's the one to trust least,
because you'll see what the build was supposed to do. Look for what it did.

If the user found something by hand that the checker missed, add it to
`board.toml` now, while you know what it was. That is how this file earns its
keep.
