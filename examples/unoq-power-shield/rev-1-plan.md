# rev-1 plan — UNO Q power & I/O demo shield

**Status:** rebuilt 2026-12-31 (last section). Every gate passes; unfabricated. Still to do before an order: the last
section's list.
**Date:** 2026-08-30 (rebuilt 2026-09-30, 2026-12-22 and 2026-12-31)

## Scope

A power and I/O demo shield for the Arduino UNO Q, built as this repo's
known-good example board. Screw-terminal VIN (7–24 V) feeds the UNO Q's own
VIN pin and a local 5 V buck; an INA226 reports the whole stack's current
and voltage over I²C; four BSS138 channels level-shift between the UNO Q's
3.3 V headers and 5 V peripherals; Qwiic passthrough; RGB status LED. Cheap
and boring on purpose — its job is to exercise every check in `board.toml`
for a reason a first-time user can see, not to be clever.

## Defect it fixes

First revision — no respin history. One rule here exists because of a defect
on another board: rev D2 of a previous project shipped fiducials as bare
copper dots with no X2 `AperFunction` tag, so gerber-level checking could
not see them. The fiducials gate below requires the tag, verified by
`validate_gerbers` reporting them found.

## Coordinate frame

All coordinates below are the **UNO Q fab frame**: portrait, origin at the
bottom-left of the top view, X across the 53.34 mm width (JANALOG west,
JDIGITAL east), Y along the 68.58 mm length, antenna/USB-C edge at
Y = 68.58. The shield uses the same frame — stacked, shield (x, y) sits
directly over UNO Q (x, y).

## Requirements

Sources: `docs/datasheets/ABX00162-ABX00173-datasheet.pdf` (the UNO Q
datasheet, page numbers as printed), `ABX00162-full-pinout.pdf`,
`ABX00162-schematics.pdf` (sheet numbers), and the fab data inside
`ABX00162-cad-files.zip` (Allegro gerbers + NC drill, the exact files
Arduino manufactures from). Firmware does not exist yet; derived lines are
marked `ASSUMED`.

