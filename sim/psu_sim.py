"""Deterministic simulator for a single-output Keysight DC supply."""

from .bench_model import BENCH


class SimPowerSupplyDriver:
    def __init__(self) -> None:
        self.voltage_v = 0.0
        self.current_limit_a = 0.0
        self.output_enabled = False
        self.ovp_enabled = True
        self.ovp_level_v = 5.5
        self.ocp_enabled = True
        self.error_active = False
        BENCH.psu = self

    def identity(self) -> str:
        return "KEYSIGHT TECHNOLOGIES,E36103B,SIMPSU001,SIM-1.0"

    def configure(self, voltage_v: float, current_limit_a: float, ovp_enabled: bool = True,
                  ovp_level_v: float = 5.5, ocp_enabled: bool = True) -> dict[str, float | bool]:
        self.voltage_v = float(voltage_v)
        self.current_limit_a = float(current_limit_a)
        self.output_enabled = False
        self.ovp_enabled, self.ovp_level_v, self.ocp_enabled = bool(ovp_enabled), float(ovp_level_v), bool(ocp_enabled)
        return {"voltage_v": self.voltage_v, "current_limit_a": self.current_limit_a,
                "output_enabled": self.output_enabled, **self.settings()}

    def set_output(self, enabled: bool) -> dict[str, bool]:
        self.output_enabled = bool(enabled)
        return {"output_enabled": self.output_enabled}

    def set_voltage(self, voltage_v: float) -> dict[str, float]:
        """Change the setpoint without switching the output (used by sweeps)."""
        self.voltage_v = float(voltage_v)
        return {"voltage_v": self.voltage_v}

    def measure(self) -> dict[str, float | str]:
        if BENCH.active:
            return BENCH.psu_measure(self.voltage_v, self.current_limit_a, self.output_enabled)
        voltage = self.voltage_v if self.output_enabled else 0.0
        current = min(voltage / 100.0, self.current_limit_a) if self.output_enabled else 0.0
        return {"measured_voltage_v": voltage, "measured_current_a": current,
                "power_w": voltage * current,
                "regulation": "CC" if self.output_enabled and current >= self.current_limit_a * 0.99 else "CV"}

    def read_state(self) -> dict[str, float | bool]:
        return {"voltage_v": self.voltage_v, "current_limit_a": self.current_limit_a,
                "output_enabled": self.output_enabled, "error": "+0,No error",
                "error_active": self.error_active, "terminal": "FRONT", "remote": False,
                "locked": False, **self.settings()}

    def settings(self) -> dict[str, float | bool]:
        return {"ovp_enabled": self.ovp_enabled, "ovp_level_v": self.ovp_level_v,
                "ocp_enabled": self.ocp_enabled}

    def configure_protection(self, ovp_enabled: bool, ovp_level_v: float,
                             ocp_enabled: bool) -> dict[str, float | bool]:
        self.ovp_enabled, self.ovp_level_v, self.ocp_enabled = bool(ovp_enabled), float(ovp_level_v), bool(ocp_enabled)
        return self.settings()

    def clear_error(self) -> dict[str, str | bool]:
        self.error_active = False
        return {"error": "+0,No error", "error_active": False}

    def close(self) -> None:
        self.output_enabled = False
