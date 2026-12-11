"""Server-side login for the portal.

Accounts: one student and one admin. Passwords come from BENCH_STUDENT_PASSWORD
and BENCH_ADMIN_PASSWORD (set them in .env); without them the old portal
passwords are used and a warning is logged at startup.

A login gives an HttpOnly cookie that the browser sends with every request,
image and WebSocket, so the portal code needs no token handling. Sessions end
after BENCH_SESSION_MINUTES (default 60) whatever the activity; the API then
switches every source off if nobody else is signed in.

Local tools (the OpenCode MCP proxy) use a service token instead: the API
writes it to data/api_token (owner-only) at startup, and the proxy sends it as
"Authorization: Bearer ...". Set BENCH_AUTH=off to turn all of this off
(tests do this; never on the bench).
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import logging
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Callable

LOGGER = logging.getLogger("benchbridge.auth")
COOKIE_NAME = "benchbridge_session"
ROLES = ("student", "admin")
DEFAULT_PASSWORDS = {"student": "kids@student", "admin": "kids@admin"}
MAX_FAILURES = 5
LOCKOUT_S = 60.0
# Paths anyone may reach: the watchdog's liveness check and the login itself.
PROTECTED_PREFIXES = ("/api/", "/ws", "/screenshots", "/docs", "/redoc", "/openapi.json")
PUBLIC_PATHS = frozenset({"/api/health", "/api/auth/login", "/api/auth/me", "/api/auth/logout"})


@dataclass
class Session:
    username: str
    role: str
    created_at: float
    expires_at: float


class LoginError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _digest(password: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100_000)


class Auth:
    def __init__(self, enabled: bool | None = None, session_s: float | None = None,
                 passwords: dict[str, str] | None = None, token_path: Path | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.enabled = (os.environ.get("BENCH_AUTH", "on").strip().lower() not in {"off", "0", "false", "no"}
                        if enabled is None else enabled)
        minutes = float(os.environ.get("BENCH_SESSION_MINUTES", "60"))
        self.session_s = float(session_s if session_s is not None else max(minutes, 1.0) * 60.0)
        self.clock = clock
        self.token_path = token_path
        self._lock = threading.Lock()
        self._sessions: dict[str, Session] = {}
        self._failures: dict[str, list[float]] = {}
        self.using_default_passwords: list[str] = []
        self._accounts: dict[str, tuple[str, bytes, bytes]] = {}
        for role in ROLES:
            password = (passwords or {}).get(role) or os.environ.get(f"BENCH_{role.upper()}_PASSWORD", "")
            if not password:
                password = DEFAULT_PASSWORDS[role]
                self.using_default_passwords.append(role)
            salt = secrets.token_bytes(16)
            self._accounts[role] = (role, salt, _digest(password, salt))  # username = role name
        self.service_token = secrets.token_urlsafe(32)

    # -- service token --------------------------------------------------------
    def write_service_token(self) -> None:
        if self.token_path is None:
            return
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(self.token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            handle.write(self.service_token)
        os.chmod(self.token_path, 0o600)

    # -- login ----------------------------------------------------------------
    def login(self, username: str, password: str, role: str | None = None) -> tuple[str, Session]:
        name = (username or "").strip().lower()
        now = self.clock()
        with self._lock:
            recent = [t for t in self._failures.get(name, []) if now - t < LOCKOUT_S]
            self._failures[name] = recent
            if len(recent) >= MAX_FAILURES:
                raise LoginError(429, "Too many failed attempts. Wait a minute and try again.")
        account = next((acc for acc in self._accounts.values() if acc[0] == name), None)
        # Always run the hash, so a wrong username takes as long as a wrong password.
        salt = account[1] if account else secrets.token_bytes(16)
        matches = hmac.compare_digest(_digest(password or "", salt), account[2]) if account else False
        if not account or not matches:
            with self._lock:
                self._failures.setdefault(name, []).append(now)
            raise LoginError(401, "Those credentials do not match. Try again.")
        if role and role != name:
            label = "an admin" if name == "admin" else "a student"
            raise LoginError(403, f"That is {label} account — switch the tab above.")
        token = secrets.token_urlsafe(32)
        session = Session(username=name, role=name, created_at=now, expires_at=now + self.session_s)
        with self._lock:
            self._failures.pop(name, None)
            self._sessions[token] = session
        return token, session

    def logout(self, token: str | None) -> Session | None:
        with self._lock:
            return self._sessions.pop(token or "", None)

    # -- checks ---------------------------------------------------------------
    def session(self, token: str | None) -> Session | None:
        if not token:
            return None
        with self._lock:
            session = self._sessions.get(token)
            if session is not None and session.expires_at <= self.clock():
                return None   # expired; pop_expired() removes it and switches off
            return session

    def is_service(self, authorization: str | None) -> bool:
        if not authorization or not authorization.lower().startswith("bearer "):
            return False
        return hmac.compare_digest(authorization[7:].strip(), self.service_token)

    def allowed(self, path: str, cookie: str | None, authorization: str | None) -> bool:
        if not self.enabled or path in PUBLIC_PATHS or not path.startswith(PROTECTED_PREFIXES):
            return True   # the portal's own page files are public: the login page must load
        return self.is_service(authorization) or self.session(cookie) is not None

    def pop_expired(self) -> list[Session]:
        now = self.clock()
        with self._lock:
            expired = [token for token, s in self._sessions.items() if s.expires_at <= now]
            return [self._sessions.pop(token) for token in expired]

    def active_count(self) -> int:
        now = self.clock()
        with self._lock:
            return sum(1 for s in self._sessions.values() if s.expires_at > now)


def read_service_token(root: Path) -> str | None:
    """Token for local clients: BENCHBRIDGE_API_TOKEN, else the file the API wrote."""
    token = os.environ.get("BENCHBRIDGE_API_TOKEN", "").strip()
    if token:
        return token
    try:
        return (root / "data" / "api_token").read_text().strip() or None
    except OSError:
        return None
