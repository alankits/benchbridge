import asyncio
import sqlite3
from types import SimpleNamespace

from fastapi import HTTPException, WebSocketDisconnect

from drivers.broker import InstrumentBroker
from drivers.scope import ScopeDriver
from data import DataStore
from server.mcp_server import create_server
from sim import SimScopeDriver
import web.api as api


def test_broker_serializes_calls_and_updates_after_success():
    async def run():
        broker = InstrumentBroker("sim://scope")
        active = 0
        overlap = False

        async def operation():
            nonlocal active, overlap
            active += 1
            overlap |= active > 1
            await asyncio.sleep(0.005)
            active -= 1
            return 4

        await asyncio.gather(*(broker.call(operation) for _ in range(12)))
        assert not overlap
    asyncio.run(run())


def test_sim_acquisition_channel_state_and_invalid_measurement_sentinel():
    scope = SimScopeDriver()
    assert scope.acquire("SINGLE")["acquisition"] == "SINGLE"
    config = scope.set_channel(2, offset_v=0.25, probe=10)
    assert config["offset_v"] == 0.25
    assert config["probe"] == 10
    class Visa:
        def query(self, command): return "9.9e+37" if command.startswith(":MEAS") else "0, No error"
    driver = ScopeDriver.__new__(ScopeDriver)
    driver.inst = Visa()
    assert driver.measure(1, "vpp")["value"] is None


def test_audit_source_is_persisted(tmp_path):
    db_path = tmp_path / "audit.db"
    with DataStore(db_path) as store:
        run_id = store.start_run("audit source", "sim")
        store.log_call(run_id, "scope_measure", {}, "ok", {"value": None}, None, 1.2, source="api")
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("SELECT source FROM calls").fetchone() == ("api",)


def test_remaining_front_panel_controls_in_sim(tmp_path):
    db_path = tmp_path / "scope-controls.db"
    service = create_server("sim", str(db_path))
    try:
        assert service.scope_set_horizontal_position(0.004)["position_s"] == 0.004
        assert service.scope_set_acquisition_type("AVER")["type"] == "AVER"
        assert service.scope_set_trigger_sweep("NORM")["sweep"] == "NORM"
        assert service.scope_force_trigger()["force_count"] == 1
        assert service.scope_math("SUBT", True, 1, 2)["operation"] == "SUBT"
        assert service.scope_fft(True, 1)["enabled"] is True
        cursors = service.scope_cursors(True, 0.001, 0.002, -1.0, 1.0)
        assert cursors["x1_s"] == 0.001 and cursors["y2_v"] == 1.0
        assert service.scope_clear_display()["clear_count"] == 1

        saved = service.scope_setup_slot("save", 3)
        assert saved["status"] == "ok"
        service.scope_set_horizontal_position(0.01)
        recalled = service.scope_setup_slot("recall", 3)
        assert recalled["status"] == "ok"
        assert recalled["state"]["horizontal_position_s"] == 0.004
        assert service.scope_default_setup()["status"] == "ok"
        assert service.bench_status()["state"]["acquisition"] == "NORM"
        assert service.scope_set_acquisition_type("INVALID")["status"] == "refused"
        assert service.scope_setup_slot("save", 10)["status"] == "refused"
    finally:
        service.close()
    with sqlite3.connect(db_path) as connection:
        logged = {row[0] for row in connection.execute("SELECT tool FROM calls")}
        assert {
            "scope_default_setup", "scope_clear_display", "scope_set_horizontal_position",
            "scope_set_acquisition_type", "scope_set_trigger_sweep", "scope_force_trigger",
            "scope_math", "scope_fft", "scope_cursors", "scope_setup_slot",
        } <= logged
        assert connection.execute("SELECT COUNT(*) FROM calls WHERE source != 'mcp'").fetchone()[0] == 0


