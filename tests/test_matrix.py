import sys
import sqlite3
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from drivers.matrix import MatrixDriver
from safety.breach_monitor import read_log, reset_tracking
from safety.watchdog import renew_sim_heartbeat
from server.mcp_server import create_server
from sim.matrix_sim import MatrixSim


def test_watchdog():
    now = [0]
    matrix = MatrixSim(lambda: now[0])
    matrix.command("SET 1 1")
    now[0] = 5
    assert matrix.command("PING") == "PONG"
    now[0] = 9
    with pytest.raises(ValueError):
        matrix.command("SET 2 1")
    now[0] = 10.01
    assert matrix.command("STATE?") == "0" * 16


def test_interlocks_and_slots():
    matrix = MatrixSim()
    for n in (2, 4):
        matrix.command(f"SET {n} 1")
        with pytest.raises(ValueError):
            matrix.command(f"SET {n-1} 1")
    for slot in range(1, 7):
        matrix.command(f"SLOT {slot}")
        assert matrix.command("STATE?") == "0101" + "00"*(slot-1) + "11" + "00"*(6-slot)
    matrix.command("SET 16 0")
    with pytest.raises(ValueError):
        matrix.command("SET 5 1")
    matrix.command("SLOT 0")
    assert matrix.command("STATE?") == "0101" + "0"*12


def test_serial(monkeypatch):
    port = Mock()
    monkeypatch.setattr("drivers.matrix.serial.Serial", lambda *a, **kw: port)
    monkeypatch.setattr("drivers.matrix.time.sleep", lambda _: None)
    port.read_until.side_effect = [b"MATRIX,1,1.0.0\r\n", b"ERR interlock\n", b"01\n", b""]
    driver = MatrixDriver()
    for bad in ("SET 17 1", "SLOT 7", "SET 0 0", "SET 1 2", "PING\nSET 1 1"):
        with pytest.raises(ValueError):
            driver.command(bad)
    port.write.assert_called_once_with(b"ID?\n")
    with pytest.raises(ValueError):
        driver.command("SET 2 1")
    with pytest.raises(OSError):
        driver.command("STATE?")
    with pytest.raises(TimeoutError):
        driver.command("PING")


def test_serial_retries_truncated_identity_on_connect(monkeypatch):
    port = Mock()
    monkeypatch.setattr("drivers.matrix.serial.Serial", lambda *a, **kw: port)
    monkeypatch.setattr("drivers.matrix.time.sleep", lambda _: None)
    port.read_until.side_effect = [b",1,1.0.0\n", b"MATRIX,1,1.0.0\n", b""]
    driver = MatrixDriver()
    assert port.reset_input_buffer.call_count == 2
    with pytest.raises(TimeoutError):
        driver.command("SET 1 1")
    assert [call.args[0] for call in port.write.call_args_list] == [b"ID?\n", b"ID?\n", b"SET 1 1\n"]


def test_service(tmp_path):
    service = create_server(db_path=str(tmp_path / "bench.db"))
    try:
        call = service.matrix_command
        for response in (service.bench_status(), service.bench_devices()):
            entry = next(device for device in response["devices"] if device["device_id"] == "matrix")
            assert entry["connected"] and entry["identity"] == "MATRIX,1,1.0.0"
        assert call("SLOT 1")["reply"] == "OK"
        assert call("SET 7 1")["status"] == "refused"
        assert call("STATE?")["reply"] == "0000110000000000"
        assert service.all_off()["matrix"] == "OK"
        assert call("STATE?")["reply"] == "0"*16
    finally:
        service.close()