| # | Requirement | Source |
| - | ----------- | ------ |
| R1 | Outline 68.58 × 53.34 mm, UNO form factor, chamfered corners at the Y=0 end | datasheet §12 p.35 |
| R2 | 4 mounting holes Ø3.2 mm NPTH at (50.80, 53.34), (35.56, 2.54), (7.62, 2.54), (2.54, 54.61) — fixed by the UNO pattern, not ours to choose | drill file `48DMVQAD1_SGB-20250729a4-1-8.drl` T08 block (3.200 mm NON_PLATED ×4); datasheet §12 "4x R1.6" |
| R3 | Header pins Ø1.05 PTH, 2.54 pitch, four strips: JANALOG power 8-pin X=2.54, Y 40.64→22.86 (BOOT, IOREF, RESET, +3V3, +5V, GND, GND, VIN); JANALOG analog 6-pin X=2.54, Y 17.78→5.08 (A0→A5); JDIGITAL 10-pin X=50.80, Y 49.78→26.92 (D21, D20, AREF, GND, D13→D8); JDIGITAL 8-pin X=50.80, Y 22.86→5.08 (D7→D0) | same drill file T04 block (starts + R-code repeats, 32 pins total); pin order from full-pinout p.1 |
| R4 | VIN accepts 7–24 V; the UNO Q's own VIN pin (JANALOG pin 8) takes the same range and feeds the Q's internal buck | datasheet §3.1 p.10, §3.2 p.11 |
| R5 | All shield-facing logic is 3.3 V. A0/A1 not 5 V-tolerant in any mode; ~D3 (PB0) is TT-type, 3.6 V max even in digital mode; other digital pins 5 V-tolerant as inputs only | datasheet §9 p.21, §9.6 note pp.28–29; full-pinout p.1 warning |
| R6 | Shield I²C = I2C2 on D20 (SDA, PB11) / D21 (SCL, PB10). The UNO Q already has 2.2 kΩ pull-ups to 3.3 V on these lines — the shield adds none | datasheet §9.6 p.28; schematics sheet 20 ("IO"), R2642/R2643 2.2K to PWR_3P3V on MCU_I2C2_*_CONN |
| R7 | Wi-Fi PCB antenna occupies X 0.76–22.1, Y 63.9–68.07 (top-left corner, meandered trace). Shield keepout over it, all copper layers, pads included: **X 0–26, Y 61–68.58** | `top.art` gerber copper extraction + 600 DPI render; module WCBN3536A location full-pinout p.1; datasheet §2.2.2 p.7 "shared PCB antenna" |
| R8 | The Q's VIN input already carries reverse-polarity protection (verified at −24 V) and a 24 V TVS — the shield does not duplicate the TVS, but must protect its *own* electronics from reversal | datasheet §3.1 p.10; schematics sheet 20, D26201 PJGBLC24C on DC_IN |
| R9 | +5V header pin is USB VBUS passthrough (power only); IOREF mirrors 3.3 V, output-only, never back-fed. The shield passes both through untouched | datasheet §9.7 p.29 |
| R10 | Max component height on the UNO Q top side is 8.5 mm (the headers themselves); USB-C region ~3 mm. Shield bottom side: no parts (SMT top-only), so stacking clears | datasheet §12 p.35 side view (`ASSUMED`: 8.5 mm = header height, the drawing does not label which part) |
| R11 | Shield 5 V rail budget 1.5 A continuous / 2 A peak for user loads | `ASSUMED` — design choice |
| R12 | INA226 at I²C address 0x40 (A0=A1=GND), measuring total stack VIN current + bus voltage; ALERT open-drain to ~D3 with 10 k pull-up to 3.3 V (D3 is safe for it precisely because ALERT never exceeds 3.3 V — the pin you must not put 5 V on) | INA226 ds pin table + address Table 6-2; `ASSUMED` role |
| R13 | 4 shifted channels on D2, D4, D7, D8 (plain GPIOs; D4 doubles as FDCAN1_TX — CAN unusable while shield IO2 (`LV2`/`HV2`) is in use, documented) | full-pinout p.1; `ASSUMED` pin choice |
| R14 | RGB LED on ~D9/~D10/~D11 (TIM4_CH3/TIM4_CH4/TIM1_CH3N PWM), active-low, common-anode to shield 5 V; firmware must drive pins open-drain (or Hi-Z for OFF) because ~D9/~D10/~D11 are 5 V-tolerant FT pins when Hi-Z and 5 V − 3.3 V = 1.7 V sits at Red's forward-current knee in push-pull HIGH | full-pinout p.1; XL-1615 ds p.4, p.6, p.8; `ASSUMED` pin choice |
| R15 | JLCPCB SMT assembly, top side only; screw terminals THT-assembled; header positions DNP (user fits stacking headers — JLC cannot source them) | constraint from Phase 0 |
| R16 | 4-layer: L2 solid GND plane, L3 power plane — both routing-banned | design choice for the `planes` rule |

## Parts

All availability and Basic/Extended status checked against JLCPCB's own
component endpoint on 2026-08-30 (`componentLibraryType`: base/expand).
Datasheets in `docs/datasheets/`.

