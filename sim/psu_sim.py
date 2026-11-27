"""Deterministic simulator for a single-output Keysight DC supply."""


class SimPowerSupplyDriver:
    def __init__(self) -> None:
        self.voltage_v = 0.0
        self.current_limit_a = 0.0
        self.output_enabled = False

    def identity(self) -> str:
        return "KEYSIGHT TECHNOLOGIES,E36103B,SIMPSU001,SIM-1.0"

    def configure(self, voltage_v: float, current_limit_a: float) -> dict[str, float]:
        self.voltage_v = float(voltage_v)
        self.current_limit_a = float(current_limit_a)
        return {"voltage_v": self.voltage_v, "current_limit_a": self.current_limit_a}

    def set_output(self, enabled: bool) -> dict[str, bool]:
        self.output_enabled = bool(enabled)
        return {"output_enabled": self.output_enabled}

    def measure(self) -> dict[str, float]:
        voltage = self.voltage_v if self.output_enabled else 0.0
        current = min(voltage / 100.0, self.current_limit_a) if self.output_enabled else 0.0
        return {"measured_voltage_v": voltage, "measured_current_a": current}

    def close(self) -> None:
        self.output_enabled = False
