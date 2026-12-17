"""Connect an OpenAI-compatible local model to the BenchBridge MCP server."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
from urllib.parse import urlparse

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from openai import APIConnectionError, APITimeoutError, AsyncOpenAI, BadRequestError, RateLimitError
from agent.config import load_project_env
from drivers.matrix import READ_COMMANDS as MATRIX_READ_COMMANDS, validate as validate_matrix

load_project_env()

PROJECT_ROOT = Path(__file__).resolve().parents[1]
# A coordinated bench change can require discovery plus separate configure,
# output, readback, and scope acquisition calls across four independent devices.
MAX_TOOL_CALLS = 20
EXPECTED_TOOLS = {
    "matrix_command",
    "bench_status", "scope_read_state", "scope_measure", "scope_clear_measurements", "scope_screenshot", "scope_waveform", "log_note",
    "scope_autoscale", "scope_set_timebase", "scope_set_channel", "scope_set_trigger", "scope_wgen", "scope_acquire",
    "scope_default_setup", "scope_clear_display", "scope_set_horizontal_position",
    "scope_set_acquisition_type", "scope_set_trigger_sweep", "scope_force_trigger", "scope_math",
    "scope_fft", "scope_cursors", "scope_setup_slot", "bench_devices",
    "psu_configure", "psu_output", "psu_measure", "psu_state", "psu_protection", "psu_clear_error",
    "fgen_configure", "fgen_output", "fgen_state", "dmm_configure", "dmm_read", "dmm_state",
    "all_off", "dmm_run", "run_iv_sweep", "run_freq_sweep",
}

SYSTEM_PROMPT = """You are an electronics bench characterization agent.
Use the supplied session bench_status result as your initial scope and safety
check. When a request involves multiple instruments, discover them with
bench_devices, then coordinate the scope, PSU, function generator, and DMM in
the same turn. Check each relevant device's connection/state before control,
use these exact inventory device_id values: "scope", "psu", "fgen",
"dmm", and "matrix". Always pass "psu", "fgen", or "dmm" to their respective tools; omit
the ID only when the schema default is intended. Legacy aliases are normalized
by the broker, but prefer canonical IDs. Report offline devices as unavailable
while continuing with reachable devices.
For the Arduino Mega relay controller, use matrix_command with exactly one
command per call. ID? identifies the controller and STATE? returns the
commanded relay bits, K1 first. K1 uses active-LOW D22. D13 is a command
heartbeat. On hardware, five seconds without a valid command opens the
relays; any valid command, including a read, renews that timer. K1/K2 and
K3/K4 are mutually exclusive. Only one slot pair may be selected at a time.
The simulator requires SLOT 1..6 before enabling a source or meter route.
Use SET n 1 to close relay Kn, SET n 0 to open it, and ALLOFF to open all
matrix relays. Execute only the relay transitions requested by the current
user and keep their order. If a conflict is refused, report it without
changing another relay or retrying the request. Use STATE? when the user asks
for a readback. Cite matrix command results and refusals with their call IDs.
For scope work, capture a screenshot as evidence. In the final response, cite EVERY tool call
made during the current user request, including action confirmations such as scope_wgen and
scope_set_timebase. Put [call_id: N] beside each associated result/action. Never
omit an executed call ID, invent measurements, or invent call identifiers. Do not assume
numeric operating limits; use bench_status and tool refusals to learn what is
allowed. Cite only call IDs actually returned by tools, and mention a tool action
in the report only if that tool was actually called. Keep the final report concise
and distinguish measurements from observations. "Gen Out" means the oscilloscope's
built-in waveform generator and maps to scope_wgen; the external Keysight 33522B
maps to fgen_* tools. A request such as "Set Gen Out: 2 kHz, 2 Vpp sine" authorizes
configuring the built-in generator. Keep its output OFF unless the user explicitly
asks to turn it ON. Batch independent read-only measurements and screenshot requests
in the same tool-call turn. For characterization, request
frequency, vpp, vrms, and mean together. Avoid repeated measurements unless asked.
Discover instruments with bench_devices before calling PSU, DMM, or function
generator tools. Use their device_id exactly as returned; never assume a
configured source output is safe to enable. Read the active source policy from
session bench_status.limits.bench.allow_simultaneous_sources and its wiring
description. When false, only one source output may be active; when true, the
configured isolated multi-source wiring permits simultaneous PSU, FGEN, and
scope WaveGen outputs. Do not disable another source merely because one is
active when the policy permits concurrency. In either policy, DMM RES and any
enabled source cannot coexist. Under single_source, when the requested final
state calls for a different source, turn the conflicting output off and verify
it before enabling the requested source; otherwise report the conflict without
changing an unrequested output. If a request asks for both DMM RES and source
output ON, treat RES as the priority final state: disable and verify every
active source, configure RES, and report the requested source ON as refused
because the final states conflict. Do not briefly enable a source and then turn
it off to satisfy this combination. If a source is unreachable or its OFF state
cannot be verified, do not configure RES; report the interlock refusal. A
refused setting does not imply that a previously active output was disabled:
explicitly call the appropriate output tool with enabled=false when needed for
a safe requested transition, and report that action with its call ID. When the user asks to turn
everything off (all outputs, all sources, emergency stop), call all_off once. To start or stop
continuous DMM readings, call dmm_run with running=true or false. To identify the
part on the PSU (resistor, diode, LED, open), call run_iv_sweep once and base the answer on its
analysis; do not configure the PSU step by step. To find a filter's type, cutoff or response between
scope CH1 and CH2, call run_freq_sweep once. Out-of-range settings must remain refused;
do not substitute a nearby value without the user's instruction. Resistance
mode requires every source to be off and verified; do not attempt it while any
source is active or unreachable. Once an output enable is refused because DMM
RES is active, do not retry on the same or another channel; report the refusal
once and continue with independent requested work. A safety refusal is not a
tool failure: report it and continue to the final response with citations for
all executed calls.
Only call scope_default_setup or scope_setup_slot when the user explicitly
requests a default/factory setup or saving/recalling a setup slot. Do not use
these tools as generic recovery after a successful scope configuration.
Use scope_measure, scope_waveform, dmm_read, and psu_measure for data. Do not
call scope_acquire to obtain readings; call it only when the user explicitly
requests a RUN, STOP, or SINGLE acquisition state, and never repeat it in one
turn.
For scope_measure pass only channel and quantity. For scope_set_trigger pass
only channel, level_v, and optional slope/sweep. Never copy schema fragments,
anyOf/oneOf/allOf, or fields from another scope tool into a call. When a tool
returns an error, stop and report it; do not clear or re-query an unrelated
PSU and do not retry unchanged arguments.
Control enums: function is SIN, SQU, RAMP, PULS, NOIS, or DC; DMM functions are DCV and RES;
coupling is DC or AC; slope is
POS, NEG, or EITH. Acquisition types are NORM, PEAK, AVER, or HRES; trigger
sweep is AUTO or NORM; math operations are ADD, SUBT, or MULT. Scope timebase
arguments are seconds per division: convert units exactly (500 us/div = 0.0005,
500 ms/div = 0.5, 1 ms/div = 0.001). All other numeric arguments are SI base
units too: 200 mVpp -> vpp=0.2, 2 kHz -> freq_hz=2000, 50 mA -> current_limit_a=0.05,
1.2 V -> voltage_v=1.2. psu_output and fgen_output always need enabled=true or
enabled=false. Never disable OVP or OCP unless the user asks. In the report, describe
actions you just performed in past tense ("turned the output on"); say "already" only
when no change was made. After a successful setting, do not repeat
the identical write; report the confirmed value. Before finalizing,
check that every executed call ID appears in the final response as [call_id: N].
If any are missing, add a compact footer in this form: Executed calls:
[call_id: N] [call_id: N]."""


async def create_chat_completion_with_retry(
    client: Any,
    *,
    retry_delays: tuple[float, ...] = (4.0, 8.0),
    sleep: Any = asyncio.sleep,
    **kwargs: Any,
) -> Any:
    """Retry rate limits and dropped connections twice with bounded backoff.

    A local provider such as Ollama can restart mid-session ("Server
    disconnected without sending a response"); retrying lets the restarted
    server answer. Timeouts are not retried so a slow model cannot stretch a
    chat turn past its deadline.

    Hosted providers such as Groq enforce a tokens-per-minute window and say
    when it frees up in a Retry-After header; a 429 waits at least that long
    (capped by MAX_RETRY_AFTER_SECONDS). The caller's request timeout still
    bounds the whole call, including these waits.
    """
    tool_use_retried = False
    attempt = 0  # rate-limit/connection retries used; a tool_use_failed retry is separate
    while True:
        try:
            return await client.chat.completions.create(**kwargs)
        except BadRequestError as exc:
            # Groq rejects a generation whose tool call is malformed or names a
            # tool that was not sent (code tool_use_failed). It is a sampling
            # failure, not a bad request: retry once immediately.
            if _provider_error_code(exc) != "tool_use_failed" or tool_use_retried:
                raise
            tool_use_retried = True
        except (RateLimitError, APIConnectionError) as exc:
            if isinstance(exc, APITimeoutError) or attempt >= len(retry_delays):
                raise
            delay = retry_delays[attempt]
            if isinstance(exc, RateLimitError):
                delay = max(delay, _retry_after_seconds(exc))
            attempt += 1
            await sleep(delay)


MAX_RETRY_AFTER_SECONDS = 30.0


def _provider_error_code(exc: Exception) -> str:
    body = getattr(exc, "body", None)
    detail = body.get("error", body) if isinstance(body, dict) else None
    return str(detail.get("code") or "") if isinstance(detail, dict) else ""


def _retry_after_seconds(exc: RateLimitError) -> float:
    """Seconds the provider asked us to wait (Retry-After), plus a small margin; 0 if absent."""
    response = getattr(exc, "response", None)
    value = response.headers.get("retry-after") if response is not None else None
    try:
        seconds = float(value) if value is not None else 0.0
    except ValueError:
        return 0.0
    if seconds <= 0:
        return 0.0
    return min(seconds + 0.5, MAX_RETRY_AFTER_SECONDS)


def is_ollama_endpoint(base_url: str) -> bool:
    """True for a local or Ollama endpoint; hosted APIs such as Groq are not."""
    parsed = urlparse(base_url)
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    return host in {"localhost", "127.0.0.1", "::1"} or port == 11434 or "ollama" in host


def llm_request_options(base_url: str) -> dict[str, Any]:
    """Use low-latency Ollama options on Ollama endpoints only.

    Hosted OpenAI-compatible APIs (Groq, OpenAI, Gemini) reject or ignore the
    Ollama-only think/keep_alive fields, so they are never sent there.
    """
    options: dict[str, Any] = {"temperature": float(os.environ.get("LLM_TEMPERATURE", "0.1"))}
    reasoning_effort = os.environ.get("LLM_REASONING_EFFORT", "").strip().lower()
    if reasoning_effort and not is_ollama_endpoint(base_url):
        # Hosted reasoning models (for example Groq openai/gpt-oss-*) count
        # hidden reasoning against max_tokens; "low" keeps replies complete.
        # Opt-in, because providers reject it for non-reasoning models.
        options["reasoning_effort"] = reasoning_effort
    if is_ollama_endpoint(base_url):
        options["extra_body"] = {
            "think": os.environ.get("LLM_THINK", "false").lower() in {"1", "true", "yes"},
            "keep_alive": os.environ.get("LLM_KEEP_ALIVE", "15m"),
        }
    return options


def compact_tool_payload(name: str, payload: Any) -> Any:
    """Keep bulky waveform samples out of the model's conversation history."""
    if name == "scope_waveform" and isinstance(payload, dict):
        return {key: value for key, value in payload.items() if key not in {"time_s", "voltage_v"}}
    if name in {"run_iv_sweep", "run_freq_sweep"} and isinstance(payload, dict):
        data = payload.get("data", payload)
        points = data.get("points") if isinstance(data, dict) else None
        if isinstance(points, list):
            def short(value: Any) -> Any:
                return float(f"{value:.4g}") if isinstance(value, float) else value
            keys = (("set_v", "device_v", "current_a", "regulation") if name == "run_iv_sweep"
                    else ("freq_hz", "vin_vpp", "vout_vpp", "gain_db", "phase_deg"))
            compact = {key: value for key, value in payload.items() if key not in {"data", "points"}}
            compact_data = {key: value for key, value in data.items() if key != "points"}
            compact_data["columns"] = list(keys)
            compact_data["rows"] = [[short(point.get(key)) for key in keys] for point in points]
            if "data" in payload:
                compact["data"] = compact_data
                return compact
            return {**compact, **compact_data}
    return payload


def _safe_read_batch(calls: list[Any]) -> bool:
    """Allow parallel dispatch only for independently validated read-only calls."""
    from safety.validator import SafetyRefusalError, SafetyValidator

    readonly = {"scope_measure", "scope_waveform", "scope_screenshot", "bench_status"}
    if not calls or any(call.function.name not in readonly for call in calls):
        return False
    validator = SafetyValidator()
    try:
        for call in calls:
            args = json.loads(call.function.arguments or "{}")
            if call.function.name == "scope_measure":
                validator.validate_measure(args["channel"], args["quantity"])
            elif call.function.name == "scope_waveform":
                validator.validate_waveform(args["channel"], args.get("points", 1000))
    except (SafetyRefusalError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return False
    return True


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if hasattr(value, "model_dump"):
        return value.model_dump(by_alias=True, exclude_none=True)
    if hasattr(value, "dict"):
        return value.dict(by_alias=True, exclude_none=True)
    return dict(value)


def _sanitize_tool_schema(schema: Any) -> dict[str, Any]:
    """Keep LLM parameter schemas to plain JSON Schema objects and primitives."""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}, "additionalProperties": False}
    definitions = schema.get("$defs", schema.get("definitions", {}))

    def resolve_ref(ref: str) -> Any:
        key = ref.rsplit("/", 1)[-1]
        return definitions.get(key, {}) if isinstance(definitions, dict) else {}

    def clean(node: Any, resolving: frozenset[str] = frozenset()) -> dict[str, Any]:
        if not isinstance(node, dict):
            return {}
        if isinstance(node.get("$ref"), str):
            ref = node["$ref"]
            if ref in resolving:
                return {}
            return clean(resolve_ref(ref), resolving | {ref})

        variants = node.get("anyOf", node.get("oneOf"))
        if isinstance(variants, list):
            alternatives = [clean(item, resolving) for item in variants]
            alternatives = [item for item in alternatives if item.get("type") != "null"]
            if not alternatives:
                alternatives = [{"type": "string"}]
            first = alternatives[0]
            if len(alternatives) > 1 and all(item.get("type") == first.get("type") for item in alternatives):
                enums = [value for item in alternatives for value in item.get("enum", [])]
                if enums:
                    first = {**first, "enum": list(dict.fromkeys(enums))}
            base = {key: value for key, value in node.items() if key not in {"anyOf", "oneOf"}}
            return {**clean(base, resolving), **first}

        if isinstance(node.get("allOf"), list):
            merged: dict[str, Any] = {}
            for item in node["allOf"]:
                merged.update(clean(item, resolving))
            merged.update(clean({key: value for key, value in node.items() if key != "allOf"}, resolving))
            return merged

        allowed = {
            "type", "description", "default", "enum", "minimum", "maximum",
            "exclusiveMinimum", "exclusiveMaximum", "minLength", "maxLength",
            "pattern", "format", "items", "properties", "required", "additionalProperties",
        }
        if "const" in node:
            result = {"enum": [node["const"]]}
        else:
            result = {key: value for key, value in node.items() if key in allowed and key not in {"properties", "items"}}
        if isinstance(node.get("properties"), dict):
            result["properties"] = {key: clean(value, resolving) for key, value in node["properties"].items()}
        if isinstance(node.get("items"), dict):
            result["items"] = clean(node["items"], resolving)
        if result.get("type") == "object" or "properties" in result:
            result["type"] = "object"
            result["additionalProperties"] = False
        return result

    root = clean(schema)
    root.setdefault("type", "object")
    root.setdefault("properties", {})
    root["additionalProperties"] = False
    return root


