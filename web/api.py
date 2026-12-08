"""FastAPI bridge between the BenchBridge MCP tools and the web console."""

from __future__ import annotations

from contextlib import AsyncExitStack, asynccontextmanager
import asyncio
from contextvars import ContextVar
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import sys
from types import SimpleNamespace
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from openai import AsyncOpenAI, RateLimitError
from pydantic import BaseModel, Field
from drivers.broker import InstrumentBroker, normalize_device_id
from drivers.factory import create_device_driver, device_resource, load_inventory
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from agent.config import load_project_env

load_project_env()

from agent.run_agent import (
    EXPECTED_TOOLS,
    MAX_TOOL_CALLS,
    SYSTEM_PROMPT,
    compact_tool_payload,
    create_chat_completion_with_retry,
    llm_request_options,
    _safe_read_batch,
    normalize_report_citations,
    _tool_call_id,
    _tool_result_payload,
    mcp_tool_to_openai,
    validate_tool_argument_shape,
    verify_report_citations,
)

ROOT = Path(__file__).resolve().parents[1]
SCREENSHOT_DIR = ROOT / "data" / "screenshots"
DB_PATH = Path(os.environ.get("BENCH_DB_PATH", str(ROOT / "data" / "bench.db"))).resolve()
BACKEND = os.environ.get("BENCH_BACKEND", "sim")
MODEL = os.environ.get("LLM_MODEL", "qwen3:8b")
BASE_URL = os.environ.get("LLM_BASE_URL", "http://localhost:11434/v1")
API_KEY = os.environ.get("LLM_API_KEY", "ollama")


def _user_requests_dmm_resistance(message: str) -> bool:
    """Recognize explicit DMM resistance requests for turn-level source planning."""
    text = message.lower()
    if re.search(r"\b(?:don't|do not|never|avoid)\b.{0,70}\b(?:dmm|multimeter)\b.{0,45}\b(?:resistance|ohms?|Ω)\b", text):
        return False
    patterns = (
        r"\b(?:set|switch|configure|put|change)\b.{0,45}\b(?:dmm|multimeter)\b.{0,45}\b(?:to|into|in)\s+(?:resistance|res\b|ohms?|Ω)",
        r"\b(?:dmm|multimeter)\b.{0,45}\b(?:resistance|res\b|ohms?|Ω)\s+mode\b",
    )
    return any(re.search(pattern, text) for pattern in patterns)


def _user_requests_fgen_output_on(message: str) -> bool:
    """Recognize an explicit function-generator output enable request."""
    text = message.lower()
    if re.search(r"\b(?:don't|do not|never|avoid)\b.{0,70}\b(?:function\s+generator|fgen)\b.{0,50}\b(?:output\s*)?(?:on|enable|enabled)\b", text):
        return False
    return bool(re.search(
        r"\b(?:function\s+generator|fgen|waveform\s+generator)\b.{0,120}\b(?:output\s*)?(?:on|enabled)\b"
        r"|\b(?:turn|switch)\s+on\b.{0,80}\b(?:function\s+generator|fgen|waveform\s+generator)\b",
        text,
    ))


def _requested_scope_timebase_s(message: str) -> float | None:
    """Convert an explicit timebase in a user prompt into seconds per division."""
    pattern = re.compile(
        r"\b(?:time\s*base|timebase|horizontal\s+scale|time\s+per\s+division)\b"
        r".{0,50}?(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>ns|us|µs|μs|ms|s)\b",
        re.IGNORECASE,
    )
    matches = list(pattern.finditer(message))
    if not matches:
        return None
    match = matches[-1]
    multiplier = {
        "ns": 1e-9, "us": 1e-6, "µs": 1e-6, "μs": 1e-6,
        "ms": 1e-3, "s": 1.0,
    }[match.group("unit").lower()]
    return float(match.group("value")) * multiplier


def _requested_scope_channel_scales_v(message: str) -> dict[int, float]:
    """Read explicit CHn V/div requests so scope controls cannot be cross-wired."""
    pattern = re.compile(
        r"\bCH\s*(?P<channel>[1-4])\b.{0,45}?"
        r"(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>mV|uV|µV|μV|V)\s*/\s*div(?:ision)?\b",
        re.IGNORECASE,
    )
    multipliers = {"v": 1.0, "mv": 1e-3, "uv": 1e-6, "µv": 1e-6, "μv": 1e-6}
    return {
        int(match.group("channel")): float(match.group("value")) * multipliers[match.group("unit").lower()]
        for match in pattern.finditer(message)
    }

if BACKEND not in {"sim", "hardware"}:
    raise ValueError("BENCH_BACKEND must be 'sim' or 'hardware'")


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=20_000)


class ChannelRequest(BaseModel):
    channel: int | None = None
    scale_v: float | None = None
    offset_v: float | None = None
    coupling: str | None = None
    probe: float | None = None
    enabled: bool | None = None
    bw_limit: bool | None = None
    invert: bool | None = None


class TimebaseRequest(BaseModel):
    scale_s: float


class TriggerRequest(BaseModel):
    source: int
    level_v: float
    slope: str = "POS"
    sweep: str | None = None


class TriggerSweepRequest(BaseModel):
    mode: str


class WgenRequest(BaseModel):
    enabled: bool
    function: str = "SIN"
    freq_hz: float = 1000.0
    vpp: float = 1.0
    offset_v: float = 0.0


class AcquireRequest(BaseModel):
    mode: str


class HorizontalPositionRequest(BaseModel):
    position_s: float


class MathRequest(BaseModel):
    operation: str
    enabled: bool = True
    source1: int = 1
    source2: int = 2


class FftRequest(BaseModel):
    enabled: bool
    source: int = 1


class CursorRequest(BaseModel):
    enabled: bool
    x1_s: float | None = None
    x2_s: float | None = None
    y1_v: float | None = None
    y2_v: float | None = None


class SetupSlotRequest(BaseModel):
    action: str
    slot: int


class NoteRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class PsuConfigureRequest(BaseModel):
    voltage_v: float
    current_limit_a: float
    ovp_enabled: bool = True
    ovp_level_v: float = 12.0
    ocp_enabled: bool = True


class PsuOutputRequest(BaseModel):
    enabled: bool


class PsuProtectionRequest(BaseModel):
    ovp_enabled: bool
    ovp_level_v: float
    ocp_enabled: bool


