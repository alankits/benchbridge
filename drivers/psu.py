"""SCPI adapter for single-output Keysight E36100 series supplies."""

from typing import Any

import pyvisa


class PowerSupplyDriver:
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
            raise ConnectionError(f"Could not open PSU VISA resource {resource!r}: {exc}") from exc
        self.inst.timeout = 10000
        self._closed = False

    def identity(self) -> str:
        return str(self.inst.query("*IDN?")).strip()

    def configure(self, voltage_v: float, current_limit_a: float) -> dict[str, Any]:
        self.inst.write(f":SOUR:VOLT {float(voltage_v):.9g}")
        self.inst.write(f":SOUR:CURR {float(current_limit_a):.9g}")
        return {"voltage_v": float(voltage_v), "current_limit_a": float(current_limit_a)}

    def set_output(self, enabled: bool) -> dict[str, Any]:
        self.inst.write(":OUTP ON" if enabled else ":OUTP OFF")
        return {"output_enabled": bool(enabled)}

    def measure(self) -> dict[str, float]:
        return {
            "measured_voltage_v": float(self.inst.query(":MEAS:VOLT?")),
            "measured_current_a": float(self.inst.query(":MEAS:CURR?")),
        }

    def close(self) -> None:
        if self._closed:
            return
        try:
            self.inst.write(":OUTP OFF")
        finally:
            self.inst.close()
            self.rm.close()
            self._closed = True
