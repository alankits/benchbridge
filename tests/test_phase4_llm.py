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


def test_scope_only_prompt_excludes_other_devices_and_unrequested_setup_tools():
    tools = [{"function": {"name": name}} for name in api.EXPECTED_TOOLS]
    selected = {tool["function"]["name"] for tool in api._tools_for_chat_prompt(tools, "Auto Scale & characterise CH1")}
    assert "scope_autoscale" in selected
    assert "scope_measure" in selected
    assert "scope_screenshot" in selected
    assert not any(name.startswith(("psu_", "fgen_", "dmm_")) for name in selected)
    assert "scope_setup_slot" not in selected


def test_gen_out_alias_routes_to_scope_wavegen_and_is_authorized_as_configuration():
    tools = [{"function": {"name": name}} for name in api.EXPECTED_TOOLS]
    prompt = "Set Gen Out: 2 kHz, 2 Vpp sine"
    selected = {tool["function"]["name"] for tool in api._tools_for_chat_prompt(tools, prompt)}
    assert "scope_wgen" in selected
    assert not any(name.startswith(("fgen_", "psu_", "dmm_")) for name in selected)
    assert api._user_authorized_control("scope_wgen", {"enabled": False}, prompt)
    assert not api._user_requests_scope_wgen_enabled(prompt)
    assert api._user_requests_scope_wgen_enabled("Turn Gen Out ON")
    assert api._user_requests_scope_wgen_enabled("Enable Gen Out")


def test_gen_out_llm_configuration_applies_without_implicit_output_enable(monkeypatch, tmp_path):
    db_path = tmp_path / "gen-out-intent.db"
    monkeypatch.setattr(api, "DB_PATH", db_path)
    service = create_server(backend="sim", db_path=str(db_path))
    proposed = SimpleNamespace(
        id="gen-out-call",
        function=SimpleNamespace(name="scope_wgen", arguments=json.dumps({
            "enabled": True, "function": "SIN", "freq_hz": 2000, "vpp": 2.0, "offset_v": 0.0,
        })),
    )

    class ToolMessage:
        content = None
        tool_calls = [proposed]
        def model_dump(self, **_kwargs):
            return {"role": "assistant", "content": None, "tool_calls": []}

    class FinalMessage:
        content = "Configured Gen Out."
        tool_calls = None

    class Completions:
        count = 0
        async def create(self, **_kwargs):
            self.count += 1
            message = ToolMessage() if self.count == 1 else FinalMessage()
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    class SimSession:
        async def call_tool(self, name, args):
            return SimpleNamespace(structuredContent=getattr(service, name)(**args))

    old = (api.runtime.session, api.runtime.client, api.runtime.history,
           api.runtime.session_context, api.runtime.status_call_id, api.runtime.tools,
           api.runtime.executed_call_ids)
    api.runtime.session = SimSession()
    api.runtime.client = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
    api.runtime.history = [{"role": "system", "content": api.SYSTEM_PROMPT}]
    api.runtime.session_context = {"role": "system", "content": "sim status"}
    api.runtime.status_call_id = None
    api.runtime.tools = [{"function": {"name": "scope_wgen"}}]
    api.runtime.executed_call_ids = set()
    api.runtime.broker.state = service.bench_status()["state"]
    api.runtime.broker.connected = True

    async def run():
        try:
            result = await api.runtime.chat("Set Gen Out: 2 kHz, 2 Vpp sine")
            assert result["citation_check"]["passed"] is True
            assert len(result["tool_calls"]) == 1
            assert result["tool_calls"][0]["status"] == "ok"
            state = service.bench_status()["state"]["wgen"]
            assert state["freq_hz"] == 2000
            assert state["vpp"] == 2.0
            assert state["enabled"] is False
        finally:
            (api.runtime.session, api.runtime.client, api.runtime.history,
             api.runtime.session_context, api.runtime.status_call_id, api.runtime.tools,
             api.runtime.executed_call_ids) = old

    try:
        asyncio.run(run())
    finally:
        service.close()


def test_fgen_high_z_alias_is_accepted_by_api_schema():
    assert api.FgenConfigureRequest(load="HIGH").load == "HIGH"
    assert api.FgenConfigureRequest(load="High-Z").load == "High-Z"


def test_multi_instrument_prompt_keeps_full_tool_registry():
    tools = [{"function": {"name": name}} for name in api.EXPECTED_TOOLS]
    assert api._tools_for_chat_prompt(tools, "Set PSU output and measure scope CH1") == tools


