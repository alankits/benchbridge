"""Hosted OpenAI-compatible providers (for example Groq): request options,
structured provider errors, and empty scope_set_channel calls."""

import asyncio
import json
from pathlib import Path
import sys

import httpx2 as httpx
from openai import APIConnectionError, BadRequestError, NotFoundError, AuthenticationError
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.run_agent import is_ollama_endpoint, llm_request_options
from safety import SafetyRefusalError, SafetyValidator
import web.api as api


@pytest.mark.parametrize("url, expected", [
    ("http://localhost:11434/v1", True),
    ("http://127.0.0.1:11434/v1", True),
    ("http://[::1]:8080/v1", True),
    ("http://192.168.50.30:11434/v1", True),
    ("http://ollama.lab:8000/v1", True),
    ("https://api.groq.com/openai/v1", False),
    ("https://api.openai.com/v1", False),
    ("https://generativelanguage.googleapis.com/v1beta/openai/", False),
])
def test_ollama_detection(url, expected):
    assert is_ollama_endpoint(url) is expected


def test_hosted_endpoint_gets_no_ollama_fields(monkeypatch):
    monkeypatch.setenv("LLM_THINK", "true")
    monkeypatch.setenv("LLM_KEEP_ALIVE", "15m")
    groq = llm_request_options("https://api.groq.com/openai/v1")
    assert "extra_body" not in groq
    assert set(groq) == {"temperature"}
    local = llm_request_options("http://localhost:11434/v1")
    assert local["extra_body"] == {"think": True, "keep_alive": "15m"}


def test_empty_scope_set_channel_is_refused_with_guidance():
    validator = SafetyValidator()
    with pytest.raises(SafetyRefusalError) as refused:
        validator.validate_channel_config(3, None, None, None)
    message = str(refused.value)
    assert "no setting to change" in message
    assert "enabled=true" in message
    # Any single setting is enough.
    validator.validate_channel_config(3, None, None, True)
    validator.validate_channel_config(3, None, None, False)
    validator.validate_channel_config(3, 1.0, None, None)
    validator.validate_channel_config(3, None, None, None, invert=False)


def _status_error(cls, status, body):
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions",
                            headers={"Authorization": "Bearer gsk_SECRET_SHOULD_NOT_LEAK"})
    response = httpx.Response(status, request=request, json=body)
    return cls(body["error"]["message"], response=response, body=body)


def _post_chat_raising(monkeypatch, exc):
    async def failing(_message):
        raise exc

    monkeypatch.setattr(api.runtime, "chat", failing)
    response = asyncio.run(api.post_chat(api.ChatRequest(message="test")))
    return response.status_code, json.loads(response.body)


def test_model_not_found_is_structured(monkeypatch):
    exc = _status_error(NotFoundError, 404, {"error": {
        "message": "The model `missing-model` does not exist or you do not have access to it.",
        "type": "invalid_request_error", "code": "model_not_found"}})
    status, body = _post_chat_raising(monkeypatch, exc)
    assert status == 502
    assert body["error"]["code"] == "llm_model_not_found"
    assert body["error"]["provider_status"] == 404
    assert "LLM_MODEL" in body["error"]["message"]
    assert body["error"]["retryable"] is False


def test_tool_use_failed_is_structured_and_hides_generation(monkeypatch):
    exc = _status_error(BadRequestError, 400, {"error": {
        "message": "Failed to call a function. Please adjust your prompt.",
        "type": "invalid_request_error", "code": "tool_use_failed",
        "failed_generation": "<function=scope_set_channel>{bad json"}})
    status, body = _post_chat_raising(monkeypatch, exc)
    assert status == 502
    assert body["error"]["code"] == "llm_tool_call_failed"
    assert body["error"]["retryable"] is True
    assert "bad json" not in json.dumps(body)


def test_auth_error_does_not_leak_key(monkeypatch):
    exc = _status_error(AuthenticationError, 401, {"error": {
        "message": "Invalid API Key", "type": "invalid_request_error", "code": "invalid_api_key"}})
    status, body = _post_chat_raising(monkeypatch, exc)
    assert status == 502
    assert body["error"]["code"] == "llm_auth_failed"
    assert "SECRET" not in json.dumps(body)


