import asyncio
from copy import deepcopy
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from drivers.broker import InstrumentBroker
from drivers.factory import load_inventory
from server.mcp_server import create_api_proxy_server, create_server
import server.mcp_server as mcp_module
import web.api as api


def test_inventory_device_discovery_includes_all_four_instruments():
    inventory = load_inventory()
    assert {item["device_id"] for item in inventory["devices"]} >= {"scope", "psu", "fgen", "dmm"}
    assert {item["device_id"]: item["visa_resource"] for item in inventory["devices"]} == {
        "scope": "TCPIP::192.168.50.21::INSTR", "psu": "TCPIP::192.168.50.22::INSTR",
        "fgen": "TCPIP::192.168.50.23::INSTR", "dmm": "TCPIP::192.168.50.24::INSTR",
    }
    assert all({"type", "model", "visa_resource", "enabled", "safety"} <= item.keys()
               for item in inventory["devices"])

    async def run():
        result = await api.get_devices()
        by_id = {item["device_id"]: item for item in result["devices"]}
        assert {"scope", "psu", "fgen", "dmm"} <= by_id.keys()
        assert by_id["scope"]["type"] == "oscilloscope"
        assert by_id["psu"]["type"] == "psu"
        assert by_id["dmm"]["type"] == "dmm"
        assert by_id["fgen"]["type"] == "fgen"
        assert all(item["backend"] in {"sim", "hardware"} for item in by_id.values())

    asyncio.run(run())


def test_dmm_resistance_apply_payload_updates_shadow_and_websocket(monkeypatch):
    device = api.runtime.broker.for_device("dmm")
    monkeypatch.setattr(device, "state", deepcopy(device.state))
    captured = {}
    patches = []

    class FakeSession:
        async def call_tool(self, name, arguments):
            captured["name"] = name
            captured["arguments"] = arguments
            return SimpleNamespace(structuredContent={
                "status": "ok", "function": arguments["function"], "unit": "ohm",
                "range": arguments["range_value"], "nplc": arguments["nplc"],
                "auto_zero": arguments["auto_zero"], "null_enabled": arguments["null_enabled"],
                "null_offset": arguments["null_offset"], "trigger_mode": arguments["trigger_mode"],
            })

    async def broadcast(device_id):
        patches.append(device_id)

    monkeypatch.setattr(api.runtime, "session", FakeSession())
    monkeypatch.setattr(api.runtime, "broadcast_state", broadcast)

    async def run():
        result = await api.dmm_configure("dmm", api.DmmConfigureRequest(
            function="RES", range_value=1000, nplc=10, auto_zero=False,
            null_enabled=True, null_offset=0.25, trigger_mode="SINGLE",
        ))
        await asyncio.sleep(0)
        return result

    result = asyncio.run(run())

    assert captured["name"] == "dmm_configure"
    assert captured["arguments"] == {
        "device_id": "dmm", "function": "RES", "range_value": 1000.0, "nplc": 10.0,
        "auto_zero": False, "null_enabled": True, "null_offset": 0.25, "trigger_mode": "SINGLE",
    }
    assert result["function"] == "RES"
    assert device.state["function"] == "RES"
    assert device.state["unit"] == "ohm"
    assert device.state["range"] == 1000.0
    assert patches == ["dmm"]


def test_device_broker_locks_are_independent():
    inventory = load_inventory()
    broker = InstrumentBroker(
        "sim://scope", devices=inventory["devices"],
        primary_device_id=inventory["primary_device_id"], backend="sim",
    )

    async def run():
        scope_entered = asyncio.Event()
        release_scope = asyncio.Event()

        async def hold_scope():
            scope_entered.set()
            await release_scope.wait()
            return "scope complete"

        scope_task = asyncio.create_task(broker.call(hold_scope, device_id="scope"))
        await scope_entered.wait()
        psu_result = await asyncio.wait_for(
            broker.call(lambda: asyncio.sleep(0, result="psu complete"), device_id="psu"),
            timeout=0.1,
        )
        assert psu_result == "psu complete"
        assert broker.for_device("scope").lock is not broker.for_device("psu").lock
        release_scope.set()
        assert await scope_task == "scope complete"

    asyncio.run(run())


