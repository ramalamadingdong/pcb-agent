# Container-first: when the pcb-agent image exists, headless targets run
# inside it (see run.sh); otherwise they run against local tools, same as
# ever. `make setup` builds the image and fetches the Freerouting jar for
# native runs. Inside the container PCB_AGENT_CONTAINER is set, which
# disables the redirection — no docker-in-docker.
#
# Point BOARD_DIR at the directory holding board.toml + netlist.csv.
# The example board is the default — it is what a first-time user builds.

IMAGE ?= $(or $(PCB_AGENT_IMAGE),pcb-agent)
BOARD_DIR ?= examples/unoq-power-shield
# `=`, not `?=`: WSL exports NAME (the machine's name) into every shell, and
# `?=` took it, so a build named its files after the computer. When running an
# out-of-tree board mounted at /board via PCB_AGENT_BOARD, derive NAME from the
# real board directory name so native and container runs target identical files.
# A NAME=... on the make command line still overrides this.
NAME = $(notdir $(abspath $(if $(and $(filter /board,$(BOARD_DIR)),$(PCB_AGENT_BOARD)),$(PCB_AGENT_BOARD),$(BOARD_DIR))))
CONFIG ?= $(BOARD_DIR)/board.toml
NETLIST ?= $(BOARD_DIR)/netlist.csv
SCH ?= $(BOARD_DIR)/$(NAME).kicad_sch
PCB ?= $(BOARD_DIR)/$(NAME).kicad_pcb
SNAPSHOT ?= $(BOARD_DIR)/pre_route.kicad_pcb
ROUNDS ?= 4
# Freerouting max passes. Empty: [route] passes in board.toml, else 100.
PASSES ?=
REPORT ?= $(BOARD_DIR)/build/route.json

# The pinned toolchain. These are the source of truth: setup passes them to
# docker build and the jar fetcher. The Dockerfile carries matching defaults
# only so a bare `docker build` works — bump both together. KICAD_BASE must
# match the KiCad major you review boards with (see the Dockerfile header).
KICAD_BASE := kicad/kicad:10.0@sha256:182c8005cb775a2c448a4c18681d489f1ff472a761885eba3e08b07e3c0564de
export FREEROUTING_VERSION := 1.9.0
export FREEROUTING_SHA256  := 9084a4888937a7f31f857ecc12aa7a37407f51160e4d2892dff9c9bb47ae3102

ifeq ($(PCB_AGENT_CONTAINER),)
HAVE_IMAGE := $(shell docker image inspect "$(IMAGE)" >/dev/null 2>&1 && echo yes)
endif
RUN := $(if $(HAVE_IMAGE),PCB_AGENT_IMAGE="$(IMAGE)" ./run.sh )
P := python3 scripts/build

.PHONY: doctor build route export assembly check check-placement check-lands check-seams drc erc fab-limits routability render score clean setup test autoplace score-placement

setup:
	docker build -t "$(IMAGE)" \
		--build-arg KICAD_BASE="$(KICAD_BASE)" \
		--build-arg FREEROUTING_VERSION="$(FREEROUTING_VERSION)" \
		--build-arg FREEROUTING_SHA256="$(FREEROUTING_SHA256)" \
		--build-arg PUID=$$(id -u) \
		--build-arg PGID=$$(id -g) \
		.
	bash scripts/fetch-freerouting.sh tools

# Runs on the host (never inside the container) so host-vs-container KiCad
# major-version drift and Claude plugin checks actually work.
doctor:
	@PCB_AGENT_IMAGE="$(IMAGE)" python3 scripts/doctor.py

