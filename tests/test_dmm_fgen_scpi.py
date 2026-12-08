"""Regression checks for the command sequences used by the VISA adapters."""

from __future__ import annotations

import pytest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import drivers.dmm as dmm_module
import drivers.fgen as fgen_module


class FakeVisaInstrument:
    timeout = None

    def __init__(self, *, reject: str | None = None, idn: str | None = None) -> None:
        self.commands: list[str] = []
        self.errors: list[str] = []
        self.reject = reject
        self.idn = idn or "Keysight Technologies,34461A,MY00000000,A.03.00"
        self.function = "SIN"
        self.dmm_function = "VOLT"
        self.trigger_source = "IMM"

    def write(self, command: str) -> None:
        self.commands.append(command)
        if command == ":CONF:RES":
            self.dmm_function = "RES"
        elif command == ":CONF:VOLT:DC":
            self.dmm_function = "VOLT"
        elif command == ':SENS:FUNC "RES"':
            self.dmm_function = "RES"
        elif command == ':SENS:FUNC "VOLT:DC"':
            self.dmm_function = "VOLT"
        elif command == ":TRIG:SOUR BUS":
            self.trigger_source = "BUS"
        elif command == ":TRIG:SOUR IMM":
            self.trigger_source = "IMM"
        if command == ":SOUR1:FUNC PULS":
            self.function = "PULS"
        if command == self.reject or command.startswith((":SENS:ZERO:AUTO ", ":CALC:NULL:STAT ")):
            self.errors.append("-113,Undefined header")

    def query(self, command: str) -> str:
        self.commands.append(command)
        if command == ":SYST:ERR?":
            return (self.errors.pop(0) if self.errors else "+0,No error") + "\n"
        if command in {":SENS:ZERO:AUTO?", ":CALC:NULL:STAT?"}:
            self.errors.append("-113,Undefined header")
        replies = {
            "*IDN?": self.idn + "\n",
            ":SENS:FUNC?": f'"{self.dmm_function}"\n',
            ":SENS:VOLT:DC:RANG:AUTO?": "1\n",
            ":SENS:VOLT:DC:NPLC?": "1\n",
            ":SENS:VOLT:DC:ZERO:AUTO?": "1\n",
            ":SENS:VOLT:DC:NULL:STAT?": "1\n",
            ":SENS:VOLT:DC:NULL:VAL?": "0.25\n",
            ":SENS:RES:RANG:AUTO?": "1\n",
            ":SENS:RES:RANG?": "1000\n",
            ":SENS:RES:NPLC?": "1\n",
            ":SENS:RES:ZERO:AUTO?": "1\n",
            ":SENS:RES:NULL:STAT?": "1\n",
            ":SENS:RES:NULL:VAL?": "0.25\n",
            ":INIT:CONT?": "1\n",
            ":TRIG:SOUR?": self.trigger_source + "\n",
            ":READ?": "1.0\n",
            ":FETC?": "1.5\n",
            ":OUTP1:LOAD?": "INF\n",
            ":SOUR1:FUNC?": f"{self.function}\n",
            ":SOUR1:FREQ?": "1000\n",
            ":SOUR1:VOLT?": "1\n",
            ":SOUR1:VOLT:OFFS?": "0\n",
            ":SOUR1:PHAS?": "0\n",
            ":SOUR1:FUNC:PULS:DCYC?": "25\n",
            ":OUTP1?": "0\n",
            ":OUTP2?": "0\n",
        }
        return replies.get(command, "0\n")

    def close(self) -> None:
        pass


class FakeVisaManager:
    def __init__(self, instrument: FakeVisaInstrument) -> None:
        self.instrument = instrument
        self.close_calls = 0
        self.fail_resource: str | None = None

    def open_resource(self, resource: str) -> FakeVisaInstrument:
        if resource == self.fail_resource:
            raise OSError("simulated VXI-11 RPCError")
        return self.instrument

    def close(self) -> None:
        self.close_calls += 1


def patch_manager(monkeypatch: pytest.MonkeyPatch, module: object, instrument: FakeVisaInstrument) -> None:
    monkeypatch.setattr(module.pyvisa, "ResourceManager", lambda *_args: FakeVisaManager(instrument))


