# rev-<N> plan

**Status:** draft | in build | ordered
**Date:**

## Scope
What this revision is for, in one paragraph.

## Defect it fixes
If this is a respin: what was wrong with the last one, how it was found, and
the change that addresses it. If a checker missed it, note the rule added to
`board.toml` so it can't be missed again.

## Requirements
From firmware where it exists, every line citing file and line number.
Mark `ASSUMED` where there is no firmware yet.

| # | Requirement | Source |
| - | ----------- | ------ |

## Parts
| RefDes | Part | Price | Stock | Lead | Why | Datasheet |
| ------ | ---- | ----- | ----- | ---- | --- | --------- |

Rejected alternatives and why:

## Capacity math
- Data rate vs storage:
- Current vs trace width (IPC-2221, __ oz copper):
- Dissipation vs package:
- Battery capacity vs average draw:

Numbers that changed from the last revision, and why:

## Gates — all must pass before ordering
- [ ] Schematic round-trip diff clean against `netlist.csv`
- [ ] ERC clean (`erc_check.py`)
- [ ] Pad angles verified (`fix_pad_angles.py --check`)
- [ ] DRC run 5+ times, comparing which violations appear (`drc_sample.py`, with schematic parity)
- [ ] `check_placement` PASS (connectors oriented and clear, keepouts clear)
- [ ] `validate_gerbers` PASS (including IPC-D-356 netlist parity against `netlist.csv`)
- [ ] Every part in stock, re-verified at order time
- [ ] Ordered files committed byte-for-byte
- [ ] (board-specific gates here)
