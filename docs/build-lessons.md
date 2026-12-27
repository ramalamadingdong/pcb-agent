# Five lessons from a dense four-layer build

Written after building a 46 × 76 mm, four-layer, two-signal-layer board with
this pipeline (96 assembled parts, JLCPCB assembly). Every real problem in
that build was found by a check that looked at the output independently,
never by a pass reporting on itself. That principle was already in
`CLAUDE.md`; these are the five places it was not yet being applied, in
order of what they would have cost, and what the pipeline does about each
now.

## 1. The assembly files are a first-class output

The gerbers passed every gate while the placement file was wrong for eight
parts. A board that is electrically perfect and assembled with the charger
rotated 90° is still scrap.

Every part held to what the fab has for its number is now a pipeline stage
with a pass/fail verdict, the same as DRC:

- `make assembly` (`scripts/build/assembly_check.py`) lays the footprint
  JLCPCB's library holds for each LCSC number on ours, pad number for pad
  number, and for diodes and LEDs anode for anode. The turn and the shift that
  takes must be what the CPL says; pads, pins and pegs must come down where ours
  are; pin names and the BOM's value must be those of the part. It also asks
  their parts service how many there are, and says when that is too few.
- `make assembly WRITE=1` writes the measured corrections to
  `[fab.jlc] corrections_file`, and `make export` applies them to the CPL.
- `make check` fails a package whose BOM and CPL have no verdict, a failed
  one, a stale one, or one for different bytes.

Run on this repo's own example, the first measurement found the same fault:
the CPL carried the SOT-23 guess (`rot180`) and was missing +270° on both
SO-8 parts and the MSOP-10.

## 2. Check against outside sources, not the tool's own output

The most useful checks compared the board with something the pipeline did
not generate: JLC's library footprints and symbols, their parts service,
their published limits, and the revision list from an earlier order.
Internal consistency checks (DRC, netlist parity) cannot catch a wrong
assumption that both sides share.

- `assembly_check.py` reads JLC's library and parts service.
- `make fab-limits` (`scripts/build/fab_limits.py`, part of `make check`)
  holds the routed board to the fab's published capability table
  (`[fab.limits]`, with its source and date), not to the project's own DRC
  rules.

## 3. The finishing passes obey the same rules as the gates

Several failures were one pass undoing another's legal work:

- the plane-bonding pass put 71 vias in solderable pads;
- the completion pass stripped segments the router had legally placed,
  because the two used different clearances (0.127 mm against 0.13 mm);
- copper inside fiducial clearance rings was stripped, costing a net,
  because the ring that was stripped was 0.1 mm larger than the ring the
  router had been fenced out of.

There is now one rule set, `scripts/build/_rules.py`, read by the DSN
export, `post_route_fix`, `finish_routes` and the gates. Two principles are
enforced in it: a pass that **adds** copper may keep more than the rule and
never less (a completion clearance under the DRC clearance is refused), and
a pass that **removes** copper removes only what the gate would fail (it
measures against the DRC rule and the shared pad ring, not against its own
placement margin). The via-in-pad policy has one definition, and `make
route` judges it on the board after every finisher and hook has run.

Keeping vias out of pads exposed a second fault in the same pass. A plane
pad now has to be bonded by a via beside it, on a short stub, and the stub's
clearance test read every neighbouring pad as a circle of its longer
half-dimension. Beside a 0.5 mm or 1.0 mm pitch pad that circle always
covers the stub, so those ground pins were left open and this repo's own
example stopped routing. The test now measures the pad's box, the search
tries a dog-leg stub and (if `[route] small_via_*` declares one) a smaller
via, and an unbonded pad reports how many sites failed and why.

## 4. Expect the router to fail sometimes

On a dense two-signal-layer board one autoroute run often ends a net short,
and which net depends on tiny input changes. `make route` now retries: the
same snapshot, a slightly wider board-edge margin on each rung
(`[route.retry]`), and the first attempt that passes every gate is kept. A
rung can only tighten the input and the gates are the same on every rung,
so the verdict is never relaxed. Freerouting hung silently on plane-layer
keepouts, so the router also runs under a hard timeout (`[route]
timeout_s`), and a timed-out attempt is simply a failed rung.

A retry that only nudges an input is a coin toss, so two things make the
failure itself useful:

- **The completion pass can move a trace.** A net with no free path is
  usually one trace away from having one. `finish_routes.py` finds the
  cheapest path that crosses router-laid traces, takes those out, routes the
  stuck net and routes the displaced nets again. It is all or nothing: if a
  displaced net cannot be put back, the board is restored exactly. Copper
  that was on the board before the autorouter ran (fanout, pre-routes) and
  locked tracks are never moved. `[route.completion] rip_up`,
  `rip_max_victims`. Measured on a dense board by giving the old and the new
  completion pass the same four router outputs: 7 signal nets left
  unfinished before, 3 after (3, 1, 3, 0 became 0, 0, 3, 0), never worse.
- **The ladder can remember (opt-in).** With `[route.retry] learn = true`
  the nets an attempt left unfinished are routed FIRST on the next one, on
  the empty board, as fixed copper the autorouter then works round. It is
  off by default because the measurement does not justify more: on that board,
  pre-routing the two nets the last attempt left open took the next attempt
  from 2 unfinished nets to 1, and carrying a longer list forward left 5
  and 4. So only the last attempt's nets are pre-routed, at most three.
  The route report lists what each attempt pre-routed and what the
  completion pass moved.

- **A timeout is answered with fewer passes.** Freerouting's run time grows
  steeply with its pass count on a large board, and a killed run leaves
  nothing behind. So a timed-out attempt is retried on the same rung with a
  fifth of the passes (`[route] passes`, `[route.retry] timeout_retries`),
  the log says which phase it died in, and when the pass budget is spent
  the ladder stops instead of timing out the same way on every rung.
- **The placement is rated before the router runs.** `make routability`
  (also the first step of `make route`) estimates, cell by cell, how many
  tracks want to cross against how many fit, and names the parts and nets
  in every place that is over. Two of one board's routing faults were
  placement faults that were found by watching the router fail. It is an
  estimate and a warning; `[route.routability] fail_over` makes it a gate.
  When a route fails, the report says which unfinished nets cross a place
  the estimate had called over capacity.

None of this touches a gate. It changes how copper is proposed, never how it
is judged.

## 5. Leave room for per-board evidence

The library check was wrong on two parts of the previous revision that had
already been built correctly. `[[fab.jlc.proven]]` says "this placement is
proven on hardware, don't override it", with the part number that was built and
the reason recorded next to it. The part is still measured and still printed, as
`proven:`; it is not failed for disagreeing with the library, and nothing
overrides it. With another number in the BOM, or another footprint on the board,
the entry is refused: a board that was built says nothing of another part.

## Smaller fixes made along the way

- The exporter's rotation config takes any angle and an origin offset
  (`[[fab.jlc.correction]]`, `corrections_file`), not only 180°.
- No-connect pins export as `N/C` in the IPC-D-356 file.
- The gerber keepout check reads rotated pads as their real copper, and
  honours `allow_pads` / `allow_vias` / `allow_tracks` / `allow_pours`.
- Copper-only keepouts no longer block silkscreen (`keepout_silk = true` to
  ask for it).
- Minimum via size is configurable per project (`[rules]`), and the project
  file follows `[route]` and `[[fanout.target]]` when it is not set.
