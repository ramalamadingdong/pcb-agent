#!/usr/bin/env python3
"""generate_schematic — netlist.csv -> .kicad_sch, then prove KiCad reads it back.

netlist.csv is the single source of truth for the board: it lists every
(net, refdes, pin) node. This pass turns it into a real KiCad schematic using
label-based connectivity — every pin gets a global label carrying its net
name, placed exactly on the pin's electrical connection point. No wires, so
there is no routing logic to get wrong and no way for the schematic to
disagree with the netlist.

PINS ARE PAD NUMBERS. The board, the fab's test netlist and every check after
this one know a pin by its number, so a netlist that says `D1,K` is refused
here, with the number to write. The name goes in the PinName column.

The written schematic is then read back by KiCad itself (kicad-cli's netlist
export, not the library that wrote the file) and the result is compared with
netlist.csv, pin by pin and both ways. A difference fails the build rather
than producing a plausible-looking board.

THAT DIFF IS THE MOST IMPORTANT CHECK IN THE PIPELINE. A label a fraction of
a millimetre off a pin produces a schematic that looks perfect and carries no
net: ERC reads it as an intentional floating label, and DRC never looks at
schematics at all. Nothing downstream will tell you.

Config consumed: [libs] (name, out_dir, symbol_dirs), [schematic], [parts],
[[part_rules]], [[pin_alias]]. Relative paths resolve against the directory
holding board.toml.
"""

from __future__ import annotations

import contextlib
import math
import os
import random
import re
import sys
import uuid
from collections import defaultdict
from pathlib import Path

# Running the script by path already puts this directory on sys.path; the
# insert only covers the isolated-mode / -P invocations where it does not.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _lib import (emit, fail, load_bom, load_config, netlist_pads, part_spec,  # noqa: E402
                  pass_parser, schematic_nets)

from kicad_tools.schematic.models.schematic import Schematic  # noqa: E402
from kicad_tools.schematic.models.symbol import SymbolDef  # noqa: E402
from kicad_tools.schematic.registry import get_registry  # noqa: E402

# Stock symbol roots to fall back on when [libs] symbol_dirs is absent.
DEFAULT_SYMBOL_DIRS = [
    "/usr/share/kicad/symbols",
    "/usr/local/share/kicad/symbols",
    "/Applications/KiCad/KiCad.app/Contents/SharedSupport/symbols",
]

# The drawing: room round a symbol's pins, the width of a row, and the grid
# symbols stand on (all mm). For reading only; the board is placed elsewhere.
MARGIN, ROW, GRID = 7.62, 480.0, 2.54


def log(msg: str) -> None:
    """Progress goes to stderr. Exactly one JSON line goes to stdout."""
    print(msg, file=sys.stderr)


@contextlib.contextmanager
def deterministic_uuids(seed: str):
    """Seed the generator's uuid4 so a re-run writes a byte-identical file.

    Every schematic element gets a random uuid4, so two runs over an unchanged
    netlist produce two files that differ on almost every line — which makes a
    diff useless for answering the one question worth asking after a rebuild:
    did anything about the design actually change? A pass must be idempotent
    (CONTRACT.md), so uuid4 is seeded from a stable string for the duration of
    the write and restored afterwards.
    """
    rng = random.Random(seed)
    real = uuid.uuid4
    uuid.uuid4 = lambda: uuid.UUID(int=rng.getrandbits(128), version=4)
    try:
        yield
    finally:
        uuid.uuid4 = real


def register_libraries(project_lib_dir: Path, symbol_dirs: list[Path]) -> None:
    """Register the stock and project symbol libraries explicitly.

    kicad-tools discovers symbol libraries from a fixed list of platform paths
    that will not include every install, so both the stock KiCad libraries and
    this project's own .kicad_sym have to be registered by hand.
    """
    reg = get_registry()
    # Insert in reverse so project_lib_dir stays at index 0, followed by
    # symbol_dirs in their declared priority order.
    for d in reversed([project_lib_dir, *symbol_dirs]):
        if d.exists() and d not in reg.lib_paths:
            reg.lib_paths.insert(0, d)
    if not any((d / "Device.kicad_sym").exists() for d in reg.lib_paths):
        fail(
            "Stock KiCad symbol libraries not found. Set [libs] symbol_dirs in board.toml "
            "(or KICAD_SYMBOL_DIR) to the directory containing Device.kicad_sym."
        )


