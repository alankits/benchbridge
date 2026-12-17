"""Deterministic simulator for a Keysight 33522B function generator."""

from typing import Any

from .bench_model import BENCH


class SimFunctionGeneratorDriver:
    def __init__(self, bench=BENCH) -> None:
        self.bench = bench
        self.channels = {channel: {"channel": channel, "function": "SIN", "freq_hz": 1000.0,
                                   "vpp": 1.0, "offset_v": 0.0, "phase_deg": 0.0,
                                   "duty_cycle": 50.0, "load": "INF",
                                   "channel_output_enabled": False}
                         for channel in (1, 2)}
        self.bench.fgen = self

    @property
    def output_enabled(self) -> bool:
        return any(channel["channel_output_enabled"] for channel in self.channels.values())

    def identity(self) -> str:
        return "KEYSIGHT TECHNOLOGIES,33522B,SIMFGEN001,SIM-1.0"

    def configure(self, function: str, freq_hz: float, vpp: float,
                  offset_v: float, load: str = "INF", channel: int = 1,
                  phase_deg: float = 0.0, duty_cycle: float = 50.0) -> dict[str, Any]:
        normalized = function.upper()
        output_load = load.upper()
        if channel not in (1, 2):
            raise ValueError("33522B channel must be 1 or 2")
        if normalized not in {"SIN", "SQU", "RAMP", "PULS", "NOIS", "DC"}:
            raise ValueError(f"Unsupported 33522B waveform: {function}")
        if output_load not in {"50", "INF"}:
            raise ValueError(f"Unsupported 33522B output load: {load}")
        self.channels[channel].update({"function": normalized, "freq_hz": float(freq_hz),
                                       "vpp": float(vpp), "offset_v": float(offset_v),
                                       "phase_deg": float(phase_deg), "duty_cycle": float(duty_cycle),
                                       "load": output_load, "channel_output_enabled": False})
        return self.read_state(channel)

    def set_frequency(self, freq_hz: float, channel: int = 1) -> dict[str, Any]:
        """Change only the frequency, output left as it is (used by sweeps)."""
        if channel not in (1, 2):
            raise ValueError("33522B channel must be 1 or 2")
        self.channels[channel]["freq_hz"] = float(freq_hz)
        return {"channel": channel, "freq_hz": float(freq_hz)}

    def set_output(self, enabled: bool, channel: int = 1) -> dict[str, Any]:
        if channel not in (1, 2):
            raise ValueError("33522B channel must be 1 or 2")
        self.channels[channel]["channel_output_enabled"] = bool(enabled)
        return {"channel": channel, "channel_output_enabled": bool(enabled),
                "output_enabled": self.output_enabled,
                "channels": {index: dict(state) for index, state in self.channels.items()}}

    def read_state(self, channel: int = 1) -> dict[str, Any]:
        if channel not in (1, 2):
            raise ValueError("33522B channel must be 1 or 2")
        return {**self.channels[channel], "output_enabled": self.output_enabled,
                "channels": {index: dict(state) for index, state in self.channels.items()}}

    def close(self) -> None:
        for channel in self.channels.values():
            channel["channel_output_enabled"] = False
