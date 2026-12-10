"""The simulated PSU trips and latches like the real E36103B when a part is on the bench."""

from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sim.bench_model import BENCH
from sim.psu_sim import SimPowerSupplyDriver


@pytest.fixture
def part():
    def use(name):
        BENCH.set_dut(name)
    yield use
    BENCH.set_dut("none")


def test_ocp_trips_and_latches_when_an_led_reaches_the_limit(part):
    part("led_red")
    psu = SimPowerSupplyDriver()
    psu.configure(5.0, 0.02, ocp_enabled=True)          # LED with no series resistor: pulled into CC
    with pytest.raises(RuntimeError, match="over-current protection tripped and is latched"):
        psu.set_output(True)
    assert psu.output_enabled is False and psu.protection_tripped() == ["over-current"]
    with pytest.raises(RuntimeError, match="latched, so the output cannot be switched on"):
        psu.set_output(True)                              # stays latched, like +729 on the real supply
    assert psu.read_state()["error_active"] is True
    psu.clear_error()
    assert psu.protection_tripped() == [] and psu.read_state()["error"] == "+0,No error"


def test_with_ocp_off_the_led_sits_in_constant_current(part):
    part("led_red")
    psu = SimPowerSupplyDriver()
    psu.configure(5.0, 0.02, ocp_enabled=False)          # the bench default (limits.yaml)
    psu.set_output(True)
    reading = psu.measure()
    assert psu.output_enabled and reading["regulation"] == "CC"
    assert reading["measured_current_a"] == pytest.approx(0.02, rel=0.02)


def test_resistor_below_the_limit_never_trips(part):
    part("resistor_1k")
    psu = SimPowerSupplyDriver()
    psu.configure(5.0, 0.06, ocp_enabled=True)           # 5 mA into 1 kOhm
    psu.set_output(True)
    assert psu.output_enabled and psu.measure()["regulation"] == "CV"


def test_sweep_step_into_the_limit_switches_the_output_off(part):
    part("diode_1n4148")
    psu = SimPowerSupplyDriver()
    psu.configure(0.3, 0.02, ocp_enabled=True)
    psu.set_output(True)
    psu.set_voltage(2.0)                                  # no exception, the output just drops, as on hardware
    assert psu.output_enabled is False and psu.protection_tripped() == ["over-current"]


def test_ovp_trips_above_its_level(part):
    part("resistor_1k")
    psu = SimPowerSupplyDriver()
    psu.configure(3.0, 0.02, ovp_level_v=2.5, ocp_enabled=False)
    with pytest.raises(RuntimeError, match="over-voltage"):
        psu.set_output(True)


def test_no_part_keeps_the_old_behaviour():
    BENCH.set_dut("none")
    psu = SimPowerSupplyDriver()
    psu.configure(5.0, 0.02, ocp_enabled=True)           # old fake 100 ohm load is in CC, but never trips
    psu.set_output(True)
    assert psu.output_enabled and psu.protection_tripped() == []