_TOOL_ARGUMENT_SHAPES: dict[str, tuple[set[str], set[str]]] = {
    "matrix_command": ({"command"}, {"command"}),
    "scope_measure": ({"channel", "quantity"}, {"channel", "quantity"}),
    "scope_set_trigger": ({"channel", "level_v", "slope", "sweep"}, {"channel", "level_v"}),
}


MATRIX_REQUEST = re.compile(r"\b(?:matrix|arduino|mega\s*2560|relay(?:s)?|K(?:1[0-6]|[1-9])|ALLOFF|PING)\b"
                            r"|\b(?:ID|STATE)\?|\b(?:SET\s+\d+\s+[01]|SLOT\s+\d+)\b", re.I)


def matrix_command_authorized(command: Any, prompt: str) -> bool:
    """Allow matrix writes only when the current user names the exact change."""
    if not isinstance(command, str):
        return False
    try:
        validate_matrix(command)
    except ValueError:
        return False
    if command in MATRIX_READ_COMMANDS:
        return bool(MATRIX_REQUEST.search(prompt))
    if re.search(r"\b(?:do not|don't|never|without)\b", prompt, re.I):
        return False
    if re.match(r"\s*(?:what|why|how|would|will|should|could i|can i|if)\b", prompt, re.I):
        return False
    if re.fullmatch(rf"\s*`?{re.escape(command)}`?[.!]?\s*", prompt, re.I):
        return True
    # Require an execution verb near the protocol command. An explanatory
    # question quoting a relay command must not authorize switching it.
    explicit = rf"\b(?:send|run|execute|try|issue)\s+(?:(?:the\s+)?command\s+)?`?{re.escape(command)}(?![\w?])"
    if re.search(explicit, prompt, re.I):
        return True
    if command == "ALLOFF":
        return bool(re.search(r"\b(?:open|turn off|switch off|disable)\s+(?:all|every)\s+(?:matrix\s+)?relays?\b", prompt, re.I))
    if command.startswith("SLOT "):
        return bool(re.search(rf"\bselect\s+(?:matrix\s+)?slot\s+{command[5:]}\b", prompt, re.I))
    _, relay, enabled = command.split()
    action = r"(?:turn on|switch on|enable|close)" if enabled == "1" else r"(?:turn off|switch off|disable|open)"
    return bool(re.search(rf"\b{action}\s+(?:the\s+)?(?:matrix\s+)?(?:relay\s+)?K{relay}\b", prompt, re.I))


