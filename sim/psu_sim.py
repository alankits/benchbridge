"""Deterministic simulator for a single-output Keysight DC supply.

With a simulated part on the bench (sim/bench_model.py) it also behaves like the
real E36103B protections: over-current protection (OCP, when enabled) trips when
the part pulls the output into the current limit, over-voltage protection (OVP)
trips above its level, a trip switches the output off and stays latched until
clear_error(), and switching on while latched is refused with the same message
as the real driver. With no part chosen ("none") nothing trips, as before.
"""

from .bench_model import BENCH


class SimPowerSupplyDriver:
    def __init__(self, bench=BENCH) -> None:
        self.bench = bench
        self.voltage_v = 0.0
        self.current_limit_a = 0.0
        self.output_enabled = False
        self.ovp_enabled = True
        self.ovp_level_v = 5.5
        self.ocp_enabled = False   # as the real bench after startup (limits.yaml ocp_enabled_default)
        self.error_active = False
        self.tripped: list[str] = []        # latched protections: "over-voltage", "over-current"
        self.bench.psu = self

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

    def _check_protection(self) -> None:
        """Latch a trip, like the real supply, when the present operating point violates a protection."""
        if not (self.output_enabled and self.bench.active):
            return
        _voltage, _current, mode = self.bench.psu_operating_point(self.voltage_v, self.current_limit_a, True)
        trips = []
        if self.ovp_enabled and self.voltage_v > self.ovp_level_v:
            trips.append("over-voltage")
        if self.ocp_enabled and mode == "CC":
            trips.append("over-current")
        if trips:
            self.output_enabled = False
            self.error_active = True
            self.tripped = sorted(set(self.tripped) | set(trips))

    def protection_tripped(self) -> list[str]:
        """Which latched protections (OVP, OCP) currently block the output."""
        return list(self.tripped)

    def set_output(self, enabled: bool) -> dict[str, bool]:
        if enabled and self.tripped:
            raise RuntimeError(
                f"PSU {' and '.join(self.tripped)} protection has tripped and is latched, so the output cannot be "
                "switched on. Check the circuit, then clear it with Clear protection in the portal "
                "(POST /api/v1/psu/psu/clear-error) and try again.")
        self.output_enabled = bool(enabled)
        if enabled:
            self._check_protection()
            if not self.output_enabled:
                raise RuntimeError(
                    f"PSU output switched off again right after switching on: {' and '.join(self.tripped)} "
                    "protection tripped and is latched. Check the circuit, then clear it with Clear protection "
                    "in the portal (POST /api/v1/psu/psu/clear-error) and try again.")
        return {"output_enabled": self.output_enabled}

    def set_voltage(self, voltage_v: float) -> dict[str, float]:
        """Change the setpoint without switching the output (used by sweeps)."""
        self.voltage_v = float(voltage_v)
        self._check_protection()          # a trip here switches the output off silently, as on the real supply
        return {"voltage_v": self.voltage_v}

    def measure(self) -> dict[str, float | str]:
        self._check_protection()
        if self.bench.active:
            return self.bench.psu_measure(self.voltage_v, self.current_limit_a, self.output_enabled)
        voltage = self.voltage_v if self.output_enabled else 0.0
        current = min(voltage / 100.0, self.current_limit_a) if self.output_enabled else 0.0
        return {"measured_voltage_v": voltage, "measured_current_a": current,
                "power_w": voltage * current,
                "regulation": "CC" if self.output_enabled and current >= self.current_limit_a * 0.99 else "CV"}

    def read_state(self) -> dict[str, float | bool]:
        return {"voltage_v": self.voltage_v, "current_limit_a": self.current_limit_a,
                "output_enabled": self.output_enabled,
                "error": ("protection tripped: " + ", ".join(self.tripped)) if self.tripped
                else "+0,No error",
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
        self.tripped = []
        return {"error": "+0,No error", "error_active": False}

    def close(self) -> None:
        self.output_enabled = False
