import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.run_agent import mcp_tool_to_openai
from drivers.scope import ScopeDriver
from server.mcp_server import create_server
import web.api as api


def _schema_keywords(value):
    if isinstance(value, dict):
        yield from value.keys()
        for nested in value.values():
            yield from _schema_keywords(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _schema_keywords(nested)


def test_openai_tool_schemas_are_sanitized_and_reject_mixed_scope_arguments():
    service = create_server(backend="sim", db_path=":memory:")
    try:
        tools = {tool.name: tool for tool in service.mcp._tool_manager.list_tools()}
        for name in ("scope_measure", "scope_set_trigger", "scope_set_channel"):
            schema = mcp_tool_to_openai(tools[name])["function"]["parameters"]
            keys = set(_schema_keywords(schema))
            assert not keys.intersection({"anyOf", "oneOf", "allOf", "$defs", "definitions", "$ref"})
            assert schema["additionalProperties"] is False

        measure_error = api.validate_tool_argument_shape("scope_measure", {
            "source": 1, "channel": 1, "coupling": "DC", "vpp": 0.5,
            "timebase": 1, "trigger_mode": "AUTO",
        })
        trigger_error = api.validate_tool_argument_shape("scope_set_trigger", {
            "channel": 1, "level_v": 0.5, "anyOf": [{"type": "boolean"}, {"type": "null"}],
            "scale_v": 0.5, "invert": False, "offset_v": 0, "probe": 10,
        })
        assert measure_error and "quantity" in measure_error and "unexpected" in measure_error
        assert trigger_error and "anyOf" in trigger_error and "unexpected" in trigger_error
    finally:
        service.close()


def test_scope_driver_formats_readback_and_scpi_errors_actionably():
    driver = object.__new__(ScopeDriver)

    class Instrument:
        def __init__(self): self.writes = []
        def write(self, command): self.writes.append(command)
        def query(self, command):
            if command == ":SYST:ERR?": return '+0,"No error"'
            return {
                ":TRIG:EDGE:SOUR?": "CHAN1", ":TRIG:MODE?": "EDGE",
                ":TRIG:EDGE:SLOP?": "POS", ":TRIG:EDGE:LEV? CHAN1": "0.5",
                ":TRIG:SWE?": "AUTO",
            }[command]

    driver.inst = Instrument()
    trigger = driver.set_trigger(1, 0.5, "POS", "AUTO")
    assert trigger == {"mode": "EDGE", "channel": 1, "slope": "POS", "level_v": 0.5, "sweep": "AUTO"}

    error_replies = iter(['-222,"Data out of range"', '+0,"No error"'])
    driver.inst.query = lambda command: next(error_replies) if command == ":SYST:ERR?" else "CHAN1"
    with pytest.raises(RuntimeError, match="Scope SCPI error queue.*Data out of range"):
        driver._assert_no_errors()


def test_scope_tool_arguments_fail_cleanly_before_mcp_and_preserve_actionable_result(monkeypatch):
    calls = []

    class Session:
        async def call_tool(self, name, arguments):
            calls.append((name, arguments))
            return SimpleNamespace(structuredContent={"status": "ok", "call_id": 8, "data": {}})

    old_session = api.runtime.session
    api.runtime.session = Session()

    async def run():
        try:
            malformed_measure = await api.runtime.scope_tool("scope_measure", {
                "source": 1, "channel": 1, "coupling": "DC", "vpp": 0.5,
                "timebase": 1, "trigger_mode": "AUTO",
            }, "llm")
            malformed_trigger = await api.runtime.scope_tool("scope_set_trigger", {
                "channel": 1, "level_v": 0.5, "anyOf": [{"type": "boolean"}, {"type": "null"}],
                "scale_v": 0.5, "invert": False, "offset_v": 0, "probe": 10,
            }, "llm")
            assert malformed_measure["status"] == malformed_trigger["status"] == "error"
            assert "quantity" in malformed_measure["reason"]
            assert "anyOf" in malformed_trigger["reason"]
            assert calls == []
        finally:
            api.runtime.session = old_session

    asyncio.run(run())


def test_mcp_plain_text_errors_become_structured_instead_of_generic_502():
    payload = api._tool_result_payload(SimpleNamespace(
        structuredContent=None,
        content=[SimpleNamespace(text="Error executing scope_set_trigger: VISA timeout while reading trigger source")],
        isError=True,
    ))
    assert payload == {
        "status": "error",
        "reason": "Error executing scope_set_trigger: VISA timeout while reading trigger source",
    }


def test_four_device_chat_stops_after_scope_error_without_psu_recovery(monkeypatch):
    calls = []

    class Session:
        async def call_tool(self, name, arguments):
            calls.append(name)
            return SimpleNamespace(structuredContent={
                "status": "error", "call_id": 77, "device_id": "scope",
                "reason": "Scope SCPI error queue: -221,Settings conflict",
            })

    requested = [
        ("scope_measure", {"channel": 1, "quantity": "vpp"}),
        ("psu_clear_error", {"device_id": "psu"}),
        ("psu_state", {"device_id": "psu"}),
    ]
    tool_calls = [SimpleNamespace(
        id=f"scope-error-{index}",
        function=SimpleNamespace(name=name, arguments=json.dumps(arguments)),
    ) for index, (name, arguments) in enumerate(requested)]

    class ToolMessage:
        def __init__(self):
            self.content = None
            self.tool_calls = tool_calls
        def model_dump(self, **_kwargs): return {"role": "assistant", "content": None, "tool_calls": []}

    class Completions:
        count = 0
        async def create(self, **_kwargs):
            self.count += 1
            return SimpleNamespace(choices=[SimpleNamespace(message=ToolMessage())])

    old = (api.runtime.session, api.runtime.client, api.runtime.history,
           api.runtime.session_context, api.runtime.status_call_id)
    api.runtime.session = Session()
    completions = Completions()
    api.runtime.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    api.runtime.history = [{"role": "system", "content": api.SYSTEM_PROMPT}, {"role": "system", "content": "sim status"}]
    api.runtime.session_context = {"role": "system", "content": "sim status"}
    api.runtime.status_call_id = None

    async def run():
        try:
            result = await api.runtime.chat("Measure scope Vpp, then check whether any recovery is required.")
            assert result["tool_calls"][0]["status"] == "error"
            assert "Scope SCPI error queue" in result["reply"]
            assert result["citation_check"]["passed"] is True
            assert calls == ["scope_measure"]
            assert completions.count == 1
        finally:
            (api.runtime.session, api.runtime.client, api.runtime.history,
             api.runtime.session_context, api.runtime.status_call_id) = old

    asyncio.run(run())
