#!/usr/bin/env python3
"""Tests for _values.py: what a line of a BOM says its part is, and whether that
is what the fab sells under the number.

    python3 scripts/build/test_values.py     (no KiCad, no network)

A wrong part passes when its line is read as nothing, and a right one is refused
when it is read as something else. So every way of writing below is held to a
part that it is and, where it says a value, to one that it is not.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _values as v  # noqa: E402

failures: list[str] = []


def check(name: str, cond: bool, detail: object = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def ohm(value: float) -> v.Sold:
    return v.Sold("0603WAF1002T5E", "ohm", value, 0.0, True)


def farad(value: float, volts: float = 0.0) -> v.Sold:
    return v.Sold("CC0402KRX7R9BB104", "F", value, volts, True)


def henry(value: float) -> v.Sold:
    return v.Sold("SWPA6045S100MT", "H", value, 0.0, True)


def hertz(value: float) -> v.Sold:
    return v.Sold("X322512MSB4SI", "Hz", value, 0.0, True)


def fixed(number: str) -> v.Sold:
    """A regulator, or another part with the tenths of its volts in the number: 33 is 3.3."""
    return v.Sold(number, says_volts="tenths")


def listed(number: str, gives: float) -> v.Sold:
    """A regulator whose volts the fab lists: 0 where they are to be set."""
    return v.Sold(number, says_volts="tenths", gives=gives)


def converter(number: str, gives: float) -> v.Sold:
    """One whose volts the fab lists, and beside whose name may stand those that go in."""
    return v.Sold(number, says_volts="tenths", gives=gives, fed=True)


def reference(number: str, gives: float | None = None) -> v.Sold:
    """One that gives 2.048 V and is called one of 2.0."""
    return v.Sold(number, says_volts="tenths", gives=gives, round=True)


def diode(number: str) -> v.Sold:
    """A part with its whole volts in the number: 33 is 33."""
    return v.Sold(number, says_volts="whole")


def held(name: str, wanted: bool | None, *pairs: tuple[str, v.Sold | str]) -> None:
    """Every one of these lines is (True), is not (False) or does not say
    whether it is (None) the part beside it."""
    got = {}
    for line, sold in pairs:
        sold = v.Sold(sold) if isinstance(sold, str) else sold
        got[line, v.written(sold.value, sold.unit) if sold.unit else sold.number] = v.agrees(line, sold)
    check(name, all(same is wanted for same, _why in got.values()),
          {k: g for k, g in got.items() if g[0] is not wanted})
    if wanted is False:
        check("... with what the line says and what the part is", all(why for _same, why in got.values()), got)


def resistors() -> None:
    held("a resistance is one however it is written", True, *[(t, ohm(4700)) for t in (
        "4.7k", "4k7", "4,7k", "4K7", "4.7K", "4.7kR", "4.7 kohm", "4.7kOhm", "4.7 kΩ", "4.7kΩ±1%", "4.7K-1%", "4k7 0603 1%",
        "R0603 4k7", "4700", "4700R", "472", "4701", "4.7k x4", "4x4.7k", "4.7k 1/10W", "0.0047M", "4k7J", "4.7 K")])
    held("... and another one is another", False, *[(t, ohm(5100)) for t in (
        "4.7k", "4k7", "4,7k", "4.7 kohm", "4.7kOhm", "4.7 kΩ", "4.7kΩ±1%", "4.7K-1%", "4k7 0603 1%", "4700R", "472", "47k")])
    held("... down to nothing and to a thousandth", True, ("0R", ohm(0)), ("0", ohm(0)), ("0R05", ohm(.05)), ("R05", ohm(.05)),
         ("R010 2512", ohm(.01)), ("10mR 3W 1%", ohm(.01)), ("10mΩ", ohm(.01)), ("0R0", ohm(0)))
    held("... a letter and its capital are two things there", False, ("10M", ohm(.01)), ("10mR", ohm(10e6)), ("R05", ohm(.5)))
    held("... up to millions", True, ("1M", ohm(1e6)), ("1Meg", ohm(1e6)), ("10MEG", ohm(1e7)), ("2M2", ohm(2.2e6)), ("1G", ohm(1e9)))
    held("a bare number is ohms, or the code printed on the part", True, ("100", ohm(100)), ("1002", ohm(1e4)), ("330", ohm(330)),
         ("103", ohm(1e4)), ("100 0603 1%", ohm(100)), ("100,1%", ohm(100)), ("472", ohm(4700)))
    held("... and for a person when it is the one and looks like the other", None, ("100", ohm(10)), ("330", ohm(33)), ("120", ohm(12)),
         ("470 0603 1%", ohm(47)))
    held("... which is read to the last figure: a code is not nearly a number", False, ("1002", ohm(1000)), ("4701", ohm(4750)))
    held("... which has no K behind it: that is a thousand, or ten per cent of a capacitor", False, ("100K", ohm(10)))
    held("... and not a piece of the maker's number", False, ("100", ohm(1e4)), ("330", ohm(33e3)), ("510", ohm(5100)), ("10", ohm(1e4)))
    held("a size is no value", None, ("0603", ohm(603)), ("0402", ohm(1e4)), ("RC0603", ohm(603)), ("1608", ohm(1608)), ("2512", ohm(2512)))
    held("two parts within the tolerance of what is made are not one", False, ("4.7k", ohm(4750)))
    held("a bead is its ohms, and not the frequency they were measured at", True, ("600R@100MHz", ohm(600)),
         ("600R 100MHz 2A 200mR", ohm(600)), ("600R bead, 200mR", ohm(600)))
    held("a line that says two resistances and means the other one is for a person", None, ("600R bead, 200mR", ohm(.2)))


def capacitors() -> None:
    held("a capacitance is one however it is written", True, *[(t, farad(1e-7, 50)) for t in (
        "100nF", "100n", "0.1uF", "0,1uF", "0.1UF", ".1uF", "100 nF", "0.1 µF", "104", "104K", "104K 50V", "100nF/50V", "100nF 50v",
        "100nF50V", "100nF X7R 10%", "100nF±10%", "CC0402KRX7R9BB104", "100NF", "104,50V", "100N", "100nF@50V", "100nF 50 Volt",
        "100nF V=50", "100nF 50WV")])
    held("... from picofarads to millifarads", True, ("22pF", farad(22e-12)), ("22PF", farad(22e-12)), ("22p", farad(22e-12)),
         ("22P", farad(22e-12)), ("4N7F", farad(4.7e-9)), ("0,001uF", farad(1e-9)), ("4u7", farad(4.7e-6)), ("4U7", farad(4.7e-6)),
         ("1mF", farad(1e-3)), ("109", farad(1e-12)))
    held("... and another one is another", False, *[(t, farad(1e-6, 50)) for t in (
        "100nF", "100n", "0.1uF", "0,1uF", "0.1 µF", "104K 50V", "100nF/50V", "100nF±10%", "10uF", "22uF*2", "1nF", "105nF", "104", "475",
        "106 0805")])
    held("a capacitor of too few volts is refused", False, *[(t, farad(1e-7, 16)) for t in (
        "100nF 25V", "100nF 25 V", "100nF 25v", "100nF 25VDC", "104 25V", "100nF50V", "100nF 6V3 25V", "104,25V", "100nF 16,5V",
        "100nF@50V", "100nF @ 25V", "100nF @25 V", "100nF 50 Volt", "100nF 50volts", "100nF 50WV", "100nF 25WVDC", "100nF V=50",
        "100nF U: 25", "100nF VDC=25", "100nF 50VW")])
    held("... and one is for a person when its line has the number of them alone", None, ("100n/50", farad(1e-7, 16)),
         ("100nF 0603 25", farad(1e-7, 16)))
    held("... which may be no more than it stands, or another number", True, ("100n/16", farad(1e-7, 16)), ("100nF 50", farad(1e-7, 50)),
         ("100nF 24", farad(1e-7, 16)), ("104", farad(1e-7, 16)), ("100 pF", farad(1e-10, 50)))
    held("... one of more than asked for is not", True, ("100nF 10V", farad(1e-7, 16)), ("100nF 6V3", farad(1e-7, 16)),
         ("1uF 1kV", farad(1e-6, 1000)), ("100nF@10V", farad(1e-7, 16)), ("100nF V=16", farad(1e-7, 16)))
    held("... nor one of which nobody says it", True, ("100nF 50V", farad(1e-7)))
    held("a point or a unit that was left out is for a person", None, ("0.1", farad(1e-7)), ("100", farad(1e-7)), ("1002", farad(1e-8)))
    held("... and so is a number that is no value that capacitors are made in", None, ("805", farad(1e-7)), ("603", farad(1e-6)))
    held("a comma that parts thousands or fields is no point", True, ("1,000uF", farad(1e-3)), ("100nF,50V", farad(1e-7, 50)))


def coils_and_crystals() -> None:
    held("a coil is its henries, whatever else its line says", True, ("10uH", henry(1e-5)), ("10 uH 3A 45mR", henry(1e-5)),
         ("10UH", henry(1e-5)), ("4R7", henry(4.7e-6)), ("4R7 3A", henry(4.7e-6)), ("2u2", henry(2.2e-6)), ("100", henry(1e-5)),
         ("SWPA6045S100MT", henry(1e-5)), ("100nH", henry(1e-7)), ("1mH", henry(1e-3)), ("1MH", henry(1e-3)))
    held("... and not another one's", False, ("22uH", henry(2.2e-6)), ("2u2", henry(4.7e-6)), ("4R7", henry(1e-5)),
         ("SWPA6045S220MT", henry(1e-5)))
    held("a crystal is its frequency, before its load or behind it", True, ("12MHz", hertz(12e6)), ("12 MHz 20pF", hertz(12e6)),
         ("20pF 12MHz", hertz(12e6)), ("12mhz", hertz(12e6)), ("12M", hertz(12e6)), ("32.768K", hertz(32768)),
         ("32K768", hertz(32768)), ("Crystal 12MHz 3225 20pF 60R", hertz(12e6)), ("2.4GHz", hertz(2.4e9)), ("2.4ghz", hertz(2.4e9)))
    held("... and not another one's", False, ("16MHz", hertz(12e6)), ("20pF 16MHz", hertz(12e6)), ("32.768kHz", hertz(12e6)))
    quartz = v.Sold("7M-24.000MAAJ-T", "Hz", 24e6, 0.0, True)
    held("... whose number may begin like a value and is none", True, ("7M-24.000MAAJ-T", quartz), ("7M-24.000MAAJ-T 24MHz", quartz),
         ("24MHz 7M-24.000MAAJ-T 3225", quartz), ("7m-24.000maaj-t", quartz))
    held("... unless it is another one, or stands beside another value", False, ("7M-25.000MAAJ-T", quartz), ("7M-24.000MAAJ-T 25MHz", quartz))
    said = [v.agrees(line, quartz)[1] for line in ("7M-25.000MAAJ-T", "7M-24.000MAAJ-T 25MHz", "25MHz 20pF")]
    check("... which is then named as a whole, and a value as what it is", said == ["the BOM says '7M-25.000MAAJ-T', the part is 24 MHz"] + [
        "the BOM says 25MHz, the part is 24 MHz"] * 2, said)
    held("a value of another kind of part is another part", False, ("100nF 50V", ohm(1e4)), ("10uH 3A 45mR", ohm(.045)),
         ("20pF 12MHz", farad(20e-12)), ("10k", farad(1e-7)), ("4k7", farad(1e-7)), ("4N7F", ohm(4700)),
         ("100 ohm", farad(1e-10)))
    held("... but a frequency alone may be that of a bead's ohms", None, ("16MHz", ohm(16e6)), ("bead 100MHz", ohm(600)))


def numbers() -> None:
    """A part that has no value is known by its number."""
    held("the number, its family, and its reel are the part", True, ("TPS54331DDAR", "TPS54331DDAR"), ("TPS54331", "TPS54331DDAR"),
         ("TPS54331 buck 3A", "TPS54331DDAR"), ("INA226AIDGSR", "INA226AIDGST"), ("ACM32F103C8Tx", "ACM32F103C8T6"),
         ("24AC256-I/SN", "24AC256T-I/SN"), ("AC1117-3.3", "AC1117MPX-3.3/NOPB"), ("AC1117 3.3V", "AC1117-3.3"),
         ("AC1117 3V3", "AC1117-33DR"), ("BSS138", "LBSS138LT1G"), ("SM04B-SRSS-TB", "SM04B-SRSS-TB(LF)(SN)"),
         ("LED green 0603 AC-1608GC", "AC-1608GC"), ("SS34 3A 40V", "SS34"), ("74AC595", "SN74AC595DR"), ("AC358 SOIC-8", "AC358DR2G"),
         ("AC1117-3.3V", "AC1117-3.3"), ("conn SM04B SRSS TB 4 pins", "SM04B-SRSS-TB"), ("M7", "M7"), ("diode M7 SMA", "M7"),
         ("AC328P-AU", "AC328P-AUR"))
    held("... with words about it that say no more than the number", True, ("TPS54331 BUCK", "TPS54331DDAR"), ("TPS54331 rev2", "TPS54331DDAR"),
         ("TPS54331 3A", "TPS54331DDAR"), ("AC358 SOT23", "AC358DR2G"), ("AC1117 ADJ", "AC1117MP-ADJ"), ("AC78-05", "AC78M05CDT"))
    held("a relative of the part is not it", False, ("TPS54302", "TPS54331DDAR"), ("TPS54331DR", "TPS54331DDAR"), ("SS54", "SS34"),
         ("BSS123", "BSS138LT1G"), ("BZT52C18", "BZT52C12"), ("BAT54S", "BAT54C"), ("AC1117-5.0", "AC1117-3.3"),
         ("AC1117-3.3", "AC1117MPX-5.0/NOPB"), ("SM02B-SRSS-TB", "SM04B-SRSS-TB(LF)(SN)"), ("KF301-5.0-3P", "KF301-5.0-2P"),
         ("ACM32F103CBT6", "ACM32F103C8T6"), ("AO4405A", "AO4407A"), ("INA226AIDGSQ", "INA226AIDGST"), ("INA226AIDGST", "INA226AIDGSQ"),
         ("TPS-543", "TPS2543DR"), ("BAT54SW", "BAT54C"), ("AC1117-ADJ", "AC1117-3.3"), ("SMBJ33CA", "SMBJ33A"))
    held("a line that names nothing like it, or says more than the number does, is for a person", None, ("USB-C", "TYPE-C-31-M-12"),
         ("JST SH 4pin", "SM04B-SRSS-TB(LF)(SN)"), ("red LED 0603", "XL-1615RGBC-RF"), ("AC1117 5.0V", "AC1117-3.3"),
         ("AC1117 ADJ", "AC1117-3.3"), ("AC32-S3-WROOM-1 N4", "AC32-S3-WROOM-1-N16R8"), ("1N5822", "SK34A"), ("", "X1"), ("X1", ""),
         ("BAS40S", "BAS40"), ("AC340C", "AC340"), ("AC7333 5V", "AC7333-A"), ("diode M7 SMA", "M71"), ("AC32-N8-R2", "AC32-R2-N8"),
         ("AC54331XYZ", "AC54331DDAR"))
    held("... or has only a word of it that says nothing: a material, a package, a lot", None, ("cap X7R", "CC0402KRX7R9BB104"),
         ("module WROOM", "AC32-S3-WROOM-1-N16R8"), ("lot 1234", "XR1234A"), ("regulator SOT-89", "XC6206P332-SOT89"),
         ("supply 100nF", "CX100NF25"))
    held("... and is the part when both say it", True, ("AC32-S3-WROOM-1 N16R8", "AC32-S3-WROOM-1-N16R8"),
         ("AC32-S3-WROOM-1", "AC32-S3-WROOM-1-N16R8"), ("AC32-S3-WROOM-1U", "AC32-S3-WROOM-1U-N16R8"))
    held("a letter more behind a short piece is another part, as likely as not", None, ("AC32-S3-WROOM-1", "AC32-S3-WROOM-1U-N16R8"),
         ("AC32-S3-WROOM-1", "AC32-S3-WROOM-1U"))
    held("... and so is one in the middle of a number that is written in full", None, ("AC32-S3-WROOM-1-N16R8", "AC32-S3-WROOM-1U-N16R8"),
         ("2N7002-7-F", "2N7002DW-7-F"), ("BAT54-7-F", diode("BAT54C-7-F")))
    held("... but for the package of a regulator", True, ("AC1117-3.3", fixed("AC1117DT-3.3/NOPB")))
    held("a number that says the volts is the part when the line has them, in any of the ways", True, ("AC1117 3.3V", fixed("AC1117-3.3")),
         ("AC1117-33", fixed("AC1117-3.3")), ("AC1117 3V3", fixed("AC1117-3.3")), ("AC1117 5V", fixed("AC1117-5.0")),
         ("LP29 5V SOT23", fixed("LP29-50DBVR")), ("LM7805 5V", fixed("LM7805CT")), ("BZT52C3V3", diode("BZT52C3V3-7-F")),
         ("BZT52C 3.3V", diode("BZT52C3V3")), ("SMBJ6.0A", diode("SMBJ6.0A-13-F")), ("SMBJ6A", diode("SMBJ6.0A")),
         ("SMBJ33A 33V", diode("SMBJ33A")), ("BZT52C 5V", diode("BZT52C5V1")), ("L7805 5V", fixed("L7805CV")), ("AC62 3.3V", fixed("AC62P332MR")),
         ("AC1703 3.3V", fixed("AC1703T-3302E/DB")), ("AC8114 3.3V", fixed("AC8114ASN330T1G")))
    held("... another one when it has others", False, ("AC1117 5.0V", fixed("AC1117-3.3")), ("AC2112K 1.8V", fixed("AC2112K-3.3TRG1")),
         ("BZT52C 5V1", diode("BZT52C3V3")), ("BZT52C 5V1", diode("BZT52C12")), ("AC1117 ADJ", fixed("AC1117-3.3")),
         ("LP29 3.3V", fixed("LP29-50DBVR")), ("AC62 3.3V", fixed("AC62P182MR")), ("AC2596S 5V", fixed("AC2596S-12")),
         ("L7805 5V", fixed("L7812CV")))
    held("... and for a person when it says none", None, ("AC1117", fixed("AC1117-3.3")), ("BZT52C", diode("BZT52C3V3")),
         ("BZT52C", diode("BZT52C12")), ("LP29", fixed("LP29-50DBVR")))
    held("the family stands in front of the volts, within one row of figures", True, ("AC702 3.3V", fixed("AC70233DBVR")),
         ("AC7A02 3.3V", fixed("AC7A0233PDBVR")), ("AC50 2.5V", fixed("AC5025AIDR")), ("AC75 3.3V", fixed("AC7533-1")),
         ("AC702xx 3.3V", fixed("AC70233DBVR")), ("3.3V LDO AC702", fixed("AC70233DBVR")))
    held("... or ends with them, where only the per cent is left out", True, ("AC62P28 2.8V", listed("AC62P282MR", 2.8)), ("AC62P28", listed("AC62P282MR", 2.8)))
    held("... which are other volts", False, ("AC702 1.8V", fixed("AC70233DBVR")), ("AC7A02 1.8V", fixed("AC7A0233PDBVR")),
         ("AC62P28 2.8V", listed("AC62P182MR", 1.8)), ("AC62P28 2.8V", listed("AC62P285MR", 2.85)))
    held("... or are not said, or are to be set", None, ("AC702", fixed("AC70233DBVR")), ("AC736 3.3V", fixed("AC73601DBVR")))
    held("... but a name that is cut off within its own figures is another part", False, ("AC5433", fixed("AC54331DR")),
         ("AC543 3.3V", fixed("AC54331DR")), ("AC70", fixed("AC70233DBVR")), ("AC5433", "AC54331DR"))
    held("more than a regulator gives is what goes in, and says nothing of what comes out", None, ("AC1117 15V 1A", fixed("AC1117-3.3")),
         ("AC2112K 600mA 6V", fixed("AC2112K-3.3TRG1")), ("LP29 5V 3.3V", fixed("LP29-50DBVR")))
    held("... and does no harm beside the volts that do", True, ("AC1117 3.3V 15V 1A", fixed("AC1117-3.3")))
    held("the volts that the fab lists for a part are its volts, whatever its number says", True, ("AC78E5 5V", listed("AC78E5-1000R3", 5)),
         ("ACB2405 5V", listed("ACB2405YMD-10WR3", 5)), ("AC63203 3.3V", listed("AC63203WU-7", 3.3)), ("AC1117 1.2V", listed("AC1117S12R", 1.2)),
         ("AC1117 12V", listed("AC1117DT12RKG", 12)), ("AC702 2.9V", listed("AC70229DBVR", 2.9)), ("AC30 1.25V", listed("AC3012AIDBZR", 1.25)),
         ("AC1117-1.2", listed("AC1117S12R", 1.2)), ("AC2108 3V", listed("AC2108CIH330Z", 3)), ("AC1117-3.3 15V", listed("AC1117MP-3.3", 3.3)),
         ("AC336 2.5V", listed("AC336Z25", 2.495)), ("AC79L05 -5V", listed("AC79L05CD", 5)))
    held("... with the 1.2 of a number that gives a little more", True, ("AC4041 1.2V", listed("AC4041C12IDBZR", 1.225)),
         ("AC385-1.2", listed("AC385M3X-1.2/NOPB", 1.235)), ("AC385 1.2V", listed("AC385M3X-1.2/NOPB", 1.235)))
    held("... but one of 50 mV beside it is another part", False, ("AC702 1.0V", listed("AC702105DBVR", 1.05)),
         ("AC702 2.8V", listed("AC702285DBVR", 2.85)), ("AC702 1.0V", fixed("AC702105DBVR")), ("AC702 2.8V", fixed("AC702285DBVR")),
         ("AC30 1.2V", listed("AC30125AIDBZR", 1.25)), ("AC1117-2.8", listed("AC1117MP-2.85", 2.85)))
    held("... but for a reference, which is called by the round ones", True, ("AC3020 2.0V", reference("AC3020AIDBZR", 2.048)),
         ("AC3020 2V", reference("AC3020AIDBZR", 2.048)), ("AC3040 4V", reference("AC3040AIDBZR", 4.096)), ("AC3040 4.1V", reference("AC3040AIDBZR", 4.096)),
         ("AC1580 1.2V", reference("AC1580ARTZ-REEL7", 1.225)), ("AC4041 1.2V", reference("AC4041CIDBZR", 1.225)),
         ("AC4041 1.2V", reference("AC4041DFTA", 1.24)), ("AC3012 1.2V", reference("AC3012AIDBZR", 1.25)), ("AC431 2.5V", reference("AC431BIDBZR", 2.495)))
    held("... by its number alone too, where 40 is 4.096 V", True, ("AC50 4.096V", reference("AC5040AIDR")), ("AC50 2.048V", reference("AC5020AIDR")),
         ("AC45 4.096V", reference("AC4540ARZ")))
    held("... and by the round one that its number says, but not where that is its sister's", True, ("AC30 1.2V", reference("AC3012AIDBZR", 1.25)),
         ("AC30 1.25V", reference("AC3012AIDBZR", 1.25)), ("AC35 1.2V", reference("AC35120QDBVR", 1.2)),
         ("AC35 1.25V", reference("AC35125QDBVR", 1.25)), ("AC35 1.25V", reference("AC35125QDBVR")), ("AC35 4.1V", reference("AC35409QDBVR", 4.096)))
    held("... which is another part", False, ("AC35 1.2V", reference("AC35125QDBVR", 1.25)), ("AC35 1.25V", reference("AC35120QDBVR", 1.2)),
         ("AC35 1.2V", reference("AC35125QDBVR")), ("AC35 1.25V", reference("AC35120QDBVR")), ("AC6002 1.2V", reference("AC6002CIH312Z-TK", 1.25)),
         ("AC35-1.2", reference("AC35125QDBVR", 1.25)))
    held("... and not by those of another one", False, ("AC3020 2.5V", reference("AC3020AIDBZR", 2.048)), ("AC30 3V", reference("AC3033AIDBZR", 3.3)),
         ("AC30 3.0V", reference("AC3033AIDBZR")), ("AC50 5V", reference("AC5040AIDR")), ("AC4041 1.25V", reference("AC4041CIDBZR", 1.225)),
         ("AC30 2.048V", reference("AC3025AIDBZR", 2.5)), ("AC6018 1.2V", reference("AC6018AEUR12+T", 1.263)))
    held("... and no others", False, ("AC1117 1.2V", listed("AC1117DT12RKG", 12)), ("AC1117-1.2", listed("AC1117DT12RKG", 12)),
         ("AC63203 5V", listed("AC63203WU-7", 3.3)), ("AC1117 ADJ", listed("AC1117ST33T3G", 3.3)), ("AC2596-5.0", listed("AC2596S-ADJ", 0)),
         ("AC1117-5.0", listed("AC1117DTARKG", 0)))
    held("... and where they are to be set, or the line has none, a person looks", None, ("AC2596 5V", listed("AC2596S-ADJ", 0)),
         ("AC1117 5V", listed("AC1117DTARKG", 0)), ("AC1117", listed("AC1117S33R", 3.3)), ("AC205", listed("AC205B0EJV33", 3.3)))
    held("... or where they may be what goes into a converter", None, ("AC0512S 5V", converter("AC0512S-1WR3", 12)),
         ("AC63203 5V", converter("AC63203WU-7", 3.3)))
    held("... also beside the whole of its number", None, ("AC-PM01 3.3V", converter("AC-PM01", 5)), ("AC63203WU-7 5V", converter("AC63203WU-7", 3.3)),
         ("AC1117-3.3 5V", listed("AC1117-3.3", 3.3)))
    held("... whether the fab lists its volts, or only the number says them", None, ("AC1117-3.3 5V", fixed("AC1117-3.3")),
         ("AC1117-5.0 3.3V", fixed("AC1117-5.0")), ("AC1117IMPX-3.3/NOPB 1.8V", fixed("AC1117IMPX-3.3/NOPB")), ("AC7805 3.3V", fixed("AC7805")))
    held("... and not where they are its own, or nothing says which it gives", True, ("AC1117-3.3 3.3V", fixed("AC1117-3.3")),
         ("AC1117-3.3 (3V3)", listed("AC1117-3.3", 3.3)), ("AC54331DDAR 5V", fixed("AC54331DDAR")), ("AC1117-ADJ 3.3V", listed("AC1117-ADJ", 0)))
    held("... which is what it is called, whatever its volts are and what goes into it", True, ("AC-PM01 5V", converter("AC-PM01", 5)),
         ("AC-PM01 220V", converter("AC-PM01", 5)), ("AC1117-3.3 15V", listed("AC1117-3.3", 3.3)), ("AC3020AIDBZR 2V", reference("AC3020AIDBZR", 2.048)))
    held("... but not where a figure right behind the name tells one of the family from the next", False,
         ("AC560430 5V", converter("AC560430X3FDBVR", 3.3)), ("AC60430 5V", converter("AC604303FDBVR", 3.3)))
    held("... nor where the number goes on with its volts, or the line has them behind a dash", False,
         ("AC2596S 5V", converter("AC2596S-12", 12)), ("AC2596S 5V", converter("AC2596S-3.3", 3.3)), ("AC63203-5.0", converter("AC63203WU-7", 3.3)))
    held("... but for a name that has them itself, or that no volts follow", True, ("AC1117-3.3", listed("AC1117MP-3.3", 3.3)),
         ("AC78M05", listed("AC78M05CDT", 5)), ("AC63203", listed("AC63203WU-7", 3.3)), ("AC1117 ADJ", listed("AC1117DTARKG", 0)))
    held("by the number alone, amperes behind the volts are none", True, ("K7805 5V", fixed("K7805-1000R3")), ("AC-78E5.0 5V", fixed("AC-78E5.0-0.5")),
         ("K7805 12V", fixed("K7805-500R3")), ("AC-78SR 5V", fixed("AC-78SR-5/1.5-W36-C")), ("AC-78SR-5 5V", fixed("AC-78SR-5/1.5-W36-C")))
    held("... and the volts are read as makers write them", True, ("AC3819 3.3V", fixed("AC3819M5-L-3-3/TR")), ("AC702 2.85V", fixed("AC702285DBVR")),
         ("AC35 2.5V", fixed("AC35250QDBVR")), ("AC35 1.024V", fixed("AC35102QDBVR")), ("AC755P 3.3V", fixed("AC75533PDBVR")),
         ("AC763-3.3", fixed("AC76333DBVR")), ("AC767-5", fixed("AC76750DRVR")), ("AC1763 5V", fixed("AC1763CS-5#PBF")),
         ("AC2576 5V", fixed("AC2576T-5G")), ("AC1117 3.3V", fixed("AC1117V33")), ("AC2110 2.5V", fixed("AC2110DFH325Z")),
         ("AC2980 3.3V", fixed("AC2980-033DR")), ("AC7365 3.3V", fixed("AC7365-33WG-7")))
    held("... and are not others", False, ("AC3819 5V", fixed("AC3819M5-L-3-3/TR")), ("AC718 5V", fixed("AC718ASN250T1G")),
         ("AC114 3V", fixed("AC114ASN330T1G")), ("AC1700-3.0", fixed("AC1700T-3302E/TT")), ("AC1763 3.3V", fixed("AC1763CS-5#PBF")),
         ("AC1790-0.9", fixed("AC1790AI-4.096")), ("AC62 3.2V", fixed("AC62P332MR")))
    held("... and where the number leaves it open, a person looks: 12 is 1.2 V or 12", None, ("AC1117 1.2V", fixed("AC1117DT12RKG")),
         ("AC1117 12V", fixed("AC1117DT12RKG")), ("AC1117-1.2", fixed("AC1117DT12RKG")), ("AC30 1.25V", fixed("AC3012AIDBZR")),
         ("ACB2405 5V", fixed("ACB2405YMD-10WR3")), ("AC7333 3.3V", fixed("AC7333-A")), ("AC63203 3V", fixed("AC63203WU-7")))
    held("... and figures of the family's own name are no volts", None, ("AC3642 3.6V", fixed("AC3642EMSE-5X")), ("AC5205 5V", fixed("AC5205YM5-TR")),
         ("AC2576 2.5V", fixed("AC2576T")), ("AC7533 1V", fixed("AC7533-1")), ("AC7805 1V", fixed("AC7805-1000R3")))
    held("the point counts where the number says whole volts", False, ("SMBJ6.0A", diode("SMBJ60A")), ("SMBJ60A", diode("SMBJ6.0A")),
         ("P6SMB6.8A", diode("P6SMB68A")), ("BZX84C3.9", diode("BZX84C39")), ("BZX84C39", diode("BZX84C3V9")))
    held("a diode is one, and with a letter more it may be two, or clamp both ways", None, ("BAT54", diode("BAT54C")),
         ("SMBJ5.0", diode("SMBJ5.0CA")), ("BAV99", diode("BAV99W")), ("BAT54", diode("BAT54CLT1G")))
    held("... but not where the number goes on with more than that", True, ("BAV99", diode("BAV99LT1G")), ("BAT54C", diode("BAT54C,215")),
         ("SS34", diode("SS34")))
    short = [("AC8574", "AC8574AT/3,518"), ("AC54331", fixed("AC54331DDAR")), ("AC1117-3.3", fixed("AC1117MPX-3.3/NOPB")), ("AC702 3.3V", fixed("AC70233DBVR")),
             ("AC32-S3-WROOM-1-N8", "AC32-S3-WROOM-1-N8R8"), ("BAT54", diode("BAT54-7-F"))]
    full = [("AC8574AT/3,518", "AC8574AT/3,518"), ("AC54331DDAR 3A", fixed("AC54331DDAR")), ("AC8574AT", "AC8574AT"), ("AC54331DDAR", fixed("AC54331DDAT")),
            ("10k", ohm(1e4)), ("USB-C", "TYPE-C-31-M-12"), ("AC1117-3.3 3.3V", fixed("AC1117-3.3")), ("", "X1")]
    check("a name that is only the start of the part's number is one to look at, and the whole number is not",
          [v.cut_short(line, v.Sold(sold) if isinstance(sold, str) else sold) for line, sold in (*short, *full)] == [True] * 6 + [False] * 8,
          [(line, v.cut_short(line, v.Sold(sold) if isinstance(sold, str) else sold)) for line, sold in (*short, *full)])
    res, coil, cap = (lambda number, value, unit=unit: v.Sold(number, unit, value, filed=True) for unit in ("ohm", "H", "F"))
    ten, coil_, taiyo = res("RC0402FR-0710KL", 1e4), coil("SWPA4030S4R7MT", 4.7e-6), cap("EMK105B7105KV-F", 1e-6)
    short = [("RC0402FR-07", ten), ("SWPA4030S 0402", coil_), ("CL10A", cap("CL10A106KP8NNNC", 1e-5)),
             ("0603WAF", res("0603WAF1002T5E", 1e4)), ("CSR1206FK", res("CSR1206FKR010", 0.01)),
             # The value does not follow right behind the name, or a size does before it.
             ("RC0402", ten), ("SWPA4030", coil_), ("CSR1206", res("CSR1206FKR010", 0.01)), ("CL10", cap("CL10A106KP8NNNC", 1e-5)),
             ("CRCW0402", res("CRCW040210K0FKED", 1e4)), ("CDRH4D28", coil("CDRH4D28NP-4R7NC", 4.7e-6)), ("LQW15", coil("LQW15AN4N7C00D", 4.7e-9)),
             ("PMR18EZ", res("PMR18EZPFU5L00", 0.005)), ("RC0402JR", res("RC0402JR-070RL", 0.0)), ("0402WGJ", res("0402WGJ0000TCE", 0.0)),
             # It stops within the value, or its size looks like one, or the maker just counts.
             ("RC0402FR-0710", ten), ("EMK105B", taiyo), ("SPH4030", coil("SPH4030-0047-01", 4.7e-6))]
    full = [("RC0402FR-07 10k", ten), ("RC0402FR-0710K", ten), ("10uF", cap("CL10A106KP8NNNC", 1e-5)),
            ("CL10A106KP8", cap("CL10A106KP8NNNC", 1e-5)), ("0603WAF1002", res("0603WAF1002T5E", 1e4)), ("SWPA4030S4R7MT", coil_),
            ("CL10A106K", cap("CL10A106KP8NNNC", 1e-5)), ("TAJA106K", cap("TAJA106K016RNJ", 1e-5)), ("CRCW040210K0", res("CRCW040210K0FKED", 1e4)),
            ("XAL4020-222", coil("XAL4020-222MEC", 2.2e-6)), ("EMK105B7105K", taiyo)]
    check("... nor is a resistor's, but where neither the line nor the name in it says the value",
          [v.cut_short(*one) for one in (*short, *full)] == [True] * len(short) + [False] * len(full),
          [(line, sold.number) for line, sold in (*short, *full) if v.cut_short(line, sold) != ((line, sold) in short)])
    held("the number of a resistor names it, as far as it goes", True, *((line, sold) for line, sold in (*short, *full)),
         *((number[:-1], res(number, value)) for number, value in (("RC0402FR-074K7L", 4700), ("RC0402FR-0749R9L", 49.9), ("RC0402JR-070RL", 0),
                                                                  ("RL1206FR-070R1L", 0.1), ("AC0603FR-07100KL", 1e5))))
    held("... and not one of the same series with another value", False, ("RC0402FR-074K7", ten), ("RC0402FR-07100KL", ten), ("RC0402FR-0710RL", ten),
         ("CRCW04024K70FKED", res("CRCW040210K0FKED", 1e4)), ("0603WAF4701", res("0603WAF4702T5E", 47e3)), ("SWPA4030S100MT", coil_),
         ("SWPA4030SR47MT", coil("SWPA4030S101MT", 1e-4)), ("CL10A475KP8", cap("CL10A106KP8NNNC", 1e-5)), ("LQW15AN10NJ00", coil("LQW15AN4N7C00D", 4.7e-9)))
    held("... nor one that has the start of that value", False, ("RC0603JR-072K", res("RC0603JR-072K32L", 2320)),
         ("CRCW04021R", res("CRCW04021R50FKED", 1.5)), ("0402WGF100", res("0402WGF1002TCE", 1e4)))
    # 1V is 35 V in the number of a capacitor, and in 28V it is a letter. In a diode's 5V1 it is the point.
    volts = [cap("C3216X7R1V106K160AC", 1e-5), cap("RVT1V101M0605", 1e-4), cap("EEE-FK1V101P", 1e-4), cap("EEHZC1V221P", 2.2e-4),
             cap("T520V157M006ATE025", 1.5e-4), res("EXB-28V103JX", 1e4), res("EXB-38V472JV", 4700)]
    held("a V within the number of a part with a value is a letter, so its own number names it", True,
         *((sold.number, sold) for sold in volts), ("C3216X7R1V106K", volts[0]), ("EEE-FK1V101", volts[2]))
    held("... and another number of its series does not", False, ("C3216X7R1V475K160AC", volts[0]), ("RVT1V470M0605", volts[1]),
         ("EEE-FK1V470P", volts[2]), ("T520V227M006ATE025", volts[4]), ("EXB-28V472JX", volts[5]))
    held("... nor does that of a diode for other volts", False, ("BZT52C5V1-7-F", diode("BZT52C5V6-7-F")), ("BZX84C3V3LT1G", diode("BZX84C3V9LT1G")),
         ("MMSZ4V3T1G", diode("MMSZ4V7T1G")), ("BZT52C5.1", diode("BZT52C5V6-7-F")))
    held("a number with the value behind a slash is not taken for a sister of itself", None,
         ("CRCW040210K0FKED/10k", res("CRCW040210K0FKED", 1e4)))
    held("... nor one that says another number beside the right value", False, ("10k RC0402FR-074K7L", ten))
    held("a figure with a nought before it is a piece of a number, and no value of another maker's part", None,
         ("RC0402FR-0710K", res("0603WAF1002T5E", 1e4)), ("RC0402FR-074K7", res("0603WAF7472T5E", 74.7e3)))
    held("a code of four figures is held to the last of them", False, ("4702", res("0603WAF4701T5E", 4700)), ("CR0402-FX-7502", res("CR0402-FX-7501GLF", 7500)),
         ("5103", res("0603WAF5101T5E", 5100)))
    held("... and is right where it is right", True, ("4702", res("0603WAF4702T5E", 47e3)), ("4701", res("0603WAF4701T5E", 4700)), ("4990", res("0603WAF4991T5E", 4990)))
    names = ("1N4148", "2N7002K", "SM04B-SRSS-TB", "TYPE-C-31-M-12", "M3", "K7", "R1", "R0603", "16F877A", "U12", "K72")
    check("a name with a number and a letter in it is no value of a part",
          not any(s.sure for name in names for s in v.read(name) if not s.alone), {n: v.read(n) for n in names})
    check("... nor is a letter that stands apart from the number, but for a thousand and a million",
          [v.read(t) for t in ("2 P", "4 n", "2N7002K")] == [[], [], []] and all(v.read(t) for t in ("10 K", "1 M")))


def spellings() -> None:
    check("what a value comes to is written shortly, with its prefix",
          [v.written(x, u) for x, u in ((4700, "ohm"), (1e-7, "F"), (12e6, "Hz"), (0.0, "ohm"), (0.05, "ohm"), (2.2e-6, "H"),
                                        (2.4e9, "Hz"), (22e-12, "F"), (100, "ohm"), (999.9999, "ohm"))]
          == ["4.7 kohm", "100 nF", "12 MHz", "0 ohm", "50 mohm", "2.2 uH", "2.4 GHz", "22 pF", "100 ohm", "1 kohm"])
    said = v.read("10uH 3A 45mR ±20% 0603 @100MHz")
    check("each value of a line is read once, in its place", [(s.text, s.start) for s in said] == [("10uH", 0), ("3A", 5), ("45mR", 8)], said)


CASES = (resistors, capacitors, coils_and_crystals, numbers, spellings)


def main() -> int:
    for case in CASES:
        case()
    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
