"""Deterministic simulator for a Keysight 34461A digital multimeter."""


class SimDigitalMultimeterDriver:
    _values = {"DCV": (1.2345, "V"), "ACV": (0.7071, "V"), "DCI": (0.0123, "A"), "RES": (1000.0, "ohm")}

    def __init__(self) -> None:
        self.function = "DCV"

    def identity(self) -> str:
        return "KEYSIGHT TECHNOLOGIES,34461A,SIMDMM001,SIM-1.0"

    def configure(self, function: str) -> dict[str, str]:
        normalized = function.upper()
        if normalized not in self._values:
            raise ValueError(f"Unsupported DMM function: {function}")
        self.function = normalized
        return {"function": normalized, "unit": self._values[normalized][1]}

    def read(self) -> dict[str, float | str]:
        value, unit = self._values[self.function]
        return {"function": self.function, "value": value, "unit": unit}

    def close(self) -> None:
        pass
