#!/usr/bin/env python3
"""Safely probe the live 34461A and 33522B SCPI interfaces.

The resistance probe is gated because resistance measurements inject a test
current. Pass --confirm-sources-off only after physically disconnecting the
DUT and confirming all PSU, generator, and scope-generator outputs are OFF.
"""

from __future__ import annotations

import argparse
from contextlib import closing
import os
import sys
from typing import Any

import pyvisa


SCOPE_RESOURCE = os.environ.get("VISA_RESOURCE", "TCPIP::192.168.50.21::INSTR")
PSU_RESOURCE = os.environ.get("PSU_VISA_RESOURCE", "TCPIP::192.168.50.22::INSTR")
FGEN_RESOURCE = os.environ.get("FGEN_VISA_RESOURCE", "TCPIP::192.168.50.23::INSTR")
DMM_RESOURCE = os.environ.get("DMM_VISA_RESOURCE", "TCPIP::192.168.50.24::INSTR")
TIMEOUT_MS = 10000
MAX_ERROR_ENTRIES = 50
DEVICES = (("SCOPE", SCOPE_RESOURCE), ("PSU", PSU_RESOURCE),
           ("FGEN", FGEN_RESOURCE), ("DMM", DMM_RESOURCE))
OUTPUTS = {"SCOPE": ((":WGEN:OUTP 0", ":WGEN:OUTP?"),),
           "PSU": ((":OUTP OFF", ":OUTP?"),),
           "FGEN": ((":OUTP1 OFF", ":OUTP1?"), (":OUTP2 OFF", ":OUTP2?"))}


def check_connectivity() -> int:
    """Query each instrument independently, with OFF as the only setting written."""
    failed = False
    with closing(pyvisa.ResourceManager("@py")) as manager:
        for label, resource in DEVICES:
            step = "open_resource"
            try:
                with manager.open_resource(resource, open_timeout=2500) as instrument:
                    instrument.timeout = 2500
                    if label in {"FGEN", "DMM"} or resource.upper().endswith("::SOCKET"):
                        instrument.read_termination = "\n"
                        instrument.write_termination = "\n"
                    print(f"{label}: opened {resource}")
                    outputs = OUTPUTS.get(label, ())
                    for command, _query in outputs:
                        step = command
                        instrument.write(command)
                    for _command, query in outputs:
                        step = query
                        reply = instrument.query(query).strip()
                        print(f"{label} {query} -> {reply!r}")
                        failed |= reply.upper() not in {"0", "OFF"}
                    step = "*IDN?"
                    identity = instrument.query(step).strip()
                    print(f"{label} {step} -> {identity!r}")
                    step = ":SYST:ERR?"
                    error = instrument.query(step).strip()
                    print(f"{label} {step} -> {error!r}")
                    failed |= not identity or error.split(",", 1)[0] not in {"0", "+0"}
                    step = "close_resource"
                print(f"{label}: session closed")
            except Exception as exc:
                print(f"{label} {resource} {step}: {type(exc).__name__}: {exc}")
                failed = True
    return int(failed)


def drain_errors(instrument: Any, label: str) -> list[str]:
    entries: list[str] = []
    for _ in range(MAX_ERROR_ENTRIES):
        reply = str(instrument.query(":SYST:ERR?")).strip()
        if reply.startswith(("+0", "0,")):
            print(f"{label} error queue: {'empty' if not entries else f'drained {len(entries)} entr(y/ies)'}")
            return entries
        entries.append(reply)
        print(f"{label} existing SCPI error: {reply}")
    raise RuntimeError(f"{label} error queue did not drain after {MAX_ERROR_ENTRIES} entries")


def check_command_group(instrument: Any, label: str) -> None:
    entries = drain_errors(instrument, label)
    if entries:
        raise RuntimeError(f"{label} rejected one or more SCPI commands: {'; '.join(entries)}")


