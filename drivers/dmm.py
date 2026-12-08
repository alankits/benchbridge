"""SCPI adapter for Keysight Truevolt 34461A digital multimeters."""

from typing import Any
import math

import pyvisa

from safety.units import parse_dmm_range


class DigitalMultimeterDriver:
    _commands = {"DCV": ":CONF:VOLT:DC", "RES": ":CONF:RES"}
    _units = {"DCV": "V", "RES": "ohm"}

    def __init__(self, resource: str) -> None:
        self.resource = resource
        self.rm: Any = pyvisa.ResourceManager("@py")
        try:
            self.inst: Any = self.rm.open_resource(resource)
        except Exception as exc:
            raise ConnectionError(f"Could not open DMM VISA resource {resource!r}: {exc}") from exc
        try:
            self.inst.timeout = 10000
            self.inst.read_termination = "\n"
            self.inst.write_termination = "\n"
        except Exception as exc:
            try:
                self.inst.close()
            except Exception:
                pass
            raise ConnectionError(f"Could not configure DMM VISA session {resource!r}: {exc}") from exc
        self.function = "DCV"
        self.settings: dict[str, Any] = {"range": "AUTO", "nplc": 1.0, "auto_zero": True,
                                         "null_enabled": False, "null_offset": 0.0,
                                         "trigger_mode": "AUTO"}
        self._last_value: float | None = None
        self._closed = False

    def identity(self) -> str:
        return str(self.inst.query("*IDN?")).strip()

    def _assert_no_errors(self) -> None:
        errors: list[str] = []
        for _ in range(20):
            reply = str(self.inst.query(":SYST:ERR?")).strip()
            if reply.startswith(("+0", "0,")):
                if errors:
                    raise RuntimeError("DMM error queue: " + "; ".join(errors))
                return
            errors.append(reply)
        raise RuntimeError("DMM error queue: " + "; ".join(errors))

    def configure(self, function: str, range_value: str | float = "AUTO", nplc: float = 1.0,
                  auto_zero: bool = True, null_enabled: bool = False, null_offset: float = 0.0,
                  trigger_mode: str = "AUTO") -> dict[str, Any]:
        normalized = function.upper()
        if normalized not in self._commands:
            raise ValueError(f"Unsupported DMM function: {function}")
        family = "VOLT:DC" if normalized == "DCV" else "RES"
        self.inst.write(self._commands[normalized])
        # CONF selects a complete measurement configuration. Explicitly select
        # the function as well so the active mode is unambiguous on the 34461A.
        scpi_function = "VOLT:DC" if normalized == "DCV" else "RES"
        self.inst.write(f':SENS:FUNC "{scpi_function}"')
        range_value = parse_dmm_range(range_value, normalized)
        if range_value == "AUTO":
            self.inst.write(f":SENS:{family}:RANG:AUTO ON")
            actual_range: str | float = "AUTO"
        else:
            actual_range = float(range_value)
            self.inst.write(f":SENS:{family}:RANG {actual_range:.12g}")
            self.inst.write(f":SENS:{family}:RANG:AUTO OFF")
        self.inst.write(f":SENS:{family}:NPLC {float(nplc):g}")
        self.inst.write(f":SENS:{family}:ZERO:AUTO {'ON' if auto_zero else 'OFF'}")
        # The 34461A exposes null independently for each measurement family.
        self.inst.write(f":SENS:{family}:NULL:VAL {float(null_offset):.12g}")
        self.inst.write(f":SENS:{family}:NULL:STAT {'ON' if null_enabled else 'OFF'}")
        # The 34461A has immediate, bus, and external trigger sources; it does
        # not implement the legacy INIT:CONT query used by older DMM drivers.
        # SINGLE is a one-shot software trigger and HOLD reuses the last value.
        self.inst.write(f":TRIG:SOUR {'IMM' if trigger_mode == 'AUTO' else 'BUS'}")
        self._assert_no_errors()
        self.function = normalized
        self.settings = {"range": actual_range, "nplc": float(nplc), "auto_zero": bool(auto_zero),
                         "null_enabled": bool(null_enabled), "null_offset": float(null_offset),
                         "trigger_mode": trigger_mode}
        actual = self.read_state()
        if actual["function"] != normalized:
            raise RuntimeError(
                f"34461A function mismatch after configuration: requested {normalized}, "
                f"instrument reports {actual['function']}"
            )
        return actual

    def read(self) -> dict[str, Any]:
        if self.settings["trigger_mode"] == "HOLD":
            value = self._last_value
        else:
            if self.settings["trigger_mode"] == "SINGLE":
                self.inst.write(":INIT")
                self.inst.write("*TRG")
                raw_value = self.inst.query(":FETC?")
            else:
                raw_value = self.inst.query(":READ?")
            self._assert_no_errors()
            value = float(raw_value)
            # The 34461A reports overload as +/-9.9E+37.
            if abs(value) >= 1e30 or not math.isfinite(value):
                value = None
            self._last_value = value
        return {"function": self.function, "value": value, "overload": value is None,
                "unit": self._units[self.function], **self.settings}

    def read_state(self) -> dict[str, Any]:
        function_reply = str(self.inst.query(":SENS:FUNC?")).strip().upper().replace('"', "")
        if function_reply in {"RES", "RESISTANCE"}:
            function = "RES"
        elif function_reply in {"VOLT", "VOLT:DC", "VOLTAGE", "VOLTAGE:DC"}:
            function = "DCV"
        else:
            raise RuntimeError(
                f"34461A is in unsupported function {function_reply!r}; supported modes are DCV and 2-wire RES"
            )
        family = "VOLT:DC" if function == "DCV" else "RES"
        auto_range = str(self.inst.query(f":SENS:{family}:RANG:AUTO?")).strip().upper() in {"1", "ON"}
        range_value: str | float = "AUTO" if auto_range else float(self.inst.query(f":SENS:{family}:RANG?"))
        result = {"function": function, "unit": self._units[function], "range": range_value,
                  "nplc": float(self.inst.query(f":SENS:{family}:NPLC?")),
                  "auto_zero": str(self.inst.query(f":SENS:{family}:ZERO:AUTO?")).strip().upper() in {"1", "ON"},
                  "null_enabled": str(self.inst.query(f":SENS:{family}:NULL:STAT?")).strip().upper() in {"1", "ON"},
                  "null_offset": float(self.inst.query(f":SENS:{family}:NULL:VAL?")),
                  "trigger_source": str(self.inst.query(":TRIG:SOUR?")).strip().upper()}
        self._assert_no_errors()
        trigger_source = result.pop("trigger_source")
        if trigger_source in {"IMM", "IMMEDIATE"}:
            result["trigger_mode"] = "AUTO"
        elif trigger_source == "BUS":
            current_mode = self.settings.get("trigger_mode")
            result["trigger_mode"] = current_mode if current_mode in {"SINGLE", "HOLD"} else "SINGLE"
        else:
            result["trigger_mode"] = "HOLD"
        self.function = function
        self.settings = {key: result[key] for key in ("range", "nplc", "auto_zero", "null_enabled", "null_offset", "trigger_mode")}
        return result

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.inst.close()
        except Exception:
            pass