def test_dmm_null_uses_supported_calculation_commands_and_readback(monkeypatch: pytest.MonkeyPatch) -> None:
    instrument = FakeVisaInstrument()
    patch_manager(monkeypatch, dmm_module, instrument)
    driver = dmm_module.DigitalMultimeterDriver("TCPIP::dmm::INSTR")

    result = driver.configure("DCV", null_enabled=True, null_offset=0.25)
    state = driver.read_state()

    assert instrument.timeout == 10000
    assert instrument.read_termination == "\n"
    assert instrument.write_termination == "\n"
    assert result["null_enabled"] is True
    assert state["null_enabled"] is True
    assert ":SENS:VOLT:DC:NULL:VAL 0.25" in instrument.commands
    assert ":SENS:VOLT:DC:NULL:STAT ON" in instrument.commands
    assert ":SENS:VOLT:DC:ZERO:AUTO ON" in instrument.commands
    assert ":SENS:ZERO:AUTO ON" not in instrument.commands
    assert ":CALC:NULL:STAT ON" not in instrument.commands
    assert ":SENS:VOLT:DC:NULL:STAT?" in instrument.commands
    assert ":SENS:VOLT:DC:NULL:VAL?" in instrument.commands
    assert ":TRIG:SOUR IMM" in instrument.commands
    assert ":INIT:CONT ON" not in instrument.commands
    assert ":INIT:CONT?" not in instrument.commands


def test_dmm_single_and_hold_modes_use_supported_triggering(monkeypatch: pytest.MonkeyPatch) -> None:
    instrument = FakeVisaInstrument()
    patch_manager(monkeypatch, dmm_module, instrument)
    driver = dmm_module.DigitalMultimeterDriver("TCPIP::dmm::INSTR")

    driver.configure("DCV", trigger_mode="SINGLE")
    single = driver.read()
    driver.configure("DCV", trigger_mode="HOLD")
    held = driver.read()

    assert single["value"] == 1.5
    assert held["value"] == 1.5
    assert ":TRIG:SOUR BUS" in instrument.commands
    assert ":INIT" in instrument.commands
    assert "*TRG" in instrument.commands
    assert ":FETC?" in instrument.commands
    assert ":INIT:CONT OFF" not in instrument.commands
    assert ":INIT:CONT?" not in instrument.commands


def test_dmm_switches_resistance_and_dc_voltage_with_actual_function_readback(monkeypatch: pytest.MonkeyPatch) -> None:
    instrument = FakeVisaInstrument()
    patch_manager(monkeypatch, dmm_module, instrument)
    driver = dmm_module.DigitalMultimeterDriver("TCPIP::dmm::INSTR")

    resistance = driver.configure("RES", range_value=1000, nplc=10, null_enabled=True)
    volts = driver.configure("DCV", range_value="AUTO", nplc=1)

    assert resistance["function"] == "RES"
    assert resistance["unit"] == "ohm"
    assert volts["function"] == "DCV"
    assert volts["unit"] == "V"
    assert ":CONF:RES" in instrument.commands
    assert ':SENS:FUNC "RES"' in instrument.commands
    assert ":SENS:RES:RANG 1000" in instrument.commands
    assert ":SENS:RES:NPLC 10" in instrument.commands
    assert ":SENS:RES:NULL:STAT ON" in instrument.commands
    assert ':SENS:FUNC "VOLT:DC"' in instrument.commands
    assert ":SENS:VOLT:DC:RANG:AUTO ON" in instrument.commands


def test_dmm_function_switch_refuses_a_scpi_error(monkeypatch: pytest.MonkeyPatch) -> None:
    instrument = FakeVisaInstrument(reject=':SENS:FUNC "RES"')
    patch_manager(monkeypatch, dmm_module, instrument)
    driver = dmm_module.DigitalMultimeterDriver("TCPIP::dmm::INSTR")

    with pytest.raises(RuntimeError, match="DMM error queue.*Undefined header"):
        driver.configure("RES")

    assert ":SYST:ERR?" in instrument.commands
    assert instrument.errors == []


def test_dmm_does_not_report_unsupported_active_function_as_dc_voltage(monkeypatch: pytest.MonkeyPatch) -> None:
    instrument = FakeVisaInstrument()
    instrument.dmm_function = "CURR"
    patch_manager(monkeypatch, dmm_module, instrument)
    driver = dmm_module.DigitalMultimeterDriver("TCPIP::dmm::INSTR")

    with pytest.raises(RuntimeError, match="unsupported function 'CURR'"):
        driver.read_state()