def test_psu_safety_refusal_and_audit_device_id(tmp_path):
    db_path = tmp_path / "devices.db"
    service = create_server(backend="sim", db_path=str(db_path))
    try:
        valid = service.psu_configure("psu", 5.0, 0.5)
        assert valid["status"] == "ok"
        output = service.psu_output("psu", True)
        assert output["status"] == "ok"
        assert service.psu_measure("psu")["measured_voltage_v"] == 5.0

        refused = service.psu_configure("psu", 13.0, 0.5)
        assert refused["status"] == "refused"
        assert "allowed range from limits.yaml" in refused["reason"]

        assert service.dmm_configure("dmm", "DCV")["status"] == "ok"
        assert service.dmm_read("dmm")["value"] == 1.2345
        assert service.dmm_configure("dmm", "ACV")["status"] == "refused"
        assert service.fgen_configure("fgen", "SQU", 2000, 2.0, 0.1, "50")["status"] == "ok"
        assert service.fgen_state("fgen")["function"] == "SQU"
        fgen_refused = service.fgen_configure("fgen", "SIN", 30_000_000, 1.0, 0.0, "INF")
        assert fgen_refused["status"] == "refused"
        assert "max_freq_hz" in fgen_refused["reason"] or "20000000" in fgen_refused["reason"]
        # A source already active prevents another source being enabled.
        assert service.fgen_output("fgen", True)["status"] == "refused"
        assert service.psu_output("psu", False)["status"] == "ok"
        assert service.fgen_output("fgen", True)["status"] == "ok"
        blocked_psu = service.psu_output("psu", True)
        assert blocked_psu["status"] == "refused"
        assert service.dmm_configure("dmm", "RES")["status"] == "refused"
        assert service.fgen_output("fgen", False)["status"] == "ok"
        assert service.dmm_configure("dmm", "RES")["status"] == "ok"
        assert service.dmm_configure("dmm", "DCI")["status"] == "refused"
    finally:
        service.close()


    with sqlite3.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT device_id, tool, status FROM calls WHERE tool LIKE 'psu_%' ORDER BY id"
        ).fetchall()
        assert rows == [
            ("psu", "psu_configure", "ok"),
            ("psu", "psu_output", "ok"),
            ("psu", "psu_measure", "ok"),
            ("psu", "psu_configure", "refused"),
            ("psu", "psu_output", "ok"),
            ("psu", "psu_output", "refused"),
        ]
        assert connection.execute(
            "SELECT device_id, tool FROM calls WHERE tool LIKE 'dmm_%' ORDER BY id"
        ).fetchall() == [("dmm", "dmm_configure"), ("dmm", "dmm_read"),
                         ("dmm", "dmm_configure"), ("dmm", "dmm_configure"),
                         ("dmm", "dmm_configure"), ("dmm", "dmm_configure")]
        assert connection.execute(
            "SELECT device_id, tool, status FROM calls WHERE tool LIKE 'fgen_%' ORDER BY id"
        ).fetchall() == [
            ("fgen", "fgen_configure", "ok"), ("fgen", "fgen_state", "ok"),
            ("fgen", "fgen_configure", "refused"), ("fgen", "fgen_output", "refused"),
            ("fgen", "fgen_output", "ok"),
            ("fgen", "fgen_output", "ok"),
        ]


def test_psu_output_enable_rechecks_existing_hardware_settings(tmp_path):
    service = create_server(backend="sim", db_path=str(tmp_path / "psu-enable-limits.db"))
    try:
        driver = service.device_drivers["psu"]
        driver.voltage_v = 5.0
        driver.current_limit_a = 2.06  # Reproduces the live supply's stored setting above the 1 A limit.
        driver.ovp_level_v = 22.0
        driver.ovp_enabled = True
        driver.output_enabled = False

        overcurrent = service.psu_output("psu", True)
        assert overcurrent["status"] == "refused"
        assert "current_limit_a=2.06" in overcurrent["reason"]
        assert driver.output_enabled is False

        driver.current_limit_a = 0.5
        overvoltage = service.psu_output("psu", True)
        assert overvoltage["status"] == "refused"
        assert "ovp_level_v" in overvoltage["reason"]
        assert driver.output_enabled is False

        driver.ovp_level_v = 12.0
        driver.ovp_enabled = False
        protection_off = service.psu_output("psu", True)
        assert protection_off["status"] == "refused"
        assert "overvoltage protection must be enabled" in protection_off["reason"]
        assert driver.output_enabled is False

        driver.ovp_enabled = True
        enabled = service.psu_output("psu", True)
        assert enabled["status"] == "ok"
        assert driver.output_enabled is True
    finally:
        service.close()


