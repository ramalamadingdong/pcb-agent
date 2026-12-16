#!/usr/bin/env python3
"""The routability estimate's arithmetic (routability.py). No pcbnew."""
from __future__ import annotations

import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import routability as rb  # noqa: E402

failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def main() -> int:
    # a straight link is one whole track in every cell it passes
    c = rb.l_cells(1, 1, 9, 1, 2.5)
    check("a straight link loads each cell on its line with one track",
          c == {(0, 0): 1.0, (1, 0): 1.0, (2, 0): 1.0, (3, 0): 1.0}, str(c))
    # a diagonal link is split over its two L routes
    c = rb.l_cells(1, 1, 6, 6, 2.5)
    check("a diagonal link puts half a track on each L route, a whole one at the ends",
          c[(0, 0)] == 1.0 and c[(2, 2)] == 1.0 and c[(2, 0)] == 0.5 and c[(0, 2)] == 0.5
          and (1, 1) not in c, str(c))

    # 10 x 10 mm, one layer, 0.5 mm pitch: an empty 2.5 mm cell carries 5 tracks
    cells, nx, ny = rb.estimate(10, 10, [[]], [], cell=2.5, pitch=0.5)
    check("an empty cell's capacity is cell / pitch per layer",
          (nx, ny) == (4, 4) and abs(cells[(0, 0)]["capacity"] - 5.0) < 1e-9)
    cells, _, _ = rb.estimate(10, 10, [[], []], [], cell=2.5, pitch=0.5)
    check("a second routable layer doubles it", abs(cells[(0, 0)]["capacity"] - 10.0) < 1e-9)

    # half of one cell blocked on the only layer
    cells, _, _ = rb.estimate(10, 10, [[(0, 0, 1.25, 2.5)]], [], cell=2.5, pitch=0.5)
    check("a half-blocked cell has half the capacity",
          abs(cells[(0, 0)]["capacity"] - 2.5) < 1e-9 and abs(cells[(1, 0)]["capacity"] - 5.0) < 1e-9,
          str(cells[(0, 0)]))

    # six parallel links through a row that fits five
    links = [(0.5, 1, 9.5, 1, f"N{i}") for i in range(6)]
    cells, _, _ = rb.estimate(10, 10, [[]], links, cell=2.5, pitch=0.5)
    check("six tracks through a five-track cell is 120 %",
          abs(cells[(1, 0)]["util"] - 1.2) < 1e-9 and cells[(1, 1)]["util"] == 0.0)
    check("the nets loading a cell are recorded", set(cells[(1, 0)]["nets"]) == {f"N{i}" for i in range(6)})

    # a link whose path is fully blocked is 'no room', not a crash
    cells, _, _ = rb.estimate(10, 10, [[(2.5, 0, 5, 2.5)]], links[:1], cell=2.5, pitch=0.5)
    check("links through a cell with no room at all read as infinite, not an error",
          math.isinf(cells[(1, 0)]["util"]))

    check("touching hot cells are one place to look",
          sorted(map(len, rb.regions({(0, 0), (1, 1), (5, 5)}))) == [1, 2])
    rows = rb.heat_map(cells, 4, 4)
    check("the heat map is blank where nothing is routed and @ where it is over",
          rows[0][1] == "@" and rows[3] == "    ", str(rows))

    print("all passed" if not failures else f"{len(failures)} FAILED: {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
