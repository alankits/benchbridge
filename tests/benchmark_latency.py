"""Profile one real BenchBridge chat turn in simulator or hardware mode."""

import argparse
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import time
import sys
from urllib.request import urlopen


PROMPT = "Characterise CH1 and take a screenshot"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def ollama_loaded_models() -> list[str] | None:
    base_url = os.environ.get("LLM_BASE_URL", "http://localhost:11434/v1")
    tags_url = base_url.removesuffix("/v1") + "/api/ps"
    try:
        with urlopen(tags_url, timeout=2) as response:
            payload = json.loads(response.read())
        return [str(model.get("name", model.get("model", ""))) for model in payload.get("models", [])]
    except Exception:
        return None


def get_field(value: object, name: str, default: object = None) -> object:
    if value is None:
        return default
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hardware", action="store_true")
    parser.add_argument("--model", default=os.environ.get("LLM_MODEL", "qwen3:8b"))
    args = parser.parse_args()

    os.environ["BENCH_BACKEND"] = "hardware" if args.hardware else "sim"
    os.environ["LLM_MODEL"] = args.model
    # Keep benchmark DB records isolated while retaining normal MCP and tool behavior.
    temp = tempfile.TemporaryDirectory(prefix="benchbridge-latency-")
    os.environ["BENCH_DB_PATH"] = str(Path(temp.name) / "bench.db")

    from web.api import Runtime

    runtime = Runtime()
    ollama_before = ollama_loaded_models()
    llm_timings: list[dict[str, object]] = []
    tool_timings: list[dict[str, object]] = []
    started = time.perf_counter()
    runtime_started = time.perf_counter()
    try:
        await runtime.start()
        startup_ms = (time.perf_counter() - runtime_started) * 1000

        assert runtime.client is not None and runtime.session is not None
        completions = runtime.client.chat.completions
        original_create = completions.create

        async def measured_create(*call_args: object, **kwargs: object) -> object:
            call_started = time.perf_counter()
            response = await original_create(*call_args, **kwargs)
            elapsed_ms = (time.perf_counter() - call_started) * 1000
            usage = get_field(response, "usage")
            completion_details = get_field(usage, "completion_tokens_details")
            message = get_field((get_field(response, "choices", []) or [None])[0], "message")
            reasoning = get_field(completion_details, "reasoning_tokens")
            if reasoning is None:
                reasoning = get_field(message, "reasoning_tokens")
            if reasoning is None:
                reasoning = get_field(message, "reasoning_content")
            if isinstance(reasoning, str):
                reasoning = len(reasoning.split())
            llm_timings.append({
                "elapsed_ms": elapsed_ms,
                "prompt_tokens": get_field(usage, "prompt_tokens"),
                "completion_tokens": get_field(usage, "completion_tokens"),
                "reasoning_tokens": reasoning,
                "total_tokens": get_field(usage, "total_tokens"),
            })
            return response

        completions.create = measured_create  # type: ignore[method-assign]
        session = runtime.session
        original_call_tool = session.call_tool

        async def measured_call_tool(name: str, arguments: dict[str, object], *call_args: object, **kwargs: object) -> object:
            call_started = time.perf_counter()
            result = await original_call_tool(name, arguments, *call_args, **kwargs)
            elapsed_ms = (time.perf_counter() - call_started) * 1000
            structured = get_field(result, "structuredContent", get_field(result, "structured_content", {}))
            tool_timings.append({
                "tool": name,
                "elapsed_ms": elapsed_ms,
                "status": get_field(structured, "status", "unknown"),
                "call_id": get_field(structured, "call_id"),
            })
            return result

        session.call_tool = measured_call_tool  # type: ignore[method-assign]
        same_session = id(runtime.session)
        chat_started = time.perf_counter()
        response = await runtime.chat(PROMPT)
        chat_ms = (time.perf_counter() - chat_started) * 1000
        ollama_after = ollama_loaded_models()
        total_ms = (time.perf_counter() - started) * 1000

        print(f"Benchmark UTC: {datetime.now(timezone.utc).isoformat()}")
        print(f"Backend/model: {os.environ['BENCH_BACKEND']} / {args.model}")
        print(f"Prompt: {PROMPT!r}")
        print(f"Runtime + MCP/PyVISA startup: {startup_ms:.1f} ms")
        print(f"Chat wall-clock: {chat_ms:.1f} ms")
        print(f"Total wall-clock (startup + chat): {total_ms:.1f} ms")
        print(f"LLM round-trips: {len(llm_timings)}")
        for index, timing in enumerate(llm_timings, start=1):
            print(
                f"  LLM {index}: {timing['elapsed_ms']:.1f} ms; "
                f"prompt={timing['prompt_tokens']}; completion={timing['completion_tokens']}; "
                f"reasoning={timing['reasoning_tokens']}; total={timing['total_tokens']} tokens"
            )
        print(f"MCP tool calls: {len(tool_timings)}")
        for timing in tool_timings:
            print(
                f"  {timing['tool']} [call_id={timing['call_id']}]: "
                f"{timing['elapsed_ms']:.1f} ms; status={timing['status']}"
            )
        print("Cold-start observations:")
        print(f"  MCP server: started once at app runtime startup; same MCP session through chat={id(runtime.session) == same_session}")
        print(f"  PyVISA: {'one connection opened at MCP startup and reused' if args.hardware else 'not used in sim mode'}")
        print(f"  Ollama model loaded before turn: {ollama_before is not None and any(args.model in name for name in ollama_before)}")
        print(f"  Ollama model loaded after turn: {ollama_after is not None and any(args.model in name for name in ollama_after)}")
        print(f"  Ollama cold load during this benchmark: {ollama_before is not None and args.model not in ollama_before and ollama_after is not None and args.model in ollama_after}")
        print(f"Citation check: {response['citation_check']['passed']} — {response['citation_check']['details']}")
    finally:
        await runtime.close()
        temp.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