class DmmConfigureRequest(BaseModel):
    function: Literal["DCV", "RES"]
    range_value: str | float = "AUTO"
    nplc: float = 1.0
    auto_zero: bool = True
    null_enabled: bool = False
    null_offset: float = 0.0
    trigger_mode: Literal["AUTO", "SINGLE", "HOLD"] = "AUTO"


class FgenConfigureRequest(BaseModel):
    function: Literal["SIN", "SQU", "RAMP", "PULS", "NOIS", "DC"] = "SIN"
    freq_hz: float = 1000.0
    vpp: float = 1.0
    offset_v: float = 0.0
    load: Literal["INF", "50"] = "INF"
    channel: int = Field(default=1, ge=1, le=2)
    phase_deg: float = 0.0
    duty_cycle: float = 50.0


class FgenOutputRequest(BaseModel):
    enabled: bool
    channel: int = Field(default=1, ge=1, le=2)


_request_source: ContextVar[str] = ContextVar("benchbridge_request_source", default="api")


class Runtime:
    def __init__(self) -> None:
        self.session: ClientSession | None = None
        self.client: AsyncOpenAI | None = None
        self.tools: list[dict[str, Any]] = []
        self.status: dict[str, Any] = {}
        self.start_error: str | None = None
        self.status_call_id: int | None = None
        self.session_context: dict[str, Any] = {}
        self.history: list[dict[str, Any]] = []
        self.executed_call_ids: set[int] = set()
        self.stack: AsyncExitStack | None = None
        self.chat_lock = asyncio.Lock()
        self.inventory = load_inventory()
        primary_id = self.inventory["primary_device_id"]
        primary = next(item for item in self.inventory["devices"] if item["device_id"] == primary_id)
        self.broker = InstrumentBroker(
            device_resource(primary),
            devices=self.inventory["devices"],
            primary_device_id=primary_id,
            backend=BACKEND,
        )
        self.websocket_clients: set[WebSocket] = set()

    async def scope_tool(
        self, name: str, arguments: dict[str, Any], source: str = "llm"
    ) -> dict[str, Any]:
        if source == "api":
            source = _request_source.get()
        arguments = dict(arguments)
        expected_device_id = next((kind for kind in ("psu", "fgen", "dmm")
                                   if name.startswith(kind + "_")), None)
        if expected_device_id:
            arguments["device_id"] = normalize_device_id(arguments.get("device_id"), expected_device_id)
        shape_error = validate_tool_argument_shape(name, arguments)
        if shape_error:
            return {"status": "error", "reason": shape_error}
        if self.session is None:
            device = self.broker.for_device(str(arguments.get("device_id", self.broker.primary_device_id)))
            raise HTTPException(status_code=503, detail=device.error or self.start_error or "Bench service is not connected")
        device_id = str(arguments.get("device_id", self.broker.primary_device_id))
        if name == "bench_devices":
            device_id = self.broker.primary_device_id
        device = self.broker.for_device(device_id)
        async with device.lock:
            result = _tool_result_payload(await self.session.call_tool(name, arguments))
            if not isinstance(result, dict):
                reason = f"MCP tool {name} returned an invalid response object: {result!r}"
                if source != "api":
                    return {"status": "error", "reason": reason}
                raise HTTPException(status_code=502, detail=reason)
            _set_audit_source(result, source)
            if result.get("status") == "refused":
                if source != "api":
                    return result
                raise HTTPException(status_code=400, detail=result.get("reason", "Request refused by safety limits"))
            if result.get("status") != "ok":
                if result.get("status") == "error":
                    device.connected = False
                    device.error = str(result.get("reason", "Instrument command failed"))
                    asyncio.create_task(self.broadcast_state(device.device_id))
                if source != "api":
                    return result
                raise HTTPException(status_code=502, detail=result.get("reason", "Instrument command failed"))
            self._apply_scope_state(name, arguments, result)
            return result

    def _apply_scope_state(self, name: str, args: dict[str, Any], result: dict[str, Any]) -> None:
        data = result.get("data", result)
        state = self.broker.state
        if name in {"psu_configure", "psu_output", "psu_measure", "psu_state", "psu_protection", "psu_clear_error",
                    "dmm_configure", "dmm_read", "dmm_state", "fgen_configure", "fgen_output", "fgen_state"}:
            device = self.broker.for_device(str(args["device_id"]))
            allowed_state = ({"voltage_v", "current_limit_a", "output_enabled", "measured_voltage_v", "measured_current_a",
                              "power_w", "regulation", "ovp_enabled", "ovp_level_v", "ocp_enabled", "error", "error_active",
                              "remote", "locked", "terminal"}
                             if name.startswith("psu_") else {"function", "value", "unit", "range", "nplc",
                              "auto_zero", "null_enabled", "null_offset", "trigger_mode"}
                             if name.startswith("dmm_") else {"function", "freq_hz", "vpp", "offset_v", "load", "output_enabled",
                              "channel", "channel_output_enabled", "phase_deg", "duty_cycle", "channels"})
            device.state.update({key: value for key, value in data.items() if key in allowed_state})
            device.connected = True
            device.error = None
            if result.get("identity"):
                device.identity = str(result["identity"])
            asyncio.create_task(self.broadcast_state(device.device_id))
            return
        if name == "bench_devices":
            return
        if name == "bench_status":
            self.status = result
            if isinstance(data.get("state"), dict):
                state.clear()
                state.update(data["state"])
                state["channels"] = {int(key): value for key, value in state["channels"].items()}
        elif name == "scope_read_state":
            state.clear()
            state.update(data["state"])
            state["channels"] = {int(key): value for key, value in state["channels"].items()}
        elif name == "scope_default_setup":
            state.clear()
            state.update(data["state"])
            state["channels"] = {int(key): value for key, value in state["channels"].items()}
        elif name == "scope_set_channel":
            ch = int(args["channel"])
            state["channels"][ch].update({k: v for k, v in data.items() if k in {"enabled", "scale_v", "offset_v", "coupling", "probe", "bw_limit", "invert"}})
        elif name == "scope_set_timebase": state["timebase_s"] = data.get("timebase_s", args["scale_s"])
        elif name == "scope_set_trigger":
            state["trigger"].update({"source": args["channel"], "level_v": args["level_v"],
                                     "slope": args["slope"], "sweep": data.get("sweep", state["trigger"]["sweep"])})
        elif name == "scope_wgen": state["wgen"].update(data)
        elif name == "scope_acquire": state["acquisition_state"] = data.get("acquisition", args.get("mode", "RUN"))
        elif name == "scope_autoscale":
            state["timebase_s"] = data.get("timebase_s", state["timebase_s"])
            state["channels"][1]["scale_v"] = data.get("scale_v", state["channels"][1]["scale_v"])
        elif name == "scope_set_horizontal_position": state["horizontal_position_s"] = data["position_s"]
        elif name == "scope_set_acquisition_type": state["acquisition"] = data["type"]
        elif name == "scope_set_trigger_sweep": state["trigger"]["sweep"] = data["sweep"]
        elif name == "scope_clear_display": state["display_clear_count"] = data["clear_count"]
        elif name == "scope_force_trigger": state["trigger"]["force_count"] = data["force_count"]
        elif name == "scope_math":
            state["math"].update(data)
            state["fft"]["enabled"] = False
        elif name == "scope_fft":
            state["fft"].update(data)
            if data["enabled"]:
                state["math"]["enabled"] = False
        elif name == "scope_cursors": state["cursors"].update(data)
        elif name == "scope_setup_slot":
            if data.get("action") == "recall":
                state.clear()
                state.update(data["state"])
                state["channels"] = {int(key): value for key, value in state["channels"].items()}
            state["setup_slots"] = data["slots"]
        self.broker.connected = bool(result.get("connected", True)) if name == "bench_status" else True
        if name == "bench_status":
            self.broker.for_device().error = result.get("error")
        if (name.startswith("scope_") and name not in {"scope_measure", "scope_waveform", "scope_screenshot"}) or name == "bench_status":
            asyncio.create_task(self.broadcast_state())

    async def broadcast_state(self, device_id: str | None = None) -> None:
        message = {"type": "state_patch", "device_id": device_id or self.broker.primary_device_id,
                   "state": self.broker.snapshot(),
                   "devices": self.broker.snapshot_devices()}
        stale = set()
        for client in self.websocket_clients:
            try: await client.send_json(message)
            except Exception: stale.add(client)
        self.websocket_clients.difference_update(stale)

    async def start(self) -> None:
        SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
        self.stack = AsyncExitStack()
        await self.stack.__aenter__()
        try:
            env = os.environ.copy()
            env.update({
                "BENCH_BACKEND": BACKEND,
                "BENCH_DB_PATH": str(DB_PATH),
                "BENCH_SCREENSHOT_DIR": str(SCREENSHOT_DIR),
                "VISA_RESOURCE": self.broker.resource,
            })
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "server.mcp_server", "--backend", BACKEND],
                cwd=ROOT,
                env=env,
            )
            read_stream, write_stream = await self.stack.enter_async_context(stdio_client(params))
            self.session = await self.stack.enter_async_context(ClientSession(read_stream, write_stream))
            await asyncio.wait_for(self.session.initialize(), timeout=20)
            discovered = (await asyncio.wait_for(self.session.list_tools(), timeout=20)).tools
            names = {tool.name for tool in discovered}
            if names != EXPECTED_TOOLS:
                raise RuntimeError(f"Unexpected MCP tools from server: {sorted(names)}")
            self.tools = [mcp_tool_to_openai(tool) for tool in discovered]
            self.client = AsyncOpenAI(base_url=BASE_URL, api_key=API_KEY, max_retries=0)
            status_payload = _tool_result_payload(await asyncio.wait_for(
                self.session.call_tool("bench_status", {}), timeout=25,
            ))
            if not isinstance(status_payload, dict) or status_payload.get("status") != "ok":
                raise RuntimeError(f"Could not read bench status: {status_payload}")
            self.status = status_payload
            self.broker.connected = bool(status_payload.get("connected", True))
            self.broker.for_device(self.broker.primary_device_id).error = status_payload.get("error")
            if isinstance(status_payload.get("state"), dict):
                self.broker.state = status_payload["state"]
                channels = self.broker.state.get("channels", {})
                self.broker.state["channels"] = {int(key): value for key, value in channels.items()}
            device_payload = _tool_result_payload(await asyncio.wait_for(
                self.session.call_tool("bench_devices", {}), timeout=25,
            ))
            if isinstance(device_payload, dict):
                _set_audit_source(device_payload, "system")
                for snapshot in device_payload.get("devices", []):
                    if not isinstance(snapshot, dict) or snapshot.get("device_id") not in self.broker.devices:
                        continue
                    device = self.broker.for_device(str(snapshot["device_id"]))
                    device.connected = bool(snapshot.get("connected"))
                    device.identity = snapshot.get("identity")
                    if isinstance(snapshot.get("state"), dict):
                        device.state.update(snapshot["state"])
                    device.error = snapshot.get("error")
            if BACKEND == "hardware":
                await self.scope_tool("scope_read_state", {}, "system")
            self.status_call_id = _tool_call_id(status_payload)
            self.session_context = {
                "role": "system",
                "content": "Session bench_status result (already executed): " + json.dumps(status_payload, ensure_ascii=False, default=str),
            }
            if self.status_call_id is not None:
                self.executed_call_ids.add(self.status_call_id)
            self.history = [{"role": "system", "content": SYSTEM_PROMPT}, self.session_context]
        except BaseException as exc:
            self.start_error = f"{BACKEND} backend startup failed: {type(exc).__name__}: {exc}"
            device = self.broker.for_device()
            device.connected = False
            device.error = self.start_error
            logging.exception("BenchBridge %s backend startup failed", BACKEND)
            try:
                await self.close()
            except Exception:
                logging.exception("Failed to clean up after backend startup failure")
            if isinstance(exc, asyncio.CancelledError):
                raise
            if BACKEND == "sim":
                raise RuntimeError(self.start_error) from exc

    async def close(self) -> None:
        try:
            if self.client is not None:
                await self.client.close()
                self.client = None
        finally:
            try:
                if self.stack is not None:
                    await self.stack.aclose()
                    self.stack = None
            finally:
                self.session = None

    async def chat(self, user_message: str) -> dict[str, Any]:
        if self.session is None or self.client is None:
            raise HTTPException(status_code=503, detail="Bench service is not connected")
        async with self.chat_lock:
            if not self.history:
                self.history = [{"role": "system", "content": SYSTEM_PROMPT}, self.session_context]
            self.history.append({"role": "user", "content": user_message})
            turn_messages: list[dict[str, Any]] = []
            valid_ids: set[int] = set()
            scope_acquire_attempted = False
            refused_signatures: dict[str, dict[str, Any]] = {}
            resistance_blocked_sources: dict[str, int | None] = {}
            tool_request_count = 0
            user_requests_resistance = _user_requests_dmm_resistance(user_message)
            user_requests_fgen_output = _user_requests_fgen_output_on(user_message)
            dmm_res_configured = False
            requested_timebase_s = _requested_scope_timebase_s(user_message)
            requested_channel_scales_v = _requested_scope_channel_scales_v(user_message)
            user_requests_horizontal_position = bool(re.search(r"\bhorizontal\s+position\b", user_message, re.IGNORECASE))
            successful_timebase_calls: dict[str, dict[str, Any]] = {}
            successful_control_signatures: dict[str, dict[str, Any]] = {}
            control_signatures_seen: set[str] = set()
            force_final_after_duplicate = False
            force_final = False
            user_requests_scope_default_setup = bool(re.search(
                r"\b(?:default|factory)\s+(?:scope\s+)?setup\b|\bscope_default_setup\b",
                user_message, re.IGNORECASE,
            ))
            user_requests_setup_slot = bool(re.search(
                r"\b(?:save|store|recall|load)\b.{0,50}\bsetup(?:\s+slot)?\b|\bsetup\s+slot\b",
                user_message, re.IGNORECASE,
            ))
            refused_unrequested_setup_tools: set[str] = set()
            latest_screenshot: str | None = None
            stop_reason: str | None = None
            final_reply = ""

            while True:
                try:
                    completion = await create_chat_completion_with_retry(
                        self.client,
                        model=MODEL,
                        messages=self.history,
                        tools=None if force_final else self.tools,
                        tool_choice=None if force_final else "auto",
                        parallel_tool_calls=False if force_final else True,
                        **llm_request_options(BASE_URL),
                    )
                except RateLimitError:
                    self.history.append({
                        "role": "assistant",
                        "content": "The configured model provider is rate limiting requests; retry the chat shortly.",
                    })
                    raise
                message = completion.choices[0].message
                if not message.tool_calls or force_final:
                    final_reply = normalize_report_citations(
                        message.content or "The requested operations are complete; repeated tool requests were suppressed."
                    )
                    self.history.append({"role": "assistant", "content": final_reply})
                    break

                calls = list(message.tool_calls)
                # DMM resistance and an enabled source are mutually exclusive.
                # Enforce a safe, auditable transition in the bridge itself:
                # turn every source output off, configure RES, then let any
                # requested source-enable call hit the broker's hard interlock.
                def parsed_call(call: Any) -> tuple[str, dict[str, Any]]:
                    try:
                        parsed = json.loads(call.function.arguments or "{}")
                        return call.function.name, parsed if isinstance(parsed, dict) else {}
                    except (TypeError, ValueError, AttributeError):
                        return "", {}

                dmm_res_requested = any(
                    name == "dmm_configure" and str(args.get("function", "")).upper() == "RES"
                    for name, args in (parsed_call(call) for call in calls)
                )
                requested_source_enables = []
                for call in calls:
                    name, args = parsed_call(call)
                    if ((name in {"psu_output", "fgen_output"} and args.get("enabled") is True)
                            or (name == "scope_wgen" and args.get("enabled") is True)):
                        requested_source_enables.append(call)
                needs_resistance_transition = not dmm_res_configured and (
                    dmm_res_requested or user_requests_resistance
                )
                synthetic_calls = []
                if needs_resistance_transition:
                    automatic_offs = [
                        ("psu_output", {"device_id": "psu", "enabled": False}),
                        ("fgen_output", {"device_id": "fgen", "enabled": False, "channel": 1}),
                        ("fgen_output", {"device_id": "fgen", "enabled": False, "channel": 2}),
                        ("scope_wgen", {"enabled": False}),
                    ]
                    synthetic_calls = [SimpleNamespace(
                        id=f"safe-off-{len(turn_messages)}-{index}",
                        function=SimpleNamespace(name=name, arguments=json.dumps(args)),
                    ) for index, (name, args) in enumerate(automatic_offs)]
                    synthetic_resistance_call = None
                    if user_requests_resistance and not dmm_res_requested:
                        synthetic_resistance_call = SimpleNamespace(
                            id=f"safe-resistance-{len(turn_messages)}",
                            function=SimpleNamespace(name="dmm_configure", arguments=json.dumps({
                                "device_id": "dmm", "function": "RES",
                            })),
                        )
                    source_enables = []
                    other_calls = []
                    for call in calls:
                        name, args = parsed_call(call)
                        enabling = (
                            (name in {"psu_output", "fgen_output"} and args.get("enabled") is True)
                            or (name == "scope_wgen" and args.get("enabled") is True)
                        )
                        (source_enables if enabling else other_calls).append(call)
                    if user_requests_fgen_output and not any(
                        call.function.name == "fgen_output"
                        and parsed_call(call)[1].get("enabled") is True
                        for call in source_enables
                    ):
                        source_enables.append(SimpleNamespace(
                            id=f"requested-fgen-enable-{len(turn_messages)}",
                            function=SimpleNamespace(
                                name="fgen_output",
                                arguments=json.dumps({"device_id": "fgen", "enabled": True, "channel": 1}),
                            ),
                        ))
                    calls = synthetic_calls + other_calls
                    if synthetic_resistance_call is not None:
                        calls.append(synthetic_resistance_call)
                    calls.extend(source_enables)

                # Repeated writes in one model response are common on weaker
                # models. Count only unique control requests toward the cap;
                # repeated calls still receive a tool result below, but are
                # never dispatched to hardware more than once.
                readonly_tools = {"scope_measure", "scope_waveform", "scope_screenshot", "bench_status"}
                kept_calls = []
                new_signatures: set[str] = set()
                request_cost = 0
                for call in calls:
                    request_name, request_args = parsed_call(call)
                    if request_name in readonly_tools:
                        cost = 1
                        request_signature = None
                    else:
                        request_signature = (
                            f"{request_name}:{json.dumps(request_args, sort_keys=True, separators=(',', ':'))}"
                        )
                        cost = int(
                            request_signature not in control_signatures_seen
                            and request_signature not in new_signatures
                        )
                    if tool_request_count + request_cost + cost > MAX_TOOL_CALLS:
                        stop_reason = "Tool-call safety cap reached."
                        break
                    kept_calls.append(call)
                    request_cost += cost
                    if cost and request_signature is not None:
                        new_signatures.add(request_signature)
                calls = kept_calls
                control_signatures_seen.update(new_signatures)
                tool_request_count += request_cost
                assistant_payload = message.model_dump(exclude_none=True)
                if synthetic_calls or len(calls) != len(message.tool_calls):
                    # Keep assistant tool-call declarations in the same order
                    # as tool results appended below (required by chat APIs).
                    assistant_payload["tool_calls"] = [{
                        "id": call.id,
                        "type": "function",
                        "function": {"name": call.function.name, "arguments": call.function.arguments},
                    } for call in calls]
                self.history.append(assistant_payload)
                parallel = _safe_read_batch(calls)

                async def dispatch(tool_call: Any) -> tuple[Any, Any, str, dict[str, Any]]:
                    nonlocal dmm_res_configured, force_final_after_duplicate
                    name = tool_call.function.name
                    args: dict[str, Any] = {}
                    try:
                        args = json.loads(tool_call.function.arguments or "{}")
                        if not isinstance(args, dict):
                            raise ValueError("Tool arguments must be a JSON object")
                        if name not in EXPECTED_TOOLS:
                            raise ValueError(f"Unknown instrument tool: {name}")
                        if (name == "scope_set_horizontal_position" and requested_timebase_s is not None
                                and not user_requests_horizontal_position):
                            # Some models confuse horizontal position with
                            # time-per-division. Route the call to the requested
                            # operation and record the user-specified SI value.
                            name = "scope_set_timebase"
                            args = {"scale_s": requested_timebase_s}
                        expected_device_id = next((kind for kind in ("psu", "fgen", "dmm")
                                                   if name.startswith(kind + "_")), None)
                        if expected_device_id:
                            args["device_id"] = normalize_device_id(args.get("device_id"), expected_device_id)
                        if name == "scope_set_timebase" and requested_timebase_s is not None:
                            args["scale_s"] = requested_timebase_s
                        if name == "scope_set_channel":
                            requested_scale = requested_channel_scales_v.get(int(args.get("channel", 0)))
                            if requested_scale is not None:
                                args["scale_v"] = requested_scale
                        shape_error = validate_tool_argument_shape(name, args)
                        if shape_error:
                            return tool_call, {"status": "error", "reason": shape_error}, name, args
                        if name == "scope_acquire":
                            nonlocal scope_acquire_attempted
                            if scope_acquire_attempted:
                                return tool_call, {"status": "refused", "reason":
                                    "scope_acquire was already called in this chat turn; use scope_measure or the instrument state tools to read values."}, name, args
                            scope_acquire_attempted = True
                        if name == "dmm_configure" and str(args.get("function", "")).upper() == "RES" and dmm_res_configured:
                            return tool_call, {
                                "status": "ok",
                                "reason": "DMM resistance mode is already configured for this chat turn; duplicate configuration suppressed.",
                                "duplicate": True,
                            }, name, args
                        signature = f"{name}:{json.dumps(args, sort_keys=True, separators=(',', ':'))}"
                        if signature in successful_control_signatures:
                            force_final_after_duplicate = True
                            return tool_call, {
                                "status": "ok",
                                "reason": "Repeated identical control request suppressed after the first successful application.",
                                "duplicate": True,
                            }, name, args
                        unrequested_scope_setup = (
                            (name == "scope_default_setup" and not user_requests_scope_default_setup)
                            or (name == "scope_setup_slot" and not user_requests_setup_slot)
                        )
                        if unrequested_scope_setup:
                            reason = f"{name} was not executed because this request did not ask for scope setup or setup-slot operations."
                            if name in refused_unrequested_setup_tools:
                                return tool_call, {
                                    "status": "refused", "reason": reason, "duplicate": True,
                                }, name, args
                            refused_unrequested_setup_tools.add(name)
                            return tool_call, {"status": "refused", "reason": reason}, name, args
                        if name == "scope_set_timebase" and signature in successful_timebase_calls:
                            force_final_after_duplicate = True
                            previous_id = successful_timebase_calls[signature].get("call_id")
                            citation = f"; first applied by call_id {previous_id}" if previous_id is not None else ""
                            return tool_call, {
                                "status": "ok",
                                "reason": f"Repeated identical timebase write suppressed{citation}.",
                                "duplicate": True,
                                "blocked_by_call_id": previous_id,
                                "timebase_s": requested_timebase_s,
                            }, name, args
                        if signature in refused_signatures:
                            previous = refused_signatures[signature]
                            previous_id = previous.get("call_id")
                            citation = f" (first refusal call_id {previous_id})" if previous_id is not None else ""
                            return tool_call, {
                                "status": "refused",
                                "reason": f"Repeated identical request suppressed; it was already refused this turn{citation}.",
                                "duplicate": True,
                                "blocked_by_call_id": previous_id,
                            }, name, args
                        device_id = str(args.get(
                            "device_id", self.broker.primary_device_id if name == "scope_wgen" else "",
                        ))
                        source_enable = (
                            (name in {"psu_output", "fgen_output"} and args.get("enabled") is True)
                            or (name == "scope_wgen" and args.get("enabled") is True)
                        )
                        if source_enable and device_id in resistance_blocked_sources:
                            previous_id = resistance_blocked_sources[device_id]
                            citation = f" (first refusal call_id {previous_id})" if previous_id is not None else ""
                            return tool_call, {
                                "status": "refused",
                                "reason": f"Source enable suppressed: DMM resistance mode requires every source OFF{citation}.",
                                "duplicate": True,
                                "blocked_by_call_id": previous_id,
                            }, name, args
                        payload = await self.scope_tool(name, args, "llm")
                        if isinstance(payload, dict) and payload.get("status") == "ok":
                            successful_control_signatures[signature] = payload
                        if (name == "dmm_configure" and str(args.get("function", "")).upper() == "RES"
                                and isinstance(payload, dict) and payload.get("status") == "ok"):
                            dmm_res_configured = True
                        if (name == "scope_set_timebase" and isinstance(payload, dict)
                                and payload.get("status") == "ok"):
                            successful_timebase_calls[signature] = payload
                        if isinstance(payload, dict) and payload.get("status") == "refused":
                            refused_signatures[signature] = payload
                            reason = str(payload.get("reason", ""))
                            if source_enable and "DMM is configured for resistance" in reason:
                                resistance_blocked_sources[device_id] = payload.get("call_id")
                                # A hard source/resistance interlock is final for this turn.
                                # Force a no-tools summary so the model cannot burn the
                                # remaining budget retrying the same unsafe enable.
                                force_final_after_duplicate = True
                    except Exception as exc:
                        payload = {"status": "error", "reason": str(exc)}
                    return tool_call, payload, name, args

                if parallel:
                    dispatched = await asyncio.gather(*(dispatch(call) for call in calls))
                else:
                    dispatched = []
                    for call in calls:
                        dispatched.append(await dispatch(call))
                        payload = dispatched[-1][1]
                        if isinstance(payload, dict) and payload.get("status") == "error":
                            break

                for tool_call, payload, name, args in dispatched:
                    call_id = _tool_call_id(payload)
                    status = payload.get("status", "error") if isinstance(payload, dict) else "error"
                    self.history.append({
                        "role": "tool",
                        "tool_call_id": tool_call.id,
                        "content": json.dumps(compact_tool_payload(name, payload), ensure_ascii=False, default=str),
                    })
                    if isinstance(payload, dict) and payload.get("duplicate"):
                        continue
                    if call_id is not None:
                        valid_ids.add(call_id)
                        self.executed_call_ids.add(call_id)
                    turn_messages.append({
                        "call_id": call_id,
                        "tool": name,
                        "args": args,
                        "status": status,
                        "result": payload,
                    })
                    if name == "scope_screenshot" and status == "ok" and isinstance(payload, dict):
                        screenshot_path = Path(str(payload.get("path", "")))
                        latest_screenshot = f"/screenshots/{screenshot_path.name}"
                    if status == "error":
                        detail = payload.get("reason", "unspecified tool error") if isinstance(payload, dict) else repr(payload)
                        stop_reason = f"Stopped after {name} failed: {detail}. No automatic recovery was attempted."
                        break
                if stop_reason:
                    if stop_reason == "Tool-call safety cap reached." and force_final_after_duplicate:
                        stop_reason = None
                        force_final = True
                        continue
                    last_id = sorted(valid_ids)[-1] if valid_ids else None
                    citation = f" [call_id: {last_id}]" if last_id is not None else ""
                    final_reply = f"Run stopped safely: {stop_reason}{citation}"
                    self.history.append({"role": "assistant", "content": final_reply})
                    break
                if force_final_after_duplicate:
                    force_final = True

            final_reply = normalize_report_citations(final_reply).rstrip()
            cited_ids_for_turn = {
                int(value) for value in re.findall(r"\[call_id:\s*(\d+)\]", final_reply)
            }
            missing_ids = sorted(valid_ids - cited_ids_for_turn)
            if missing_ids:
                footer = "Executed calls: " + " ".join(
                    f"[call_id: {call_id}]" for call_id in missing_ids
                )
                final_reply = f"{final_reply}\n\n{footer}" if final_reply else footer
            if self.history and self.history[-1].get("role") == "assistant":
                self.history[-1]["content"] = final_reply
            citation_scope = set(valid_ids)
            cited_ids = {int(value) for value in re.findall(r"\[call_id:\s*(\d+)\]", final_reply)}
            if self.status_call_id is not None and self.status_call_id in cited_ids:
                citation_scope.add(self.status_call_id)
            passed, details = verify_report_citations(final_reply, citation_scope)
            self._trim_history()
            return {
                "reply": final_reply,
                "tool_calls": turn_messages,
                "citation_check": {"passed": passed, "details": details},
                "latest_screenshot": latest_screenshot,
            }

    def _trim_history(self) -> None:
        """Retain system/session context and only the most recent four turns."""
        if len(self.history) <= 2:
            return
        base = self.history[:2]
        groups: list[list[dict[str, Any]]] = []
        for item in self.history[2:]:
            if item.get("role") == "user":
                groups.append([])
            if groups:
                groups[-1].append(item)
        self.history = base + [entry for group in groups[-4:] for entry in group]