| RefDes | Part | LCSC | Lib | Price | Stock | Why | Datasheet |
| ------ | ---- | ---- | --- | ----- | ----- | --- | --------- |
| U1 | TPS54331DDAR buck, 3.5–28 V in, 3 A, SO-8 PowerPAD | C90761 | ext | $0.52 | 45k | 24 V max input needs ≥28 V part; **exposed pad is required** (it is what the thermal-via rule checks); TI ds has a full design procedure + layout guide | TPS54331DDAR.pdf (§ "3.5 to 28-V input", PowerPAD) |
| U2 | INA226AIDGSR current/power monitor, VSSOP-10 | C49851 | ext | $0.86 | 81k | senses 0–36 V common mode — 12 V margin over 24 V VIN; ±81.92 mV shunt range; 16 addresses | INA226AIDGSR.pdf (§ "0V to 36V", shunt range table) |
| Q1–Q4 | BSS138LT1G N-FET, SOT-23 | C82045 | ext | $0.044 | 708k | classic bidirectional shifter; V_GS(th) 0.5–1.5 V works from a 3.3 V gate; no edge-rate one-shots to misfire on breadboard wiring | BSS138LT1G.pdf (V_GS(th) 0.5–1.5 V) |
| Q5 | AO4407A P-FET −30 V −12 A, SOIC-8 | C2841482 | ext | $0.13 | 159k | reverse-polarity protection at the terminal; R_DS(on) <13 mΩ @ −10 V → 0.2 W at 4 A | AO4407A.pdf (V_DS −30 V, V_GS ±25 V) |
| D1 | SS34 Schottky 40 V 3 A, SMA | C8678 | **base** | ~$0.02 | 4.9M | TPS54331 is non-synchronous — external catch diode; 40 V > 24 V in, V_F 0.55 V @ 3 A | SS34.pdf |
| D2 | BZT52C12 zener 12 V, SOD-123 | C173429 | ext | ~$0.01 | 358k | clamps Q5's V_GS: at 24 V input the gate would sit 1 V from the ±25 V abs max — no margin without it | BZT52C12.pdf; AO4407A.pdf V_GS spec |
| D3 | XL-1615RGBC-RF RGB LED, 1.6×1.5, common anode | C965840 | ext | $0.02 | 571k | pin 2 = common anode (drawing p.8 — the drawing wins), 20 mA/die max; driven at ~6–9 mA | XL-1615RGBC-RF.pdf p.3, p.8 |
| L1 | SWPA6045S100MT 10 µH, 6045 | C79272 | ext | ~$0.10 | 13k | I_sat 3.20 A > 1.9 A worst-case peak; I_rms 2.45 A > 1.5 A budget; DCR 62 mΩ | SWPA-series-Sunlord.pdf (6045S100MT row) |
| R_sh | HoYLR2512-3W-10mR-1% shunt | C5375464 | ext | $0.055 | 155k | 40 mV @ 4 A — half of INA226 full scale; 0.16 W of a 3 W rating | HoYLR2512-3W-10mR.pdf |
| J1, J2 | KF301-5.0-2P screw terminal (VIN in; 5 V out) | C474881 | ext | $0.10 | 91k | THT, 5.0 mm pitch, the boring reliable choice | KF301-5.0-2P.pdf |
| J3, J4 | SM04B-SRSS-TB JST-SH 4-pin (Qwiic ×2, daisy-chain) | C160404 | ext | $0.21 | 74k | genuine JST; Qwiic passthrough on I2C2 + 3V3 + GND | SM04B-SRSS-TB.pdf |
| — | 0603 passives (10 k pulls ×~10, LED resistors ×3, buck R/C set), fiducials | — | base | — | — | exact base-library codes picked at netlist time with values from the TPS54331 design procedure | — |
| — | headers: 4 strips per R3, DNP | — | — | — | — | plated holes only; user fits an Arduino stacking-header kit | — |

Extended-part lines: 11 (10 rows in the table above plus C1/C2 4.7 µF 50 V X7R `C51205`, ~$3 loading fee each at JLC — noted in the README
cost estimate; every remaining line is Basic or DNP).

**Rejected:**

- *MP1584EN* (C15051) — also SOIC-8-EP and workable, but $2.92 vs $0.52,
  thinner stock, and a far weaker datasheet than TI's for teaching.
- *TPS54202* (C191884, $0.24) — cheaper, but SOT-23-6 with **no exposed
  pad**: it would delete the very thermal-via lesson the board exists for.
- *INA219* — 26 V absolute max bus voltage against a 24 V nominal input; an
  unloaded 24 V wall supply drifts higher than that. INA226's 36 V removes
  the class of failure.
- *TXS0104E* — one part instead of twelve, but its edge-rate accelerators
  glitch on capacitive/breadboard loads, which is exactly how a first-time
  user will wire it. BSS138 pairs are slow and unkillable.
- *WS2812-class addressable RGB* — would have showcased the level shifter
  (its data threshold genuinely needs 5 V logic), but WS2812 timing through
  a BSS138+10k shifter is marginal — a first-build trap, not a demo.
- *AO3401A* (C15127, Basic) — the only Basic P-FET candidate, but SOT-23 at
  ~55 mΩ would dissipate ~0.9 W at 4 A. Not survivable; the Extended
  AO4407A stays.

## Architecture

```
J1 VIN(7-24V) ── Q5 (P-FET, reverse) ── Rsh 10 mΩ ──┬── UNO Q VIN pin (JANALOG 8)
                 gate: 10k to GND,                   └── U1 TPS54331 ── L1 ── 5V rail
                 BZT52C12 clamps VGS      INA226 across Rsh,                 │
                                          VBUS sense downstream,      ┌──────┴──────┐
                                          I²C2 (D20/D21), addr 0x40,  J2 5V out   HV side of Q1-Q4
                                          ALERT → ~D3 (10k to 3V3)                 (LV side → D2,D4,D7,D8;
                                                                                    LV pull-ups to +3V3 pin)
RGB: 5V ── XL-1615 anode; R,G,B cathodes ── 330R ── ~D9/~D10/~D11 (active-low)
Qwiic ×2: I2C2 + 3V3 + GND (pull-ups are the UNO Q's own 2.2k — none here)
All 32 header pins pass through; +5V-USB and IOREF untouched (R9).
```