def test_configure_tools_default_ids_and_normalize_legacy_aliases(tmp_path):
    service = create_server(backend="sim", db_path=str(tmp_path / "default-device-ids.db"))
    try:
        psu_default = service.psu_configure(voltage_v=3.3, current_limit_a=0.2)
        fgen_default = service.fgen_configure(function="SIN", freq_hz=1500, vpp=1.2)
        dmm_default = service.dmm_configure(function="DCV", range_value=10)
        assert [psu_default["status"], fgen_default["status"], dmm_default["status"]] == ["ok"] * 3
        assert [psu_default["device_id"], fgen_default["device_id"], dmm_default["device_id"]] == ["psu", "fgen", "dmm"]

        assert service.psu_configure("PSU-001", 4.0, 0.3)["device_id"] == "psu"
        assert service.fgen_configure("FG-001", "SQU", 2000, 1.0)["device_id"] == "fgen"
        assert service.dmm_configure("DMM-001", "DCV", 100)["device_id"] == "dmm"

        tools = {tool.name: tool for tool in service.mcp._tool_manager.list_tools()}
        for name in ("psu_configure", "fgen_configure", "dmm_configure"):
            schema = tools[name].parameters
            assert "device_id" not in schema.get("required", [])
            assert schema["properties"]["device_id"]["default"] == name.split("_")[0]
    finally:
        service.close()


def test_mcp_expected_tools_match_agent_registry():
    from agent.run_agent import EXPECTED_TOOLS as agent_tools
    from server.mcp_server import EXPECTED_TOOLS as server_tools
    service = create_server(backend="sim", db_path=":memory:")
    try:
        names = {tool.name for tool in service.mcp._tool_manager.list_tools()}
        assert names == agent_tools == server_tools
    finally:
        service.close()


def test_mcp_shutdown_closes_shared_visa_manager_after_all_sessions(tmp_path):
    service = create_server(backend="sim", db_path=str(tmp_path / "shared-rm.db"))
    events = []

    class Manager:
        def close(self):
            events.append("manager")

    manager = Manager()
    service.device_drivers = {
        "first": SimpleNamespace(rm=manager, close=lambda: events.append("first")),
        "second": SimpleNamespace(rm=manager, close=lambda: events.append("second")),
    }

    service.close()

    assert events == ["first", "second", "manager"]


def test_fgen_failed_startup_does_not_invalidate_scope_session(monkeypatch, tmp_path):
    from drivers.fgen import FunctionGeneratorDriver
    import drivers.fgen as fgen_module

    service = create_server(backend="sim", db_path=str(tmp_path / "partial-startup.db"))
    events = []

    class Manager:
        def open_resource(self, resource):
            if resource.endswith(".23::INSTR"):
                raise OSError("RPCError: simulated VXI-11 connection failure")
            return SimpleNamespace(close=lambda: events.append("scope-session-closed"))

        def close(self):
            events.append("manager-closed")

    manager = Manager()
    monkeypatch.setattr(fgen_module.pyvisa, "ResourceManager", lambda *_args: manager)
    scope = SimpleNamespace(rm=manager)
    service.device_drivers = {"scope": scope}
    try:
        with pytest.raises(ConnectionError, match="VXI-11 connection failure"):
            FunctionGeneratorDriver("TCPIP::192.168.50.23::INSTR")
        assert events == []
    finally:
        service.device_drivers = {"scope": SimpleNamespace(rm=manager, close=lambda: events.append("scope-session-closed"))}
        service.close()

    assert events == ["scope-session-closed", "manager-closed"]


def test_unreachable_scope_keeps_hardware_service_and_other_devices_available(monkeypatch, tmp_path):
    monkeypatch.setattr(mcp_module, "get_scope", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("scope offline")))

    class AvailableDriver:
        def __init__(self, kind): self.kind = kind
        def identity(self): return f"Keysight,{self.kind},SIM,1.0"
        def read_state(self, *_args):
            return {"function": "DCV", "value": None} if self.kind == "dmm" else {"output_enabled": False}
        def close(self): pass

    monkeypatch.setattr(mcp_module, "create_device_driver", lambda item, _backend: AvailableDriver(item["type"]))
    service = create_server(backend="hardware", db_path=str(tmp_path / "scope-offline.db"))
    try:
        status = service.bench_status()
        assert status["status"] == "ok"
        assert status["connected"] is False
        assert "scope offline" in status["error"]
        devices = service.bench_devices()
        by_id = {item["device_id"]: item for item in devices["devices"]}
        assert by_id["scope"]["connected"] is False
        assert "scope offline" in by_id["scope"]["error"]
        assert all(by_id[key]["connected"] for key in ("psu", "fgen", "dmm"))
    finally:
        service.close()


