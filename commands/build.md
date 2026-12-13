---
description: Build the board from netlist.csv — schematic, PCB, placement, zones, fanout, silk. Run after any netlist change.
---

Run `make build` (pass `BOARD_DIR=path/to/board` for a board other than the
example).

Before you start, confirm `make doctor` (or `python3 scripts/doctor.py`) exits
clean. A missing `pcbnew` or the wrong KiCad fails in ways that look like
design problems.

Watch for three things and stop if you see any of them:

- **The round-trip check failing.** Every net in `netlist.csv` must come back
  out of the generated schematic. This is the check that catches a label a
  fraction of a millimetre off a pin — a schematic that looks perfect and
  carries no net.
- **An empty net table** after any board write. Every write pass runs
  `_lib.assert_net_table`, which verifies the top-level net table is non-empty
  on both KiCad 9 (`(net N "name")`) and KiCad 10 (`(net N ...)` / pad nets).
  If it is ever stripped, the router reports "nets to route: 0" and does
  nothing, with no error anywhere.
- **Collapsed pads** after the optimiser. If both pads of a two-pad passive
  sit at the same coordinate, `repair_pads` didn't run or didn't restore
  rotation.

`make build` snapshots the finished board to `build/pre_route.kicad_pcb` for
`make route`. Do not route in this step.

If something is wrong with the board, fix `netlist.csv`, `board.toml`, or a
pass and rebuild. Never edit the board file. The next rebuild wipes it.
