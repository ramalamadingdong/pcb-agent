#!/usr/bin/env bash
# Run a command inside the pcb-agent container with this repo mounted at
# /work. Used by the Makefile when the image exists; usable directly:
#
#     ./run.sh python3 scripts/doctor.py
#     ./run.sh make check
#
# Set PCB_AGENT_BOARD to a board directory OUTSIDE this repo and it is
# mounted at /board, so `make build BOARD_DIR=/board` works on a board kept
# in its own repository. Without it, nothing changes.
#
# Runs as YOUR uid/gid so everything written to the volume is owned by you,
# not root. HOME is pointed at /tmp because an arbitrary --user has no passwd
# entry in the container, and KiCad wants somewhere writable for its config —
# the container is --rm, so that config is deliberately throwaway.
set -euo pipefail

IMAGE="${PCB_AGENT_IMAGE:-pcb-agent}"
here="$(cd "$(dirname "$0")" && pwd)"

tty_flags=()
# Only allocate a PTY when stdin, stdout AND stderr are all TTYs: docker -t
# merges stderr into stdout and adds CRLF, breaking redirected stderr or
# single-line JSON capture.
if [ -t 0 ] && [ -t 1 ] && [ -t 2 ]; then tty_flags=(-it); fi

# An out-of-tree board directory, mounted where BOARD_DIR=/board reaches it.
board_mount=()
if [ -n "${PCB_AGENT_BOARD:-}" ]; then
    [ -d "$PCB_AGENT_BOARD" ] || {
        echo "PCB_AGENT_BOARD is not a directory: $PCB_AGENT_BOARD" >&2
        exit 1
    }
    board_mount=(-v "$(cd "$PCB_AGENT_BOARD" && pwd)":/board)
fi

# The container sees none of your environment. This one is for the tests and
# CI: a pass that asks for a setting nobody listed fails (see _lib.py).
env_flags=(-e HOME=/tmp)
if [ -n "${PCB_AGENT_STRICT_SETTINGS:-}" ]; then
    env_flags+=(-e "PCB_AGENT_STRICT_SETTINGS=$PCB_AGENT_STRICT_SETTINGS")
fi

# The container is named and killed on the way out. `docker run` left to
# itself survives its client: a `make` stopped by Ctrl-C, a timeout or a kill
# used to leave the router running in the background, holding two cores and
# writing into the board directory (a 40-minute Freerouting run, measured
# 2026-12-16, had to be found and killed by hand).
name="pcb-agent-$$-$(date +%s)"
cleanup() { docker kill "$name" >/dev/null 2>&1 || true; }
trap cleanup EXIT
trap 'cleanup; exit 130' INT
trap 'cleanup; exit 143' TERM HUP

run() {
    docker run --rm --init --name "$name" ${tty_flags[@]+"${tty_flags[@]}"} \
        --user "$(id -u):$(id -g)" \
        "${env_flags[@]}" \
        -v "$here":/work \
        ${board_mount[@]+"${board_mount[@]}"} \
        -w /work \
        "$IMAGE" "$@"
}
if [ ${#tty_flags[@]} -gt 0 ]; then
    run "$@"            # interactive: the terminal's own Ctrl-C reaches the container
else
    # In the background, so the traps above run the moment a signal arrives
    # (bash holds a trap until a foreground command returns). stdin is passed
    # on explicitly: a background job would otherwise read /dev/null.
    run "$@" <&0 &
    wait $!
fi