The INA226 sits **upstream of the split**, so it reports the whole stack's
consumption — UNO Q included — which is the demo: the shield tells you what
the system draws.

Power-source matrix (for the README): USB-C only → Q runs, shield logic
dead (by design, 5 V rail needs VIN); VIN only → everything runs, Q powered
through its VIN pin; both → Q diode-ORs internally (datasheet §3.1), no
contention because the shield never drives the 5 V or 3V3 header pins.

## Capacity math

- **Total VIN current, worst case (7 V input):** UNO Q ≤ 15 W (assumed from
  its USB-C 5 V/3 A contract, §3.1) ÷ 0.9 buck η ÷ 7 V = 2.4 A, plus shield
  5 V × 1.5 A ÷ 0.9 ÷ 7 V = 1.2 A → **3.6 A; design to 4 A**.
- **IPC-2221 trace width, 1 oz external, ΔT = 10 °C:**
  A = (I / (0.048 · 10^0.44))^(1/0.725) mil². 4 A → 110 mil² → **2.0 mm**;
  1.5 A → 28 mil² → 0.53 mm → 0.8 mm design width. Because the narrowest
  power-net pads (INA226 sense pins) are 0.3 mm wide, `board.toml` enforces
  a **0.30 mm** trace-width floor on surface power hops while carrying the
  4 A / 1.5 A bulk current on the In2 plane, bounded F.Cu pours and, for the
  switch node, a 0.8 mm track. `[[nets.power.path]]` measures what is left of
  them at the narrowest place (last section).
- **Shunt:** 40 mV @ 4 A = 49 % of INA226 ±81.92 mV range; 0.16 W of 3 W;
  LSB 2.5 µV → 0.25 mA resolution.
- **Buck ripple/peaks (worst at 24 V in):** ΔI = 5 V·(1−5/24)/(10 µH·570 kHz)
  = 0.69 A p-p → peak 1.5 + 0.35 = **1.9 A < 3.2 A I_sat**; I_rms ≤ 1.5 A
  < 2.45 A rating.
- **Buck thermals:** ~0.6–0.8 W loss at 1.5 A/24 V (conduction 80 mΩ HS +
  switching, per ds efficiency section); PowerPAD with stitched vias
  θJA ≈ 42 °C/W → ΔT ≈ 25–35 °C. Fine to 60 °C ambient (the Q's own
  operating ceiling, §3.2). Thermal via count per TI layout guideline —
  gate below.
- **Q5:** 13 mΩ @ V_GS −10 V → 0.21 W at 4 A in SOIC-8. V_GS clamped ~12 V
  by D2 (abs max ±25 V — unclamped at 24 V input leaves 1 V margin: not
  acceptable).
- **Level shifter:** 10 k pulls × ~30 pF ≈ 0.3 µs rise → good to ~300 kHz.
  Not for NeoPixels or fast SPI; the README says so.
- **RGB:** (5 − V_F − V_OL)/330 Ω ≈ 6–9 mA per die vs 20 mA max (XL-1615 ds
  p.4: V_F Red 1.8–2.4 V, Green/Blue 2.6–3.4 V @ 20 mA). Drive ~D9/~D10/~D11
  open-drain (or Hi-Z for OFF) rather than 3.3 V push-pull HIGH, since
  5 V − 3.3 V = 1.7 V sits near Red's turn-on knee (ds p.6).

## Board rules this design exercises (→ board.toml)

| Rule | Physical reason here |
| --- | --- |
| thermal vias | U1's PowerPAD is the only path that keeps the buck ≤35 °C over ambient |
| power width ≥0.3 mm + F.Cu pours | VIN carries up to 4 A, but the 0.8 mm the IPC-2221 math implies cannot enter a 0.3 mm pad (the rev-D lesson). Surface power tracks are short hops at 0.3; the current path is the In2 plane plus the bounded F.Cu pours, whose cross-section satisfies the math. Rationale in `board.toml [nets.power]` |
| nine power paths | the floor says nothing about where a large current goes: `[[nets.power.path]]` holds the copper between two parts to the widths of the capacity math |
| mounting holes 4×3.2 | fixed by the UNO drill file, coordinates in R2 |
| planes In1/In2 | solid GND under the switcher; power plane |
| keepout X 0–26, Y 61–68.58 | the UNO Q's Wi-Fi antenna is directly below — copper there detunes the radio |
| fiducials 3, X2-tagged | JLC assembly; and the rev D2 lesson: untagged fiducials are invisible to the checker |