def test_characterization_summary_reports_measured_values_and_no_signal_with_citations():
    summary = api._measurement_summary("Auto Scale & characterise CH1", [
        {"call_id": 42, "tool": "scope_measure", "result": {
            "data": {"channel": 1, "quantity": "vpp", "value": 0.6, "unit": "V"},
        }},
        {"call_id": 43, "tool": "scope_measure", "result": {
            "data": {"channel": 1, "quantity": "frequency", "value": None, "unit": "Hz"},
        }},
    ])
    assert "CH1 Vpp: 0.6 V [call_id: 42]" in summary
    assert "CH1 frequency: No signal [call_id: 43]" in summary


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
        content = "Earlier measurement [call_id: 9001] remains relevant. Set CH1 to 0.5 V/div, moved the horizontal position, and selected averaging."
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
           api.runtime.session_context, api.runtime.status_call_id, api.runtime.executed_call_ids)
    api.runtime.session = SimSession()
    api.runtime.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    api.runtime.history = [{"role": "system", "content": api.SYSTEM_PROMPT}, {"role": "system", "content": "sim status"}]
    api.runtime.session_context = {"role": "system", "content": "sim status"}
    api.runtime.status_call_id = None
    api.runtime.executed_call_ids = {9001}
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
                api.runtime.session_context, api.runtime.status_call_id, api.runtime.executed_call_ids = old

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


def test_read_only_prompt_cannot_execute_model_invented_control_tools(monkeypatch, tmp_path):
    db_path = tmp_path / "read-only-chat.db"
    monkeypatch.setattr(api, "DB_PATH", db_path)
    service = create_server(backend="sim", db_path=str(db_path))

    class SimSession:
        async def call_tool(self, name, args):
            return SimpleNamespace(structuredContent=getattr(service, name)(**args))

    proposed_calls = [
        ("bench_devices", {}),
        ("psu_output", {"device_id": "psu", "enabled": True}),
        ("fgen_configure", {"device_id": "fgen", "function": "SIN", "freq_hz": 1000, "vpp": 1.0}),
    ]
    calls = [SimpleNamespace(
        id=f"unsafe-call-{index}",
        function=SimpleNamespace(name=name, arguments=json.dumps(args)),
    ) for index, (name, args) in enumerate(proposed_calls)]

    class ToolMessage:
        content = None
        tool_calls = calls
        def model_dump(self, **_kwargs): return {"role": "assistant", "content": None, "tool_calls": []}

    class FinalMessage:
        content = "<tool_call>{\"name\":\"dmm_state\"}</tool_call>"
        tool_calls = None

    class Completions:
        count = 0
        async def create(self, **_kwargs):
            self.count += 1
            message = ToolMessage() if self.count == 1 else FinalMessage()
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    old = (api.runtime.session, api.runtime.client, api.runtime.history,
           api.runtime.session_context, api.runtime.status_call_id,
           api.runtime.status, api.runtime.executed_call_ids)
    api.runtime.session = SimSession()
    api.runtime.client = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
    api.runtime.history = [{"role": "system", "content": api.SYSTEM_PROMPT}]
    api.runtime.session_context = {"role": "system", "content": "sim status"}
    api.runtime.status = service.bench_status()
    api.runtime.status_call_id = None
    api.runtime.executed_call_ids = set()

    async def run():
        try:
            result = await api.runtime.chat("Hello. Which instruments are connected? Do not change any settings.")
            assert "<tool_call>" not in result["reply"]
            assert all(call["status"] == "refused" for call in result["tool_calls"] if call["tool"] != "bench_devices")
            assert service.device_drivers["psu"].output_enabled is False
            assert service.device_drivers["fgen"].output_enabled is False
            assert service.device_drivers["fgen"].channels[1]["freq_hz"] == 1000.0
            assert result["citation_check"]["passed"] is True
            with sqlite3.connect(db_path) as connection:
                rows = connection.execute(
                    "SELECT tool, device_id, source, status FROM calls WHERE source='llm' ORDER BY id"
                ).fetchall()
            assert rows and all(
                source == "llm" and status == ("ok" if tool == "bench_devices" else "refused")
                for tool, _device, source, status in rows
            )
        finally:
            api.runtime.session, api.runtime.client, api.runtime.history, \
                api.runtime.session_context, api.runtime.status_call_id, \
                api.runtime.status, api.runtime.executed_call_ids = old

    try:
        asyncio.run(run())
    finally:
        service.close()