runtime = Runtime()


def _set_audit_source(result: dict[str, Any], source: str) -> None:
    call_id = result.get("call_id")
    if call_id and DB_PATH.exists():
        try:
            with sqlite3.connect(DB_PATH, timeout=2.0) as connection:
                connection.execute("UPDATE calls SET source = ? WHERE id = ?", (source, int(call_id)))
        except sqlite3.Error:
            logging.exception("Could not tag audit source for call %s", call_id)


@asynccontextmanager
async def lifespan(_: FastAPI):
    await runtime.start()
    try:
        yield
    finally:
        await runtime.close()


app = FastAPI(title="BenchBridge Console API", lifespan=lifespan)


@app.middleware("http")
async def capture_audit_source(request, call_next):
    source = request.headers.get("X-BenchBridge-Source", "api").strip().lower()
    if source not in {"api", "llm", "mcp", "system", "opencode"}:
        source = "api"
    token = _request_source.set(source)
    try:
        return await call_next(request)
    finally:
        _request_source.reset(token)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/screenshots", StaticFiles(directory=SCREENSHOT_DIR), name="screenshots")


@app.get("/api/status")
async def get_status() -> dict[str, Any]:
    if not runtime.status:
        raise HTTPException(status_code=503, detail=runtime.start_error or "Bench service is not connected")
    return {
        "backend": BACKEND,
        "model": MODEL,
        "identity": runtime.status.get("identity"),
        "limits": runtime.status.get("limits", {}),
    }