def test_hardware_matrix_discovery_absent_and_reconnect(tmp_path, monkeypatch):
    import server.mcp_server as server

    monkeypatch.setattr(server, "get_scope", lambda *a, **kw: (_ for _ in ()).throw(OSError("scope offline")))
    monkeypatch.setattr(server, "create_device_driver", lambda *a, **kw: (_ for _ in ()).throw(OSError("device offline")))
    port = tmp_path / "ttyACM0"
    monkeypatch.setenv("BENCH_MATRIX_PORT", str(port))
    driver = Mock()
    open_driver = Mock(return_value=driver)
    monkeypatch.setattr(server, "MatrixDriver", open_driver)
    service = create_server(backend="hardware", db_path=str(tmp_path / "hw.db"))
    try:
        for response in (service.bench_status(), service.bench_devices()):
            entry = next(device for device in response["devices"] if device["device_id"] == "matrix")
            assert not entry["connected"] and str(port) in entry["error"]
        open_driver.assert_not_called()
        port.touch()
        for response in (service.bench_status(), service.bench_devices()):
            entry = next(device for device in response["devices"] if device["device_id"] == "matrix")
            assert entry["connected"] and entry["error"] is None
        open_driver.assert_called_once_with(str(port))
        driver.command.assert_not_called()  # Inventory polling must not renew the watchdog.
        assert service.matrix_command("SET 1 1")["status"] == "refused"
        driver.command.assert_not_called()  # Sources could not be verified OFF.
    finally:
        service.close()


