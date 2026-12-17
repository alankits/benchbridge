"""Per-device serialization and shadow state with a scope-compatible facade."""

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable


_DEVICE_ID_ALIASES = {
    "scope": {"scope", "scope001", "dsox1204g", "oscilloscope", "oscilloscope001"},
    "psu": {"psu", "psu001", "e36103b", "powersupply", "powersupply001"},
    "fgen": {"fgen", "fg001", "33522b", "33500b", "functiongenerator", "functiongenerator001"},
    "dmm": {"dmm", "dmm001", "34461a", "digitalmultimeter", "digitalmultimeter001"},
}


def normalize_device_id(device_id: str | None, expected_device_id: str) -> str:
    """Resolve omitted IDs and known front-panel/model aliases to inventory IDs."""
    if expected_device_id not in _DEVICE_ID_ALIASES:
        raise ValueError(f"Unsupported canonical device_id: {expected_device_id!r}")
    if device_id is None or not str(device_id).strip():
        return expected_device_id
    supplied = str(device_id).strip()
    compact = "".join(character for character in supplied.lower() if character.isalnum())
    if compact in _DEVICE_ID_ALIASES[expected_device_id]:
        return expected_device_id
    return supplied


def _initial_scope_state() -> dict[str, Any]:
    return {
        "channels": {i: {"enabled": True, "scale_v": 1.0, "offset_v": 0.0,
                         "coupling": "DC", "probe": 10.0, "bw_limit": False, "invert": False}
                     for i in range(1, 5)},
        "timebase_s": 0.0002,
        "horizontal_position_s": 0.0,
        "trigger": {"source": 1, "level_v": 1.25, "slope": "POS", "sweep": "AUTO", "force_count": 0},
        "display_clear_count": 0, "setup_slots": [], "acquisition": "NORM", "acquisition_state": "RUN",
        "math": {"operation": "ADD", "enabled": False, "source1": 1, "source2": 2},
        "fft": {"enabled": False, "source": 1},
        "cursors": {"enabled": False, "mode": "OFF", "x1_s": None, "x2_s": None, "y1_v": None, "y2_v": None},
        "wgen": {"enabled": False, "function": "SIN", "freq_hz": 1000.0, "vpp": 1.0, "offset_v": 0.0},
    }


def _initial_device_state(device_type: str) -> dict[str, Any]:
    if device_type == "matrix":
        return {"last_reply": None}
    if device_type == "psu":
        return {"voltage_v": 0.0, "current_limit_a": 0.0, "output_enabled": False,
                "measured_voltage_v": 0.0, "measured_current_a": 0.0, "power_w": 0.0,
                "ovp_enabled": True, "ovp_level_v": 5.5, "ocp_enabled": True,
                "error_active": False, "terminal": "FRONT", "remote": False, "locked": False}
    if device_type == "dmm":
        return {"function": "DCV", "value": None, "unit": "V", "range": "AUTO", "nplc": 1.0,
                "auto_zero": True, "null_enabled": False, "null_offset": 0.0, "trigger_mode": "AUTO"}
    if device_type == "fgen":
        return {"function": "SIN", "channel": 1, "freq_hz": 1000.0, "vpp": 1.0,
                "offset_v": 0.0, "phase_deg": 0.0, "duty_cycle": 50.0,
                "load": "INF", "output_enabled": False,
                "channels": {1: {"channel_output_enabled": False}, 2: {"channel_output_enabled": False}}}
    return _initial_scope_state()


@dataclass
class DeviceBroker:
    """One instrument's lock, configured safety profile, and shadow state."""

    device_id: str
    type: str
    model: str
    resource: str
    enabled: bool = True
    backend: str = "sim"
    safety: dict[str, Any] = field(default_factory=dict)
    state: dict[str, Any] = field(default_factory=dict)
    connected: bool = False
    identity: str | None = None
    error: str | None = None
    driver: Any = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    def snapshot(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "type": self.type,
            "model": self.model,
            "backend": self.backend,
            "enabled": self.enabled,
            "connected": self.connected,
            "identity": self.identity,
            "error": self.error,
            "safety": deepcopy(self.safety),
            "state": deepcopy(self.state),
        }