# A resistance, capacitance, inductance or frequency: 10k, 4k7, 2.2 uH, 16 MHz.
_VALUE = re.compile(r"(?<![\w.])(?:\d+(?:[.,]\d+)?\s?(?:[pnuµμmkKMG]?(?:F|H|Hz|R|Ω|Ω|[Oo]hms?)|[kKM])"
                    r"|\d+[RkKMpnuµ]\d+)(?![\w.])")


def short_value(comment: str) -> str:
    """A BOM comment at the size of a schematic: the value of a resistor,
    capacitor, coil or crystal where one comes first, else the comment itself,
    cut short. A part's name is not a value: `WS2812B 5V RGB` is no 5V."""
    first = comment.split("(")[0].strip()
    m = _VALUE.search(first)
    if m and not re.search(r"\d", first[:m.start()]):
        return re.sub(r"\s", "", m[0])
    return first[:24]


# =============================================================================
# symbols
# =============================================================================


def natural(pad: str) -> list:
    """Sort key that puts pad 9 before pad 10."""
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", pad)]


def unit_pins(defn: SymbolDef, unit: int) -> dict[str, object]:
    """{pin number: pin} of one unit, the pins every unit shares included. A
    symbol drawn in two body styles lists its pins twice; the first is used."""
    out: dict[str, object] = {}
    for pin in defn.pins:
        if pin.unit in (0, unit):
            out.setdefault(str(pin.number), pin)
    return out


def symbol_faults(ref: str, lib_id: str, defn: SymbolDef) -> list[str]:
    """Why this symbol cannot be used, whatever the netlist says."""
    if not defn.pins:
        return [f"{ref}: {lib_id} is read without a single pin. It is probably derived from a "
                f"symbol that is derived itself: name the one it comes from, or declare the "
                f"part's own under [[libs.symbols]]"]
    # The file holds two decimals. A label rounded off its pin joins nothing.
    odd = next((q for q in defn.pins for v in (q.x, q.y) if abs(round(v, 2) - v) > 1e-6), None)
    if odd is not None:
        return [f"{ref}: pin {odd.number} of {lib_id} stands at ({odd.x:g}, {odd.y:g}) mm, finer "
                f"than a schematic is written here. Declare the symbol under [[libs.symbols]]"]
    return []


def netlist_faults(ref: str, lib_id: str, defn: SymbolDef, pads: dict) -> list[str]:
    """What netlist.csv says about a part that its symbol cannot carry, both
    ways: a row for a pin the symbol does not have, and a pin without a row."""
    numbers = {str(q.number) for q in defn.pins}

    def plain(name: str) -> str:
        return name.replace("~{", "").replace("}", "").casefold()

    out: list[str] = []
    named: set[str] = set()
    for pad, row in pads.items():
        if pad in numbers:
            continue
        hits = sorted({str(q.number) for q in defn.pins if plain(q.name) == plain(pad)},
                      key=natural)
        if hits:
            named |= set(hits)
            out.append(f"{ref}.{pad} (line {row.line}) is a pin's name. Write its number, "
                       + (f"{hits[0]}" if len(hits) == 1
                          else f"in a row for each of {', '.join(hits)}")
                       + ", and keep the name in the PinName column")
        elif row.net != "NC":
            have = sorted(numbers, key=natural)
            out.append(f"{ref}.{pad} (line {row.line}) is on {row.net}, and {lib_id} has no pin "
                       f"{pad}: it has {', '.join(have[:12])}{' ...' if len(have) > 12 else ''}. "
                       f"Use a symbol that has it, or declare one under [[libs.symbols]]")
    dead = {str(q.number) for q in defn.pins if q.pin_type in ("no_connect", "unconnected")}
    out += [f"{ref}.{pad} (line {row.line}) is on {row.net}, and {lib_id} says nothing is joined to that "
            f"pin: KiCad would leave it out. Give it NC, or, where the datasheet does join it, declare "
            f"the symbol under [[libs.symbols]]"
            for pad, row in pads.items() if pad in dead and row.net != "NC"]
    bare = sorted(numbers - pads.keys() - named, key=natural)
    if bare:
        out.append(f"{ref}: no row for pin(s) {', '.join(bare)}. Every pin of every part gets a "
                   f"row; one that is meant to float gets the net NC, and the reason in Note")
    return out