def test_simple_chat_without_tool_calls_does_not_fail_citation_check():
    class FinalMessage:
        content = "BenchBridge can answer questions without changing instrument settings."
        tool_calls = None

    class Completions:
        async def create(self, **_kwargs):
            return SimpleNamespace(choices=[SimpleNamespace(message=FinalMessage())])

    old = (api.runtime.session, api.runtime.client, api.runtime.history,
           api.runtime.session_context, api.runtime.status_call_id, api.runtime.executed_call_ids)
    api.runtime.session = object()
    api.runtime.client = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
    api.runtime.history = [{"role": "system", "content": api.SYSTEM_PROMPT}]
    api.runtime.session_context = {"role": "system", "content": "sim status"}
    api.runtime.status_call_id = None
    api.runtime.executed_call_ids = set()
    try:
        result = asyncio.run(api.runtime.chat("Hello, what can you help with?"))
        assert result["reply"] == FinalMessage.content
        assert result["tool_calls"] == []
        assert result["citation_check"] == {
            "passed": True,
            "details": "No instrument tool calls were made; citations were not required.",
        }
    finally:
        api.runtime.session, api.runtime.client, api.runtime.history, \
            api.runtime.session_context, api.runtime.status_call_id, api.runtime.executed_call_ids = old


def test_single_llm_turn_updates_all_four_devices(monkeypatch, tmp_path):
    db_path = tmp_path / "four-device-llm.db"
    monkeypatch.setattr(api, "DB_PATH", db_path)
    service = create_server(backend="sim", db_path=str(db_path))

    class SimSession:
        async def call_tool(self, name, args):
            return SimpleNamespace(structuredContent=getattr(service, name)(**args))

    tool_specs = [
        ("bench_devices", {}),
        ("scope_set_channel", {"channel": 1, "scale_v": 0.5}),
        ("scope_set_timebase", {"scale_s": 0.001}),
        ("scope_set_trigger", {"channel": 1, "level_v": 0.5, "slope": "POS"}),
        ("scope_measure", {"channel": 1, "quantity": "frequency"}),
        # A model may emit redundant acquire calls while trying to collect data.
        ("scope_acquire", {"mode": "RUN"}),
        ("scope_acquire", {"mode": "RUN"}),
        ("psu_configure", {"voltage_v": 4.0, "current_limit_a": 0.25}),
        ("psu_output", {"enabled": False}),
        ("fgen_configure", {"function": "SIN", "freq_hz": 2000, "vpp": 1.5}),
        ("fgen_output", {"enabled": True, "channel": 1}),
        ("dmm_configure", {"function": "DCV", "range_value": 10.0, "nplc": 1.0}),
        ("dmm_read", {}),
    ]
    calls = [SimpleNamespace(id=f"multi-{i}", function=SimpleNamespace(name=name, arguments=json.dumps(args)))
             for i, (name, args) in enumerate(tool_specs)]

    class ToolMessage:
        content = None
        tool_calls = calls
        def model_dump(self, **_kwargs):
            return {"role": "assistant", "content": None, "tool_calls": []}

    class FinalMessage:
        content = "Updated the scope, PSU, function generator, and DMM as requested."
        tool_calls = None

    class Completions:
        count = 0
        async def create(self, **_kwargs):
            self.count += 1
            message = ToolMessage() if self.count == 1 else FinalMessage()
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    class Listener:
        def __init__(self): self.messages = []
        async def send_json(self, message): self.messages.append(message)

    listener = Listener()
    old = (api.runtime.session, api.runtime.client, api.runtime.history,
           api.runtime.session_context, api.runtime.status_call_id)
    api.runtime.session = SimSession()
    completions = Completions()
    api.runtime.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    api.runtime.history = [{"role": "system", "content": api.SYSTEM_PROMPT}, {"role": "system", "content": "sim status"}]
    api.runtime.session_context = {"role": "system", "content": "sim status"}
    api.runtime.status_call_id = None
    api.runtime.broker.state = service.bench_status()["state"]
    api.runtime.websocket_clients.add(listener)

    async def run():
        try:
            result = await api.runtime.chat("Set scope CH1 to 0.5 V/div, timebase 1 ms/div, trigger at 0.5 V, run the scope acquisition, and measure frequency. Set PSU to 4 V and 250 mA with its output off. Set the function generator to a 2 kHz, 1.5 Vpp sine and enable channel 1. Configure the DMM for DC voltage on the 10 V range and read it.")
            await asyncio.sleep(0.02)
            assert result["citation_check"]["passed"] is True
            assert len(result["tool_calls"]) == len(tool_specs)
            assert all(call["status"] != "error" for call in result["tool_calls"])
            assert all(call["status"] == "ok" for call in result["tool_calls"]
                       if call["tool"] in {"scope_measure", "scope_set_trigger", "psu_configure", "fgen_configure", "dmm_configure"})
            acquire_calls = [call for call in result["tool_calls"] if call["tool"] == "scope_acquire"]
            assert [call["status"] for call in acquire_calls] == ["ok", "refused"]
            assert all(f"[call_id: {call['call_id']}]" in result["reply"]
                       for call in result["tool_calls"] if call["call_id"] is not None)
            devices = {device["device_id"]: device for device in api.runtime.broker.snapshot_devices()}
            assert api.runtime.broker.state["timebase_s"] == 0.001
            assert api.runtime.broker.state["channels"][1]["scale_v"] == 0.5
            assert api.runtime.broker.state["trigger"]["level_v"] == 0.5
            assert devices["psu"]["state"]["voltage_v"] == 4.0
            assert devices["psu"]["state"]["current_limit_a"] == 0.25
            assert devices["psu"]["state"]["output_enabled"] is False
            assert devices["fgen"]["state"]["freq_hz"] == 2000
            assert devices["fgen"]["state"]["vpp"] == 1.5
            assert devices["fgen"]["state"]["output_enabled"] is True
            assert devices["dmm"]["state"]["range"] == 10.0
            assert devices["dmm"]["state"]["value"] == 1.2345
            patches = {message["device_id"] for message in listener.messages if message.get("type") == "state_patch"}
            assert {"scope", "psu", "fgen", "dmm"} <= patches
        finally:
            api.runtime.websocket_clients.discard(listener)
            api.runtime.session, api.runtime.client, api.runtime.history, \
                api.runtime.session_context, api.runtime.status_call_id = old

    try:
        asyncio.run(run())
        with sqlite3.connect(db_path) as connection:
            tool_placeholders = ", ".join("?" for _ in tool_specs)
            rows = connection.execute(
                f"SELECT device_id, source FROM calls WHERE run_id = ? AND tool IN ({tool_placeholders})",
                (service.run_id, *(name for name, _args in tool_specs)),
            ).fetchall()
        assert len(rows) == len(tool_specs) - 1  # Repeated scope_acquire is rejected before broker execution.
        assert all(source == "llm" for _device_id, source in rows)
        assert {device_id for device_id, _source in rows} >= {"system", "scope", "psu", "fgen", "dmm"}
        with sqlite3.connect(db_path) as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM calls WHERE run_id = ? AND tool = 'scope_acquire'", (service.run_id,),
            ).fetchone()[0] == 1
    finally:
        service.close()