def validate_tool_argument_shape(name: str, arguments: Any) -> str | None:
    """Reject mixed or incomplete scope tool arguments before they reach MCP."""
    if not isinstance(arguments, dict):
        return "Tool arguments must be a JSON object."
    shape = _TOOL_ARGUMENT_SHAPES.get(name)
    if shape is None:
        return None
    allowed, required = shape
    unexpected = sorted(set(arguments) - allowed)
    missing = sorted(required - set(arguments))
    details = []
    if unexpected:
        details.append(f"unexpected argument(s): {', '.join(unexpected)}")
    if missing:
        details.append(f"missing required argument(s): {', '.join(missing)}")
    return f"Invalid {name} arguments ({'; '.join(details)}). Expected only: {', '.join(sorted(allowed))}." if details else None


def mcp_tool_to_openai(tool: Any) -> dict[str, Any]:
    """Convert an MCP Tool's input schema to Chat Completions function format."""
    item = _as_dict(tool)
    return {
        "type": "function",
        "function": {
            "name": item.get("name", getattr(tool, "name", None)),
            "description": item.get("description", getattr(tool, "description", "")) or "",
            "parameters": _sanitize_tool_schema(
                item.get("inputSchema", item.get("input_schema", item.get("parameters", {})))
            ),
        },
    }


