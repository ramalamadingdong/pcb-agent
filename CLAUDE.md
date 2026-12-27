# Working on this board

Read this before touching anything. These rules exist because each one cost a
board or a week.

## The shape of the thing

`netlist.csv` is the source of truth. One row per pin, every pin of every IC.
The KiCad project is a **build output**. To change the circuit, edit a row and
rebuild.

```
netlist.csv  ->  build  ->  board  ->  snapshot  ->  route  ->  gerbers  ->  check
```

## Hard rules

**Never edit KiCad files by hand, and never ask the agent to.** They're
s-expressions full of coordinates. Editing them is working on geometry you
can't see, in a format where being slightly wrong looks exactly like being
right. Nothing errors out. You just get a broken board.

**Fixes go in the pipeline, never in the board file.** After routing there are
always connectivity problems the router can't sort out — isolated ground pads,
pour islands, plane fragments needing links across layers. Fix those by hand
and the next rebuild wipes all of it. Write them as a pass.

**Every pass is idempotent. Strip and rebuild, don't append.** You will re-run
a stage when you aren't sure whether it already ran. An appending pass turns
that into junk copper.

**Don't trust what a tool says about itself.** A router reporting
`"violations": []` on a pass that laid traces through other nets' pads is not
evidence. Verify with an independent check. Count segments before and after
every router call so you catch a silent no-op.

**Check against something the pipeline didn't write.** DRC and netlist
parity compare the board with the pipeline's own rules, so a wrong assumption
both sides share passes both. The checks that found real faults read an
outside source: the fab's library footprint for each part, its parts
service, its published limits, the revision list from the last order.

**The assembly files are an output, gated like copper.** Gerbers passed every
gate while the placement file was wrong for eight parts. The fab places ITS
footprint at the CPL's position and rotation, and it is not drawn the way
round KiCad's is. `make assembly` holds the placement, pads, holes, pin names
and value of every part to what the fab has for its number, and `make check`
refuses a BOM/CPL with no verdict. Never mark a rotation "verified" by
reasoning about it.

**A wrong pad size breaks no rule.** The net is right and every clearance
holds, so DRC passes. `check_lands.py` (in `make check`) holds every pad to
the footprint library, and `make assembly` holds its area to the fab's own
footprint: under half or over two and a half times fails. Accept one only
with the part's land drawing as the reason.

**Touching is not joined.** Two pours of one net at different priorities
share an edge and no area. DRC passes it, and the gerber specification lets a
reader open it up. One net's copper on a layer is one polygon;
`check_seams.py` (in `make check`) shrinks every shape by half a micron and
fails a net that comes apart.

**One rule set, read by the router, the finishers and the gates.** It is
`scripts/build/_rules.py`. A pass that adds copper may keep more than the
rule, never less. A pass that removes copper removes only what the gate
would fail. A second copy of a clearance, a ring radius or a via-in-pad
policy inside a pass is how one pass undoes another's legal work.

**Evidence from a built board outranks a library.** When hardware has proven
a placement, record it under `[[fab.jlc.proven]]` with the part number, the code
of its footprint (`make assembly` prints it) and the order or board that proved
it. It is still measured and still printed. Never delete the entry to make a
comparison agree. When the part number or the footprint changes, the entry has
to go: it is evidence about another part.

**Don't wave off a warning from a checker.** That's swapping a measurement for
an assumption. An exception goes in the `board.toml` ledger
(`[[drc.accept]]`, `[[erc.accept]]`, `accept_blockers`) with exact refs and a
reason a reviewer would accept. It never goes in the gate's code, and it is
never added just to turn a gate green. Nor does it go in KiCad: an error that
is set to Ignore, excluded by hand or allowed by a rule in the board's
`.kicad_dru` is one that nobody reads about again, and `make check` fails a
board that has one.

**Don't assume generated defaults match your names.** Netclass patterns, layer
names, part rotation conventions. Nothing errors; the output is just wrong.

**Get the document.** An LLM's memory of a pin map is a guess that looks like
a fact. Pull the datasheet, cite it, and copy it into `docs/datasheets/` so an
upstream update can't quietly change your geometry later.

**Confirm the document is the document.** A fetched PDF is not verified by
its filename or its URL. One LCSC "datasheet" download turned out to be an
ISO certificate. Open it, find the part number inside it, and check one
number you already know before trusting the numbers you don't.

**Where a datasheet's text and its land drawing disagree, the drawing wins.**
It's what the factory builds.

**Recheck the numbers in your own plan.** They were written before you knew
what you know now. When one changes, write down why.

**Save the exact files you order.** Not a regenerated approximation — the
literal package, committed. Auditing an order only means something if you can
prove the zip you're reading is what shipped.

## Passes that exist because of specific tool behaviour

Don't remove these, and don't reorder them.

- **`repair_pads` runs after every optimiser call.** The placement optimiser
  writes absolute board coordinates into each footprint's local pad positions,
  collapsing both pads of a passive onto the same point. Restore rotation as
  well as position — pad angle is footprint rotation plus pad rotation, and
  restoring coordinates alone leaves every pad on a rotated part axis aligned.
  Pair each pad with its library pad by what it is (number, size, layers),
  never by its place in the file: a KiCad save writes pads sorted, unnumbered
  first, and matching by index then puts copper on the wrong pins of every
  part with paste apertures while every board-only check still passes.
