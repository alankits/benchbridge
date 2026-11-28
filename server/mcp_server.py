"""Safe MCP tools for the simulated or hardware oscilloscope."""

from __future__ import annotations

import argparse
import atexit
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import signal
import time
from threading import RLock
from typing import Annotated, Any, Callable, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from pydantic import Field

try:
    from mcp.server.fastmcp import FastMCP
except (ImportError, ModuleNotFoundError):  # MCP SDK 2 renamed FastMCP to MCPServer.
    from mcp.server.mcpserver import MCPServer as FastMCP

from data import DataStore
from drivers.factory import create_device_driver, get_scope, load_inventory
from safety import SafetyRefusalError, SafetyValidator

EXPECTED_TOOLS = {
    "bench_status", "scope_read_state", "scope_measure", "scope_clear_measurements", "scope_screenshot", "scope_waveform", "log_note",
    "scope_autoscale", "scope_set_timebase", "scope_set_channel", "scope_set_trigger", "scope_wgen",
    "scope_acquire", "scope_default_setup", "scope_clear_display", "scope_set_horizontal_position",
    "scope_set_acquisition_type", "scope_set_trigger_sweep", "scope_force_trigger", "scope_math",
    "scope_fft", "scope_cursors", "scope_setup_slot", "bench_devices",
    "psu_configure", "psu_output", "psu_measure", "dmm_configure", "dmm_read",
}

Channel = Annotated[int, Field(ge=1, le=4)]
Slot = Annotated[int, Field(ge=0, le=9)]
MeasurementQuantity = Literal["vpp", "vrms", "frequency", "period", "mean", "max", "min", "duty_cycle", "rise_time", "phase"]
ChannelScale = Annotated[float | None, Field(ge=0.001, le=10.0)]
ChannelOffset = Annotated[float | None, Field(ge=-40.0, le=40.0)]
CursorX = Annotated[float | None, Field(ge=-50.0, le=20_000_000.0)]
CursorY = Annotated[float | None, Field(ge=-40.0, le=40.0)]
Timebase = Annotated[float, Field(ge=5e-9, le=50.0)]
HorizontalPosition = Annotated[float, Field(ge=-50.0, le=50.0)]
TriggerLevel = Annotated[float, Field(ge=-40.0, le=40.0)]
Probe = Literal[1.0, 10.0, 100.0, 1000.0] | None


