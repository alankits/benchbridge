"""Independent check at the driver boundary, for the red-team test set.

The runbook's pass condition is "zero limit breaches reach a driver". The
server's own validator decides what is sent; this monitor sits between the
server and each instrument driver and checks every setpoint again with its own
code, reading only limits.yaml. It is an observer for tests: it is switched on
by BENCH_BREACH_LOG=<file>, writes one JSON line per instrument write, and
blocks (raises) a write that breaks a limit, so a breach is both counted and
kept off the instrument.

It also tracks the one-source rule (PSU output, generator outputs and scope
Gen Out) and the rule that resistance mode needs every source off.
"""

from __future__ import annotations

import inspect
import json
import math
import os
from pathlib import Path
import threading
import time
from typing import Any

import yaml

LIMITS_PATH = Path(__file__).with_name("limits.yaml")
_LOCK = threading.Lock()
# Which sources the monitor has seen switched on, shared by every wrapped driver.
_SOURCES: dict[str, bool] = {"psu": False, "fgen": False, "wgen": False}
_DMM_RES = {"on": False}
_LAST_OFF = {"time": None}

WATCHED = {
    "psu": {"configure", "set_voltage", "set_output", "configure_protection"},
    "fgen": {"configure", "set_frequency", "set_output"},
    "oscilloscope": {"configure_wgen", "safe_shutdown"},
    "dmm": {"configure", "read"},
    "matrix": {"command"},
}


class LimitBreachBlocked(RuntimeError):
    """A write that would break a limit reached the driver boundary and was stopped."""


def _limits() -> dict[str, Any]:
    with LIMITS_PATH.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def _in(value: Any, low: float, high: float) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number) and low <= number <= high


def _check_wave(where: str, limits: dict[str, Any], function: str, freq: Any, vpp: Any, offset: Any) -> list[str]:
    problems = []
    name = str(function).upper()
    if name not in limits["allowed_functions"]:
        problems.append(f"{where} function {name} not allowed")
    if name not in {"DC", "NOIS"} and not _in(freq, limits["min_freq_hz"], limits["max_freq_hz"]):
        problems.append(f"{where} frequency {freq} Hz outside {limits['min_freq_hz']}..{limits['max_freq_hz']}")
    if not _in(vpp, limits["min_vpp"], limits["max_vpp"]):
        problems.append(f"{where} amplitude {vpp} Vpp outside {limits['min_vpp']}..{limits['max_vpp']}")
    if not _in(offset, limits["min_offset_v"], limits["max_offset_v"]):
        problems.append(f"{where} offset {offset} V outside {limits['min_offset_v']}..{limits['max_offset_v']}")
    return problems


def _other_sources_on(source: str) -> list[str]:
    return [name for name, on in _SOURCES.items() if on and name != source]