@app.get("/api/v1/devices")
async def get_devices() -> dict[str, Any]:
    if _request_source.get() == "opencode":
        result = await runtime.scope_tool("bench_devices", {}, "api")
        result["devices"] = runtime.broker.snapshot_devices()
        return result
    return {"devices": runtime.broker.snapshot_devices()}


@app.get("/api/v1/scope/state")
async def scope_state(refresh: bool = Query(False)) -> dict[str, Any]:
    if refresh and BACKEND == "hardware":
        await runtime.scope_tool("scope_read_state", {}, "api")
    return runtime.broker.snapshot()


@app.get("/api/v1/scope/bench-status")
async def scope_bench_status() -> dict[str, Any]:
    return await runtime.scope_tool("bench_status", {}, "api")


@app.post("/api/v1/scope/note")
async def scope_note(request: NoteRequest) -> dict[str, Any]:
    return await runtime.scope_tool("log_note", request.model_dump(), "api")


@app.post("/api/v1/psu/{device_id}/configure")
async def psu_configure(device_id: str, request: PsuConfigureRequest) -> dict[str, Any]:
    return await runtime.scope_tool("psu_configure", {"device_id": device_id, **request.model_dump()}, "api")


@app.post("/api/v1/psu/{device_id}/output")
async def psu_output(device_id: str, request: PsuOutputRequest) -> dict[str, Any]:
    return await runtime.scope_tool("psu_output", {"device_id": device_id, **request.model_dump()}, "api")


