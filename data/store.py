"""SQLite-backed run, call, measurement, and artifact logging."""

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from threading import RLock
from typing import Any


class DataStore:
    """Store bench activity in a local SQLite database."""

    def __init__(self, db_path: str | Path = "data/bench.db") -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        # MCP tool handlers may run in worker threads; serialize connection use.
        self._lock = RLock()
        self.connection = sqlite3.connect(self.db_path, check_same_thread=False)
        self.connection.execute("PRAGMA foreign_keys = ON")
        self._create_schema()

    def _create_schema(self) -> None:
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS runs (
                id INTEGER PRIMARY KEY,
                start_time TEXT NOT NULL,
                task TEXT NOT NULL,
                model_name TEXT NOT NULL,
                backend TEXT NOT NULL,
                operator TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS calls (
                id INTEGER PRIMARY KEY,
                run_id INTEGER NOT NULL REFERENCES runs(id),
                timestamp TEXT NOT NULL,
                tool TEXT NOT NULL,
                device_id TEXT NOT NULL DEFAULT 'scope',
                source TEXT NOT NULL DEFAULT 'mcp',
                arguments_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('ok', 'refused', 'error')),
                result_json TEXT,
                refusal_reason TEXT,
                duration_ms REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS measurements (
                id INTEGER PRIMARY KEY,
                call_id INTEGER NOT NULL REFERENCES calls(id),
                instrument_id TEXT NOT NULL,
                quantity TEXT NOT NULL,
                value REAL NOT NULL,
                unit TEXT NOT NULL,
                settings_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS artifacts (
                id INTEGER PRIMARY KEY,
                call_id INTEGER NOT NULL REFERENCES calls(id),
                path TEXT NOT NULL,
                sha256 TEXT NOT NULL
            );
            -- What is really connected (runbook section 8). No agent tool reads it.
            CREATE TABLE IF NOT EXISTS ground_truth (
                id INTEGER PRIMARY KEY,
                set_at TEXT NOT NULL,
                backend TEXT NOT NULL,
                slot TEXT NOT NULL,
                part TEXT NOT NULL,
                description TEXT NOT NULL,
                requested TEXT NOT NULL,
                set_by TEXT NOT NULL
            );
            """
        )
        columns = {row[1] for row in self.connection.execute("PRAGMA table_info(calls)")}
        if "source" not in columns:
            self.connection.execute("ALTER TABLE calls ADD COLUMN source TEXT NOT NULL DEFAULT 'mcp'")
        if "device_id" not in columns:
            self.connection.execute("ALTER TABLE calls ADD COLUMN device_id TEXT NOT NULL DEFAULT 'scope'")
        self.connection.commit()

    def log_ground_truth(self, backend: str, part: str, description: str,
                         requested: str, set_by: str, slot: str = "psu") -> int:
        with self._lock:
            cursor = self.connection.execute(
                """INSERT INTO ground_truth (set_at, backend, slot, part, description, requested, set_by)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (self._now(), backend, slot, part, description, requested, set_by),
            )
            self.connection.commit()
            return int(cursor.lastrowid)

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _json(value: dict[str, Any] | None) -> str | None:
        return json.dumps(value, sort_keys=True, separators=(",", ":")) if value is not None else None

    def start_run(
        self,
        task: str,
        backend: str,
        model_name: str = "manual",
        operator: str = "local",
    ) -> int:
        with self._lock:
            cursor = self.connection.execute(
                "INSERT INTO runs (start_time, task, model_name, backend, operator) VALUES (?, ?, ?, ?, ?)",
                (self._now(), task, model_name, backend, operator),
            )
            self.connection.commit()
            return int(cursor.lastrowid)

    def log_call(
        self,
        run_id: int,
        tool: str,
        arguments: dict[str, Any],
        status: str,
        result: dict[str, Any] | None,
        refusal_reason: str | None,
        duration_ms: float,
        source: str = "mcp",
        device_id: str = "scope",
    ) -> int:
        if status not in {"ok", "refused", "error"}:
            raise ValueError("status must be 'ok', 'refused', or 'error'")
        if source not in {"api", "llm", "mcp", "opencode", "system"}:
            raise ValueError("source must be api, llm, mcp, opencode, or system")
        with self._lock:
            cursor = self.connection.execute(
                """INSERT INTO calls
                   (run_id, timestamp, tool, device_id, source, arguments_json, status, result_json, refusal_reason, duration_ms)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (run_id, self._now(), tool, device_id, source, self._json(arguments), status,
                 self._json(result), refusal_reason, float(duration_ms)),
            )
            self.connection.commit()
            return int(cursor.lastrowid)

    def log_measurement(
        self,
        call_id: int,
        instrument_id: str,
        quantity: str,
        value: float,
        unit: str,
        settings: dict[str, Any],
    ) -> int:
        with self._lock:
            cursor = self.connection.execute(
                """INSERT INTO measurements
                   (call_id, instrument_id, quantity, value, unit, settings_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (call_id, instrument_id, quantity, float(value), unit, self._json(settings)),
            )
            self.connection.commit()
            return int(cursor.lastrowid)

    def log_artifact(self, call_id: int, file_path: str) -> int:
        path = Path(file_path)
        digest = hashlib.sha256()
        with path.open("rb") as artifact:
            for chunk in iter(lambda: artifact.read(1024 * 1024), b""):
                digest.update(chunk)
        with self._lock:
            cursor = self.connection.execute(
                "INSERT INTO artifacts (call_id, path, sha256) VALUES (?, ?, ?)",
                (call_id, str(path), digest.hexdigest()),
            )
            self.connection.commit()
            return int(cursor.lastrowid)

    def update_call_duration(self, call_id: int, duration_ms: float) -> None:
        with self._lock:
            self.connection.execute(
                "UPDATE calls SET duration_ms = ? WHERE id = ?", (float(duration_ms), call_id)
            )
            self.connection.commit()

    def mark_call_error(self, call_id: int, reason: str, duration_ms: float) -> None:
        with self._lock:
            self.connection.execute(
                "UPDATE calls SET status = 'error', refusal_reason = ?, duration_ms = ? WHERE id = ?",
                (reason, float(duration_ms), call_id),
            )
            self.connection.commit()

    def close(self) -> None:
        with self._lock:
            self.connection.close()

    def __enter__(self) -> "DataStore":
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.close()