def test_fgen_rejected_config_is_reported_before_state_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    rejected = ":SOUR1:VOLT 2"
    instrument = FakeVisaInstrument(reject=rejected)
    patch_manager(monkeypatch, fgen_module, instrument)
    driver = fgen_module.FunctionGeneratorDriver("TCPIP::fgen::INSTR")

    with pytest.raises(RuntimeError, match="SCPI error.*Undefined header"):
        driver.configure("SIN", 1000, 2, 0)

    rejected_index = instrument.commands.index(rejected)
    error_check_index = instrument.commands.index(":SYST:ERR?", rejected_index)
    assert rejected_index < error_check_index
    assert ":OUTP1:LOAD?" not in instrument.commands
    assert instrument.commands.index(":OUTP1 OFF", rejected_index) < instrument.commands.index("*CLS", rejected_index)


def test_fgen_pulse_duty_cycle_uses_function_subsystem(monkeypatch: pytest.MonkeyPatch) -> None:
    instrument = FakeVisaInstrument()
    patch_manager(monkeypatch, fgen_module, instrument)
    driver = fgen_module.FunctionGeneratorDriver("TCPIP::fgen::INSTR")

    result = driver.configure("PULS", 1000, 1, 0, duty_cycle=25)

    assert result["duty_cycle"] == 25
    assert ":SOUR1:VOLT:UNIT VPP" in instrument.commands
    assert ":SOUR1:FUNC:PULS:DCYC 25" in instrument.commands
    assert ":SOUR1:FUNC:PULS:DCYC?" in instrument.commands
    assert ":SOUR1:PULS:DCYC 25" not in instrument.commands


def test_fgen_load_is_set_before_requested_vpp_to_preserve_amplitude(monkeypatch: pytest.MonkeyPatch) -> None:
    instrument = FakeVisaInstrument()
    patch_manager(monkeypatch, fgen_module, instrument)
    driver = fgen_module.FunctionGeneratorDriver("TCPIP::fgen::INSTR")

    result = driver.configure("SIN", 1000, 1.0, 0.0, load="INF")

    load_index = instrument.commands.index(":OUTP1:LOAD INF")
    amplitude_index = instrument.commands.index(":SOUR1:VOLT 1")
    assert load_index < amplitude_index
    assert result["vpp"] == 1.0
    assert result["output_enabled"] is False


def test_failed_fgen_connection_does_not_close_shared_visa_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    """PyVISA shares a ResourceManager, so a failed open must not close other devices."""
    instrument = FakeVisaInstrument()
    manager = FakeVisaManager(instrument)
    manager.fail_resource = "TCPIP::bad-fgen::INSTR"
    monkeypatch.setattr(fgen_module.pyvisa, "ResourceManager", lambda *_args: manager)

    with pytest.raises(ConnectionError, match="simulated VXI-11 RPCError"):
        fgen_module.FunctionGeneratorDriver(manager.fail_resource)

    assert manager.close_calls == 0
    assert instrument.query("*IDN?").startswith("Keysight Technologies")


def test_closing_one_fgen_session_keeps_shared_manager_open(monkeypatch: pytest.MonkeyPatch) -> None:
    instrument = FakeVisaInstrument()
    manager = FakeVisaManager(instrument)
    monkeypatch.setattr(fgen_module.pyvisa, "ResourceManager", lambda *_args: manager)
    driver = fgen_module.FunctionGeneratorDriver("TCPIP::fgen::INSTR")

    driver.close()

    assert manager.close_calls == 0
    assert ":OUTP1 OFF" in instrument.commands
    assert ":OUTP2 OFF" in instrument.commands


@pytest.mark.parametrize("model", ["33500B", "33522B"])
def test_fgen_identity_accepts_33500b_series_models(monkeypatch: pytest.MonkeyPatch, model: str) -> None:
    instrument = FakeVisaInstrument(idn=f"Keysight Technologies,{model},MY00000000,A.03.00")
    patch_manager(monkeypatch, fgen_module, instrument)
    driver = fgen_module.FunctionGeneratorDriver("TCPIP::fgen::INSTR")

    assert model in driver.identity()