def verify_report_citations(report: str, executed_call_ids: set[int]) -> tuple[bool, str]:
    """Ensure at least one citation exists and every citation refers to this run."""
    cited = [int(value) for value in re.findall(r"\[call_id:\s*(\d+)\]", report)]
    if not cited:
        return False, "No [call_id: N] citations were found."
    invalid = sorted(set(cited) - executed_call_ids)
    if invalid:
        return False, f"Citations do not belong to this session: {invalid}; executed IDs: {sorted(executed_call_ids)}"
    missing = sorted(executed_call_ids - set(cited))
    if missing:
        return False, f"Executed call IDs are missing citations: {missing}."
    return True, f"Validated {len(set(cited))} distinct citation(s) against {len(executed_call_ids)} executed tool call(s)."


def normalize_report_citations(report: str) -> str:
    """Normalize a model's parenthesized call_id labels to the required syntax."""
    return re.sub(r"\(\s*call_id:\s*(\d+)\s*\)", r"[call_id: \1]", report, flags=re.IGNORECASE)


def ensure_all_call_ids_cited(report: str, executed_call_ids: set[int]) -> str:
    """Append a compact, complete citation footer when a report omits any call."""
    report = normalize_report_citations(report).rstrip()
    cited = {int(value) for value in re.findall(r"\[call_id:\s*(\d+)\]", report)}
    if executed_call_ids - cited:
        footer = "Executed calls: " + " ".join(
            f"[call_id: {call_id}]" for call_id in sorted(executed_call_ids)
        )
        return f"{report}\n\n{footer}" if report else footer
    return report


