"""Deterministic simulator for a Keysight 34461A digital multimeter."""

from .bench_model import BENCH


class SimDigitalMultimeterDriver:
    _values = {"DCV": (1.2345, "V"), "RES": (1000.0, "ohm")}

    def __init__(self, bench=BENCH) -> None:
        self.bench = bench
        self.function = "DCV"
        self._last_value = None
        self.settings = {"range": "AUTO", "nplc": 1.0, "auto_zero": True,
                         "null_enabled": False, "null_offset": 0.0, "trigger_mode": "AUTO"}

    def identity(self) -> str:
        return "KEYSIGHT TECHNOLOGIES,34461A,SIMDMM001,SIM-1.0"

    def configure(self, function: str, range_value: str | float = "AUTO", nplc: float = 1.0,
                  auto_zero: bool = True, null_enabled: bool = False, null_offset: float = 0.0,
                  trigger_mode: str = "AUTO") -> dict[str, str | float | bool]:
        normalized = function.upper()
        if normalized not in self._values:
            raise ValueError(f"Unsupported DMM function: {function}")
        self.function = normalized
        self.settings = {"range": "AUTO" if str(range_value).upper() == "AUTO" else float(range_value),
                         "nplc": float(nplc), "auto_zero": bool(auto_zero),
                         "null_enabled": bool(null_enabled), "null_offset": float(null_offset),
                         "trigger_mode": trigger_mode}
        return {"function": normalized, "unit": self._values[normalized][1], **self.settings}

    def read(self) -> dict[str, float | str]:
        if self.settings["trigger_mode"] == "HOLD":
            return {"function": self.function, "value": self._last_value,
                    "unit": self._values[self.function][1], **self.settings}
        value, unit = self._values[self.function]
        if self.bench.active:
            value = self.bench.dmm_value(self.function)
            if value is None:  # open circuit or overload
                self._last_value = None
                return {"function": self.function, "value": None, "overload": True, "unit": unit, **self.settings}
        measured = value - self.settings["null_offset"] if self.settings["null_enabled"] else value
        self._last_value = measured
        return {"function": self.function, "value": measured, "unit": unit, **self.settings}

    def read_state(self) -> dict[str, str | float | bool]:
        return {"function": self.function, "unit": self._values[self.function][1], **self.settings}

    def close(self) -> None:
        pass