- **Assert the net table is non-empty after board writes.** One KiCad
  operation rewrites the board into a stripped format that drops the top-level
  net table. KiCad reads it fine, DRC reads it fine, every fab export reads it
  fine — and the router reports "nets to route: 0" and does nothing, silently.
- **Fanout checks all four spacings it creates**, including the stub running
  past the next pad's via. DRC uses the larger of the two nets' clearances, so
  a fine-pitch escape past ground copper is held to the ground net's rule.
- **`fix_pad_angles` runs twice**: once at the end of the placement loop,
  and again just before silk. An earlier version of `repair_pads` only
  matched tab-indented `(at ...)` lines and silently missed space-indented
  KiCad 10 pads, leaving 16 pads on eight rotated passives axis-aligned.
  `repair_pads` is now fixed, and keeping the second `fix_pad_angles` run plus
  the `fix_pad_angles --check` gate in `make check` ensures the fault can
  never reach the fab.
- **`silk_finish` repositions every refdes.** The coordinate corruption that
  hits pads also hits reference and value fields, and a pad-only repair
  doesn't touch them. The fab clips anything off board, so without this the
  boards print bare.

## Routing

Freerouting, `-mt 1`, foreground, version pinned to your Java.

Multithreaded optimisation makes clearance violations. `-mt 1` is also
usually faster, because it stops when it stops improving.

Expect it to fail sometimes. On a dense board one run often ends a net
short, and which net depends on tiny input changes. `make route` retries
from the same snapshot over `[route.retry]` and keeps the first attempt that
passes every gate; a rung may only tighten the input, and the gates never
change. The completion pass may move a router-laid trace to let a stuck net through
(never fanout, a pre-route or a locked track; undone if the moved net
cannot be put back, and tried again leaving that net where it is). A pad
shut in on its own layer is left through a via beside it, which may move
a track on another layer the same way. It runs under a hard timeout, because it can hang
without a word; a timed-out run is retried with fewer passes, never
repeated as it was.

The router is the slow step and everything after it is quick, so its
answer is kept each time it finishes (`build/route_keep/`: the session and
the exact board it was routed on). `make route FROM_SES=1` re-runs import,
the finishers and every gate without routing again, on the current snapshot
carrying the tracks and vias the session was routed around. It is
refused when the snapshot's parts, pad nets, layers or outline have changed
since: a session imported onto another placement lays another board's copper.

Before the router starts, `check_escapes.py` lists any pin of a fanned-out
part that no longer has copper leaving it: a hook, a keepout or a pour can
take an escape away after fanout, and nothing else says so. It warns, and
stops the route when `[route.escapes] require` is set.

Look at `make routability` before blaming the router. It rates the
placement cell by cell (tracks wanted against tracks that fit) in seconds.
A place it calls over capacity is fixed in the floorplan, not by retrying.

**The autorouter gets the leftovers, not the board.** The nets that decide
whether the circuit works (a switch node, a feedback node, a crystal, a
pair, an antenna feed) are declared as classes in `[[route.critical]]`, each
with a reason and its limits. They are laid first, in the order written, and
locked; every later pass leaves locked copper alone. Each is then measured
against its class on the board and again on the gerbers, and drawn by
itself in `review/critical/` for a person to look at. `make build` and
`make route` refuse a board that has not answered for the pins that usually
carry such nets, and a critical net that cannot be laid inside its class
stops the route before the router starts: that is a placement to change.
Never widen a class to turn the gate green; change it only with a reason a
reviewer would accept. The limits are rules of thumb, measured. They are
not a simulation.

The router cannot see a pour on a layer it routes on, and cuts it. Every
piece stays the right net and can be bonded by a via, so DRC and the
unconnected count stay clean while a rail turns into patches joined through
single vias. `pour_islands.py` (in `make check`) counts the pieces of every
pour per layer and names the pads on the small ones; it only reports until
`[route.islands]` sets a limit. A rail that matters belongs on a plane layer.
Where the current is large, name the way it takes in `[[nets.power.path]]`:
`power_paths.py` measures the copper it finds there, at the narrowest place.

Constrain the router rather than swapping it: mark plane layers unroutable
in the DSN export and let it do the rest. Declaring an inner layer a plane costs you a routing layer — budget for
a completion pass on the remainder.

## Checking

Six levels, each catching what the one above passes:

0. Round-trip diff of the generated schematic against `netlist.csv`
1. ERC — cheap, catches little, run it anyway
2. DRC, **sampled 5+ times**. It isn't deterministic; compare which violations
   appear, not the count. Fill zones with the real filler first, or the
   refill-during-DRC invents thermal relief errors.
3. The agent reviewing the board — useful, and the one to trust least, because
   it reasons from what the build was supposed to do rather than what it did.
4. **Parse the gerbers.** `python3 scripts/validate_gerbers.py ./fab/`. It
   follows the plotted copper from pad to pad and holds it to `netlist.csv`.
5. **The assembly files and the fab's limits**, against the fab's own data:
   `make assembly` (network) and `make fab-limits`.

Level 4 is the one that pays. Anything you find by hand becomes a rule in
`board.toml`, and the checker runs on fab output, never on the KiCad file.

## Scope

This gets you to a package a fab will build and a written reason behind every
choice in it. It doesn't replace bring-up. Done and clean and fabricated isn't
the same as working.
