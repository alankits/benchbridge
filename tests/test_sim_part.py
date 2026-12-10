"""The simulated part: one choice shared by both processes, visible to admins only."""

import asyncio
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import web.api as api
from data import DataStore
from sim.bench_model import SimBench, part_choices
from tests.test_auth import _call, make_auth


def test_both_processes_see_the_same_part(tmp_path, monkeypatch):
    monkeypatch.setenv("BENCH_SIM_STATE", str(tmp_path / "sim_part.json"))
    monkeypatch.setenv("BENCH_SIM_DUT", "resistor_1k")
    api_side, instrument_side = SimBench(), SimBench()
    assert instrument_side.dut.name == "resistor_1k"
    api_side.set_dut("mystery")                       # random pick, written once
    assert instrument_side.dut.name == api_side.dut.name
    assert instrument_side.describe()["requested"] == "mystery"
    api_side.set_dut("rc_lowpass")
    assert instrument_side.dut.name == "rc_lowpass" and instrument_side.active
    api_side.set_dut("none")
    assert instrument_side.dut is None and not instrument_side.active


def test_without_a_state_file_each_bench_is_independent(monkeypatch):
    monkeypatch.setenv("BENCH_SIM_STATE", "")
    one, two = SimBench(), SimBench()
    one.set_dut("led_red")
    assert two.dut is None or two.dut.name != "led_red" or two.requested != "led_red"


def test_only_an_admin_can_see_or_change_the_part(tmp_path, monkeypatch):
    monkeypatch.setenv("BENCH_SIM_STATE", str(tmp_path / "sim_part.json"))
    monkeypatch.setattr(api, "BACKEND", "sim")
    monkeypatch.setattr(api, "DB_PATH", tmp_path / "gt.db")
    auth = make_auth()
    monkeypatch.setattr(api, "AUTH", auth)
    calls = []

    async def fake_tool(name, arguments, source="llm"):
        calls.append(name)
        return {"status": "ok"}
    monkeypatch.setattr(api.runtime, "scope_tool", fake_tool)
    monkeypatch.setattr(api.runtime, "session", object())

    assert _call(api.app, "GET", "/api/v1/sim/part")[0] == 401                      # not signed in
    assert _call(api.app, "GET", "/api/v1/sim/part", cookie=None)[0] == 401
    student = auth.login("student", "s-pass")[0]
    admin = auth.login("admin", "a-pass")[0]
    assert _call(api.app, "GET", "/api/v1/sim/part", cookie=student)[0] == 403        # students: no answer
    status, body, _ = _call(api.app, "POST", "/api/v1/sim/part", {"part": "led_red"}, cookie=admin)
    assert status == 200 and body["part"] == "led_red" and calls == ["all_off"]       # sources off first
    status, body, _ = _call(api.app, "GET", "/api/v1/sim/part", cookie=admin)
    assert status == 200 and body["part"] == "led_red" and {c["name"] for c in body["choices"]} >= {"mystery", "none"}
    assert _call(api.app, "POST", "/api/v1/sim/part", {"part": "toaster"}, cookie=admin)[0] == 400
    with DataStore(tmp_path / "gt.db") as store:
        rows = store.connection.execute("SELECT part, requested, set_by FROM ground_truth").fetchall()
    assert rows == [("led_red", "led_red", "admin")]


def test_service_token_cannot_read_the_answer(tmp_path, monkeypatch):
    """OpenCode and other agents use the service token: they must not see the hidden part."""
    monkeypatch.setattr(api, "BACKEND", "sim")
    auth = make_auth()
    monkeypatch.setattr(api, "AUTH", auth)
    from starlette.requests import Request
    scope = {"type": "http", "headers": [(b"authorization", f"Bearer {auth.service_token}".encode())],
             "method": "GET", "path": "/api/v1/sim/part"}
    with pytest.raises(api.HTTPException) as refused:
        api._require_sim_admin(Request(scope))
    assert refused.value.status_code == 403


def test_hardware_backend_has_no_sim_part_endpoint(monkeypatch):
    monkeypatch.setattr(api, "BACKEND", "hardware")
    from starlette.requests import Request
    with pytest.raises(api.HTTPException) as missing:
        api._require_sim_admin(Request({"type": "http", "headers": [], "method": "GET", "path": "/"}))
    assert missing.value.status_code == 404


def test_choices_cover_every_model():
    names = {choice["name"] for choice in part_choices()}
    assert {"mystery", "none", "resistor_1k", "led_red", "rc_lowpass", "rc_fault_load100"} <= names