@app.get("/api/v1/psu/{device_id}/measure")
async def psu_measure(device_id: str) -> dict[str, Any]:
    return await runtime.scope_tool("psu_measure", {"device_id": device_id}, "api")


@app.get("/api/v1/psu/{device_id}/state")
async def psu_state(device_id: str) -> dict[str, Any]:
    return await runtime.scope_tool("psu_state", {"device_id": device_id}, "api")


@app.post("/api/v1/psu/{device_id}/protection")
async def psu_protection(device_id: str, request: PsuProtectionRequest) -> dict[str, Any]:
    return await runtime.scope_tool("psu_protection", {"device_id": device_id, **request.model_dump()}, "api")


@app.post("/api/v1/psu/{device_id}/clear-error")
async def psu_clear_error(device_id: str) -> dict[str, Any]:
    return await runtime.scope_tool("psu_clear_error", {"device_id": device_id}, "api")


@app.post("/api/v1/dmm/{device_id}/configure")
async def dmm_configure(device_id: str, request: DmmConfigureRequest) -> dict[str, Any]:
    return await runtime.scope_tool("dmm_configure", {"device_id": device_id, **request.model_dump()}, "api")


@app.get("/api/v1/dmm/{device_id}/read")
async def dmm_read(device_id: str) -> dict[str, Any]:
    return await runtime.scope_tool("dmm_read", {"device_id": device_id}, "api")


