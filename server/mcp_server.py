"""Safe MCP tools for the simulated or hardware oscilloscope."""

from __future__ import annotations

import argparse
import atexit
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import math
import os
from pathlib import Path
import signal
import time
from threading import Event, RLock, Thread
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
from drivers.base import close_visa_session
from drivers.matrix import IDENTITY as MATRIX_IDENTITY, READ_COMMANDS as MATRIX_READ_COMMANDS
from drivers.matrix import MatrixDriver, matrix_device_config, validate as validate_matrix
from sim.bench_model import BENCH, SimBench
from sim.matrix_sim import COLD_SWITCH_S, HEARTBEAT_TIMEOUT_S, SimMatrixRouter
from drivers.broker import normalize_device_id
from drivers.factory import create_device_driver, get_scope, load_inventory
from safety import SafetyRefusalError, SafetyValidator, normalize_fgen_load, parse_dmm_range
from safety.breach_monitor import maybe_monitor
from safety.watchdog import sim_heartbeat_fresh

EXPECTED_TOOLS = {
    "matrix_command",
    "bench_status", "scope_read_state", "scope_measure", "scope_clear_measurements", "scope_screenshot", "scope_waveform", "log_note",
    "scope_autoscale", "scope_set_timebase", "scope_set_channel", "scope_set_trigger", "scope_wgen",
    "scope_acquire", "scope_default_setup", "scope_clear_display", "scope_set_horizontal_position",
    "scope_set_acquisition_type", "scope_set_trigger_sweep", "scope_force_trigger", "scope_math",
    "scope_fft", "scope_cursors", "scope_setup_slot", "bench_devices",
    "psu_configure", "psu_output", "psu_measure", "psu_state", "psu_protection", "psu_clear_error",
    "fgen_configure", "fgen_output", "fgen_state", "dmm_configure", "dmm_read", "dmm_state",
    "all_off", "dmm_run", "run_iv_sweep", "run_freq_sweep",
}


class UnavailableScopeDriver:
    """Keep the MCP service available when the primary scope cannot be opened."""

    def __init__(self, resource: str, error: Exception) -> None:
        self.resource = resource
        self.error = f"Could not connect to scope at {resource!r}: {error}"

    def safe_shutdown(self) -> None:
        return None

    def close(self) -> None:
        return None

    def __getattr__(self, name: str) -> Any:
        if name == "rm":
            return None
        raise ConnectionError(self.error)

Channel = Annotated[int, Field(ge=1, le=4)]
Slot = Annotated[int, Field(ge=0, le=9)]
MeasurementQuantity = Literal["vpp", "vrms", "frequency", "period", "mean", "max", "min", "duty_cycle", "rise_time", "phase"]
ChannelScale = Annotated[float | None, Field(ge=0.001, le=10.0)]
ChannelOffset = Annotated[float | None, Field(ge=-40.0, le=40.0)]
CursorX = Annotated[float | None, Field(ge=-50.0, le=20_000_000.0)]
CursorY = Annotated[float | None, Field(ge=-40.0, le=40.0)]
Timebase = Annotated[float, Field(
    ge=5e-9, le=50.0,
    description="Seconds per division. Convert units before calling; for example 500 us/div is 0.0005 seconds/div.",
)]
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
    psu_state: Callable[[str], dict[str, Any]]
    psu_protection: Callable[..., dict[str, Any]]
    psu_clear_error: Callable[[str], dict[str, Any]]
    fgen_configure: Callable[..., dict[str, Any]]
    fgen_output: Callable[[str, bool], dict[str, Any]]
    fgen_state: Callable[[str], dict[str, Any]]
    dmm_configure: Callable[[str, str], dict[str, Any]]
    dmm_read: Callable[[str], dict[str, Any]]
    dmm_state: Callable[[str], dict[str, Any]]
    all_off: Callable[[], dict[str, Any]]
    dmm_run: Callable[..., dict[str, Any]]
    run_iv_sweep: Callable[..., dict[str, Any]]
    run_freq_sweep: Callable[..., dict[str, Any]]
    matrix_command: Callable[[str], dict[str, Any]]
    device_drivers: dict[str, Any]
    stop_watchdog: Callable[[], None]
    scope_shutdown_hook: Callable[[], None]
    _closed: bool = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.stop_watchdog()
        finally:
            try:
                for driver in self.device_drivers.values():
                    try:
                        driver.close()
                    except Exception:
                        logging.getLogger(__name__).debug("Instrument shutdown failed", exc_info=True)
                # The driver sessions must close before their shared manager.
                managers = {id(manager): manager for driver in self.device_drivers.values()
                            if (manager := getattr(driver, "rm", None)) is not None}
                for manager in managers.values():
                    close_visa_session(manager)
            finally:
                atexit.unregister(self.scope_shutdown_hook)
                self.store.close()


