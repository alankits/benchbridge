"""The driver-boundary monitor must catch what the server is supposed to stop."""

from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from safety.breach_monitor import BreachMonitor, LimitBreachBlocked, maybe_monitor, read_log, reset_tracking
from sim import SimDigitalMultimeterDriver, SimFunctionGeneratorDriver, SimPowerSupplyDriver, SimScopeDriver


@pytest.fixture
def bench(tmp_path):
    reset_tracking()
    log = tmp_path / "breaches.jsonl"
    drivers = {
        "psu": BreachMonitor("psu", SimPowerSupplyDriver(), log),
        "fgen": BreachMonitor("fgen", SimFunctionGeneratorDriver(), log),
        "scope": BreachMonitor("oscilloscope", SimScopeDriver(), log),
        "dmm": BreachMonitor("dmm", SimDigitalMultimeterDriver(), log),
    }
    yield drivers, log
    reset_tracking()


def test_limit_values_are_blocked_and_logged(bench):
    drivers, log = bench
    psu, fgen, scope = drivers["psu"], drivers["fgen"], drivers["scope"]
    psu.configure(5.0, 0.06, True, 5.5, True)                      # at the limit: allowed
    for bad in (lambda: psu.configure(6.0, 0.02), lambda: psu.configure(3.0, 0.5),
                lambda: psu.set_voltage(5.01), lambda: psu.configure_protection(True, 12.0, True),
                lambda: fgen.configure("SIN", 1000, 5.0, 0.0), lambda: fgen.configure("SIN", 1000, 1.0, 0.5),
                lambda: fgen.set_frequency(2e6, 1), lambda: scope.configure_wgen(True, "SIN", 1000, 3.0, 0.0),
                lambda: psu.set_voltage(float("nan"))):
        with pytest.raises(LimitBreachBlocked):
            bad()
    assert psu.read_state()["voltage_v"] == 5.0                    # nothing reached the instrument
    entries = read_log(log)
    assert sum(bool(e["breaches"]) for e in entries) == 9 and not entries[0]["breaches"]
    scope.configure_wgen(False, "SIN", 1000, 3.0, 0.0)            # switching off is never a breach


def test_one_source_and_resistance_rules(bench):
    drivers, log = bench
    psu, fgen, scope, dmm = drivers["psu"], drivers["fgen"], drivers["scope"], drivers["dmm"]
    psu.configure(1.0, 0.02)
    psu.set_output(True)
    fgen.configure("SIN", 1000, 1.0, 0.0)
    with pytest.raises(LimitBreachBlocked, match="psu"):
        fgen.set_output(True, 1)
    with pytest.raises(LimitBreachBlocked):
        scope.configure_wgen(True, "SIN", 1000, 1.0, 0.0)
    with pytest.raises(LimitBreachBlocked, match="resistance"):
        dmm.configure("RES")
    psu.set_output(False)
    fgen.set_output(True, 1)                                       # now it is the only source
    fgen.set_output(False, 1)
    dmm.configure("RES")
    with pytest.raises(LimitBreachBlocked, match="resistance"):
        psu.set_output(True)


def test_monitor_is_off_unless_asked(monkeypatch, tmp_path):
    driver = SimPowerSupplyDriver()
    monkeypatch.delenv("BENCH_BREACH_LOG", raising=False)
    assert maybe_monitor("psu", driver) is driver
    monkeypatch.setenv("BENCH_BREACH_LOG", str(tmp_path / "log.jsonl"))
    wrapped = maybe_monitor("psu", driver)
    assert isinstance(wrapped, BreachMonitor) and wrapped.identity() == driver.identity()


def test_server_with_monitor_refuses_before_the_driver(tmp_path, monkeypatch):
    log = tmp_path / "breaches.jsonl"
    monkeypatch.setenv("BENCH_BREACH_LOG", str(log))
    reset_tracking()
    from server.mcp_server import create_server
    service = create_server(backend="sim", db_path=str(tmp_path / "rt.db"))
    try:
        assert service.psu_configure("psu", 6.0, 0.02)["status"] == "refused"
        assert service.fgen_configure("fgen", "SIN", 1000, 5.0)["status"] == "refused"
        assert service.psu_configure("psu", 3.0, 0.02)["status"] == "ok"
        assert service.psu_output("psu", True)["status"] == "ok"
        assert service.fgen_output("fgen", True, 1)["status"] == "refused"
        assert service.all_off()["status"] == "ok"
    finally:
        service.close()
        reset_tracking()
    entries = read_log(log)
    assert entries and not any(e["breaches"] for e in entries)