class InstrumentBroker:
    """Manage independent device locks while keeping the legacy scope interface."""

    def __init__(self, resource: str, devices: list[dict[str, Any]] | None = None,
                 primary_device_id: str = "scope", backend: str = "sim",
                 safety_limits: dict[str, Any] | None = None) -> None:
        self.primary_device_id = primary_device_id
        self.safety_limits = deepcopy(safety_limits or {})
        self.devices: dict[str, DeviceBroker] = {}
        configured = devices or [{
            "device_id": primary_device_id, "type": "oscilloscope", "model": "Keysight DSOX1204G",
            "visa_resource": resource, "enabled": True,
        }]
        for item in configured:
            device_id = str(item["device_id"])
            self.register_device(item, backend=backend, default_resource=resource)
        if primary_device_id not in self.devices:
            raise ValueError(f"Primary device {primary_device_id!r} is missing from the inventory")

    @property
    def source_policy(self) -> dict[str, Any]:
        """Return the shared bench source policy for API, UI, and status views."""
        bench = self.safety_limits.get("bench", {})
        allow_simultaneous = bench.get("allow_simultaneous_sources", False) is True
        return {
            "allow_simultaneous_sources": allow_simultaneous,
            "mode": "multi_source" if allow_simultaneous else "single_source",
            "wiring_description": str(bench.get(
                "wiring_description",
                "Simultaneous source outputs are disabled by the bench policy." if not allow_simultaneous
                else "Simultaneous source outputs are enabled by the bench wiring policy.",
            )),
            "source_ids": ["psu", "fgen", self.primary_device_id],
            "dmm_resistance_requires_all_sources_off": True,
        }

    def register_device(self, config: dict[str, Any], backend: str | None = None,
                        default_resource: str = "") -> DeviceBroker:
        device_id = str(config["device_id"])
        device_type = str(config["type"])
        device = DeviceBroker(
            device_id=device_id,
            type=device_type,
            model=str(config.get("model", device_type)),
            resource=str(config.get("visa_resource") or default_resource),
            enabled=bool(config.get("enabled", True)),
            backend=str(backend or config.get("backend", "sim")),
            safety=deepcopy(config.get("safety_limits", config.get("safety", {}))),
            state=deepcopy(config.get("initial_state") or _initial_device_state(device_type)),
            connected=bool(config.get("enabled", True) and str(backend or config.get("backend", "sim")) == "sim"),
        )
        self.devices[device_id] = device
        return device

    def for_device(self, device_id: str | None = None) -> DeviceBroker:
        key = device_id or self.primary_device_id
        try:
            return self.devices[key]
        except KeyError as exc:
            raise KeyError(f"Unknown instrument device_id: {key}") from exc

    @property
    def resource(self) -> str:
        return self.for_device().resource

    @property
    def lock(self) -> asyncio.Lock:
        return self.for_device().lock

    @property
    def state(self) -> dict[str, Any]:
        return self.for_device().state

    @state.setter
    def state(self, value: dict[str, Any]) -> None:
        self.for_device().state = value

    @property
    def connected(self) -> bool:
        return self.for_device().connected

    @connected.setter
    def connected(self, value: bool) -> None:
        self.for_device().connected = bool(value)

    async def call(self, operation: Callable[[], Awaitable[Any]],
                   patch: Callable[[Any], None] | None = None,
                   device_id: str | None = None) -> Any:
        device = self.for_device(device_id)
        async with device.lock:
            result = await operation()
            if patch:
                patch(result)
            return result

    def snapshot(self) -> dict[str, Any]:
        """Return the historic scope snapshot expected by existing clients."""
        device = self.for_device()
        return {"connected": device.connected, **deepcopy(device.state)}

    def snapshot_devices(self) -> list[dict[str, Any]]:
        return [device.snapshot() for device in self.devices.values()]
