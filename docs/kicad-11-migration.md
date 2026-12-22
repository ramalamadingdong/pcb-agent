# KiCad 11 and the end of the SWIG bindings

*Measured on 2026-12-22 against the `kicad/kicad:11.0.0-rc1` image. This
replaces the note of 2026-08-30, which was written from the developer docs
before headless mode existed.*

## What changed

| | KiCad 10 (what we pin) | KiCad 11.0.0-rc1 |
| --- | --- | --- |
| `import pcbnew` | works | **gone**: `ModuleNotFoundError` |
| IPC API without a window | no, needs the GUI running | `kicad-cli api-server board.kicad_pcb` |
| Specctra DSN export | `pcbnew.ExportSpecctraDSN` only | `kicad-cli pcb export specctra` |
| Specctra SES import | `pcbnew.ImportSpecctraSES` | not in `kicad-cli`, not in the API client |
| Board for an older KiCad | no | `kicad-cli pcb downgrade` |

Tried on a copy of the example board with `kicad-python` 0.9.3 and no
display: open the board, read footprints, pads, tracks, vias, zones, filled
polygons and a pad's outline as a polygon, add a track, refill the zones,
save, save as. All of it worked. The DSN export wrote a file; it has not
been routed.

**Not tried:** speed on a large board, whether DRC gives the same verdicts
as KiCad 10, flipping a part, groups, rule areas, and anything on 11.0 final.

## What depends on SWIG here

26 scripts import `pcbnew`, through about 60 of its names. They are not
equally hard to move:

| | passes | what it takes |
| --- | --- | --- |
| Already free of it | the gerber checker, assembly check, everything on `_boardtext.py` or `kicad-tools`, every `kicad-cli` call | nothing |
| Read the board only | check_escapes, check_lands, check_placement, critical_nets, fab_limits, pour_islands, routability, score_route, the renders | swap how the board is read |
| Small edits | fiducials, keepouts, zones, pad angles, flip, silk, cleanup | swap reading and writing |
| Router exchange | export_dsn, import_ses | DSN from `kicad-cli`; SES needs our own importer |
| Geometry | finish_routes, post_route_fix | these ask KiCad for exact shape-to-shape collisions, which the API does not offer. They need geometry of our own |

## Plan

1. **Now: stay on the pinned KiCad 10 image.** It keeps working whatever
   KiCad 11 removes. KiCad 11 opens the boards it makes.
2. **Stop adding to the problem.** A new pass that only reads the board
   does not import `pcbnew` when `_boardtext.py` can answer.
3. **After 11.0 is final, move the read-only passes first**, behind one
   module that answers "pads, tracks, vias, zones" and has two backends.
   Run both on the same board: any difference is a bug in one of them, and
   nothing can be damaged by a pass that only reads.
4. **Then write the SES importer.** It is wires and vias in a text format,
   it is testable against KiCad 10's own importer, and it is the one piece
   KiCad 11 has no replacement for.
5. **Then the passes that edit, `finish_routes` and `post_route_fix` last.**
   Both are one very long function today. Splitting the geometry out of
   them is worth doing anyway and is most of this step.
6. **Switch the pin** when the example routes and passes every gate on 11,
   and a dense board does no worse than on 10.

Until step 6 the container stays on 10. The trigger to hurry is a KiCad 11
feature we need, or a KiCad 10 bug nobody will fix; the removal alone is not.
