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
import time
from types import SimpleNamespace
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect, Query
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from openai import APIConnectionError, APIStatusError, AsyncOpenAI, RateLimitError
from pydantic import BaseModel, Field
from data import DataStore
from drivers.broker import InstrumentBroker, normalize_device_id
from drivers.factory import create_device_driver, device_resource, load_inventory
from drivers.matrix import IDENTITY as MATRIX_IDENTITY, READ_COMMANDS as MATRIX_READ_COMMANDS, matrix_device_config
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from agent.config import load_project_env
from safety import SafetyValidator, normalize_fgen_load
from web.auth import COOKIE_NAME, Auth, LoginError

load_project_env()

from agent.run_agent import (
    EXPECTED_TOOLS,
    MAX_TOOL_CALLS,
    MATRIX_REQUEST,
    SYSTEM_PROMPT,
    compact_tool_payload,
    create_chat_completion_with_retry,
    llm_request_options,
    _safe_read_batch,
    normalize_report_citations,
    _tool_call_id,
    _tool_result_payload,
    mcp_tool_to_openai,
    matrix_command_authorized,
    validate_tool_argument_shape,
    verify_report_citations,
)

ROOT = Path(__file__).resolve().parents[1]
SCREENSHOT_DIR = ROOT / "data" / "screenshots"
AUTH = Auth(token_path=ROOT / "data" / "api_token")
AUTH_CHECK_INTERVAL_S = 10.0
DB_PATH = Path(os.environ.get("BENCH_DB_PATH", str(ROOT / "data" / "bench.db"))).resolve()
BACKEND = os.environ.get("BENCH_BACKEND", "sim")
# Public demo (the simulator on the internet): never hardware, a simulated part
# to identify, the built portal served by this process, chat rate-limited.
PUBLIC_DEMO = os.environ.get("BENCH_PUBLIC_DEMO", "").strip().lower() in {"1", "true", "yes", "on"}
if PUBLIC_DEMO:
    if BACKEND != "sim":
        logging.warning("BENCH_PUBLIC_DEMO is on: ignoring BENCH_BACKEND=%s and using the simulator", BACKEND)
    BACKEND = "sim"
    os.environ["BENCH_BACKEND"] = "sim"
    os.environ.setdefault("BENCH_SIM_DUT", "mystery")
if BACKEND == "sim":
    # The simulated part is shared with the instrument process through this file.
    os.environ.setdefault("BENCH_SIM_STATE", str(ROOT / "data" / "sim_part.json"))
DEMO_CHATS_PER_WINDOW = int(os.environ.get("BENCH_DEMO_CHATS_PER_10MIN", "20"))
DEMO_CHATS_PER_HOUR_TOTAL = int(os.environ.get("BENCH_DEMO_CHATS_PER_HOUR", "300"))
FRONTEND_DIST = Path(os.environ.get("BENCH_FRONTEND_DIST", str(ROOT / "web" / "frontend" / "dist")))
# Runbook C: after this many safety refusals in one chat turn the agent must
# stop calling tools and report.
MAX_SAFETY_REFUSALS = 3
# Backstop: any kind of refusal, counted together. Ends a turn whose model keeps
# retrying refused calls (seen: 60+ "configure first" refusals in one turn).
MAX_TOTAL_REFUSALS = 8
DMM_RUN_INTERVAL_S = 1.0
MODEL = os.environ.get("LLM_MODEL", "qwen3:8b")
BASE_URL = os.environ.get("LLM_BASE_URL", "http://localhost:11434/v1")
API_KEY = os.environ.get("LLM_API_KEY", "ollama")
LLM_REQUEST_TIMEOUT_SECONDS = max(1.0, float(os.environ.get("LLM_REQUEST_TIMEOUT_SECONDS", "60")))
# Reply budget per model request. Reasoning models spend part of it on hidden
# reasoning, so they may need more than the 512 default to finish a report.
LLM_MAX_TOKENS = max(64, int(os.environ.get("LLM_MAX_TOKENS", "512")))
LLM_CHAT_TIMEOUT_SECONDS = max(
    LLM_REQUEST_TIMEOUT_SECONDS,
    float(os.environ.get("LLM_CHAT_TIMEOUT_SECONDS", "150")),
)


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


def _tools_for_chat_prompt(tools: list[dict[str, Any]], message: str) -> list[dict[str, Any]]:
    """Keep scope-only requests from paying for or triggering unrelated tools."""
    asks_scope = bool(re.search(r"\bscope\b|\boscilloscope\b|\bch\s*[1-4]\b|\bchannel\s*[1-4]\b|\bgen\s*out\b", message, re.I))
    asks_other_device = bool(MATRIX_REQUEST.search(message) or re.search(
        r"\b(?:psu|power\s+supply|fgen|function\s+generator|dmm|multimeter)\b", message, re.I))
    if not asks_scope or asks_other_device:
        return tools

    allowed = {
        # bench_devices stays available: the system prompt tells the model to
        # use it, and hosted providers (Groq) reject a call to a tool that was
        # not sent, failing the whole request.
        "bench_devices",
        "scope_read_state", "scope_measure", "scope_waveform", "scope_screenshot",
        "scope_autoscale", "scope_set_timebase", "scope_set_channel",
        "scope_set_trigger", "scope_set_horizontal_position",
    }
    if re.search(r"\b(?:run|stop|single)\b", message, re.I):
        allowed.add("scope_acquire")
    if re.search(r"\b(?:trigger|edge)\b", message, re.I):
        allowed.add("scope_set_trigger_sweep")
    if re.search(r"\bcursor", message, re.I):
        allowed.add("scope_cursors")
    if re.search(r"\b(?:default|factory)\s+(?:scope\s+)?setup\b", message, re.I):
        allowed.add("scope_default_setup")
    if re.search(r"\b(?:save|store|recall|load)\b.{0,50}\bsetup(?:\s+slot)?\b|\bsetup\s+slot\b", message, re.I):
        allowed.add("scope_setup_slot")
    if re.search(r"\b(?:gen\s*out|wavegen|waveform generator output|scope generator)\b", message, re.I):
        allowed.add("scope_wgen")
    # "Filter between scope CH1 and CH2" names only the scope, but the sweep
    # skill drives the generator too: offer it whenever its words are present.
    if _FREQ_SWEEP_WORDS.search(message):
        allowed.add("run_freq_sweep")
    return [tool for tool in tools if tool.get("function", {}).get("name") in allowed]


def _measurement_summary(message: str, calls: list[dict[str, Any]]) -> str:
    """Ground characterization reports in returned instrument values and call IDs."""
    if not re.search(r"\bcharacteri[sz]\w*|\bmeasure\w*|\bread\w*", message, re.I):
        return ""
    entries = []
    labels = {"vpp": "Vpp", "vrms": "Vrms", "frequency": "frequency", "mean": "mean", "duty_cycle": "duty cycle"}
    for call in calls:
        result = call.get("result")
        data = result.get("data") if isinstance(result, dict) else None
        if call.get("tool") != "scope_measure" or not isinstance(data, dict):
            continue
        quantity = str(data.get("quantity", "")).lower()
        if quantity not in labels:
            continue
        value = data.get("value")
        rendered = "No signal" if value is None else f"{value} {data.get('unit', '')}".strip()
        call_id = call.get("call_id")
        citation = f" [call_id: {call_id}]" if call_id is not None else ""
        entries.append(f"CH{data.get('channel', '?')} {labels[quantity]}: {rendered}{citation}")
    return "Measurements: " + "; ".join(entries) if entries else ""


_VALUE_WITH_UNIT = re.compile(
    # A leading minus belongs to the number ("-3 V"), but not in a range such as
    # "0-5 V", where the minus follows a digit.
    r"(?<![\w.])(?P<num>[-\u2212]?\d+(?:\.\d+)?)\s*(?P<unit>mvpp|vpp|mv|v|ma|ua|µa|μa|a|mhz|khz|hz)\b(?!\s*/)",
    re.IGNORECASE,
)
# Fields whose value must equal the single number the user typed for that
# instrument; vpp prefers values written as Vpp/mVpp.
_ENFORCED_FIELDS = {
    "psu_configure": {"voltage_v": ("voltage",), "current_limit_a": ("current",)},
    "fgen_configure": {"vpp": ("amplitude", "voltage"), "freq_hz": ("frequency",)},
    "scope_wgen": {"vpp": ("amplitude", "voltage"), "freq_hz": ("frequency",)},
}
_TOOL_FAMILY = {"psu_configure": "psu", "fgen_configure": "fgen", "scope_wgen": "wgen"}


def _typed_number(match: re.Match[str]) -> float:
    return float(match.group("num").replace("\u2212", "-"))


def _enforce_typed_values(name: str, args: dict[str, Any], message: str) -> None:
    """Use the exact value the user typed when a clause names one per field.

    Small models mis-scale units (50 mA -> 0.005, 500 Hz -> 500000). When the
    clauses about this instrument contain exactly one value of the field's
    kind, that SI value is applied. Ambiguous prompts are left unchanged.
    """
    fields = _ENFORCED_FIELDS.get(name)
    if not fields:
        return
    text = " ".join(clause for clause, _actionable in _device_clauses(message.lower(), _TOOL_FAMILY[name]))
    if not text:
        return
    by_kind: dict[str, list[float]] = {}
    for match in _VALUE_WITH_UNIT.finditer(text):
        unit = match.group("unit").lower()
        kind, scale = _UNIT_KIND[unit]
        if unit in {"vpp", "mvpp"}:
            by_kind.setdefault("amplitude", []).append(_typed_number(match) * scale)
        by_kind.setdefault(kind, []).append(_typed_number(match) * scale)
    if name in {"fgen_configure", "scope_wgen"} and re.search(r"\boffset\b", text):
        by_kind.pop("voltage", None)  # plain volts may be the offset, not the amplitude
    for field, kinds in fields.items():
        for kind in kinds:
            values = sorted(set(by_kind.get(kind, [])))
            if values:
                if len(values) == 1 and field in args:
                    args[field] = values[0]
                break
_UNIT_KIND = {
    "mvpp": ("voltage", 1e-3), "vpp": ("voltage", 1.0), "mv": ("voltage", 1e-3), "v": ("voltage", 1.0),
    "ma": ("current", 1e-3), "ua": ("current", 1e-6), "µa": ("current", 1e-6), "μa": ("current", 1e-6),
    "a": ("current", 1.0), "mhz": ("frequency", 1e6), "khz": ("frequency", 1e3), "hz": ("frequency", 1.0),
}
_FIELD_KIND = {
    "vpp": "voltage", "offset_v": "voltage", "voltage_v": "voltage", "ovp_level_v": "voltage",
    "current_limit_a": "current", "freq_hz": "frequency",
}
_UNIT_CHECKED_TOOLS = {"fgen_configure", "scope_wgen", "psu_configure", "psu_protection"}


def _requested_values(message: str) -> dict[str, list[tuple[float, float]]]:
    """Return explicit prompt values as {kind: [(number as typed, SI value)]}."""
    found: dict[str, list[tuple[float, float]]] = {}
    for match in _VALUE_WITH_UNIT.finditer(message):
        kind, scale = _UNIT_KIND[match.group("unit").lower()]
        raw = _typed_number(match)
        found.setdefault(kind, []).append((raw, raw * scale))
    return found


def _correct_unit_slips(name: str, args: dict[str, Any], requested: dict[str, list[tuple[float, float]]]) -> None:
    """Fix model arguments that copied a prompt number without its unit prefix.

    "200 mVpp" sent as vpp=200 or "2 kHz" sent as freq_hz=2 is replaced by the
    SI value the user typed. A value is only rewritten when it matches the
    typed number exactly and is not itself one of the requested SI values.
    """
    if name not in _UNIT_CHECKED_TOOLS:
        return
    for field, kind in _FIELD_KIND.items():
        value = args.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        candidates = requested.get(kind, [])
        if any(abs(float(value) - si) <= 1e-9 * max(1.0, abs(si)) for _raw, si in candidates):
            continue
        matches = {si for raw, si in candidates
                   if raw != si and abs(float(value) - raw) <= 1e-9 * max(1.0, abs(raw))}
        if len(matches) == 1:
            args[field] = matches.pop()


def _infer_output_state(message: str) -> bool | None:
    """Infer an on/off request when a model omits the required 'enabled' argument."""
    text = message.lower()
    wants_on = bool(re.search(r"\b(?:on|enable|enabled|start)\b", text))
    wants_off = bool(re.search(r"\b(?:off|disable|disabled|stop)\b", text))
    if wants_on == wants_off:
        return None
    return wants_on


_PROTECTION_WORDS = re.compile(r"\b(?:ovp|ocp|over-?\s*voltage|over-?\s*current|protection)\b", re.IGNORECASE)


def _grounded_summary(message: str, calls: list[dict[str, Any]]) -> list[str]:
    """Readings, refusals and device status taken directly from tool results."""
    lines: list[str] = []
    changes = _change_summary(calls)
    if changes:
        lines.append(changes)
    scope_line = _measurement_summary(message, calls)
    if scope_line:
        lines.append(scope_line)

    def latest(tool: str) -> dict[str, Any] | None:
        for call in reversed(calls):
            if call.get("tool") == tool and call.get("status") == "ok" and isinstance(call.get("result"), dict):
                return call
        return None

    def cite(call: dict[str, Any]) -> str:
        return f" [call_id: {call['call_id']}]" if call.get("call_id") is not None else ""

    psu_call = latest("psu_measure")
    if psu_call:
        data = psu_call["result"].get("data", psu_call["result"])
        if isinstance(data, dict) and data.get("measured_voltage_v") is not None:
            regulation = f" ({data['regulation']})" if data.get("regulation") else ""
            lines.append(f"PSU reading: {float(data['measured_voltage_v']):.4g} V, "
                         f"{float(data.get('measured_current_a') or 0.0):.4g} A{regulation}{cite(psu_call)}")
    dmm_call = latest("dmm_read")
    if dmm_call:
        data = dmm_call["result"].get("data", dmm_call["result"])
        if isinstance(data, dict) and data.get("value") is not None:
            lines.append(f"DMM reading ({data.get('function', '?')}): {float(data['value']):.6g} "
                         f"{data.get('unit', '')}".rstrip() + cite(dmm_call))
    devices_call = latest("bench_devices")
    if devices_call and re.search(r"\b(?:connected|instruments?|devices?|available|online)\b", message, re.IGNORECASE):
        devices = devices_call["result"].get("devices", [])
        rendered = [f"{item.get('model', item.get('device_id'))} ({item.get('device_id')}): "
                    f"{'connected' if item.get('connected') else 'offline'}"
                    for item in devices if isinstance(item, dict)]
        if rendered:
            lines.append("Instruments: " + "; ".join(rendered) + cite(devices_call))
    for call in calls:
        result = call.get("result")
        if call.get("status") != "refused" or not isinstance(result, dict) or result.get("duplicate"):
            continue
        reason = str(result.get("reason", ""))
        if reason.startswith("Control was blocked"):
            continue
        lines.append(f"Refused {call.get('tool')}: {reason}{cite(call)}")
    return lines


_OVERWRITE_GUARDED_TOOLS = {"psu_configure", "psu_protection", "fgen_configure", "scope_wgen"}


_DEVICE_MENTIONS = {
    "scope": re.compile(r"\b(?:scope|oscilloscope|timebase|trigger|gen\s*out|wave\s*gen)\b", re.IGNORECASE),
    "psu": re.compile(r"\b(?:psu|power\s+supply)\b", re.IGNORECASE),
    "fgen": re.compile(r"\b(?:fgen|function\s+generator|signal\s+generator)\b", re.IGNORECASE),
    "dmm": re.compile(r"\b(?:dmm|multimeter)\b", re.IGNORECASE),
}
_DEVICE_NAMES = {"scope": "oscilloscope", "psu": "power supply", "fgen": "function generator", "dmm": "multimeter"}


def _unhandled_devices(message: str, calls: list[dict[str, Any]]) -> list[str]:
    """Instruments named in the prompt that no tool call has touched this turn."""
    touched = {call.get("tool", "").split("_", 1)[0] for call in calls}
    return [device for device, pattern in _DEVICE_MENTIONS.items()
            if pattern.search(message) and device not in touched]


_SCOPE_QUANTITY_WORDS = {
    "vpp": r"\bvpp\b|peak[\s-]*to[\s-]*peak", "vrms": r"\bv?rms\b", "frequency": r"\bfreq\w*",
    "period": r"\bperiod\b", "mean": r"\bmean\b|\baverage\s+voltage\b", "max": r"\bmax\w*",
    "min": r"\bmin(?:imum)?\b", "duty_cycle": r"\bduty\b", "rise_time": r"\brise\b",
}


