"""Server-side login: accounts, lockout, expiry, service token, and the API gate."""

import asyncio
import json
from pathlib import Path
import stat
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import web.api as api
from web.auth import COOKIE_NAME, Auth, LoginError, read_service_token


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make_auth(clock=None, **kwargs):
    return Auth(enabled=True, session_s=600, passwords={"student": "s-pass", "admin": "a-pass"},
                clock=clock or Clock(), **kwargs)


def test_login_checks_password_and_tab():
    auth = make_auth()
    token, session = auth.login("Student", "s-pass", "student")
    assert session.role == "student" and auth.session(token) is session
    with pytest.raises(LoginError) as wrong:
        auth.login("student", "nope", "student")
    assert wrong.value.status_code == 401
    with pytest.raises(LoginError) as tab:
        auth.login("admin", "a-pass", "student")
    assert tab.value.status_code == 403 and "admin" in tab.value.detail
    with pytest.raises(LoginError):
        auth.login("root", "a-pass")


def test_repeated_failures_lock_the_account_for_a_minute():
    clock = Clock()
    auth = make_auth(clock)
    for _ in range(5):
        with pytest.raises(LoginError):
            auth.login("admin", "wrong")
    with pytest.raises(LoginError) as locked:
        auth.login("admin", "a-pass")
    assert locked.value.status_code == 429
    clock.now += 61
    assert auth.login("admin", "a-pass")[1].role == "admin"


def test_sessions_expire_and_logout_ends_them():
    clock = Clock()
    auth = make_auth(clock)
    token, _ = auth.login("student", "s-pass")
    other, _ = auth.login("admin", "a-pass")
    assert auth.logout(other) is not None and auth.session(other) is None
    clock.now += 601
    assert auth.session(token) is None and not auth.allowed("/api/status", token, None)
    assert [s.username for s in auth.pop_expired()] == ["student"] and auth.active_count() == 0


def test_gate_paths_and_service_token(tmp_path, monkeypatch):
    auth = make_auth(token_path=tmp_path / "data" / "api_token")
    assert auth.allowed("/api/health", None, None) and auth.allowed("/api/auth/login", None, None)
    assert not auth.allowed("/api/v1/bench/all_off", None, None)
    assert not auth.allowed("/screenshots/x.png", None, "Bearer wrong")
    auth.write_service_token()
    assert stat.S_IMODE((tmp_path / "data" / "api_token").stat().st_mode) == 0o600
    monkeypatch.delenv("BENCHBRIDGE_API_TOKEN", raising=False)
    token = read_service_token(tmp_path)
    assert token == auth.service_token and auth.allowed("/api/v1/bench/all_off", None, f"Bearer {token}")
    assert Auth(enabled=False).allowed("/api/status", None, None)


def _call(app, method, path, body=None, cookie=None):
    """Minimal ASGI client: returns (status, json, set-cookie)."""
    headers = [(b"content-type", b"application/json")]
    if cookie:
        headers.append((b"cookie", f"{COOKIE_NAME}={cookie}".encode()))
    scope = {"type": "http", "http_version": "1.1", "method": method, "path": path, "raw_path": path.encode(),
             "query_string": b"", "headers": headers, "scheme": "http", "server": ("127.0.0.1", 8000),
             "client": ("127.0.0.1", 5000), "root_path": ""}
    payload = json.dumps(body).encode() if body is not None else b""
    sent, messages = False, []

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": payload, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        messages.append(message)

    asyncio.run(app(scope, receive, send))
    start = next(m for m in messages if m["type"] == "http.response.start")
    data = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    set_cookie = next((v.decode() for k, v in start["headers"] if k == b"set-cookie"), "")
    return start["status"], json.loads(data or b"{}"), set_cookie


def test_api_requires_login_and_switches_off_when_the_last_user_leaves(monkeypatch):
    auth = make_auth()
    monkeypatch.setattr(api, "AUTH", auth)
    calls = []

    async def fake_tool(name, arguments, source="llm"):
        calls.append((name, source))
        return {"status": "ok"}
    monkeypatch.setattr(api.runtime, "scope_tool", fake_tool)
    monkeypatch.setattr(api.runtime, "session", object())

    assert _call(api.app, "POST", "/api/v1/bench/all_off")[0] == 401
    assert _call(api.app, "GET", "/api/auth/me")[0] == 401
    assert _call(api.app, "POST", "/api/auth/login", {"username": "student", "password": "bad"})[0] == 401
    status, body, cookie = _call(api.app, "POST", "/api/auth/login",
                                 {"username": "student", "password": "s-pass", "role": "student"})
    assert status == 200 and body["role"] == "student" and "httponly" in cookie.lower()
    token = cookie.split(";")[0].split("=", 1)[1]
    status, body, _ = _call(api.app, "GET", "/api/auth/me", cookie=token)
    assert status == 200 and body["username"] == "student"
    assert _call(api.app, "POST", "/api/v1/bench/all_off", cookie=token)[0] == 200
    calls.clear()
    assert _call(api.app, "POST", "/api/auth/logout", cookie=token)[0] == 200
    assert calls == [("all_off", "system")]
    assert _call(api.app, "POST", "/api/v1/bench/all_off", cookie=token)[0] == 401


def test_expiry_switches_off_only_when_nobody_is_left(monkeypatch):
    clock = Clock()
    auth = make_auth(clock)
    monkeypatch.setattr(api, "AUTH", auth)
    calls = []

    async def fake_tool(name, arguments, source="llm"):
        calls.append(name)
        return {"status": "ok"}
    monkeypatch.setattr(api.runtime, "scope_tool", fake_tool)
    monkeypatch.setattr(api.runtime, "session", object())
    auth.login("student", "s-pass")
    clock.now += 300
    auth.login("admin", "a-pass")
    clock.now += 301                         # the student's session is over, the admin's is not
    auth.pop_expired()
    asyncio.run(api._switch_off_when_unattended("test"))
    assert calls == []
    clock.now += 300
    auth.pop_expired()
    asyncio.run(api._switch_off_when_unattended("test"))
    assert calls == ["all_off"]


def test_safety_guide_lists_rules_and_reports_a_psu_trip(monkeypatch):
    import asyncio
    import web.api as api
    snapshot = [{"device_id": "psu", "enabled": True, "connected": True,
                 "state": {"output_enabled": False, "error_active": True, "error": "protection tripped: over-current"}}]
    monkeypatch.setattr(api.runtime, "session", None)
    monkeypatch.setattr(api.runtime.broker, "snapshot_devices", lambda: snapshot)
    guide = asyncio.run(api.get_safety_guide())
    ids = {rule["id"] for rule in guide["rules"]}
    assert {"value-limits", "explicit-request", "psu-protection", "ai-refusal-stop", "session-off"} <= ids
    assert any(issue["id"] == "psu-error" for issue in guide["issues"])
    assert "off by default" in next(r for r in guide["rules"] if r["id"] == "psu-protection")["description"]