## Gates — all must pass before ordering

Measured on the package of 2026-12-31. Two can only close at order time; the
history is in the sections that follow.

- [x] Schematic round-trip diff clean against `netlist.csv` (159/159 nodes)
- [x] ERC clean (0 errors)
- [x] Pad angles verified (`fix_pad_angles --check`: all footprints with
      library pads match footprint rotation + library angle)
- [x] DRC run 5+ times, comparing which violations appear — 5 identical
      runs: 2 errors in 2 kinds (both enforced by `[[drc.accept]]` in
      `board.toml`, 0 stale entries), **0 unconnected**, **0 clearance
      violations**, **0 dangling vias**, no unstable kinds.
- [x] Power paths: all nine as wide as the capacity math asks
- [x] `validate_gerbers` PASS with this board's `board.toml` — 30 passed, 0 failed, 1 SKIP (no RF budget),
      including `package/source`, IPC-D-356 netlist parity (159/159 pins)
      and the `assembly` verdict
- [x] `check_placement` PASS — 12 passed, 0 failed. Every edge-mating
      connector (J1, J2 screw terminals; J3, J4 Qwiic) reaches its edge,
      opens outward, and has a clear mating corridor; vertical stacking
      headers (J5, J10–J13) have bottom-side access rings checked (with
      acknowledged fixed UNO screw-head grazes); antenna keepout clear of
      tracks, vias, pads and pour in the board file as well as the gerbers
- [x] Antenna keepout verified **in the gerbers** (not the KiCad file) —
      `keepouts/unoq_wifi_antenna` clear on all 4 layers
- [x] Thermal vias under U1 ≥ the TI layout guideline count — 4/4 in the
      PowerPAD region
- [x] Fiducials found by the checker (proves X2 AperFunction tags) — 3
      found, 10.13 mm off-axis
- [x] Shield drill pattern matches R2/R3 coordinates exactly — checker
      `drill/mounting-holes` 4×3.2 mm at the UNO drill positions,
      `frame/origin` within 0.000 mm
- [x] Every part in stock (verified against JLC 2026-12-31, all 24 lines)
      — **re-verify at order time**
- [ ] Ordered files committed byte-for-byte (open until the order is
      actually placed)
- [x] README carries the CC BY-SA 4.0 attribution for Arduino's documents

### Change after sign-off — 2026-09-02, silkscreen only

Four `[[silk.text]]` markings were printing on pads, and J5's named the
wrong rail (`3.3V LOGIC` on the 5 V side of the level shifters). Corrected
in `board.toml`; `silk_finish` gained the pad-collision check that should
have caught it — see that pass's docstring.

Copper was NOT re-routed. Only `silk_finish` and the export were re-run,
and the gerbers prove it: F.Cu, In1.Cu, In2.Cu, B.Cu, Edge.Cuts, both mask
and both paste layers, and both drill files are **byte-identical** to the
signed-off package (modulo the generation timestamp). `F_Silkscreen` is
the only file that changed. Gates re-run on the new package: checker 14/0,
DRC ×5 → 17 violations / 3 kinds / **0 unconnected**, unchanged.

## Residual DRC ledger — every remaining violation, explained

2 items in 2 kinds, identical across 5 consecutive DRC runs (enforced by
`[[drc.accept]]` in `board.toml`). Both are one place, and it is the UNO form
factor.

| Kind | Count | Explanation |
| --- | --- | --- |
| `pth_inside_courtyard` | 1 | J13 pin 10 inside mounting hole H1's courtyard. Both positions are Arduino's, fixed by the UNO Q drill data, and every UNO shield carries this adjacency. |
| `courtyards_overlap` | 1 | The same two. |

Ten more `courtyards_overlap` went on 2026-12-31, when the parts of the power
stage and J1, J2 and J4 were moved off each other and off the screw heads.

### Connector-accessibility findings — 2026-09-06

