"""Critical nets: the one reader of ``[[route.critical]]``.

A critical net is one whose copper decides whether the circuit works: a
switching node, a regulator's feedback, a clock, a differential pair, an
antenna feed. Left to the autorouter it gets whatever path was free. So a
board DECLARES them, as classes, and three things read the declaration from
here and nowhere else:

  * the pre-route (``route.py`` -> ``finish_routes.py``): each class is laid
    first, in the order written, at its own width, on its own layers, and
    locked, so the autorouter only ever gets what is left;
  * the gates (``critical_nets.py`` on the board, ``validate_gerbers.py`` on
    the fab package): every net is measured against its class;
  * the review render (``render_critical.py``): one picture per net.

board.toml
----------
::

    [[route.critical]]
    name   = "switch_node"            # class name, unique
    nets   = ["PH"]                   # names, or patterns with * and ?
    reason = "hot loop of the buck: short, wide, one layer"
    width_mm      = 0.5               # laid at this width; nothing thinner passes
    layers        = ["F_Cu"]          # the only layers its tracks may use
    max_vias      = 0
    max_length_mm = 12.0              # per net, all its tracks summed
    clearance_mm  = 0.3               # to other nets' tracks and vias...
    escape_mm     = 1.0               # ...beyond this distance from its own pads
    over_plane    = { net = "GND", layer = "In1_Cu", max_gap_mm = 0.0 }
    max_skew_mm   = 0.5               # two nets: their lengths may differ by this

Only ``name``, ``nets`` and ``reason`` are required. A limit that is not
written is not checked. A pattern that matches no net in netlist.csv fails:
a rule that silently applies to nothing is the defect this exists to stop.

A board with nothing critical says so, once, with a reason::

    [route]
    critical_none = "LED matrix and headers only: no switcher, clock or pair"

and a pin the detector below asks about that is not critical is answered
by name, never by switching the detector off::

    [[route.critical_accept]]
    net    = "SW1"
    reason = "a push button, not a switch node"

The detector
------------
``undeclared()`` reads the PinName column of netlist.csv for the names that
datasheets give the pins these nets hang on (SW / LX / PH, BOOT, FB, XIN /
XOUT / OSC, D+ / D-, ANT / RF, ...). It is a prompt, not a proof: it cannot
find a critical net whose pins are named otherwise, and it does not try.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import _netlist
import _schema
from _rules import net_matches

KEYS = {*_schema.TABLES["route.critical"].keys, "over_plane", *_schema.NOTES}
PLANE_KEYS = {*_schema.TABLES["route.critical.over_plane"].keys, *_schema.NOTES}

# Pin names, as datasheets print them -> what kind of net hangs there.
# Matched against the whole pin name, case-insensitive, with "_", "-", "/"
# and digits dropped (so SW1, LX_2, XTAL-IN, OSC32_IN match) and a trailing
# + or - read as P or M (D+ is DP).
PIN_ROLES: list[tuple[str, str]] = [
    (r"SW|LX|PH|PHASE|SWITCH", "switching node"),
    # one per half-bridge on a class-D amplifier: BST_A+, BSTB-, BOOT_L
    (r"(?:C?BOOT|BST|BOOST)[A-Z]?[PM]?", "bootstrap"),
    (r"FB|VFB|FEEDBACK|VSENSE", "regulator feedback"),
    (r"XTAL|XTALIN|XTALOUT|XIN|XOUT|XI|XO|OSCIN|OSCOUT|OSC|XTALP|XTALN|XTAL32KP|XTAL32KN",
     "crystal / clock"),
    # MCLK is looked for separately, in the name as written: see _MCLK
    (r"CLKIN|CLKOUT|XCLK|REFCLK", "master clock"),
    (r"DP|DM|USBDP|USBDM|USBP|USBN|USBM", "USB pair"),
    (r"ANT|RF|RFIO|RFOUT|RFIN|LNAIN|ANTENNA", "antenna / RF"),
]
_ROLE_RE = [(re.compile(rf"^(?:{pat})$", re.I), role) for pat, role in PIN_ROLES]


class CriticalError(ValueError):
    """A declaration that cannot be honoured. The message is for the log."""


@dataclass
class CritClass:
    name: str
    nets: list[str]                 # resolved, in netlist order
    patterns: list[str]
    reason: str
    width_mm: float | None = None
    layers: list[str] | None = None         # as written (F_Cu / F.Cu)
    max_vias: int | None = None
    max_length_mm: float | None = None
    clearance_mm: float | None = None
    escape_mm: float = 1.0
    over_plane: dict | None = None
    max_skew_mm: float | None = None

    def as_dict(self) -> dict:
        d = {"name": self.name, "nets": self.nets, "reason": self.reason}
        for k in ("width_mm", "layers", "max_vias", "max_length_mm", "clearance_mm",
                  "over_plane", "max_skew_mm"):
            v = getattr(self, k)
            if v is not None:
                d[k] = v
        if self.clearance_mm is not None:
            d["escape_mm"] = self.escape_mm
        return d


@dataclass
class Critical:
    classes: list[CritClass] = field(default_factory=list)
    none_reason: str | None = None
    accepts: list[dict] = field(default_factory=list)

    @property
    def nets(self) -> list[str]:
        """Every critical net, in pre-route order (class order, then written)."""
        return [n for c in self.classes for n in c.nets]

    def class_of(self, net: str) -> CritClass | None:
        for c in self.classes:
            if net in c.nets:
                return c
        return None


def canon_layer(name: str) -> str:
    """F.Cu and F_Cu are one layer; compare them in this form."""
    return str(name).replace(".", "_")


def net_names(netlist: str | Path) -> list[str]:
    """Net names in netlist.csv, first appearance order, NC left out."""
    seen: dict[str, None] = {}
    for net, _ref, _pin, _pname in pin_rows(netlist):
        if net != "NC":
            seen.setdefault(net, None)
    return list(seen)


def pin_rows(netlist: str | Path) -> list[tuple[str, str, str, str]]:
    """[(net, ref, pin, pin_name)]. A netlist without a PinName column gives
    empty names, which declaration() does not take for an answer."""
    try:
        return [(r.net, r.ref, r.pin, r.name) for r in _netlist.load(netlist)]
    except _netlist.NetlistError as exc:
        raise CriticalError(str(exc)) from None


def load(cfg: dict, nets: list[str]) -> Critical:
    """Parse and resolve ``[[route.critical]]`` against the board's nets.

    Raises CriticalError on anything a reviewer would have to guess at: an
    unknown key, a class with no reason, a pattern that matches no net, a
    net claimed by two classes, a limit that is not a number.
    """
    route = cfg.get("route") or {}
    raw = route.get("critical") or []
    if not isinstance(raw, list):
        raise CriticalError("[[route.critical]] must be an array of tables")
    out = Critical()
    none_reason = route.get("critical_none")
    if none_reason is not None:
        if not str(none_reason).strip():
            raise CriticalError("[route] critical_none needs the reason, in words")
        if raw:
            raise CriticalError("[route] critical_none is set and [[route.critical]] "
                                "declares classes: one or the other")
        out.none_reason = str(none_reason).strip()
    claimed: dict[str, str] = {}
    names: set[str] = set()
    for i, e in enumerate(raw, 1):
        where = f"[[route.critical]] #{i}"
        if not isinstance(e, dict):
            raise CriticalError(f"{where}: not a table")
        unknown = sorted(set(e) - KEYS)
        if unknown:
            raise CriticalError(f"{where}: unknown key(s) {unknown}; known: {sorted(KEYS)}")
        name = str(e.get("name") or "").strip()
        if not name or not re.fullmatch(r"[A-Za-z0-9_\-]+", name):
            raise CriticalError(f"{where}: needs a name (letters, digits, _ and -)")
        if name in names:
            raise CriticalError(f"{where}: class name {name!r} is used twice")
        names.add(name)
        where = f"[[route.critical]] {name!r}"
        if not str(e.get("reason") or "").strip():
            raise CriticalError(f"{where}: needs a reason, in words")
        pats = e.get("nets")
        if not isinstance(pats, list) or not pats or not all(isinstance(p, str) and p for p in pats):
            raise CriticalError(f"{where}: nets must be a non-empty list of names or patterns")
        resolved: list[str] = []
        for p in pats:
            hit = [n for n in nets if net_matches(n, [p])]
            if not hit:
                raise CriticalError(f"{where}: {p!r} matches no net in the netlist")
            for n in hit:
                if n in claimed and claimed[n] != name:
                    raise CriticalError(f"{where}: net {n!r} is already in class {claimed[n]!r}")
                if n not in resolved:
                    resolved.append(n)
                claimed[n] = name
        c = CritClass(name=name, nets=resolved, patterns=list(pats), reason=str(e["reason"]).strip())
        for k in ("width_mm", "max_length_mm", "clearance_mm", "escape_mm", "max_skew_mm"):
            if k in e:
                try:
                    v = float(e[k])
                except (TypeError, ValueError):
                    raise CriticalError(f"{where}: {k} must be a number") from None
                if v < 0 or (k in ("width_mm", "max_length_mm") and v == 0):
                    raise CriticalError(f"{where}: {k} must be positive")
                setattr(c, k, v)
        if "max_vias" in e:
            if isinstance(e["max_vias"], bool) or not isinstance(e["max_vias"], int) or e["max_vias"] < 0:
                raise CriticalError(f"{where}: max_vias must be a whole number, 0 or more")
            c.max_vias = e["max_vias"]
        if "layers" in e:
            ly = e["layers"]
            if not isinstance(ly, list) or not ly or not all(isinstance(x, str) and x for x in ly):
                raise CriticalError(f"{where}: layers must be a non-empty list of layer names")
            c.layers = list(ly)
            if len({canon_layer(x) for x in ly}) == 1 and c.max_vias is None:
                c.max_vias = 0          # one layer allowed: a via has nowhere to go
        if "over_plane" in e:
            op = e["over_plane"]
            if not isinstance(op, dict) or set(op) - PLANE_KEYS or not op.get("net") or not op.get("layer"):
                raise CriticalError(f"{where}: over_plane needs net and layer "
                                    f"(and optionally max_gap_mm)")
            if op["net"] not in nets:
                raise CriticalError(f"{where}: over_plane net {op['net']!r} is not in the netlist")
            c.over_plane = {"net": str(op["net"]), "layer": str(op["layer"]),
                            "max_gap_mm": float(op.get("max_gap_mm", 0.0))}
        if c.max_skew_mm is not None and len(c.nets) != 2:
            raise CriticalError(f"{where}: max_skew_mm compares two nets; this class has "
                                f"{len(c.nets)} ({c.nets})")
        out.classes.append(c)

    acc = route.get("critical_accept") or []
    if not isinstance(acc, list):
        raise CriticalError("[[route.critical_accept]] must be an array of tables")
    for i, a in enumerate(acc, 1):
        if not isinstance(a, dict) or not a.get("net") or not str(a.get("reason") or "").strip():
            raise CriticalError(f"[[route.critical_accept]] #{i} needs net and reason")
        if set(a) - {"net", "reason", *_schema.NOTES}:
            raise CriticalError(f"[[route.critical_accept]] #{i}: only net and reason")
        if a["net"] not in nets:
            raise CriticalError(f"[[route.critical_accept]] #{i}: net {a['net']!r} is not "
                                f"in the netlist (stale entry?)")
        if a["net"] in claimed:
            raise CriticalError(f"[[route.critical_accept]] #{i}: net {a['net']!r} is "
                                f"declared critical in class {claimed[a['net']]!r}")
        out.accepts.append({"net": str(a["net"]), "reason": str(a["reason"]).strip()})
    return out


# Short names that are also port names once a digit follows (PH3 is a GPIO,
# DP1 a display lane): these match only as written, with no digit.
_NO_DIGIT = {"PH", "DP", "DM", "RF", "XI", "XO"}


# A port pin of a processor (PA0, GPIO-PC13). See `_processor`.
_PORT = re.compile(r"(?<![A-Z])P([A-Z])\d{1,2}(?!\d)")


# A master clock, wherever in the name it is written (I2S1_MCLK2_OUT), but as
# a word of its own: a letter straight before it makes another word, and
# PDMCLK is the bit clock of a PDM microphone, not a master clock.
_MCLK = re.compile(r"(?<![A-Z])MCLK")


def pin_role(pin_name: str) -> str | None:
    """What a pin of this name usually carries, or None."""
    s = pin_name.strip().upper()
    if _MCLK.search(s):
        return "master clock"
    if s.endswith("+"):
        s = s[:-1] + "P"
    elif s.endswith("-") and len(s) > 1:
        s = s[:-1] + "M"
    s = re.sub(r"[_\-/ ]", "", s)
    bare = re.sub(r"\d", "", s)
    for rx, role in _ROLE_RE:
        if rx.match(s) or (bare != s and bare not in _NO_DIGIT and rx.match(bare)):
            return role
    return None


def _processor(pin_names: list[str]) -> bool:
    """Does a part with these pins have ports? PG1 and PG2 alone are the
    power-good pins of a regulator, and PH1 and PH2 its phases."""
    ports = {m[1] for name in pin_names for m in _PORT.finditer(name.upper())}
    return len(ports - {"G", "H"}) > 1


def suspects(netlist: str | Path, skip_nets: set[str] | None = None) -> list[dict]:
    """Nets a pin name says may be critical: [{net, role, pins:[ref.pin(name)]}].

    A net with one pin goes nowhere and is left out. ``skip_nets`` is for
    what cannot be a signal route at all (the pour nets).

    BOOT0 and PH1 are a strap and a port on a processor, and a bootstrap pin
    and a phase on a regulator with several outputs. Which one it is, the
    part's other pins say.
    """
    skip = set(skip_nets or ())
    by_net: dict[str, dict] = {}
    count: dict[str, int] = {}
    rows = pin_rows(netlist)
    names: dict[str, list[str]] = {}
    for _net, ref, _pin, pname in rows:
        names.setdefault(ref, []).append(pname)
    processors = {ref for ref, have in names.items() if _processor(have)}
    regulators = {ref for ref, have in names.items() if ref not in processors
                  and any(pin_role(pname) == "bootstrap" for pname in have)}
    for net, ref, pin, pname in rows:
        if net == "NC":
            continue
        count[net] = count.get(net, 0) + 1
        role = pin_role(pname)
        if role == "bootstrap" and re.search(r"\d", pname) and ref in processors:
            role = None
        elif ref in regulators and re.fullmatch(r"PH[_ ]?\d+", pname.strip(), re.I):
            role = "switching node"
        if role:
            d = by_net.setdefault(net, {"net": net, "role": role, "pins": []})
            d["pins"].append(f"{ref}.{pin} ({pname})")
    return [d for n, d in by_net.items() if count[n] > 1 and n not in skip]


def undeclared(crit: Critical, netlist: str | Path, skip_nets: set[str] | None = None) -> dict:
    """What the detector found that the board has not answered for.

    Returns {"open": [suspect...], "stale_accepts": [net...], "answered": n,
    "named_pins": how many pins have a name at all (`~` is a library's "none"),
    "poured": [suspect...]} -- the last being suspects that are pour nets,
    which no track rule can hold and which are therefore only reported.
    ``critical_none`` answers nothing by itself when the detector finds
    something: a board with a switch node is not a board with nothing
    critical, whatever the sentence says. Each one is declared or accepted.
    """
    found = suspects(netlist, skip_nets)
    poured = [s for s in suspects(netlist) if s["net"] in set(skip_nets or ())]
    declared = set(crit.nets)
    accepted = {a["net"] for a in crit.accepts}
    open_ = [s for s in found if s["net"] not in declared and s["net"] not in accepted]
    stale = sorted(accepted - {s["net"] for s in found})
    return {"open": open_, "stale_accepts": stale, "poured": poured,
            "answered": len(found) - len(open_), "found": len(found),
            "named_pins": sum(1 for _n, _r, _p, pname in pin_rows(netlist) if pname not in ("", "~"))}