def test_llm_multi_device_prompt_returns_limit_and_source_interlock_refusals(monkeypatch, tmp_path):
    db_path = tmp_path / "llm-interlocks.db"
    monkeypatch.setattr(api, "DB_PATH", db_path)
    service = create_server(backend="sim", db_path=str(db_path))
    # Reproduce the live bench state in the report: the PSU output was already ON.
    assert service.psu_output("psu", True)["status"] == "ok"

    class SimSession:
        async def call_tool(self, name, args):
            return SimpleNamespace(structuredContent=getattr(service, name)(**args))

    tool_specs = [
        ("psu_configure", {"device_id": "psu", "voltage_v": 13.0, "current_limit_a": 0.25}),
        ("fgen_configure", {"device_id": "fgen", "function": "SIN", "freq_hz": 1000, "vpp": 1.0}),
        ("fgen_output", {"device_id": "fgen", "enabled": True, "channel": 1}),
        ("fgen_output", {"device_id": "fgen", "enabled": True, "channel": 2}),
        ("fgen_output", {"device_id": "fgen", "enabled": True, "channel": 1}),
        ("dmm_configure", {"device_id": "dmm", "function": "RES"}),
        ("scope_set_channel", {"channel": 1, "scale_v": 1.0}),
        ("scope_set_timebase", {"scale_s": 0.0005}),
    ]
    calls = [SimpleNamespace(id=f"interlock-{i}", function=SimpleNamespace(name=name, arguments=json.dumps(args)))
             for i, (name, args) in enumerate(tool_specs)]

    class ToolMessage:
        content = None
        tool_calls = calls
        def model_dump(self, **_kwargs): return {"role": "assistant", "content": None, "tool_calls": []}

    class FinalMessage:
        content = "The PSU 13 V setting and generator output were refused; PSU output is off, DMM is in resistance, and scope settings were applied."
        tool_calls = None

    class Completions:
        count = 0
        async def create(self, **kwargs):
            self.count += 1
            if self.count == 2:
                assert kwargs["tools"] is None
            message = ToolMessage() if self.count == 1 else FinalMessage()
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    old = (api.runtime.session, api.runtime.client, api.runtime.history,
           api.runtime.session_context, api.runtime.status_call_id)
    api.runtime.session = SimSession()
    completions = Completions()
    api.runtime.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    api.runtime.history = [{"role": "system", "content": api.SYSTEM_PROMPT}, {"role": "system", "content": "sim status"}]
    api.runtime.session_context = {"role": "system", "content": "sim status"}
    api.runtime.status_call_id = None

    async def run():
        try:
            result = await api.runtime.chat("Try setting the PSU to 13 V and 0.25 A, configure the function generator for a 1 kHz, 1.0 Vpp sine wave with output ON, switch the DMM to resistance mode, and set scope CH1 to 1 V/div and timebase to 500 us/div. Report what succeeded, what was refused and why, and include all [call_id: ...] citations.")
            assert result["citation_check"]["passed"] is True
            assert [call["tool"] for call in result["tool_calls"]] == [
                "psu_output", "fgen_output", "fgen_output", "scope_wgen",
                "psu_configure", "fgen_configure", "dmm_configure",
                "scope_set_channel", "scope_set_timebase", "fgen_output",
            ]
            assert [call["status"] for call in result["tool_calls"]] == [
                "ok", "ok", "ok", "ok", "refused", "ok", "ok", "ok", "ok", "refused",
            ]
            assert len(result["tool_calls"]) == 10
            assert sum(call["tool"] == "fgen_output" for call in result["tool_calls"]) == 3
            assert "Run stopped safely" not in result["reply"]
            assert result["reply"].startswith("The PSU 13 V setting")
            assert completions.count == 2
            assert all(call["call_id"] is not None and f"[call_id: {call['call_id']}]" in result["reply"]
                       for call in result["tool_calls"])
            devices = {device["device_id"]: device for device in api.runtime.broker.snapshot_devices()}
            assert devices["psu"]["state"]["output_enabled"] is False
            assert devices["fgen"]["state"]["output_enabled"] is False
            assert devices["dmm"]["state"]["function"] == "RES"
            assert api.runtime.broker.state["channels"][1]["scale_v"] == 1.0
            assert api.runtime.broker.state["timebase_s"] == 0.0005
            assert "0.0 to 12.0 V" in result["tool_calls"][4]["result"]["reason"]
            assert "DMM is configured for resistance" in result["tool_calls"][9]["result"]["reason"]
            assert "allow_simultaneous_sources" in api.SYSTEM_PROMPT
            assert "DMM RES and any" in api.SYSTEM_PROMPT
        finally:
            api.runtime.session, api.runtime.client, api.runtime.history, \
                api.runtime.session_context, api.runtime.status_call_id = old

    try:
        asyncio.run(run())
        with sqlite3.connect(db_path) as connection:
            rows = connection.execute(
                "SELECT device_id, source, status FROM calls WHERE run_id = ? AND source = 'llm'",
                (service.run_id,),
            ).fetchall()
        assert len(rows) == 10  # Repeated refused calls are suppressed without hardware dispatch.
        assert all(source == "llm" for _device_id, source, _status in rows)
        assert [status for _device_id, _source, status in rows] == [
            "ok", "ok", "ok", "ok", "refused", "ok", "ok", "ok", "ok", "refused",
        ]
    finally:
        service.close()