# =============================================================================
# the drawing
# =============================================================================


def cell(defn: SymbolDef, unit: int, pads: dict) -> tuple[float, float, float, float]:
    """The room one unit takes round its origin: its pins and their labels."""
    xs, ys = [0.0], [0.0]
    for number, pin in unit_pins(defn, unit).items():
        row = pads.get(number)
        label = 4.0 + 1.2 * len(row.net) if row is not None and row.net != "NC" else 0.0
        xs.append(pin.x - label if pin.x < 0 else pin.x + label)
        ys.append(-pin.y)
    return min(xs) - MARGIN, min(ys) - MARGIN, max(xs) + MARGIN, max(ys) + MARGIN


def lay_out(cells: list[tuple[object, tuple]], left: float, top: float) -> tuple[dict, float]:
    """({key: (x, y)}, the y below the last row). Symbols in rows, each in a
    cell of its own size: on a fixed grid a large one reached its neighbour,
    and two pins at one point are one net."""
    def up(v: float) -> float:
        return round(math.ceil(v / GRID - 1e-9) * GRID, 2)

    at: dict = {}
    x, y, bottom = left, top, top
    for key, (x0, y0, x1, y1) in cells:
        if x > left and x + x1 - x0 > left + ROW:
            x, y = left, bottom
        at[key] = px, py = up(x - x0), up(y - y0)
        x, bottom = px + x1, max(bottom, py + y1)
    return at, bottom


# =============================================================================
# main
# =============================================================================


