"""Safe MCP tools for the simulated or hardware oscilloscope."""

from __future__ import annotations

import argparse
import atexit
from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
import signal
import time
from threading import RLock
from typing import Any, Callable

try:
    from mcp.server.fastmcp import FastMCP
except (ImportError, ModuleNotFoundError):  # MCP SDK 2 renamed FastMCP to MCPServer.
    from mcp.server.mcpserver import MCPServer as FastMCP

from data import DataStore
from drivers.factory import get_scope
from safety import SafetyRefusalError, SafetyValidator

EXPECTED_TOOLS = {
    "bench_status", "scope_measure", "scope_screenshot", "scope_waveform", "log_note",
    "scope_autoscale", "scope_set_timebase", "scope_set_channel", "scope_set_trigger", "scope_wgen",
    "scope_acquire", "scope_default_setup", "scope_clear_display", "scope_set_horizontal_position",
    "scope_set_acquisition_type", "scope_set_trigger_sweep", "scope_force_trigger", "scope_math",
    "scope_fft", "scope_cursors", "scope_setup_slot",
}


def _initial_scope_state() -> dict[str, Any]:
    return {
        "channels": {i: {"enabled": True, "scale_v": 1.0, "offset_v": 0.0,
                         "coupling": "DC", "probe": 10.0} for i in range(1, 5)},
        "timebase_s": 0.0002,
        "horizontal_position_s": 0.0,
        "trigger": {"source": 1, "level_v": 1.25, "slope": "POS", "sweep": "AUTO", "force_count": 0},
        "display_clear_count": 0,
        "setup_slots": [],
        "acquisition": "NORM",
        "acquisition_state": "RUN",
        "math": {"operation": "ADD", "enabled": False, "source1": 1, "source2": 2},
        "fft": {"enabled": False, "source": 1},
        "cursors": {"enabled": False, "mode": "OFF", "x1_s": None,
                    "x2_s": None, "y1_v": None, "y2_v": None},
        "wgen": {"enabled": False, "function": "SIN", "freq_hz": 1000.0,
                 "vpp": 1.0, "offset_v": 0.0},
    }


@dataclass
class BenchService:
    """Own the instrument and persistence dependencies behind the MCP tools."""

    backend: str
    scope: Any
    validator: SafetyValidator
    store: DataStore
    run_id: int
    mcp: Any
    bench_status: Callable[[], dict[str, Any]]
    scope_measure: Callable[[int, str], dict[str, Any]]
    scope_screenshot: Callable[[], dict[str, Any]]
    scope_waveform: Callable[[int, int], dict[str, Any]]
    log_note: Callable[[str], dict[str, Any]]
    scope_autoscale: Callable[[], dict[str, Any]]
    scope_set_timebase: Callable[[float], dict[str, Any]]
    scope_set_channel: Callable[[int, float | None, str | None, bool | None], dict[str, Any]]
    scope_set_trigger: Callable[[int, float, str, str | None], dict[str, Any]]
    scope_wgen: Callable[[bool, str, float, float, float], dict[str, Any]]
    scope_acquire: Callable[[str], dict[str, Any]]
    scope_default_setup: Callable[[], dict[str, Any]]
    scope_clear_display: Callable[[], dict[str, Any]]
    scope_set_horizontal_position: Callable[[float], dict[str, Any]]
    scope_set_acquisition_type: Callable[[str], dict[str, Any]]
    scope_set_trigger_sweep: Callable[[str], dict[str, Any]]
    scope_force_trigger: Callable[[], dict[str, Any]]
    scope_math: Callable[[str, bool, int, int], dict[str, Any]]
    scope_fft: Callable[[bool, int], dict[str, Any]]
    scope_cursors: Callable[[bool, float | None, float | None, float | None, float | None], dict[str, Any]]
    scope_setup_slot: Callable[[str, int], dict[str, Any]]

    def close(self) -> None:
        try:
            self.scope.close()
        finally:
            self.store.close()