def open_resource(manager: Any, resource: str, label: str) -> Any:
    instrument = manager.open_resource(resource)
    instrument.timeout = TIMEOUT_MS
    instrument.read_termination = "\n"
    instrument.write_termination = "\n"
    print(f"{label}: opened {resource} (timeout={TIMEOUT_MS} ms, LF termination)")
    return instrument


def run(confirm_sources_off: bool) -> None:
    manager = pyvisa.ResourceManager("@py")
    instruments: dict[str, Any] = {}
    try:
        for label, resource in DEVICES:
            instruments[label] = open_resource(manager, resource, label)

        for label, instrument in instruments.items():
            drain_errors(instrument, label)
            instrument.write("*CLS")

        identities = {label: str(instrument.query("*IDN?")).strip()
                      for label, instrument in instruments.items()}
        for label, identity in identities.items():
            print(f"{label} identity: {identity}")
            check_command_group(instruments[label], f"{label} identity query")
        expected_models = {"SCOPE": "DSOX1204G", "PSU": "E36103B", "DMM": "34461A"}
        for label, expected in expected_models.items():
            if expected not in identities[label].upper():
                raise RuntimeError(f"{label} identity mismatch: expected {expected}, received {identities[label]!r}")
        fgen_model = identities["FGEN"].upper().split(",")
        if len(fgen_model) < 2 or not (fgen_model[1].startswith("335") and fgen_model[1].endswith("B")):
            raise RuntimeError(f"FGEN identity is not a supported 33500B-series model: {identities['FGEN']!r}")

        scope, psu = instruments["SCOPE"], instruments["PSU"]
        scope.write(":WGEN:OUTP 0")
        scope_state = str(scope.query(":WGEN:OUTP?")).strip().upper()
        check_command_group(scope, "scope generator output-off verification")
        if scope_state not in {"0", "OFF"}:
            raise RuntimeError(f"Scope generator output is not OFF (state={scope_state})")

        psu.write(":OUTP OFF")
        psu_state = str(psu.query(":OUTP?")).strip().upper()
        check_command_group(psu, "PSU output-off verification")
        if psu_state not in {"0", "OFF"}:
            raise RuntimeError(f"PSU output is not OFF (state={psu_state})")

        fgen, dmm = instruments["FGEN"], instruments["DMM"]
        fgen.write("OUTP1 OFF")
        fgen.write("OUTP2 OFF")
        fgen.write("OUTP1:LOAD INF")
        fgen.write("OUTP2:LOAD INF")
        fgen.write("SOUR1:VOLT:UNIT VPP")
        fgen.write("SOUR2:VOLT:UNIT VPP")
        # Configure with discrete SOURCE commands while both outputs remain
        # disabled. APPLy may enable the selected output as part of applying.
        fgen.write("SOUR1:FUNC SIN")
        fgen.write("SOUR1:FREQ 1000")
        fgen.write("SOUR1:VOLT 0.02")
        fgen.write("SOUR1:VOLT:OFFS 0")
        fgen.write("OUTP1 OFF")
        fgen.write("OUTP2 OFF")
        check_command_group(fgen, "FGEN safe channel-1 configuration")
        output_state = str(fgen.query("OUTP1?")).strip().upper()
        output_state_2 = str(fgen.query("OUTP2?")).strip().upper()
        load_reply = str(fgen.query("OUTP1:LOAD?")).strip().upper()
        try:
            if abs(float(load_reply)) >= 1e36:
                load_reply = "INF"
        except ValueError:
            pass
        fgen_readback = {
            "function": str(fgen.query("SOUR1:FUNC?")).strip().upper(),
            "frequency": float(fgen.query("SOUR1:FREQ?")),
            "amplitude": float(fgen.query("SOUR1:VOLT?")),
            "offset": float(fgen.query("SOUR1:VOLT:OFFS?")),
            "load": load_reply,
        }
        check_command_group(fgen, "FGEN channel-1 output verification")
        if output_state not in {"0", "OFF"}:
            raise RuntimeError(f"FGEN channel 1 did not remain OFF after configuration (OUTP1?={output_state})")
        if output_state_2 not in {"0", "OFF"}:
            raise RuntimeError(f"FGEN channel 2 is not OFF (OUTP2?={output_state_2})")
        if (fgen_readback["function"] != "SIN" or fgen_readback["frequency"] != 1000.0
                or fgen_readback["amplitude"] != 0.02 or fgen_readback["offset"] != 0.0
                or fgen_readback["load"] not in {"INF", "INFINITY"}):
            raise RuntimeError(f"FGEN readback did not match safe setup: {fgen_readback}")
        print(f"FGEN safe setup verified with both outputs OFF: {fgen_readback}")

        print("DMM DC voltage:", str(dmm.query("MEAS:VOLT:DC?")).strip(), "V")
        check_command_group(dmm, "DMM DC voltage measurement")
        if confirm_sources_off:
            dmm.write(":CONF:RES")
            dmm.write(':SENS:FUNC "RES"')
            check_command_group(dmm, "DMM resistance function selection")
            active_function = str(dmm.query(":SENS:FUNC?")).strip().upper().replace('"', "")
            check_command_group(dmm, "DMM resistance function readback")
            if active_function not in {"RES", "RESISTANCE"}:
                raise RuntimeError(f"DMM did not enter 2-wire RES mode (SENS:FUNC?={active_function!r})")
            print(f"DMM active function verified: {active_function} (2-wire resistance)")
            print("DMM resistance:", str(dmm.query("MEAS:RES?")).strip(), "ohm")
            check_command_group(dmm, "DMM resistance measurement")
            dmm.write(":CONF:VOLT:DC")
            dmm.write(':SENS:FUNC "VOLT:DC"')
            check_command_group(dmm, "DMM DC voltage function restore")
            restored_function = str(dmm.query(":SENS:FUNC?")).strip().upper().replace('"', "")
            check_command_group(dmm, "DMM DC voltage function readback")
            if restored_function not in {"VOLT", "VOLT:DC", "VOLTAGE", "VOLTAGE:DC"}:
                raise RuntimeError(f"DMM did not return to DCV mode (SENS:FUNC?={restored_function!r})")
            print(f"DMM active function restored: {restored_function} (DC voltage)")
        else:
            print("DMM resistance probe skipped; use --confirm-sources-off only with sources OFF and DUT isolated.")
    finally:
        for label in ("SCOPE", "PSU", "FGEN"):
            instrument = instruments.get(label)
            if instrument is None:
                continue
            try:
                if label == "SCOPE":
                    instrument.write(":WGEN:OUTP 0")
                elif label == "PSU":
                    instrument.write(":OUTP OFF")
                else:
                    instrument.write("OUTP1 OFF")
                    instrument.write("OUTP2 OFF")
                try:
                    check_command_group(instrument, f"{label} shutdown")
                except Exception as exc:
                    print(f"{label} shutdown queue check: {exc}", file=sys.stderr)
            except Exception as exc:
                print(f"{label} output-off cleanup: {exc}", file=sys.stderr)
        for instrument in instruments.values():
            try:
                instrument.close()
            except Exception:
                pass
        try:
            manager.close()
        except Exception:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--connectivity-only", action="store_true",
                      help="send source OFF commands and verify identity, output states and SCPI error status")
    mode.add_argument(
        "--confirm-sources-off", action="store_true",
        help="run MEAS:RES? after you have isolated the DUT and verified every source output is OFF",
    )
    args = parser.parse_args()
    if args.confirm_sources_off:
        print("Safety gate: resistance measurement requires isolated DUT and all source outputs OFF.")
        if not sys.stdin.isatty():
            parser.error("--confirm-sources-off requires an interactive terminal")
        answer = input("Type SOURCES-OFF to proceed with MEAS:RES?: ").strip()
        if answer != "SOURCES-OFF":
            print("Resistance probe cancelled; continuing with voltage and generator checks.")
            args.confirm_sources_off = False
    try:
        if args.connectivity_only:
            return check_connectivity()
        run(args.confirm_sources_off)
    except Exception as exc:
        print(f"SCPI diagnostic failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