# netlist.csv -> schematic -> board -> placement -> zones -> marks -> silk,
# ending in the pre-route snapshot. Every step, the snapshot copy included,
# goes through $(RUN): with BOARD_DIR=/board the paths exist only inside the
# container. Order is load-bearing: mounting holes
# before the placement loop (their courtyards are obstacles), fiducials
# before the pour refill (the pour must honour their clearance ring),
# keepouts before silk (silk avoids the declared rectangles). direct_connect
# runs twice: `pre` snaps Direct-tagged parts onto anchored targets so
# place.py can hold them, `post` snaps the rest once the optimiser and
# flip_sides have put their targets where they stay.
build:
	$(RUN)$(P)/critical_nets.py --stage declare --netlist "$(NETLIST)" --config "$(CONFIG)" >/dev/null
	$(RUN)$(P)/make_libs.py --netlist "$(NETLIST)" --config "$(CONFIG)"
	$(RUN)$(P)/generate_schematic.py --schematic "$(SCH)" --netlist "$(NETLIST)" --config "$(CONFIG)"
	$(RUN)$(P)/create_pcb.py --schematic "$(SCH)" --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)"
	$(RUN)$(P)/apply_netclasses.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)"
	$(RUN)$(P)/floorplan.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)"
	$(RUN)$(P)/add_mounting_holes.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)"
	$(RUN)$(P)/direct_connect.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)" --stage pre
	$(RUN)$(P)/place.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)" --rounds "$(ROUNDS)"
	$(RUN)$(P)/flip_sides.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)"
	$(RUN)$(P)/direct_connect.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)" --stage post
	$(RUN)$(P)/check_placement.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)" --warn-only
	$(RUN)$(P)/zones.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)"
	$(RUN)$(P)/fanout.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)"
	$(RUN)$(P)/add_fiducials.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)"
	$(RUN)$(P)/add_keepouts.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)"
	$(RUN)$(P)/fix_pad_angles.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)"
	$(RUN)$(P)/silk_finish.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)"
	$(RUN)$(P)/run_hooks.py --stage pre_snapshot --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)"
	$(RUN)$(P)/zones.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)" --fill-only
	$(RUN)cp "$(PCB)" "$(SNAPSHOT)"
	@echo "snapshot: $(SNAPSHOT)"

# Snapshot -> Freerouting (xvfb, -mt 1, foreground) -> completion stack ->
# DRC x5, GATED against the [[drc.accept]] ledger. Re-runnable without paying
# for a rebuild: it always starts from the snapshot. Its JSON also lands in
# $(REPORT) for `make render` and `make score`.
# FROM_SES=1 skips the router and re-runs the stages after it on the
# session kept from the last finished router run (build/route_keep/).
route:
	$(RUN)$(P)/route.py --board "$(PCB)" --snapshot "$(SNAPSHOT)" --netlist "$(NETLIST)" --config "$(CONFIG)" $(if $(PASSES),--passes "$(PASSES)") $(if $(FROM_SES),--from-ses) --report "$(REPORT)"

export:
	$(RUN)$(P)/export_fab.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)"

# The assembly files against the fab's OWN data: every placement against the
# footprint JLCPCB's library holds for the part (rotation, origin), the pinout
# against its symbol, and stock for QTY boards. Needs the network. Writes
# build/assembly.json, the verdict `make check` requires for a package that
# carries a BOM and CPL. WRITE=1 measures the corrections, writes them to
# [fab.jlc] corrections_file, re-exports, and then judges the result.
assembly:
ifdef WRITE
	-$(RUN)$(P)/assembly_check.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)" --write-offsets --no-stock >/dev/null
	$(RUN)$(P)/export_fab.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)" >/dev/null
endif
	@$(RUN)$(P)/assembly_check.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)" $(if $(QTY),--boards "$(QTY)")

# Levels 1, 2 and 4, each gated. ERC on the schematic; pad angles, DRC x5
# (on a filled COPY -- check writes nothing) and placement on the board;
# then the fab package, including its IPC-D-356 netlist against netlist.csv.
# The board-side checks can name what they found (`R12 pad 2`); the gerber
# checker reads the bytes the fab will plot and cannot. A pass on the board
# and a fail on the package means the export moved something -- which is the
# whole point of having both. `-k` semantics: run every gate, fail at the end.
check:
	@fail=0; \
	$(RUN)$(P)/erc_check.py --schematic "$(SCH)" --netlist "$(NETLIST)" --config "$(CONFIG)" >/dev/null || fail=1; \
	$(RUN)$(P)/fix_pad_angles.py --check --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)" >/dev/null || fail=1; \
	$(RUN)$(P)/check_lands.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)" >/dev/null || fail=1; \
	$(RUN)$(P)/drc_sample.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)" >/dev/null || fail=1; \
	$(RUN)$(P)/check_placement.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)" >/dev/null || fail=1; \
	$(RUN)$(P)/fab_limits.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)" >/dev/null || fail=1; \
	$(RUN)$(P)/critical_nets.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)" >/dev/null || fail=1; \
	$(RUN)$(P)/check_seams.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)" >/dev/null || fail=1; \
	$(RUN)$(P)/pour_islands.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)" >/dev/null || fail=1; \
	$(RUN)python3 scripts/validate_gerbers.py "$(BOARD_DIR)/fab" -c "$(CONFIG)" --netlist "$(NETLIST)" --board "$(PCB)" || fail=1; \
	exit $$fail

