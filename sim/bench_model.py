"""Simulated device under test, wired the way the project plan wires a slot.

Wiring (simulator only):

    function generator CH1 (or scope Gen Out) -> scope CH1 -> DUT IN
    DUT OUT -> scope CH2
    PSU + -> DUT (two-terminal parts), DMM HI across the DUT, all returns to GND

Select the part with the BENCH_SIM_DUT environment variable, or set_dut() in
code. The default, "none", keeps the simulator's original behaviour (no part
connected), so nothing changes unless a part is chosen. "mystery" picks a
random two-terminal part (seed BENCH_SIM_SEED) for Demo A practice.

Every measured value gets 0.5 percent random noise, as the plan asks.

Shared choice: when BENCH_SIM_STATE names a file (the API sets it for the
simulator backend), the chosen part is kept there, so the API process (admin
panel) and the instrument process agree, and a restart keeps the same part
until a new one is chosen. No agent tool reads this file.
"""

from __future__ import annotations

from dataclasses import dataclass
import cmath
import json
import math
import os
from pathlib import Path
import random
import time
from typing import Any, Callable

THERMAL_VOLTAGE_V = 0.025852
NOISE_FRACTION = 0.005


def _exp_diode(saturation_a: float, ideality: float, shift_v: float = 0.0) -> Callable[[float], float]:
    def current(voltage_v: float) -> float:
        exponent = min((voltage_v - shift_v) / (ideality * THERMAL_VOLTAGE_V), 200.0)
        return max(saturation_a * (math.exp(exponent) - (1.0 if shift_v == 0.0 else 0.0)), 0.0)
    return current


def _rc_lowpass(r_ohm: float, c_f: float) -> Callable[[float], complex]:
    return lambda f: 1.0 / (1.0 + 2j * math.pi * f * r_ohm * c_f)


def _rc_lowpass_loaded(r_ohm: float, c_f: float, load_ohm: float) -> Callable[[float], complex]:
    def response(f: float) -> complex:
        z_c = 1.0 / (2j * math.pi * f * c_f)
        z_out = (z_c * load_ohm) / (z_c + load_ohm)
        return z_out / (r_ohm + z_out)
    return response


def _series_rlc_bandpass(l_h: float, c_f: float, r_ohm: float, r_l_ohm: float) -> Callable[[float], complex]:
    def response(f: float) -> complex:
        w = 2 * math.pi * f
        return r_ohm / (r_ohm + r_l_ohm + 1j * w * l_h + 1.0 / (1j * w * c_f))
    return response


@dataclass(frozen=True)
class DeviceModel:
    name: str
    kind: str                                   # "two_terminal" or "two_port"
    description: str
    current: Callable[[float], float] | None = None       # two-terminal I(V), V >= 0
    response: Callable[[float], complex] | None = None    # two-port Vout/Vin
    resistance_ohm: float | None = None                   # what the DMM reads in RES mode


MODELS: dict[str, DeviceModel] = {
    "resistor_1k": DeviceModel("resistor_1k", "two_terminal", "1.00 kilohm resistor",
                               current=lambda v: v / 1000.0, resistance_ohm=1000.0),
    "diode_1n4148": DeviceModel("diode_1n4148", "two_terminal", "1N4148 silicon diode, anode to IN",
                                current=_exp_diode(2.52e-9, 1.752), resistance_ohm=None),
    "led_red": DeviceModel("led_red", "two_terminal", "red LED",
                           current=_exp_diode(7.6e-18, 2.0), resistance_ohm=None),
    "led_blue": DeviceModel("led_blue", "two_terminal", "blue LED",
                            current=_exp_diode(3.2e-22, 2.5), resistance_ohm=None),
    "zener_2v7_reverse": DeviceModel("zener_2v7_reverse", "two_terminal", "2.7 V Zener diode in reverse",
                                     current=_exp_diode(1e-3, 8.0, shift_v=2.7), resistance_ohm=None),
    "open": DeviceModel("open", "two_terminal", "open circuit", current=lambda v: 0.0, resistance_ohm=None),
    "rc_lowpass": DeviceModel("rc_lowpass", "two_port", "RC low-pass, 1.6 kilohm and 100 nF (cutoff 995 Hz)",
                              response=_rc_lowpass(1600.0, 100e-9)),
    "rlc_bandpass": DeviceModel("rlc_bandpass", "two_port",
                                "series RLC band-pass, 10 mH, 100 nF, 100 ohm (peak 5.03 kHz)",
                                response=_series_rlc_bandpass(10e-3, 100e-9, 100.0, 26.0)),
    "rc_fault_cap_open": DeviceModel("rc_fault_cap_open", "two_port", "slot 6 fault F1: capacitor open",
                                     response=lambda f: 1.0 + 0j),
    "rc_fault_r16k": DeviceModel("rc_fault_r16k", "two_port", "slot 6 fault F2: resistor 16 kilohm",
                                 response=_rc_lowpass(16000.0, 100e-9)),
    "rc_fault_c200n": DeviceModel("rc_fault_c200n", "two_port", "slot 6 fault F3: second 100 nF in parallel",
                                  response=_rc_lowpass(1600.0, 200e-9)),
    "rc_fault_load100": DeviceModel("rc_fault_load100", "two_port", "slot 6 fault F4: 100 ohm from OUT to GND",
                                    response=_rc_lowpass_loaded(1600.0, 100e-9, 100.0)),
}
TWO_TERMINAL_MYSTERY = ("resistor_1k", "diode_1n4148", "led_red", "led_blue", "zener_2v7_reverse")
SLOT_PARTS = ("resistor_1k", "diode_1n4148", "led_red", "zener_2v7_reverse", "rlc_bandpass", "rc_lowpass")


