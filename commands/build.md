---
description: Build the board from netlist.csv — schematic, PCB, placement, zones, fanout, silk. Run after any netlist change.
---

Run `make build` (pass `BOARD_DIR=path/to/board` for a board other than the
example).

Before you start, confirm `make doctor` (or `python3 scripts/doctor.py`) exits
clean. A missing `pcbnew` or the wrong KiCad fails in ways that look like
design problems.

The build starts with `make config`, which you can also run by itself while
you write `board.toml`. It takes a second and needs no board: every part, net,
pad, layer and file named in `board.toml` must exist, a net must join two pins
or be a spare contact of a connector, and the fab must be able to make every
size. It lists what is wrong with the name you probably meant. Fix the file.
Every setting there is, is in `docs/settings.md`. Read its notes as well: the
spare contacts are listed there, and a net you know among them is a slip.

Watch for three things and stop if you see any of them:

- **The round-trip check failing.** KiCad reads the generated schematic back,
  and every pin must be on the net `netlist.csv` gives it. This is the check
  that catches a label a fraction of a millimetre off a pin — a schematic that
  looks perfect and carries no net. The board is held to `netlist.csv` the same
  way, pad by pad.
- **An empty net table** after any board write. Every write pass runs
  `_lib.assert_net_table`, which verifies the top-level net table is non-empty
  on both KiCad 9 (`(net N "name")`) and KiCad 10 (`(net N ...)` / pad nets).
  If it is ever stripped, the router reports "nets to route: 0" and does
  nothing, with no error anywhere.
- **Collapsed pads** after the optimiser. If both pads of a two-pad passive
  sit at the same coordinate, `repair_pads` didn't run or didn't restore
  rotation.

`make build` ends with the board as `pre_route.kicad_pcb`, the snapshot that
`make route` starts from, and `pre_route.inputs.json` beside it: what the build
was made from. Edit `board.toml`, `netlist.csv`, or a footprint, symbol or
script of the board's own after that and `make route`, `make export` and `make
check` stop until you build again. Commit both files. Do not route in this
step.

If something is wrong with the board, fix `netlist.csv`, `board.toml`, or a
pass and rebuild. Never edit the board file. The next rebuild wipes it.