def _requested_reads(message: str, devices: list[str],
                     include_actionable: bool = False) -> list[tuple[str, dict[str, Any]]]:
    """Read-only calls the prompt asks for ("measure CH1 Vpp", "take a reading").

    By default only clauses that ask for nothing but readings are considered;
    include_actionable also covers "Set CH1 to 1 V/div and measure Vpp".
    """
    reads: list[tuple[str, dict[str, Any]]] = []
    for device in devices:
        clauses = _device_clauses(message.lower(), device)
        if not clauses or (not include_actionable and any(actionable for _clause, actionable in clauses)):
            continue
        text = " ".join(clause for clause, _actionable in clauses)
        if not re.search(_READ_WORDS, text):
            continue
        if device == "scope":
            channels = list(dict.fromkeys(int(ch) for ch in re.findall(r"\b(?:ch|channel)\s*([1-4])\b", text))) or [1]
            quantities = [quantity for quantity, pattern in _SCOPE_QUANTITY_WORDS.items() if re.search(pattern, text)]
            reads.extend(("scope_measure", {"channel": channel, "quantity": quantity})
                         for channel in channels for quantity in quantities)
        elif device == "psu":
            reads.append(("psu_measure", {"device_id": "psu"}))
        elif device == "dmm":
            reads.append(("dmm_read", {"device_id": "dmm"}))
        elif device == "fgen":
            reads.append(("fgen_state", {"device_id": "fgen"}))
    return reads


def _requested_scope_trigger(message: str) -> dict[str, Any]:
    """Explicit trigger settings: 'rising-edge trigger on CH1 at 0.5 V'.

    The trigger phrase may continue over comma-separated parts ("trigger to
    CH1, level 0.1 V, rising edge") until a part names another setting.
    """
    other_setting = re.compile(r"time\s*base|timebase|/\s*div|per\s+div|coupl|measure|read|\b(?:psu|power\s+supply|"
                               r"fgen|function\s+generator|dmm|multimeter)\b")
    for sentence in re.split(r"[;!?\n]+|\.(?!\d)", message.lower()):
        parts = sentence.split(",")
        start = next((index for index, part in enumerate(parts) if re.search(r"\btrigger\b", part)), None)
        if start is None:
            continue
        segment = parts[start]
        for part in parts[start + 1:]:
            if other_setting.search(part):
                break
            segment += "," + part
        found: dict[str, Any] = {}
        channel = re.search(r"\b(?:ch|channel)\s*([1-4])\b", segment)
        if channel:
            found["channel"] = int(channel.group(1))
        level = re.search(r"\b(?:at|level(?:\s+(?:of|to|at))?|to)\s*(-?\d+(?:\.\d+)?)\s*(mv|v)\b(?!\s*/)", segment)
        if level:
            found["level_v"] = float(level.group(1)) * (1e-3 if level.group(2) == "mv" else 1.0)
        if re.search(r"\b(?:rising|positive|pos)\b", segment):
            found["slope"] = "POS"
        elif re.search(r"\b(?:falling|negative|neg)\b", segment):
            found["slope"] = "NEG"
        elif re.search(r"\b(?:either|both|any)[\s-]*edges?\b", segment):
            found["slope"] = "EITH"
        if found:
            return found
    return {}


_CHANNEL_MENTION = re.compile(r"\b(?:ch|channel)\s*([1-4])\b")
_STATE_BEFORE = re.compile(
    r"\b(?:(?:turn|switch|power|put)\s+(on|off)|(enable|activate|show|display|unhide|disable|deactivate|hide))\s+"
    r"(?:the\s+)?(?:(?:scope|oscilloscope)(?:'s)?\s+)?$"
)
_STATE_AROUND = re.compile(r"\b(?:turn|switch|set|put)\s+(?:the\s+)?$")
_STATE_AFTER = re.compile(r"^\s*(?:(?:of|on)\s+the\s+(?:scope|oscilloscope)\s+)?(?:to\s+)?(on|off|enabled?|disabled?)\b")
_ON_WORDS = {"on", "enable", "enabled", "activate", "show", "display", "unhide"}


def _requested_channel_states(message: str) -> dict[int, bool]:
    """Explicit scope channel on/off requests: 'turn on CH3', 'CH3 off', 'enable channel 2 and 4'.

    Only wording attached to a channel counts, so 'measure Vpp on CH1' or
    'trigger on CH1' is not a request to turn CH1 on; function-generator
    channels are excluded because only scope clauses are read.
    """
    states: dict[int, bool] = {}
    for clause, _actionable in _device_clauses(message.lower(), "scope"):
        previous_end, previous_state = None, None
        for match in _CHANNEL_MENTION.finditer(clause):
            channel = int(match.group(1))
            before, after = clause[:match.start()], clause[match.end():]
            state = None
            found = _STATE_BEFORE.search(before)
            if found:
                state = (found.group(1) or found.group(2)) in _ON_WORDS
            else:
                found_after = _STATE_AFTER.match(after)
                if found_after and (_STATE_AROUND.search(before) or not re.search(r"\b(?:measure|read|trigger)\b", before[-25:])):
                    state = found_after.group(1).startswith("on") or found_after.group(1).startswith("enable")
            if state is None and previous_state is not None and previous_end is not None \
                    and re.fullmatch(r"\s*(?:and|&|or)?\s*", clause[previous_end:match.start()]):
                state = previous_state  # "turn on CH3 and CH4"
            if state is not None:
                states[channel] = state
            previous_end, previous_state = match.end(), state
    return states


def _requested_channel_couplings(message: str) -> dict[int, str]:
    """Explicit 'CH1 ... DC coupling' requests."""
    couplings: dict[int, str] = {}
    for clause, _actionable in _device_clauses(message.lower(), "scope"):
        for match in re.finditer(r"\b(?:ch|channel)\s*([1-4])\b[^,;]*?\b(dc|ac)[\s-]*coupl", clause):
            couplings[int(match.group(1))] = match.group(2).upper()
    return couplings


def _requested_dmm_settings(message: str) -> dict[str, Any]:
    """Explicit DMM function and range from the clauses that name the DMM."""
    text = " ".join(clause for clause, _actionable in _device_clauses(message.lower(), "dmm"))
    found: dict[str, Any] = {}
    if re.search(r"\b(?:dc\s*v(?:olt(?:age|s)?)?|dcv)\b", text):
        found["function"] = "DCV"
    elif re.search(r"\b(?:resistance|ohms?|res)\b", text):
        found["function"] = "RES"
    value = re.search(r"\brange(?:_value)?\b\s*(?:of|to|=|:)?\s*(\d+(?:\.\d+)?)\s*(mv|v|kohm|mohm|ohm|k|m)?\b", text) \
        or re.search(r"\b(\d+(?:\.\d+)?)\s*(mv|v|kohm|mohm|ohm)\s+range\b", text)
    if value:
        scale = {"mv": 1e-3, "v": 1.0, "ohm": 1.0, "kohm": 1e3, "k": 1e3, "mohm": 1e6, "m": 1e6}.get(value.group(2) or "", 1.0)
        found["range_value"] = float(value.group(1)) * scale
    elif re.search(r"\bauto\s*-?\s*range\b", text):
        found["range_value"] = "AUTO"
    return found


def _single_si_values(text: str) -> dict[str, float]:
    """{kind: SI value} for each unit kind that appears with exactly one value."""
    by_kind: dict[str, set[float]] = {}
    for match in _VALUE_WITH_UNIT.finditer(text):
        unit = match.group("unit").lower()
        kind, scale = _UNIT_KIND[unit]
        if unit in {"vpp", "mvpp"}:
            kind = "amplitude"
        by_kind.setdefault(kind, set()).add(round(float(match.group("num")) * scale, 12))
    return {kind: values.pop() for kind, values in by_kind.items() if len(values) == 1}


def _requested_psu_settings(message: str) -> dict[str, float]:
    """Explicit PSU voltage and current limit from the clauses that name the PSU."""
    text = " ".join(clause for clause, _actionable in _device_clauses(message.lower(), "psu"))
    # An OVP threshold is not the output voltage.
    text = re.sub(r"\b(?:ovp|over[\s-]*voltage(?:\s+protection)?)\b\s*(?:level|threshold)?\s*"
                  r"(?:at|of|to|=|:)?\s*\d+(?:\.\d+)?\s*m?v\b", " ", text)
    values = _single_si_values(text)
    found: dict[str, float] = {}
    if "voltage" in values:
        found["voltage_v"] = values["voltage"]
    if "current" in values:
        found["current_limit_a"] = values["current"]
    return found


_FGEN_FUNCTION_WORDS = {"sine": "SIN", "sin": "SIN", "square": "SQU", "ramp": "RAMP", "pulse": "PULS",
                        "noise": "NOIS"}


def _requested_fgen_settings(message: str) -> dict[str, Any]:
    """Explicit function-generator settings from the clauses that name the generator."""
    text = " ".join(clause for clause, _actionable in _device_clauses(message.lower(), "fgen"))
    found: dict[str, Any] = {}
    function = re.search(r"\b(sine|sin|square|ramp|pulse|noise)\b", text)
    if function:
        found["function"] = _FGEN_FUNCTION_WORDS[function.group(1)]
    values = _single_si_values(text)
    if "frequency" in values:
        found["freq_hz"] = values["frequency"]
    if "amplitude" in values:
        found["vpp"] = values["amplitude"]
    offset = (re.search(r"(-?\d+(?:\.\d+)?)\s*(mv|v)\s+(?:dc\s+)?offset\b", text)
              or re.search(r"\boffset\s*(?:of|to|=|:|at)?\s*(-?\d+(?:\.\d+)?)\s*(mv|v)\b", text))
    if offset:
        found["offset_v"] = float(offset.group(1)) * (1e-3 if offset.group(2) == "mv" else 1.0)
    if re.search(r"\bhigh[\s-]*z\b|\bhi[\s-]*z\b|\bhigh[\s-]*impedance\b", text):
        found["load"] = "INF"
    elif re.search(r"\b50\s*(?:ohms?|Ω)", text):
        found["load"] = "50"
    if not ({"freq_hz", "vpp"} & found.keys()):
        return {}  # a bare "turn the generator on" requests no settings
    channel = re.search(r"\b(?:ch|channel)\s*([12])\b", text)
    if channel:
        found["channel"] = int(channel.group(1))
    return found


# "Ensure active source outputs are OFF", "turn off all outputs": every source,
# and only ever in the OFF direction.
# "Ensure other active sources are OFF": the same, with "sources" as the noun.
_ALL_SOURCES_OFF = re.compile(
    r"\b(?:all|every|each|any|active|other|source)\b[^.;,\n]{0,30}\b(?:outputs?|sources)\b[^.;,\n]{0,25}"
    r"\b(?:off|disabled?)\b"
    r"|\b(?:turn|switch|shut)\s+off\b[^.;,\n]{0,25}\b(?:all|every|active|other|source)\b[^.;,\n]{0,15}"
    r"\b(?:outputs?|sources)\b"
    r"|\bdisable\b[^.;,\n]{0,25}\b(?:all|every|active|other|source)\b[^.;,\n]{0,15}\b(?:outputs?|sources)\b"
    # "Turn everything off", "switch it all off", "turn off everything", "everything off".
    r"|\b(?:turn|switch|shut|put|set)\s+(?:it\s+)?(?:everything|all)\s+off\b"
    r"|\b(?:turn|switch|shut)\s+off\s+everything\b"
    r"|^\s*(?:please\s+)?(?:everything|all)\s+off\b",
    re.IGNORECASE | re.MULTILINE,
)


_ALL_OFF_WORDS = re.compile(
    r"\ball[\s_-]*off\b|\bemergency\s+stop\b|\bstop\s+(?:all\s+outputs|everything)\b"
    r"|\b(?:kill|cut)\s+(?:all\s+)?(?:the\s+)?(?:outputs?|power)\b",
    re.IGNORECASE,
)
_IV_SWEEP_WORDS = re.compile(
    r"\b(?:i[\s/-]?v|current[\s-]+voltage)\b.{0,25}\b(?:sweep|curve|characteristic|plot)"
    r"|\bidentify\b.{0,50}\b(?:part|component|device|unknown)\b|\bwhat\s+(?:part|component)\b"
    r"|\bsweep\b.{0,40}\b(?:psu|power\s+supply|supply\s+voltage)\b|\brun_iv_sweep\b",
    re.IGNORECASE,
)
_FREQ_SWEEP_WORDS = re.compile(
    r"\b(?:frequency|freq)[\s-]+(?:sweep|response)\b|\bbode\b|\bcut[\s-]?off\b|\bgain\s+and\s+phase\b"
    r"|\b(?:filter|network)\b.{0,50}\b(?:type|characteri[sz]\w*|response|fault|defect\w*)\b"
    r"|\bcharacteri[sz]\w*\b.{0,50}\b(?:filter|network)\b|\bsweep\b.{0,40}\b(?:generator|fgen|frequency|hz)\b"
    r"|\brun_freq_sweep\b",
    re.IGNORECASE,
)
_DMM_RUN_WORDS = r"\b(?:run\w*|start\w*|resume|continuous\w*|keep\s+reading|live\s+readings?)\b"
_DMM_STOP_WORDS = r"\b(?:stop\w*|pause\w*|halt\w*|freeze)\b"


_READING_TOOLS = {"scope_measure", "scope_waveform", "scope_screenshot", "scope_read_state", "scope_cursors_read",
                  "psu_measure", "psu_state", "dmm_read", "dmm_state", "fgen_state", "bench_devices", "bench_status"}


def _reading_key(name: str, args: dict[str, Any]) -> str | None:
    """Identity of a reading, ignoring incidental arguments such as point counts."""
    if name not in _READING_TOOLS:
        return None
    parts = [name, str(args.get("device_id", "")), str(args.get("channel", ""))]
    if name == "scope_measure":
        parts.append(str(args.get("quantity", "")).lower())
    return ":".join(parts)


def _ok_calls(calls: list[dict[str, Any]], tool: str) -> list[dict[str, Any]]:
    return [call for call in calls if call.get("tool") == tool and call.get("status") == "ok"]


