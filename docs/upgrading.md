# Upgrading a board you already have

A newer version refuses things an older one let through. Pull, run `make
config` on your board and work down its list. It takes a second and needs no
KiCad, and each line says what is wrong and, where it can, what you meant. Then
`make build`.

## 2026-12-27: settings and the netlist are held to what exists

A name in `board.toml` that nothing reads used to be ignored: write `[[keepout]]`
for `[[keepouts]]` and copper was poured under the antenna with every gate green.

**board.toml**

- A table or key that is not in [settings.md](settings.md) stops the build.
  Tables that only your own hook scripts read: name them in
  `[hooks] reads = ["my_table", "build.my_key"]`.
- `[build] layers` has no default any more. Some passes took two layers for it
  and others four. Say 2, 4 or 6.
- A part, net, pad or layer you name must exist. `no_via_pads = ["U5.EP"]` for
  a pad the footprint calls 9 protected nothing. Pads go by number:
  `"U5"` is every pad of U5, `"U5.9"` is one.
- No setting may ask a pass for less than the board's own rule:
  `[route.completion] clearance_mm` below `[route] clearance_mm` is refused.
- Numbers that contradict each other are refused: a minimum in `[rules]` above
  what `[route]` or `[[fanout.target]]` lays, a width in `[[route.critical]]`
  under the least width of its power net.
- A place that is off the board is refused: a keepout, a pour, a hole, a
  fiducial, a silkscreen text. Everything is in millimetres from the board's
  bottom left corner, Y up. Coordinates read off KiCad's page are not, and a
  keepout written with them kept nothing clear and was reported as kept.
- Two pours of different nets that overlap on one layer need two different
  `priority` values. With equal ones, which of the two survived changed from
  build to build. A pour that would come out empty is refused too: one with
  others over all of it, with no width, or with its corners out of order.
- `[libs] vendor_dir` cannot be the library `make_libs` writes. It used to
  delete the footprints you kept there.
- `[project] footprint_lib` and `[libs] extra_footprints` for the mounting hole
  can go: both follow from `[libs]` and `[mounting_holes]`.
- `BOOT0` on a microcontroller is no bootstrap pin, so nothing asks about its net
  any more and its `[[route.critical_accept]]` has to go. `BOOT1` and `PH1` on a
  regulator are asked about.

**What the passes lay**

Only on a board that does not write these down:

- `[route] clearance_mm`: KiCad's project was given 0.2 mm, while the passes laid
  copper at 0.15. Both have 0.15 now.
- `[route] power_track_width_mm`: the links laid after the router were 0.3 mm on
  every power net. They have the class width now, and where that does not fit,
  less, down to `[nets.power] min_width_mm`.
- `[rules] min_clearance_mm`: the fab's smallest gap, 0.1 mm on two layers and
  0.09 on more, so that a pad with a clearance of its own cannot go below it.
- `[rules] min_copper_edge_clearance_mm`: `[route] edge_clearance_mm`, where that
  is more than KiCad's 0.5. DRC did not hold the board to it.

A net class that you made yourself in the KiCad project keeps its clearance and
via size. It used to be given the board's.

**netlist.csv**

- `Pin` is the pad number. `D1,K` is refused with the number to write; the name
  goes in `PinName`.
- Every numbered pad of every footprint has a row, `NC` with a `Note` for one
  that is left open. The metal pad under a chip came out on no net when its
  symbol did not show it. Mounting pads (`MP`) without a row are only listed.
- A net with one pin is refused, unless the pin is on a connector or
  `[[netlist.accept]]` says why it ends there.
- The first line is the header, each pin has one row, every quote is closed, no
  net name holds a `/`, and no two names differ only in upper and lower case.
- `[[pin_alias]]` with `skip = true` names the pad its row is folded into
  (`lib_pin`), and the two rows are on one net.

**The gates**

- `make build` writes `pre_route.inputs.json` beside the snapshot: what the
  board was built from. `make route` and `make check` stop when that has
  changed since, or when the last build did not finish. A board from before
  has no such file and gets a note. Commit it with `pre_route.kicad_pcb`.
- `make check` holds the board to `board.toml` and `netlist.csv`: footprints,
  pads, nets, places, sides, angles.
- `fab_limits` uses the fab's row for the board's layer count and copper weight
  (`[fab.limits] copper_oz`), names every pad and every pair of holes and not
  only the worst, and reads the clearances DRC works with. Its messages changed,
  so a `[[fab.limits.accept]] match` may need new words. It is read as whole
  words now: `J3.1` does not cover J3.11.
- The stub that ties a pad to its plane is as wide as `[nets.power]
  min_width_mm` asks, unless the net is in `plane_fed`.
- A footprint that is not in the project library fails the two pad gates. They
  used to compare nothing and pass. `[[lands.accept]]` is the way out for a
  part you mean to draw yourself.
