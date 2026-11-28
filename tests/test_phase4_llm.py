import asyncio
import json
import sqlite3
from types import SimpleNamespace

import httpx2
from openai import RateLimitError

from agent.run_agent import EXPECTED_TOOLS as AGENT_EXPECTED_TOOLS, create_chat_completion_with_retry
from server.mcp_server import EXPECTED_TOOLS as SERVER_EXPECTED_TOOLS, create_server
import web.api as api


def test_expected_mcp_tools_are_in_sync():
    assert api.EXPECTED_TOOLS == AGENT_EXPECTED_TOOLS == SERVER_EXPECTED_TOOLS
    assert "scope_clear_measurements" in SERVER_EXPECTED_TOOLS
    assert "scope_read_state" in SERVER_EXPECTED_TOOLS


def test_sim_scope_state_read_is_recorded_and_returns_full_state(tmp_path):
    service = create_server(backend="sim", db_path=str(tmp_path / "state.db"))
    try:
        result = service.scope_read_state()
        assert result["status"] == "ok"
        assert set(result["state"]["channels"]) == {1, 2, 3, 4}
        assert result["state"]["channels"][1]["enabled"] is True
    finally:
        service.close()


def rate_limit_error():
    request = httpx2.Request("POST", "https://provider.invalid/v1/chat/completions")
    response = httpx2.Response(429, request=request)
    return RateLimitError("rate limited", response=response, body={"error": "rate limited"})


def test_llm_multi_tool_turn_updates_shadow_audit_broadcast_and_citations(monkeypatch, tmp_path):
    db_path = tmp_path / "llm-audit.db"
    monkeypatch.setattr(api, "DB_PATH", db_path)
    service = create_server(backend="sim", db_path=str(db_path))

    class SimSession:
        async def call_tool(self, name, args):
            return SimpleNamespace(structuredContent=getattr(service, name)(**args))

    tool_specs = [
        ("scope_set_channel", {"channel": 1, "scale_v": 0.5}),
        ("scope_set_horizontal_position", {"position_s": 0.001}),
        ("scope_set_acquisition_type", {"mode": "AVER"}),
    ]
    calls = [SimpleNamespace(
        id=f"tool-call-{index}",
        function=SimpleNamespace(name=name, arguments=json.dumps(args)),
    ) for index, (name, args) in enumerate(tool_specs)]

    class ToolMessage:
        content = None
        tool_calls = calls
        def model_dump(self, **_kwargs):
            return {"role": "assistant", "content": None, "tool_calls": []}

    class FinalMessage:
        content = "Set CH1 to 0.5 V/div, moved the horizontal position, and selected averaging."
        tool_calls = None

    class Completions:
        def __init__(self):
            self.count = 0
        async def create(self, **_kwargs):
            self.count += 1
            message = ToolMessage() if self.count == 1 else FinalMessage()
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    class Listener:
        def __init__(self):
            self.messages = []
        async def send_json(self, message):
            self.messages.append(message)

    listener = Listener()
    completions = Completions()
    old = (api.runtime.session, api.runtime.client, api.runtime.history,
           api.runtime.session_context, api.runtime.status_call_id)
    api.runtime.session = SimSession()
    api.runtime.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    api.runtime.history = [{"role": "system", "content": api.SYSTEM_PROMPT}, {"role": "system", "content": "sim status"}]
    api.runtime.session_context = {"role": "system", "content": "sim status"}
    api.runtime.status_call_id = None
    api.runtime.broker.state = service.bench_status()["state"]
    api.runtime.broker.connected = True
    api.runtime.websocket_clients.add(listener)

    async def run():
        try:
            result = await api.runtime.chat("Set CH1 to 0.5 V/div, move horizontal position to 1 ms, and use averaging.")
            await asyncio.sleep(0.01)
            assert result["citation_check"]["passed"] is True
            ids = {call["call_id"] for call in result["tool_calls"]}
            assert len(ids) == 3
            assert all(f"[call_id: {call_id}]" in result["reply"] for call_id in ids)
            assert api.runtime.broker.state["channels"][1]["scale_v"] == 0.5
            assert api.runtime.broker.state["horizontal_position_s"] == 0.001
            assert api.runtime.broker.state["acquisition"] == "AVER"
            patches = [message["state"] for message in listener.messages if message.get("type") == "state_patch"]
            assert patches and patches[-1]["acquisition"] == "AVER"
        finally:
            api.runtime.websocket_clients.discard(listener)
            api.runtime.session, api.runtime.client, api.runtime.history, \
                api.runtime.session_context, api.runtime.status_call_id = old

    try:
        asyncio.run(run())
        with sqlite3.connect(db_path) as connection:
            rows = connection.execute(
                "SELECT tool, source FROM calls WHERE run_id = ? AND tool IN (?, ?, ?)",
                (service.run_id, *(name for name, _args in tool_specs)),
            ).fetchall()
        assert set(rows) == {(name, "llm") for name, _args in tool_specs}
    finally:
        service.close()


def test_rate_limit_backoff_uses_four_then_eight_seconds():
    class Completions:
        def __init__(self):
            self.calls = 0
        async def create(self, **_kwargs):
            self.calls += 1
            if self.calls < 3:
                raise rate_limit_error()
            return "complete"

    delays = []
    async def fake_sleep(delay):
        delays.append(delay)

    async def run():
        completions = Completions()
        result = await create_chat_completion_with_retry(
            SimpleNamespace(chat=SimpleNamespace(completions=completions)),
            sleep=fake_sleep,
            model="test-model",
        )
        assert result == "complete"
        assert completions.calls == 3

    asyncio.run(run())
    assert delays == [4.0, 8.0]


def test_chat_returns_structured_rate_limit_json(monkeypatch):
    async def rate_limited(_message):
        raise rate_limit_error()

    monkeypatch.setattr(api.runtime, "chat", rate_limited)
    response = asyncio.run(api.post_chat(api.ChatRequest(message="test")))
    assert response.status_code == 429
    body = json.loads(response.body)
    assert body["error"]["code"] == "llm_rate_limited"
    assert body["error"]["retryable"] is True
    assert body["error"]["retries"] == 2
