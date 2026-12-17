"""SCPI adapter for single-output Keysight E36100 series supplies."""

import time
from typing import Any

import pyvisa

from .base import close_visa_session, visa_session_open


class PowerSupplyDriver:
    def __init__(self, resource: str) -> None:
        self.resource = resource
        self.rm: Any = pyvisa.ResourceManager("@py")
        try:
            self.inst: Any = self.rm.open_resource(resource)
        except Exception as exc:
            raise ConnectionError(f"Could not open PSU VISA resource {resource!r}: {exc}") from exc
        try:
            self.inst.timeout = 10000
            if resource.upper().endswith("::SOCKET"):
                self.inst.read_termination = "\n"
                self.inst.write_termination = "\n"
        except Exception as exc:
            close_visa_session(self.inst)
            raise ConnectionError(f"Could not configure PSU VISA session {resource!r}: {exc}") from exc
        self._closed = False
        self.settings: dict[str, Any] = {"ovp_enabled": True, "ovp_level_v": 5.5, "ocp_enabled": True}
        try:
            self.inst.write(":OUTP OFF")
            self._assert_no_errors()
        except Exception as exc:
            if visa_session_open(self.inst):
                try:
                    self.inst.write(":OUTP OFF")
                except Exception:
                    pass
            close_visa_session(self.inst)
            raise ConnectionError(f"Could not initialize PSU safely at {resource!r}: {exc}") from exc

    def identity(self) -> str:
        return str(self.inst.query("*IDN?")).strip()

    def _assert_no_errors(self) -> None:
        errors = self.drain_errors()
        if errors:
            raise RuntimeError("PSU SCPI error: " + "; ".join(errors))

    def drain_errors(self) -> list[str]:
        errors: list[str] = []
        for _ in range(20):
            reply = str(self.inst.query(":SYST:ERR?")).strip()
            if reply.startswith(("+0", "0,")):
                return errors
            errors.append(reply)
        raise RuntimeError("PSU error queue did not drain after 20 entries")

    def configure(self, voltage_v: float, current_limit_a: float, ovp_enabled: bool = True,
                  ovp_level_v: float = 5.5, ocp_enabled: bool = True) -> dict[str, Any]:
        try:
            self.inst.write(":OUTP OFF")
            self.inst.write(f":SOUR:VOLT {float(voltage_v):.9g}")
            self.inst.write(f":SOUR:CURR {float(current_limit_a):.9g}")
            self.inst.write(f":VOLT:PROT {float(ovp_level_v):.9g}")
            self.inst.write(f":VOLT:PROT:STAT {'ON' if ovp_enabled else 'OFF'}")
            self.inst.write(f":CURR:PROT:STAT {'ON' if ocp_enabled else 'OFF'}")
            self._assert_no_errors()
            self.settings = {"ovp_enabled": bool(ovp_enabled), "ovp_level_v": float(ovp_level_v),
                             "ocp_enabled": bool(ocp_enabled)}
            return {"voltage_v": float(self.inst.query(":SOUR:VOLT?")),
                    "current_limit_a": float(self.inst.query(":SOUR:CURR?")),
                    "output_enabled": False, **self.settings}
        except Exception:
            try:
                self.inst.write(":OUTP OFF")
            finally:
                raise

    def set_voltage(self, voltage_v: float) -> dict[str, Any]:
        """Change the setpoint without switching the output (used by sweeps)."""
        self.inst.write(f":SOUR:VOLT {float(voltage_v):.9g}")
        self._assert_no_errors()
        return {"voltage_v": float(self.inst.query(":SOUR:VOLT?"))}

    def protection_tripped(self) -> list[str]:
        """Which latched protections (OVP, OCP) currently block the output."""
        tripped = []
        for name, query in (("over-voltage", ":VOLT:PROT:TRIP?"), ("over-current", ":CURR:PROT:TRIP?")):
            try:
                if str(self.inst.query(query)).strip() in {"1", "ON"}:
                    tripped.append(name)
            except Exception:
                pass
        return tripped

    def set_output(self, enabled: bool) -> dict[str, Any]:
        self.inst.write(":OUTP ON" if enabled else ":OUTP OFF")
        state = str(self.inst.query(":OUTP?")).strip().upper() in {"1", "ON"}
        errors = self.drain_errors()
        if errors:
            tripped = self.protection_tripped() if enabled and any(e.lstrip("+").startswith("729") for e in errors) else []
            if tripped:
                # +729 "Not allow to enable output": a protection has latched.
                raise RuntimeError(
                    f"PSU {' and '.join(tripped)} protection has tripped and is latched, so the output cannot be "
                    "switched on. Check the circuit, then clear it with Clear protection in the portal "
                    "(POST /api/v1/psu/psu/clear-error) and try again.")
            raise RuntimeError("PSU SCPI error: " + "; ".join(errors))
        if enabled and state:
            # OCP can trip a moment after switching on (turn-on transient or a
            # load at the limit). Look again so the bench never reports ON for
            # an output the supply has already switched off.
            time.sleep(0.3)
            state = str(self.inst.query(":OUTP?")).strip().upper() in {"1", "ON"}
            if not state:
                tripped = self.protection_tripped()
                raise RuntimeError(
                    "PSU output switched off again right after switching on"
                    + (f": {' and '.join(tripped)} protection tripped and is latched" if tripped else "")
                    + ". Check the circuit, then clear it with Clear protection in the portal "
                    "(POST /api/v1/psu/psu/clear-error) and try again.")
        if state != bool(enabled):
            raise RuntimeError(f"PSU output state mismatch: requested {enabled}, read {state}")
        return {"output_enabled": state}

    def measure(self) -> dict[str, float]:
        result = {
            "measured_voltage_v": float(self.inst.query(":MEAS:VOLT?")),
            "measured_current_a": float(self.inst.query(":MEAS:CURR?")),
        }
        self._assert_no_errors()
        result["power_w"] = result["measured_voltage_v"] * result["measured_current_a"]
        result["regulation"] = "CC" if result["measured_current_a"] >= float(self.inst.query(":SOUR:CURR?")) * 0.99 else "CV"
        self._assert_no_errors()
        return result

    def read_state(self) -> dict[str, Any]:
        error = str(self.inst.query(":SYST:ERR?")).strip()
        result = {"voltage_v": float(self.inst.query(":SOUR:VOLT?")),
                  "current_limit_a": float(self.inst.query(":SOUR:CURR?")),
                  "output_enabled": str(self.inst.query(":OUTP?")).strip().upper() in {"1", "ON"},
                  "ovp_level_v": float(self.inst.query(":VOLT:PROT?")),
                  "ovp_enabled": str(self.inst.query(":VOLT:PROT:STAT?")).strip().upper() in {"1", "ON"},
                  "ocp_enabled": str(self.inst.query(":CURR:PROT:STAT?")).strip().upper() in {"1", "ON"},
                  "error": error, "error_active": not error.startswith(("+0", "0,")),
                  "terminal": "FRONT", "remote": False, "locked": False}
        self._assert_no_errors()
        self.settings = {key: result[key] for key in ("ovp_enabled", "ovp_level_v", "ocp_enabled")}
        return result

    def configure_protection(self, ovp_enabled: bool, ovp_level_v: float, ocp_enabled: bool) -> dict[str, Any]:
        self.inst.write(f":VOLT:PROT {float(ovp_level_v):.9g}")
        self.inst.write(f":VOLT:PROT:STAT {'ON' if ovp_enabled else 'OFF'}")
        self.inst.write(f":CURR:PROT:STAT {'ON' if ocp_enabled else 'OFF'}")
        self._assert_no_errors()
        self.settings.update({"ovp_enabled": bool(ovp_enabled), "ovp_level_v": float(ovp_level_v),
                              "ocp_enabled": bool(ocp_enabled)})
        return dict(self.settings)

    def clear_error(self) -> dict[str, Any]:
        self.inst.write(":OUTP:PROT:CLE")
        self._assert_no_errors()
        return {"error": "+0,No error", "error_active": False}

    def close(self) -> None:
        if getattr(self, "_closed", False):
            return
        self._closed = True
        if not visa_session_open(getattr(self, "inst", None)):
            return
        try:
            try:
                self.inst.write(":OUTP OFF")
                self._assert_no_errors()
            except Exception:
                pass
        finally:
            close_visa_session(self.inst)