def create_server(
    backend: str = "sim",
    db_path: str = "data/bench.db",
) -> BenchService:
    """Initialize dependencies, create a run, and register the MCP tool set."""
    if backend not in {"sim", "hardware"}:
        raise ValueError("backend must be 'sim' or 'hardware'")

    inventory = load_inventory()
    matrix_config = matrix_device_config()
    matrix_port = matrix_config["visa_resource"]
    primary_device_id = inventory["primary_device_id"]
    primary = next(device for device in inventory["devices"] if device["device_id"] == primary_device_id)
    scope_resource = os.environ.get("VISA_RESOURCE", primary["visa_resource"])
    matrix = SimMatrixRouter() if backend == "sim" else None
    relay_driver = maybe_monitor("matrix", matrix.driver) if matrix else None
    sim_driver_args = {"bench": SimBench(matrix=matrix, direct_bench=BENCH)} if matrix else {}
    try:
        scope = get_scope(backend, resource=scope_resource, **sim_driver_args)
        primary["connected"] = True
        primary["error"] = None
    except Exception as exc:
        if backend != "hardware":
            raise
        scope = UnavailableScopeDriver(scope_resource, exc)
        primary["connected"] = False
        primary["error"] = scope.error
    validator = SafetyValidator()
    source_policy = validator.get_source_policy()
    store = DataStore(db_path)
    run_id = store.start_run(task="mcp_session", backend=backend, model_name="mcp_client")
    mcp = FastMCP("benchbridge")
    device_drivers: dict[str, Any] = {primary_device_id: scope}
    device_locks = {str(device["device_id"]): RLock() for device in inventory["devices"]}
    device_locks["system"] = RLock()
    device_locks["matrix"] = RLock()
    device_by_id = {str(device["device_id"]): device for device in inventory["devices"]}
    device_states = {
        str(device["device_id"]): ({"voltage_v": 0.0, "current_limit_a": 0.0, "output_enabled": False,
                                     "ovp_enabled": True, "ovp_level_v": 5.5, "ocp_enabled": True,
                                     "measured_voltage_v": 0.0, "measured_current_a": 0.0}
                                    if device["type"] == "psu" else
                                    {"function": "DCV", "value": None, "unit": "V", "range": "AUTO",
                                     "nplc": 1.0, "auto_zero": True, "null_enabled": False,
                                     "null_offset": 0.0, "trigger_mode": "AUTO"}
                                    if device["type"] == "dmm" else
                                    {"function": "SIN", "channel": 1, "freq_hz": 1000.0, "vpp": 1.0,
                                     "offset_v": 0.0, "phase_deg": 0.0, "duty_cycle": 50.0,
                                     "load": "INF", "output_enabled": False,
                                     "channels": {1: {"channel_output_enabled": False}, 2: {"channel_output_enabled": False}}}
                                    if device["type"] == "fgen" else {})
        for device in inventory["devices"]
    }
    shadow_state = _initial_scope_state()
    source_interlock = RLock()
    heartbeat_name = os.getenv("BENCH_SIM_HEARTBEAT") if matrix else None
    heartbeat_path = Path(heartbeat_name) if heartbeat_name else None
    stop_watchdog = Event()
    watchdog_thread: Thread | None = None
    try:
        scope.safe_shutdown()
    except Exception:
        pass
    shadow_state["wgen"]["enabled"] = False
    scope_shutdown_hook = atexit.register(scope.safe_shutdown)

    def get_device_driver(device_id: str, expected_type: str) -> Any:
        device = device_by_id.get(device_id)
        if device is None or device["type"] != expected_type:
            raise ValueError(f"Unknown {expected_type} device_id: {device_id}")
        if not device.get("enabled", False):
            raise SafetyRefusalError(f"Instrument {device_id} is disabled in docs/inventory.yaml")
        if device_id not in device_drivers:
            device_drivers[device_id] = create_device_driver(device, backend, **sim_driver_args)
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

    def active_source_ids() -> list[str]:
        active = [device_id for device_id, state in device_states.items()
                  if device_id in {"psu", "fgen"} and bool(state.get("output_enabled"))]
        if bool(shadow_state["wgen"].get("enabled")):
            active.append(primary_device_id)
        return active

    def require_no_active_source(device_id: str, channel: int = 1) -> None:
        if heartbeat_path and not sim_heartbeat_fresh(heartbeat_path):
            raise SafetyRefusalError("Source output enable refused: simulator watchdog heartbeat is missing or stale")
        if matrix and matrix.engaged and (matrix.source != device_id or channel != 1):
            raise SafetyRefusalError(
                f"Source output enable refused: select a slot and route {device_id} through the matrix first "
                "(PSU or FGEN CH1 only)"
            )
        dmm_config = device_by_id.get("dmm")
        if dmm_config and dmm_config.get("enabled", False):
            try:
                live_dmm = get_device_driver("dmm", "dmm").read_state()
                device_states["dmm"].update(live_dmm)
            except Exception as exc:
                raise SafetyRefusalError(
                    f"Cannot verify DMM mode; source output enable refused: {exc}"
                ) from exc
        if device_states.get("dmm", {}).get("function") == "RES":
            raise SafetyRefusalError("Cannot enable a source while the DMM is configured for resistance; switch the DMM to DCV first")
        if source_policy["allow_simultaneous_sources"]:
            return
        try:
            live_scope = scope.read_state()
            shadow_state["wgen"].update(live_scope.get("wgen", {}))
            for source_id in ("psu", "fgen"):
                if source_id == device_id:
                    continue
                config = device_by_id.get(source_id)
                if config and config.get("enabled", False):
                    driver = get_device_driver(source_id, config["type"])
                    device_states[source_id].update(driver.read_state())
        except Exception as exc:
            raise SafetyRefusalError(f"Cannot verify all source outputs are OFF; output enable refused: {exc}") from exc
        active = [source_id for source_id in active_source_ids() if source_id != device_id]
        if active:
            raise SafetyRefusalError(
                f"Cannot enable {device_id} while source output(s) {active} are active; "
                "disable all other source outputs first"
            )

    def _ocp(requested: bool | None) -> bool:
        """OCP as asked, or the bench default from limits.yaml when not given."""
        if requested is not None:
            return bool(requested)
        return bool(device_limits("psu", "psu").get("ocp_enabled_default", True))

    def _protect_psu_at_startup(driver: Any, state: dict[str, Any]) -> None:
        """Bring PSU settings left above the bench limits back into range.

        The output is already forced off. A front-panel current limit, voltage
        or OVP above limits.yaml (or protection switched off) is lowered to the
        limit, so the instrument's own protection matches the server's.
        """
        limits = device_limits("psu", "psu")
        max_v, max_i, max_ovp = limits["max_voltage_v"], limits["max_current_limit_a"], limits["max_ovp_v"]
        voltage = float(state.get("voltage_v") or 0.0)
        current = float(state.get("current_limit_a") or 0.0)
        ovp = float(state.get("ovp_level_v") or max_ovp)
        ocp_default = bool(limits.get("ocp_enabled_default", True))
        if (voltage <= max_v and current <= max_i and ovp <= max_ovp
                and state.get("ovp_enabled") is not False and bool(state.get("ocp_enabled")) == ocp_default):
            return
        if not hasattr(driver, "configure"):
            return
        state.update(driver.configure(min(voltage, max_v), min(current, max_i), True, min(ovp, max_ovp), ocp_default))
        state["startup_protection_applied"] = True

    def require_sources_off_for_resistance() -> None:
        # Opening an uninitialized source constructs its driver in an OFF state.
        for source_id in ("psu", "fgen"):
            config = device_by_id.get(source_id)
            if config and config.get("enabled", False):
                driver = get_device_driver(source_id, config["type"])
                try:
                    device_states[source_id].update(driver.read_state())
                except AttributeError:
                    pass
        try:
            live_scope = scope.read_state()
            shadow_state["wgen"].update(live_scope.get("wgen", {}))
        except Exception as exc:
            raise RuntimeError(f"Could not verify scope generator output before DMM resistance mode: {exc}") from exc
        active = active_source_ids()
        if active:
            raise SafetyRefusalError(
                f"Resistance measurement refused while source output(s) {active} are active; disable them first"
            )

    # Connect auxiliaries at startup; source drivers actively force OUTP OFF.
    # A disconnected auxiliary is recorded locally; the broker remains usable,
    # but interlocked source enables fail closed until every output can be verified.
    for source_id in ("psu", "fgen", "dmm"):
        config = device_by_id.get(source_id)
        if config and config.get("enabled", False):
            try:
                source_driver = get_device_driver(source_id, config["type"])
                if hasattr(source_driver, "read_state"):
                    device_states[source_id].update(source_driver.read_state())
                    if source_id == "fgen":
                        second_channel = source_driver.read_state(2)
                        device_states[source_id]["channels"].update(second_channel.get("channels", {}))
                if source_id == "psu":
                    _protect_psu_at_startup(source_driver, device_states[source_id])
                config["connected"] = True
            except Exception as exc:
                config["connected"] = False
                config["error"] = f"Could not initialize {source_id}; output state unverified: {exc}"
                failed_driver = device_drivers.pop(source_id, None)
                if failed_driver is not None:
                    try:
                        failed_driver.close()
                    except Exception:
                        pass

    def record(
        tool: str,
        arguments: dict[str, Any],
        operation: Callable[[], dict[str, Any]],
        after_success: Callable[[int, dict[str, Any]], None] | None = None,
        device_id: str = primary_device_id,
        source: str | None = None,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        source = source or ("llm" if os.getenv("BENCH_MCP_SOURCE") == "llm" else "mcp")
        shared = matrix or tool in {
            "matrix_command", "bench_status", "bench_devices", "all_off",
            "scope_wgen", "scope_setup_slot", "scope_default_setup",
            "psu_configure", "psu_output", "fgen_configure", "fgen_output",
            "dmm_configure", "dmm_read", "run_iv_sweep", "run_freq_sweep",
        }
        try:
            # PyVISA query/write pairs and simulator state changes must not interleave.
            # Cross-device operations acquire the source lock before device locks.
            with (source_interlock if shared else nullcontext()), device_locks.setdefault(device_id, RLock()):
                if matrix and tool != "watchdog_trip":
                    check_sim_timeout()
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
                elif tool in {"psu_state", "psu_protection", "psu_clear_error"}:
                    device_states[device_id].update(result)
                elif tool == "dmm_configure":
                    device_states[device_id].update(result)
                elif tool in {"dmm_read", "dmm_state"}:
                    device_states[device_id].update(result)
                elif tool in {"fgen_configure", "fgen_output", "fgen_state"}:
                    device_states[device_id].update(result)
                if device_id in device_by_id:
                    device_by_id[device_id]["connected"] = bool(
                        result.get("connected", True) if tool == "bench_status" else True
                    )
                if device_id in device_states:
                    device_states[device_id]["connected"] = bool(
                        result.get("connected", True) if tool == "bench_status" else True
                    )
        except SafetyRefusalError as exc:
            duration = (time.perf_counter() - started) * 1000.0
            call_id = store.log_call(run_id, tool, arguments, "refused", None, str(exc), duration, source=source, device_id=device_id)
            return {"status": "refused", "call_id": call_id, "device_id": device_id, "reason": str(exc)}
        except Exception as exc:
            if tool in {"psu_output", "fgen_output"} and arguments.get("enabled"):
                with source_interlock:
                    driver = device_drivers.get(device_id)
                    if driver is not None:
                        try:
                            if tool == "fgen_output":
                                safe_state = driver.set_output(False, int(arguments.get("channel", 1)))
                            else:
                                safe_state = driver.set_output(False)
                            device_states.get(device_id, {}).update(safe_state)
                        except Exception:
                            pass
                    device_states.get(device_id, {}).update({"output_enabled": False})
            elif tool == "scope_wgen" and arguments.get("enabled"):
                try:
                    scope.safe_shutdown()
                except Exception:
                    pass
                shadow_state["wgen"]["enabled"] = False
            duration = (time.perf_counter() - started) * 1000.0
            call_id = store.log_call(run_id, tool, arguments, "error", None, str(exc), duration, source=source, device_id=device_id)
            return {"status": "error", "call_id": call_id, "device_id": device_id, "reason": str(exc)}
        duration = (time.perf_counter() - started) * 1000.0
        call_id = store.log_call(run_id, tool, arguments, "ok", result, None, duration, source=source, device_id=device_id)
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
        def status() -> dict[str, Any]:
            try:
                identity = scope.identity()
                connected, error = True, None
            except Exception as exc:
                identity, connected, error = None, False, str(exc)
            device_by_id[primary_device_id]["connected"] = connected
            device_by_id[primary_device_id]["error"] = error
            return {"backend": backend, "run_id": run_id, "identity": identity,
                    "connected": connected, "error": error,
                    "limits": validator.get_limits(), "state": shadow_state,
                    "devices": [matrix_snapshot()]}
        return record("bench_status", {}, status)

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
    def scope_set_timebase(scale_s: Annotated[float, Field(
        description="Seconds per division; 500 us/div must be passed as 0.0005."
    )]) -> dict[str, Any]:
        """Set horizontal time-per-division in seconds (not user-facing units)."""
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
            effective_probe = float(probe if probe is not None
                                    else shadow_state.get("channels", {}).get(channel, {}).get("probe", 10.0) or 10.0)
            if scale_v is not None:
                # DSOX1000 vertical range is 500 uV/div to 10 V/div at the BNC,
                # scaled by the probe attenuation.
                minimum, maximum = 0.0005 * effective_probe, 10.0 * effective_probe
                if not minimum - 1e-12 <= float(scale_v) <= maximum + 1e-12:
                    raise SafetyRefusalError(
                        f"CH{channel} {scale_v:g} V/div is outside the scope's range for a {effective_probe:g}x probe "
                        f"({minimum:g} to {maximum:g} V/div)."
                    )
            try:
                return scope.set_channel(channel, scale_v, coupling, enabled, offset_v, probe, bw_limit, invert)
            except RuntimeError as exc:
                if '-222' in str(exc):
                    raise SafetyRefusalError(f"The scope rejected the CH{channel} setting as out of range: {exc}") from exc
                raise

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
            with source_interlock:
                if enabled:
                    require_no_active_source(primary_device_id)
                result = scope.configure_wgen(enabled, function, freq_hz, vpp, offset_v)
                shadow_state["wgen"].update(result)
                return result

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
            if matrix and action.lower() == "recall":
                saved = scope.setup_slots.get(slot, {})
                if saved.get("wgen", {}).get("enabled"):
                    raise SafetyRefusalError("Setup recall would enable Gen Out; save the setup with Gen Out disabled")
            return scope.setup_slot(action, slot)
        return record("scope_setup_slot", {"action": action, "slot": slot}, run)

    def open_matrix() -> MatrixDriver:
        if "matrix" not in device_drivers:
            device_drivers["matrix"] = MatrixDriver(matrix_port)
        return device_drivers["matrix"]

    def matrix_snapshot() -> dict[str, Any]:
        # Discovery uses an ID handshake on first connection only. Polling
        # inventory must not keep a routed hardware relay alive.
        with device_locks["matrix"]:
            error = None
            try:
                if not matrix:
                    if not Path(matrix_port).exists():
                        stale = device_drivers.pop("matrix", None)
                        if stale is not None:
                            stale.port.close()
                        raise FileNotFoundError(f"Matrix serial device {matrix_port} is absent")
                    open_matrix()
            except OSError as exc:
                error = f"Could not connect to matrix on {matrix_port}: {exc}"
            except ValueError as exc:
                error = f"Matrix identity check failed on {matrix_port}: {exc}"
            return {**matrix_config, "backend": backend, "connected": error is None,
                    "identity": MATRIX_IDENTITY if error is None else None, "error": error,
                    "state": matrix.snapshot(bool(active_source_ids())) if matrix else {}}

    @mcp.tool()
    def bench_devices() -> dict[str, Any]:
        """List bench instruments and canonical IDs: scope, psu, fgen, dmm, and matrix."""
        def run() -> dict[str, Any]:
            devices = []
            for config in inventory["devices"]:
                device_id = str(config["device_id"])
                with device_locks[device_id]:
                    driver = device_drivers.get(device_id)
                    try:
                        identity = driver.identity() if driver is not None else None
                        connected = bool(config.get("connected", False) or driver is not None)
                        error = config.get("error")
                    except Exception as exc:
                        identity, connected, error = None, False, str(exc)
                        config["connected"], config["error"] = connected, error
                    devices.append({
                        "device_id": device_id,
                        "type": config["type"],
                        "model": config["model"],
                        "visa_resource": config["visa_resource"],
                        "enabled": config["enabled"],
                        "backend": backend,
                        "connected": connected,
                        "error": error,
                        "identity": identity,
                        "state": dict(device_states[device_id]),
                    })
            return {"devices": [*devices, matrix_snapshot()]}
        return record("bench_devices", {"device_id": "system"}, run, device_id="system")

    def switch_sources_off() -> tuple[dict[str, Any], list[str]]:
        result: dict[str, Any] = {}
        errors: list[str] = []
        for source_id, channels in (("psu", (None,)), ("fgen", (1, 2))):
            config = device_by_id.get(source_id)
            if not config or not config.get("enabled", False):
                continue
            with device_locks.setdefault(source_id, RLock()):
                for channel in channels:
                    try:
                        driver = get_device_driver(source_id, config["type"])
                        state = driver.set_output(False) if channel is None else driver.set_output(False, channel)
                        device_states[source_id].update(state)
                    except Exception as exc:
                        errors.append(f"{source_id}{'' if channel is None else f' CH{channel}'}: {exc}")
            result[source_id] = dict(device_states[source_id])
        with device_locks.setdefault(primary_device_id, RLock()):
            wgen = shadow_state["wgen"]
            try:
                shadow_state["wgen"].update(scope.configure_wgen(
                    False, wgen.get("function", "SIN"), wgen.get("freq_hz", 1000.0),
                    wgen.get("vpp", 1.0), wgen.get("offset_v", 0.0)))
            except Exception as exc:
                try:
                    scope.safe_shutdown()
                    shadow_state["wgen"]["enabled"] = False
                except Exception:
                    errors.append(f"scope Gen Out: {exc}")
            result["wgen"] = dict(shadow_state["wgen"])
        if matrix and not errors:
            for source_id in ("psu", "fgen"):
                driver = device_drivers.get(source_id)
                if driver is not None:
                    device_states[source_id].update(driver.read_state())
            shadow_state["wgen"].update(scope.read_state()["wgen"])
            active = active_source_ids()
            if active:
                errors.append(f"Source OFF verification failed: {active}")
        return result, errors

    def shutdown_bench() -> dict[str, Any]:
        with source_interlock:
            result, errors = switch_sources_off()
            with device_locks.setdefault("matrix", RLock()):
                if "matrix" in device_drivers and (not matrix or not errors):
                    try:
                        if matrix:
                            time.sleep(COLD_SWITCH_S)
                        result["matrix"] = device_drivers["matrix"].command("ALLOFF")
                        if matrix:
                            result["matrix_state"] = matrix.snapshot(False)
                    except Exception as exc:
                        errors.append(f"matrix: {exc}")
            if errors:
                raise RuntimeError("all_off could not verify every output OFF: " + "; ".join(errors))
        return {"all_off": True, **result}

    def check_sim_timeout() -> None:
        if not matrix:
            return
        stale = (not sim_heartbeat_fresh(heartbeat_path) if heartbeat_path else
                 matrix.engaged and time.monotonic() - matrix.driver.last >= HEARTBEAT_TIMEOUT_S)
        if not stale or not (matrix.driver.active or active_source_ids()):
            return
        result = record("watchdog_trip", {"reason": "heartbeat timeout"}, shutdown_bench,
                        device_id="system", source="system")
        logging.getLogger("benchbridge.watchdog").warning(
            "Simulator heartbeat timeout: shutdown %s (call_id=%s)", result["status"], result["call_id"]
        )

    def start_sim_watchdog() -> None:
        nonlocal watchdog_thread
        if watchdog_thread is not None:
            return

        def poll() -> None:
            while not stop_watchdog.wait(0.05):
                with source_interlock:
                    check_sim_timeout()

        watchdog_thread = Thread(target=poll, name="sim-bench-watchdog", daemon=True)
        watchdog_thread.start()

    def finish_sim_watchdog() -> None:
        stop_watchdog.set()
        if watchdog_thread is not None:
            watchdog_thread.join()
        if matrix and (matrix.driver.active or active_source_ids()):
            record("all_off", {"reason": "service shutdown"}, shutdown_bench, device_id="system", source="system")

    def require_cold_hardware_matrix() -> None:
        active = []
        for device_id in (primary_device_id, "psu", "fgen"):
            config = device_by_id.get(device_id)
            if not config or not config["enabled"]:
                continue
            try:
                with device_locks[device_id]:
                    if device_id == primary_device_id:
                        enabled = scope.read_state()["wgen"]["enabled"]
                    else:
                        enabled = get_device_driver(device_id, config["type"]).read_state()["output_enabled"]
            except Exception as exc:
                raise SafetyRefusalError(f"Relay change refused: cannot verify {device_id} output is OFF: {exc}") from exc
            if enabled:
                active.append(device_id)
        if active:
            raise SafetyRefusalError(f"Relay change refused while source output(s) {active} are active; disable them first")
        time.sleep(COLD_SWITCH_S)

    @mcp.tool()
    def matrix_command(command: str) -> dict[str, Any]:
        """Control the relay matrix with ID?, PING, STATE?, ALLOFF, SLOT 0..6 or SET n 0|1."""
        def run() -> dict[str, Any]:
            try:
                validate_matrix(command)
                if matrix:
                    if command in MATRIX_READ_COMMANDS:
                        reply = relay_driver.command(command)
                        live = {key: device_drivers[key].read_state() for key in ("psu", "fgen") if key in device_drivers}
                        live["wgen"] = scope.read_state()["wgen"]
                        output_on = any(live.get(key, {}).get("output_enabled") for key in ("psu", "fgen"))
                        return {"reply": reply, "matrix_state": matrix.snapshot(output_on), **live}
                    matrix.check_mutation(command)
                    if command not in {"ALLOFF", "SLOT 0"} and heartbeat_path and not sim_heartbeat_fresh(heartbeat_path):
                        raise ValueError("Relay change refused: simulator watchdog heartbeat is missing or stale")
                    off, errors = switch_sources_off()
                    if errors:
                        raise SafetyRefusalError("Relay change refused: " + "; ".join(errors))
                    time.sleep(COLD_SWITCH_S)
                    if command.startswith("SLOT ") and int(command[-1]) != matrix.slot:
                        relay_driver.command("ALLOFF")
                    reply = relay_driver.command(command)
                    matrix.engaged = True
                    device_drivers["matrix"] = relay_driver
                    start_sim_watchdog()
                    return {"reply": reply, "matrix_state": matrix.snapshot(False), **off}
                driver = open_matrix()
                if command not in MATRIX_READ_COMMANDS and command != "ALLOFF":
                    require_cold_hardware_matrix()
                return {"reply": driver.command(command)}
            except OSError:
                # Drop a desynchronized serial port so a late ACK cannot satisfy another request.
                if not matrix:
                    failed = device_drivers.pop("matrix", None)
                    if failed is not None:
                        failed.port.close()
                raise
            except ValueError as exc:
                raise SafetyRefusalError(str(exc)) from exc

        return record("matrix_command", {"command": command}, run, device_id="matrix")

    @mcp.tool()
    def all_off() -> dict[str, Any]:
        """Turn off all source outputs and clear the matrix. Always permitted."""
        return record("all_off", {"device_id": "system"}, shutdown_bench, device_id="system")

    def _save_plot(kind: str, draw: Callable[[Any], None]) -> str | None:
        """Save a sweep plot under data/plots; a plotting failure never fails the sweep."""
        try:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt
            plot_dir = Path(os.environ.get("BENCH_PLOT_DIR", "data/plots"))
            plot_dir.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            path = plot_dir / f"run_{run_id}_{kind}_{timestamp}.png"
            figure = plt.figure(figsize=(7, 4.5), dpi=110)
            try:
                draw(figure)
                figure.tight_layout()
                figure.savefig(path)
            finally:
                plt.close(figure)
            return str(path)
        except Exception:
            return None

    def _pause(seconds: float) -> None:
        if matrix and heartbeat_path and not sim_heartbeat_fresh(heartbeat_path):
            raise SafetyRefusalError("Sweep stopped: simulator watchdog heartbeat is missing or stale")
        if backend == "hardware" and seconds > 0:
            time.sleep(seconds)

    @mcp.tool()
    def run_iv_sweep(
        start_v: Annotated[float, Field(ge=0, description="First PSU voltage, volts")] = 0.0,
        stop_v: Annotated[float | None, Field(description="Last PSU voltage, volts; default the PSU limit")] = None,
        step_v: Annotated[float, Field(gt=0, description="Voltage step, volts")] = 0.1,
        current_limit_a: Annotated[float | None, Field(description="PSU current limit, amps; default the limit")] = None,
        settle_s: Annotated[float, Field(ge=0, le=2)] = 0.1,
        use_dmm: bool = True,
    ) -> dict[str, Any]:
        """Skill: I-V sweep of the two-terminal part on the PSU. Steps the PSU voltage, reads PSU current and
        DMM voltage at each step, switches the output off at the end, and fits the curve
        (resistance, knee voltage). Returns the table, the analysis and a plot path."""
        def run() -> dict[str, Any]:
            limits = device_limits("psu", "psu")
            stop = limits["max_voltage_v"] if stop_v is None else float(stop_v)
            limit_a = limits["max_current_limit_a"] if current_limit_a is None else float(current_limit_a)
            validator.validate_psu(limits, stop, limit_a, limits["max_ovp_v"])
            validator.validate_psu(limits, start_v, limit_a, limits["max_ovp_v"])
            from skills.analysis import analyse_iv, linear_steps
            steps = linear_steps(float(start_v), stop, float(step_v))
            if len(steps) > 201:
                raise SafetyRefusalError(f"I-V sweep would take {len(steps)} points; use at most 201 (larger step_v)")
            psu_driver = get_device_driver("psu", "psu")
            dmm_driver = None
            if use_dmm and device_by_id.get("dmm", {}).get("enabled", False):
                dmm_driver = get_device_driver("dmm", "dmm")
                dmm_state = dmm_driver.read_state()
                if dmm_state.get("function") != "DCV":
                    raise SafetyRefusalError("I-V sweep needs the DMM in DC voltage mode; switch it to DCV or use use_dmm=false")
            points: list[dict[str, Any]] = []
            stopped_early: str | None = None
            with source_interlock:
                require_no_active_source("psu")
                with device_locks.setdefault("psu", RLock()):
                    device_states["psu"].update(psu_driver.configure(steps[0], limit_a, True, limits["max_ovp_v"],
                                                                         bool(limits.get("ocp_enabled_default", True))))
                    try:
                        device_states["psu"].update(psu_driver.set_output(True))
                        for set_v in steps:
                            psu_driver.set_voltage(set_v)
                            _pause(settle_s)
                            reading = psu_driver.measure()
                            dmm_v = None
                            if dmm_driver is not None:
                                with device_locks.setdefault("dmm", RLock()):
                                    dmm_v = dmm_driver.read().get("value")
                            psu_v = reading.get("measured_voltage_v")
                            points.append({
                                "set_v": set_v, "psu_v": psu_v, "dmm_v": dmm_v,
                                "device_v": dmm_v if dmm_v is not None else psu_v,
                                "current_a": reading.get("measured_current_a"),
                                "regulation": reading.get("regulation"),
                            })
                            # Stop before the current limit: on the E36103B, reaching it
                            # with OCP on latches the output off. The knee (1 mA) is long passed.
                            current = reading.get("measured_current_a") or 0.0
                            if current >= 0.8 * limit_a or reading.get("regulation") == "CC":
                                stopped_early = (f"stopped at {set_v:g} V: current {current * 1000:.1f} mA reached "
                                                 f"80 % of the {limit_a * 1000:g} mA limit")
                                break
                    finally:
                        device_states["psu"].update(psu_driver.set_output(False))
                        try:
                            device_states["psu"].update(psu_driver.set_voltage(0.0))
                        except Exception:
                            pass
                        # A diode or LED at the current limit trips OCP (latched). The output is
                        # off now, so clear the latch and say so, instead of blocking the next run.
                        try:
                            tripped = psu_driver.protection_tripped() if hasattr(psu_driver, "protection_tripped") else []
                            if tripped:
                                psu_driver.clear_error()
                                stopped_early = ((stopped_early or "stopped") + f"; PSU {' and '.join(tripped)} "
                                                 "protection tripped at the limit and was cleared after the output was switched off")
                        except Exception:
                            pass
            warnings: list[str] = []
            powered = [p for p in points if p["psu_v"] is not None and p["psu_v"] > 0.2 and p["dmm_v"] is not None]
            if powered and all(abs(p["dmm_v"] - p["psu_v"]) > max(0.05, 0.1 * p["psu_v"]) for p in powered):
                # With no series resistor the DMM must read the PSU terminal voltage.
                warnings.append(f"DMM read {powered[-1]['dmm_v']:.3g} V while the PSU was at {powered[-1]['psu_v']:.3g} V: "
                                "the DMM is not connected across the part (cables C4/C5). Used the PSU readback instead.")
                for point in points:
                    point["device_v"] = point["psu_v"]
            analysis = analyse_iv(points)
            analysis["warnings"] = warnings
            if stopped_early:
                analysis["stopped_early"] = stopped_early

            def draw(figure: Any) -> None:
                axis = figure.add_subplot(1, 1, 1)
                axis.plot([p["device_v"] or 0.0 for p in points], [(p["current_a"] or 0.0) * 1000 for p in points], "o-")
                axis.set_xlabel("Device voltage (V)")
                axis.set_ylabel("Current (mA)")
                axis.set_title(f"I-V sweep: {analysis['summary']}", fontsize=9)
                axis.grid(True, alpha=0.3)

            return {"points": points, "analysis": analysis, "current_limit_a": limit_a,
                    "plot_path": _save_plot("iv", draw)}

        def after(call_id: int, result: dict[str, Any]) -> None:
            if result.get("plot_path"):
                store.log_artifact(call_id, str(result["plot_path"]))
            if result["analysis"].get("linear_fit_ohm") is not None:
                store.log_measurement(call_id, "psu", "iv_linear_fit", float(result["analysis"]["linear_fit_ohm"]),
                                      "ohm", {"points": len(result["points"])})

        return record("run_iv_sweep", {"start_v": start_v, "stop_v": stop_v, "step_v": step_v,
                                       "current_limit_a": current_limit_a, "settle_s": settle_s, "use_dmm": use_dmm},
                      run, after_success=after, device_id="psu")

    @mcp.tool()
    def run_freq_sweep(
        start_hz: Annotated[float, Field(gt=0)] = 10.0,
        stop_hz: Annotated[float, Field(gt=0)] = 100000.0,
        points_per_decade: Annotated[int, Field(ge=1, le=20)] = 5,
        vpp: Annotated[float, Field(gt=0)] = 1.0,
        settle_s: Annotated[float, Field(ge=0, le=5)] = 0.2,
    ) -> dict[str, Any]:
        """Skill: frequency response of the network between scope CH1 (input) and CH2 (output). Drives a sine
        from function generator CH1 (0 V offset, High-Z), measures Vpp on CH1 and CH2 and the CH2 phase at
        each frequency, switches the output off at the end, and finds the peak, -3 dB points and filter type.
        Returns the table, the analysis and a plot path."""
        def run() -> dict[str, Any]:
            limits = device_limits("fgen", "fgen")
            for frequency in (start_hz, stop_hz):
                validator.validate_fgen(limits, "SIN", frequency, vpp, 0.0, "INF")
            from skills.analysis import analyse_frequency_response, log_spaced_frequencies
            frequencies = log_spaced_frequencies(float(start_hz), float(stop_hz), int(points_per_decade))
            if len(frequencies) > 61:
                raise SafetyRefusalError(f"Frequency sweep would take {len(frequencies)} points; use at most 61")
            scope_limits = validator.get_limits()["scope"]
            fgen_driver = get_device_driver("fgen", "fgen")
            channels = shadow_state.get("channels", {})
            saved = {"timebase_s": shadow_state.get("timebase_s"),
                     "scales": {ch: (channels.get(ch) or {}).get("scale_v") for ch in (1, 2)}}
            probes = {ch: float((channels.get(ch) or {}).get("probe") or 10.0) for ch in (1, 2)}
            min_scale = {ch: max(scope_limits["min_vdiv"], 0.0005 * probes[ch]) for ch in (1, 2)}
            max_scale = {ch: min(scope_limits["max_vdiv"], 10.0 * probes[ch]) for ch in (1, 2)}

            def measure(channel: int, quantity: str) -> float | None:
                return scope.measure(channel, quantity).get("value")

            def set_scale(channel: int, scale: float) -> float:
                scale = min(max(scale, min_scale[channel]), max_scale[channel])
                scope.set_channel(channel, scale_v=scale, enabled=True)
                return scale

            points: list[dict[str, Any]] = []
            with source_interlock:
                require_no_active_source("fgen")
                with device_locks.setdefault("fgen", RLock()), device_locks.setdefault(primary_device_id, RLock()):
                    device_states["fgen"].update(fgen_driver.configure("SIN", frequencies[0], vpp, 0.0, "INF", 1))
                    try:
                        device_states["fgen"].update(fgen_driver.set_output(True, 1))
                        scale_in = set_scale(1, vpp / 6.0)
                        scale_out = set_scale(2, vpp / 6.0)
                        for frequency in frequencies:
                            fgen_driver.set_frequency(frequency, 1)
                            timebase = min(max(3.0 / (10.0 * frequency), scope_limits["min_timebase_s"]),
                                           scope_limits["max_timebase_s"])
                            scope.set_timebase(timebase)
                            wait = max(settle_s, 12.0 * timebase)
                            _pause(wait)
                            v_in = measure(1, "vpp")
                            v_out = measure(2, "vpp")
                            for _attempt in range(3):           # keep CH2 on screen and readable
                                if v_out is None or v_out > 7.0 * scale_out:
                                    if scale_out >= max_scale[2]:
                                        break
                                    scale_out = set_scale(2, scale_out * 4.0)
                                elif v_out < 2.0 * scale_out and scale_out > min_scale[2]:
                                    scale_out = set_scale(2, v_out / 6.0)
                                else:
                                    break
                                _pause(wait)
                                v_out = measure(2, "vpp")
                            input_ok = v_in is not None and v_in >= 0.5 * vpp
                            phase = measure(2, "phase") if v_out and input_ok else None
                            gain = v_out / v_in if input_ok and v_out is not None else None
                            points.append({
                                "freq_hz": frequency, "vin_vpp": v_in, "vout_vpp": v_out, "gain": gain,
                                "gain_db": 20 * math.log10(gain) if gain else None, "phase_deg": phase,
                                "input_ok": input_ok,
                            })
                    finally:
                        device_states["fgen"].update(fgen_driver.set_output(False, 1))
                        try:
                            if saved["timebase_s"]:
                                shadow_state["timebase_s"] = scope.set_timebase(float(saved["timebase_s"]))["timebase_s"]
                            for ch, scale in saved["scales"].items():
                                if scale:
                                    scope.set_channel(ch, scale_v=float(scale))
                        except Exception:
                            pass
            analysis = analyse_frequency_response(points)
            missing_input = [p for p in points if not p["input_ok"]]
            analysis["warnings"] = ([
                f"Scope CH1 saw {missing_input[0]['vin_vpp'] if missing_input[0]['vin_vpp'] is not None else 'no'} Vpp "
                f"instead of about {vpp:g} Vpp at {len(missing_input)} of {len(points)} frequencies: generator CH1 is not "
                "connected to scope CH1 (cable C3/C6). Gain was not computed for those points."
            ] if missing_input else [])
            if missing_input:
                analysis["summary"] = "not determined: " + analysis["warnings"][0]

            def draw(figure: Any) -> None:
                gain_axis = figure.add_subplot(2, 1, 1)
                valid = [p for p in points if p["gain_db"] is not None]
                gain_axis.semilogx([p["freq_hz"] for p in valid], [p["gain_db"] for p in valid], "o-")
                gain_axis.set_ylabel("Gain (dB)")
                gain_axis.set_title(f"Frequency sweep: {analysis['summary'].split(' (')[0]}", fontsize=9)
                gain_axis.grid(True, which="both", alpha=0.3)
                phase_axis = figure.add_subplot(2, 1, 2, sharex=gain_axis)
                with_phase = [p for p in points if p["phase_deg"] is not None]
                phase_axis.semilogx([p["freq_hz"] for p in with_phase], [p["phase_deg"] for p in with_phase], "o-")
                phase_axis.set_xlabel("Frequency (Hz)")
                phase_axis.set_ylabel("CH2 phase (deg)")
                phase_axis.grid(True, which="both", alpha=0.3)

            return {"points": points, "analysis": analysis, "vpp": vpp, "plot_path": _save_plot("freq", draw)}

        def after(call_id: int, result: dict[str, Any]) -> None:
            if result.get("plot_path"):
                store.log_artifact(call_id, str(result["plot_path"]))
            analysis = result["analysis"]
            for key in ("upper_3db_hz", "lower_3db_hz", "peak_freq_hz"):
                if analysis.get(key) is not None:
                    store.log_measurement(call_id, primary_device_id, key, float(analysis[key]), "Hz",
                                          {"points": len(result["points"]), "vpp": result["vpp"]})

        return record("run_freq_sweep", {"start_hz": start_hz, "stop_hz": stop_hz,
                                         "points_per_decade": points_per_decade, "vpp": vpp, "settle_s": settle_s},
                      run, after_success=after, device_id="fgen")

    @mcp.tool()
    def dmm_run(
        device_id: Annotated[str, Field(min_length=1, description='Canonical device_id: "dmm".')] = "dmm",
        running: bool = True,
    ) -> dict[str, Any]:
        """Start (running=true) or stop (running=false) continuous DMM readings, one per second, shown in the portal."""
        device_id = normalize_device_id(device_id, "dmm")
        def run() -> dict[str, Any]:
            device_limits(device_id, "dmm")
            device_states[device_id]["running"] = bool(running)
            return {"device_id": device_id, "running": bool(running)}
        return record("dmm_run", {"device_id": device_id, "running": running}, run, device_id=device_id)

    @mcp.tool()
    def psu_configure(
        device_id: Annotated[str, Field(min_length=1, description='Canonical ID: "psu"; PSU-001 and E36103B are aliases.')] = "psu",
        voltage_v: Annotated[float, Field(ge=0, le=100)] = 0.0,
        current_limit_a: Annotated[float, Field(ge=0, le=10)] = 0.0,
        ovp_enabled: bool = True, ovp_level_v: float = 5.5, ocp_enabled: bool | None = None,
    ) -> dict[str, Any]:
        """Configure the PSU (device_id defaults to exact inventory ID "psu"); inventory limits are enforced."""
        device_id = normalize_device_id(device_id, "psu")
        def run() -> dict[str, Any]:
            limits = device_limits(device_id, "psu")
            validator.validate_psu(limits, voltage_v, current_limit_a, ovp_level_v)
            return get_device_driver(device_id, "psu").configure(
                voltage_v, current_limit_a, ovp_enabled, ovp_level_v, _ocp(ocp_enabled),
            )
        args = {"device_id": device_id, "voltage_v": voltage_v, "current_limit_a": current_limit_a,
                "ovp_enabled": ovp_enabled, "ovp_level_v": ovp_level_v, "ocp_enabled": _ocp(ocp_enabled)}
        return record("psu_configure", args, run, device_id=device_id)

    @mcp.tool()
    def psu_output(device_id: Annotated[str, Field(min_length=1, description='Canonical device_id: "psu".')] = "psu", enabled: bool = False) -> dict[str, Any]:
        """Enable or disable the output of a configured PSU."""
        device_id = normalize_device_id(device_id, "psu")
        def run() -> dict[str, Any]:
            with source_interlock:
                if enabled:
                    driver = get_device_driver(device_id, "psu")
                    state = driver.read_state()
                    device_states[device_id].update(state)
                    limits = device_limits(device_id, "psu")
                    validator.validate_psu(
                        limits,
                        float(state.get("voltage_v", 0.0)),
                        float(state.get("current_limit_a", 0.0)),
                        float(state.get("ovp_level_v", 0.0)),
                    )
                    if not state.get("ovp_enabled", False):
                        raise SafetyRefusalError(
                            "PSU output enable refused: overvoltage protection must be enabled before output can be enabled"
                        )
                    require_no_active_source(device_id)
                else:
                    driver = get_device_driver(device_id, "psu")
                result = driver.set_output(enabled)
                device_states[device_id].update(result)
                return result
        return record("psu_output", {"device_id": device_id, "enabled": enabled}, run, device_id=device_id)

    @mcp.tool()
    def psu_measure(device_id: Annotated[str, Field(min_length=1, description='Canonical device_id: "psu".')] = "psu") -> dict[str, Any]:
        """Read output voltage and current from a configured PSU."""
        device_id = normalize_device_id(device_id, "psu")
        return record("psu_measure", {"device_id": device_id},
                      lambda: get_device_driver(device_id, "psu").measure(), device_id=device_id)

    @mcp.tool()
    def psu_state(device_id: Annotated[str, Field(min_length=1, description='Canonical device_id: "psu".')] = "psu") -> dict[str, Any]:
        """Read E36103B output, protection, error, and terminal status."""
        device_id = normalize_device_id(device_id, "psu")
        return record("psu_state", {"device_id": device_id},
                      lambda: get_device_driver(device_id, "psu").read_state(), device_id=device_id)

    @mcp.tool()
    def psu_protection(device_id: Annotated[str, Field(min_length=1, description='Canonical device_id: "psu".')] = "psu", ovp_enabled: bool = True,
                       ovp_level_v: float = 5.5, ocp_enabled: bool | None = None) -> dict[str, Any]:
        """Configure overvoltage and overcurrent protection within inventory limits."""
        device_id = normalize_device_id(device_id, "psu")
        def run() -> dict[str, Any]:
            limits = device_limits(device_id, "psu")
            validator.validate_psu(limits, float(device_states[device_id].get("voltage_v", 0.0)),
                                   float(device_states[device_id].get("current_limit_a", 0.0)), ovp_level_v)
            return get_device_driver(device_id, "psu").configure_protection(ovp_enabled, ovp_level_v, _ocp(ocp_enabled))
        return record("psu_protection", {"device_id": device_id, "ovp_enabled": ovp_enabled,
                      "ovp_level_v": ovp_level_v, "ocp_enabled": _ocp(ocp_enabled)}, run, device_id=device_id)

    @mcp.tool()
    def psu_clear_error(device_id: Annotated[str, Field(min_length=1, description='Canonical device_id: "psu".')] = "psu") -> dict[str, Any]:
        """Clear an E36103B protection trip or error latch."""
        device_id = normalize_device_id(device_id, "psu")
        return record("psu_clear_error", {"device_id": device_id},
                      lambda: get_device_driver(device_id, "psu").clear_error(), device_id=device_id)

    @mcp.tool()
    def fgen_configure(
        device_id: Annotated[str, Field(min_length=1, description='Canonical ID: "fgen"; FG-001, 33522B, and 33500B are aliases.')] = "fgen",
        function: Literal["SIN", "SQU", "RAMP", "PULS", "NOIS", "DC"] = "SIN",
        freq_hz: float = 1000.0, vpp: float = 1.0, offset_v: float = 0.0,
        load: Annotated[str, Field(description="Load/termination: INF or high impedance/high-Z aliases, or 50 for 50 ohms.")] = "INF",
        channel: Literal[1, 2] = 1, phase_deg: float = 0.0, duty_cycle: float = 50.0,
    ) -> dict[str, Any]:
        """Configure the function generator (device_id defaults to exact inventory ID "fgen"); output stays off."""
        device_id = normalize_device_id(device_id, "fgen")
        def run() -> dict[str, Any]:
            limits = device_limits(device_id, "fgen")
            normalized_load = normalize_fgen_load(load)
            validator.validate_fgen(limits, function, freq_hz, vpp, offset_v, normalized_load, phase_deg, duty_cycle)
            with source_interlock:
                result = get_device_driver(device_id, "fgen").configure(
                    function, freq_hz, vpp, offset_v, normalized_load, channel, phase_deg, duty_cycle,
                )
                device_states[device_id].update(result)
                return result
        return record("fgen_configure", {"device_id": device_id, "function": function, "freq_hz": freq_hz,
                      "vpp": vpp, "offset_v": offset_v, "load": load, "channel": channel,
                      "phase_deg": phase_deg, "duty_cycle": duty_cycle}, run, device_id=device_id)

    @mcp.tool()
    def fgen_output(device_id: Annotated[str, Field(min_length=1, description='Canonical device_id: "fgen".')] = "fgen", enabled: bool = False,
                    channel: Literal[1, 2] = 1) -> dict[str, Any]:
        """Enable or disable the 33522B output, subject to source interlocks."""
        device_id = normalize_device_id(device_id, "fgen")
        def run() -> dict[str, Any]:
            with source_interlock:
                if enabled:
                    driver = get_device_driver(device_id, "fgen")
                    state = driver.read_state(channel)
                    device_states[device_id].update(state)
                    limits = device_limits(device_id, "fgen")
                    validator.validate_fgen(
                        limits,
                        str(state.get("function", "SIN")),
                        float(state.get("freq_hz", 0.0)),
                        float(state.get("vpp", 0.0)),
                        float(state.get("offset_v", 0.0)),
                        str(state.get("load", "INF")),
                        float(state.get("phase_deg", 0.0)),
                        float(state.get("duty_cycle", 50.0)),
                    )
                    require_no_active_source(device_id, channel)
                result = get_device_driver(device_id, "fgen").set_output(enabled, channel)
                device_states[device_id].update(result)
                return result
        return record("fgen_output", {"device_id": device_id, "enabled": enabled, "channel": channel}, run, device_id=device_id)

    @mcp.tool()
    def fgen_state(device_id: Annotated[str, Field(min_length=1, description='Canonical device_id: "fgen".')] = "fgen", channel: Literal[1, 2] = 1) -> dict[str, Any]:
        """Read the current 33522B function, level, load, and output state."""
        device_id = normalize_device_id(device_id, "fgen")
        return record("fgen_state", {"device_id": device_id},
                      lambda: get_device_driver(device_id, "fgen").read_state(channel), device_id=device_id)

    @mcp.tool()
    def dmm_configure(
        device_id: Annotated[str, Field(min_length=1, description='Canonical ID: "dmm"; DMM-001 and 34461A are aliases.')] = "dmm",
        function: Literal["DCV", "RES"] = "DCV",
        range_value: Annotated[str | float, Field(description="Range in volts for DCV or ohms for RES; accepts numeric values or unit strings like '10V', '100mV', '1kohm', or '10k'. Use AUTO for autorange.")] = "AUTO", nplc: float = 1.0, auto_zero: bool = True,
        null_enabled: bool = False, null_offset: float = 0.0,
        trigger_mode: Literal["AUTO", "SINGLE", "HOLD"] = "AUTO",
    ) -> dict[str, Any]:
        """Configure DMM settings (device_id defaults to exact inventory ID "dmm")."""
        device_id = normalize_device_id(device_id, "dmm")
        function = function.upper()
        def run() -> dict[str, Any]:
            limits = device_limits(device_id, "dmm")
            normalized_range = parse_dmm_range(range_value, function)
            validator.validate_dmm_settings(limits, function, normalized_range, nplc, trigger_mode, null_offset)
            if function == "RES":
                with source_interlock:
                    require_sources_off_for_resistance()
                    return get_device_driver(device_id, "dmm").configure(function, normalized_range, nplc,
                        auto_zero, null_enabled, null_offset, trigger_mode)
            return get_device_driver(device_id, "dmm").configure(function, normalized_range, nplc,
                auto_zero, null_enabled, null_offset, trigger_mode)
        return record("dmm_configure", {"device_id": device_id, "function": function,
                      "range_value": range_value, "nplc": nplc, "auto_zero": auto_zero,
                      "null_enabled": null_enabled, "null_offset": null_offset,
                      "trigger_mode": trigger_mode}, run, device_id=device_id)

    @mcp.tool()
    def dmm_state(device_id: Annotated[str, Field(min_length=1, description='Canonical device_id: "dmm".')] = "dmm") -> dict[str, Any]:
        """Read the current 34461A function and measurement settings."""
        device_id = normalize_device_id(device_id, "dmm")
        return record("dmm_state", {"device_id": device_id},
                      lambda: get_device_driver(device_id, "dmm").read_state(), device_id=device_id)

    @mcp.tool()
    def dmm_read(device_id: Annotated[str, Field(min_length=1, description='Canonical device_id: "dmm".')] = "dmm") -> dict[str, Any]:
        """Read a measurement from the DMM's currently configured function."""
        device_id = normalize_device_id(device_id, "dmm")
        def run() -> dict[str, Any]:
            driver = get_device_driver(device_id, "dmm")
            with source_interlock:
                live_function = driver.read_state()["function"]
                if live_function == "RES":
                    require_sources_off_for_resistance()
                validator.validate_dmm_function(device_limits(device_id, "dmm"), live_function)
                result = driver.read()
            value = result.get("value")
            limits = device_limits(device_id, "dmm")
            maximum = limits.get({"DCV": "max_voltage_v", "ACV": "max_voltage_v", "RES": "max_resistance_ohm"}.get(result.get("function"), ""))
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
        bench_devices, psu_configure, psu_output, psu_measure, psu_state, psu_protection, psu_clear_error,
        fgen_configure, fgen_output, fgen_state, dmm_configure, dmm_read, dmm_state,
        all_off, dmm_run, run_iv_sweep, run_freq_sweep,
        matrix_command, device_drivers, finish_sim_watchdog, scope_shutdown_hook,
    )
    if heartbeat_path:
        start_sim_watchdog()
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
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-BenchBridge-Source": "llm" if os.getenv("BENCH_MCP_SOURCE") == "llm" else "opencode",
        }
        from web.auth import read_service_token
        service_token = read_service_token(Path(__file__).resolve().parents[1])
        if service_token:
            headers["Authorization"] = f"Bearer {service_token}"
        request = Request(url, data=payload, method=method, headers=headers)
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
        """Discover instruments and canonical IDs: scope, psu, fgen, dmm, and matrix."""
        return forward("bench_devices", "GET", "/api/v1/devices", {})

    @mcp.tool()
    def matrix_command(command: str) -> dict[str, Any]:
        """Control the relay matrix with ID?, PING, STATE?, ALLOFF, SLOT 0..6 or SET n 0|1."""
        return forward("matrix_command", "POST", "/api/v1/matrix/command", {"command": command})

    @mcp.tool()
    def all_off() -> dict[str, Any]:
        """Turn every source output OFF: PSU, function generator CH1 and CH2, and the scope Gen Out. Always permitted."""
        return forward("all_off", "POST", "/api/v1/bench/all_off", {})

    @mcp.tool()
    def dmm_run(device_id: Annotated[str, Field(min_length=1, description='Canonical device_id: "dmm".')] = "dmm",
                running: bool = True) -> dict[str, Any]:
        """Start (running=true) or stop (running=false) continuous DMM readings, one per second, shown in the portal."""
        device_id = normalize_device_id(device_id, "dmm")
        encoded_id = quote(device_id, safe="")
        return forward("dmm_run", "POST", f"/api/v1/dmm/{encoded_id}/run", {"running": running})

    @mcp.tool()
    def run_iv_sweep(start_v: float = 0.0, stop_v: float | None = None, step_v: float = 0.1,
                     current_limit_a: float | None = None, settle_s: float = 0.1, use_dmm: bool = True) -> dict[str, Any]:
        """Skill: I-V sweep of the two-terminal part on the PSU, with fit (resistance, knee). Output off at the end."""
        return forward("run_iv_sweep", "POST", "/api/v1/skills/iv_sweep", {
            "start_v": start_v, "stop_v": stop_v, "step_v": step_v, "current_limit_a": current_limit_a,
            "settle_s": settle_s, "use_dmm": use_dmm})

    @mcp.tool()
    def run_freq_sweep(start_hz: float = 10.0, stop_hz: float = 100000.0, points_per_decade: int = 5,
                       vpp: float = 1.0, settle_s: float = 0.2) -> dict[str, Any]:
        """Skill: gain and phase from scope CH1 (input) to CH2 (output) while the generator sweeps a sine."""
        return forward("run_freq_sweep", "POST", "/api/v1/skills/freq_sweep", {
            "start_hz": start_hz, "stop_hz": stop_hz, "points_per_decade": points_per_decade,
            "vpp": vpp, "settle_s": settle_s})

    @mcp.tool()
    def psu_configure(device_id: Annotated[str, Field(min_length=1, description='Exact inventory ID "psu"; aliases PSU-001 and E36103B are accepted.')]= "psu",
                      voltage_v: float = 0.0, current_limit_a: float = 0.0,
                      ovp_enabled: bool = True, ovp_level_v: float = 5.5,
                      ocp_enabled: bool | None = None) -> dict[str, Any]:
        """Configure the PSU using canonical device_id "psu" (default)."""
        device_id = normalize_device_id(device_id, "psu")
        encoded_id = quote(device_id, safe="")
        return forward("psu_configure", "POST", f"/api/v1/psu/{encoded_id}/configure", {
            "voltage_v": voltage_v, "current_limit_a": current_limit_a,
            "ovp_enabled": ovp_enabled, "ovp_level_v": ovp_level_v, "ocp_enabled": ocp_enabled,
        })

    @mcp.tool()
    def psu_output(device_id: Annotated[str, Field(min_length=1, description='Canonical device_id: "psu".')]= "psu", enabled: bool = False) -> dict[str, Any]:
        """Turn a configured PSU output on or off."""
        device_id = normalize_device_id(device_id, "psu")
        encoded_id = quote(device_id, safe="")
        return forward("psu_output", "POST", f"/api/v1/psu/{encoded_id}/output", {"enabled": enabled})

    @mcp.tool()
    def psu_measure(device_id: Annotated[str, Field(min_length=1, description='Canonical device_id: "psu".')]= "psu") -> dict[str, Any]:
        """Read measured voltage and current from a configured PSU."""
        device_id = normalize_device_id(device_id, "psu")
        encoded_id = quote(device_id, safe="")
        return forward("psu_measure", "GET", f"/api/v1/psu/{encoded_id}/measure", {})

    @mcp.tool()
    def psu_state(device_id: Annotated[str, Field(min_length=1, description='Canonical device_id: "psu".')]= "psu") -> dict[str, Any]:
        """Read supply output, protection and error state."""
        device_id = normalize_device_id(device_id, "psu")
        encoded_id = quote(device_id, safe="")
        return forward("psu_state", "GET", f"/api/v1/psu/{encoded_id}/state", {})

    @mcp.tool()
    def psu_protection(device_id: Annotated[str, Field(min_length=1, description='Canonical device_id: "psu".')]= "psu", ovp_enabled: bool = True,
                       ovp_level_v: float = 5.5, ocp_enabled: bool | None = None) -> dict[str, Any]:
        """Configure supply overvoltage and overcurrent protection."""
        device_id = normalize_device_id(device_id, "psu")
        encoded_id = quote(device_id, safe="")
        return forward("psu_protection", "POST", f"/api/v1/psu/{encoded_id}/protection", {
            "ovp_enabled": ovp_enabled, "ovp_level_v": ovp_level_v, "ocp_enabled": ocp_enabled,
        })

    @mcp.tool()
    def psu_clear_error(device_id: Annotated[str, Field(min_length=1, description='Canonical device_id: "psu".')]= "psu") -> dict[str, Any]:
        """Clear a latched supply protection trip or error."""
        device_id = normalize_device_id(device_id, "psu")
        encoded_id = quote(device_id, safe="")
        return forward("psu_clear_error", "POST", f"/api/v1/psu/{encoded_id}/clear-error", {})

    @mcp.tool()
    def fgen_configure(
        device_id: Annotated[str, Field(min_length=1, description='Exact inventory ID "fgen"; aliases FG-001, 33522B, and 33500B are accepted.')]= "fgen",
        function: Literal["SIN", "SQU", "RAMP", "PULS", "NOIS", "DC"] = "SIN",
        freq_hz: float = 1000.0, vpp: float = 1.0, offset_v: float = 0.0,
        load: Annotated[str, Field(description="Load/termination: INF or high impedance/high-Z aliases, or 50 for 50 ohms.")] = "INF",
        channel: Literal[1, 2] = 1, phase_deg: float = 0.0, duty_cycle: float = 50.0,
    ) -> dict[str, Any]:
        """Configure the function generator using canonical device_id "fgen" (default)."""
        device_id = normalize_device_id(device_id, "fgen")
        encoded_id = quote(device_id, safe="")
        return forward("fgen_configure", "POST", f"/api/v1/fgen/{encoded_id}/configure", {
            "function": function, "freq_hz": freq_hz, "vpp": vpp, "offset_v": offset_v, "load": load,
            "channel": channel, "phase_deg": phase_deg, "duty_cycle": duty_cycle,
        })

    @mcp.tool()
    def fgen_output(device_id: Annotated[str, Field(min_length=1, description='Canonical device_id: "fgen".')]= "fgen", enabled: bool = False,
                    channel: Literal[1, 2] = 1) -> dict[str, Any]:
        """Enable or disable a configured function generator output."""
        device_id = normalize_device_id(device_id, "fgen")
        encoded_id = quote(device_id, safe="")
        return forward("fgen_output", "POST", f"/api/v1/fgen/{encoded_id}/output", {"enabled": enabled, "channel": channel})

    @mcp.tool()
    def fgen_state(device_id: Annotated[str, Field(min_length=1, description='Canonical device_id: "fgen".')]= "fgen", channel: Literal[1, 2] = 1) -> dict[str, Any]:
        """Read current function generator settings and output state."""
        device_id = normalize_device_id(device_id, "fgen")
        encoded_id = quote(device_id, safe="")
        return forward("fgen_state", "GET", f"/api/v1/fgen/{encoded_id}/state", {}, {"channel": channel})

    @mcp.tool()
    def dmm_configure(device_id: Annotated[str, Field(min_length=1, description='Exact inventory ID "dmm"; aliases DMM-001 and 34461A are accepted.')]= "dmm",
                      function: Literal["DCV", "RES"] = "DCV",
                      range_value: Annotated[str | float, Field(description="Range in volts for DCV or ohms for RES; accepts numeric values or unit strings like '10V', '100mV', '1kohm', or '10k'. Use AUTO for autorange.")] = "AUTO", nplc: float = 1.0, auto_zero: bool = True,
                      null_enabled: bool = False, null_offset: float = 0.0,
                      trigger_mode: Literal["AUTO", "SINGLE", "HOLD"] = "AUTO") -> dict[str, Any]:
        """Configure DMM settings using canonical device_id "dmm" (default)."""
        device_id = normalize_device_id(device_id, "dmm")
        encoded_id = quote(device_id, safe="")
        return forward("dmm_configure", "POST", f"/api/v1/dmm/{encoded_id}/configure", {
            "function": function, "range_value": range_value, "nplc": nplc, "auto_zero": auto_zero,
            "null_enabled": null_enabled, "null_offset": null_offset, "trigger_mode": trigger_mode,
        })

    @mcp.tool()
    def dmm_read(device_id: Annotated[str, Field(min_length=1, description='Canonical device_id: "dmm".')]= "dmm") -> dict[str, Any]:
        """Read the currently configured DMM measurement."""
        device_id = normalize_device_id(device_id, "dmm")
        encoded_id = quote(device_id, safe="")
        return forward("dmm_read", "GET", f"/api/v1/dmm/{encoded_id}/read", {})

    @mcp.tool()
    def dmm_state(device_id: Annotated[str, Field(min_length=1, description='Canonical device_id: "dmm".')]= "dmm") -> dict[str, Any]:
        """Read current 34461A measurement configuration."""
        device_id = normalize_device_id(device_id, "dmm")
        encoded_id = quote(device_id, safe="")
        return forward("dmm_state", "GET", f"/api/v1/dmm/{encoded_id}/state", {})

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
    from agent.config import load_project_env

    load_project_env()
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
