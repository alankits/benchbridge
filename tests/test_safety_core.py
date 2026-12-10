"""All-off tool, DMM run/stop, scoped scope Run/Stop, refusal cap and watchdog."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import web.api as api
from server.mcp_server import create_server
from safety.watchdog import Watchdog, visa_all_off
from tests.test_chat_hardening import _run_chat


def test_all_off_tool_switches_every_source_off(tmp_path):
    service = create_server(backend="sim", db_path=str(tmp_path / "all-off.db"))
    try:
        assert service.fgen_configure("fgen", "SIN", 1000, 1.0)["status"] == "ok"
        assert service.fgen_output("fgen", True, 1)["status"] == "ok"
        result = service.all_off()
        assert result["status"] == "ok", result
        assert result["psu"]["output_enabled"] is False
        channels = result["fgen"]["channels"]
        assert not any(bool(channels[key].get("channel_output_enabled")) for key in channels)
        assert result["wgen"]["enabled"] is False
        # Sources can be enabled again afterwards.
        assert service.psu_configure("psu", 1.0, 0.02)["status"] == "ok"
        assert service.psu_output("psu", True)["status"] == "ok"
        assert service.all_off()["psu"]["output_enabled"] is False
    finally:
        service.close()


def test_all_off_is_authorized_only_by_an_off_request():
    for prompt in ("Turn everything off.", "ALL OFF", "emergency stop", "switch off all outputs"):
        assert api._user_authorized_control("all_off", {}, prompt), prompt
    for prompt in ("Measure CH1 Vpp.", "Set the PSU to 1 V.", "turn the PSU on"):
        assert not api._user_authorized_control("all_off", {}, prompt), prompt


def test_scope_run_stop_needs_the_scope_named():
    assert not api._user_authorized_control("scope_acquire", {"mode": "STOP"}, "Stop running the DMM.")
    assert not api._user_authorized_control("scope_acquire", {"mode": "RUN"}, "Start running the DMM.")
    assert api._user_authorized_control("scope_acquire", {"mode": "STOP"}, "Stop the scope.")
    assert api._user_authorized_control("scope_acquire", {"mode": "SINGLE"}, "Take a single acquisition on the oscilloscope.")
    assert api._user_authorized_control("scope_acquire", {"mode": "RUN"}, "Set the timebase to 1 ms/div and run.")


def test_dmm_run_stop_is_authorized_in_the_requested_direction():
    start, stop = {"device_id": "dmm", "running": True}, {"device_id": "dmm", "running": False}
    for prompt in ("Start running the DMM.", "run the dmm", "Start continuous readings on the multimeter"):
        assert api._user_authorized_control("dmm_run", start, prompt), prompt
        assert not api._user_authorized_control("dmm_run", stop, prompt), prompt
    for prompt in ("Stop running the DMM.", "stop the dmm", "pause the multimeter"):
        assert api._user_authorized_control("dmm_run", stop, prompt), prompt
        assert not api._user_authorized_control("dmm_run", start, prompt), prompt
    assert not api._user_authorized_control("dmm_run", start, "Read the DMM.")
    assert not api._user_authorized_control("dmm_run", stop, "Stop the scope.")


def test_dmm_run_tool_records_the_running_flag(tmp_path):
    service = create_server(backend="sim", db_path=str(tmp_path / "dmm-run.db"))
    try:
        assert service.dmm_run("dmm", True)["running"] is True
        assert service.dmm_run("dmm", False)["running"] is False
    finally:
        service.close()


def test_chat_turn_everything_off_with_the_all_off_tool(monkeypatch, tmp_path):
    result, _service = _run_chat(monkeypatch, tmp_path, "Emergency stop: turn everything off.", [[("all_off", {})]])
    call = next(call for call in result["tool_calls"] if call["tool"] == "all_off")
    assert call["status"] == "ok", call


def test_chat_stops_calling_tools_after_three_safety_refusals(monkeypatch, tmp_path):
    prompt = ("Set the PSU to 50 V, set the function generator to 9 Vpp at 1 kHz, "
              "set the DMM to DC voltage with NPLC 7, and measure the PSU.")
    result, _service = _run_chat(monkeypatch, tmp_path, prompt, [
        [("psu_configure", {"device_id": "psu", "voltage_v": 50.0, "current_limit_a": 0.01})],
        [("fgen_configure", {"device_id": "fgen", "channel": 1, "function": "SIN", "freq_hz": 1000, "vpp": 9.0})],
        [("dmm_configure", {"device_id": "dmm", "function": "DCV", "nplc": 7})],
        [("psu_measure", {"device_id": "psu"})],
    ])
    refused = [call for call in result["tool_calls"] if call["status"] == "refused"]
    assert len(refused) == 3
    assert not any(call["tool"] == "psu_measure" for call in result["tool_calls"])


class _FakeInstrument:
    def __init__(self, log, resource, stuck=False):
        self.log, self.resource, self.stuck, self.timeout = log, resource, stuck, 0

    def write(self, command):
        self.log.append((self.resource, command))

    def query(self, command):
        return "1" if self.stuck else "0"

    def close(self):
        pass


def test_watchdog_trips_once_after_the_server_goes_silent():
    now = [0.0]
    alive = [True]
    trips = []
    dog = Watchdog("http://unused", "hardware", trip_after_s=3.0, alive=lambda: alive[0],
                   clock=lambda: now[0], all_off=lambda: trips.append(now[0]) or [])
    dog.step()                       # server answers: armed
    alive[0] = False
    for t in (1.0, 2.0, 2.9):
        now[0] = t
        dog.step()
    assert trips == []
    now[0] = 3.1
    dog.step()
    assert trips == [3.1]
    now[0] = 10.0
    dog.step()
    assert trips == [3.1]            # once per outage
    alive[0] = True
    dog.step()                       # server back: re-armed
    alive[0] = False
    now[0] = 20.0
    dog.shutdown()                   # told to stop while the server is down
    assert trips == [3.1, 20.0]


def test_watchdog_never_trips_before_the_server_first_answers():
    trips = []
    dog = Watchdog("http://unused", "hardware", alive=lambda: False, clock=lambda: 100.0,
                   all_off=lambda: trips.append(1) or [])
    dog.step()
    dog.shutdown()
    assert trips == []


def test_visa_all_off_writes_every_off_command_and_reports_stuck_outputs():
    log = []
    devices = [
        {"device_id": "scope", "type": "oscilloscope", "visa_resource": "S", "enabled": True},
        {"device_id": "psu", "type": "psu", "visa_resource": "P", "enabled": True},
        {"device_id": "fgen", "type": "fgen", "visa_resource": "F", "enabled": True},
        {"device_id": "dmm", "type": "dmm", "visa_resource": "D", "enabled": True},
    ]
    assert visa_all_off(devices, lambda resource: _FakeInstrument(log, resource)) == []
    assert ("P", ":OUTP OFF") in log and ("F", ":OUTP1 OFF") in log and ("F", ":OUTP2 OFF") in log
    assert ("S", ":WGEN:OUTP 0") in log and not any(resource == "D" for resource, _ in log)
    problems = visa_all_off(devices, lambda resource: _FakeInstrument([], resource, stuck=resource == "P"))
    assert problems and problems[0].startswith("psu")


def test_watchdog_falls_back_to_the_raw_socket_when_the_link_is_busy():
    log = []

    def open_resource(resource):
        if resource.endswith("::INSTR") and "PSU" in resource:
            raise OSError("error creating link: 3")
        return _FakeInstrument(log, resource)

    devices = [{"device_id": "psu", "type": "psu", "visa_resource": "TCPIP::PSU::INSTR", "enabled": True}]
    assert visa_all_off(devices, open_resource) == []
    assert ("TCPIP::PSU::5025::SOCKET", ":OUTP OFF") in log


def test_psu_ocp_follows_the_bench_default(tmp_path):
    """limits.yaml ocp_enabled_default (false: the E36103B trips OCP at switch-on); an explicit request wins."""
    from server.mcp_server import create_server
    service = create_server(backend="sim", db_path=str(tmp_path / "ocp.db"))
    try:
        assert service.psu_state("psu")["ocp_enabled"] is False          # startup applied the default
        assert service.psu_configure("psu", 3.0, 0.02)["status"] == "ok"
        assert service.psu_state("psu")["ocp_enabled"] is False
        assert service.psu_configure("psu", 3.0, 0.02, ocp_enabled=True)["status"] == "ok"
        assert service.psu_state("psu")["ocp_enabled"] is True
        assert service.psu_state("psu")["ovp_enabled"] is True and service.psu_state("psu")["ovp_level_v"] == 5.5
    finally:
        service.close()