`check_placement.py` was added to the pipeline and run against this board.
It independently rediscovered **two of the three UNO-fixture adjacencies**
already in the ledger above, and said something about them the DRC did not:

| Finding | What DRC called it | What the corridor check adds |
| --- | --- | --- |
| H3 ∩ J1, 3.0 mm² | `courtyards_overlap` | H3's **screw head** (6 mm, not the 3.2 mm hole) reaches ~1.9 mm into the left pole's wire entry on a KF301 screw terminal — an assembly note, not a graze. Use a countersunk M3. |
| H2 ∩ J4, 0.5 mm² | `courtyards_overlap` | Corner graze of the Qwiic cable exit; the ribbon leaves the other way. |

Both are Arduino's fixed hole positions against the only free edge, so they
are unfixable at this outline. Both are declared `accept_blockers` in
`board.toml` with the reason inline — still measured, still printed as
`accepted:`, downgraded rather than hidden. The third fixture adjacency
(H1/J13, plus H3/J11) involves a stacking header mating from the bottom;
`check_placement.py` now models vertical connectors with a bottom-side access
ring and records `H1` on `J13` and `H3` on `J11` as `accept_blockers` too.

"Unfixable" was wrong for J4: it and J2 stand clear of H2 since 2026-12-31. J1
does not quite, because J1 and J2 fill the room between H3 and H2: the screw
head comes about 0.15 mm into the 0.5 mm that is kept free beside J1.

### Findings from the new gates — 2026-09-30 (fixed, see the rebuild below)

Three gates were added (a gated DRC ledger, a derived connector orientation,
and a pad-angle check). Two of them fail this board as committed. Both
defects were in the package the earlier gates passed.

| Finding | Evidence | What the earlier gates said |
| --- | --- | --- |
| **J4 is rotated 180°.** Its signal leads face the bottom edge and the Qwiic socket opens *into* the board. | SM04B-SRSS-TB.pdf p.3: side-entry leads exit the rear of the 4.25 mm body, so the opening is on the reinforcement-tab side (+y in the footprint). J4 at 180° puts +y at board top. J3, the same footprint at 270°, is correct. `img/board-assembled.png` shows J3's housing open toward the left edge, and J4's pins at the edge. | The ledger read the 4× `copper_edge_clearance` on J4's pads as "at the board edge by design". It was the symptom of this rotation. `check_placement` passed because it trusted the declared face. |
| **16 pads on R3–R7, C1, C6, C7 lie along the part axis.** Each is at 0° on a footprint rotated 90/270. On C1 (1206) the 1.8 mm pad length runs along the part instead of across it. | `fix_pad_angles.py --check` on both `pre_route.kicad_pcb` and the routed board. `fix_pad_angles` corrects all 16 on a scratch copy. | DRC reports no error for a pad at the wrong angle that still clears its neighbours. |

Fix, in the pipeline and not in the board file:
- **J4:** `[[floorplan.place]]` J4 rotation 180 → 0. Re-tune its y, because at
  0° the body overhangs the outline by 0.07 mm.
- **Pads:** a rebuild in the pinned container (2026-09-30) comes out
  correct, and the stripping pass was not reproduced. `make build` runs
  `fix_pad_angles` a second time as insurance, and `make check` gates on it.

Then rebuild, re-route, re-export and re-check. Drop the
`copper_edge_clearance` J4 entry from `[[drc.accept]]`: with J4 turned
around, its reinforcement tabs sit at the edge, not its signal pads. If DRC
still flags the tabs, that needs its own explanation. Until then this board
is not signed off.

**A third finding came from the first end-to-end container run:
`finish_routes` laid redundant copper.** Its `clusters_for` never joined a
segment's two ends, so every routed net with a segment longer than its width
looked broken. pcbnew counted **0** missing links before the pass. The pass
still worked 26 nets, laid 98 links, and reported 14 nets as NO PATH FOUND.
`cleanup_pass` then deleted 92 exact duplicates. The committed board carries
the rest. The bug is fixed, and on a rebuild of this board:

| | before the fix | after |
| --- | --- | --- |
| segments (final) | 492 | 294 |
| vias | 123 | 54 |
| track length | 1536 mm | 913 mm |
| DRC ×5 | 17 errors (all ledgered), 0 unconnected | identical |
| `finish_routes` unfixed | 14 nets | none |

`route.py` now records pcbnew's count just before the pass
(`unrouted_before_completion`), and warns if the pass works nets that pcbnew
calls connected.

