import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from drivers.broker import InstrumentBroker
from drivers.factory import load_inventory
from server.mcp_server import create_api_proxy_server, create_server
import server.mcp_server as mcp_module
import web.api as api


def test_inventory_device_discovery_includes_scope_psu_and_dmm():
    inventory = load_inventory()
    assert {item["device_id"] for item in inventory["devices"]} >= {"scope", "psu", "dmm"}
    assert all({"type", "model", "visa_resource", "enabled", "safety"} <= item.keys()
               for item in inventory["devices"])

    async def run():
        result = await api.get_devices()
        by_id = {item["device_id"]: item for item in result["devices"]}
        assert {"scope", "psu", "dmm"} <= by_id.keys()
        assert by_id["scope"]["type"] == "oscilloscope"
        assert by_id["psu"]["type"] == "psu"
        assert by_id["dmm"]["type"] == "dmm"
        assert all(item["backend"] in {"sim", "hardware"} for item in by_id.values())

    asyncio.run(run())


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
        assert "safety range" in refused["reason"]

        assert service.dmm_configure("dmm", "ACV")["status"] == "ok"
        assert service.dmm_read("dmm")["value"] == 0.7071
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
        ]
        assert connection.execute(
            "SELECT device_id, tool FROM calls WHERE tool LIKE 'dmm_%' ORDER BY id"
        ).fetchall() == [("dmm", "dmm_configure"), ("dmm", "dmm_read")]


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
    assert json.loads(captured["request"].data) == {"voltage_v": 5.0, "current_limit_a": 0.5}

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
