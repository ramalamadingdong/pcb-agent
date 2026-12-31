# pcb-agent

[![test](https://github.com/ramalamadingdong/pcb-agent/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/ramalamadingdong/pcb-agent/actions/workflows/test.yml)
[![License: GPL-3.0](https://img.shields.io/badge/license-GPL--3.0-blue)](LICENSE)
![KiCad 10](https://img.shields.io/badge/KiCad-10-314cb0)

Design a circuit board end to end with an agent. Parts, netlist, placement,
routing, gerbers a fab will build. You review, it does the work.

You get a normal KiCad project, so you can open it, measure it and argue with
it like any other board.

<p align="center">
  <img src="examples/unoq-power-shield/img/board-iso.png" width="520"
       alt="3D render of the example board: a UNO Q power and I/O shield, 49 components on four layers">
</p>

<p align="center"><em>The example board,
<a href="examples/unoq-power-shield">examples/unoq-power-shield</a>: 49 components
on four layers, routed to 0 unconnected and 0 clearance violations. This is a KiCad
render. <strong>Nobody has built this one yet</strong>
(<a href="#status">read this first</a>).</em></p>

## How it works

**The design lives in a CSV, not in KiCad.** One row per pin, with the datasheet
it came from. Scripts build the schematic and the board from it, so to change the
circuit you edit a row and rebuild.

```mermaid
flowchart LR
    A["netlist.csv<br>board.toml"] --> B["schematic<br>and board"]
    B --> C["placement,<br>pours, fanout"]
    C --> D["critical nets,<br>then Freerouting"]
    D --> E["gerbers, drill,<br>BOM, CPL"]
    E --> F{"checks"}
    F -- "all pass" --> G["you review<br>and order"]
    F -- "a fail" --> A
```

- **Critical nets are not left to the autorouter.** A switch node, a feedback node
  or an antenna feed gets its own limits, is laid first, and is measured again on
  the gerbers.
- **DRC runs five times, and every error left needs a written reason.**
- **Parts are held to the fab's own data.** Footprint, rotation, pin names and
  stock are compared with what JLCPCB lists for each part number.
- **The last check reads the gerbers,** because the gerbers are what the factory
  builds.

<p align="center">
  <img src="examples/unoq-power-shield/img/copper-layers.png" width="100%"
       alt="The four copper layers of the example board side by side: front copper with signals and power pours, a ground plane, a power plane, and back copper with signals">
</p>

<p align="center"><em>The example's four copper layers, plotted from the board
file in this repo. The empty corner is the keepout for the UNO Q's Wi-Fi
antenna.</em></p>

The reasons behind all of this are in
[my write-up](https://mouro.ai/blog/pcb-design-with-ai/).

## Check a board you already have

You can use the gerber checker without the rest. It needs Python 3.11 and nothing
else, not even KiCad:

```bash
git clone https://github.com/ramalamadingdong/pcb-agent && cd pcb-agent
python3 scripts/validate_gerbers.py --init      # writes a starter board.toml, edit it
python3 scripts/validate_gerbers.py path/to/your/gerbers/
```

It finds nets in two pieces, holes that miss their pads, signals on a plane layer,
thin power traces and more ([the full list](docs/gerber-checker.md)).

## Design a board

You need Docker and Claude Code. In the clone:

```bash
make setup                      # KiCad, Java and Freerouting, pinned, in a container
make build && make route        # build and route the example
```

Then, in Claude Code, install the KiCad skills by Andrew Klofas. They let the agent
read datasheets and find parts:

```
/plugin marketplace add aklofas/kicad-happy
/plugin install kicad-happy@kicad-happy
```

And start your own board with `/new-board`. It interviews you, and it stops twice
for your sign-off before it writes the netlist. After that come `/build`, `/route`
and `/check`. The whole path is in [docs/end-to-end.md](docs/end-to-end.md).

The example routes in about a minute. However, getting it to that point took about
19 rounds of placement and routing, so budget for that on your own board.

## Status

**Two boards made this way have come back from the fab and work.** Both had a
person reading every gate and doing the bring-up. (I have built 12 boards with
other agents and in the past.)

**The example board has not been built or powered on.** It passes every check here,
but that is not the same as working. If you want to order it, read
[what to look at first](examples/unoq-power-shield/README.md#before-you-order-it).

Tested on Linux and WSL. macOS is untested, so if you try it, please open an issue
with the output of `python3 scripts/doctor.py`.

This gets you to a package a fab will build. It does not replace bring-up.

## Docs

| Read | For |
| --- | --- |
| [end-to-end.md](docs/end-to-end.md) | the whole path, from nothing installed to a fab package |
| [your-own-board.md](docs/your-own-board.md) | your own design, and the traps this repo already paid for |
| [settings.md](docs/settings.md) | every setting with its default |
| [gerber-checker.md](docs/gerber-checker.md) | what the gerber checker catches and which files it reads |
| [whats-in-here.md](docs/whats-in-here.md) | what each script does |
| [build-lessons.md](docs/build-lessons.md) | five lessons from a dense four-layer build |
| [upgrading.md](docs/upgrading.md) | after you pull a newer version |
| [kicad-11-migration.md](docs/kicad-11-migration.md) | what KiCad 11 changes for this |

## Credit

- [kicad-happy](https://github.com/aklofas/kicad-happy), Andrew Klofas, MIT
- [kicad-tools](https://github.com/rjwalters/kicad-tools), RJ Walters, MIT
- [Freerouting](https://github.com/freerouting/freerouting)
- [KiCad-AI-Assistant](https://github.com/paul356/KiCad-AI-Assistant) (MIT,
  © 2025 Lama Al Rajih): `render_review.py`'s per-layer panels and MST
  ratsnest follow the approach of its board renderer. The ideas are
  borrowed, no code was copied.
- [KiCad](https://www.kicad.org/)

The repo is GPL-3.0 because the build passes import `pcbnew`, which is GPL-3.0.
[gerber-check](https://github.com/ramalamadingdong/gerber-check) is pure
stdlib text parsing, links nothing, and stays MIT.