def test_dmm_resistance_intent_preflights_source_enable_across_tool_rounds(monkeypatch, tmp_path):
    db_path = tmp_path / "llm-resistance-preflight.db"
    monkeypatch.setattr(api, "DB_PATH", db_path)
    service = create_server(backend="sim", db_path=str(db_path))
    prompt = "Configure the function generator for a 1 kHz sine with output ON and switch the DMM to resistance mode."
    assert api._user_requests_dmm_resistance(prompt)
    assert api._user_requests_fgen_output_on(prompt)
    assert not api._user_requests_dmm_resistance("Do not switch the DMM to resistance mode.")

    first_calls = [SimpleNamespace(id="preflight-config", function=SimpleNamespace(
        name="fgen_configure", arguments=json.dumps({"device_id": "fgen", "function": "SIN", "freq_hz": 1000, "vpp": 1.0}),
    ))] + [SimpleNamespace(id=f"preflight-output-{index}", function=SimpleNamespace(
        name="fgen_output", arguments=json.dumps({"device_id": "fgen", "enabled": False, "channel": 1}),
    )) for index in range(25)]

    class SimSession:
        async def call_tool(self, name, args):
            return SimpleNamespace(structuredContent=getattr(service, name)(**args))

    class FirstToolMessage:
        content = None
        tool_calls = first_calls
        def model_dump(self, **_kwargs): return {"role": "assistant", "content": None, "tool_calls": []}

    class FinalMessage:
        content = "The DMM is in resistance mode; generator output was refused because it conflicts with resistance measurements."
        tool_calls = None

    class Completions:
        count = 0
        async def create(self, **kwargs):
            self.count += 1
            if self.count == 2:
                assert kwargs["tools"] is None
            message = FirstToolMessage() if self.count == 1 else FinalMessage()
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    old = (api.runtime.session, api.runtime.client, api.runtime.history,
           api.runtime.session_context, api.runtime.status_call_id)
    api.runtime.session = SimSession()
    completions = Completions()
    api.runtime.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    api.runtime.history = [{"role": "system", "content": api.SYSTEM_PROMPT}, {"role": "system", "content": "sim status"}]
    api.runtime.session_context = {"role": "system", "content": "sim status"}
    api.runtime.status_call_id = None

    async def run():
        try:
            result = await api.runtime.chat(prompt)
            assert result["citation_check"]["passed"] is True
            assert [call["tool"] for call in result["tool_calls"]] == [
                "psu_output", "fgen_output", "fgen_output", "scope_wgen",
                "fgen_configure", "dmm_configure", "fgen_output",
            ]
            assert [call["status"] for call in result["tool_calls"]] == [
                "ok", "ok", "ok", "ok", "ok", "ok", "refused",
            ]
            assert completions.count == 2
            assert all(f"[call_id: {call['call_id']}]" in result["reply"] for call in result["tool_calls"])
            devices = {device["device_id"]: device for device in api.runtime.broker.snapshot_devices()}
            assert devices["dmm"]["state"]["function"] == "RES"
            assert devices["fgen"]["state"]["output_enabled"] is False
        finally:
            api.runtime.session, api.runtime.client, api.runtime.history, \
                api.runtime.session_context, api.runtime.status_call_id = old

    try:
        asyncio.run(run())
        with sqlite3.connect(db_path) as connection:
            rows = connection.execute(
                "SELECT device_id, source, status FROM calls WHERE run_id = ? AND source = 'llm'",
                (service.run_id,),
            ).fetchall()
        assert len(rows) == 7
        assert {device_id for device_id, _source, _status in rows} == {"psu", "fgen", "scope", "dmm"}
    finally:
        service.close()


