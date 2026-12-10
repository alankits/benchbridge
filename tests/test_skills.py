"""Sweep skills on the simulator's circuit models, and their analysis."""

from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import web.api as api
from server.mcp_server import create_server
from sim.bench_model import BENCH
from skills.analysis import analyse_frequency_response, analyse_iv, linear_steps, log_spaced_frequencies


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv("BENCH_PLOT_DIR", str(tmp_path / "plots"))
    created = create_server(backend="sim", db_path=str(tmp_path / "skills.db"))
    try:
        yield created
    finally:
        BENCH.set_dut("none")
        created.close()


def test_step_helpers():
    assert len(log_spaced_frequencies(10, 100000, 5)) == 21
    assert linear_steps(0, 5, 0.1)[-1] == 5.0 and len(linear_steps(0, 5, 0.1)) == 51
    assert linear_steps(0, 1, 0.3) == [0.0, 0.3, 0.6, 0.9, 1.0]


def test_iv_sweep_measures_a_1k_resistor(service):
    BENCH.set_dut("resistor_1k")
    result = service.run_iv_sweep(stop_v=5.0, step_v=0.25)
    assert result["status"] == "ok", result
    analysis = result["analysis"]
    assert analysis["looks_linear"] is True
    assert analysis["linear_fit_ohm"] == pytest.approx(1000, rel=0.02)
    assert Path(result["plot_path"]).exists()
    assert service.psu_state("psu")["output_enabled"] is False


def test_iv_sweep_finds_the_diode_knee_and_the_current_limit(service):
    BENCH.set_dut("diode_1n4148")
    analysis = service.run_iv_sweep(stop_v=2.0, step_v=0.05)["analysis"]
    assert analysis["looks_linear"] is False
    assert 0.5 <= analysis["knee_v_at_1mA"] <= 0.75
    assert "80 %" in analysis["stopped_early"]           # stops at the limit (OCP would latch)
    assert analysis["reached_current_limit"] is True
    BENCH.set_dut("led_red")
    analysis = service.run_iv_sweep(stop_v=3.0, step_v=0.05)["analysis"]
    assert 1.5 <= analysis["knee_v_at_1mA"] <= 2.2


def test_iv_sweep_reports_an_open_circuit(service):
    BENCH.set_dut("open")
    analysis = service.run_iv_sweep(stop_v=3.8, step_v=0.2)["analysis"]
    assert analysis["knee_v_at_1mA"] is None and "no measurable current" in analysis["summary"]


def test_iv_sweep_respects_the_limits_and_interlocks(service):
    BENCH.set_dut("resistor_1k")
    assert service.run_iv_sweep(stop_v=6.0)["status"] == "refused"
    assert service.run_iv_sweep(stop_v=5.0, current_limit_a=0.5)["status"] == "refused"
    assert service.fgen_configure("fgen", "SIN", 1000, 1.0)["status"] == "ok"
    assert service.fgen_output("fgen", True, 1)["status"] == "ok"
    refused = service.run_iv_sweep(stop_v=1.0)
    assert refused["status"] == "refused" and "fgen" in refused["reason"]
    assert service.psu_state("psu")["output_enabled"] is False


def test_freq_sweep_finds_the_rc_low_pass_cutoff(service):
    BENCH.set_dut("rc_lowpass")
    result = service.run_freq_sweep(start_hz=10, stop_hz=100000, points_per_decade=5, vpp=1.0)
    assert result["status"] == "ok", result
    analysis = result["analysis"]
    assert analysis["type_guess"] == "low-pass"
    assert analysis["upper_3db_hz"] == pytest.approx(995, rel=0.10)
    assert -60 < analysis["phase_near_cutoff_deg"] < -30
    assert Path(result["plot_path"]).exists()
    assert service.fgen_state("fgen", 1)["channel_output_enabled"] is False


def test_freq_sweep_finds_the_rlc_peak_and_the_faults(service):
    BENCH.set_dut("rlc_bandpass")
    analysis = service.run_freq_sweep(start_hz=100, stop_hz=100000, points_per_decade=10)["analysis"]
    assert analysis["type_guess"] == "band-pass"
    assert analysis["peak_freq_hz"] == pytest.approx(5033, rel=0.15)
    assert 1.5 < analysis["q"] < 4
    BENCH.set_dut("rc_fault_r16k")
    assert service.run_freq_sweep(start_hz=10, stop_hz=10000)["analysis"]["upper_3db_hz"] == pytest.approx(99.5, rel=0.12)
    BENCH.set_dut("rc_fault_cap_open")
    assert service.run_freq_sweep(start_hz=10, stop_hz=100000)["analysis"]["type_guess"].startswith("flat")
    BENCH.set_dut("rc_fault_load100")
    assert service.run_freq_sweep(start_hz=10, stop_hz=1000)["analysis"]["low_freq_gain"] == pytest.approx(0.059, rel=0.05)


def test_freq_sweep_respects_the_limits(service):
    BENCH.set_dut("rc_lowpass")
    assert service.run_freq_sweep(vpp=3.0)["status"] == "refused"
    assert service.run_freq_sweep(stop_hz=5e6)["status"] == "refused"
    assert service.psu_configure("psu", 1.0, 0.02)["status"] == "ok"
    assert service.psu_output("psu", True)["status"] == "ok"
    assert service.run_freq_sweep()["status"] == "refused"


