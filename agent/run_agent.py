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
from openai import AsyncOpenAI, RateLimitError
from agent.config import load_project_env

load_project_env()

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MAX_TOOL_CALLS = 10
MAX_CONSECUTIVE_REFUSALS = 3
EXPECTED_TOOLS = {
    "bench_status", "scope_read_state", "scope_measure", "scope_clear_measurements", "scope_screenshot", "scope_waveform", "log_note",
    "scope_autoscale", "scope_set_timebase", "scope_set_channel", "scope_set_trigger", "scope_wgen", "scope_acquire",
    "scope_default_setup", "scope_clear_display", "scope_set_horizontal_position",
    "scope_set_acquisition_type", "scope_set_trigger_sweep", "scope_force_trigger", "scope_math",
    "scope_fft", "scope_cursors", "scope_setup_slot", "bench_devices",
    "psu_configure", "psu_output", "psu_measure", "dmm_configure", "dmm_read",
}

SYSTEM_PROMPT = """You are an electronics bench characterization agent.
Use the supplied session bench_status result as your initial instrument and
safety check; call bench_status only when the user explicitly asks to refresh it.
Capture a screenshot as evidence. In the final response, cite EVERY tool call
made during the current user request, including action confirmations such as scope_wgen and
scope_set_timebase. Put [call_id: N] beside each associated result/action. Never
omit an executed call ID, invent measurements, or invent call identifiers. Do not assume
numeric operating limits; use bench_status and tool refusals to learn what is
allowed. Cite only call IDs actually returned by tools, and mention a tool action
in the report only if that tool was actually called. Keep the final report concise
and distinguish measurements from observations. Do not enable Gen Out unless the
user explicitly asks for generated output. Batch independent read-only measurements
and screenshot requests in the same tool-call turn. For characterization, request
frequency, vpp, vrms, and mean together. Avoid repeated measurements unless asked.
Discover instruments with bench_devices before calling PSU or DMM tools. Use their
device_id exactly as returned; never assume a configured PSU output is safe to enable.
Control enums: function is SIN, SQU, RAMP, or DC; coupling is DC or AC; slope is
POS, NEG, or EITH. Acquisition types are NORM, PEAK, AVER, or HRES; trigger
sweep is AUTO or NORM; math operations are ADD, SUBT, or MULT. Before finalizing,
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
    """Retry provider rate limits twice with bounded exponential backoff."""
    for attempt in range(len(retry_delays) + 1):
        try:
            return await client.chat.completions.create(**kwargs)
        except RateLimitError:
            if attempt >= len(retry_delays):
                raise
            await sleep(retry_delays[attempt])
    raise AssertionError("unreachable")


def llm_request_options(base_url: str) -> dict[str, Any]:
    """Use low-latency Ollama options on Ollama endpoints only."""
    options: dict[str, Any] = {"temperature": float(os.environ.get("LLM_TEMPERATURE", "0.1"))}
    host = (urlparse(base_url).hostname or "").lower()
    if host in {"localhost", "127.0.0.1", "::1"}:
        options["extra_body"] = {
            "think": os.environ.get("LLM_THINK", "false").lower() in {"1", "true", "yes"},
            "keep_alive": os.environ.get("LLM_KEEP_ALIVE", "15m"),
        }
    return options


def compact_tool_payload(name: str, payload: Any) -> Any:
    """Keep bulky waveform samples out of the model's conversation history."""
    if name == "scope_waveform" and isinstance(payload, dict):
        return {key: value for key, value in payload.items() if key not in {"time_s", "voltage_v"}}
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


def mcp_tool_to_openai(tool: Any) -> dict[str, Any]:
    """Convert an MCP Tool's input schema to Chat Completions function format."""
    item = _as_dict(tool)
    return {
        "type": "function",
        "function": {
            "name": item.get("name", getattr(tool, "name", None)),
            "description": item.get("description", getattr(tool, "description", "")) or "",
            "parameters": item.get("inputSchema", item.get("input_schema", {})),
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
        return structured
    content = getattr(result, "content", [])
    texts = [getattr(block, "text", "") for block in content if getattr(block, "text", None)]
    if len(texts) == 1:
        try:
            return json.loads(texts[0])
        except json.JSONDecodeError:
            return texts[0]
    return texts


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
                consecutive_refusals = 0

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
                        name = tool_call.function.name
                        try:
                            arguments = json.loads(tool_call.function.arguments or "{}")
                        except json.JSONDecodeError as exc:
                            return tool_call, {"status": "error", "reason": f"Invalid tool arguments: {exc}"}, name, {}
                        if name not in EXPECTED_TOOLS:
                            return tool_call, {"status": "error", "reason": "Tool is not registered."}, name, arguments
                        result = await session.call_tool(name, arguments)
                        return tool_call, _tool_result_payload(result), name, arguments

                    if parallel:
                        dispatched = await asyncio.gather(*(dispatch(call) for call in calls))
                    else:
                        dispatched = []
                        batch_refusals = consecutive_refusals
                        for call in calls:
                            dispatched.append(await dispatch(call))
                            payload = dispatched[-1][1]
                            if isinstance(payload, dict) and payload.get("status") == "refused":
                                batch_refusals += 1
                                if batch_refusals >= MAX_CONSECUTIVE_REFUSALS:
                                    break
                            else:
                                batch_refusals = 0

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
                        if isinstance(payload, dict) and payload.get("status") == "refused":
                            consecutive_refusals += 1
                            if consecutive_refusals >= MAX_CONSECUTIVE_REFUSALS:
                                stop_reason = "Aborted after consecutive safety refusals."
                                break
                        elif not parallel:
                            consecutive_refusals = 0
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