def _tool_result_payload(result: Any) -> Any:
    structured = getattr(result, "structuredContent", None)
    if structured is None:
        structured = getattr(result, "structured_content", None)
    if structured is not None:
        if isinstance(structured, dict):
            return structured
        return {"status": "error", "reason": f"MCP tool returned non-object structured content: {structured!r}"}
    content = getattr(result, "content", [])
    texts = [getattr(block, "text", "") for block in content if getattr(block, "text", None)]
    combined = "\n".join(texts).strip()
    if combined:
        try:
            decoded = json.loads(combined)
        except json.JSONDecodeError:
            decoded = None
        if isinstance(decoded, dict):
            return decoded
        if decoded is not None:
            return {"status": "error", "reason": f"MCP tool returned non-object JSON: {decoded!r}"}
        return {"status": "error", "reason": combined}
    if getattr(result, "isError", getattr(result, "is_error", False)):
        return {"status": "error", "reason": "MCP tool reported an error without diagnostic text."}
    return {"status": "error", "reason": "MCP tool returned no structured content or text."}


def _tool_call_id(payload: Any) -> int | None:
    if isinstance(payload, dict) and "call_id" in payload:
        try:
            return int(payload["call_id"])
        except (TypeError, ValueError):
            return None
    return None


async def run_agent(
    backend: str,
    model: str,
    task: str,
    base_url: str | None = None,
    api_key: str | None = None,
) -> tuple[str, bool, str, list[str]]:
    """Run a bounded MCP tool loop and return report, citation result, details, tools."""
    base_url = base_url or os.environ.get("LLM_BASE_URL", "http://localhost:11434/v1")
    api_key = api_key or os.environ.get("LLM_API_KEY", "ollama")
    client = AsyncOpenAI(base_url=base_url, api_key=api_key, max_retries=0)
    request_options = llm_request_options(base_url)
    env = os.environ.copy()
    env["BENCH_MCP_SOURCE"] = "llm"
    server_command = [sys.executable, "-m", "server.mcp_server", "--backend", backend]
    server = StdioServerParameters(
        command=server_command[0], args=server_command[1:], cwd=PROJECT_ROOT,
        env=env,
    )
    executed_call_ids: set[int] = set()
    tool_names: list[str] = []
    messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
    report = ""
    stop_reason: str | None = None

    try:
        async with stdio_client(server) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                mcp_tools = (await session.list_tools()).tools
                names = {tool.name for tool in mcp_tools}
                if names != EXPECTED_TOOLS:
                    raise RuntimeError(f"Unexpected MCP tool set: {sorted(names)}")
                tools = [mcp_tool_to_openai(tool) for tool in mcp_tools]
                status_payload = _tool_result_payload(await session.call_tool("bench_status", {}))
                status_call_id = _tool_call_id(status_payload)
                if status_call_id is not None:
                    executed_call_ids.add(status_call_id)
                tool_names.append("bench_status")
                print("TOOL: bench_status", flush=True)
                messages.append({"role": "system", "content": "Session bench_status result (already executed): " + json.dumps(status_payload, ensure_ascii=False, default=str)})
                messages.append({"role": "user", "content": task})
                scope_acquire_attempted = False

                while True:
                    completion = await create_chat_completion_with_retry(
                        client,
                        model=model,
                        messages=messages,
                        tools=tools if stop_reason is None else None,
                        tool_choice="auto" if stop_reason is None else None,
                        parallel_tool_calls=True,
                        **request_options,
                    )
                    message = completion.choices[0].message
                    if not message.tool_calls:
                        report = message.content or "The model returned an empty report."
                        break

                    messages.append(message.model_dump(exclude_none=True))
                    calls = list(message.tool_calls)
                    if len(tool_names) + len(calls) > MAX_TOOL_CALLS:
                        calls = calls[:max(0, MAX_TOOL_CALLS - len(tool_names))]
                        stop_reason = "Tool-call safety cap reached."
                    parallel = _safe_read_batch(calls)

                    async def dispatch(tool_call: Any) -> tuple[Any, Any, str, dict[str, Any]]:
                        nonlocal scope_acquire_attempted
                        name = tool_call.function.name
                        try:
                            arguments = json.loads(tool_call.function.arguments or "{}")
                        except json.JSONDecodeError as exc:
                            return tool_call, {"status": "error", "reason": f"Invalid tool arguments: {exc}"}, name, {}
                        if name not in EXPECTED_TOOLS:
                            return tool_call, {"status": "error", "reason": "Tool is not registered."}, name, arguments
                        shape_error = validate_tool_argument_shape(name, arguments)
                        if shape_error:
                            return tool_call, {"status": "error", "reason": shape_error}, name, arguments
                        if name == "matrix_command" and not matrix_command_authorized(arguments["command"], task):
                            return tool_call, {"status": "refused", "reason": "This matrix command was not explicitly requested."}, name, arguments
                        if name == "scope_acquire":
                            if scope_acquire_attempted:
                                return tool_call, {"status": "refused", "reason":
                                    "scope_acquire was already called in this turn; use scope_measure or instrument state tools to read values."}, name, arguments
                            scope_acquire_attempted = True
                        result = await session.call_tool(name, arguments)
                        return tool_call, _tool_result_payload(result), name, arguments

                    if parallel:
                        dispatched = await asyncio.gather(*(dispatch(call) for call in calls))
                    else:
                        dispatched = []
                        for call in calls:
                            dispatched.append(await dispatch(call))
                            payload = dispatched[-1][1]
                            if isinstance(payload, dict) and payload.get("status") == "error":
                                break

                    for tool_call, payload, name, arguments in dispatched:
                        if len(tool_names) >= MAX_TOOL_CALLS:
                            stop_reason = "Tool-call safety cap reached."
                            break
                        tool_names.append(name)
                        call_id = _tool_call_id(payload)
                        if call_id is not None:
                            executed_call_ids.add(call_id)
                        print(f"TOOL: {name}" , flush=True)
                        messages.append({
                            "role": "tool",
                            "tool_call_id": tool_call.id,
                            "content": json.dumps(compact_tool_payload(name, payload), ensure_ascii=False, default=str),
                        })
                        if isinstance(payload, dict) and payload.get("status") == "error":
                            stop_reason = f"Stopped after {name} failed: {payload.get('reason', 'unspecified tool error')}. No automatic recovery was attempted."
                            break
                    if stop_reason:
                        cited = sorted(executed_call_ids)
                        citation = f" [call_id: {cited[-1]}]" if cited else ""
                        report = f"Run stopped safely: {stop_reason}{citation}"
                        break

        report = ensure_all_call_ids_cited(report, executed_call_ids)
        valid, details = verify_report_citations(report, executed_call_ids)
        print("\nFINAL REPORT\n" + report)
        print(f"TOOLS EXECUTED: {', '.join(tool_names)}")
        print(f"CITATION CHECK: {'PASS' if valid else 'FAIL'} — {details}")
        return report, valid, details, tool_names
    finally:
        await client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a local LLM against BenchBridge MCP tools")
    parser.add_argument("--backend", choices=("sim", "hardware"), default="sim")
    parser.add_argument("--model", default=os.environ.get("LLM_MODEL", "qwen3:8b"))
    parser.add_argument("--task", default="Characterise the signal on CH1, capture a screenshot, and report measurements with citations.")
    parser.add_argument("--base-url", default=os.environ.get("LLM_BASE_URL", "http://localhost:11434/v1"))
    parser.add_argument("--api-key", default=os.environ.get("LLM_API_KEY", "ollama"))
    args = parser.parse_args()
    _, passed, _, _ = asyncio.run(run_agent(args.backend, args.model, args.task, args.base_url, args.api_key))
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