def _noisy(value: float, rng: random.Random) -> float:
    return value * (1.0 + rng.gauss(0.0, NOISE_FRACTION)) if value else 0.0


def _state_path() -> Path | None:
    value = os.environ.get("BENCH_SIM_STATE", "").strip()
    return Path(value) if value else None


def read_state() -> dict[str, Any] | None:
    """The shared choice, or None when sharing is off or nothing was chosen yet."""
    path = _state_path()
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and (data.get("part") in MODELS or data.get("part") == "none") else None


class SimBench:
    """Shared state that ties the simulated instruments to one simulated part."""

    def __init__(self, *, matrix=None, direct_bench=None) -> None:
        self.fgen: Any = None
        self.psu: Any = None
        self.scope: Any = None
        self.rng = random.Random(os.environ.get("BENCH_SIM_SEED"))
        self._dut: DeviceModel | None = None
        self._state_mtime: tuple[int, int] | None = None
        self.requested = "none"
        self.matrix = matrix
        self.direct_bench = direct_bench
        if direct_bench is not None:
            return  # Reuse the portal's configured part in direct-wired mode.
        shared = read_state()
        if shared is not None:
            self._load(shared)
        else:
            self.set_dut(os.environ.get("BENCH_SIM_DUT", "none"))

    # -- configuration -----------------------------------------------------
    @property
    def dut(self) -> DeviceModel | None:
        if self.matrix and self.matrix.engaged:
            return MODELS[SLOT_PARTS[self.matrix.slot - 1]] if self.matrix.slot else None
        if self.direct_bench is not None:
            return self.direct_bench.dut
        path = _state_path()
        if path is not None:
            try:
                info = path.stat()
                mtime = (info.st_ino, info.st_mtime_ns)   # every save is a new file (new inode)
            except OSError:
                mtime = None
            if mtime is not None and mtime != self._state_mtime:
                shared = read_state()
                if shared is not None:
                    self._load(shared)
                self._state_mtime = mtime
        return self._dut

    def _load(self, shared: dict[str, Any]) -> None:
        part = shared.get("part")
        self._dut = MODELS.get(part) if part != "none" else None
        self.requested = str(shared.get("requested") or part)

    def set_dut(self, name: str | None) -> DeviceModel | None:
        key = (name or "none").strip().lower()
        if key in {"", "none"}:
            chosen = None
        elif key == "mystery":
            chosen = MODELS[self.rng.choice(TWO_TERMINAL_MYSTERY)]
        elif key in MODELS:
            chosen = MODELS[key]
        else:
            raise ValueError(f"Unknown simulated part {name!r}; choose one of {sorted(MODELS)} or 'mystery'")
        self._dut, self.requested = chosen, key or "none"
        path = _state_path()
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(self.describe(refresh=False)), encoding="utf-8")
            temporary.replace(path)
            info = path.stat()
            self._state_mtime = (info.st_ino, info.st_mtime_ns)
        return chosen

    def describe(self, refresh: bool = True) -> dict[str, Any]:
        part = self.dut if refresh else self._dut   # refresh: pick up a choice made by the other process
        return {"part": part.name if part else "none", "requested": self.requested,
                "kind": part.kind if part else "none",
                "description": part.description if part else "nothing connected", "set_at": time.time()}

    @property
    def active(self) -> bool:
        return bool(self.matrix and self.matrix.engaged) or self.dut is not None


    # -- AC path -----------------------------------------------------------
    def stimulus(self) -> dict[str, Any] | None:
        """The AC source driving the IN node: generator CH1, else the scope Gen Out."""
        if self.matrix and self.matrix.engaged and self.matrix.source != "fgen":
            return None
        if self.fgen is not None:
            channel = self.fgen.channels.get(1, {})
            if channel.get("channel_output_enabled"):
                return {"function": channel["function"], "freq_hz": float(channel["freq_hz"]),
                        "vpp": float(channel["vpp"]), "offset_v": float(channel["offset_v"])}
        if self.scope is not None and self.scope.wgen.get("enabled"):
            wgen = self.scope.wgen
            return {"function": wgen["function"], "freq_hz": float(wgen["freq_hz"]),
                    "vpp": float(wgen["vpp"]), "offset_v": float(wgen["offset_v"])}
        return None

    def transfer(self, freq_hz: float) -> complex:
        if self.dut is None or self.dut.kind != "two_port" or self.dut.response is None:
            return 0j
        return self.dut.response(max(freq_hz, 1e-6))

    def channel_signal(self, channel: int) -> dict[str, Any] | None:
        """Amplitude, offset, frequency and phase seen on a scope channel, or None."""
        stim = self.stimulus()
        if stim is None or channel not in (1, 2):
            return None
        if channel == 1:
            return {**stim, "phase_deg": 0.0}
        gain = self.transfer(stim["freq_hz"])
        return {**stim, "vpp": stim["vpp"] * abs(gain), "offset_v": stim["offset_v"] * abs(self.transfer(1e-3)),
                "phase_deg": math.degrees(cmath.phase(gain)) if gain else 0.0}

    def measure_scope(self, channel: int, quantity: str) -> float | None:
        signal = self.channel_signal(channel)
        if quantity == "phase":
            two = self.channel_signal(2)
            if two is None or two["vpp"] < 1e-3:
                return None
            return two["phase_deg"] + self.rng.gauss(0.0, 0.3)
        if signal is None:
            return None
        vpp, offset, freq = signal["vpp"], signal["offset_v"], signal["freq_hz"]
        if vpp < 1e-3 and quantity in {"frequency", "period", "duty_cycle"}:
            return None
        shape = {"SIN": 1 / math.sqrt(8.0), "SQU": 0.5, "RAMP": 1 / math.sqrt(12.0)}.get(signal["function"], 0.0)
        nominal = {
            "vpp": vpp, "vrms": math.sqrt(offset ** 2 + (vpp * shape) ** 2), "mean": offset,
            "max": offset + vpp / 2, "min": offset - vpp / 2, "frequency": freq,
            "period": 1.0 / freq if freq else None, "duty_cycle": 50.0, "rise_time": 3.5e-9,
        }.get(quantity)
        return None if nominal is None else _noisy(nominal, self.rng)

    # -- DC path -----------------------------------------------------------
    def psu_operating_point(self, set_v: float, limit_a: float, enabled: bool) -> tuple[float, float, str]:
        """Terminal voltage, current and regulation mode of the PSU into the part."""
        if not enabled:
            return 0.0, 0.0, "CV"
        if self.matrix and self.matrix.engaged and self.matrix.source != "psu":
            return set_v, 0.0, "CV"
        if self.dut is None or self.dut.kind != "two_terminal" or self.dut.current is None:
            return set_v, 0.0, "CV"
        current = self.dut.current
        if current(set_v) <= limit_a:
            return set_v, current(set_v), "CV"
        low, high = 0.0, set_v                  # constant current: find V where I(V) = limit
        for _ in range(80):
            mid = (low + high) / 2
            low, high = (mid, high) if current(mid) < limit_a else (low, mid)
        return low, limit_a, "CC"

    def psu_measure(self, set_v: float, limit_a: float, enabled: bool) -> dict[str, Any]:
        voltage, current, mode = self.psu_operating_point(set_v, limit_a, enabled)
        voltage, current = _noisy(voltage, self.rng), _noisy(current, self.rng)
        return {"measured_voltage_v": voltage, "measured_current_a": current,
                "power_w": voltage * current, "regulation": mode}

    def dmm_value(self, function: str) -> float | None:
        if self.matrix and self.matrix.engaged:
            if not self.matrix.meter or not self.matrix.slot:
                return None
            if function == "DCV" and (self.matrix.source != "psu" or self.matrix.meter != "IN"):
                return 0.0
        if function == "RES":
            if self.psu is not None and self.psu.output_enabled:
                return None            # never trust ohms on a powered part
            if self.dut is None or self.dut.kind != "two_terminal":
                return None
            return None if self.dut.resistance_ohm is None else _noisy(self.dut.resistance_ohm, self.rng)
        if self.psu is None:
            return 0.0
        voltage, _current, _mode = self.psu_operating_point(self.psu.voltage_v, self.psu.current_limit_a,
                                                            self.psu.output_enabled)
        return _noisy(voltage, self.rng)


def part_choices() -> list[dict[str, str]]:
    """Parts an admin can put on the simulated bench."""
    return ([{"name": "mystery", "description": "random two-terminal part, hidden"},
             {"name": "none", "description": "nothing connected"}]
            + [{"name": model.name, "description": model.description} for model in MODELS.values()])

BENCH = SimBench()
