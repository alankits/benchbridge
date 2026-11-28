"""SCPI adapter for Keysight Truevolt 34461A digital multimeters."""

from typing import Any
import math

import pyvisa


class DigitalMultimeterDriver:
    _commands = {"DCV": ":CONF:VOLT:DC", "ACV": ":CONF:VOLT:AC", "DCI": ":CONF:CURR:DC", "RES": ":CONF:RES"}
    _units = {"DCV": "V", "ACV": "V", "DCI": "A", "RES": "ohm"}

    def __init__(self, resource: str) -> None:
        self.resource = resource
        self.rm: Any = pyvisa.ResourceManager("@py")
        try:
            self.inst: Any = self.rm.open_resource(resource)
        except Exception as exc:
            try:
                self.rm.close()
            except Exception:
                pass
            raise ConnectionError(f"Could not open DMM VISA resource {resource!r}: {exc}") from exc
        self.inst.timeout = 10000
        self.function = "DCV"
        self._closed = False

    def identity(self) -> str:
        return str(self.inst.query("*IDN?")).strip()

    def configure(self, function: str) -> dict[str, str]:
        normalized = function.upper()
        if normalized not in self._commands:
            raise ValueError(f"Unsupported DMM function: {function}")
        self.inst.write(self._commands[normalized])
        self.function = normalized
        return {"function": normalized, "unit": self._units[normalized]}

    def read(self) -> dict[str, Any]:
        value = float(self.inst.query(":READ?"))
        if value >= 1e30 or not math.isfinite(value):
            value = None
        return {"function": self.function, "value": value, "unit": self._units[self.function]}

    def close(self) -> None:
        if self._closed:
            return
        self.inst.close()
        self.rm.close()
        self._closed = True
