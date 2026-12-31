# The gerber checker on its own

You do not have to adopt any of the rest to use the gerber checker. It is
one Python file (3.11 or newer) with no dependencies, and it does not need KiCad:

```bash
git clone https://github.com/ramalamadingdong/pcb-agent && cd pcb-agent
python3 scripts/validate_gerbers.py --init      # writes a starter board.toml
python3 scripts/validate_gerbers.py path/to/your/gerbers/
```

The starter `board.toml` is a guess at a four-layer board, so edit it to say
what yours is supposed to be. The example's package takes about a third of a second.

Catches what passes ERC, passes DRC, passes every fab export, and still ships
a broken board:

| Check | Why nothing else sees it |
| --- | --- |
| A net in two pieces, or two nets in one | DRC proved the board, not the files. A pour that was never filled, a missing layer or a drill file from another export break it after DRC. |
| Holes that are not in their pads | The drill file is a separate file. Nothing in it says which gerbers it belongs to. |
| Pads under solder mask, parts without paste | The copper is right, and that is all the other checks look at. |
| A zip that is not the files you checked | The zip is what you upload. |
| Signal traces on a layer you declared a plane | DRC doesn't know it's a plane. It breaks the reference for anything routed over it. |
| Power nets at default trace width | Generated netclass patterns (`VCC*`, `VDD*`, `+*V`) match none of the usual net names. Nothing errors, the traces just come out thin. |
| Missing mounting holes | Not netlist objects. Nothing emits them unless you write the pass. |
| Silkscreen past the board outline | The fab clips it. Boards print bare. |
| Fiducials missing, collinear, or in a keepout | Keepout rules ban pours, tracks and vias, but not pads. |
| Too few thermal vias under an exposed pad | No rule covers "enough". |
| RF trace over budget | Nothing measures it. |

Rules you don't configure report `SKIP`, not `PASS`. A check you haven't
written isn't a check that passed.

Export with X2 attributes on. Net names and fiducial tags ride in those, and
without them the net-aware checks need an IPC-D-356 netlist beside the gerbers
or report `SKIP`.

It reads packages from other tools too. A layer is known by KiCad's or Eagle's
file names, by the X2 `.FileFunction` attribute, or by the extension (`.gtl`,
`.gbl`, `.g1`), and a file it cannot place is listed. Drill files are Excellon or
X2. Copper drawn with clear polarity (a plane with its clearances rubbed out of
it) is not followed, and says so.

If this checker is all you want, it also has its own repo under MIT:
[gerber-check](https://github.com/ramalamadingdong/gerber-check).
