import asyncio
import json
import sqlite3
from pathlib import Path
import sys
from types import SimpleNamespace
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.mcp_server import EXPECTED_TOOLS, create_api_proxy_server, create_server
import server.mcp_server as mcp_module
import web.api as api


def test_opencode_proxy_uses_api_broker_safety_audit_and_broadcast(monkeypatch, tmp_path):
    db_path = tmp_path / "opencode-audit.db"
    service = create_server(backend="sim", db_path=str(db_path))

    class SimSession:
        async def call_tool(self, name, arguments):
            return SimpleNamespace(structuredContent=getattr(service, name)(**arguments))

    class Listener:
        def __init__(self):
            self.messages = []

        async def send_json(self, message):
            self.messages.append(message)

    class HttpResponse:
        def __init__(self, payload):
            self.payload = json.dumps(payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return self.payload

    monkeypatch.setattr(api, "DB_PATH", db_path)
    monkeypatch.setattr(api.runtime, "session", SimSession())
    api.runtime.broker.connected = True
    listener = Listener()
    api.runtime.websocket_clients.add(listener)

    def api_transport(request, timeout):
        assert timeout == 180
        assert request.get_header("X-benchbridge-source") == "opencode"

        async def dispatch():
            parsed = urlsplit(request.full_url)
            messages = []
            body = request.data or b""
            received = False

            async def receive():
                nonlocal received
                if received:
                    return {"type": "http.disconnect"}
                received = True
                return {"type": "http.request", "body": body, "more_body": False}

            async def send(message):
                messages.append(message)

            scope = {
                "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1", "method": request.method, "scheme": "http",
                "path": parsed.path, "raw_path": parsed.path.encode(),
                "query_string": parsed.query.encode(), "root_path": "",
                "headers": [(key.lower().encode(), value.encode()) for key, value in request.header_items()],
                "client": ("127.0.0.1", 1234), "server": ("127.0.0.1", 8000),
            }
            await api.app(scope, receive, send)
            status = next(message["status"] for message in messages if message["type"] == "http.response.start")
            response_body = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body")
            assert status == 200, response_body.decode(errors="replace")
            await asyncio.sleep(0)
            return json.loads(response_body.decode())

        return HttpResponse(asyncio.run(dispatch()))

    monkeypatch.setattr(mcp_module, "urlopen", api_transport)
    proxy = create_api_proxy_server("http://benchbridge.test")
    try:
        registered = {tool.name for tool in proxy._tool_manager.list_tools()}
        assert registered == EXPECTED_TOOLS

        result = proxy._tool_manager.get_tool("scope_set_channel").fn(
            channel=1, scale_v=0.5, coupling=None, enabled=True, offset_v=None, probe=None,
        )
        assert result["status"] == "ok"
        assert api.runtime.broker.snapshot()["channels"][1]["scale_v"] == 0.5

        refused = proxy._tool_manager.get_tool("scope_set_channel").fn(
            channel=1, scale_v=100.0, coupling=None, enabled=None, offset_v=None, probe=None,
        )
        assert refused["status"] == "refused"
        assert "scale" in refused["reason"].lower()

        assert any(
            message["type"] == "state_patch" and message["state"]["channels"][1]["scale_v"] == 0.5
            for message in listener.messages
        )
        with sqlite3.connect(db_path) as connection:
            assert connection.execute(
                "SELECT source, status FROM calls WHERE tool = 'scope_set_channel' ORDER BY id"
            ).fetchall() == [("opencode", "ok"), ("opencode", "refused")]
    finally:
        api.runtime.websocket_clients.discard(listener)
        monkeypatch.setattr(api.runtime, "session", None)
        service.close()


def test_opencode_proxy_offline_error_is_actionable():
    proxy = create_api_proxy_server("http://127.0.0.1:1")
    result = proxy._tool_manager.get_tool("bench_status").fn()
    assert result["status"] == "error"
    assert "Start BenchBridge first" in result["reason"]
    assert "./web/start.sh sim" in result["reason"]