The residual-DRC ledger above now lives in `board.toml` as `[[drc.accept]]`,
with the exact refs, and is enforced by `drc_sample.py`. The 13 DRC warnings
(silk overlaps; `via_dangling` on VIN_PROT and VIN_RAW) are reported and not
gated. The two dangling vias deserve a look on the rebuild.

### Rebuild — 2026-09-30

`[[floorplan.place]]` J4 was changed to rotation 180 → 0 and y 3.2 → 3.4.
At 0° the MP tabs face the edge, and 3.4 keeps them 0.625 mm clear of the
0.5 mm rule. The J4 `copper_edge_clearance` ledger entry was deleted. The
board was then rebuilt from `netlist.csv` in the pinned container (KiCad
10.0.5, Freerouting 1.9.0) with `make build route export check`. Results:

| Gate | Result |
| --- | --- |
| Schematic round-trip | 159/159 nodes |
| ERC | 0 errors |
| Pad angles | all at footprint rotation + library angle |
| DRC ×5 | 13 errors, identical every run, all in `[[drc.accept]]`; 0 unconnected; no stale entries. J4's 4× `copper_edge_clearance` is gone |
| `check_placement` | 11 passed, 0 failed. J4: opening +y → bottom, 0.12 mm to the edge |
| `validate_gerbers` | 15 passed, 0 failed, 2 SKIP (mask/paste layers unmodelled; no RF budget) |
| IPC-D-356 vs `netlist.csv` | 159/159 pins, none extra |
| Route | 272 segments from the router, 29 plane links (GND/5V) left and closed by pour vias; `finish_routes` re-routed only 3V3_UNO, a segment it stripped for grazing a GND via by 0.158 mm |
| Score | 60 vias, 881.5 mm of track |

`drc_report.json`, `erc_report.json` and `img/*.png` were regenerated from
the rebuilt board, the PNGs with native KiCad because the container has no
3D models.

The floorplan anchors all 49 parts, so nothing is free to move and the
board is exactly the hand floorplan. The optimiser used to run anyway and
end every round with "infeasible placement", because the ledgered courtyard
grazes count as overlap. `place.py` now sees 0 free parts, skips it, and
runs only the pad repair and the conflict score (13 conflicts, the ledgered
grazes). A scratch rebuild with that change passes every gate. The
consequence stands: this example does not exercise the optimiser.

### Pipeline-audit rebuild

Following the full pipeline audit:
- `board_frame()` switched to `GetBoardPolygonOutlines(ps, True)` centerline
  bounds, eliminating the 0.050 mm half-stroke offset (`frame/origin` now
  0.000 mm).
- `post_route_fix.py` restricted Stage 4b/4b-2 plane-bonding vias to declared
  inner plane layers, eliminating the two `via_dangling` warnings on
  `VIN_RAW` and `VIN_PROT`.
- `repair_pads.py` fixed its tab-only `(at ...)` regex (the root cause of the
  earlier 16 stripped pad angles on space-indented KiCad 10 boards).
- `board.toml` added `edge_clearance_mm = 0.5`, split the overlapping
  `POUR_VIN_PROT_F.Cu` / `POUR_VIN_RAW_F.Cu` boxes cleanly along `Q5`'s
  centerline (`x = 9.2`) so `POUR_VIN_RAW_F.Cu` reaches `Q5` pins 5–8 without
  stranding `J1.2`, wired `[schematic] bom = "bom.csv"`, and moved the
  `unoq-power-shield rev1` title silkscreen to `(39.5, 65.0)` to clear `J1`/`J2`.

Rebuilt from `netlist.csv` in the pinned container (`make build route export
check`):
- **ERC:** 0 errors.
- **Pad angles:** PASS.
- **DRC ×5:** 13 errors (all ledgered, 0 unconnected, 0 stale entries), 7
  non-parity warnings (0 `via_dangling`, 0 title silkscreen overlaps).
- **`check_placement`:** 11 passed, 0 failed.
- **`validate_gerbers`:** 16 passed, 2 skipped, 0 failed (`frame/origin`
  0.000 mm, IPC-D-356 159/159 pins).
- **Route / score:** 285 segments from router, 27 plane links (`GND`/`5V`)
  closed by `post_route_fix` pour vias, 0 `finish_routes` work needed;
  **54 vias, 901.8 mm** track length.

### Input path moved clear — 2026-12-22