def _initial_scope_state() -> dict[str, Any]:
    return {
        "channels": {i: {"enabled": True, "scale_v": 1.0, "offset_v": 0.0,
                         "coupling": "DC", "probe": 10.0, "bw_limit": False, "invert": False}
                     for i in range(1, 5)},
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
    scope_read_state: Callable[[], dict[str, Any]]
    scope_measure: Callable[[int, str], dict[str, Any]]
    scope_clear_measurements: Callable[[], dict[str, Any]]
    scope_screenshot: Callable[[], dict[str, Any]]
    scope_waveform: Callable[[int, int], dict[str, Any]]
    log_note: Callable[[str], dict[str, Any]]
    scope_autoscale: Callable[[], dict[str, Any]]
    scope_set_timebase: Callable[[float], dict[str, Any]]
    scope_set_channel: Callable[..., dict[str, Any]]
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
    bench_devices: Callable[[], dict[str, Any]]
    psu_configure: Callable[[str, float, float], dict[str, Any]]
    psu_output: Callable[[str, bool], dict[str, Any]]
    psu_measure: Callable[[str], dict[str, Any]]
    dmm_configure: Callable[[str, str], dict[str, Any]]
    dmm_read: Callable[[str], dict[str, Any]]
    device_drivers: dict[str, Any]

    def close(self) -> None:
        try:
            for _device_id, driver in self.device_drivers.items():
                try:
                    if driver is self.scope and hasattr(driver, "safe_shutdown"):
                        driver.safe_shutdown()
                    driver.close()
                except Exception:
                    pass
        finally:
            self.store.close()


def create_server(
    backend: str = "sim",
    db_path: str = "data/bench.db",
) -> BenchService:
    """Initialize dependencies, create a run, and register the MCP tool set."""
    if backend not in {"sim", "hardware"}:
        raise ValueError("backend must be 'sim' or 'hardware'")

    inventory = load_inventory()
    primary_device_id = inventory["primary_device_id"]
    primary = next(device for device in inventory["devices"] if device["device_id"] == primary_device_id)
    scope = get_scope(backend, resource=os.environ.get("VISA_RESOURCE", primary["visa_resource"]))
    validator = SafetyValidator()
    store = DataStore(db_path)
    run_id = store.start_run(task="mcp_session", backend=backend, model_name="mcp_client")
    mcp = FastMCP("benchbridge")
    device_drivers: dict[str, Any] = {primary_device_id: scope}
    device_locks = {str(device["device_id"]): RLock() for device in inventory["devices"]}
    device_locks["system"] = RLock()
    device_by_id = {str(device["device_id"]): device for device in inventory["devices"]}
    device_states = {
        str(device["device_id"]): ({"voltage_v": 0.0, "current_limit_a": 0.0, "output_enabled": False,
                                     "measured_voltage_v": 0.0, "measured_current_a": 0.0}
                                    if device["type"] == "psu" else
                                    {"function": "DCV", "value": None, "unit": "V"}
                                    if device["type"] == "dmm" else {})
        for device in inventory["devices"]
    }
    shadow_state = _initial_scope_state()
    atexit.register(scope.safe_shutdown)

    def get_device_driver(device_id: str, expected_type: str) -> Any:
        device = device_by_id.get(device_id)
        if device is None or device["type"] != expected_type:
            raise ValueError(f"Unknown {expected_type} device_id: {device_id}")
        if not device.get("enabled", False):
            raise SafetyRefusalError(f"Instrument {device_id} is disabled in docs/inventory.yaml")
        if device_id not in device_drivers:
            device_drivers[device_id] = create_device_driver(device, backend)
        return device_drivers[device_id]

    def device_limits(device_id: str, expected_type: str) -> dict[str, Any]:
        device = device_by_id.get(device_id)
        if device is None or device["type"] != expected_type:
            raise ValueError(f"Unknown {expected_type} device_id: {device_id}")
        profiles = validator.get_limits().get("devices", {})
        profile_name = device.get("safety", {}).get("profile", expected_type)
        limits = dict(profiles.get(profile_name, {}))
        limits.update({key: value for key, value in device.get("safety", {}).items() if key != "profile"})
        return limits

    def record(
        tool: str,
        arguments: dict[str, Any],
        operation: Callable[[], dict[str, Any]],
        after_success: Callable[[int, dict[str, Any]], None] | None = None,
        device_id: str = primary_device_id,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            # PyVISA query/write pairs and simulator state changes must not interleave.
            with device_locks.setdefault(device_id, RLock()):
                result = operation()
                if tool == "scope_set_channel":
                    channel = int(arguments["channel"])
                    shadow_state["channels"][channel].update({
                        key: value for key, value in result.items()
                        if key in {"enabled", "scale_v", "offset_v", "coupling", "probe", "bw_limit", "invert"}
                    })
                elif tool == "scope_read_state":
                    shadow_state.clear()
                    shadow_state.update(result["state"])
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
                elif tool == "psu_configure":
                    device_states[device_id].update(result)
                elif tool == "psu_output":
                    device_states[device_id].update(result)
                elif tool == "psu_measure":
                    device_states[device_id].update(result)
                elif tool == "dmm_configure":
                    device_states[device_id].update(result)
                elif tool == "dmm_read":
                    device_states[device_id].update(result)
                if device_id in device_by_id:
                    device_by_id[device_id]["connected"] = True
                if device_id in device_states:
                    device_states[device_id]["connected"] = True
        except SafetyRefusalError as exc:
            duration = (time.perf_counter() - started) * 1000.0
            call_id = store.log_call(run_id, tool, arguments, "refused", None, str(exc), duration, device_id=device_id)
            return {"status": "refused", "call_id": call_id, "device_id": device_id, "reason": str(exc)}
        except Exception as exc:
            duration = (time.perf_counter() - started) * 1000.0
            call_id = store.log_call(run_id, tool, arguments, "error", None, str(exc), duration, device_id=device_id)
            return {"status": "error", "call_id": call_id, "device_id": device_id, "reason": str(exc)}
        duration = (time.perf_counter() - started) * 1000.0
        call_id = store.log_call(run_id, tool, arguments, "ok", result, None, duration, device_id=device_id)
        if after_success is not None:
            try:
                after_success(call_id, result)
            except Exception as exc:
                duration = (time.perf_counter() - started) * 1000.0
                store.mark_call_error(call_id, str(exc), duration)
                return {"status": "error", "call_id": call_id, "device_id": device_id, "reason": str(exc)}
            duration = (time.perf_counter() - started) * 1000.0
            store.update_call_duration(call_id, duration)
        return {"status": "ok", "call_id": call_id, "device_id": device_id, **result}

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
    def scope_read_state() -> dict[str, Any]:
        """Read the live scope controls and acquisition state from the instrument."""
        return record("scope_read_state", {}, lambda: {"state": scope.read_state()})

    @mcp.tool()
    def scope_measure(channel: int, quantity: str) -> dict[str, Any]:
        """Query a supported voltage, time, frequency, or duty measurement on a channel."""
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
    def scope_clear_measurements() -> dict[str, Any]:
        """Clear displayed oscilloscope measurements."""
        return record("scope_clear_measurements", {}, scope.clear_measurements)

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
        bw_limit: bool | None = None,
        invert: bool | None = None,
    ) -> dict[str, Any]:
        """Set a channel; coupling must be DC or AC; scale uses configured V/div limits."""
        def operation() -> dict[str, Any]:
            validator.validate_channel_config(channel, scale_v, coupling, enabled, offset_v, probe, bw_limit, invert)
            return scope.set_channel(channel, scale_v, coupling, enabled, offset_v, probe, bw_limit, invert)

        return record(
            "scope_set_channel",
            {"channel": channel, "scale_v": scale_v, "coupling": coupling, "enabled": enabled,
             "offset_v": offset_v, "probe": probe, "bw_limit": bw_limit, "invert": invert},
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

    @mcp.tool()
    def bench_devices() -> dict[str, Any]:
        """List enabled and configured bench instruments with backend and connection state."""
        def run() -> dict[str, Any]:
            devices = []
            for config in inventory["devices"]:
                device_id = str(config["device_id"])
                with device_locks[device_id]:
                    driver = device_drivers.get(device_id)
                    devices.append({
                        "device_id": device_id,
                        "type": config["type"],
                        "model": config["model"],
                        "visa_resource": config["visa_resource"],
                        "enabled": config["enabled"],
                        "backend": backend,
                        "connected": bool(config.get("connected", False) or driver is not None),
                        "identity": driver.identity() if driver is not None else None,
                        "state": dict(device_states[device_id]),
                    })
            return {"devices": devices}
        return record("bench_devices", {"device_id": "system"}, run, device_id="system")

    @mcp.tool()
    def psu_configure(
        device_id: Annotated[str, Field(min_length=1)],
        voltage_v: Annotated[float, Field(ge=0, le=100)],
        current_limit_a: Annotated[float, Field(ge=0, le=10)],
    ) -> dict[str, Any]:
        """Set a PSU voltage and current limit; inventory safety limits are enforced first."""
        def run() -> dict[str, Any]:
            limits = device_limits(device_id, "psu")
            if not math.isfinite(voltage_v) or not limits.get("min_voltage_v", 0) <= voltage_v <= limits["max_voltage_v"]:
                raise SafetyRefusalError(f"Requested voltage_v={voltage_v}; device safety range is {limits['min_voltage_v']} to {limits['max_voltage_v']} V")
            if not math.isfinite(current_limit_a) or not limits.get("min_current_limit_a", 0) <= current_limit_a <= limits["max_current_limit_a"]:
                raise SafetyRefusalError(f"Requested current_limit_a={current_limit_a}; device safety range is {limits['min_current_limit_a']} to {limits['max_current_limit_a']} A")
            return get_device_driver(device_id, "psu").configure(voltage_v, current_limit_a)
        args = {"device_id": device_id, "voltage_v": voltage_v, "current_limit_a": current_limit_a}
        return record("psu_configure", args, run, device_id=device_id)

    @mcp.tool()
    def psu_output(device_id: Annotated[str, Field(min_length=1)], enabled: bool) -> dict[str, Any]:
        """Enable or disable the output of a configured PSU."""
        return record("psu_output", {"device_id": device_id, "enabled": enabled},
                      lambda: get_device_driver(device_id, "psu").set_output(enabled), device_id=device_id)

    @mcp.tool()
    def psu_measure(device_id: Annotated[str, Field(min_length=1)]) -> dict[str, Any]:
        """Read output voltage and current from a configured PSU."""
        return record("psu_measure", {"device_id": device_id},
                      lambda: get_device_driver(device_id, "psu").measure(), device_id=device_id)

    @mcp.tool()
    def dmm_configure(device_id: Annotated[str, Field(min_length=1)], function: Literal["DCV", "ACV", "DCI", "RES"]) -> dict[str, Any]:
        """Configure a DMM for DCV, ACV, DCI, or resistance measurement."""
        def run() -> dict[str, Any]:
            limits = device_limits(device_id, "dmm")
            if function not in limits["allowed_functions"]:
                raise SafetyRefusalError(f"DMM function {function} is not allowed by this device's safety profile")
            return get_device_driver(device_id, "dmm").configure(function)
        return record("dmm_configure", {"device_id": device_id, "function": function}, run, device_id=device_id)

    @mcp.tool()
    def dmm_read(device_id: Annotated[str, Field(min_length=1)]) -> dict[str, Any]:
        """Read a measurement from the DMM's currently configured function."""
        def run() -> dict[str, Any]:
            result = get_device_driver(device_id, "dmm").read()
            value = result.get("value")
            limits = device_limits(device_id, "dmm")
            maximum = limits.get({"DCV": "max_voltage_v", "ACV": "max_voltage_v", "DCI": "max_current_a", "RES": "max_resistance_ohm"}.get(result.get("function"), ""))
            if value is not None and maximum is not None and abs(float(value)) > maximum:
                raise SafetyRefusalError(f"DMM result {value} exceeds configured safety range")
            return result
        return record("dmm_read", {"device_id": device_id}, run, device_id=device_id)

    # Keep these references available for direct in-process calls and end-to-end tests.
    service = BenchService(
        backend, scope, validator, store, run_id, mcp,
        bench_status, scope_read_state, scope_measure, scope_clear_measurements, scope_screenshot, scope_waveform, log_note,
        scope_autoscale, scope_set_timebase, scope_set_channel, scope_set_trigger, scope_wgen,
        scope_acquire, scope_default_setup, scope_clear_display, scope_set_horizontal_position,
        scope_set_acquisition_type, scope_set_trigger_sweep, scope_force_trigger, scope_math,
        scope_fft, scope_cursors, scope_setup_slot,
        bench_devices, psu_configure, psu_output, psu_measure, dmm_configure, dmm_read,
        device_drivers,
    )
    return service


def create_api_proxy_server(api_url: str | None = None) -> Any:
    """Create the OpenCode MCP surface; every operation is forwarded to FastAPI."""
    base_url = (api_url or os.environ.get("BENCHBRIDGE_API_URL", "http://127.0.0.1:8000")).rstrip("/")
    mcp = FastMCP("benchbridge")

    def forward(tool: str, method: str, path: str, arguments: dict[str, Any], query: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{base_url}{path}"
        if query:
            url = f"{url}?{urlencode(query)}"
        payload = json.dumps(arguments).encode("utf-8") if method != "GET" else None
        request = Request(url, data=payload, method=method, headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-BenchBridge-Source": "opencode",
        })
        try:
            with urlopen(request, timeout=180) as response:
                result = json.loads(response.read().decode("utf-8"))
            return result if isinstance(result, dict) else {"status": "error", "reason": f"{tool} returned a non-object response"}
        except HTTPError as exc:
            try:
                body = json.loads(exc.read().decode("utf-8"))
                detail = body.get("detail") or body.get("error", {}).get("message") or str(body)
            except Exception:
                detail = str(exc)
            return {"status": "refused" if exc.code in {400, 422} else "error", "reason": str(detail), "http_status": exc.code}
        except (URLError, TimeoutError, ConnectionError, OSError) as exc:
            return {
                "status": "error",
                "reason": f"BenchBridge API is unavailable at {base_url}. Start BenchBridge first (for example, ./web/start.sh sim), then retry. Details: {exc}",
                "retryable": True,
            }
        except (ValueError, json.JSONDecodeError) as exc:
            return {"status": "error", "reason": f"BenchBridge API returned invalid JSON for {tool}: {exc}"}

    @mcp.tool()
    def bench_status() -> dict[str, Any]:
        """Read BenchBridge connection status, current shadow state, and safety limits."""
        return forward("bench_status", "GET", "/api/v1/scope/bench-status", {})

    @mcp.tool()
    def scope_read_state() -> dict[str, Any]:
        """Refresh the shared scope shadow state from the live instrument."""
        return forward("scope_read_state", "GET", "/api/v1/scope/state", {}, {"refresh": True})

    @mcp.tool()
    def bench_devices() -> dict[str, Any]:
        """Discover configured instruments, active backend, and live connection state."""
        return forward("bench_devices", "GET", "/api/v1/devices", {})

    @mcp.tool()
    def psu_configure(device_id: Annotated[str, Field(min_length=1)], voltage_v: float, current_limit_a: float) -> dict[str, Any]:
        """Set an inventory-configured PSU voltage and current limit."""
        encoded_id = quote(device_id, safe="")
        return forward("psu_configure", "POST", f"/api/v1/psu/{encoded_id}/configure", {
            "voltage_v": voltage_v, "current_limit_a": current_limit_a,
        })

    @mcp.tool()
    def psu_output(device_id: Annotated[str, Field(min_length=1)], enabled: bool) -> dict[str, Any]:
        """Turn a configured PSU output on or off."""
        encoded_id = quote(device_id, safe="")
        return forward("psu_output", "POST", f"/api/v1/psu/{encoded_id}/output", {"enabled": enabled})

    @mcp.tool()
    def psu_measure(device_id: Annotated[str, Field(min_length=1)]) -> dict[str, Any]:
        """Read measured voltage and current from a configured PSU."""
        encoded_id = quote(device_id, safe="")
        return forward("psu_measure", "GET", f"/api/v1/psu/{encoded_id}/measure", {})

    @mcp.tool()
    def dmm_configure(device_id: Annotated[str, Field(min_length=1)], function: Literal["DCV", "ACV", "DCI", "RES"]) -> dict[str, Any]:
        """Configure a DMM for DCV, ACV, DCI, or resistance measurement."""
        encoded_id = quote(device_id, safe="")
        return forward("dmm_configure", "POST", f"/api/v1/dmm/{encoded_id}/configure", {"function": function})

    @mcp.tool()
    def dmm_read(device_id: Annotated[str, Field(min_length=1)]) -> dict[str, Any]:
        """Read the currently configured DMM measurement."""
        encoded_id = quote(device_id, safe="")
        return forward("dmm_read", "GET", f"/api/v1/dmm/{encoded_id}/read", {})

    @mcp.tool()
    def scope_measure(channel: Channel, quantity: MeasurementQuantity) -> dict[str, Any]:
        """Measure one channel using a supported quantity; invalid Keysight sentinel values are null."""
        return forward("scope_measure", "GET", "/api/v1/scope/measure", {}, {"channel": channel, "quantity": quantity})

    @mcp.tool()
    def scope_clear_measurements() -> dict[str, Any]:
        """Clear all displayed scope measurements."""
        return forward("scope_clear_measurements", "POST", "/api/v1/scope/measure/clear", {})

    @mcp.tool()
    def scope_screenshot() -> dict[str, Any]:
        """Capture and archive the current DSOX1204G display through the shared broker."""
        return forward("scope_screenshot", "POST", "/api/v1/scope/screenshot", {})

    @mcp.tool()
    def scope_waveform(channel: Channel, points: Annotated[int, Field(ge=10, le=1000)] = 1000) -> dict[str, Any]:
        """Fetch a bounded waveform from one channel through the shared broker."""
        return forward("scope_waveform", "GET", "/api/v1/scope/waveform", {}, {"channel": channel, "points": points})

    @mcp.tool()
    def log_note(text: Annotated[str, Field(min_length=1, max_length=2000)]) -> dict[str, Any]:
        """Add a short operator note to the shared SQLite audit log."""
        return forward("log_note", "POST", "/api/v1/scope/note", {"text": text})

    @mcp.tool()
    def scope_autoscale() -> dict[str, Any]:
        """Run the scope's Auto Scale action."""
        return forward("scope_autoscale", "POST", "/api/v1/scope/acquire", {"mode": "AUTOSCALE"})

    @mcp.tool()
    def scope_set_timebase(scale_s: Timebase) -> dict[str, Any]:
        """Set horizontal time-per-division scale in seconds."""
        return forward("scope_set_timebase", "POST", "/api/v1/scope/timebase", {"scale_s": scale_s})

    @mcp.tool()
    def scope_set_channel(
        channel: Channel, scale_v: ChannelScale = None, coupling: Literal["DC", "AC"] | None = None,
        enabled: bool | None = None, offset_v: ChannelOffset = None,
        probe: Probe = None,
        bw_limit: bool | None = None, invert: bool | None = None,
    ) -> dict[str, Any]:
        """Set channel enable, V/div scale, offset, coupling, or probe attenuation."""
        return forward("scope_set_channel", "POST", "/api/v1/scope/channel", {
            "channel": channel, "scale_v": scale_v, "coupling": coupling,
            "enabled": enabled, "offset_v": offset_v, "probe": probe,
            "bw_limit": bw_limit, "invert": invert,
        })

    @mcp.tool()
    def scope_set_trigger(channel: Channel, level_v: TriggerLevel, slope: Literal["POS", "NEG", "EITH"] = "POS", sweep: Literal["AUTO", "NORM"] | None = None) -> dict[str, Any]:
        """Configure edge trigger source, level, slope, and optional sweep mode."""
        return forward("scope_set_trigger", "POST", "/api/v1/scope/trigger", {
            "source": channel, "level_v": level_v, "slope": slope, "sweep": sweep,
        })

    @mcp.tool()
    def scope_wgen(
        enabled: bool,
        function: Literal["SIN", "SQU", "RAMP", "DC"] = "SIN",
        freq_hz: Annotated[float, Field(ge=0.1, le=20_000_000)] = 1000.0,
        vpp: Annotated[float, Field(ge=0.02, le=5.0)] = 1.0,
        offset_v: Annotated[float, Field(ge=-2.5, le=2.5)] = 0.0,
    ) -> dict[str, Any]:
        """Configure built-in Gen Out state, waveform, frequency, amplitude, and offset."""
        return forward("scope_wgen", "POST", "/api/v1/scope/wgen", {
            "enabled": enabled, "function": function, "freq_hz": freq_hz, "vpp": vpp, "offset_v": offset_v,
        })

    @mcp.tool()
    def scope_acquire(mode: Literal["RUN", "STOP", "SINGLE"]) -> dict[str, Any]:
        """Start, stop, or single-shot the oscilloscope acquisition."""
        return forward("scope_acquire", "POST", "/api/v1/scope/acquire", {"mode": mode})

    @mcp.tool()
    def scope_default_setup() -> dict[str, Any]:
        """Restore Keysight Default Setup through the shared broker."""
        return forward("scope_default_setup", "POST", "/api/v1/scope/default", {})

    @mcp.tool()
    def scope_clear_display() -> dict[str, Any]:
        """Clear oscilloscope display persistence."""
        return forward("scope_clear_display", "POST", "/api/v1/scope/display/clear", {})

    @mcp.tool()
    def scope_set_horizontal_position(position_s: HorizontalPosition) -> dict[str, Any]:
        """Set horizontal trigger delay or position in seconds."""
        return forward("scope_set_horizontal_position", "POST", "/api/v1/scope/horizontal", {"position_s": position_s})

    @mcp.tool()
    def scope_set_acquisition_type(mode: Literal["NORM", "PEAK", "AVER", "HRES"]) -> dict[str, Any]:
        """Set acquisition processing mode to NORM, PEAK, AVER, or HRES."""
        return forward("scope_set_acquisition_type", "POST", "/api/v1/scope/acquire", {"mode": mode})

    @mcp.tool()
    def scope_set_trigger_sweep(mode: Literal["AUTO", "NORM"]) -> dict[str, Any]:
        """Set trigger sweep mode to AUTO or NORM."""
        return forward("scope_set_trigger_sweep", "POST", "/api/v1/scope/trigger/sweep", {"mode": mode})

    @mcp.tool()
    def scope_force_trigger() -> dict[str, Any]:
        """Force an immediate trigger event."""
        return forward("scope_force_trigger", "POST", "/api/v1/scope/trigger/force", {})

    @mcp.tool()
    def scope_math(operation: Literal["ADD", "SUBT", "MULT"], enabled: bool = True, source1: Channel = 1, source2: Channel = 2) -> dict[str, Any]:
        """Enable or configure channel math as ADD, SUBT, or MULT."""
        return forward("scope_math", "POST", "/api/v1/scope/math", {
            "operation": operation, "enabled": enabled, "source1": source1, "source2": source2,
        })

    @mcp.tool()
    def scope_fft(enabled: bool, source: Channel = 1) -> dict[str, Any]:
        """Enable or disable the FFT display for a source channel."""
        return forward("scope_fft", "POST", "/api/v1/scope/fft", {"enabled": enabled, "source": source})

    @mcp.tool()
    def scope_cursors(enabled: bool, x1_s: CursorX = None, x2_s: CursorX = None, y1_v: CursorY = None, y2_v: CursorY = None) -> dict[str, Any]:
        """Toggle manual cursors and optionally set X1, X2, Y1, and Y2 positions."""
        return forward("scope_cursors", "POST", "/api/v1/scope/cursors", {
            "enabled": enabled, "x1_s": x1_s, "x2_s": x2_s, "y1_v": y1_v, "y2_v": y2_v,
        })

    @mcp.tool()
    def scope_setup_slot(action: Literal["save", "recall"], slot: Slot) -> dict[str, Any]:
        """Save or recall a scope setup slot numbered 0 through 9."""
        return forward("scope_setup_slot", "POST", "/api/v1/scope/setup/slot", {"action": action, "slot": slot})

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser(description="Safe BenchBridge MCP scope server")
    parser.add_argument("--backend", choices=("sim", "hardware"), default=None)
    args = parser.parse_args()
    api_url = os.environ.get("BENCHBRIDGE_API_URL")
    if api_url:
        # External MCP clients must share the already-running API's broker/driver.
        create_api_proxy_server(api_url).run(transport="stdio")
        return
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
