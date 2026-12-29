# pcb-agent

Design a circuit board end to end with an agent. Parts, netlist, placement,
routing, gerbers a fab will build. You review, it does the work.

<p align="center">
  <img src="examples/unoq-power-shield/img/board-iso.png" width="520"
       alt="3D render of the example board: a UNO Q power and I/O shield, 49 components on four layers">
</p>

<p align="center"><em>The example board —
<a href="examples/unoq-power-shield">examples/unoq-power-shield</a>, 49 components
on four layers, routed to 0 unconnected and 0 clearance violations. A KiCad render
of the design files in this repo; <strong>no physical board has been
fabricated</strong>.</em></p>

The method: **the design lives in a CSV, not in KiCad.** One row per pin.
Scripts build the schematic and the board from it. Nothing in the KiCad files
is edited by hand — to change the circuit you edit a row and rebuild. Then
five levels of checking, the last of which parses the exported gerbers,
because the gerbers are what the factory builds.

Written up in full at
[mouro.ai/blog/pcb-design-with-ai](https://mouro.ai/blog/pcb-design-with-ai/)
— why the CSV is the source of truth, the tool behaviour each pass exists
to survive, and what the example board cost to finish.

**New here? [docs/end-to-end.md](docs/end-to-end.md)** is the whole path in
one page: install, prove the toolchain on the example, then your own board
from an idea to a fab package.

## Status: two boards built and working, the example still unbuilt

Two boards made this way have come back from the fab and work:

- **A compact four-layer board**, built by the pipeline these
  passes were ported from, brought up and running firmware.
- **A denser four-layer board**, built with this pipeline and finished
  natively in KiCad.

That is two designs, not a guarantee: both had a person reading every gate
and doing the bring-up. What has **not** been built is this repo's own
example board, and the newest passes (`autoplace`, `score_placement`) have
not yet been through a route, let alone a fab.

### The example board

The build passes are in `scripts/build/` and the whole pipeline runs end to
end against the example board: netlist → schematic (clean round-trip diff) →
board → netclasses → floorplan → holes → zones/fanout → freerouting →
completion → fab export → checker. The example passes every pre-order gate
(see the rebuilt measurements below), but **no physical board has been
fabricated yet**. Until one comes back and powers on, treat
`examples/unoq-power-shield` as a pipeline exercise, not a verified
reference design. (The "no physical board" here is about this example, not
about the pipeline: see the two boards above.)

**2026-09-30: three defects found and fixed, example rebuilt.** New gates
caught three real defects that the earlier gates had passed:

- **J4 (Qwiic) was rotated 180°.** Its socket opened into the board.
  `check_placement` now derives which way a connector faces from its
  rotation. J4 is at 0° now.
- **16 pads on eight rotated passives lay along the part axis.**
  `fix_pad_angles --check` now gates on it.
- **`finish_routes` laid redundant copper on already-routed nets.** Its
  connectivity model never joined a segment's two ends. That is fixed, and
  roughly 200 redundant segments and 69 vias are gone.

**2026-12-29: do not order it as it is here.** The pads of its inductor are
half as long as the maker's drawing asks for. It had been misread. `make
assembly` says so and refuses the board, and a corrected one follows. The
numbers below are those of 2026-09-30.

The example was rebuilt from `netlist.csv` in the pinned container.
`make check` passes every gate:

- ERC: 0 errors.
- Pad angles: all correct.
- DRC ×5: 13 errors, all in the `[[drc.accept]]` ledger with reasons, 0
  unconnected, 0 dangling vias, identical in every run.
- `check_placement`: 11/0.
- `validate_gerbers`: 16/0, including `package/source`, `frame/origin`
  within 0.000 mm, and the IPC-D-356 netlist against `netlist.csv`
  (159/159 pins).

It is still **unfabricated**. See `rev-1-plan.md` for what remains at order
time.

If you want only the fab-output checker, it stands alone with no dependencies
at [gerber-check](https://github.com/ramalamadingdong/gerber-check).

Platform honesty: developed and verified on Linux (WSL) — the container
path, the clean-box doctor advice, and the whole pipeline. **macOS is
untested**: `doctor.py`'s KiCad.app python path was written from
documentation, not a Mac, and is the most likely thing to be wrong. If you
hit it, an issue with your `doctor.py` output is gold.

## Setup

```bash
git clone https://github.com/ramalamadingdong/pcb-agent && cd pcb-agent
python3 scripts/doctor.py
```

The doctor names every missing piece and the fix for your OS. Five things have
to line up — KiCad (9 or 10, **matching the major your boards use**: a KiCad 9
pcbnew returns None loading a KiCad 10 board, no error), KiCad's bundled
Python, a JVM matching your Freerouting, the Freerouting jar, and `uv` — and
each fails in a way that wastes an afternoon if you don't know what you're
looking at.

### Or: the container

The headless stages run in a container instead, so KiCad, Java and
Freerouting never need installing by hand:

```bash
make setup     # builds the pcb-agent image; fetches the pinned Freerouting
               # jar to tools/ for native runs, checksum-verified
make doctor    # reports what the container satisfies
make build route export assembly check
              # run in-container automatically when the image exists
              # (BOARD_DIR picks the board; assembly needs the network)
```

`./run.sh <cmd>` runs any command in the container with the repo mounted at
/work, as your uid/gid. You still install KiCad natively to *look* at the
board — the container has no GUI (the one X11 artifact inside is xvfb, a
virtual framebuffer that exists solely because Freerouting 1.9.0 asks for a
screen size it never uses). The base image is digest-pinned (`KICAD_BASE` in
the Makefile) and must match your native KiCad major; the doctor warns on
drift. kicad/kicad images are linux/amd64 — Apple Silicon runs them under
emulation.

Then, in Claude Code:

```
/plugin marketplace add aklofas/kicad-happy
/plugin install kicad-happy@kicad-happy
```

Eleven KiCad skills by Andrew Klofas — datasheet extraction, EMC, SPICE,
sourcing from DigiKey, Mouser, LCSC and element14, fab prep for JLCPCB and
PCBWay. MIT. This is the install that matters most.

## Use

```
/new-board     an idea, interviewed into a cited plan and a netlist.csv
/build         netlist.csv -> schematic -> board -> placement -> zones -> silk
/route         snapshot -> Freerouting -> DRC x5 -> gerbers
/check         ERC, pad angles, DRC x5, placement, and the fab package, all gated
/improve-placement   look at where routing got stuck, try floorplan edits,
               keep only what a rebuild + re-route measures as better
/doctor        is this machine able to run any of it
```

`/new-board` stops twice for your sign-off: once after the interview, once
before it writes the netlist. Those stops are the safety story. An
idea-to-board prompt with no stops will produce sixty confident rows of
hallucinated pin numbers and you won't find out until the boards arrive.

The whole path, install to fab package:
[docs/end-to-end.md](docs/end-to-end.md). From netlist to fab package for
your own design, in more detail:
[docs/your-own-board.md](docs/your-own-board.md) — the board.toml sections,
the placement loop, and the traps this repo already paid for. Every setting
with its default: [docs/settings.md](docs/settings.md). After pulling a newer
version, run `make config` on your board and read
[docs/upgrading.md](docs/upgrading.md).

[docs/build-lessons.md](docs/build-lessons.md) — five lessons from a dense
four-layer build, and what the pipeline does about each: assembly files as a
gated output, checks against the fab's own data, one rule set for the router,
the finishers and the gates, the retry ladder, and per-board evidence.

## What's here and what isn't

Working now:

- **`scripts/validate_gerbers.py`** — the level-4 checker. Reads exported
  gerbers and drill files as text, and follows the copper from pad to pad. No
  dependencies, no install, doesn't need KiCad. See below for which packages
  it reads.
- **`scripts/build/check_placement.py`** — the board-level checker, and the
  other half of `make check`. Two things the gerber checker structurally
  cannot see: whether every `[[connectors]]` part can actually be **plugged
  into** (mating face reaches the outline, corridor for plug and cable clear —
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
  number. No autoplaced board has been routed yet**; `make build route score`
  is the measurement.
- **`scripts/doctor.py`**: environment preflight.
- **`CLAUDE.md`** — the rules. This is what keeps an agent from undoing the
  work: don't edit board files, fixes go in the pipeline, every pass
  idempotent, don't trust a tool's self-report, get the document.
- **`commands/`**: the six slash commands.
- **`templates/`** — `netlist.csv` schema and a commented `board.toml`.

Also here now:

- **`scripts/build/`** — the build passes, ported from the pipeline that
  shipped real boards. They encode specific tool behaviour discovered by
  getting boards back broken — `repair_pads` restoring rotation as well as
  position, the net-table assertion after every board write, the
  four-spacing fanout check, `silk_finish` repositioning every refdes —
  with the comments explaining why each guard exists.

Not here yet:

- **An example board that has been powered on.** `examples/unoq-power-shield`
  has a cited plan and netlist, but until one is built and brought up it is a
  reference design nobody has verified.

## The gerber checker on its own

Useful even if you never adopt the rest:

```bash
python3 scripts/validate_gerbers.py --init      # writes board.toml
python3 scripts/validate_gerbers.py ./fab/
```

Catches what passes ERC, passes DRC, passes every fab export, and still ships
a broken board:

| Check | Why nothing else sees it |
| --- | --- |
| A net in two pieces, or two nets in one | DRC proved the board, not the files. A pour that was never filled, a missing layer or a drill file from another export break it after DRC. |
| Holes that are not in their pads | The drill file is a separate file. Nothing in it says which gerbers it belongs to. |
| Pads under solder mask, parts without paste | The copper is right, and that is all the other checks look at. |
| A zip that is not the files you checked | The zip is what you upload. |
| Signal traces on a layer you declared a plane | DRC doesn't know it's a plane. Breaks the reference for anything routed over it. |
| Power nets at default trace width | Generated netclass patterns (`VCC*`, `VDD*`, `+*V`) match none of the usual net names. Nothing errors, the traces just come out thin. |
| Missing mounting holes | Not netlist objects. Nothing emits them unless you write the pass. |
| Silkscreen past the board outline | The fab clips it. Boards print bare. |
| Fiducials missing, collinear, or in a keepout | Keepout rules ban pours, tracks and vias — not pads. |
| Too few thermal vias under an exposed pad | No rule covers "enough". |
| RF trace over budget | Nothing measures it. |

Rules you don't configure report `SKIP`, not `PASS`. A check you haven't
written isn't a check that passed.

Export with X2 attributes on — net names and fiducial tags ride in those, and
without them the net-aware checks need an IPC-D-356 netlist beside the gerbers
or report `SKIP`.

It reads packages from other tools too. A layer is known by KiCad's or Eagle's
file names, by the X2 `.FileFunction` attribute, or by the extension (`.gtl`,
`.gbl`, `.g1`); a file it cannot place is listed. Drill files are Excellon or
X2. Copper drawn with clear polarity (a plane with its clearances rubbed out of
it) is not followed, and says so.

## Scope

This gets you to a package a fab will build and a written reason behind every
choice in it. Respins in hours instead of days, because the fixes are in code.

It doesn't replace bring-up. Done and clean and fabricated isn't the same as
working.

## Credit

- [kicad-happy](https://github.com/aklofas/kicad-happy) — Andrew Klofas, MIT
- [kicad-tools](https://github.com/rjwalters/kicad-tools) — RJ Walters, MIT
- [Freerouting](https://github.com/freerouting/freerouting)
- [KiCad-AI-Assistant](https://github.com/paul356/KiCad-AI-Assistant) (MIT,
  © 2025 Lama Al Rajih): `render_review.py`'s per-layer panels and MST
  ratsnest follow the approach of its board renderer. The ideas are
  borrowed; no code was copied.
- [KiCad](https://www.kicad.org/)

GPL-3.0 — the build passes import `pcbnew`, which is GPL-3.0, and now that
they've landed the repo follows.
[gerber-check](https://github.com/ramalamadingdong/gerber-check) is pure
stdlib text parsing, links nothing, and stays MIT.
