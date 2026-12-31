# What each part of the repo does

- **`scripts/validate_gerbers.py`**: the level-4 checker. Reads exported
  gerbers and drill files as text, and follows the copper from pad to pad. No
  dependencies, no install, doesn't need KiCad. [gerber-checker.md](gerber-checker.md) says which
  packages it reads.
- **`scripts/build/check_placement.py`**: the board-level checker, and the
  other half of `make check`. Two things the gerber checker structurally
  cannot see: whether every `[[connectors]]` part can actually be **plugged
  into** (mating face reaches the outline, corridor for plug and cable clear, with
  mounting holes inflated to the *screw head*, which is the thing actually in
  the way and which no courtyard in the file describes), and copper in a
  keepout named by object (`R12 pad 2`, `via GND at 41.20,18.05`) instead of
  by aperture. Runs in about a second off the board file, so a floorplan
  mistake surfaces while the floorplan is still what you are editing, not
  fifteen minutes later in the fab package.
- **`scripts/build/drc_sample.py`, `erc_check.py`**: levels 1 and 2 as
  gates, not reports. DRC runs 5×, and anything unexplained in any run fails.
  The explanations live in `board.toml` as `[[drc.accept]]` entries, each
  with its reason. An entry that stops matching fails too, and so does an
  error the project sets to Ignore. Connectivity parity (the board's nets
  against the schematic) is gated even though KiCad ships it as a warning.
- **`scripts/build/power_paths.py`**: how much copper a large current finds
  between two parts, over all layers together, at the narrowest place. A pour
  has no width that a rule could check.
- **`check_netlist`** in `validate_gerbers.py`: level 0 on what ships. The
  export includes an IPC-D-356 netlist (the file a fab's electrical test
  probes against), and the checker holds it to `netlist.csv` pin by pin.
- **`scripts/build/render_review.py`** (`make render`): a PNG per copper layer
  with the ratsnest in red and completion-pass copper in orange, for level 3
  and `/improve-placement`. **`score_route.py`** (`make score`): one
  comparable score for a routed board, measured, never read from the
  router's log.
- **`scripts/build/score_placement.py`** (`make score-placement`): a
  routability score for a PLACEMENT, off the board file as text: ratsnest
  length, ratsnest crossings, bypass-cap distance. One second, no KiCad, no
  router, with a picture that marks every crossing. A proxy, for screening a
  floorplan edit before paying for a build and a route.
  **`autoplace.py`** (`make autoplace`): places the free parts by their nets
  instead of by courtyard conflicts, and writes `floorplan.auto.toml`. On
  the example with every part but the connectors released it takes the
  ratsnest from 84 crossings to 22 in six seconds. **That is the proxy's
  number. No autoplaced board has been routed yet**, and `make build route score`
  is the measurement.
- **`scripts/doctor.py`**: environment preflight.
- **`CLAUDE.md`**: the rules. This is what keeps an agent from undoing the
  work: don't edit board files, fixes go in the pipeline, every pass
  idempotent, don't trust a tool's self-report, get the document.
- **`commands/`**: the six slash commands.
- **`templates/`**: `netlist.csv` schema and a commented `board.toml`.

- **`scripts/build/`**: the build passes, ported from the pipeline that shipped
  real boards. They encode specific tool behaviour, and the comments explain why
  each guard exists: `repair_pads` restoring rotation as well as position, the
  net-table assertion after every board write, the four-spacing fanout check,
  `silk_finish` repositioning every refdes.
