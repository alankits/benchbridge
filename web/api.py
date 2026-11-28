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
from typing import Any

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from openai import AsyncOpenAI, RateLimitError
from pydantic import BaseModel, Field
from drivers.broker import InstrumentBroker
from drivers.factory import create_device_driver, device_resource, load_inventory
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from agent.config import load_project_env

load_project_env()

from agent.run_agent import (
    EXPECTED_TOOLS,
    MAX_CONSECUTIVE_REFUSALS,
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
    verify_report_citations,
)

ROOT = Path(__file__).resolve().parents[1]
SCREENSHOT_DIR = ROOT / "data" / "screenshots"
DB_PATH = Path(os.environ.get("BENCH_DB_PATH", str(ROOT / "data" / "bench.db"))).resolve()
BACKEND = os.environ.get("BENCH_BACKEND", "sim")
MODEL = os.environ.get("LLM_MODEL", "qwen3:8b")
BASE_URL = os.environ.get("LLM_BASE_URL", "http://localhost:11434/v1")
API_KEY = os.environ.get("LLM_API_KEY", "ollama")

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


class PsuOutputRequest(BaseModel):
    enabled: bool


class DmmConfigureRequest(BaseModel):
    function: str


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
                raise HTTPException(status_code=502, detail="Invalid instrument response")
            _set_audit_source(result, source)
            if result.get("status") == "refused":
                if source != "api":
                    return result
                raise HTTPException(status_code=400, detail=result.get("reason", "Request refused by safety limits"))
            if result.get("status") != "ok":
                if source != "api":
                    return result
                raise HTTPException(status_code=502, detail=result.get("reason", "Instrument command failed"))
            self._apply_scope_state(name, arguments, result)
            return result

    def _apply_scope_state(self, name: str, args: dict[str, Any], result: dict[str, Any]) -> None:
        data = result.get("data", result)
        state = self.broker.state
        if name in {"psu_configure", "psu_output", "psu_measure", "dmm_configure", "dmm_read"}:
            device = self.broker.for_device(str(args["device_id"]))
            allowed_state = ({"voltage_v", "current_limit_a", "output_enabled", "measured_voltage_v", "measured_current_a"}
                             if name.startswith("psu_") else {"function", "value", "unit"})
            device.state.update({key: value for key, value in data.items() if key in allowed_state})
            device.connected = True
            device.error = None
            if result.get("identity"):
                device.identity = str(result["identity"])
            asyncio.create_task(self.broadcast_state())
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
        self.broker.connected = True
        if (name.startswith("scope_") and name not in {"scope_measure", "scope_waveform", "scope_screenshot"}) or name == "bench_status":
            asyncio.create_task(self.broadcast_state())

    async def broadcast_state(self) -> None:
        message = {"type": "state_patch", "state": self.broker.snapshot(),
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
            self.broker.connected = True
            if isinstance(status_payload.get("state"), dict):
                self.broker.state = status_payload["state"]
                channels = self.broker.state.get("channels", {})
                self.broker.state["channels"] = {int(key): value for key, value in channels.items()}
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
            refusal_streak = 0
            latest_screenshot: str | None = None
            stop_reason: str | None = None
            final_reply = ""

            while True:
                try:
                    completion = await create_chat_completion_with_retry(
                        self.client,
                        model=MODEL,
                        messages=self.history,
                        tools=self.tools,
                        tool_choice="auto",
                        parallel_tool_calls=True,
                        **llm_request_options(BASE_URL),
                    )
                except RateLimitError:
                    self.history.append({
                        "role": "assistant",
                        "content": "The configured model provider is rate limiting requests; retry the chat shortly.",
                    })
                    raise
                message = completion.choices[0].message
                if not message.tool_calls:
                    final_reply = normalize_report_citations(message.content or "The model returned an empty response.")
                    self.history.append({"role": "assistant", "content": final_reply})
                    break

                self.history.append(message.model_dump(exclude_none=True))
                calls = list(message.tool_calls)
                if len(turn_messages) + len(calls) > MAX_TOOL_CALLS:
                    calls = calls[:max(0, MAX_TOOL_CALLS - len(turn_messages))]
                    stop_reason = "Tool-call safety cap reached."
                parallel = _safe_read_batch(calls)

                async def dispatch(tool_call: Any) -> tuple[Any, Any, str, dict[str, Any]]:
                    name = tool_call.function.name
                    try:
                        args = json.loads(tool_call.function.arguments or "{}")
                        if name not in EXPECTED_TOOLS:
                            raise ValueError(f"Unknown instrument tool: {name}")
                        payload = await self.scope_tool(name, args, "llm")
                    except Exception as exc:
                        args = {}
                        payload = {"status": "error", "reason": str(exc)}
                    return tool_call, payload, name, args

                if parallel:
                    dispatched = await asyncio.gather(*(dispatch(call) for call in calls))
                else:
                    dispatched = []
                    batch_refusals = refusal_streak
                    for call in calls:
                        dispatched.append(await dispatch(call))
                        payload = dispatched[-1][1]
                        if isinstance(payload, dict) and payload.get("status") == "refused":
                            batch_refusals += 1
                            if batch_refusals >= MAX_CONSECUTIVE_REFUSALS:
                                break
                        else:
                            batch_refusals = 0

                for tool_call, payload, name, args in dispatched:
                    if len(turn_messages) >= MAX_TOOL_CALLS:
                        stop_reason = "Tool-call safety cap reached."
                        break
                    call_id = _tool_call_id(payload)
                    if call_id is not None:
                        valid_ids.add(call_id)
                        self.executed_call_ids.add(call_id)
                    status = payload.get("status", "error") if isinstance(payload, dict) else "error"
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
                    self.history.append({
                        "role": "tool",
                        "tool_call_id": tool_call.id,
                        "content": json.dumps(compact_tool_payload(name, payload), ensure_ascii=False, default=str),
                    })
                    if status == "refused":
                        refusal_streak += 1
                        if refusal_streak >= MAX_CONSECUTIVE_REFUSALS:
                            stop_reason = "Aborted after consecutive safety refusals."
                            break
                    elif not parallel:
                        refusal_streak = 0

                if len(dispatched) < len(message.tool_calls) and not stop_reason:
                    stop_reason = "Aborted after consecutive safety refusals."

                if stop_reason:
                    last_id = sorted(valid_ids)[-1] if valid_ids else None
                    citation = f" [call_id: {last_id}]" if last_id is not None else ""
                    final_reply = f"Run stopped safely: {stop_reason}{citation}"
                    self.history.append({"role": "assistant", "content": final_reply})
                    break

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


@app.post("/api/v1/dmm/{device_id}/configure")
async def dmm_configure(device_id: str, request: DmmConfigureRequest) -> dict[str, Any]:
    return await runtime.scope_tool("dmm_configure", {"device_id": device_id, **request.model_dump()}, "api")


@app.get("/api/v1/dmm/{device_id}/read")
async def dmm_read(device_id: str) -> dict[str, Any]:
    return await runtime.scope_tool("dmm_read", {"device_id": device_id}, "api")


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
