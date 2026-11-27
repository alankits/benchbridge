import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from server.mcp_server import create_server
import web.api as api


def test_scope_api_routes_audit_and_broadcast(monkeypatch, tmp_path):
    db_path = tmp_path / "audit.db"
    with sqlite3.connect(db_path) as connection:
        connection.execute("CREATE TABLE calls (id INTEGER PRIMARY KEY, source TEXT)")
        connection.execute("INSERT INTO calls (id, source) VALUES (51, 'mcp')")

    class SimulatedSession:
        async def call_tool(self, name, args):
            if name == "scope_set_channel":
                data = {"channel": args["channel"], "enabled": True, "scale_v": 0.5,
                        "offset_v": 0.0, "coupling": "DC", "probe": 10.0}
            elif name == "scope_waveform":
                return SimpleNamespace(structuredContent={"status": "ok", "call_id": 51, "channel": args["channel"],
                    "points": 2, "min_v": -1.0, "max_v": 1.0, "time_s": [0.0, 0.001], "voltage_v": [-1.0, 1.0]})
            elif name == "scope_screenshot":
                capture_path = tmp_path / "capture.png"
                capture_path.write_bytes(b"\x89PNG\r\n\x1a\nfixture")
                return SimpleNamespace(structuredContent={"status": "ok", "call_id": 51, "path": str(capture_path)})
            else:
                data = args
            return SimpleNamespace(structuredContent={"status": "ok", "call_id": 51, "data": data})

    class Listener:
        def __init__(self):
            self.messages = []
        async def send_json(self, message):
            self.messages.append(message)

    monkeypatch.setattr(api, "DB_PATH", db_path)
    monkeypatch.setattr(api.runtime, "session", SimulatedSession())
    api.runtime.broker.connected = True
    listener = Listener()
    api.runtime.websocket_clients.add(listener)

    async def run():
        try:
            response = await api.scope_channel(api.ChannelRequest(channel=1, scale_v=0.5))
            assert response["status"] == "ok"
            waveform = await api.scope_waveform(channel=1, points=2)
            assert waveform["data"]["voltage_v"] == [-1.0, 1.0]
            screenshot = await api.scope_screenshot()
            assert screenshot["data"]["url"] == "/screenshots/capture.png"
            live_screen = await api.scope_live_screen()
            assert live_screen.media_type == "image/png"
            assert live_screen.headers["cache-control"] == "no-store"
            assert live_screen.body.startswith(b"\x89PNG\r\n\x1a\n")
            await asyncio.sleep(0)
            assert any(item["type"] == "state_patch" and item["state"]["channels"][1]["scale_v"] == 0.5 for item in listener.messages)
        finally:
            api.runtime.websocket_clients.discard(listener)
            monkeypatch.setattr(api.runtime, "session", None)

    asyncio.run(run())
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("SELECT source FROM calls WHERE id = 51").fetchone() == ("api",)


def test_sim_backend_api_write_updates_shadow_audit_and_websocket(monkeypatch, tmp_path):
    db_path = tmp_path / "sim-audit.db"
    monkeypatch.setattr(api, "DB_PATH", db_path)
    service = create_server(backend="sim", db_path=str(db_path))

    class SimSession:
        async def call_tool(self, name, args):
            return SimpleNamespace(structuredContent=getattr(service, name)(**args))

    class Listener:
        def __init__(self):
            self.messages = []
        async def send_json(self, message):
            self.messages.append(message)

    listener = Listener()
    monkeypatch.setattr(api.runtime, "session", SimSession())

    async def run():
        api.runtime.broker.connected = True
        api.runtime.websocket_clients.add(listener)
        try:
            response = await api.scope_channel(api.ChannelRequest(channel=1, scale_v=0.5))
            assert response["status"] == "ok"
            await asyncio.sleep(0.02)
            snapshot = await api.scope_state()
            assert snapshot["channels"][1]["scale_v"] == 0.5
            assert any(message["type"] == "state_patch" and message["state"]["channels"][1]["scale_v"] == 0.5
                       for message in listener.messages)
        finally:
            api.runtime.websocket_clients.discard(listener)
            monkeypatch.setattr(api.runtime, "session", None)

    try:
        asyncio.run(run())
        with sqlite3.connect(db_path) as connection:
            assert connection.execute(
                "SELECT source FROM calls WHERE tool = 'scope_set_channel' ORDER BY id DESC LIMIT 1"
            ).fetchone() == ("api",)
    finally:
        service.close()