# Connector accessibility + copper in keepouts, straight off the board file.
# Runs warn-only inside `build` (where the board is not final) and hard here.
check-placement:
	@$(RUN)$(P)/check_placement.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)"

# The individual gates, for iterating on one of them.
# Nets joined only where two shapes touch without overlapping.
check-seams:
	@$(RUN)$(P)/check_seams.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)"

# Every pad on the board against the footprint library it came from.
check-lands:
	@$(RUN)$(P)/check_lands.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)"

drc:
	@$(RUN)$(P)/drc_sample.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)"

erc:
	@$(RUN)$(P)/erc_check.py --schematic "$(SCH)" --netlist "$(NETLIST)" --config "$(CONFIG)"

# The board against the fab's published capability table ([fab.limits]).
# Where the placement is too tight to route, estimated in seconds on the
# pre-route board. `make route` runs it first; this is for looking at it alone.
routability:
	$(RUN)$(P)/routability.py --board "$(SNAPSHOT)" --netlist "$(NETLIST)" --config "$(CONFIG)"

fab-limits:
	@$(RUN)$(P)/fab_limits.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)"

# Pictures for review (level 3, /improve-placement): per copper layer, with
# the ratsnest in red and what the completion passes finished in orange, plus
# KiCad's own plots in review/kicad/, and one picture per critical net in
# review/critical/ (open its index.html). Writes nothing to the board.
render:
	@$(RUN)$(P)/render_review.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)" --out "$(BOARD_DIR)/review" --route-report "$(REPORT)"
	@$(RUN)$(P)/render_critical.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)" --out "$(BOARD_DIR)/review/critical"

# One comparable number for a routed board (see score_route.py). Pass
# BASELINE=path/to/score.json to compare.
score:
	@$(RUN)$(P)/score_route.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)" --out "$(BOARD_DIR)/build/score.json" --route-report "$(REPORT)" $(if $(BASELINE),--baseline "$(BASELINE)")

# Placement, judged and proposed off the board file as text: seconds, no
# KiCad, no router. `score-placement` scores the board as it stands (or with
# PLAN=some.toml's [[floorplan.place]] applied) and draws it; `autoplace`
# places the free parts by their nets and writes floorplan.auto.toml, which
# the next `make build` applies once board.toml sets [floorplan] auto_file.
# Both scores are a PROXY for the router: `make build route score` decides.
score-placement:
	@$(RUN)$(P)/score_placement.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)" --out "$(BOARD_DIR)/build/placement-score.json" --svg "$(BOARD_DIR)/review/placement.svg" $(if $(PLAN),--floorplan "$(PLAN)") $(if $(BASELINE),--baseline "$(BASELINE)")

autoplace:
	@$(RUN)$(P)/autoplace.py --board "$(PCB)" --netlist "$(NETLIST)" --config "$(CONFIG)" $(AUTOPLACE_ARGS)

# The gates' own tests: gerbers, geometry, netlist, ledger, placement and
# direct_connect. Pure-Python tests run natively in seconds; test_direct_connect
# runs under $(RUN) so its pcbnew + DRC board tests run when the image exists.
test:
	python3 scripts/test_validate_gerbers.py
	python3 scripts/build/test_geom.py
	python3 scripts/build/test_netlist.py
	python3 scripts/build/test_ledger.py
	python3 scripts/build/test_placement.py
	python3 scripts/build/test_rules.py
	python3 scripts/build/test_assembly.py
	$(RUN)python3 scripts/build/test_direct_connect.py
	$(RUN)python3 scripts/build/test_pipeline_improvements.py
	$(RUN)python3 scripts/build/test_ripup.py
	$(RUN)python3 scripts/build/test_critical.py
	python3 scripts/build/test_routability.py

clean:
	$(RUN)rm -rf "$(BOARD_DIR)/fab" "$(BOARD_DIR)/build" "$(BOARD_DIR)/review"