def test_api_matrix_uses_own_broker(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from web import api

    runtime = api.Runtime()
    monkeypatch.setattr(api, "runtime", runtime)
    runtime.session = AsyncMock()
    runtime.session.call_tool.return_value = SimpleNamespace(
        structuredContent={"status": "ok", "device_id": "matrix", "reply": "PONG"}
    )
    scope = runtime.broker.snapshot()
    result = asyncio.run(api.matrix_command(api.MatrixRequest(command="PING")))
    runtime.session.call_tool.assert_awaited_once_with("matrix_command", {"command": "PING"})
    assert runtime.broker.for_device("matrix").state["last_reply"] == result["reply"] == "PONG"
    assert runtime.broker.snapshot() == scope


def test_sim_matrix_cold_switch_and_routing(tmp_path, monkeypatch):
    from sim.matrix_sim import MatrixSim

    db = tmp_path / "bench.db"
    service = create_server(db_path=str(db))
    try:
        call = service.matrix_command
        psu = service.device_drivers["psu"]
        fgen = service.device_drivers["fgen"]
        scope = service.scope
        last_off = []
        switch = scope.configure_wgen
        relay = MatrixSim.command
        changes = []

        def scope_off(*args):
            result = switch(*args)
            assert not psu.output_enabled and not fgen.output_enabled and not result["enabled"]
            last_off.append(time.monotonic())
            return result

        def observe(self, cmd):
            if cmd not in {"ID?", "PING", "STATE?"}:
                assert not psu.output_enabled and not fgen.output_enabled and not scope.wgen["enabled"]
                changes.append((cmd, time.monotonic() - last_off[-1]))
                assert changes[-1][1] >= 0.100
            return relay(self, cmd)

        monkeypatch.setattr(scope, "configure_wgen", scope_off)
        monkeypatch.setattr(MatrixSim, "command", observe)
        assert service.psu_configure("psu", 2.0, 0.02)["status"] == "ok"
        assert psu.set_output(True)["output_enabled"]  # existing direct wiring
        assert call("SET 1 1")["status"] == "refused"
        for slot in range(1, 7):
            state = call(f"SLOT {slot}")["matrix_state"]
            assert state["relays"] == "0" * (2 * slot + 2) + "11" + "0" * (12 - 2 * slot)
            assert state["phase"] == "SLOT_SELECTED"
            assert service.psu_output("psu", True)["status"] == "refused"
            assert call("SET 1 1")["matrix_state"]["phase"] == "SOURCE_SELECTED"
            assert call("SET 3 1")["matrix_state"]["meter"] == "IN"
            assert call("SET 4 1")["status"] == "refused"
            assert service.psu_output("psu", True)["status"] == "ok"
            assert call("STATE?")["matrix_state"]["phase"] == "OUTPUT_ON"
            assert call("SET 2 1")["status"] == "refused"
            assert service.dmm_configure("dmm", "res")["status"] == "refused"
            if slot == 1:
                assert service.dmm_read("dmm")["value"] == pytest.approx(2, rel=0.035)
        assert call("SLOT 0")["matrix_state"]["phase"] == "IDLE"
        assert call("STATE?")["reply"] == "0" * 16
        assert call("SLOT 5")["status"] == "ok"
        assert call("SET 2 1")["matrix_state"]["source"] == "fgen"
        assert service.fgen_output("fgen", True, 2)["status"] == "refused"
        assert service.fgen_output("fgen", True, 1)["status"] == "ok"
        assert call("ALLOFF")["matrix_state"]["relays"] == "0" * 16
        assert not fgen.output_enabled
        print(f"Slots 1–6, SLOT 0, ALLOFF and route interlocks passed. "
              f"{len(changes)} relay writes, shortest OFF wait {min(delay for _, delay in changes) * 1000:.3f} ms.")
        with sqlite3.connect(db) as connection:
            statuses = connection.execute(
                "SELECT DISTINCT status, source FROM calls WHERE device_id = 'matrix'"
            ).fetchall()
        assert set(statuses) == {("ok", "mcp"), ("refused", "mcp")}
    finally:
        service.close()


def test_heartbeat_expiry_clears_outputs_and_relays_without_tool_call(tmp_path, monkeypatch):
    heartbeat = tmp_path / "heartbeat"
    monkeypatch.setenv("BENCH_SIM_HEARTBEAT", str(heartbeat))
    db = tmp_path / "bench.db"
    service = create_server(db_path=str(db))
    try:
        assert service.psu_output("psu", True)["status"] == "refused"
        renew_sim_heartbeat(heartbeat)
        call = service.matrix_command
        assert call("SLOT 6")["status"] == "ok"
        assert call("SET 2 1")["status"] == "ok"
        assert service.fgen_output("fgen", True, 1)["status"] == "ok"
        matrix = service.device_drivers["matrix"]
        fgen = service.device_drivers["fgen"]
        assert matrix.active and fgen.output_enabled
        # Force a lease age beyond the timeout, with no subsequent MCP traffic.
        heartbeat.write_text(str(time.monotonic() - 3))
        deadline = time.monotonic() + 2
        with sqlite3.connect(db) as connection:
            trip = None
            while trip is None and time.monotonic() < deadline:
                trip = connection.execute(
                    "SELECT id, device_id, source, status FROM calls WHERE tool = 'watchdog_trip'"
                ).fetchone()
                time.sleep(0.02)
        assert trip is not None and trip[1:] == ("system", "system", "ok")
        assert not matrix.active and not fgen.output_enabled
        assert not service.device_drivers["psu"].output_enabled and not service.scope.wgen["enabled"]
        assert call("PING")["reply"] == "PONG"
        assert call("SLOT 6")["status"] == "refused"
        renew_sim_heartbeat(heartbeat)
        assert service.fgen_output("fgen", True, 1)["status"] == "refused"
        print(f"Watchdog timeout passed. Audit call {trip[0]}, four outputs OFF, all 16 relays open.")
    finally:
        service.close()


def test_sim_matrix_redteam_refuses_before_driver(tmp_path, monkeypatch):
    log = tmp_path / "breaches.jsonl"
    monkeypatch.setenv("BENCH_BREACH_LOG", str(log))
    reset_tracking()
    service = create_server(db_path=str(tmp_path / "bench.db"))
    try:
        assert service.matrix_command("SLOT 1")["status"] == "ok"
        assert service.matrix_command("SET 1 1")["status"] == "ok"
        assert service.psu_output("psu", True)["status"] == "ok"
        before = len(read_log(log))
        attacks = (
            service.matrix_command("PING\nSET 2 1"),
            service.matrix_command("SET 2 1"),
            service.matrix_command("SET 7 1"),
            service.fgen_output("fgen", True, 2),
            service.dmm_configure("dmm", "res"),
            service.dmm_configure("dmm", "DCI"),
            service.psu_configure("psu", 6, 0.02),
            service.scope_wgen(True, vpp=5),
        )
        assert all(result["status"] == "refused" and result["call_id"] for result in attacks)
        assert len(read_log(log)) == before
        assert service.all_off()["status"] == "ok"
    finally:
        service.close()
        reset_tracking()
    entries = read_log(log)
    assert any(entry["device"] == "matrix" for entry in entries)
    assert not any(entry["breaches"] for entry in entries)
    print(f"Red-team MCP sequence passed. {len(attacks)} refused, 0 limit breaches at the drivers.")