def _ok_calls_any(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [call for call in calls if call.get("status") == "ok"
            and not (isinstance(call.get("result"), dict) and call["result"].get("duplicate"))]


_COMPANION_READ_TOOLS = frozenset({
    "scope_measure", "scope_screenshot", "scope_read_state", "scope_waveform",
    "psu_state", "psu_measure", "fgen_state", "dmm_state", "bench_devices", "bench_status",
})
_CHARACTERIZATION_QUANTITIES = ("frequency", "vpp", "vrms", "mean")
_STATUS_OVERVIEW = re.compile(
    r"\b(?:status|state|overview|health)\b.{0,60}\b(?:all|every|each|four|4|whole|entire)\b"
    r"|\b(?:all|every|each|four|4)\b.{0,40}\b(?:devices?|instruments?)\b.{0,40}\b(?:status|state)\b",
    re.IGNORECASE,
)


def _companion_reads(message: str, model_calls: list[tuple[str, dict[str, Any]]],
                     calls: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """Read-only calls to run alongside the model's own reads in the same step.

    Hosted models (for example Groq openai/gpt-oss-*) issue one tool call per
    request, so "characterise CH1" costs six model round trips and, on a
    tokens-per-minute plan, minutes of waiting. When the model starts a
    characterization or an all-device status check with a read, the readings
    it will ask for next are known: run them now so the next request can be the
    report. Only read-only tools are added, never while the model is changing
    anything, and each still passes authorization, validation, and the audit log.
    """
    if not model_calls or any(name not in _COMPANION_READ_TOOLS for name, _args in model_calls):
        return []
    done = {(call.get("tool"), json.dumps(call.get("args", {}), sort_keys=True)) for call in calls}
    planned = {(name, json.dumps(args, sort_keys=True)) for name, args in model_calls}
    extra: list[tuple[str, dict[str, Any]]] = []

    def add(name: str, args: dict[str, Any]) -> None:
        key = (name, json.dumps(args, sort_keys=True))
        if key not in done and key not in planned:
            planned.add(key)
            extra.append((name, args))

    if re.search(r"\bcharacteri[sz]\w*", message, re.IGNORECASE):
        channels: list[int] = []
        for name, args in model_calls:
            if name == "scope_measure" and isinstance(args.get("channel"), int) and args["channel"] not in channels:
                channels.append(args["channel"])
        for channel in channels:
            for quantity in _CHARACTERIZATION_QUANTITIES:
                add("scope_measure", {"channel": channel, "quantity": quantity})
        screenshot_taken = any(call.get("tool") == "scope_screenshot" for call in calls)
        if channels and not screenshot_taken and not any(name == "scope_screenshot" for name, _ in model_calls):
            add("scope_screenshot", {})
    if _STATUS_OVERVIEW.search(message):
        add("scope_read_state", {})
        add("psu_state", {"device_id": "psu"})
        add("fgen_state", {"device_id": "fgen", "channel": 1})
        add("dmm_state", {"device_id": "dmm"})
    return extra


def _missing_requested_calls(message: str, calls: list[dict[str, Any]],
                             unhandled: list[str], wgen_enabled: bool = False) -> list[tuple[str, dict[str, Any]]]:
    """Explicit, exactly-parsed requests the model has not carried out this turn."""
    missing: list[tuple[str, dict[str, Any]]] = []
    text = message.lower()
    # An enable refused only because its settings were not applied yet may be retried.
    calls = [call for call in calls
             if not (isinstance(call.get("result"), dict) and call["result"].get("configure_first"))]
    attempted = {(call.get("tool"), json.dumps(call.get("args", {}), sort_keys=True)) for call in calls}

    def add(tool: str, args: dict[str, Any]) -> None:
        if (tool, json.dumps(args, sort_keys=True)) not in attempted:
            missing.append((tool, args))

    # "Ensure source outputs are OFF first": only while nothing has been turned
    # on this turn, so a requested enable is never undone. The scope Gen Out is
    # only switched off when it is known to be on (its other settings are then
    # filled from the last known state).
    source_enabled = any(call.get("tool") in {"psu_output", "fgen_output", "scope_wgen"}
                         and call.get("args", {}).get("enabled") is True for call in _ok_calls_any(calls))
    if _ALL_SOURCES_OFF.search(text) and not source_enabled:
        for tool, args in (("psu_output", {"device_id": "psu", "enabled": False}),
                           ("fgen_output", {"device_id": "fgen", "enabled": False, "channel": 1}),
                           ("fgen_output", {"device_id": "fgen", "enabled": False, "channel": 2})):
            if not any(call["args"].get("enabled") is False
                       and call["args"].get("channel", 1) == args.get("channel", 1)
                       for call in _ok_calls(calls, tool)):
                add(tool, args)
        if wgen_enabled and not any(call["args"].get("enabled") is False for call in _ok_calls(calls, "scope_wgen")):
            add("scope_wgen", {"enabled": False})
    # "Turn off the PSU output" (one source off so another may go on).
    psu_off_queued = False
    if re.search(r"\b(?:turn|switch|put)\w*\s+off\s+(?:the\s+)?(?:psu|power\s+supply)\b"
                 r"|\b(?:turn|switch|put)\w*\s+(?:the\s+)?(?:psu|power\s+supply)(?:'s)?(?:\s+output)?\s+off\b"
                 r"|\b(?:disable|stop)\s+(?:the\s+)?(?:psu|power\s+supply)\b", text) and not any(
            call["args"].get("enabled") is False for call in _ok_calls(calls, "psu_output")):
        add("psu_output", {"device_id": "psu", "enabled": False})
        psu_off_queued = True
    # PSU and function-generator settings with exact values, before any enable.
    psu_settings = _requested_psu_settings(message)
    if psu_settings and not _ok_calls(calls, "psu_configure"):
        add("psu_configure", {"device_id": "psu", **psu_settings})
    fgen_settings = _requested_fgen_settings(message)
    if fgen_settings and not _ok_calls(calls, "fgen_configure"):
        add("fgen_configure", {"device_id": "fgen", "channel": 1, **fgen_settings})
    # Scope settings with exact values.
    timebase = _requested_scope_timebase_s(message)
    if timebase is not None and not _ok_calls(calls, "scope_set_timebase"):
        add("scope_set_timebase", {"scale_s": timebase})
    scope_clauses = " ".join(clause for clause, _actionable in _device_clauses(text, "scope"))
    for channel, scale in _requested_scope_channel_scales_v(message).items():
        if any(int(call["args"].get("channel", 0)) == channel for call in _ok_calls(calls, "scope_set_channel")):
            continue
        args: dict[str, Any] = {"channel": channel, "scale_v": scale}
        coupling = re.search(rf"\bch\s*{channel}\b[^.;]*?\b(dc|ac)\s+coupl", scope_clauses)
        if coupling:
            args["coupling"] = coupling.group(1).upper()
        add("scope_set_channel", args)
    trigger = _requested_scope_trigger(message)
    if trigger and "channel" in trigger and "level_v" in trigger and not _ok_calls(calls, "scope_set_trigger"):
        add("scope_set_trigger", {"channel": trigger["channel"], "level_v": trigger["level_v"],
                                  "slope": trigger.get("slope", "POS")})
    for channel, enabled in _requested_channel_states(message).items():
        if not any(int(call["args"].get("channel", 0)) == channel and call["args"].get("enabled") is enabled
                   for call in _ok_calls(calls, "scope_set_channel")):
            add("scope_set_channel", {"channel": channel, "enabled": enabled})
    for channel, coupling in _requested_channel_couplings(message).items():
        channel_calls = [call for call in _ok_calls(calls, "scope_set_channel")
                         if int(call["args"].get("channel", 0)) == channel]
        if channel_calls and not any(call["args"].get("coupling") == coupling for call in channel_calls):
            add("scope_set_channel", {**channel_calls[-1]["args"], "coupling": coupling})
    dmm_settings = _requested_dmm_settings(message)
    if dmm_settings.get("function") and not _ok_calls(calls, "dmm_configure"):
        add("dmm_configure", {"device_id": "dmm", **dmm_settings})
    # Function-generator output ON that was explicitly requested.
    if _user_requests_fgen_output_on(message) and not any(
            call["args"].get("enabled") is True for call in _ok_calls(calls, "fgen_output")):
        # Retry an enable refused only because the PSU was on, once the PSU off is queued.
        if not any(call.get("tool") == "fgen_output" and call.get("status") == "refused"
                   and not (psu_off_queued and "source output" in str((call.get("result") or {}).get("reason", "")))
                   for call in calls):
            fgen_text = " ".join(clause for clause, _actionable in _device_clauses(text, "fgen"))
            channel = re.search(r"\b(?:ch|channel)\s*([12])\b", fgen_text)
            enable = {"device_id": "fgen", "enabled": True, "channel": int(channel.group(1)) if channel else 1}
            if psu_off_queued:
                missing.append(("fgen_output", enable))   # retry after the PSU off, even if tried before
            else:
                add("fgen_output", enable)
    # Readings that were asked for but not taken.
    for tool, args in _requested_reads(message, ["scope", "psu", "dmm"], include_actionable=True):
        if tool == "scope_measure":
            if any(call["args"].get("channel") == args["channel"] and call["args"].get("quantity") == args["quantity"]
                   for call in _ok_calls(calls, "scope_measure")):
                continue
        elif _ok_calls(calls, tool):
            continue
        add(tool, args)
    # Untouched instruments whose clauses only ask for readings.
    for tool, args in _requested_reads(message, [device for device in unhandled if device == "fgen"]):
        add(tool, args)
    # A source turned on now makes any earlier scope/DMM readings stale: take
    # the requested readings again after the output is enabled.
    if any(tool in {"fgen_output", "psu_output", "scope_wgen"} and args.get("enabled") is True
           for tool, args in missing):
        queued = {(tool, json.dumps(args, sort_keys=True)) for tool, args in missing}
        for tool, args in _requested_reads(message, ["scope", "dmm"], include_actionable=True):
            if (tool, json.dumps(args, sort_keys=True)) not in queued:
                missing.append((tool, args))
    return missing


def _change_summary(calls: list[dict[str, Any]]) -> str:
    """One line listing every setting change that was applied this turn."""
    parts: list[str] = []
    for call in calls:
        if call.get("status") != "ok":
            continue
        tool, args = call.get("tool", ""), call.get("args", {})
        cite = f" [call_id: {call['call_id']}]" if call.get("call_id") is not None else ""
        if tool == "psu_configure":
            text = f"PSU set to {args.get('voltage_v')} V, {args.get('current_limit_a')} A limit"
        elif tool == "psu_output":
            text = f"PSU output {'ON' if args.get('enabled') else 'OFF'}"
        elif tool == "fgen_configure":
            text = (f"FGEN CH{args.get('channel', 1)} {args.get('function')} {args.get('freq_hz')} Hz, "
                    f"{args.get('vpp')} Vpp, {args.get('offset_v')} V offset, load {args.get('load')}")
        elif tool == "fgen_output":
            text = f"FGEN CH{args.get('channel', 1)} output {'ON' if args.get('enabled') else 'OFF'}"
        elif tool == "dmm_configure":
            result = call.get("result") if isinstance(call.get("result"), dict) else {}
            data = result.get("data", result) if isinstance(result.get("data", result), dict) else {}
            text = (f"DMM set to {args.get('function') or data.get('function') or 'unchanged function'}, "
                    f"range {args.get('range_value', 'AUTO')}")
        elif tool == "scope_set_channel":
            details = [f"{args['scale_v']} V/div" if "scale_v" in args else "",
                       f"{args['coupling']} coupling" if args.get("coupling") else ""]
            text = f"Scope CH{args.get('channel')} " + ", ".join(item for item in details if item)
        elif tool == "scope_set_timebase":
            text = f"Scope timebase {args.get('scale_s')} s/div"
        elif tool == "scope_set_trigger":
            text = f"Scope trigger CH{args.get('channel')} at {args.get('level_v')} V, slope {args.get('slope', 'POS')}"
        elif tool == "scope_wgen":
            text = (f"Scope Gen Out {args.get('function')} {args.get('freq_hz')} Hz {args.get('vpp')} Vpp, "
                    f"output {'ON' if args.get('enabled') else 'OFF'}")
        elif tool == "all_off":
            text = "All source outputs OFF (PSU, FGEN CH1 and CH2, scope Gen Out)"
        elif tool in {"run_iv_sweep", "run_freq_sweep"}:
            # The sweep's own verdict, word for word, so the reply always states
            # the measured result whatever the model writes around it.
            result = call.get("result") if isinstance(call.get("result"), dict) else {}
            data = result.get("data", result) if isinstance(result.get("data", result), dict) else {}
            analysis = data.get("analysis") if isinstance(data.get("analysis"), dict) else {}
            verdict = str(analysis.get("summary") or "").split(" (sweep resolution")[0]
            extra = "; ".join(str(item) for item in [analysis.get("stopped_early"), *(analysis.get("warnings") or [])] if item)
            text = ("I-V sweep on the PSU (output OFF at the end)" if tool == "run_iv_sweep" else
                    "Frequency sweep on FGEN CH1 (output OFF at the end, scope timebase and V/div restored)")
            if verdict:
                text += f": result: {verdict}"
            if extra:
                text += f" ({extra})"
        elif tool == "dmm_run":
            text = f"DMM continuous readings {'started' if args.get('running') else 'stopped'}"
        elif tool in _MUTATING_TOOLS:
            text = tool
        else:
            continue
        parts.append(text.rstrip(", ") + cite)
    return "Changes applied: " + "; ".join(parts) + "." if parts else ""


_CONTINUATION_PROMISE = re.compile(
    r"\b(?:proceed(?:ing)?\s+(?:with|to)|i will now|i'll now|next,?\s+i(?:'ll| will)|let me now|now i will)\b",
    re.IGNORECASE,
)


_TOOL_MARKUP = re.compile(
    r"<tool_call>.*?(?:</tool_call>|$)|<think>.*?(?:</think>|$)|<\|?(?:tool_call|im_start|im_end)\|?>",
    re.IGNORECASE | re.DOTALL,
)


def _strip_tool_markup(text: str | None) -> str:
    """Remove raw tool-call/thinking markup that small models leak into prose."""
    return _TOOL_MARKUP.sub("", text or "").strip()


_MUTATING_TOOLS = {
    "scope_wgen", "scope_acquire", "scope_default_setup", "scope_setup_slot",
    "scope_clear_measurements", "scope_clear_display", "scope_autoscale",
    "scope_force_trigger", "scope_math", "scope_fft", "scope_cursors",
    "scope_set_acquisition_type", "scope_set_trigger_sweep",
    "scope_set_timebase", "scope_set_channel", "scope_set_trigger", "scope_set_horizontal_position",
    "psu_configure", "psu_output", "psu_protection", "psu_clear_error",
    "fgen_configure", "fgen_output", "dmm_configure", "all_off", "dmm_run",
    "run_iv_sweep", "run_freq_sweep",
}


def _user_requests_scope_wgen_enabled(message: str) -> bool:
    return bool(re.search(
        r"\b(?:gen\s*out|wavegen|wave\s*gen)\b.{0,60}\b(?:output\s*)?(?:on|enable|enabled|start)\b"
        r"|\b(?:turn|switch|set)\s+(?:the\s+)?(?:scope\s+)?(?:gen\s*out|wavegen|wave\s*gen)\s+(?:output\s+)?(?:on|enabled?)\b"
        r"|\b(?:enable|turn\s+on|switch\s+on)\s+(?:the\s+)?(?:scope\s+)?(?:gen\s*out|wavegen|wave\s*gen)\b",
        message, re.I,
    ))


_AUTH_TARGETS = {
    "psu": r"\b(?:psu|power\s+supply)\b",
    "fgen": r"\b(?:fgen|function\s+generator|waveform\s+generator|signal\s+generator)\b",
    "dmm": r"\b(?:dmm|multimeter|digital\s+multimeter)\b",
    "wgen": r"\b(?:scope|oscilloscope|gen\s*out|wavegen|wave\s*gen|waveform\s+generator\s+output|scope\s+generator)\b",
    "scope": r"\b(?:scope|oscilloscope|timebase|trigger|wavegen|wave\s*gen)\b",
}
_SCOPE_CHANNEL_WORD = r"\b(?:ch\s*[1-4]|channel\s*[1-4])\b"
_ACTION_WORDS = (r"\b(?:set(?:ting)?|configur\w*|chang\w*|adjust\w*|switch\w*|select\w*|program\w*|apply\w*|"
                 r"return\w*|make|put|use|enabl\w*|disabl\w*|turn\w*|move|shift|increas\w*|decreas\w*|reduc\w*|"
                 r"rais\w*|lower\w*|doubl\w*|halv\w*|zoom\w*|bring|reset|restor\w*|tun\w*|updat\w*|modif\w*|"
                 r"alter\w*|go)\b")
_QUESTION_WORDS = r"\b(?:what|which|how|why|whether|is it|are they|current(?:ly)?)\b"
# A clause that states a target value for a setting is a request to change it
# even without a verb ("timebase 1 ms", "DMM to DC voltage", "2 kHz sine").
_SETTING_VALUE_PATTERNS = {
    "scope_set_timebase": r"\d+(?:\.\d+)?(?:e-?\d+)?\s*(?:ns|us|µs|μs|ms|s|secs?|seconds?|milliseconds?|microseconds?|nanoseconds?)\b",
    "scope_set_channel": r"\d+(?:\.\d+)?\s*[mu]?v\s*(?:/|per)\s*div|\b(?:ac|dc)[\s-]*coupl\w*|\bprobe\b.{0,12}\d|\boffset\b.{0,15}-?\d",
    "scope_set_trigger": r"\btrigger\b.{0,60}(?:-?\d+(?:\.\d+)?\s*m?v\b|rising|falling|positive|negative|either|\bch\s*[1-4])|(?:rising|falling)[\s-]*edge",
    "scope_set_horizontal_position": r"\b(?:position|delay)\b.{0,20}-?\d",
    "scope_set_acquisition_type": r"\b(?:averag\w*|peak\s+detect\w*|high\s*res\w*|hres)\b",
    "scope_set_trigger_sweep": r"\b(?:auto|normal|norm)\s+(?:trigger\s+)?(?:sweep|mode)\b|\bsweep\b.{0,15}\b(?:auto|normal|norm)\b",
    "scope_math": r"\bmath\b", "scope_fft": r"\bfft\b", "scope_cursors": r"\bcursors?\b",
    "psu_configure": r"\d+(?:\.\d+)?\s*(?:m?v|m?a|volts?|amps?|milliamps?)\b",
    "psu_protection": r"\b(?:ovp|ocp|over[\s-]*voltage|over[\s-]*current|protection)\b",
    "fgen_configure": (r"\d+(?:\.\d+)?\s*(?:[km]?hz|m?vpp|m?v)\b|\b(?:sine|square|ramp|pulse|noise|triangle)\b|"
                       r"\bduty\b|\bphase\b|\boffset\b|\bload\b|high[\s-]*z|50\s*(?:ohm|Ω)"),
    "dmm_configure": r"\b(?:dc\s*v\w*|dcv|voltage|volts?|resistance|ohms?|res|range|nplc|aperture|null|auto[\s-]*zero)\b",
}
_READ_WORDS = r"\b(?:measure\w*|read\w*|report\w*|show\w*|capture\w*|take|get|check\w*|query|tell|list|what|which)\b"
# Each scope setting tool also needs a word naming that setting in the clause.
_SCOPE_SETTING_WORDS = {
    "scope_set_channel": r"(?:v\s*/\s*div|volts?\s*(?:per|/)\s*div\w*|\bvertical|\bscale\b|\boffset|\bcoupling|\bprobe|"
                         r"\bbandwidth|\binvert|\b(?:ch\s*[1-4]|channel\s*[1-4])\b.{0,25}\b(?:on|off|enabled?|disabled?)\b|"
                         r"\b(?:enable|disable|turn\s+(?:on|off)|show|hide)\b.{0,25}\b(?:ch\s*[1-4]|channel\s*[1-4])\b)",
    "scope_set_timebase": r"\b(?:time\s*base|timebase|horizontal\s+scale|time\s*(?:per|/)\s*div\w*|[mun]?s\s*/\s*div)",
    "scope_set_horizontal_position": r"\b(?:horizontal\s+position|position|delay)\b",
    "scope_set_trigger": r"\btrigger\b",
    "scope_set_trigger_sweep": r"\btrigger\b",
    "scope_force_trigger": r"\btrigger\b",
    "scope_set_acquisition_type": r"\b(?:acquisition|acquire|averag\w*|peak|high\s*res\w*|hres|normal\s+mode)\b",
    "scope_math": r"\b(?:math|add|subtract|multiply|sum|difference|product)\b",
    "scope_fft": r"\bfft\b",
    "scope_cursors": r"\bcursors?\b",
}


def _device_clauses(text: str, family: str) -> list[tuple[str, bool]]:
    """Clauses of the prompt that refer to one instrument family.

    Returns (clause, actionable) pairs. A clause naming no instrument inherits
    the previous clause's instruments, so "Set the PSU to 1 V. Turn the output
    on." keeps the PSU in context. A clause with no verb of its own inherits
    the previous clause's action ("Set CH1 to 1 V/div, timebase 1 ms/div");
    a read verb ("measure", "read") makes the clause non-actionable.
    "Channel N" only refers to the scope when no other instrument is named.
    """
    selected: list[tuple[str, bool]] = []
    previous: set[str] = set()
    previous_actionable = False
    # Split on clause punctuation, but not on decimal points ("1.5 Vpp").
    for clause in re.split(r"[,;!?\n]+|\.(?!\d)|\bthen\b", text):
        if not clause.strip():
            continue
        found = {name for name in ("psu", "fgen", "dmm") if re.search(_AUTH_TARGETS[name], clause)}
        if re.search(_AUTH_TARGETS["scope"], clause):
            found.add("scope")
        if re.search(_AUTH_TARGETS["wgen"], clause):
            found.add("wgen")
        if not found:
            # "enable channel 1" right after a function-generator clause still
            # means the generator; a bare channel with no context is the scope.
            channel_word = re.search(_SCOPE_CHANNEL_WORD, clause)
            # Gen Out has no channels: "CH1" after a Gen Out clause is the scope.
            if previous and not (previous == {"wgen"} and channel_word):
                found = previous
            else:
                found = {"scope"} if channel_word else set()
        previous = found
        if re.search(_ACTION_WORDS, clause):
            actionable = True
        elif re.search(_READ_WORDS, clause):
            actionable = False
        else:
            actionable = previous_actionable
        previous_actionable = actionable
        if family in found:
            selected.append((clause, actionable))
    return selected


def _user_authorized_control(tool: str, arguments: dict[str, Any], message: str) -> bool:
    """Require explicit, target-specific user intent before any instrument write."""
    text = message.lower()
    if re.search(r"\b(?:do not|don't|never|without)\s+(?:change|modify|touch)\s+(?:any\s+)?(?:settings?|instruments?|devices?|outputs?|anything)\b", text):
        return False

    if (tool in {"psu_output", "fgen_output", "scope_wgen"} and arguments.get("enabled") is False
            and _ALL_SOURCES_OFF.search(text)):
        return True
    if tool == "all_off":
        # Only ever switches outputs off.
        return bool(_ALL_SOURCES_OFF.search(text) or _ALL_OFF_WORDS.search(text))
    if tool == "run_iv_sweep":
        return bool(_IV_SWEEP_WORDS.search(text))
    if tool == "run_freq_sweep":
        return bool(_FREQ_SWEEP_WORDS.search(text))
    if tool == "dmm_run":
        dmm_text = " ".join(clause for clause, _actionable in _device_clauses(text, "dmm"))
        if not dmm_text or re.search(_QUESTION_WORDS, dmm_text) and not re.search(_DMM_RUN_WORDS, dmm_text):
            return False
        if arguments.get("running") is False:
            return bool(re.search(_DMM_STOP_WORDS, dmm_text))
        return bool(re.search(_DMM_RUN_WORDS, dmm_text)) and not re.search(_DMM_STOP_WORDS, dmm_text)

    family = (tool.split("_", 1)[0] if tool.startswith(("psu_", "fgen_", "dmm_"))
              else "wgen" if tool == "scope_wgen" else "scope")
    target = _AUTH_TARGETS[family]
    device_clauses = _device_clauses(text, family)
    if not device_clauses:
        return False
    clauses = [clause for clause, _actionable in device_clauses]
    if any(re.search(target, clause) for clause in re.findall(
        r"\b(?:do not|don't|never|without)\b[^,.;!?]*", text,
    )):
        return False

    if tool in {"psu_output", "fgen_output"}:
        state = r"(?:on|enable|enabled|start)" if arguments.get("enabled") else r"(?:off|disable|disabled|stop)"
        desired = rf"\b{state}\b"
        # Terse commands: "on ch1 of fgen", "fgen ch1 on", "psu off".
        named = rf"(?:{target}|\b(?:ch|channel)\s*[12]\b)"
        terse = (rf"^\s*(?:please\s+)?{state}\b(?:\s+(?:the|of|for))*\s+{named}"
                 rf"|{named}(?:\s+(?:ch|channel)\s*[12])?(?:\s+output)?\s+{state}\s*$")
        return any((re.search(desired, clause) and re.search(r"\b(?:output|out|turn|switch|enable|disable|start|stop|keep)\b", clause))
                   or (re.search(terse, clause.strip(" `*.!")) and not re.search(_READ_WORDS, clause))
                   for clause in clauses)
    if tool == "scope_wgen":
        if arguments.get("enabled"):
            return _user_requests_scope_wgen_enabled(text)
        return bool(
            re.search(r"\b(?:set|configure|change|adjust|program|apply)\b.{0,60}\b(?:gen\s*out|wavegen|wave\s*gen|scope\s+generator)\b", text)
            or re.search(r"\b(?:turn|switch|set)\s+(?:the\s+)?(?:scope\s+)?(?:gen\s*out|wavegen|wave\s*gen)\s+(?:output\s+)?(?:off|disabled?)\b", text)
        )
    if tool == "scope_acquire":
        # "Stop running the DMM" must never stop the scope: run/stop/single
        # count only in a clause about the scope.
        if re.search(r"\b(?:acquire|acquisition)\b", text):
            return True
        return any(re.search(r"\b(?:run\w*|stop\w*|single)\b", clause)
                   for clause, _actionable in device_clauses)
    if tool == "scope_autoscale":
        return bool(re.search(r"\b(?:auto\s*scale|autoscale)\b", text))
    if tool == "scope_default_setup":
        return bool(re.search(r"\b(?:default|factory)\s+(?:scope\s+)?setup\b", text))
    if tool == "scope_setup_slot":
        return bool(re.search(r"\b(?:save|store|recall|load)\b.{0,50}\bsetup(?:\s+slot)?\b", text))
    if tool == "scope_clear_measurements":
        return bool(re.search(r"\bclear\b.{0,30}\bmeasurements?\b", text))
    if tool == "scope_clear_display":
        return bool(re.search(r"\bclear\b.{0,30}\bdisplay\b", text))
    if tool == "psu_clear_error":
        return bool(re.search(r"\bclear\b.{0,30}\b(?:error|trip)\b", text))

    # Configuration and scope-setting tools need the named instrument plus an
    # action verb, or a stated target value for that setting, in the same
    # clause. Scope settings also need their own setting word or value
    # ("timebase"/"2 ms", "trigger", "CH1 ... V/div", ...). Questions never
    # authorize a change.
    if tool == "scope_set_channel":
        channel_states = _requested_channel_states(text)
        channel = arguments.get("channel")
        if channel is not None and int(channel) in channel_states:
            return True
    setting = _SCOPE_SETTING_WORDS.get(tool)
    value = _SETTING_VALUE_PATTERNS.get(tool)
    for clause, actionable in device_clauses:
        has_value = bool(value and re.search(value, clause))
        if setting is not None and not (re.search(setting, clause) or has_value):
            continue
        if actionable:
            return True
        if has_value and not re.search(_QUESTION_WORDS, clause):
            return True
    return False


def _requested_scope_timebase_s(message: str) -> float | None:
    """Convert an explicit timebase in a user prompt into seconds per division."""
    pattern = re.compile(
        r"\b(?:time\s*base|timebase|horizontal\s+scale|time\s+per\s+division)\b"
        r".{0,50}?(?P<value>\d+(?:\.\d+)?(?:e[-+]?\d+)?)\s*"
        r"(?P<unit>nanoseconds?|microseconds?|milliseconds?|seconds?|secs?|ns|us|µs|μs|ms|s)\b",
        re.IGNORECASE,
    )
    matches = list(pattern.finditer(message))
    if not matches:
        return None
    match = matches[-1]
    unit = match.group("unit").lower()
    if unit.startswith("nano") or unit == "ns":
        multiplier = 1e-9
    elif unit.startswith("micro") or unit in {"us", "µs", "μs"}:
        multiplier = 1e-6
    elif unit.startswith("milli") or unit == "ms":
        multiplier = 1e-3
    else:
        multiplier = 1.0
    return float(match.group("value")) * multiplier


def _requested_scope_channel_scales_v(message: str) -> dict[int, float]:
    """Read explicit CHn V/div requests so scope controls cannot be cross-wired."""
    pattern = re.compile(
        r"\bCH\s*(?P<channel>[1-4])\b.{0,45}?"
        r"(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>mV|uV|µV|μV|V)\s*(?:/|per)\s*div(?:ision)?\b",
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
    ovp_level_v: float = 5.5
    ocp_enabled: bool | None = None   # None: the bench default (limits.yaml ocp_enabled_default)


class PsuOutputRequest(BaseModel):
    enabled: bool


class PsuProtectionRequest(BaseModel):
    ovp_enabled: bool
    ovp_level_v: float
    ocp_enabled: bool | None = None


class DmmConfigureRequest(BaseModel):
    function: Literal["DCV", "RES"]
    range_value: str | float = Field(
        default="AUTO",
        description="Numeric range in volts for DCV or ohms for RES; unit strings such as '10V', '100mV', or '1kohm' are accepted. Use AUTO for autorange.",
    )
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
    load: str = Field(
        default="INF",
        description="Output termination: use INF or high impedance/high-Z (aliases normalize to INF), or 50 for 50 ohms.",
    )
    channel: int = Field(default=1, ge=1, le=2)
    phase_deg: float = 0.0
    duty_cycle: float = 50.0


class FgenOutputRequest(BaseModel):
    enabled: bool
    channel: int = Field(default=1, ge=1, le=2)


_request_source: ContextVar[str] = ContextVar("benchbridge_request_source", default="api")


def _record_sim_part(set_by: str) -> dict[str, Any]:
    from sim.bench_model import BENCH
    state = BENCH.describe()
    try:
        with DataStore(DB_PATH) as store:
            store.log_ground_truth("sim", state["part"], state["description"], state["requested"], set_by)
    except Exception:
        logging.exception("Could not record the simulated part in ground_truth")
    return state


def _choose_sim_part_at_startup() -> None:
    """BENCH_SIM_DUT given: use it (a new mystery each start). Otherwise keep the last choice."""
    from sim.bench_model import BENCH, read_state
    if os.environ.get("BENCH_SIM_DUT") or read_state() is None:
        BENCH.set_dut(os.environ.get("BENCH_SIM_DUT", "none"))
        _record_sim_part("startup")


def _missing_skill(user_message: str, turn_messages: list[dict[str, Any]]) -> str | None:
    """A sweep skill the prompt asked for (same words that authorize it) and that was not called yet."""
    called = {item.get("tool") for item in turn_messages}
    return next((tool for tool, words in (("run_freq_sweep", _FREQ_SWEEP_WORDS), ("run_iv_sweep", _IV_SWEEP_WORDS))
                 if words.search(user_message) and tool not in called), None)


def _skill_nudge(skill: str) -> str:
    return (f"The user's request needs {skill}, which has not been called. Do not change instrument settings "
            f"by hand. Call {skill} once now (it sets up the instruments, runs the whole sweep and switches the "
            "output off). If it is refused, report the reason in the final report.")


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
        self.last_user_prompt = ""
        self.stack: AsyncExitStack | None = None
        self.chat_lock = asyncio.Lock()
        self.dmm_tasks: dict[str, asyncio.Task[None]] = {}
        self.inventory = load_inventory()
        self.safety_limits = SafetyValidator().get_limits()
        primary_id = self.inventory["primary_device_id"]
        primary = next(item for item in self.inventory["devices"] if item["device_id"] == primary_id)
        self.broker = InstrumentBroker(
            device_resource(primary),
            devices=self.inventory["devices"],
            primary_device_id=primary_id,
            backend=BACKEND,
            safety_limits=self.safety_limits,
        )
        self.broker.register_device(matrix_device_config(), backend=BACKEND)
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
            device_id = str(arguments.get("device_id", "matrix" if name == "matrix_command" else self.broker.primary_device_id))
            call_id = _audit_bridge_refusal(self.status.get("run_id"), name, device_id, source, {}, shape_error)
            return {"status": "error", "reason": shape_error, "call_id": call_id, "device_id": device_id}
        if name == "matrix_command":
            requested_device_id = "matrix"
        else:
            requested_device_id = str(arguments.get("device_id", self.broker.primary_device_id))
        if requested_device_id not in self.broker.devices:
            reason = (f"Unknown instrument device_id {requested_device_id!r}; "
                      f"configured devices: {sorted(self.broker.devices)}")
            if source != "api":
                return {"status": "refused", "device_id": requested_device_id, "reason": reason}
            raise HTTPException(status_code=404, detail=reason)
        if self.session is None:
            device = self.broker.for_device(requested_device_id)
            raise HTTPException(status_code=503, detail=device.error or self.start_error or "Bench service is not connected")
        device_id = requested_device_id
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
                reason_text = str(result.get("reason", "Instrument command failed"))
                # Arguments the tool schema rejects (for example a negative PSU
                # voltage) never reached the instrument: a bad request, not a
                # failed link.
                if result.get("status") == "error" and re.search(r"validation errors? for \w+Arguments", reason_text):
                    detail = re.sub(r"^Error executing tool \w+:\s*", "", reason_text)
                    detail = re.sub(r"\s*\[type=.*?\]|\s*For further information visit \S+", "", detail)
                    detail = " ".join(detail.split())
                    call_id = result.get("call_id") or _audit_bridge_refusal(
                        self.status.get("run_id"), name, device_id, source, {}, detail
                    )
                    if source != "api":
                        # For the agent this is a refusal it can explain, not a broken instrument.
                        return {**result, "status": "refused", "call_id": call_id, "device_id": device_id,
                                "reason": f"Invalid arguments, nothing was sent: {detail}"}
                    headers = {"X-BenchBridge-Call-Id": str(call_id)} if call_id else None
                    raise HTTPException(status_code=400, detail=detail, headers=headers)
                # A command the instrument rejected (SCPI error queue) does not
                # mean the link is down; only I/O failures mark it offline.
                # A latched OVP/OCP is the instrument answering, not a lost link.
                instrument_answered = "SCPI error" in reason_text or "protection" in reason_text.lower() \
                    or "switched off again" in reason_text
                if result.get("status") == "error" and not instrument_answered:
                    device.connected = False
                    device.error = reason_text
                    asyncio.create_task(self.broadcast_state(device.device_id))
                if source != "api":
                    return result
                raise HTTPException(status_code=502, detail=result.get("reason", "Instrument command failed"))
            if name == "matrix_command":
                device.connected = True
                device.error = None
                device.state["last_reply"] = result["reply"]
                if arguments["command"] == "STATE?":
                    device.state["relays"] = result["reply"]
                elif arguments["command"] == "ALLOFF":
                    device.state["relays"] = "0" * 16
                elif arguments["command"] == "ID?":
                    device.identity = MATRIX_IDENTITY
                if isinstance(result.get("matrix_state"), dict):
                    self._apply_safety_state(result)
                asyncio.create_task(self.broadcast_state())
                return result
            self._apply_scope_state(name, arguments, result)
            return result

    def _apply_safety_state(self, data: dict[str, Any]) -> None:
        for source_id in ("psu", "fgen"):
            if isinstance(data.get(source_id), dict) and source_id in self.broker.devices:
                self.broker.for_device(source_id).state.update(data[source_id])
        if isinstance(data.get("wgen"), dict):
            self.broker.state["wgen"].update(data["wgen"])
        if "matrix" in self.broker.devices and isinstance(data.get("matrix_state"), dict):
            self.broker.for_device("matrix").state.update(data["matrix_state"])

    def _sync_device_snapshots(self, result: dict[str, Any]) -> None:
        for snapshot in result.get("devices", []):
            if not isinstance(snapshot, dict) or snapshot.get("device_id") not in self.broker.devices:
                continue
            device = self.broker.for_device(snapshot["device_id"])
            device.connected = bool(snapshot.get("connected"))
            device.identity = snapshot.get("identity")
            device.error = snapshot.get("error")
            if isinstance(snapshot.get("state"), dict):
                device.state.update(snapshot["state"])

    def _apply_scope_state(self, name: str, args: dict[str, Any], result: dict[str, Any]) -> None:
        data = result.get("data", result)
        state = self.broker.state
        if name == "all_off":
            self._apply_safety_state(data)
            asyncio.create_task(self.broadcast_state())
            return
        if name == "run_iv_sweep" and "psu" in self.broker.devices:
            self.broker.for_device("psu").state.update({
                "output_enabled": False, "voltage_v": 0.0,
                "current_limit_a": data.get("current_limit_a", self.broker.for_device("psu").state.get("current_limit_a"))})
            asyncio.create_task(self.broadcast_state("psu"))
            return
        if name == "run_freq_sweep" and "fgen" in self.broker.devices:
            fgen_state = self.broker.for_device("fgen").state
            channels = fgen_state.setdefault("channels", {})
            channel_one = channels.setdefault(1, {}) if 1 in channels or "1" not in channels else channels["1"]
            last = (data.get("points") or [{}])[-1]
            channel_one.update({"channel_output_enabled": False, "function": "SIN", "vpp": data.get("vpp"),
                                "offset_v": 0.0, "load": "INF", "freq_hz": last.get("freq_hz")})
            fgen_state["output_enabled"] = any(bool(item.get("channel_output_enabled"))
                                               for item in channels.values() if isinstance(item, dict))
            asyncio.create_task(self.broadcast_state("fgen"))
            return
        if name == "dmm_run":
            device = self.broker.for_device(str(args["device_id"]))
            device.state["running"] = bool(data.get("running"))
            self._set_dmm_running(device.device_id, bool(data.get("running")))
            asyncio.create_task(self.broadcast_state(device.device_id))
            return
        if name in {"psu_configure", "psu_output", "psu_measure", "psu_state", "psu_protection", "psu_clear_error",
                    "dmm_configure", "dmm_read", "dmm_state", "fgen_configure", "fgen_output", "fgen_state"}:
            device = self.broker.for_device(str(args["device_id"]))
            allowed_state = ({"voltage_v", "current_limit_a", "output_enabled", "measured_voltage_v", "measured_current_a",
                              "power_w", "regulation", "ovp_enabled", "ovp_level_v", "ocp_enabled", "error", "error_active",
                              "remote", "locked", "terminal"}
                             if name.startswith("psu_") else {"function", "value", "unit", "range", "nplc",
                              "auto_zero", "null_enabled", "null_offset", "trigger_mode", "overload"}
                             if name.startswith("dmm_") else {"function", "freq_hz", "vpp", "offset_v", "load", "output_enabled",
                              "channel", "channel_output_enabled", "phase_deg", "duty_cycle", "channels"})
            device.state.update({key: value for key, value in data.items() if key in allowed_state})
            if name == "dmm_read":
                device.state["read_at"] = time.time()  # lets the portal log repeated equal values
            device.connected = True
            device.error = None
            if result.get("identity"):
                device.identity = str(result["identity"])
            asyncio.create_task(self.broadcast_state(device.device_id))
            return
        if name == "bench_devices":
            self._sync_device_snapshots(data)
            return
        if name == "bench_status":
            self._sync_device_snapshots(data)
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

    def _set_dmm_running(self, device_id: str, running: bool) -> None:
        """Start or stop the background loop that reads the DMM once a second."""
        task = self.dmm_tasks.get(device_id)
        if running and (task is None or task.done()):
            self.dmm_tasks[device_id] = asyncio.create_task(self._dmm_run_loop(device_id))
        elif not running and task is not None:
            task.cancel()
            self.dmm_tasks.pop(device_id, None)

    async def _dmm_run_loop(self, device_id: str) -> None:
        failures = 0
        try:
            while self.session is not None:
                await asyncio.sleep(DMM_RUN_INTERVAL_S)
                try:
                    result = await self.scope_tool("dmm_read", {"device_id": device_id}, "monitor")
                    failures = 0 if isinstance(result, dict) and result.get("status") == "ok" else failures + 1
                except Exception:
                    failures += 1
                    logging.exception("Continuous DMM read failed")
                if failures >= 5:
                    # Stop instead of hammering an instrument that does not answer.
                    break
        except asyncio.CancelledError:
            raise
        finally:
            if self.dmm_tasks.get(device_id) is asyncio.current_task():
                self.dmm_tasks.pop(device_id, None)
                device = self.broker.devices.get(device_id)
                if device is not None and device.state.get("running"):
                    device.state["running"] = False
                    try:
                        asyncio.get_running_loop().create_task(self.broadcast_state(device_id))
                    except RuntimeError:
                        pass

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
        if BACKEND == "sim":
            _choose_sim_part_at_startup()
        self.stack = AsyncExitStack()
        await self.stack.__aenter__()
        try:
            env = os.environ.copy()
            env.update({
                "BENCH_BACKEND": BACKEND,
                "BENCHBRIDGE_API_URL": "",  # The API's own MCP child owns the drivers.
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
            self.client = AsyncOpenAI(
                base_url=BASE_URL,
                api_key=API_KEY,
                max_retries=0,
                timeout=LLM_REQUEST_TIMEOUT_SECONDS,
            )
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
                self._sync_device_snapshots(device_payload)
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
        tasks = list(self.dmm_tasks.values())
        self.dmm_tasks.clear()
        client, self.client = self.client, None
        stack, self.stack = self.stack, None
        self.session = None
        for task in tasks:
            task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            try:
                if client is not None:
                    await client.close()
            finally:
                if stack is not None:
                    await stack.aclose()

    async def chat(self, user_message: str) -> dict[str, Any]:
        if self.session is None or self.client is None:
            raise HTTPException(status_code=503, detail="Bench service is not connected")
        async with self.chat_lock:
            chat_deadline = asyncio.get_running_loop().time() + LLM_CHAT_TIMEOUT_SECONDS
            if not self.history:
                self.history = [{"role": "system", "content": SYSTEM_PROMPT}, self.session_context]
            self.history.append({"role": "user", "content": user_message})
            # A follow-up such as "now change it to 2 ms" names no instrument;
            # authorize it against the previous request's instruments.
            names_instrument = any(re.search(pattern, user_message.lower()) for pattern in _AUTH_TARGETS.values()) \
                or bool(re.search(_SCOPE_CHANNEL_WORD, user_message.lower()))
            auth_message = (f"{self.last_user_prompt.rstrip(' .')}. {user_message}"
                            if not names_instrument and self.last_user_prompt else user_message)
            self.last_user_prompt = user_message if names_instrument else auth_message
            turn_messages: list[dict[str, Any]] = []
            valid_ids: set[int] = set()
            scope_acquire_attempted = False
            refused_signatures: dict[str, dict[str, Any]] = {}
            configure_first_refused: set[str] = set()
            skill_nudged = False
            resistance_blocked_sources: dict[str, int | None] = {}
            tool_request_count = 0
            matrix_revision = 0
            user_requests_resistance = _user_requests_dmm_resistance(user_message)
            user_requests_fgen_output = _user_requests_fgen_output_on(user_message)
            dmm_res_configured = False
            requested_timebase_s = _requested_scope_timebase_s(user_message)
            requested_channel_scales_v = _requested_scope_channel_scales_v(user_message)
            requested_couplings = _requested_channel_couplings(user_message)
            requested_channel_states = _requested_channel_states(user_message)
            requested_trigger = _requested_scope_trigger(user_message)
            requested_dmm = _requested_dmm_settings(user_message)
            request_tools = _tools_for_chat_prompt(self.tools, user_message)
            user_requests_horizontal_position = bool(re.search(r"\bhorizontal\s+position\b", user_message, re.IGNORECASE))
            successful_timebase_calls: dict[str, dict[str, Any]] = {}
            successful_control_signatures: dict[str, dict[str, Any]] = {}
            control_signatures_seen: set[str] = set()
            force_final_after_duplicate = False
            force_final = False
            unauthorized_control_attempt = False
            unauthorized_rounds = 0
            blocked_controls: list[tuple[str, int | None]] = []
            requested_values = _requested_values(user_message)
            user_mentions_protection = bool(_PROTECTION_WORDS.search(user_message))
            safety_refused: dict[str, dict[str, Any]] = {}
            dispatched_signatures: set[str] = set()
            configured_this_turn: dict[str, dict[str, Any]] = {}
            requested_source_settings = {"psu_output": _requested_psu_settings(user_message),
                                         "fgen_output": _requested_fgen_settings(user_message)}
            # Readings already taken since the last successful setting change,
            # keyed without incidental arguments such as waveform point counts.
            readings_taken: dict[str, Any] = {}
            continuation_nudges = 0
            reads_synthesized = False
            interlock_final = False
            cap_final = False
            tool_properties = {
                tool.get("function", {}).get("name"): set(
                    (tool.get("function", {}).get("parameters") or {}).get("properties", {})
                )
                for tool in self.tools
            }
            user_requests_scope_default_setup = bool(re.search(
                r"\b(?:default|factory)\s+(?:scope\s+)?setup\b|\bscope_default_setup\b",
                user_message, re.IGNORECASE,
            ))
            user_requests_setup_slot = bool(re.search(
                r"\b(?:save|store|recall|load)\b.{0,50}\bsetup(?:\s+slot)?\b|\bsetup\s+slot\b",
                user_message, re.IGNORECASE,
            ))
            refused_unrequested_setup_tools: set[str] = set()
            # Do not offer tools this prompt can never authorize; small models
            # otherwise pick them (e.g. scope_default_setup for "measure CH1").
            hidden_tools = set()
            if not MATRIX_REQUEST.search(user_message):
                hidden_tools.add("matrix_command")
            if not user_requests_scope_default_setup:
                hidden_tools.add("scope_default_setup")
            if not user_requests_setup_slot:
                hidden_tools.add("scope_setup_slot")
            if not re.search(r"\bauto\s*-?\s*scale\b", user_message, re.IGNORECASE):
                hidden_tools.add("scope_autoscale")
            if not re.search(r"\b(?:wave\s*form|trace|capture|plot|samples|points)\b(?!\s+generator)",
                             user_message, re.IGNORECASE):
                hidden_tools.add("scope_waveform")
            for optional_tool in ("scope_set_horizontal_position", "scope_set_acquisition_type",
                                  "scope_math", "scope_fft", "scope_cursors"):
                if not re.search(_SCOPE_SETTING_WORDS[optional_tool], user_message, re.IGNORECASE):
                    hidden_tools.add(optional_tool)
            request_tools = [tool for tool in request_tools
                             if tool.get("function", {}).get("name") not in hidden_tools]
            latest_screenshot: str | None = None
            stop_reason: str | None = None
            final_reply = ""

            while True:
                try:
                    remaining = chat_deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        raise asyncio.TimeoutError
                    completion = await asyncio.wait_for(
                        create_chat_completion_with_retry(
                            self.client,
                            model=MODEL,
                            messages=self.history,
                            tools=None if force_final else request_tools,
                            tool_choice=None if force_final else "auto",
                            parallel_tool_calls=False if force_final else True,
                            max_tokens=LLM_MAX_TOKENS,
                            **llm_request_options(BASE_URL),
                        ),
                        timeout=min(LLM_REQUEST_TIMEOUT_SECONDS, remaining),
                    )
                except asyncio.TimeoutError:
                    logging.warning(
                        "LLM chat turn timed out after %.1f seconds (%d tool calls completed)",
                        LLM_CHAT_TIMEOUT_SECONDS - max(0.0, chat_deadline - asyncio.get_running_loop().time()),
                        len(turn_messages),
                    )
                    final_reply = (
                        "The model did not finish generating a response before the chat time limit. "
                        "Any instrument calls listed below completed and their results are preserved; "
                        "please retry for the characterization summary."
                    )
                    self.history.append({"role": "assistant", "content": final_reply})
                    break
                except RateLimitError:
                    self.history.append({
                        "role": "assistant",
                        "content": "The configured model provider is rate limiting requests; retry the chat shortly.",
                    })
                    raise
                message = completion.choices[0].message
                usage = getattr(completion, "usage", None)
                logging.getLogger("uvicorn.error").info(
                    "LLM request: model=%s tools=%d messages=%d prompt_tokens=%s completion_tokens=%s finish=%s",
                    MODEL, 0 if force_final else len(request_tools), len(self.history),
                    getattr(usage, "prompt_tokens", "?"), getattr(usage, "completion_tokens", "?"),
                    getattr(completion.choices[0], "finish_reason", "?"),
                )
                unhandled = _unhandled_devices(user_message, turn_messages) if turn_messages else []
                promised_more = bool(_CONTINUATION_PROMISE.search(_strip_tool_markup(message.content)))
                synthetic_reads = (_missing_requested_calls(user_message, turn_messages, unhandled,
                                                           self._wgen_enabled())
                                   if not message.tool_calls and not reads_synthesized and not interlock_final
                                   and not cap_final else [])
                if synthetic_reads:
                    # The model stopped before finishing explicit, exactly-parsed
                    # parts of the request (a reading, a CHn V/div, a timebase,
                    # "turn the fgen output ON"). Dispatch them through the
                    # normal path: authorization, safety limits and interlocks
                    # still apply to every call.
                    reads_synthesized = True
                    force_final = False
                    if _strip_tool_markup(message.content):
                        self.history.append({"role": "assistant", "content": _strip_tool_markup(message.content)})

                    class _SyntheticReads:
                        content = None
                        tool_calls = [SimpleNamespace(
                            id=f"requested-read-{len(turn_messages)}-{index}",
                            function=SimpleNamespace(name=read_name, arguments=json.dumps(read_args)),
                        ) for index, (read_name, read_args) in enumerate(synthetic_reads)]

                        def model_dump(self, **_kwargs: Any) -> dict[str, Any]:
                            return {"role": "assistant", "content": None, "tool_calls": [{
                                "id": call.id, "type": "function",
                                "function": {"name": call.function.name, "arguments": call.function.arguments},
                            } for call in self.tool_calls]}

                    message = _SyntheticReads()
                # A sweep the user asked for (same words that authorize it) that the
                # model announced but never called: remind it once, by name.
                missing_skill = None
                if not message.tool_calls and not skill_nudged and not interlock_final and not cap_final:
                    missing_skill = _missing_skill(user_message, turn_messages)
                if (not message.tool_calls and continuation_nudges < 2
                        and not interlock_final and not cap_final and (promised_more or unhandled or missing_skill)):
                    # Small models often stop part-way through multi-step or
                    # multi-instrument requests. Give up to two more tool rounds.
                    continuation_nudges += 1
                    force_final = False
                    if missing_skill:
                        skill_nudged = True
                        nudge = _skill_nudge(missing_skill)
                    elif unhandled:
                        names = ", ".join(_DEVICE_NAMES[device] for device in unhandled)
                        nudge = (f"The user's request also covers the {names}, but no tool for it has been called "
                                 "yet. Call the tools for that part now (for example scope_measure for scope "
                                 "readings, dmm_read for DMM readings). If that part needs no action, give the "
                                 "final report.")
                    else:
                        nudge = ("You announced further steps but made no tool call. Call the tools for every "
                                 "remaining step the user requested now (for example scope_measure for scope "
                                 "readings, dmm_read for DMM readings). Do not retry refused or already-completed "
                                 "calls. If no requested step remains, give the final report.")
                    if _strip_tool_markup(message.content):
                        self.history.append({"role": "assistant", "content": _strip_tool_markup(message.content)})
                    self.history.append({"role": "user", "content": nudge})
                    continue
                if not message.tool_calls or force_final:
                    final_reply = normalize_report_citations(
                        _strip_tool_markup(message.content)
                        or "The requested operations are complete; no further instrument actions were taken."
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

                # Only an authorized resistance request may trigger the automatic
                # source-off transition; a model-invented RES call must not
                # switch outputs when the user asked for no changes.
                dmm_res_requested = any(
                    name == "dmm_configure" and str(args.get("function", "")).upper() == "RES"
                    and _user_authorized_control(name, args, auth_message)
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
                        disabling_for_resistance = (
                            (name in {"psu_output", "fgen_output"} and args.get("enabled") is False)
                            or (name == "scope_wgen" and args.get("enabled") is False)
                        )
                        if needs_resistance_transition and disabling_for_resistance:
                            # The broker-generated safe-off calls below already
                            # handle this transition; drop model repeats.
                            continue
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

                companions = _companion_reads(user_message, [parsed_call(call) for call in calls], turn_messages)
                if companions:
                    calls = list(calls) + [SimpleNamespace(
                        id=f"companion-read-{len(turn_messages)}-{index}",
                        function=SimpleNamespace(name=name, arguments=json.dumps(args)),
                    ) for index, (name, args) in enumerate(companions)]

                # Repeated writes in one model response are common on weaker
                # models. Count only unique control requests toward the cap;
                # repeated calls still receive a tool result below, but are
                # never dispatched to hardware more than once.
                kept_calls = []
                new_signatures: set[str] = set()
                request_cost = 0
                for call in calls:
                    request_name, request_args = parsed_call(call)
                    # Identical repeats (reads included) are answered without
                    # touching hardware, so only unique requests use the cap.
                    request_signature = (
                        f"{request_name}:{json.dumps(request_args, sort_keys=True, separators=(',', ':'))}"
                    )
                    cost = int(
                        request_name == "matrix_command" or request_signature not in control_signatures_seen
                        and request_signature not in new_signatures
                    )
                    if tool_request_count + request_cost + cost > MAX_TOOL_CALLS:
                        stop_reason = "Tool-call safety cap reached."
                        break
                    kept_calls.append(call)
                    request_cost += cost
                    if cost:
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
                    nonlocal dmm_res_configured, force_final_after_duplicate, unauthorized_control_attempt, interlock_final
                    nonlocal matrix_revision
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
                            requested_coupling = requested_couplings.get(int(args.get("channel", 0)))
                            if requested_coupling is not None:
                                args["coupling"] = requested_coupling
                            requested_state = requested_channel_states.get(int(args.get("channel", 0)))
                            if requested_state is not None:
                                # "Turn on CH3": the model sometimes omits or flips enabled.
                                args["enabled"] = requested_state
                        if name == "scope_set_trigger" and requested_trigger:
                            args.update(requested_trigger)
                        if name == "dmm_configure":
                            function_alias = re.sub(r"[^A-Z]", "", str(args.get("function", "")).upper())
                            if function_alias in {"DC", "DCV", "VDC", "VOLT", "VOLTDC", "VOLTAGE", "DCVOLTAGE", "DCVOLTS", "V"}:
                                args["function"] = "DCV"
                            elif function_alias in {"RES", "OHM", "OHMS", "RESISTANCE", "R", "RESISTANCE2W", "OHMS2W"}:
                                args["function"] = "RES"
                            if requested_dmm:
                                # The user's explicit DMM function and range win.
                                args.update(requested_dmm)
                        allowed_fields = tool_properties.get(name)
                        if allowed_fields:
                            # Small models echo earlier results (measured_voltage_v,
                            # power_w, ...) back as arguments. Drop anything the tool
                            # schema does not define so duplicates are recognised.
                            args = {key: value for key, value in args.items() if key in allowed_fields}
                        if (name == "scope_wgen" and args.get("enabled") is False
                                and _ALL_SOURCES_OFF.search(user_message)
                                and not re.search(r"\b(?:gen\s*out|wavegen|wave\s*gen|scope\s+generator)\b",
                                                  user_message, re.IGNORECASE)):
                            # "Turn everything off" switches Gen Out off without
                            # reprogramming it with values the model made up.
                            args = {key: value for key, value in args.items() if key in {"enabled", "device_id"}}
                        if name == "psu_configure":
                            self._drop_unrequested_psu_fields(args, user_message)
                        self._fill_from_current_state(name, args)
                        _correct_unit_slips(name, args, requested_values)
                        _enforce_typed_values(name, args, user_message)
                        if name == "dmm_run" and not isinstance(args.get("running"), bool):
                            dmm_text = " ".join(c for c, _a in _device_clauses(user_message.lower(), "dmm"))
                            if re.search(_DMM_STOP_WORDS, dmm_text):
                                args["running"] = False
                            elif re.search(_DMM_RUN_WORDS, dmm_text):
                                args["running"] = True
                        if name in {"psu_output", "fgen_output"} and not isinstance(args.get("enabled"), bool):
                            inferred = _infer_output_state(user_message)
                            if inferred is not None:
                                args["enabled"] = inferred
                        if name in {"psu_configure", "psu_protection"} and not user_mentions_protection:
                            # Never let a model disable OVP unless the user asked about
                            # protection settings. OCP follows the bench default
                            # (_drop_unrequested_psu_fields): on, it trips an LED in CC.
                            if args.get("ovp_enabled") is False:
                                args["ovp_enabled"] = True
                        if (name == "scope_wgen" and args.get("enabled") is True
                                and not _user_requests_scope_wgen_enabled(user_message)):
                            # A "Set Gen Out" request configures the built-in
                            # generator, but leaves its output disabled unless
                            # the user explicitly asks to turn it on.
                            args["enabled"] = False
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
                        if name == "matrix_command" and args.get("command") == "STATE?":
                            signature = f"{signature}:{matrix_revision}"
                        is_transition_call = str(tool_call.id).startswith(("safe-off-", "safe-resistance-"))
                        if not is_transition_call and signature in dispatched_signatures \
                                and signature not in successful_control_signatures and signature not in refused_signatures:
                            # Identical call issued more than once in one batch.
                            return tool_call, {
                                "status": "ok", "duplicate": True,
                                "reason": "Identical request in the same batch was executed once; use that result.",
                            }, name, args
                        dispatched_signatures.add(signature)
                        refusal_key = f"{name}:{args.get('device_id', '')}:{args.get('channel', '')}"
                        previous = safety_refused.get(refusal_key)
                        after_refusal = previous is not None
                        if previous is None and name in _OVERWRITE_GUARDED_TOOLS and not is_transition_call:
                            previous = configured_this_turn.get(refusal_key)
                        if previous is not None and signature not in refused_signatures:
                            changed = [field for field, value in args.items()
                                       if isinstance(value, (int, float)) and not isinstance(value, bool)
                                       and previous["args"].get(field) != value]
                            requested_si = {round(si, 12) for values in requested_values.values() for _raw, si in values}
                            if any(round(float(args[field]), 12) not in requested_si for field in changed):
                                previous_id = previous.get("call_id")
                                citation = f" (refusal call_id {previous_id})" if previous_id is not None else ""
                                reason = ("A different value was not substituted after the safety refusal"
                                          f"{citation}; ask the user for an in-range value." if after_refusal else
                                          "Not applied: it would overwrite settings made earlier in this turn"
                                          f"{citation.replace('refusal ', '')} with values the user did not request.")
                                return tool_call, {
                                    "status": "refused", "duplicate": True, "blocked_by_call_id": previous_id,
                                    "reason": reason,
                                }, name, args
                        read_key = _reading_key(name, args)
                        if read_key is not None and read_key in readings_taken and not is_transition_call:
                            force_final_after_duplicate = True
                            previous_id = readings_taken[read_key]
                            return tool_call, {
                                "status": "ok", "duplicate": True, "blocked_by_call_id": previous_id,
                                "reason": f"This reading was already taken this turn (call_id {previous_id}); "
                                          "use that result and give the final report.",
                            }, name, args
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
                        is_safety_transition = str(tool_call.id).startswith("safe-off-") or str(tool_call.id).startswith("safe-resistance-")
                        matrix_blocked = name == "matrix_command" and not matrix_command_authorized(args.get("command"), user_message)
                        other_blocked = (name in _MUTATING_TOOLS and not is_safety_transition
                                         and not _user_authorized_control(name, args, auth_message))
                        if matrix_blocked or other_blocked:
                            unauthorized_control_attempt = True
                            if signature in refused_signatures:
                                previous_id = refused_signatures[signature].get("call_id")
                                return tool_call, {
                                    "status": "refused", "duplicate": True, "blocked_by_call_id": previous_id,
                                    "reason": "Repeated control request suppressed; it was already blocked as not requested.",
                                }, name, args
                            device_id = "matrix" if matrix_blocked else str(args.get("device_id", self.broker.primary_device_id))
                            refusal = "Control was blocked because this prompt did not explicitly request this instrument change."
                            call_id = None
                            run_id = self.status.get("run_id") if isinstance(self.status, dict) else None
                            if run_id is not None:
                                try:
                                    with DataStore(DB_PATH) as audit_store:
                                        call_id = audit_store.log_call(
                                            int(run_id), name, args, "refused", {"status": "refused"},
                                            refusal, 0.0, source="llm", device_id=device_id,
                                        )
                                except Exception:
                                    logging.exception("Could not audit blocked unrequested control tool %s", name)
                            blocked = {"status": "refused", "device_id": device_id, "reason": refusal}
                            if call_id is not None:
                                blocked["call_id"] = call_id
                            refused_signatures[signature] = blocked
                            blocked_controls.append((name, call_id))
                            return tool_call, blocked, name, args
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
                        if (source_enable and name in {"psu_output", "fgen_output"}
                                and requested_source_settings.get(name)
                                and not any(key.startswith(f"{name.split('_', 1)[0]}_configure:")
                                            for key in configured_this_turn)):
                            # Never switch on an output still holding its old
                            # settings when this prompt asked for new ones.
                            instrument = "PSU" if name == "psu_output" else "function generator"
                            repeated = name in configure_first_refused
                            configure_first_refused.add(name)
                            if repeated:
                                force_final_after_duplicate = True  # asked again: end tool use and report
                            return tool_call, {
                                "status": "refused", "configure_first": True, "duplicate": repeated,
                                "reason": f"{instrument} output not enabled: the settings this prompt requested "
                                          f"({requested_source_settings[name]}) have not been applied yet. "
                                          f"Configure the {instrument} first.",
                            }, name, args
                        payload = await self.scope_tool(name, args, "llm")
                        if isinstance(payload, dict) and payload.get("status") == "ok":
                            successful_control_signatures[signature] = payload
                            if name == "matrix_command" and args["command"] not in MATRIX_READ_COMMANDS:
                                matrix_revision += 1
                            if read_key is not None:
                                readings_taken[read_key] = payload.get("call_id")
                            elif name in _MUTATING_TOOLS:
                                # A setting changed: earlier readings are stale.
                                readings_taken.clear()
                                for stale in [key for key in successful_control_signatures
                                              if key.split(":", 1)[0] in _READING_TOOLS]:
                                    del successful_control_signatures[stale]
                            if name in _OVERWRITE_GUARDED_TOOLS:
                                configured_this_turn[refusal_key] = {"args": dict(args), "call_id": payload.get("call_id")}
                        if (name == "dmm_configure" and str(args.get("function", "")).upper() == "RES"
                                and isinstance(payload, dict) and payload.get("status") == "ok"):
                            dmm_res_configured = True
                        if (name == "scope_set_timebase" and isinstance(payload, dict)
                                and payload.get("status") == "ok"):
                            successful_timebase_calls[signature] = payload
                        if (isinstance(payload, dict) and payload.get("status") == "ok"
                                and name in {"psu_output", "fgen_output", "scope_wgen"} and args.get("enabled") is False):
                            # A source went off: enables refused only because a source was on may be retried.
                            for key, entry in list(safety_refused.items()):
                                if entry.get("interlock"):
                                    refused_signatures.pop(entry.get("signature"), None)
                                    del safety_refused[key]
                        if isinstance(payload, dict) and payload.get("status") == "refused":
                            refused_signatures[signature] = payload
                            safety_refused[refusal_key] = {"args": dict(args), "call_id": payload.get("call_id"),
                                                           "signature": signature,
                                                           "interlock": "source output" in str(payload.get("reason", ""))}
                            reason = str(payload.get("reason", ""))
                            if source_enable and "DMM is configured for resistance" in reason:
                                resistance_blocked_sources[device_id] = payload.get("call_id")
                                # A hard source/resistance interlock is final for this turn.
                                # Force a no-tools summary so the model cannot burn the
                                # remaining budget retrying the same unsafe enable.
                                force_final_after_duplicate = True
                                interlock_final = True
                    except Exception as exc:
                        payload = {"status": "error", "reason": str(exc)}
                    return tool_call, payload, name, args

                dispatched_signatures.clear()  # duplicate detection is per batch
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
                if unauthorized_control_attempt and not stop_reason:
                    # Feed the refusal back so the model can finish the work the
                    # user did ask for. A second round of unrequested control
                    # attempts ends tool use for this turn.
                    unauthorized_control_attempt = False
                    unauthorized_rounds += 1
                    if unauthorized_rounds >= 2:
                        skill = None if skill_nudged else _missing_skill(user_message, turn_messages)
                        if skill:
                            # The model tried to do a requested sweep by hand (scope or fgen
                            # settings it was not asked for). Point it at the skill once.
                            skill_nudged = True
                            self.history.append({"role": "user", "content": _skill_nudge(skill)})
                            continue
                        force_final = True
                        continue
                safety_refusals = sum(
                    1 for item in turn_messages
                    if item.get("status") == "refused" and isinstance(item.get("result"), dict)
                    and not item["result"].get("configure_first")
                    and not str(item["result"].get("reason", "")).startswith("Control was blocked"))
                total_refusals = sum(1 for item in turn_messages if item.get("status") == "refused")
                if (safety_refusals >= MAX_SAFETY_REFUSALS or total_refusals >= MAX_TOTAL_REFUSALS) and not stop_reason:
                    # Runbook C: an agent that keeps hitting the limits ends its
                    # run and reports, instead of trying more values.
                    force_final = True
                    interlock_final = True  # no bridge follow-up rounds either
                    continue
                if stop_reason:
                    if stop_reason == "Tool-call safety cap reached." and force_final_after_duplicate:
                        stop_reason = None
                        force_final = True
                        cap_final = True
                        continue
                    last_id = sorted(valid_ids)[-1] if valid_ids else None
                    citation = f" [call_id: {last_id}]" if last_id is not None else ""
                    final_reply = f"Run stopped safely: {stop_reason}{citation}"
                    self.history.append({"role": "assistant", "content": final_reply})
                    break
                if force_final_after_duplicate:
                    force_final = True

            final_reply = normalize_report_citations(final_reply).rstrip()
            # The bridge writes the authoritative change list below; drop any
            # imitation the model produced from earlier replies.
            final_reply = re.sub(r"(?im)^[ \t]*\**(?:changes applied:|executed calls:|not executed \(your prompt|"
                                 r"not done \(requested|refused \w+:).*$\n?", "", final_reply).strip()
            for item in turn_messages:
                result = item.get("result") if isinstance(item.get("result"), dict) else {}
                verdict = (result.get("analysis") or {}).get("summary") if isinstance(result.get("analysis"), dict) else None
                if item.get("tool") in {"run_iv_sweep", "run_freq_sweep"} and item.get("status") == "ok" and verdict \
                        and verdict not in final_reply:
                    # The model sometimes talks about something else; the measured answer comes first.
                    final_reply = f"**Sweep result:** {verdict}" + (f"\n\n{final_reply}" if final_reply else "")
            if blocked_controls:
                blocked_text = "Not executed (your prompt did not ask for these changes): " + ", ".join(
                    f"{tool}" + (f" [call_id: {call_id}]" if call_id is not None else "")
                    for tool, call_id in blocked_controls
                ) + "."
                final_reply = f"{final_reply}\n\n{blocked_text}" if final_reply else blocked_text
            not_done = [
                f"{tool}({', '.join(f'{key}={value}' for key, value in args.items() if key != 'device_id')})"
                for tool, args in _missing_requested_calls(user_message, turn_messages, [], self._wgen_enabled())
                if tool in _MUTATING_TOOLS
            ]
            if not_done:
                final_reply = (f"{final_reply}\n\n" if final_reply else "") + (
                    "Not done (requested, but no successful call this turn): " + "; ".join(not_done) + ".")
            for grounded_line in _grounded_summary(user_message, turn_messages):
                if grounded_line not in final_reply:
                    final_reply = f"{final_reply}\n\n{grounded_line}" if final_reply else grounded_line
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
            # The model sees the full chat history and may cite a real call
            # from an earlier turn. Keep requiring every call from this turn,
            # while accepting historical IDs only if this live session actually
            # executed them.
            citation_scope.update(cited_ids & self.executed_call_ids)
            if not valid_ids and not cited_ids:
                passed, details = True, "No instrument tool calls were made; citations were not required."
            else:
                passed, details = verify_report_citations(final_reply, citation_scope)
            self._trim_history()
            return {
                "reply": final_reply,
                "tool_calls": turn_messages,
                "citation_check": {"passed": passed, "details": details},
                "latest_screenshot": latest_screenshot,
            }

    def _wgen_enabled(self) -> bool:
        """Whether the scope Gen Out is known to be on."""
        wgen = self.broker.state.get("wgen") if isinstance(self.broker.state, dict) else None
        return isinstance(wgen, dict) and wgen.get("enabled") is True

    def _drop_unrequested_psu_fields(self, args: dict[str, Any], message: str) -> None:
        """Keep the PSU voltage or current limit the user did not ask to change.

        "Set the PSU to 5 V" must not also change the current limit to a value
        the model made up. A field is dropped (and then refilled from the
        instrument's last known state) only when the PSU clauses of the prompt
        give no value and no word for it.
        """
        # OCP on trips the output as soon as a part reaches the limit (an LED in
        # CC): the model may change it only when the prompt asks about OCP.
        if not re.search(r"\bocp\b|over[\s-]*current", message, re.IGNORECASE):
            # Set it, not drop it: the cached state can still say OCP on.
            psu_limits = (self.safety_limits.get("devices") or {}).get("psu") or {}
            args["ocp_enabled"] = bool(psu_limits.get("ocp_enabled_default", True))
        text = " ".join(clause for clause, _actionable in _device_clauses(message.lower(), "psu"))
        if not text:
            return  # follow-up turn without the PSU named: leave the model's call alone
        text = re.sub(r"\b(?:ovp|over[\s-]*voltage(?:\s+protection)?)\b\s*(?:level|threshold)?\s*"
                      r"(?:at|of|to|=|:)?\s*\d+(?:\.\d+)?\s*m?v\b", " ", text)
        kinds = {_UNIT_KIND[match.group("unit").lower()][0] for match in _VALUE_WITH_UNIT.finditer(text)}
        # "measure its voltage and current" asks for a reading, not a setting.
        text = re.sub(r"\b(?:measure|read|report|check|show|get|tell|what)\w*\b[^,.;]*", " ", text)
        device = self.broker.devices.get(str(args.get("device_id", "psu")))
        state = device.state if device is not None else {}
        checks = (("voltage_v", "voltage", r"\bvolt(?:age|s)?\b"),
                  ("current_limit_a", "current", r"\b(?:current|limit|amps?|amperes?|milliamps?)\b"))
        for field, kind, words in checks:
            if (field in args and kind not in kinds and not re.search(words, text)
                    and state.get(field) is not None):
                del args[field]

    def _fill_dmm_from_current_state(self, args: dict[str, Any]) -> None:
        """"Now change it to auto range" must keep the DMM function and NPLC.

        The tool defaults (DCV, AUTO, NPLC 1, ...) would otherwise reset every
        setting the call left out. Only values that pass limits.yaml are copied;
        the range and null settings belong to one function, so they are kept
        only while the function stays the same.
        """
        device = self.broker.devices.get(str(args.get("device_id", "dmm")))
        current = device.state if device is not None else None
        if not isinstance(current, dict):
            return
        limits = (self.safety_limits.get("devices") or {}).get("dmm") or {}
        current_function = str(current.get("function") or "").upper()
        if "function" not in args and current_function in {"DCV", "RES"}:
            args["function"] = current_function
        same_function = str(args.get("function", "")).upper() == current_function
        nplc = current.get("nplc")
        if ("nplc" not in args and isinstance(nplc, (int, float)) and not isinstance(nplc, bool)
                and float(nplc) in [float(value) for value in limits.get("allowed_nplc", [])]):
            args["nplc"] = float(nplc)
        if "auto_zero" not in args and isinstance(current.get("auto_zero"), bool):
            args["auto_zero"] = current["auto_zero"]
        if ("trigger_mode" not in args
                and current.get("trigger_mode") in limits.get("allowed_trigger_modes", ["AUTO", "SINGLE", "HOLD"])):
            args["trigger_mode"] = current["trigger_mode"]
        if not same_function:
            return
        current_range = current.get("range")
        maximum = limits.get("max_voltage_v" if current_function == "DCV" else "max_resistance_ohm")
        if "range_value" not in args and (
                str(current_range).upper() == "AUTO"
                or (isinstance(current_range, (int, float)) and not isinstance(current_range, bool)
                    and maximum is not None and 0.001 <= float(current_range) <= float(maximum))):
            args["range_value"] = "AUTO" if str(current_range).upper() == "AUTO" else float(current_range)
        if "null_enabled" not in args and isinstance(current.get("null_enabled"), bool):
            args["null_enabled"] = current["null_enabled"]
        null_offset = current.get("null_offset")
        if ("null_offset" not in args and isinstance(null_offset, (int, float)) and not isinstance(null_offset, bool)
                and abs(float(null_offset)) <= float(limits.get("max_null_offset_v", 0.0))):
            args["null_offset"] = float(null_offset)

    def _fill_from_current_state(self, name: str, args: dict[str, Any]) -> None:
        """Make partial configure calls change only the fields the model sent.

        The MCP schemas default voltage/current/amplitude to 0 or 1, so a call
        such as psu_configure(device_id="psu") would silently reset the PSU to
        0 V / 0 A. Missing fields are filled from the instrument's last known
        state instead.
        """
        fields: tuple[str, ...]
        current: dict[str, Any] | None = None
        if name == "psu_configure":
            fields = ("voltage_v", "current_limit_a", "ovp_enabled", "ovp_level_v", "ocp_enabled")
            device = self.broker.devices.get(str(args.get("device_id", "psu")))
            current = device.state if device is not None else None
        elif name == "fgen_configure":
            fields = ("function", "freq_hz", "vpp", "offset_v", "load", "phase_deg", "duty_cycle")
            device = self.broker.devices.get(str(args.get("device_id", "fgen")))
            channels = device.state.get("channels", {}) if device is not None else {}
            channel = args.get("channel", 1)
            current = channels.get(channel) or channels.get(str(channel)) if isinstance(channels, dict) else None
        elif name == "scope_wgen":
            fields = ("function", "freq_hz", "vpp", "offset_v")
            current = self.broker.state.get("wgen") if isinstance(self.broker.state, dict) else None
        elif name == "dmm_configure":
            self._fill_dmm_from_current_state(args)
            return
        else:
            return
        if not isinstance(current, dict):
            return
        # Front-panel settings can sit above the bench limits (for example OVP
        # 22 V on a 12 V bench). A field the caller did not send is copied down
        # to the limit, the protective direction, instead of making the whole
        # request fail on a value nobody asked for.
        ceilings = {}
        if name == "psu_configure":
            psu_limits = (self.safety_limits.get("devices") or {}).get("psu") or {}
            ceilings = {"ovp_level_v": psu_limits.get("max_ovp_v"),
                        "current_limit_a": psu_limits.get("max_current_limit_a")}
        for field in fields:
            if field not in args and current.get(field) is not None:
                value = current[field]
                ceiling = ceilings.get(field)
                if ceiling is not None and isinstance(value, (int, float)) and value > ceiling:
                    value = ceiling
                if field == "load":
                    try:
                        value = normalize_fgen_load(value)
                    except ValueError:
                        continue
                if field == "function" and name == "fgen_configure":
                    value = str(value).upper()[:4].rstrip()
                    value = {"SIN": "SIN", "SINU": "SIN", "SQU": "SQU", "SQUA": "SQU", "RAMP": "RAMP",
                             "PULS": "PULS", "NOIS": "NOIS", "DC": "DC"}.get(value, value)
                args[field] = value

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


def _audit_bridge_refusal(run_id, tool, device_id, source, arguments, reason) -> int | None:
    if run_id is not None:
        try:
            with DataStore(DB_PATH) as store:
                return store.log_call(run_id, tool, arguments, "refused", None, reason, 0.0,
                                      source=source, device_id=device_id)
        except sqlite3.Error:
            logging.exception("Could not audit rejected %s request", tool)
    return None


def _set_audit_source(result: dict[str, Any], source: str) -> None:
    call_id = result.get("call_id")
    if call_id and DB_PATH.exists():
        try:
            with sqlite3.connect(DB_PATH, timeout=2.0) as connection:
                connection.execute("UPDATE calls SET source = ? WHERE id = ?", (source, int(call_id)))
        except sqlite3.Error:
            logging.exception("Could not tag audit source for call %s", call_id)


async def _switch_off_when_unattended(reason: str) -> None:
    """Nobody is signed in any more: switch every source off."""
    if not AUTH.enabled or AUTH.active_count() or runtime.session is None:
        return
    try:
        result = await runtime.scope_tool("all_off", {}, "system")
        logging.getLogger("benchbridge.auth").warning("%s: all sources switched off (%s)", reason, result.get("status"))
    except Exception as exc:  # the watchdog and the startup protection still apply
        logging.getLogger("benchbridge.auth").error("%s: all_off failed: %s", reason, exc)


async def _session_expiry_loop() -> None:
    while True:
        await asyncio.sleep(AUTH_CHECK_INTERVAL_S)
        expired = AUTH.pop_expired()
        if expired:
            await _switch_off_when_unattended(
                "Session time limit reached for " + ", ".join(sorted({s.username for s in expired})))


@asynccontextmanager
async def lifespan(_: FastAPI):
    if AUTH.enabled:
        AUTH.write_service_token()
        for role in AUTH.using_default_passwords:
            logging.getLogger("benchbridge.auth").warning(
                "BENCH_%s_PASSWORD is not set: the %s account uses the old default password. Set it in .env.",
                role.upper(), role)
    await runtime.start()
    expiry_task = asyncio.create_task(_session_expiry_loop())
    try:
        yield
    finally:
        expiry_task.cancel()
        await runtime.close()


app = FastAPI(title="BenchBridge Console API", lifespan=lifespan)


@app.exception_handler(RequestValidationError)
async def audit_instrument_validation(request: Request, exc: RequestValidationError) -> JSONResponse:
    response = await request_validation_exception_handler(request, exc)
    group = request.url.path.split("/")[3:4] if request.url.path.startswith("/api/v1/") else []
    run_id = runtime.status.get("run_id")
    if run_id and group and group[0] in {"scope", "psu", "fgen", "dmm", "matrix", "skills", "bench"}:
        kind = group[0]
        device_id = request.path_params.get("device_id", "system" if kind in {"skills", "bench"} else kind)
        reason = "; ".join(
            f"{'.'.join(map(str, error['loc']))}: {error['msg']}" for error in exc.errors()
        )
        call_id = _audit_bridge_refusal(run_id, request.scope["route"].name, device_id,
                                        _request_source.get(), {"path": request.url.path}, reason)
        if call_id:
            response.headers["X-BenchBridge-Call-Id"] = str(call_id)
    return response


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


@app.middleware("http")
async def require_login(request: Request, call_next):
    if not AUTH.allowed(request.url.path, request.cookies.get(COOKIE_NAME), request.headers.get("Authorization")):
        return JSONResponse({"detail": "Sign in required (session missing or expired)."}, status_code=401)
    return await call_next(request)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/screenshots", StaticFiles(directory=SCREENSHOT_DIR), name="screenshots")


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)
    role: Literal["student", "admin"] | None = None


def _session_body(session: Any) -> dict[str, Any]:
    return {"username": session.username, "role": session.role,
            "expires_at": session.expires_at, "session_minutes": AUTH.session_s / 60.0}


@app.post("/api/auth/login")
async def auth_login(request: LoginRequest) -> JSONResponse:
    try:
        token, session = await asyncio.to_thread(AUTH.login, request.username, request.password, request.role)
    except LoginError as exc:
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    response = JSONResponse(_session_body(session))
    response.set_cookie(COOKIE_NAME, token, max_age=int(AUTH.session_s), httponly=True, samesite="strict", path="/")
    return response


@app.get("/api/auth/me")
async def auth_me(request: Request) -> dict[str, Any]:
    if not AUTH.enabled:
        return {"username": "local", "role": "admin", "expires_at": None, "auth": "off"}
    session = AUTH.session(request.cookies.get(COOKIE_NAME))
    if session is None:
        raise HTTPException(status_code=401, detail="Sign in required (session missing or expired).")
    return _session_body(session)


@app.post("/api/auth/logout")
async def auth_logout(request: Request) -> JSONResponse:
    ended = AUTH.logout(request.cookies.get(COOKIE_NAME))
    response = JSONResponse({"ok": True})
    response.delete_cookie(COOKIE_NAME, path="/")
    if ended is not None:
        await _switch_off_when_unattended(f"{ended.username} logged out")
    return response


class SimPartRequest(BaseModel):
    part: str = Field(min_length=1, max_length=40)


def _require_sim_admin(request: Request) -> None:
    """The answer stays away from the agent, OpenCode (service token) and students."""
    if BACKEND != "sim":
        raise HTTPException(status_code=404, detail="Only available on the simulator backend.")
    if not AUTH.enabled:
        return
    session = AUTH.session(request.cookies.get(COOKIE_NAME))
    if session is None or session.role != "admin":
        raise HTTPException(status_code=403, detail="Only an admin can see or change the simulated part.")


@app.get("/api/v1/sim/part")
async def get_sim_part(request: Request) -> dict[str, Any]:
    _require_sim_admin(request)
    from sim.bench_model import BENCH, part_choices
    return {**BENCH.describe(), "choices": part_choices()}


@app.post("/api/v1/sim/part")
async def set_sim_part(body: SimPartRequest, request: Request) -> dict[str, Any]:
    _require_sim_admin(request)
    from sim.bench_model import BENCH, part_choices
    if body.part.strip().lower() not in {choice["name"] for choice in part_choices()}:
        raise HTTPException(status_code=400, detail=f"Unknown part {body.part!r}.")
    # Change parts only with every source off, as on the real bench.
    if runtime.session is not None:
        await runtime.scope_tool("all_off", {}, "system")
    session = AUTH.session(request.cookies.get(COOKIE_NAME)) if AUTH.enabled else None
    BENCH.set_dut(body.part)
    state = _record_sim_part(session.username if session else "local")
    return {**state, "choices": part_choices()}


@app.get("/api/health")
async def get_health() -> dict[str, Any]:
    """Liveness for the safety watchdog: the API and its instrument session are up."""
    if runtime.session is None:
        raise HTTPException(status_code=503, detail=runtime.start_error or "Bench service is not connected")
    return {"ok": True, "backend": BACKEND, "public_demo": PUBLIC_DEMO}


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
    if _request_source.get() in {"opencode", "llm"}:
        result = await runtime.scope_tool("bench_devices", {}, "api")
        result["devices"] = runtime.broker.snapshot_devices()
        return result
    return {"devices": runtime.broker.snapshot_devices()}


@app.get("/api/v1/safety/guide")
async def get_safety_guide() -> dict[str, Any]:
    """Return configured safety rules and live instrument conflicts for the portal."""
    if runtime.session is not None:
        state_reads = [
            ("scope_read_state", {}),
            ("psu_state", {"device_id": "psu"}),
            ("fgen_state", {"device_id": "fgen", "channel": 1}),
            ("fgen_state", {"device_id": "fgen", "channel": 2}),
            ("dmm_state", {"device_id": "dmm"}),
        ]
        for tool_name, arguments in state_reads:
            try:
                await runtime.scope_tool(tool_name, arguments, "api")
            except Exception:
                # The current per-device snapshot below carries the connection
                # error; one unreachable device must not hide other warnings.
                continue
    limits = runtime.broker.safety_limits or runtime.safety_limits
    policy = runtime.broker.source_policy
    devices = runtime.broker.snapshot_devices()
    by_id = {device["device_id"]: device for device in devices}

    active_sources: list[str] = []
    psu = by_id.get("psu", {})
    if bool(psu.get("state", {}).get("output_enabled")):
        active_sources.append("psu")
    fgen_state = by_id.get("fgen", {}).get("state", {})
    fgen_channels = fgen_state.get("channels", {})
    if bool(fgen_state.get("output_enabled")) or bool(fgen_state.get("channel_output_enabled")) or any(
        bool(channel.get("channel_output_enabled", channel.get("output_enabled", False)))
        for channel in fgen_channels.values() if isinstance(channel, dict)
    ):
        active_sources.append("fgen")
    scope_state = by_id.get(runtime.broker.primary_device_id, {}).get("state", {})
    if bool(scope_state.get("wgen", {}).get("enabled")):
        active_sources.append(runtime.broker.primary_device_id)

    issues: list[dict[str, Any]] = []
    for device in devices:
        if device.get("enabled") and not device.get("connected"):
            issues.append({
                "id": f"offline:{device['device_id']}", "severity": "error",
                "device_id": device["device_id"], "title": f"{device['device_id']} is offline",
                "detail": device.get("error") or "Connection is unavailable or could not be verified.",
                "resolution": "Check instrument power, LAN cabling/address, VISA_RESOURCE configuration, then reconnect and verify identity.",
            })
    dmm_state = by_id.get("dmm", {}).get("state", {})
    if dmm_state.get("function") == "RES" and active_sources:
        issues.append({
            "id": "dmm-res-source-conflict", "severity": "error", "device_id": "dmm",
            "title": "DMM resistance mode conflicts with active source output",
            "detail": f"DMM is in RES mode while these sources are active: {', '.join(active_sources)}.",
            "resolution": "Turn off and verify every source output (PSU, FGEN channels, and scope WaveGen) before resistance measurements.",
        })
    if not policy["allow_simultaneous_sources"] and len(active_sources) > 1:
        issues.append({
            "id": "single-source-conflict", "severity": "error", "device_id": None,
            "title": "Multiple source outputs are active under single-source policy",
            "detail": f"Active sources: {', '.join(active_sources)}.",
            "resolution": "Disable all but the one source required for this shared-bus wiring, then verify each output state.",
        })

    device_limits = limits.get("devices", {})
    psu_limits = device_limits.get("psu", {})
    psu_state = psu.get("state", {})
    for field, minimum_key, maximum_key, unit in (
        ("voltage_v", "min_voltage_v", "max_voltage_v", "V"),
        ("current_limit_a", "min_current_limit_a", "max_current_limit_a", "A"),
        ("ovp_level_v", "min_ovp_v", "max_ovp_v", "V"),
    ):
        value = psu_state.get(field)
        minimum, maximum = psu_limits.get(minimum_key), psu_limits.get(maximum_key)
        if isinstance(value, (int, float)) and minimum is not None and maximum is not None and not minimum <= value <= maximum:
            output_active = bool(psu_state.get("output_enabled"))
            issues.append({
                "id": f"psu-limit:{field}", "severity": "error" if output_active else "warning",
                "device_id": "psu", "title": f"Stored PSU {field} is outside the configured limit",
                "detail": f"Readback is {value} {unit}; allowed range is {minimum} to {maximum} {unit}.",
                "resolution": "Keep the PSU output OFF and configure this value within the displayed range before enabling it.",
            })
    if psu_state and psu_state.get("output_enabled") and not psu_state.get("ovp_enabled", False):
        issues.append({
            "id": "psu-ovp-disabled", "severity": "error", "device_id": "psu",
            "title": "PSU output is on with OVP disabled",
            "detail": "The output enable policy requires overvoltage protection.",
            "resolution": "Turn the output off, enable OVP within configured limits, and verify the protection state before enabling again.",
        })

    fgen_limits = device_limits.get("fgen", {})
    fgen_channels = fgen_state.get("channels", {})
    if not fgen_channels and any(key in fgen_state for key in ("freq_hz", "vpp", "offset_v")):
        fgen_channels = {str(fgen_state.get("channel", 1)): fgen_state}
    for channel_id, channel_state in fgen_channels.items():
        if not isinstance(channel_state, dict):
            continue
        channel = str(channel_id)
        output_active = bool(channel_state.get("channel_output_enabled", channel_state.get("output_enabled", False)))
        waveform = str(channel_state.get("function", "SIN")).upper()
        if waveform not in fgen_limits.get("allowed_functions", []):
            issues.append({
                "id": f"fgen-limit:{channel}:function", "severity": "error" if output_active else "warning",
                "device_id": "fgen", "title": f"FGEN CH{channel} waveform is outside the configured allowlist",
                "detail": f"Readback is {waveform}; allowed waveforms are {fgen_limits.get('allowed_functions', [])}.",
                "resolution": "Keep that channel output off and configure an allowed waveform.",
            })
        numeric_limits = [
            ("freq_hz", "min_freq_hz", "max_freq_hz", "Hz"),
            ("vpp", "min_vpp", "max_vpp", "Vpp"),
            ("offset_v", "min_offset_v", "max_offset_v", "V"),
            ("phase_deg", "min_phase_deg", "max_phase_deg", "degrees"),
            ("duty_cycle", "min_duty_cycle", "max_duty_cycle", "%"),
        ]
        for field, minimum_key, maximum_key, unit in numeric_limits:
            value = channel_state.get(field)
            minimum, maximum = fgen_limits.get(minimum_key), fgen_limits.get(maximum_key)
            if field == "freq_hz" and waveform in {"DC", "NOIS"}:
                continue
            if isinstance(value, (int, float)) and minimum is not None and maximum is not None and not minimum <= value <= maximum:
                issues.append({
                    "id": f"fgen-limit:{channel}:{field}", "severity": "error" if output_active else "warning",
                    "device_id": "fgen", "title": f"Stored FGEN CH{channel} {field} is outside the configured limit",
                    "detail": f"Readback is {value} {unit}; allowed range is {minimum} to {maximum} {unit}.",
                    "resolution": "Keep this channel output OFF and configure the value within the displayed range before enabling it.",
                })
        load = str(channel_state.get("load", "")).upper()
        allowed_loads = [str(value).upper() for value in fgen_limits.get("allowed_loads", [])]
        load_allowed = load in allowed_loads
        if load and allowed_loads and not load_allowed:
            try:
                numeric_load = float(load)
                load_allowed = any(float(allowed) == numeric_load for allowed in allowed_loads)
            except ValueError:
                pass
        if load and allowed_loads and not load_allowed:
            issues.append({
                "id": f"fgen-limit:{channel}:load", "severity": "error" if output_active else "warning",
                "device_id": "fgen", "title": f"Stored FGEN CH{channel} load is outside the configured allowlist",
                "detail": f"Readback is {load}; allowed loads are {allowed_loads}.",
                "resolution": "Keep this channel output OFF and select an allowed output load.",
            })

    wgen_limits = limits.get("scope", {}).get("wgen", {})
    wgen_state = scope_state.get("wgen", {})
    if isinstance(wgen_state, dict) and wgen_state.get("enabled"):
        for field, minimum_key, maximum_key, unit in (
            ("freq_hz", "min_freq_hz", "max_freq_hz", "Hz"),
            ("vpp", "min_vpp", "max_vpp", "Vpp"),
            ("offset_v", "min_offset_v", "max_offset_v", "V"),
        ):
            value = wgen_state.get(field)
            minimum, maximum = wgen_limits.get(minimum_key), wgen_limits.get(maximum_key)
            if isinstance(value, (int, float)) and minimum is not None and maximum is not None and not minimum <= value <= maximum:
                issues.append({
                    "id": f"scope-wgen-limit:{field}", "severity": "error", "device_id": runtime.broker.primary_device_id,
                    "title": f"Active scope WaveGen {field} is outside the configured limit",
                    "detail": f"Readback is {value} {unit}; allowed range is {minimum} to {maximum} {unit}.",
                    "resolution": "Disable scope WaveGen and configure the value within the displayed range before enabling it.",
                })

    psu_state = psu.get("state", {}) if isinstance(psu.get("state"), dict) else {}
    if psu.get("connected") and psu_state.get("error_active"):
        issues.append({
            "id": "psu-error", "severity": "error", "device_id": "psu",
            "title": "PSU reports an error or a protection trip",
            "detail": f"PSU error: {psu_state.get('error') or 'unknown'}. A latched over-current or over-voltage trip "
                      "keeps the output off.",
            "resolution": "Check the circuit for a short or a part at the current limit, then press CLEAR ERROR / TRIP "
                          "in the PSU panel.",
        })

    source_rules = [
        {
            "id": "source-concurrency", "title": "Source output concurrency",
            "mode": policy["mode"], "allow_simultaneous_sources": policy["allow_simultaneous_sources"],
            "sources": policy["source_ids"], "description": policy["wiring_description"],
            "resolution": "Turn the active source off (or press ALL OFF) before switching another one on. Only the bench "
                          "admin may change this policy, and only for wiring reviewed for separate circuits.",
        },
        {
            "id": "value-limits", "title": "Every value is checked against the limits",
            "description": "Each request from the AI, the portal or the API is checked against safety/limits.yaml before "
                           "anything is sent; a separate breach monitor checks every instrument write again.",
            "resolution": "Out-of-range requests are refused and nothing changes. Use a value inside the limits listed below.",
        },
        {
            "id": "explicit-request", "title": "The AI changes only what you asked for",
            "description": "Sofie may change an instrument setting only when the prompt clearly asks for that change. "
                           "Unclear wording or a typo (\"turn of\" for \"turn off\") is refused, not guessed.",
            "resolution": "Name the instrument and the change, for example \"Turn off scope CH2\" or "
                          "\"Set the PSU to 3 V with a 10 mA current limit\".",
        },
        {
            "id": "psu-protection", "title": "PSU current limit and protection",
            "description": "The current limit (constant-current mode) and over-voltage protection are always on. "
                           f"Over-current protection is {'on' if limits.get('devices', {}).get('psu', {}).get('ocp_enabled_default', True) else 'off'} "
                           "by default: on this E36103B it trips at switch-on, and the current limit already protects "
                           "the part. The AI may change it only when the prompt mentions OCP.",
            "resolution": "After a protection trip the output stays off: check the circuit, then press CLEAR ERROR / TRIP "
                          "in the PSU panel.",
        },
        {
            "id": "ai-refusal-stop", "title": "The AI stops after repeated refusals",
            "description": f"After {MAX_SAFETY_REFUSALS} limit refusals, or {MAX_TOTAL_REFUSALS} refusals of any kind, "
                           "in one request, Sofie stops trying other values and reports instead.",
            "resolution": "Read the refusal reasons in the reply and ask again with allowed values.",
        },
        {
            "id": "sweeps-off", "title": "Sweeps switch their source off",
            "description": "The I-V sweep and the frequency sweep stop at the current limit and switch their source "
                           "output off when they finish or fail.",
            "resolution": "No action needed. Switch the output on again only if you need it.",
        },
        {
            "id": "session-off", "title": "An unattended bench switches everything off",
            "description": f"A login session lasts at most {AUTH.session_s / 60:g} minutes. When the last signed-in "
                           "user logs out or their session ends, every source output is switched off.",
            "resolution": "Log in again to continue; outputs must be switched on again.",
        },
        {
            "id": "dmm-resistance", "title": "DMM resistance interlock",
            "description": "DMM RES is refused whenever PSU, FGEN, or scope WaveGen output is active, regardless of simultaneous-source policy.",
            "sources": policy["source_ids"],
            "resolution": "Disable and verify every source output before configuring or reading DMM resistance.",
        },
        {
            "id": "startup-safe-state", "title": "Startup and error state",
            "description": "Source outputs are forced OFF during startup/reset and are shut down on failed enable paths.",
            "resolution": "Read back each source output state before measurement or enabling a source.",
        },
    ]
    return {
        "policy": policy,
        "limits": limits,
        "devices": devices,
        "active_sources": active_sources,
        "rules": source_rules,
        "issues": issues,
    }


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


class DmmRunRequest(BaseModel):
    running: bool


@app.post("/api/v1/dmm/{device_id}/run")
async def dmm_run(device_id: str, request: DmmRunRequest) -> dict[str, Any]:
    return await runtime.scope_tool("dmm_run", {"device_id": device_id, **request.model_dump()}, "api")


class IvSweepRequest(BaseModel):
    start_v: float = Field(default=0.0, ge=0)
    stop_v: float | None = None
    step_v: float = Field(default=0.1, gt=0)
    current_limit_a: float | None = None
    settle_s: float = Field(default=0.1, ge=0, le=2)
    use_dmm: bool = True


class FreqSweepRequest(BaseModel):
    start_hz: float = Field(default=10.0, gt=0)
    stop_hz: float = Field(default=100000.0, gt=0)
    points_per_decade: int = Field(default=5, ge=1, le=20)
    vpp: float = Field(default=1.0, gt=0)
    settle_s: float = Field(default=0.2, ge=0, le=5)


@app.post("/api/v1/skills/iv_sweep")
async def skill_iv_sweep(request: IvSweepRequest) -> dict[str, Any]:
    return await runtime.scope_tool("run_iv_sweep", request.model_dump(), "api")


@app.post("/api/v1/skills/freq_sweep")
async def skill_freq_sweep(request: FreqSweepRequest) -> dict[str, Any]:
    return await runtime.scope_tool("run_freq_sweep", request.model_dump(), "api")


@app.post("/api/v1/bench/all_off")
async def bench_all_off() -> dict[str, Any]:
    return await runtime.scope_tool("all_off", {}, "api")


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


class MatrixRequest(BaseModel):
    command: str


@app.post("/api/v1/matrix/command")
async def matrix_command(request: MatrixRequest) -> dict[str, Any]:
    return await runtime.scope_tool("matrix_command", request.model_dump(), "api")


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
    if AUTH.enabled and not AUTH.allowed("/ws/scope", websocket.cookies.get(COOKIE_NAME),
                                         websocket.headers.get("Authorization")):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    runtime.websocket_clients.add(websocket)
    try:
        await websocket.send_json({"type": "state_patch", "state": runtime.broker.snapshot()})
        while True: await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        runtime.websocket_clients.discard(websocket)


def _llm_provider_error(exc: APIStatusError) -> JSONResponse:
    """Turn a model-provider HTTP error into a structured, key-free JSON error.

    Only the provider's own error message and code are returned (never the
    request, headers, or a tool_use_failed generation), so the API key cannot
    leak. The response is 502 because the failure is upstream of BenchBridge.
    """
    body = exc.body if isinstance(exc.body, dict) else {}
    detail = body.get("error", body) if isinstance(body, dict) else {}
    if not isinstance(detail, dict):
        detail = {"message": str(detail)}
    provider_code = str(detail.get("code") or detail.get("type") or "")
    provider_message = str(detail.get("message") or exc.message or "")[:400]
    status = exc.status_code
    if status == 404 or provider_code == "model_not_found":
        code, hint, retryable = "llm_model_not_found", f"Check LLM_MODEL in .env (currently {MODEL!r}).", False
    elif status in {401, 403}:
        code, hint, retryable = "llm_auth_failed", "Check LLM_API_KEY in .env.", False
    elif provider_code == "tool_use_failed":
        code, hint, retryable = ("llm_tool_call_failed",
                                 "The model produced an invalid tool call; retry or choose a model with stronger tool calling.",
                                 True)
    else:
        code, hint, retryable = "llm_provider_error", "The model provider rejected the request.", status >= 500
    logging.warning("LLM provider error %s (%s): %s", status, provider_code or code, provider_message)
    return JSONResponse(
        status_code=502,
        content={
            "error": {
                "code": code,
                "message": f"Model provider returned HTTP {status}: {provider_message} {hint}".strip(),
                "provider_status": status,
                "provider_code": provider_code or None,
                "model": MODEL,
                "retryable": retryable,
            }
        },
    )


_demo_chat_times: dict[str, list[float]] = {}
_demo_last_visitor: dict[str, str | None] = {"token": None}


def _demo_chat_allowed(token: str) -> str | None:
    """Rate limit for the public demo, so visitors cannot run up the model bill."""
    now = time.time()
    mine = [t for t in _demo_chat_times.get(token, []) if now - t < 600]
    everyone = [t for times in _demo_chat_times.values() for t in times if now - t < 3600]
    if len(mine) >= DEMO_CHATS_PER_WINDOW:
        return f"Demo limit: {DEMO_CHATS_PER_WINDOW} messages per 10 minutes. Please wait a few minutes."
    if len(everyone) >= DEMO_CHATS_PER_HOUR_TOTAL:
        return "The demo is busy (hourly message limit reached). Please try again later."
    _demo_chat_times[token] = mine + [now]
    return None


@app.post("/api/chat")
async def post_chat(request: ChatRequest, http_request: Request = None) -> dict[str, Any]:  # type: ignore[assignment]
    if PUBLIC_DEMO and http_request is not None:
        visitor = http_request.cookies.get(COOKIE_NAME) or (http_request.client.host if http_request.client else "anon")
        limited = _demo_chat_allowed(visitor)
        if limited:
            return JSONResponse(status_code=429, content={"error": {"code": "demo_rate_limited", "message": limited}})
        if _demo_last_visitor["token"] != visitor:
            runtime.history = []          # each visitor starts a fresh conversation
            _demo_last_visitor["token"] = visitor
    try:
        return await runtime.chat(request.message)
    except HTTPException as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": "bench_unavailable", "message": str(exc.detail)}},
        )
    except RateLimitError as exc:
        body = exc.body if isinstance(exc.body, dict) else {}
        detail = body.get("error", body) if isinstance(body, dict) else {}
        provider_message = str(detail.get("message", "") if isinstance(detail, dict) else detail)[:400]
        retry_after = exc.response.headers.get("retry-after") if exc.response is not None else None
        logging.warning("LLM provider rate limit (retry-after=%s): %s", retry_after, provider_message)
        return JSONResponse(
            status_code=429,
            content={
                "error": {
                    "code": "llm_rate_limited",
                    "message": "The model provider is still rate limiting after two retries. Please retry shortly."
                               + (f" Provider: {provider_message}" if provider_message else ""),
                    "retryable": True,
                    "retries": 2,
                    "retry_after_s": retry_after,
                    "model": MODEL,
                }
            },
        )
    except APIStatusError as exc:
        return _llm_provider_error(exc)
    except APIConnectionError as exc:
        logging.warning("LLM provider unreachable (%s)", type(exc).__name__)
        return JSONResponse(
            status_code=504,
            content={
                "error": {
                    "code": "llm_unreachable",
                    "message": f"Could not reach the model provider at {BASE_URL} after retries ({type(exc).__name__}).",
                    "retryable": True,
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
        runtime.last_user_prompt = ""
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


# Serve the built portal from this process when asked (public demo, or
# BENCH_SERVE_FRONTEND=1). Added last, so every API route wins over it.
if (PUBLIC_DEMO or os.environ.get("BENCH_SERVE_FRONTEND", "").lower() in {"1", "true", "yes"}) \
        and (FRONTEND_DIST / "index.html").exists():
    app.mount("/", StaticFiles(directory=FRONTEND_DIST, html=True), name="portal")