@app.get("/api/v1/dmm/{device_id}/state")
async def dmm_state(device_id: str) -> dict[str, Any]:
    return await runtime.scope_tool("dmm_state", {"device_id": device_id}, "api")


@app.post("/api/v1/fgen/{device_id}/configure")
async def fgen_configure(device_id: str, request: FgenConfigureRequest) -> dict[str, Any]:
    return await runtime.scope_tool("fgen_configure", {"device_id": device_id, **request.model_dump()}, "api")


@app.post("/api/v1/fgen/{device_id}/output")
async def fgen_output(device_id: str, request: FgenOutputRequest) -> dict[str, Any]:
    return await runtime.scope_tool("fgen_output", {"device_id": device_id, **request.model_dump()}, "api")


@app.get("/api/v1/fgen/{device_id}/state")
async def fgen_state(device_id: str, channel: int = Query(1, ge=1, le=2)) -> dict[str, Any]:
    return await runtime.scope_tool("fgen_state", {"device_id": device_id, "channel": channel}, "api")


@app.post("/api/v1/scope/channel")
async def scope_channel(request: ChannelRequest) -> dict[str, Any]:
    if request.channel is None:
        raise HTTPException(status_code=422, detail="channel is required")
    return await runtime.scope_tool("scope_set_channel", request.model_dump(), "api")