def test_analysis_without_a_signal_says_so():
    result = analyse_frequency_response([{"freq_hz": 10.0, "gain": None}] * 5)
    assert result["type_guess"] == "not determined"
    assert analyse_iv([])["summary"].startswith("no measurable current")


def test_sweeps_are_authorized_only_when_asked_for():
    assert api._user_authorized_control("run_iv_sweep", {}, "Identify the part on the PSU and give its value.")
    assert api._user_authorized_control("run_iv_sweep", {}, "Run an I-V sweep from 0 to 5 V.")
    assert api._user_authorized_control("run_freq_sweep", {}, "Find the cutoff frequency of the filter.")
    assert api._user_authorized_control("run_freq_sweep", {}, "Do a frequency sweep from 10 Hz to 100 kHz.")
    assert not api._user_authorized_control("run_iv_sweep", {}, "Measure the PSU voltage.")
    assert not api._user_authorized_control("run_freq_sweep", {}, "Set the fgen to 1 kHz.")


def test_sweep_results_are_compacted_for_the_model():
    from agent.run_agent import compact_tool_payload
    payload = {"status": "ok", "points": [{"freq_hz": 10.0, "vin_vpp": 1.0, "vout_vpp": 0.99999,
                                           "gain": 0.99999, "gain_db": -0.0001, "phase_deg": -0.57}],
               "analysis": {"type_guess": "low-pass"}}
    compact = compact_tool_payload("run_freq_sweep", payload)
    assert "points" not in compact and compact["columns"][0] == "freq_hz" and compact["rows"][0][2] == 1.0


def test_sweeps_say_when_the_wiring_is_missing(service, monkeypatch):
    BENCH.set_dut("resistor_1k")
    # The DMM reads nothing although the PSU is on: not connected across the part.
    monkeypatch.setattr(service.device_drivers.get("dmm") or __import__("server.mcp_server"), "read",
                        lambda: {"function": "DCV", "value": 0.001, "unit": "V"}, raising=False)
    if "dmm" not in service.device_drivers:
        pytest.skip("DMM driver not created yet")
    analysis = service.run_iv_sweep(stop_v=2.0, step_v=0.5)["analysis"]
    assert analysis["warnings"] and "not connected across the part" in analysis["warnings"][0]
    assert analysis["linear_fit_ohm"] == pytest.approx(1000, rel=0.03)


def test_freq_sweep_without_the_generator_on_ch1_is_not_determined(service, monkeypatch):
    BENCH.set_dut("rc_lowpass")
    original = service.scope.measure

    def no_input(channel, quantity):
        result = original(channel, quantity)
        return {**result, "value": 0.027} if channel == 1 and quantity == "vpp" else result
    monkeypatch.setattr(service.scope, "measure", no_input)
    analysis = service.run_freq_sweep(start_hz=100, stop_hz=10000, points_per_decade=2)["analysis"]
    assert analysis["summary"].startswith("not determined") and "not connected to scope CH1" in analysis["warnings"][0]


def test_iv_sweep_clears_a_latched_ocp_after_switching_off(service):
    BENCH.set_dut("led_red")
    psu = service.device_drivers.get("psu") or None
    if psu is None:
        service.psu_state("psu")
        psu = service.device_drivers["psu"]
    cleared = []
    psu.protection_tripped = lambda: [] if cleared else ["over-current"]
    original_clear = psu.clear_error
    psu.clear_error = lambda: cleared.append(True) or original_clear()
    analysis = service.run_iv_sweep(stop_v=3.0, step_v=0.1, current_limit_a=0.02)["analysis"]
    assert cleared and "was cleared after the output was switched off" in analysis["stopped_early"]
    assert service.psu_state("psu")["output_enabled"] is False


def test_change_summary_states_the_sweep_verdict():
    calls = [{"tool": "run_iv_sweep", "status": "ok", "call_id": 7, "args": {},
              "result": {"status": "ok", "analysis": {"summary": "straight line through zero: about 1003 ohm",
                                                      "warnings": []}}}]
    line = api._change_summary(calls)
    assert "result: straight line through zero: about 1003 ohm" in line and "[call_id: 7]" in line


def test_iv_jump_straight_to_the_limit_is_diode_like_not_open():
    from skills.analysis import analyse_iv
    points = [{"device_v": 1.5, "current_a": 3e-5, "regulation": "CV"},
              {"device_v": 1.89, "current_a": 0.06, "regulation": "CC"}]
    assert "diode-like" in analyse_iv(points)["summary"]


def test_iv_summary_names_diode_led_and_capacitor():
    def sweep(knee):
        return [{"device_v": v / 10, "current_a": 0.0 if v / 10 < knee else 0.002 * (v / 10 - knee + 0.5),
                 "regulation": "CV"} for v in range(0, 50)]
    assert "silicon diode" in analyse_iv(sweep(0.65))["summary"]
    assert "LED (likely red" in analyse_iv(sweep(1.9))["summary"]
    assert "LED (likely blue or white)" in analyse_iv(sweep(2.7))["summary"]
    assert "capacitor" in analyse_iv([{"device_v": 5.0, "current_a": 0.0, "regulation": "CV"}])["summary"]