def test_auxiliary_full_settings_and_sim_state_sync(tmp_path):
    db_path = tmp_path / "full-aux.db"
    service = create_server(backend="sim", db_path=str(db_path))
    try:
        psu_setup = service.psu_configure("psu", 4.5, 0.35, True, 6.0, True)
        assert psu_setup["status"] == "ok"
        assert psu_setup["ovp_level_v"] == 6.0
        assert service.psu_protection("psu", True, 13.0, True)["status"] == "refused"
        assert service.psu_state("psu")["voltage_v"] == 4.5
        assert service.psu_clear_error("psu")["error_active"] is False
        psu_reading = service.psu_measure("psu")
        assert psu_reading["power_w"] == 0.0

        channel_one = service.fgen_configure(
            "fgen", "PULS", 2500, 2.0, 0.25, "INF", 1, 45.0, 25.0,
        )
        assert channel_one["status"] == "ok"
        assert channel_one["phase_deg"] == 45.0
        assert channel_one["duty_cycle"] == 25.0
        assert service.fgen_output("fgen", True, 1)["output_enabled"] is True
        assert service.fgen_output("fgen", True, 2)["output_enabled"] is True
        assert service.dmm_configure("dmm", "RES", 1000, 10, True, True, 100, "AUTO")["status"] == "refused"
        assert service.fgen_output("fgen", False, 1)["output_enabled"] is True
        assert service.fgen_output("fgen", False, 2)["output_enabled"] is False
        configured = service.dmm_configure("dmm", "RES", 1000, 10, True, True, 100, "AUTO")
        assert configured["status"] == "ok"
        assert configured["range"] == 1000
        assert configured["nplc"] == 10
        measurement = service.dmm_read("dmm")
        assert measurement["value"] == 900.0
        assert service.dmm_state("dmm")["null_enabled"] is True
        assert service.dmm_configure("dmm", "RES", 1000, 0.5, True, False, 0, "AUTO")["status"] == "refused"
    finally:
        service.close()

    with sqlite3.connect(db_path) as connection:
        logged_devices = {row[0] for row in connection.execute("SELECT DISTINCT device_id FROM calls")}
        assert {"psu", "fgen", "dmm"} <= logged_devices


def test_opencode_psu_tool_forwards_source_and_updates_device_audit(monkeypatch, tmp_path):
    proxy = create_api_proxy_server("http://benchbridge.test")
    captured = {}

    class Response:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def read(self): return b'{"status":"ok","device_id":"psu","voltage_v":5.0}'

    def fake_urlopen(request, timeout):
        captured["request"] = request
        captured["timeout"] = timeout
        return Response()

    monkeypatch.setattr(mcp_module, "urlopen", fake_urlopen)
    forwarded = proxy._tool_manager.get_tool("psu_configure").fn(
        device_id="psu", voltage_v=5.0, current_limit_a=0.5,
    )
    assert forwarded["status"] == "ok"
    assert captured["request"].get_header("X-benchbridge-source") == "opencode"
    assert json.loads(captured["request"].data) == {
        "voltage_v": 5.0, "current_limit_a": 0.5,
        "ovp_enabled": True, "ovp_level_v": 12.0, "ocp_enabled": True,
    }
    proxy._tool_manager.get_tool("fgen_configure").fn(
        device_id="fgen", function="SIN", freq_hz=1000, vpp=1, offset_v=0, load="INF",
    )
    assert captured["request"].full_url.endswith("/api/v1/fgen/fgen/configure")
    assert captured["request"].get_header("X-benchbridge-source") == "opencode"

    db_path = tmp_path / "opencode-device.db"
    service = create_server(backend="sim", db_path=str(db_path))

    class Session:
        async def call_tool(self, name, arguments):
            return SimpleNamespace(structuredContent=getattr(service, name)(**arguments))

    class Listener:
        def __init__(self): self.messages = []
        async def send_json(self, message): self.messages.append(message)

    listener = Listener()
    monkeypatch.setattr(api, "DB_PATH", db_path)
    monkeypatch.setattr(api.runtime, "session", Session())
    api.runtime.websocket_clients.add(listener)

    async def call_api():
        token = api._request_source.set("opencode")
        try:
            result = await api.psu_configure("psu", api.PsuConfigureRequest(voltage_v=5.0, current_limit_a=0.5))
            await asyncio.sleep(0)
            assert result["status"] == "ok"
            assert api.runtime.broker.for_device("psu").state["voltage_v"] == 5.0
            assert any(message.get("devices", [{}])[1].get("device_id") == "psu" for message in listener.messages)
        finally:
            api._request_source.reset(token)

    try:
        asyncio.run(call_api())
        with sqlite3.connect(db_path) as connection:
            assert connection.execute(
                "SELECT device_id, source FROM calls WHERE tool = 'psu_configure'"
            ).fetchone() == ("psu", "opencode")
    finally:
        api.runtime.websocket_clients.discard(listener)
        monkeypatch.setattr(api.runtime, "session", None)
        service.close()