def main() -> int:
    ap = pass_parser("generate_schematic", board=False, schematic=True, netlist=True)
    args = ap.parse_args()

    cfg = load_config(args.config)
    if not cfg:
        fail(f"{args.config}: config not found or empty")
    cfg_dir = Path(args.config).resolve().parent

    def rel(p: str) -> Path:
        q = Path(p)
        return q if q.is_absolute() else (cfg_dir / q)

    libs = cfg.get("libs") or {}
    lib_name = libs.get("name")
    if not lib_name:
        fail("board.toml needs [libs] name — the project library make_libs vendors into")
    project_lib_dir = rel(libs.get("out_dir", "."))

    sc = cfg.get("schematic") or {}
    env_sym = os.environ.get("KICAD_SYMBOL_DIR")
    symbol_dirs = [rel(p) for p in (libs.get("symbol_dirs") or [])] or [
        Path(p) for p in ([env_sym] if env_sym else []) + DEFAULT_SYMBOL_DIRS
    ]
    register_libraries(project_lib_dir, symbol_dirs)

    bom = load_bom(rel(sc["bom"]), sc) if sc.get("bom") else {}

    pads = netlist_pads(Path(args.netlist), cfg)
    by_ref: dict[str, dict] = defaultdict(dict)
    for (ref, pad), row in pads.items():
        by_ref[ref][pad] = row
    refs = sorted(by_ref, key=lambda r: (r[0], len(r), r))
    nets = {row.net for row in pads.values()} - {"NC"}

    # Every part's symbol, held to its rows before anything is drawn.
    specs: dict[str, dict] = {}
    lib_ids: dict[str, str] = {}
    defs: dict[str, SymbolDef] = {}
    faults: list[str] = []
    for ref in refs:
        spec = specs[ref] = part_spec(cfg, ref)
        missing = [k for k in ("symbol", "footprint") if not spec.get(k)]
        if missing:
            faults += [f'no {k} for {ref}: add [parts.{ref}] {k} = "..." or a [[part_rules]] '
                       f"entry for its prefix" for k in missing]
            continue
        # A bare id means this project's library: make_libs vendors every
        # footprint into one library, so the board resolves them all there.
        lib_id = lib_ids[ref] = (spec["symbol"] if ":" in spec["symbol"]
                                 else f"{lib_name}:{spec['symbol']}")
        try:
            defs[ref] = SymbolDef.from_library(lib_id)
        except Exception as exc:        # noqa: BLE001 -- the library's own, several kinds
            faults.append(f"{ref}: {exc}")
            continue
        faults += (symbol_faults(ref, lib_id, defs[ref])
                   or netlist_faults(ref, lib_id, defs[ref], by_ref[ref]))
    if faults:
        fail(f"{len(faults)} problem(s) between {args.netlist} and the parts' symbols:\n  "
             + "\n  ".join(faults[:30])
             + (f"\n  ... and {len(faults) - 30} more" if len(faults) > 30 else ""))

    out = Path(args.schematic)
    out.parent.mkdir(parents=True, exist_ok=True)

    seed = str(sc.get("uuid_seed") or (cfg.get("board") or {}).get("name") or lib_name)
    with deterministic_uuids(seed):
        sch = Schematic(
            title=sc.get("title") or (cfg.get("board") or {}).get("name") or out.stem,
            date=str(sc.get("date", "")),
            revision=str(sc.get("revision", "A")),
            company=sc.get("company", ""),
            comment1=sc.get("comment1", ""),
            comment2=sc.get("comment2", "Generated from netlist.csv - do not hand-edit"),
        )

        # ---------------------------------------------------------------------
        # Placement. Featured parts (the big ICs) come first, in rows of their
        # own; everything else goes below. A symbol of several units (a dual
        # op amp, a gate package) is drawn unit by unit.
        # ---------------------------------------------------------------------
        featured = [r for r in dict.fromkeys(sc.get("featured_refs") or []) if r in by_ref]
        where: dict[tuple[str, int], tuple[float, float]] = {}
        below = 80.0
        for group in (featured, [r for r in refs if r not in featured]):
            cells = [((ref, unit), cell(defs[ref], unit, by_ref[ref]))
                     for ref in group for unit in range(1, defs[ref].unit_count() + 1)]
            at, below = lay_out(cells, 25.4, below)
            where.update(at)

        label_count = nc_count = 0
        for (ref, unit), (x, y) in where.items():
            spec, b = specs[ref], bom.get(ref, {})
            bom_value = b.get("value") or ""
            value = spec.get("value") or (
                bom_value if ref in featured else short_value(bom_value)
            ) or ref
            props = {**(b.get("properties") or {}), **(spec.get("properties") or {})}
            inst = sch.add_symbol(
                lib_ids[ref], x=x, y=y, ref=ref, value=value,
                footprint=f"{lib_name}:{spec['footprint'].split(':', 1)[-1]}",
                properties=props or None, unit=unit, dnp=bool(spec.get("dnp")),
            )

            # Connectivity: one global label per pin, on its connection point.
            # A pin netlist.csv marks NC gets a no-connect marker: without one
            # ERC says "Pin not connected" and a reviewer cannot tell a
            # deliberate no-connect from a pin someone forgot to wire.
            #
            # snap=False: on the drawing grid, a label for a pin that stands
            # between two grid points would be put beside the pin.
            for number, pin in unit_pins(defs[ref], unit).items():
                px, py = round(inst.x + pin.x, 2), round(inst.y - pin.y, 2)
                net = by_ref[ref][number].net
                if net == "NC":
                    sch.add_no_connect(px, py, snap=False)
                    nc_count += 1
                else:
                    # Point the label away from the symbol body.
                    sch.add_global_label(net, px, py, shape="passive", snap=False,
                                         rotation=180 if pin.x < 0 else 0,
                                         validate_connection=False)
                    label_count += 1

        # ---------------------------------------------------------------------
        # PWR_FLAGs so ERC knows a rail is externally driven.
        #
        # Only list the rails ERC cannot already see a driver for — one arriving
        # from a connector, one passing through a passive.  A rail whose source
        # pin is declared a power OUTPUT must NOT be listed: flagging it too
        # trips ERC's "two power outputs connected" rule.
        # ---------------------------------------------------------------------
        pwr_nets = list(dict.fromkeys(sc.get("pwr_flag_nets") or []))
        for net in pwr_nets:
            if net not in nets:
                fail(f"[schematic] pwr_flag_nets names {net!r}, which is not a net in the netlist")
        for i, net in enumerate(pwr_nets):
            x, y = 40 + i * 28, 60
            sch.add_pwr_flag(x, y)
            sch.add_global_label(net, x, y, shape="passive", validate_connection=False)

        for i, line in enumerate(sc.get("notes") or ["Generated from netlist.csv - do not hand-edit"]):
            sch.add_text(line, 40, 30 + i * 10)

        # Named .kicad_sch, because KiCad picks the reader by the extension.
        tmp_out = out.with_name(f".{out.stem}.partial.kicad_sch")
        try:
            sch.write(tmp_out)
            matched = verify(tmp_out, pads)
            os.replace(tmp_out, out)
        except BaseException:
            tmp_out.unlink(missing_ok=True)
            raise

    bare = sum(1 for (ref, pad), row in pads.items()
               if row.net == "NC" and not any(str(q.number) == pad for q in defs[ref].pins))
    log(f"Wrote {out.name}")
    log(f"  symbols       : {len(sch.symbols)} for {len(refs)} part(s)")
    log(f"  global labels : {label_count}")
    log(f"  no-connects   : {nc_count}" + (f", and {bare} pad(s) the symbol does not show" if bare
                                           else ""))
    log(f"  nets          : {len(nets)}")
    log(f"  read by KiCad : {matched} pin(s), each on the net netlist.csv gives it")

    emit(
        "generate_schematic",
        schematic=str(out),
        parts=len(refs),
        symbols=len(sch.symbols),
        global_labels=label_count,
        no_connects=nc_count,
        pwr_flags=len(pwr_nets),
        nets=len(nets),
        round_trip_nodes=matched,
        sidecars=[str(q) for q in (out.parent / "sym-lib-table",
                                   out.parent / "kicad_tools_pwr.kicad_sym") if q.exists()],
    )
    return 0


