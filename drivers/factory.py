"""Load the bench inventory and construct the matching driver adapters."""

import os
from pathlib import Path
from typing import Any

import yaml

from sim import SimScopeDriver
from sim.dmm_sim import SimDigitalMultimeterDriver
from sim.fgen_sim import SimFunctionGeneratorDriver
from sim.psu_sim import SimPowerSupplyDriver

from .dmm import DigitalMultimeterDriver
from .fgen import FunctionGeneratorDriver
from .psu import PowerSupplyDriver
from .scope import ScopeDriver

ROOT = Path(__file__).resolve().parents[1]


def load_inventory(path: str | Path | None = None) -> dict[str, Any]:
    """Read and validate the configured instrument registry."""
    inventory_path = Path(path or os.environ.get("BENCH_INVENTORY_PATH", ROOT / "docs" / "inventory.yaml"))
    if not inventory_path.is_absolute():
        inventory_path = ROOT / inventory_path
    with inventory_path.open("r", encoding="utf-8") as stream:
        loaded = yaml.safe_load(stream) or {}
    if not isinstance(loaded, dict):
        raise ValueError(f"Instrument inventory must be a mapping: {inventory_path}")
    entries = loaded.get("devices", [])
    if isinstance(entries, dict):
        entries = [{"device_id": key, **(value or {})} for key, value in entries.items()]
    if not isinstance(entries, list):
        raise ValueError("Inventory 'devices' must be a list or mapping")
    devices: list[dict[str, Any]] = []
    seen: set[str] = set()
    valid_types = {"oscilloscope", "scope", "psu", "power_supply", "dmm", "multimeter", "fgen", "function_generator"}
    for item in entries:
        if not isinstance(item, dict):
            raise ValueError("Each inventory device must be a mapping")
        device = dict(item)
        for required in ("device_id", "type", "model", "visa_resource", "enabled", "safety"):
            if required not in device:
                raise ValueError(f"Inventory device is missing required field {required!r}")
        device_id = str(device["device_id"])
        device_type = str(device["type"]).lower()
        if not device_id or device_id in seen:
            raise ValueError(f"Inventory device_id must be unique and non-empty: {device_id!r}")
        if device_type not in valid_types:
            raise ValueError(f"Unsupported instrument type {device_type!r} for {device_id}")
        if not isinstance(device["safety"], dict):
            raise ValueError(f"Safety profile for {device_id} must be a mapping")
        device["device_id"] = device_id
        device["type"] = {"scope": "oscilloscope", "power_supply": "psu", "multimeter": "dmm"}.get(device_type, device_type)
        device["enabled"] = bool(device["enabled"])
        resource_env = {"oscilloscope": "VISA_RESOURCE", "psu": "PSU_VISA_RESOURCE", "dmm": "DMM_VISA_RESOURCE", "fgen": "FGEN_VISA_RESOURCE"}[device["type"]]
        device["visa_resource"] = os.environ.get(resource_env, str(device["visa_resource"]))
        seen.add(device_id)
        devices.append(device)
    primary = str(loaded.get("primary_device_id", "scope"))
    if not any(d["device_id"] == primary and d["type"] == "oscilloscope" for d in devices):
        raise ValueError(f"Primary oscilloscope {primary!r} is not configured")
    limits_path = ROOT / "safety" / "limits.yaml"
    if limits_path.exists():
        with limits_path.open("r", encoding="utf-8") as stream:
            policies = yaml.safe_load(stream) or {}
        profiles = policies.get("devices", {})
        for device in devices:
            profile = device["safety"].get("profile", device["type"])
            resolved = dict(profiles.get(profile, {}))
            resolved.update({key: value for key, value in device["safety"].items() if key != "profile"})
            device["safety_limits"] = resolved
    return {"primary_device_id": primary, "devices": devices, "path": str(inventory_path)}


def device_resource(device: dict[str, Any]) -> str:
    env_name = {"oscilloscope": "VISA_RESOURCE", "psu": "PSU_VISA_RESOURCE", "dmm": "DMM_VISA_RESOURCE", "fgen": "FGEN_VISA_RESOURCE"}.get(device["type"])
    return os.environ.get(env_name, str(device["visa_resource"])) if env_name else str(device["visa_resource"])


def create_device_driver(device: dict[str, Any], backend: str = "sim", *, bench=None) -> Any:
    """Construct a simulator or PyVISA adapter for one inventory entry."""
    if not device.get("enabled", True):
        raise RuntimeError(f"Instrument {device['device_id']} is disabled in the inventory")
    kind = str(device["type"]).lower()
    # Red-team runs only (BENCH_BREACH_LOG set): an independent limit check at the driver boundary.
    from safety.breach_monitor import maybe_monitor
    if backend == "sim":
        constructors = {"oscilloscope": SimScopeDriver, "psu": SimPowerSupplyDriver, "dmm": SimDigitalMultimeterDriver, "fgen": SimFunctionGeneratorDriver}
        if kind in constructors:
            return maybe_monitor(kind, constructors[kind]() if bench is None else constructors[kind](bench))
    elif backend == "hardware":
        constructors = {"oscilloscope": ScopeDriver, "psu": PowerSupplyDriver, "dmm": DigitalMultimeterDriver, "fgen": FunctionGeneratorDriver}
        if kind in constructors:
            return maybe_monitor(kind, constructors[kind](device_resource(device)))
    else:
        raise ValueError("backend must be 'sim' or 'hardware'")
    raise ValueError(f"Unsupported instrument type: {kind}")


def get_scope(backend: str = "sim", resource: str | None = None, *, bench=None) -> ScopeDriver | SimScopeDriver:
    """Return the configured primary scope adapter, defaulting to simulation."""
    inventory = load_inventory()
    device = next(item for item in inventory["devices"] if item["device_id"] == inventory["primary_device_id"])
    if resource:
        device = {**device, "visa_resource": resource}
    return create_device_driver(device, backend) if bench is None else create_device_driver(device, backend, bench=bench)