Some fresh builds failed to route, every attempt on `J1.2`. D2 clamps Q5's
gate to its source, but it sat on the drain side, so the gate net and
VIN_PROT both had to cross the VIN_RAW pour between Q5 and J1. The router cut
the board's whole input current path to do it, and left J1.2 on an island.

D2 and R2 now sit above Q5, beside its source and R1. VIN_RAW is a path that
tracks stay out of, and both input pours are in one piece. Three fresh builds
each routed on the first attempt. `make check` passes: DRC ×5 12 errors, all
ledgered (the D2/Q5 entry is gone), 0 unconnected, `validate_gerbers` 21/0.

### Rebuild — 2026-12-31: L1's pads, and copper for the large currents

These were faults of the design. Every gate that ran without the network had
passed the board with them.

**L1 had the wrong pads.** The maker's table for the SWPA6045S
(`SWPA-series-Sunlord.pdf`, Recommended Land Pattern) says a = 2.8, b = 1.7,
c = 5.7. In its drawing a is the gap between the pads, b their width and c
their length. The footprint had taken a for the length: 1.7 × 2.8 mm pads, half
as long as they should be, and 0.5 mm too close together. They are 1.7 × 5.7 mm
now, 4.5 mm apart from middle to middle.

**Large currents ran through thin copper.** `min_width_mm` is a floor for the
short hops at the pads, and the router laid whole supplies that thin.
`[[nets.power.path]]` measures the copper between two parts at its narrowest
place, all layers together. An inner layer is half as thick, so a path that
crosses one is asked for more:

| Path | Current | Asked | Before | Now |
| --- | --- | --- | --- | --- |
| VIN_RAW, J1 to Q5 | 4 A | 2.0 mm | 2.00 mm | 2.00 mm |
| VIN_PROT, Q5 to R1 | 4 A | 2.0 mm | enough | enough |
| VIN, R1 to the UNO Q | 2.4 A | 1.0 mm | enough | enough |
| VIN, R1 to U1 | 1.2 A | 0.8 mm | enough | enough |
| PH, U1 and D1 to L1 (two paths) | 1.5 A | 0.8 mm | **0.40 mm** | 0.80 mm |
| 5V, L1 to J2 | 1.5 A | 1.6 mm | **0.30 mm** | enough |
| GND, J2 to D1 | 1.5 A | 0.8 mm | **0.25 mm** | enough |
| GND, headers and J2 to J1 | 4 A | 3.0 mm | **1.85 mm** | enough |

"Enough" is as wide as asked or wider. What changed:

- The switch node's class asks for 0.8 mm. 5V has a pour on F.Cu from L1 to C8
  and C9, with four vias into the plane.
- D1's ground pad has a pour with C3's, and three vias. J1's and J2's ground
  screws share a pour, with four vias: J1 had carried the whole return
  current through the spokes of one thermal relief in the ground plane.
- `[[keepouts]]` `vin_feed` keeps tracks out of the VIN pour between R1 and U1. On
  a trial route a track cut the pour there and left U1 with 0.3 mm.
- The via of D3's 5 V pad stands beside the pad. It was a 0.3 mm hole in the
  middle of a 0.45 × 0.65 mm pad, where it drinks the solder of the LED's
  common anode.
- U1's and J3's ground pins have a via of their own. Trial routes left them open.

The longer pads needed room, so the power stage was laid out again: R4 stands
beside R3, C2, C3, C8, C9, L1 and R16 moved, and so did J1, J2 and J4.

Results, from `netlist.csv` in the pinned container (KiCad 10.0.5, Freerouting
1.9.0):

| Gate | Result |
| --- | --- |
| ERC | 0 errors |
| DRC ×5 | 2 errors, identical every run, both in `[[drc.accept]]`; 0 unconnected |
| Power paths | 9 of 9 |
| `check_placement` | 12 passed, 0 failed |
| `validate_gerbers` | 30 passed, 0 failed, 1 SKIP (no RF budget) |
| `make assembly` | 44 placements, 0 wrong; stock for 5 boards |
| Route | passed on the first attempt, nothing left open |

`make assembly` read JLCPCB's stock on 2026-12-31. Its library footprints were
read on 2026-12-14 and kept.

Still to do at order time: look at JLCPCB's placement preview, read the stock
again, and commit the exact package you upload. `fab/` is gitignored, so
the zip has to be added deliberately.