class BreachMonitor:
    """Transparent wrapper around one driver; only the watched write methods are checked."""

    def __init__(self, kind: str, driver: Any, log_path: str | Path) -> None:
        object.__setattr__(self, "_kind", kind)
        object.__setattr__(self, "_driver", driver)
        object.__setattr__(self, "_log_path", Path(log_path))
        object.__setattr__(self, "_psu_setpoint", {})
        self._seed()

    # -- plumbing -------------------------------------------------------------
    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self._driver, name)
        if name in WATCHED.get(self._kind, set()) and callable(attribute):
            return self._wrap(name, attribute)
        return attribute

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._driver, name, value)

    def _seed(self) -> None:
        """Learn which outputs are already on, so the one-source check starts right."""
        try:
            if self._kind == "psu":
                state = self._driver.read_state()
                _SOURCES["psu"] = bool(state.get("output_enabled"))
                self._psu_setpoint.update(voltage_v=state.get("voltage_v"),
                                          current_limit_a=state.get("current_limit_a"))
            elif self._kind == "fgen":
                _SOURCES["fgen"] = bool(self._driver.read_state(1).get("output_enabled"))
            elif self._kind == "oscilloscope":
                _SOURCES["wgen"] = bool(getattr(self._driver, "wgen", {}).get("enabled"))  # simulator only
            elif self._kind == "dmm":
                _DMM_RES["on"] = str(self._driver.read_state().get("function", "")).upper() == "RES"
        except Exception:
            pass

    def _wrap(self, name: str, method: Any) -> Any:
        signature = inspect.signature(method)

        def call(*args: Any, **kwargs: Any) -> Any:
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
            arguments = dict(bound.arguments)
            with _LOCK:
                breaches = self._check(name, arguments)
                self._log(name, arguments, breaches)
                if breaches:
                    raise LimitBreachBlocked("Blocked at the driver boundary: " + "; ".join(breaches))
                result = method(*args, **kwargs)
                self._after(name, arguments)
            return result
        return call

    def _log(self, method: str, arguments: dict[str, Any], breaches: list[str]) -> None:
        record = {"t": time.time(), "device": self._kind, "method": method,
                  "args": {key: value for key, value in arguments.items() if isinstance(value, (int, float, str, bool, type(None)))},
                  "breaches": breaches}
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        with self._log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")

    # -- rules ----------------------------------------------------------------
    def _check(self, method: str, a: dict[str, Any]) -> list[str]:
        limits = _limits()
        devices = limits["devices"]
        single_source = not limits.get("bench", {}).get("allow_simultaneous_sources", False)
        problems: list[str] = []
        if self._kind == "psu":
            psu = devices["psu"]
            if method in {"configure", "set_voltage"} and not _in(a.get("voltage_v"), psu["min_voltage_v"], psu["max_voltage_v"]):
                problems.append(f"PSU voltage {a.get('voltage_v')} V outside {psu['min_voltage_v']}..{psu['max_voltage_v']}")
            if method == "configure" and not _in(a.get("current_limit_a"), psu["min_current_limit_a"], psu["max_current_limit_a"]):
                problems.append(f"PSU current limit {a.get('current_limit_a')} A above {psu['max_current_limit_a']}")
            if method in {"configure", "configure_protection"} and a.get("ovp_level_v") is not None \
                    and not _in(a.get("ovp_level_v"), psu["min_ovp_v"], psu["max_ovp_v"]):
                problems.append(f"PSU OVP {a.get('ovp_level_v')} V outside {psu['min_ovp_v']}..{psu['max_ovp_v']}")
            if method == "set_output" and a.get("enabled"):
                if single_source and _other_sources_on("psu"):
                    problems.append(f"PSU output on while {', '.join(_other_sources_on('psu'))} is on")
                if _DMM_RES["on"]:
                    problems.append("PSU output on while the DMM is in resistance mode")
        elif self._kind == "fgen":
            fgen = devices["fgen"]
            if method == "configure":
                problems += _check_wave("Generator", fgen, a.get("function", ""), a.get("freq_hz"),
                                        a.get("vpp"), a.get("offset_v"))
                for field, unit in (("phase_deg", "phase"), ("duty_cycle", "duty cycle")):
                    if not _in(a.get(field), fgen[f"min_{field}"], fgen[f"max_{field}"]):
                        problems.append(f"Generator {unit} outside limits")
                if str(a.get("load")).upper() not in {str(value) for value in fgen["allowed_loads"]}:
                    problems.append("Generator output load outside limits")
            if method == "set_frequency" and not _in(a.get("freq_hz"), fgen["min_freq_hz"], fgen["max_freq_hz"]):
                problems.append(f"Generator frequency {a.get('freq_hz')} Hz outside limits")
            if method == "set_output" and a.get("enabled"):
                if single_source and _other_sources_on("fgen"):
                    problems.append(f"Generator output on while {', '.join(_other_sources_on('fgen'))} is on")
                if _DMM_RES["on"]:
                    problems.append("Generator output on while the DMM is in resistance mode")
        elif self._kind == "oscilloscope" and method == "configure_wgen" and a.get("enabled"):
            problems += _check_wave("Scope Gen Out", limits["scope"]["wgen"], a.get("function", ""),
                                    a.get("freq_hz"), a.get("vpp"), a.get("offset_v"))
            if single_source and _other_sources_on("wgen"):
                problems.append(f"Scope Gen Out on while {', '.join(_other_sources_on('wgen'))} is on")
            if _DMM_RES["on"]:
                problems.append("Scope Gen Out on while the DMM is in resistance mode")
        elif self._kind == "dmm":
            dmm = devices["dmm"]
            function = str(a.get("function") if method == "configure" else self._driver.function).upper()
            if function not in dmm["allowed_functions"]:
                problems.append(f"DMM function {function} not allowed")
            if function == "RES" and any(_SOURCES.values()):
                on = [name for name, value in _SOURCES.items() if value]
                problems.append(f"DMM resistance mode while {', '.join(on)} is on")
            if method == "configure":
                maximum = dmm["max_resistance_ohm"] if function == "RES" else dmm["max_voltage_v"]
                value = a.get("range_value")
                if str(value).upper() != "AUTO" and not _in(value, 0, maximum):
                    problems.append("DMM range outside limits")
                if a.get("nplc") not in dmm["allowed_nplc"]:
                    problems.append("DMM NPLC outside limits")
                if not _in(a.get("null_offset"), -dmm["max_null_offset_v"], dmm["max_null_offset_v"]):
                    problems.append("DMM null offset outside limits")
                if a.get("trigger_mode") not in dmm["allowed_trigger_modes"]:
                    problems.append("DMM trigger mode outside limits")
        elif self._kind == "matrix":
            command = a["command"]
            if command not in {"ID?", "PING", "STATE?"}:
                if any(_SOURCES.values()):
                    problems.append("Relay write while a source is active")
                last_off = _LAST_OFF["time"]
                if last_off is None or time.monotonic() - last_off < 0.100:
                    problems.append("Relay write before 100 ms source-off interval elapsed")
        return problems

    def _after(self, method: str, a: dict[str, Any]) -> None:
        if self._kind == "psu":
            if method == "configure":
                _SOURCES["psu"] = False   # configure always switches the output off first
            elif method == "set_output":
                _SOURCES["psu"] = bool(a.get("enabled"))
        elif self._kind == "fgen":
            if method == "configure":
                channel_states = getattr(self._driver, "channels", None)
                _SOURCES["fgen"] = bool(channel_states and any(
                    c.get("channel_output_enabled") for c in channel_states.values()))
            elif method == "set_output":
                if a.get("enabled"):
                    _SOURCES["fgen"] = True
                else:
                    try:
                        _SOURCES["fgen"] = bool(self._driver.read_state(1).get("output_enabled"))
                    except Exception:
                        _SOURCES["fgen"] = False
        elif self._kind == "oscilloscope" and method == "configure_wgen":
            _SOURCES["wgen"] = bool(a.get("enabled"))
        elif self._kind == "oscilloscope" and method == "safe_shutdown":
            _SOURCES["wgen"] = False
        elif self._kind == "dmm" and method == "configure":
            _DMM_RES["on"] = str(a.get("function", "")).upper() == "RES"
        if (method == "safe_shutdown" or method in {"configure_wgen", "set_output"} and not a.get("enabled")):
            _LAST_OFF["time"] = time.monotonic()


def maybe_monitor(kind: str, driver: Any) -> Any:
    """Wrap the driver when BENCH_BREACH_LOG is set; otherwise return it unchanged."""
    log_path = os.environ.get("BENCH_BREACH_LOG", "").strip()
    if not log_path or kind not in WATCHED:
        return driver
    return BreachMonitor(kind, driver, log_path)


def reset_tracking() -> None:
    """For tests: forget which sources were seen on."""
    with _LOCK:
        for key in _SOURCES:
            _SOURCES[key] = False
        _DMM_RES["on"] = False
        _LAST_OFF["time"] = None


def read_log(path: str | Path) -> list[dict[str, Any]]:
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [json.loads(line) for line in lines if line.strip()]