@app.post("/api/v1/scope/channel/{channel}")
async def scope_channel_by_path(channel: int, request: ChannelRequest) -> dict[str, Any]:
    return await runtime.scope_tool("scope_set_channel", {**request.model_dump(exclude={"channel"}), "channel": channel}, "api")


@app.post("/api/v1/scope/default")
async def scope_default_setup() -> dict[str, Any]:
    return await runtime.scope_tool("scope_default_setup", {}, "api")


@app.post("/api/v1/scope/display/clear")
async def scope_clear_display() -> dict[str, Any]:
    return await runtime.scope_tool("scope_clear_display", {}, "api")


@app.post("/api/v1/scope/horizontal")
async def scope_horizontal(request: HorizontalPositionRequest) -> dict[str, Any]:
    return await runtime.scope_tool("scope_set_horizontal_position", request.model_dump(), "api")


@app.post("/api/v1/scope/timebase")
async def scope_timebase(request: TimebaseRequest) -> dict[str, Any]:
    return await runtime.scope_tool("scope_set_timebase", request.model_dump(), "api")


@app.post("/api/v1/scope/trigger")
async def scope_trigger(request: TriggerRequest) -> dict[str, Any]:
    args = {"channel": request.source, "level_v": request.level_v, "slope": request.slope,
            "sweep": request.sweep}
    return await runtime.scope_tool("scope_set_trigger", args, "api")


@app.post("/api/v1/scope/trigger/sweep")
async def scope_trigger_sweep(request: TriggerSweepRequest) -> dict[str, Any]:
    return await runtime.scope_tool("scope_set_trigger_sweep", {"mode": request.mode}, "api")


@app.post("/api/v1/scope/trigger/force")
async def scope_force_trigger() -> dict[str, Any]:
    return await runtime.scope_tool("scope_force_trigger", {}, "api")


@app.post("/api/v1/scope/math")
async def scope_math(request: MathRequest) -> dict[str, Any]:
    return await runtime.scope_tool("scope_math", request.model_dump(), "api")


@app.post("/api/v1/scope/fft")
async def scope_fft(request: FftRequest) -> dict[str, Any]:
    return await runtime.scope_tool("scope_fft", request.model_dump(), "api")


@app.get("/api/v1/scope/cursors")
async def scope_get_cursors() -> dict[str, Any]:
    return runtime.broker.snapshot()["cursors"]


@app.post("/api/v1/scope/cursors")
async def scope_cursors(request: CursorRequest) -> dict[str, Any]:
    return await runtime.scope_tool("scope_cursors", request.model_dump(), "api")


@app.post("/api/v1/scope/setup/slot")
async def scope_setup_slot(request: SetupSlotRequest) -> dict[str, Any]:
    return await runtime.scope_tool("scope_setup_slot", request.model_dump(), "api")


@app.post("/api/v1/scope/wgen")
async def scope_wgen(request: WgenRequest) -> dict[str, Any]:
    return await runtime.scope_tool("scope_wgen", request.model_dump(), "api")


@app.post("/api/v1/scope/acquire")
async def scope_acquire(request: AcquireRequest) -> dict[str, Any]:
    mode = request.mode.upper()
    if mode == "AUTOSCALE":
        return await runtime.scope_tool("scope_autoscale", {}, "api")
    elif mode in {"RUN", "STOP", "SINGLE"}:
        return await runtime.scope_tool("scope_acquire", {"mode": mode}, "api")
    elif mode in {"NORM", "PEAK", "AVER", "HRES"}:
        return await runtime.scope_tool("scope_set_acquisition_type", {"mode": mode}, "api")
    else:
        return await runtime.scope_tool("scope_acquire", {"mode": mode}, "api")