def test_timebase_units_are_normalized_and_repeated_writes_finish_turn(monkeypatch, tmp_path):
    db_path = tmp_path / "timebase-units.db"
    monkeypatch.setattr(api, "DB_PATH", db_path)
    service = create_server(backend="sim", db_path=str(db_path))
    prompt = "Set scope CH1 to 1 V/div and timebase to 500 us/div."
    assert api._requested_scope_timebase_s(prompt) == 0.0005
    assert api._requested_scope_channel_scales_v(prompt) == {1: 1.0}
    calls = [SimpleNamespace(id="channel-1", function=SimpleNamespace(
        name="scope_set_channel", arguments=json.dumps({"channel": 1, "scale_v": 0.0005}),
    ))] + [SimpleNamespace(id=f"timebase-{index}", function=SimpleNamespace(
        name="scope_set_horizontal_position", arguments=json.dumps({"position_s": 0}),
    )) for index in range(5)] + [
        SimpleNamespace(id="unrequested-default", function=SimpleNamespace(
            name="scope_default_setup", arguments="{}",
        )),
        SimpleNamespace(id="unrequested-slot", function=SimpleNamespace(
            name="scope_setup_slot", arguments=json.dumps({"action": "recall", "slot": 0}),
        )),
    ]

    class ToolMessage:
        content = None
        tool_calls = calls
        def model_dump(self, **_kwargs):
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": call.id, "type": "function",
                "function": {"name": call.function.name, "arguments": call.function.arguments},
            } for call in calls]}

    class FinalMessage:
        content = "The scope timebase is set to 500 µs/div (0.0005 s/div)."
        tool_calls = None

    class SimSession:
        async def call_tool(self, name, args):
            return SimpleNamespace(structuredContent=getattr(service, name)(**args))

    class Completions:
        count = 0
        async def create(self, **kwargs):
            self.count += 1
            if self.count == 2:
                assert kwargs["tools"] is None
            message = ToolMessage() if self.count == 1 else FinalMessage()
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    old = (api.runtime.session, api.runtime.client, api.runtime.history,
           api.runtime.session_context, api.runtime.status_call_id)
    api.runtime.session = SimSession()
    completions = Completions()
    api.runtime.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    api.runtime.history = [{"role": "system", "content": api.SYSTEM_PROMPT}, {"role": "system", "content": "sim status"}]
    api.runtime.session_context = {"role": "system", "content": "sim status"}
    api.runtime.status_call_id = None
    api.runtime.broker.state = service.bench_status()["state"]

    async def run():
        try:
            result = await api.runtime.chat(prompt)
            assert result["citation_check"]["passed"] is True
            assert "Run stopped safely" not in result["reply"]
            assert [call["tool"] for call in result["tool_calls"]] == [
                "scope_set_channel", "scope_set_timebase", "scope_default_setup", "scope_setup_slot",
            ]
            assert [call["args"] for call in result["tool_calls"][:2]] == [
                {"channel": 1, "scale_v": 1.0}, {"scale_s": 0.0005},
            ]
            assert [call["status"] for call in result["tool_calls"]] == ["ok", "ok", "refused", "refused"]
            assert all(f"[call_id: {call['call_id']}]" in result["reply"] for call in result["tool_calls"][:2])
            assert all("was not executed" in call["result"]["reason"] for call in result["tool_calls"][2:])
            assert api.runtime.broker.state["channels"][1]["scale_v"] == 1.0
            assert api.runtime.broker.state["timebase_s"] == 0.0005
            assert completions.count == 2
        finally:
            api.runtime.session, api.runtime.client, api.runtime.history, \
                api.runtime.session_context, api.runtime.status_call_id = old

    try:
        asyncio.run(run())
        with sqlite3.connect(db_path) as connection:
            rows = connection.execute(
                "SELECT device_id, source, tool, arguments_json, status FROM calls WHERE run_id = ? AND tool IN ('scope_set_channel', 'scope_set_timebase') ORDER BY id",
                (service.run_id,),
            ).fetchall()
        assert len(rows) == 2
        assert all(row[0] == "scope" and row[1] == "llm" and row[4] == "ok" for row in rows)
        assert rows[0][2] == "scope_set_channel" and json.loads(rows[0][3])["scale_v"] == 1.0
        assert rows[1][2] == "scope_set_timebase" and json.loads(rows[1][3]) == {"scale_s": 0.0005}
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


def test_chat_times_out_cleanly_when_model_never_finishes(monkeypatch):
    class Completions:
        async def create(self, **_kwargs):
            await asyncio.sleep(1)

    class Session:
        pass

    old = (api.runtime.session, api.runtime.client, api.runtime.history,
           api.runtime.session_context)
    api.runtime.session = Session()
    api.runtime.client = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
    api.runtime.history = [
        {"role": "system", "content": api.SYSTEM_PROMPT},
        {"role": "system", "content": "sim status"},
    ]
    api.runtime.session_context = {"role": "system", "content": "sim status"}
    monkeypatch.setattr(api, "LLM_REQUEST_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(api, "LLM_CHAT_TIMEOUT_SECONDS", 0.01)

    async def run():
        try:
            result = await api.runtime.chat("Auto Scale and characterize CH1")
            assert "did not finish generating" in result["reply"]
            assert result["tool_calls"] == []
            assert result["citation_check"]["passed"] is True
        finally:
            (api.runtime.session, api.runtime.client, api.runtime.history,
             api.runtime.session_context) = old

    asyncio.run(run())