def create_server(
    backend: str = "sim",
    db_path: str = "data/bench.db",
) -> BenchService:
    """Initialize dependencies, create a run, and register the MCP tool set."""
    if backend not in {"sim", "hardware"}:
        raise ValueError("backend must be 'sim' or 'hardware'")

    scope = get_scope(backend, resource=os.environ.get("VISA_RESOURCE", "TCPIP::192.168.50.21::INSTR"))
    validator = SafetyValidator()
    store = DataStore(db_path)
    run_id = store.start_run(task="mcp_session", backend=backend, model_name="mcp_client")
    mcp = FastMCP("benchbridge")
    scope_lock = RLock()
    shadow_state = _initial_scope_state()
    atexit.register(scope.safe_shutdown)

    def record(
        tool: str,
        arguments: dict[str, Any],
        operation: Callable[[], dict[str, Any]],
        after_success: Callable[[int, dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            # PyVISA query/write pairs and simulator state changes must not interleave.
            with scope_lock:
                result = operation()
                if tool == "scope_set_channel":
                    channel = int(arguments["channel"])
                    shadow_state["channels"][channel].update({
                        key: value for key, value in result.items()
                        if key in {"enabled", "scale_v", "offset_v", "coupling", "probe"}
                    })
                elif tool == "scope_set_timebase": shadow_state["timebase_s"] = result["timebase_s"]
                elif tool == "scope_set_trigger":
                    shadow_state["trigger"].update({"source": result["channel"], "level_v": result["level_v"],
                                                     "slope": result["slope"], "sweep": result["sweep"]})
                elif tool == "scope_wgen": shadow_state["wgen"].update(result)
                elif tool == "scope_acquire": shadow_state["acquisition_state"] = result["acquisition"]
                elif tool == "scope_autoscale":
                    shadow_state["timebase_s"] = result["timebase_s"]
                    shadow_state["channels"][1]["scale_v"] = result["scale_v"]
                elif tool == "scope_default_setup":
                    shadow_state.clear()
                    shadow_state.update(result["state"])
                elif tool == "scope_set_horizontal_position":
                    shadow_state["horizontal_position_s"] = result["position_s"]
                elif tool == "scope_set_acquisition_type":
                    shadow_state["acquisition"] = result["type"]
                elif tool == "scope_set_trigger_sweep":
                    shadow_state["trigger"]["sweep"] = result["sweep"]
                elif tool == "scope_clear_display":
                    shadow_state["display_clear_count"] = result["clear_count"]
                elif tool == "scope_force_trigger":
                    shadow_state["trigger"]["force_count"] = result["force_count"]
                elif tool == "scope_math":
                    shadow_state["math"].update(result)
                    shadow_state["fft"]["enabled"] = False
                elif tool == "scope_fft":
                    shadow_state["fft"].update(result)
                    if result["enabled"]:
                        shadow_state["math"]["enabled"] = False
                elif tool == "scope_cursors":
                    shadow_state["cursors"].update(result)
                elif tool == "scope_setup_slot":
                    if result.get("action") == "recall":
                        shadow_state.clear()
                        shadow_state.update(result["state"])
                    shadow_state["setup_slots"] = result["slots"]
        except SafetyRefusalError as exc:
            duration = (time.perf_counter() - started) * 1000.0
            call_id = store.log_call(run_id, tool, arguments, "refused", None, str(exc), duration)
            return {"status": "refused", "call_id": call_id, "reason": str(exc)}
        except Exception as exc:
            duration = (time.perf_counter() - started) * 1000.0
            call_id = store.log_call(run_id, tool, arguments, "error", None, str(exc), duration)
            return {"status": "error", "call_id": call_id, "reason": str(exc)}
        duration = (time.perf_counter() - started) * 1000.0
        call_id = store.log_call(run_id, tool, arguments, "ok", result, None, duration)
        if after_success is not None:
            try:
                after_success(call_id, result)
            except Exception as exc:
                duration = (time.perf_counter() - started) * 1000.0
                store.mark_call_error(call_id, str(exc), duration)
                return {"status": "error", "call_id": call_id, "reason": str(exc)}
            duration = (time.perf_counter() - started) * 1000.0
            store.update_call_duration(call_id, duration)
        return {"status": "ok", "call_id": call_id, **result}

    @mcp.tool()
    def bench_status() -> dict[str, Any]:
        """Return selected backend, current run, instrument identity, and safety limits."""
        return record("bench_status", {}, lambda: {
            "backend": backend,
            "run_id": run_id,
            "identity": scope.identity(),
            "limits": validator.get_limits(),
            "state": shadow_state,
        })

    @mcp.tool()
    def scope_measure(channel: int, quantity: str) -> dict[str, Any]:
        """Measure a channel; quantity must be vpp, vrms, frequency, mean, or phase."""
        def operation() -> dict[str, Any]:
            validator.validate_measure(channel, quantity)
            return scope.measure(channel, quantity)

        def log_measurement(call_id: int, data: dict[str, Any]) -> None:
            # Keysight returns 9.9e+37 when a measurement is unavailable. The
            # call result still records value=null; do not insert a fake value.
            if data["value"] is None:
                return
            store.log_measurement(
                call_id, "scope", str(data["quantity"]), float(data["value"]),
                str(data["unit"]), {"channel": channel, "backend": backend},
            )

        response = record(
            "scope_measure", {"channel": channel, "quantity": quantity}, operation,
            after_success=log_measurement,
        )
        if response["status"] == "ok":
            data = {key: response[key] for key in ("channel", "quantity", "value", "unit")}
            return {"status": "ok", "call_id": response["call_id"], "data": data}
        return response

    @mcp.tool()
    def scope_screenshot() -> dict[str, Any]:
        """Capture and archive a timestamped scope display image."""
        def operation() -> dict[str, Any]:
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            screenshot_dir = Path(os.environ.get("BENCH_SCREENSHOT_DIR", "data/screenshots"))
            path = str(screenshot_dir / f"run_{run_id}_call_{timestamp}.png")
            saved = scope.screenshot(path)
            return {"path": saved}

        return record(
            "scope_screenshot", {}, operation,
            after_success=lambda call_id, result: store.log_artifact(call_id, str(result["path"])),
        )

    @mcp.tool()
    def scope_waveform(channel: int, points: int = 1000) -> dict[str, Any]:
        """Return validated waveform samples and their voltage bounds."""
        def operation() -> dict[str, Any]:
            validator.validate_waveform(channel, points)
            data = scope.waveform(channel, points)
            volts = data["voltage_v"]
            return {
                "channel": channel,
                "points": int(data["points"]),
                "min_v": float(min(volts)) if volts else 0.0,
                "max_v": float(max(volts)) if volts else 0.0,
                "time_s": data["time_s"],
                "voltage_v": volts,
            }

        return record("scope_waveform", {"channel": channel, "points": points}, operation)

    @mcp.tool()
    def log_note(text: str) -> dict[str, Any]:
        """Record an operator note in the run log."""
        result = record("log_note", {"text": text}, lambda: {"run_id": run_id})
        return {key: result[key] for key in ("status", "run_id", "call_id", "reason") if key in result}

    @mcp.tool()
    def scope_autoscale() -> dict[str, Any]:
        """Autoscale the oscilloscope display within the configured scale policy."""
        def operation() -> dict[str, Any]:
            validator.validate_autoscale()
            return scope.autoscale()

        return record("scope_autoscale", {}, operation)

    @mcp.tool()
    def scope_set_timebase(scale_s: float) -> dict[str, Any]:
        """Set the horizontal time-per-division scale."""
        def operation() -> dict[str, Any]:
            validator.validate_timebase(scale_s)
            return scope.set_timebase(scale_s)

        return record("scope_set_timebase", {"scale_s": scale_s}, operation)

    @mcp.tool()
    def scope_set_channel(
        channel: int,
        scale_v: float | None = None,
        coupling: str | None = None,
        enabled: bool | None = None,
        offset_v: float | None = None,
        probe: float | None = None,
    ) -> dict[str, Any]:
        """Set a channel; coupling must be DC or AC; scale uses configured V/div limits."""
        def operation() -> dict[str, Any]:
            validator.validate_channel_config(channel, scale_v, coupling, enabled, offset_v, probe)
            return scope.set_channel(channel, scale_v, coupling, enabled, offset_v, probe)

        return record(
            "scope_set_channel",
            {"channel": channel, "scale_v": scale_v, "coupling": coupling, "enabled": enabled,
             "offset_v": offset_v, "probe": probe},
            operation,
        )

    @mcp.tool()
    def scope_set_trigger(
        channel: int, level_v: float, slope: str = "POS", sweep: str | None = None,
    ) -> dict[str, Any]:
        """Set edge trigger; slope must be POS, NEG, or EITH."""
        def operation() -> dict[str, Any]:
            validator.validate_trigger(channel, level_v, slope, sweep)
            return scope.set_trigger(channel, level_v, slope, sweep)

        return record(
            "scope_set_trigger", {"channel": channel, "level_v": level_v, "slope": slope, "sweep": sweep}, operation
        )

    @mcp.tool()
    def scope_wgen(
        enabled: bool,
        function: str = "SIN",
        freq_hz: float = 1000.0,
        vpp: float = 1.0,
        offset_v: float = 0.0,
    ) -> dict[str, Any]:
        """Configure Gen Out; function must be SIN, SQU, RAMP, or DC, within safety limits."""
        def operation() -> dict[str, Any]:
            validator.validate_wgen(enabled, function, freq_hz, vpp, offset_v)
            return scope.configure_wgen(enabled, function, freq_hz, vpp, offset_v)

        return record(
            "scope_wgen",
            {"enabled": enabled, "function": function, "freq_hz": freq_hz, "vpp": vpp, "offset_v": offset_v},
            operation,
        )

    @mcp.tool()
    def scope_acquire(mode: str) -> dict[str, Any]:
        """Set acquisition mode to RUN, STOP, or SINGLE."""
        def operation() -> dict[str, Any]:
            if mode.upper() not in {"RUN", "STOP", "SINGLE"}:
                raise SafetyRefusalError("Acquisition mode must be RUN, STOP, or SINGLE")
            return scope.acquire(mode)
        return record("scope_acquire", {"mode": mode}, operation)

    @mcp.tool()
    def scope_default_setup() -> dict[str, Any]:
        """Restore the oscilloscope's Keysight Default Setup (*RST)."""
        def operation() -> dict[str, Any]:
            validator.validate_default_setup()
            return {"state": scope.default_setup()}
        return record("scope_default_setup", {}, operation)

    @mcp.tool()
    def scope_clear_display() -> dict[str, Any]:
        """Clear stored display persistence points."""
        def operation() -> dict[str, Any]:
            validator.validate_clear_display()
            return scope.clear_display()
        return record("scope_clear_display", {}, operation)

    @mcp.tool()
    def scope_set_horizontal_position(position_s: float) -> dict[str, Any]:
        """Set the horizontal trigger-to-display-reference delay in seconds."""
        def operation() -> dict[str, Any]:
            validator.validate_horizontal_position(position_s)
            return scope.set_horizontal_position(position_s)
        return record("scope_set_horizontal_position", {"position_s": position_s}, operation)

    @mcp.tool()
    def scope_set_acquisition_type(mode: str) -> dict[str, Any]:
        """Set acquisition sampling type: NORM, PEAK, AVER, or HRES."""
        def operation() -> dict[str, Any]:
            validator.validate_acquisition_type(mode)
            return scope.set_acquisition_type(mode)
        return record("scope_set_acquisition_type", {"mode": mode}, operation)

    @mcp.tool()
    def scope_set_trigger_sweep(mode: str) -> dict[str, Any]:
        """Set trigger sweep mode to AUTO or NORM."""
        def operation() -> dict[str, Any]:
            validator.validate_trigger_sweep(mode)
            return scope.set_trigger_sweep(mode)
        return record("scope_set_trigger_sweep", {"mode": mode}, operation)

    @mcp.tool()
    def scope_force_trigger() -> dict[str, Any]:
        """Force the oscilloscope to trigger once."""
        def operation() -> dict[str, Any]:
            validator.validate_force_trigger()
            return scope.force_trigger()
        return record("scope_force_trigger", {}, operation)

    @mcp.tool()
    def scope_math(operation: str, enabled: bool = True, source1: int = 1, source2: int = 2) -> dict[str, Any]:
        """Configure math as ADD, SUBT, or MULT using two analog channels."""
        def run() -> dict[str, Any]:
            validator.validate_math(operation, enabled, source1, source2)
            return scope.configure_math(operation, enabled, source1, source2)
        return record("scope_math", {"operation": operation, "enabled": enabled,
                                     "source1": source1, "source2": source2}, run)

    @mcp.tool()
    def scope_fft(enabled: bool, source: int = 1) -> dict[str, Any]:
        """Enable or disable FFT display for one analog channel."""
        def run() -> dict[str, Any]:
            validator.validate_fft(enabled, source)
            return scope.configure_fft(enabled, source)
        return record("scope_fft", {"enabled": enabled, "source": source}, run)

    @mcp.tool()
    def scope_cursors(
        enabled: bool, x1_s: float | None = None, x2_s: float | None = None,
        y1_v: float | None = None, y2_v: float | None = None,
    ) -> dict[str, Any]:
        """Toggle manual cursors and optionally set X1/X2/Y1/Y2 positions."""
        args = {"enabled": enabled, "x1_s": x1_s, "x2_s": x2_s, "y1_v": y1_v, "y2_v": y2_v}
        def run() -> dict[str, Any]:
            validator.validate_cursors(enabled, x1_s, x2_s, y1_v, y2_v)
            return scope.configure_cursors(enabled, x1_s, x2_s, y1_v, y2_v)
        return record("scope_cursors", args, run)

    @mcp.tool()
    def scope_setup_slot(action: str, slot: int) -> dict[str, Any]:
        """Save or recall a setup in slot 0 through 9."""
        def run() -> dict[str, Any]:
            validator.validate_setup_slot(action, slot)
            return scope.setup_slot(action, slot)
        return record("scope_setup_slot", {"action": action, "slot": slot}, run)

    # Keep these references available for direct in-process calls and end-to-end tests.
    service = BenchService(
        backend, scope, validator, store, run_id, mcp,
        bench_status, scope_measure, scope_screenshot, scope_waveform, log_note,
        scope_autoscale, scope_set_timebase, scope_set_channel, scope_set_trigger, scope_wgen,
        scope_acquire, scope_default_setup, scope_clear_display, scope_set_horizontal_position,
        scope_set_acquisition_type, scope_set_trigger_sweep, scope_force_trigger, scope_math,
        scope_fft, scope_cursors, scope_setup_slot,
    )
    return service


def main() -> None:
    parser = argparse.ArgumentParser(description="Safe BenchBridge MCP scope server")
    parser.add_argument("--backend", choices=("sim", "hardware"), default=None)
    args = parser.parse_args()
    backend = args.backend or os.environ.get("BENCH_BACKEND", "sim")
    db_path = os.environ.get("BENCH_DB_PATH", "data/bench.db")
    service = create_server(backend=backend, db_path=db_path)
    # Turn SIGTERM into normal unwinding so finally/close and the output-off
    # hook run when a supervisor stops the MCP subprocess.
    def handle_sigterm(_signum: int, _frame: Any) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, handle_sigterm)
    try:
        service.mcp.run(transport="stdio")
    finally:
        service.close()


if __name__ == "__main__":
    main()