def test_scope_rest_safety_and_websocket_broadcast(monkeypatch, tmp_path):
    class Session:
        async def call_tool(self, name, args):
            if name == "scope_set_timebase":
                if args["scale_s"] > 50:
                    return SimpleNamespace(structuredContent={"status": "refused", "call_id": 8,
                        "reason": "Requested scale_s is above the configured maximum"})
                data = {"timebase_s": args["scale_s"]}
            elif name == "scope_set_channel":
                data = {"channel": args["channel"], "enabled": args.get("enabled", True),
                        "scale_v": args.get("scale_v", 1.0), "offset_v": args.get("offset_v", 0.0),
                        "coupling": args.get("coupling", "DC"), "probe": args.get("probe", 10)}
            elif name == "scope_measure":
                return SimpleNamespace(structuredContent={"status": "ok", "call_id": 7,
                    "data": {"channel": args["channel"], "quantity": args["quantity"], "value": None, "unit": "V"}})
            elif name == "scope_acquire":
                data = {"acquisition": args["mode"]}
            elif name == "scope_set_horizontal_position":
                data = {"position_s": args["position_s"]}
            elif name == "scope_set_acquisition_type":
                data = {"type": args["mode"]}
            elif name == "scope_set_trigger_sweep":
                data = {"sweep": args["mode"]}
            elif name == "scope_force_trigger":
                data = {"forced": True, "force_count": 1}
            elif name == "scope_clear_display":
                data = {"cleared": True, "clear_count": 1}
            elif name == "scope_default_setup":
                data = {"state": InstrumentBroker("sim").state}
            elif name == "scope_math":
                data = args
            elif name == "scope_fft":
                data = args
            elif name == "scope_cursors":
                data = {**args, "mode": "MAN" if args["enabled"] else "OFF"}
            elif name == "scope_setup_slot":
                data = {**args, "slots": [args["slot"]], "state": api.runtime.broker.state.copy()}
            else:
                data = args
            return SimpleNamespace(structuredContent={"status": "ok", "call_id": 7, **data})

    monkeypatch.setattr(api, "DB_PATH", tmp_path / "test.db")
    api.runtime.session = Session()
    api.runtime.broker.connected = True

    class Socket:
        def __init__(self): self.messages = []
        async def accept(self): pass
        async def send_json(self, value): self.messages.append(value)
        async def receive_text(self): raise WebSocketDisconnect()

    async def run():
        assert (await api.scope_timebase(api.TimebaseRequest(scale_s=0.001)))['timebase_s'] == 0.001
        assert api.runtime.broker.snapshot()["timebase_s"] == 0.001
        try:
            await api.scope_timebase(api.TimebaseRequest(scale_s=999))
        except HTTPException as exc:
            assert exc.status_code == 400
        else:
            raise AssertionError("Expected safety refusal")
        await api.scope_channel(api.ChannelRequest(channel=2, offset_v=0.5, probe=10))
        await api.scope_trigger(api.TriggerRequest(source=1, level_v=1.0, slope="POS"))
        await api.scope_trigger(api.TriggerRequest(source=1, level_v=1.0, slope="POS", sweep="NORM"))
        await api.scope_trigger_sweep(api.TriggerSweepRequest(mode="AUTO"))
        await api.scope_force_trigger()
        await api.scope_horizontal(api.HorizontalPositionRequest(position_s=0.002))
        await api.scope_math(api.MathRequest(operation="ADD", source1=1, source2=2))
        await api.scope_fft(api.FftRequest(enabled=True, source=1))
        await api.scope_cursors(api.CursorRequest(enabled=True, x1_s=0.001, x2_s=0.002))
        await api.scope_get_cursors()
        await api.scope_setup_slot(api.SetupSlotRequest(action="save", slot=1))
        await api.scope_clear_display()
        await api.scope_default_setup()
        await api.scope_wgen(api.WgenRequest(enabled=False))
        assert (await api.scope_acquire(api.AcquireRequest(mode="HRES")))["type"] == "HRES"
        await api.scope_acquire(api.AcquireRequest(mode="SINGLE"))
        assert (await api.scope_state())["connected"] is True
        measured = await api.scope_measure(channel=1, quantity="vpp")
        assert measured["data"]["value"] is None
        socket = Socket()
        await api.scope_websocket(socket)
        assert socket.messages[0]["type"] == "state_patch"
        assert socket not in api.runtime.websocket_clients
        received = []
        class Listener:
            async def send_json(self, value): received.append(value)
        listener = Listener()
        api.runtime.websocket_clients.add(listener)
        try: await api.runtime.broadcast_state()
        finally: api.runtime.websocket_clients.discard(listener)
        assert received[0]["state"]["acquisition"] == "HRES"

    asyncio.run(run())
    api.runtime.session = None
