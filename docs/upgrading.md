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
- Two pours of different nets that overlap on one layer need two different
  `priority` values. With equal ones, which of the two survived changed from
  build to build.
- `[libs] vendor_dir` cannot be the library `make_libs` writes. It used to
  delete the footprints you kept there.
- `[project] footprint_lib` and `[libs] extra_footprints` for the mounting hole
  can go: both follow from `[libs]` and `[mounting_holes]`.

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
  (`[fab.limits] copper_oz`), names every place and not only the worst, and
  reads the clearances DRC works with. Its messages changed, so a
  `[[fab.limits.accept]] match` may need new words.
- The stub that ties a pad to its plane is as wide as `[nets.power]
  min_width_mm` asks, unless the net is in `plane_fed`.
- A footprint that is not in the project library fails the two pad gates. They
  used to compare nothing and pass. `[[lands.accept]]` is the way out for a
  part you mean to draw yourself.