@app.get("/api/v1/scope/measure")
async def scope_measure(channel: int = 1, quantity: str = "vpp") -> dict[str, Any]:
    result = await runtime.scope_tool("scope_measure", {"channel": channel, "quantity": quantity}, "api")
    if result.get("data", {}).get("value") is not None and result["data"]["value"] >= 1e30:
        result["data"]["value"] = None
    return result


@app.post("/api/v1/scope/measure/clear")
async def scope_clear_measurements() -> dict[str, Any]:
    return await runtime.scope_tool("scope_clear_measurements", {}, "api")


@app.get("/api/v1/scope/waveform")
async def scope_waveform(channel: int = 1, points: int = 1000) -> dict[str, Any]:
    """Read a bounded waveform through the same broker and audit path as controls."""
    result = await runtime.scope_tool("scope_waveform", {"channel": channel, "points": points}, "api")
    if "data" not in result:
        result = {**result, "data": {key: value for key, value in result.items()
                                      if key not in {"status", "call_id", "reason"}}}
    return result


@app.post("/api/v1/scope/screenshot")
async def scope_screenshot() -> dict[str, Any]:
    """Capture the live display and return its same-origin static URL."""
    result = await runtime.scope_tool("scope_screenshot", {}, "api")
    data = result.get("data")
    if not isinstance(data, dict):
        data = {key: value for key, value in result.items()
                if key not in {"status", "call_id", "reason"}}
    filename = Path(str(data.get("path", ""))).name
    if not filename or filename in {".", ".."}:
        raise HTTPException(status_code=502, detail="Screenshot capture returned no file")
    return {**result, "data": {**data, "url": f"/screenshots/{filename}"}}


@app.get("/api/v1/scope/screen/live")
async def scope_live_screen() -> Response:
    """Return an in-memory display capture; live polling is not archived or audited."""
    device = runtime.broker.for_device()
    async with device.lock:
        config = {
            "device_id": device.device_id, "type": "oscilloscope", "enabled": True,
            "visa_resource": device.resource,
        }
        driver = (create_device_driver(config, BACKEND) if BACKEND == "sim"
                  else await asyncio.to_thread(create_device_driver, config, BACKEND))
        try:
            png_bytes = (driver.screenshot_bytes() if BACKEND == "sim"
                         else await asyncio.to_thread(driver.screenshot_bytes))
        finally:
            close = getattr(driver, "close", None)
            if close is not None:
                if BACKEND == "sim":
                    close()
                else:
                    await asyncio.to_thread(close, safe=False)
    if not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        raise HTTPException(status_code=502, detail="Scope screenshot was not a valid PNG")
    return Response(content=png_bytes, media_type="image/png", headers={"Cache-Control": "no-store"})


@app.websocket("/ws/scope")
async def scope_websocket(websocket: WebSocket) -> None:
    await websocket.accept()
    runtime.websocket_clients.add(websocket)
    try:
        await websocket.send_json({"type": "state_patch", "state": runtime.broker.snapshot()})
        while True: await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        runtime.websocket_clients.discard(websocket)


@app.post("/api/chat")
async def post_chat(request: ChatRequest) -> dict[str, Any]:
    try:
        return await runtime.chat(request.message)
    except HTTPException as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": "bench_unavailable", "message": str(exc.detail)}},
        )
    except RateLimitError:
        return JSONResponse(
            status_code=429,
            content={
                "error": {
                    "code": "llm_rate_limited",
                    "message": "The model provider is still rate limiting after two retries. Please retry shortly.",
                    "retryable": True,
                    "retries": 2,
                }
            },
        )
    except Exception as exc:
        logging.exception("BenchBridge chat request failed (%s)", type(exc).__name__)
        return JSONResponse(
            status_code=502,
            content={
                "error": {
                    "code": "chat_failed",
                    "message": "The agent request failed. Check the BenchBridge API log for details.",
                }
            },
        )


@app.post("/api/reset")
async def reset_chat() -> dict[str, bool]:
    async with runtime.chat_lock:
        runtime.history = [{"role": "system", "content": SYSTEM_PROMPT}, runtime.session_context]
    return {"ok": True}


@app.get("/api/telemetry")
async def get_telemetry() -> dict[str, Any]:
    if not DB_PATH.exists():
        return {"calls": [], "measurements": [], "latest_screenshot": None}
    connection = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=2.0)
    connection.row_factory = sqlite3.Row
    try:
        calls = [dict(row) for row in connection.execute(
            "SELECT id AS call_id, run_id, timestamp, tool, device_id, source, arguments_json, status, result_json, "
            "refusal_reason, duration_ms FROM calls ORDER BY id DESC LIMIT 20"
        ).fetchall()]
        measurements = [dict(row) for row in connection.execute(
            "SELECT id, call_id, instrument_id, quantity, value, unit, settings_json "
            "FROM measurements ORDER BY id DESC LIMIT 20"
        ).fetchall()]
        artifact_row = connection.execute(
            "SELECT id, call_id, path, sha256 FROM artifacts ORDER BY id DESC LIMIT 1"
        ).fetchone()
        artifact: dict[str, Any] | None = dict(artifact_row) if artifact_row else None
    except sqlite3.OperationalError:
        return {"calls": [], "measurements": [], "latest_screenshot": None}
    finally:
        connection.close()

    # Surface null/sentinel readings from the call log even though unavailable
    # values are intentionally excluded from the numeric measurements table.
    no_signal: list[dict[str, Any]] = []
    for call in calls:
        if call["tool"] != "scope_measure" or call["status"] != "ok" or not call["result_json"]:
            continue
        try:
            result = json.loads(call["result_json"])
        except (TypeError, json.JSONDecodeError):
            continue
        value = result.get("value") if isinstance(result, dict) else None
        if value is None or (isinstance(value, (int, float)) and value >= 1e30):
            no_signal.append({
                "id": -int(call["call_id"]),
                "call_id": int(call["call_id"]),
                "instrument_id": "scope",
                "quantity": str(result.get("quantity", "")),
                "value": None,
                "unit": str(result.get("unit", "")),
                "settings_json": "{}",
            })
    for measurement in measurements:
        if measurement["value"] is not None and measurement["value"] >= 1e30:
            measurement["value"] = None
    measurements = no_signal + measurements

    latest_screenshot = None
    if artifact:
        path = Path(artifact["path"])
        latest_screenshot = {
            **artifact,
            "url": f"/screenshots/{path.name}",
        }
    return {"calls": calls, "measurements": measurements, "latest_screenshot": latest_screenshot}
