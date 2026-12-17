"""SCPI driver for a Keysight 33500B-series two-channel generator."""

from typing import Any

import pyvisa
from safety.units import normalize_fgen_load

from .base import close_visa_session, visa_session_open


class FunctionGeneratorDriver:
    """SCPI adapter for 33500B-series instruments, including the 33522B."""

    _functions = {"SIN", "SQU", "RAMP", "PULS", "NOIS", "DC"}
    _loads = {"50", "INF"}

    def __init__(self, resource: str) -> None:
        self.resource = resource
        self.rm: Any = pyvisa.ResourceManager("@py")
        try:
            self.inst: Any = self.rm.open_resource(resource)
        except Exception as exc:
            # PyVISA shares one ResourceManager per backend in this process.
            # Closing it here would invalidate sessions belonging to healthy
            # instruments when only this device has a VXI-11 open failure.
            raise ConnectionError(f"Could not open function generator VISA resource {resource!r}: {exc}") from exc
        try:
            self.inst.timeout = 10000
            self.inst.read_termination = "\n"
            self.inst.write_termination = "\n"
        except Exception as exc:
            close_visa_session(self.inst)
            raise ConnectionError(f"Could not configure function generator VISA session {resource!r}: {exc}") from exc
        self._closed = False
        self._channels = {
            channel: {"function": "SIN", "freq_hz": 1000.0, "vpp": 1.0, "offset_v": 0.0,
                      "phase_deg": 0.0, "duty_cycle": 50.0, "load": "INF", "output_enabled": False}
            for channel in (1, 2)
        }
        try:
            self.inst.write(":OUTP1 OFF")
            self.inst.write(":OUTP2 OFF")
            self.inst.write("*CLS")
            # The broker and safety limits express amplitude in Vpp. Make the
            # SCPI amplitude unit explicit while both outputs are disabled.
            self.inst.write(":SOUR1:VOLT:UNIT VPP")
            self.inst.write(":SOUR2:VOLT:UNIT VPP")
            self._assert_no_errors()
        except Exception as exc:
            if visa_session_open(self.inst):
                try:
                    self.inst.write(":OUTP1 OFF")
                    self.inst.write(":OUTP2 OFF")
                    self.drain_errors()
                    self.inst.write("*CLS")
                except Exception:
                    pass
            close_visa_session(self.inst)
            raise ConnectionError(f"Could not initialize 33522B safely at {resource!r}: {exc}") from exc

    def identity(self) -> str:
        return str(self.inst.query("*IDN?")).strip()

    def drain_errors(self) -> list[str]:
        errors: list[str] = []
        for _ in range(20):
            reply = str(self.inst.query(":SYST:ERR?")).strip()
            if reply.startswith(("+0", "0,")):
                return errors
            errors.append(reply)
        raise RuntimeError("33522B error queue did not drain after 20 entries: " + "; ".join(errors))

    def _assert_no_errors(self) -> None:
        errors = self.drain_errors()
        if errors:
            raise RuntimeError("33522B SCPI error: " + "; ".join(errors))

    def configure(self, function: str, freq_hz: float, vpp: float,
                  offset_v: float, load: str = "INF", channel: int = 1,
                  phase_deg: float = 0.0, duty_cycle: float = 50.0) -> dict[str, Any]:
        normalized = function.upper()
        output_load = normalize_fgen_load(load)
        if normalized not in self._functions:
            raise ValueError(f"Unsupported 33522B waveform: {function}")
        if output_load not in self._loads:
            raise ValueError(f"Unsupported 33522B output load: {load}")
        if channel not in (1, 2):
            raise ValueError("33522B channel must be 1 or 2")
        try:
            self.inst.write(f":OUTP{channel} OFF")
            self.inst.write(f":SOUR{channel}:FUNC {normalized}")
            if normalized not in {"DC", "NOIS"}:
                self.inst.write(f":SOUR{channel}:FREQ {float(freq_hz):.12g}")
            # Termination changes the displayed/query amplitude even though it
            # does not change the physical output. Set it before amplitude so
            # a requested Vpp value survives the 50 Ohm/INF conversion.
            self.inst.write(f":OUTP{channel}:LOAD {output_load}")
            self.inst.write(f":SOUR{channel}:VOLT:UNIT VPP")
            self.inst.write(f":SOUR{channel}:VOLT {float(vpp):.12g}")
            self.inst.write(f":SOUR{channel}:VOLT:OFFS {float(offset_v):.12g}")
            if normalized not in {"DC", "NOIS"}:
                self.inst.write(f":SOUR{channel}:PHAS {float(phase_deg):.12g}")
            if normalized == "SQU":
                self.inst.write(f":SOUR{channel}:FUNC:SQU:DCYC {float(duty_cycle):.12g}")
            elif normalized == "RAMP":
                self.inst.write(f":SOUR{channel}:FUNC:RAMP:SYMM {float(duty_cycle):.12g}")
            elif normalized == "PULS":
                self.inst.write(f":SOUR{channel}:FUNC:PULS:DCYC {float(duty_cycle):.12g}")
            # Detect rejected settings before issuing any readback queries;
            # otherwise an invalid query can mask the original SCPI error.
            # -221 "Settings conflict" means the 33522B applied the request and
            # adjusted a dependent value (e.g. pulse edge times); keep it as a
            # warning and let the readback show what the instrument now has.
            errors = self.drain_errors()
            fatal = [error for error in errors if not error.lstrip("+").startswith("-221")]
            if fatal:
                raise RuntimeError("33522B SCPI error: " + "; ".join(fatal))
            result = self.read_state(channel)
            if errors:
                result["warnings"] = errors
            return result
        except Exception as exc:
            shutdown_error: Exception | None = None
            try:
                self.inst.write(f":OUTP{channel} OFF")
                shutdown_errors = self.drain_errors()
                self.inst.write("*CLS")
                if shutdown_errors:
                    shutdown_error = RuntimeError("; ".join(shutdown_errors))
            except Exception as cleanup_exc:
                shutdown_error = cleanup_exc
            if shutdown_error:
                raise RuntimeError(
                    f"33522B configuration failed ({exc}); output-off cleanup also failed ({shutdown_error})"
                ) from exc
            raise

    def set_frequency(self, freq_hz: float, channel: int = 1) -> dict[str, Any]:
        """Change only the frequency, output left as it is (used by sweeps)."""
        if channel not in (1, 2):
            raise ValueError("33522B channel must be 1 or 2")
        self.inst.write(f":SOUR{channel}:FREQ {float(freq_hz):.12g}")
        self._assert_no_errors()
        return {"channel": channel, "freq_hz": float(self.inst.query(f":SOUR{channel}:FREQ?"))}

    def set_output(self, enabled: bool, channel: int = 1) -> dict[str, Any]:
        if channel not in (1, 2):
            raise ValueError("33522B channel must be 1 or 2")
        self.inst.write(f":OUTP{channel} {'ON' if enabled else 'OFF'}")
        actual = str(self.inst.query(f":OUTP{channel}?")).strip().upper() in {"1", "ON"}
        self._assert_no_errors()
        if actual != bool(enabled):
            raise RuntimeError(f"33522B output state mismatch: requested {enabled}, read {actual}")
        self._channels[channel]["channel_output_enabled"] = actual
        self._channels[channel]["output_enabled"] = actual
        return {"channel": channel, "channel_output_enabled": actual,
                "output_enabled": any(value.get("channel_output_enabled", False) for value in self._channels.values()),
                "channels": {number: dict(value) for number, value in self._channels.items()}}

    def read_state(self, channel: int = 1) -> dict[str, Any]:
        if channel not in (1, 2):
            raise ValueError("33522B channel must be 1 or 2")
        load = str(self.inst.query(f":OUTP{channel}:LOAD?")).strip().upper()
        if load in {"INF", "INFINITY"}:
            load = "INF"
        else:
            try:
                numeric_load = float(load)
                if abs(numeric_load) >= 1e36:
                    load = "INF"
                else:
                    # The 33522B answers in exponent form (+5.000000000000000E+01);
                    # report the same "50" token the API and limits accept.
                    load = f"{numeric_load:g}"
            except ValueError:
                pass
        prefix = f":SOUR{channel}"
        function = str(self.inst.query(f"{prefix}:FUNC?")).strip().upper()
        result = {
            "channel": channel,
            "function": function,
            "freq_hz": float(self.inst.query(f"{prefix}:FREQ?")) if function not in {"DC", "NOIS"} else 0.0,
            "vpp": float(self.inst.query(f"{prefix}:VOLT?")),
            "offset_v": float(self.inst.query(f"{prefix}:VOLT:OFFS?")),
            "phase_deg": float(self.inst.query(f"{prefix}:PHAS?")) if function not in {"DC", "NOIS"} else 0.0,
            "duty_cycle": float(self.inst.query(f"{prefix}:FUNC:SQU:DCYC?")) if function == "SQU" else
                          float(self.inst.query(f"{prefix}:FUNC:RAMP:SYMM?")) if function == "RAMP" else
                          float(self.inst.query(f"{prefix}:FUNC:PULS:DCYC?")) if function == "PULS" else 50.0,
            "load": load,
            "channel_output_enabled": str(self.inst.query(f":OUTP{channel}?")).strip().upper() in {"1", "ON"},
        }
        self._channels[channel].update(result)
        for number in (1, 2):
            enabled = str(self.inst.query(f":OUTP{number}?")).strip().upper() in {"1", "ON"}
            self._channels[number]["channel_output_enabled"] = enabled
            self._channels[number]["output_enabled"] = enabled
        result["output_enabled"] = any(item["channel_output_enabled"] for item in self._channels.values())
        result["channels"] = {number: dict(item) for number, item in self._channels.items()}
        self._assert_no_errors()
        return result

    def close(self) -> None:
        if getattr(self, "_closed", False):
            return
        self._closed = True
        if not visa_session_open(getattr(self, "inst", None)):
            return
        try:
            try:
                self.inst.write(":OUTP1 OFF")
                self.inst.write(":OUTP2 OFF")
                self._assert_no_errors()
                self.inst.write("*CLS")
            except Exception:
                pass
        finally:
            close_visa_session(self.inst)