def verify(sch: Path, pads: dict) -> int:
    """Hold the written schematic, as KiCad reads it, to netlist.csv: every
    row on its net, every NC pin alone, and no pin without a row."""
    actual = schematic_nets(sch)
    wrong: list[str] = []
    matched = 0
    for (ref, pad), row in sorted(pads.items()):
        got = actual.get((ref, pad))
        if row.net == "NC":
            if got is not None and not got.startswith("unconnected-"):
                wrong.append(f"{ref}.{pad}: netlist.csv says NC, KiCad reads {got}")
                continue
        elif got != row.net:
            wrong.append(f"{ref}.{pad}: netlist.csv says {row.net}, KiCad reads "
                         + (f"{got}" if got is not None else "no such pin"))
            continue
        matched += got is not None
    wrong += [f"{ref}.{pad}: KiCad has this pin on {net}, netlist.csv has no row for it"
              for (ref, pad), net in sorted(actual.items()) if (ref, pad) not in pads]
    if wrong:
        fail(f"the schematic does not carry the netlist, so no board is built from it. "
             f"{len(wrong)} pin(s) differ:\n  " + "\n  ".join(wrong[:20])
             + (f"\n  ... and {len(wrong) - 20} more" if len(wrong) > 20 else ""))
    return matched


if __name__ == "__main__":
    if os.environ.get("PYTHONHASHSEED") != "0":
        # kicad_tools copies the fields of a derived symbol in the order of a
        # set, so two runs over one netlist wrote two different files.
        os.execve(sys.executable, [sys.executable, *sys.argv],
                  {**os.environ, "PYTHONHASHSEED": "0"})
    sys.exit(main())