def test_unreachable_provider_is_structured(monkeypatch):
    exc = APIConnectionError(request=httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions"))
    status, body = _post_chat_raising(monkeypatch, exc)
    assert status == 504
    assert body["error"]["code"] == "llm_unreachable"
    assert body["error"]["retryable"] is True


def _rate_limit(retry_after):
    headers = {"retry-after": retry_after} if retry_after is not None else {}
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    response = httpx.Response(429, request=request, headers=headers,
                              json={"error": {"message": "Rate limit reached", "code": "rate_limit_exceeded"}})
    from openai import RateLimitError
    return RateLimitError("Rate limit reached", response=response, body={"error": {"message": "Rate limit reached"}})


@pytest.mark.parametrize("retry_after, expected", [
    ("6", [6.5, 8.0]),      # provider asks for longer than the first backoff
    ("1", [4.0, 8.0]),      # never shorter than the configured backoff
    ("600", [30.0, 30.0]),  # capped so one turn cannot stall for minutes
    (None, [4.0, 8.0]),     # no header: unchanged behaviour
    ("soon", [4.0, 8.0]),   # unparseable header ignored
])
def test_rate_limit_retry_honours_retry_after(retry_after, expected):
    from types import SimpleNamespace
    from agent.run_agent import create_chat_completion_with_retry

    delays = []

    async def fake_sleep(seconds):
        delays.append(seconds)

    class Completions:
        calls = 0

        async def create(self, **_kwargs):
            Completions.calls += 1
            if Completions.calls < 3:
                raise _rate_limit(retry_after)
            return "complete"

    result = asyncio.run(create_chat_completion_with_retry(
        SimpleNamespace(chat=SimpleNamespace(completions=Completions())), sleep=fake_sleep, model="m"))
    assert result == "complete"
    assert delays == expected


def test_reasoning_effort_is_opt_in_and_hosted_only(monkeypatch):
    monkeypatch.delenv("LLM_REASONING_EFFORT", raising=False)
    assert "reasoning_effort" not in llm_request_options("https://api.groq.com/openai/v1")
    monkeypatch.setenv("LLM_REASONING_EFFORT", "low")
    assert llm_request_options("https://api.groq.com/openai/v1")["reasoning_effort"] == "low"
    assert "reasoning_effort" not in llm_request_options("http://localhost:11434/v1")


def test_characterization_batches_remaining_reads():
    extra = api._companion_reads("Characterise CH1", [("scope_measure", {"channel": 1, "quantity": "vpp"})], [])
    assert extra == [
        ("scope_measure", {"channel": 1, "quantity": "frequency"}),
        ("scope_measure", {"channel": 1, "quantity": "vrms"}),
        ("scope_measure", {"channel": 1, "quantity": "mean"}),
        ("scope_screenshot", {}),
    ]


def test_companion_reads_skip_completed_calls():
    done = [{"tool": "scope_measure", "args": {"channel": 1, "quantity": "frequency"}},
            {"tool": "scope_screenshot", "args": {}}]
    extra = api._companion_reads("characterize ch1", [("scope_measure", {"channel": 1, "quantity": "vpp"})], done)
    assert ("scope_measure", {"channel": 1, "quantity": "frequency"}) not in extra
    assert ("scope_screenshot", {}) not in extra


def test_status_overview_batches_all_device_states():
    extra = api._companion_reads("Check the current status of all four devices and report with call IDs",
                                 [("bench_devices", {})], [])
    assert {name for name, _ in extra} == {"scope_read_state", "psu_state", "fgen_state", "dmm_state"}


@pytest.mark.parametrize("message, model_calls", [
    # A write in the step: never add reads alongside control changes.
    ("Characterise CH1", [("scope_set_channel", {"channel": 1, "enabled": True}),
                          ("scope_measure", {"channel": 1, "quantity": "vpp"})]),
    # Not a characterization or all-device status request.
    ("Measure CH1 Vpp on the scope", [("scope_measure", {"channel": 1, "quantity": "vpp"})]),
    ("What is the PSU state?", [("psu_state", {"device_id": "psu"})]),
    # The model made no call yet.
    ("Characterise CH1", []),
])
def test_companion_reads_not_added(message, model_calls):
    assert api._companion_reads(message, model_calls, []) == []


def _tool_use_failed():
    body = {"error": {"message": "Tool call validation failed", "type": "invalid_request_error",
                      "code": "tool_use_failed"}}
    return _status_error(BadRequestError, 400, body)


@pytest.mark.parametrize("failures, expect_calls, expect_ok", [
    (["tool"], 2, True),                    # one sampling failure is retried
    (["tool", "tool"], 2, False),           # but only once
    (["rate", "rate", "tool"], 4, True),    # still retried after rate-limit retries are used up
])
def test_tool_use_failed_retried_once(failures, expect_calls, expect_ok):
    from types import SimpleNamespace
    from agent.run_agent import create_chat_completion_with_retry

    async def no_sleep(_seconds):
        pass

    class Completions:
        calls = 0

        async def create(self, **_kwargs):
            Completions.calls += 1
            if Completions.calls <= len(failures):
                raise _tool_use_failed() if failures[Completions.calls - 1] == "tool" else _rate_limit(None)
            return "complete"

    client = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
    if expect_ok:
        assert asyncio.run(create_chat_completion_with_retry(client, sleep=no_sleep, model="m")) == "complete"
    else:
        with pytest.raises(BadRequestError):
            asyncio.run(create_chat_completion_with_retry(client, sleep=no_sleep, model="m"))
    assert Completions.calls == expect_calls


def test_other_bad_requests_are_not_retried():
    from types import SimpleNamespace
    from agent.run_agent import create_chat_completion_with_retry

    class Completions:
        calls = 0

        async def create(self, **_kwargs):
            Completions.calls += 1
            raise _status_error(BadRequestError, 400, {"error": {"message": "bad", "code": "invalid_value"}})

    with pytest.raises(BadRequestError):
        asyncio.run(create_chat_completion_with_retry(
            SimpleNamespace(chat=SimpleNamespace(completions=Completions())), model="m"))
    assert Completions.calls == 1
