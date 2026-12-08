"""VISA driver for Keysight InfiniiVision 1200 X-Series oscilloscopes."""

from pathlib import Path
import logging
import math
import re
from typing import Any

import numpy as np
import pyvisa


class ScopeDriver:
    """Small, synchronous SCPI interface for a Keysight DSOX1204G."""

    def __init__(self, resource: str = "TCPIP::192.168.50.21::INSTR") -> None:
        self.resource: str = resource
        self.rm: Any = pyvisa.ResourceManager("@py")
        try:
            self.inst: Any = self.rm.open_resource(resource)
        except Exception as exc:
            # ResourceManager is shared by PyVISA across drivers; this device's
            # failed open must not tear down other instruments' sessions.
            raise ConnectionError(f"Could not open DSOX1204G VISA resource {resource!r}: {exc}") from exc
        try:
            self.inst.timeout = 20000
            self.inst.chunk_size = 1024 * 1024
        except Exception as exc:
            try:
                self.inst.close()
            except Exception:
                pass
            raise ConnectionError(f"Could not configure DSOX1204G VISA session {resource!r}: {exc}") from exc
        self._closed = False
        self._acquisition_state = "RUN"
        self._setup_slots: set[int] = set()

    def __enter__(self) -> "ScopeDriver":
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        self.close()

    def identity(self) -> str:
        return str(self.inst.query("*IDN?")).strip()

    def drain_errors(self) -> list[str]:
        errors: list[str] = []
        for _ in range(50):
            error = str(self.inst.query(":SYST:ERR?")).strip()
            if error.startswith(("+0", "0,")):
                return errors
            errors.append(error)
        raise RuntimeError("Scope error queue did not drain after 50 entries: " + "; ".join(errors))

    def _recover_session(self) -> None:
        try:
            self.inst.clear()
            self.drain_errors()
        except Exception:
            pass

    def _assert_no_errors(self) -> None:
        errors = self.drain_errors()
        if errors:
            raise RuntimeError("Scope SCPI error queue: " + "; ".join(errors))

    def measure(self, channel: int, quantity: str) -> dict[str, int | str | float | None]:
        if channel not in range(1, 5):
            raise ValueError("channel must be between 1 and 4")
        q = quantity.strip().lower().replace(" ", "_").replace("-", "_")
        q = {"peak_to_peak": "vpp", "average": "mean", "avg": "mean", "duty": "duty_cycle", "risetime": "rise_time"}.get(q, q)
        commands = {
            "vpp": (f":MEAS:VPP? CHAN{channel}", "V"),
            "vrms": (f":MEAS:VRMS? DISP,AC,CHAN{channel}", "V"),
            "frequency": (f":MEAS:FREQ? CHAN{channel}", "Hz"),
            "period": (f":MEAS:PER? CHAN{channel}", "s"),
            "mean": (f":MEAS:VAV? DISP,CHAN{channel}", "V"),
            "max": (f":MEAS:VMAX? CHAN{channel}", "V"),
            "min": (f":MEAS:VMIN? CHAN{channel}", "V"),
            "duty_cycle": (f":MEAS:DUTY? CHAN{channel}", "%"),
            "rise_time": (f":MEAS:RIS? CHAN{channel}", "s"),
            "phase": (":MEAS:PHAS? CHAN2,CHAN1", "deg"),
        }
        if q not in commands:
            raise ValueError(f"Unsupported quantity: {quantity}")
        command, unit = commands[q]
        try:
            value = float(self.inst.query(command))
        except Exception:
            # A query that never answers leaves a stale reply in the session;
            # clear it so the next command is not corrupted.
            self._recover_session()
            raise
        self._assert_no_errors()
        if abs(value) >= 1e30 or not math.isfinite(value):
            value = None
        return {"channel": channel, "quantity": q, "value": value, "unit": unit}

    def clear_measurements(self) -> dict[str, bool]:
        self.inst.write(":MEASure:CLEar")
        self._assert_no_errors()
        return {"cleared": True}

    def screenshot(self, save_path: str = "data/screenshots/scope.png") -> str:
        path = Path(save_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.inst.chunk_size = 1024 * 1024
        self.inst.timeout = 20000
        png_bytes = self.screenshot_bytes()
        self._assert_no_errors()
        path.write_bytes(png_bytes)
        return str(path)

    def screenshot_bytes(self) -> bytes:
        """Capture the display without creating a file or audit record."""
        self.inst.write(":HARDcopy:INKSaver OFF")
        png_bytes = self.inst.query_binary_values(
            ":DISP:DATA? PNG", datatype="B", container=bytes,
            chunk_size=1024 * 1024,
        )
        self._assert_no_errors()
        return png_bytes

    def waveform(self, channel: int, points: int = 1000) -> dict[str, int | list[float]]:
        if channel not in range(1, 5):
            raise ValueError("channel must be between 1 and 4")
        if points <= 0:
            raise ValueError("points must be positive")
        self.inst.write(f":WAV:SOUR CHAN{channel}")
        self.inst.write(":WAV:POIN:MODE NORM")
        self.inst.write(f":WAV:POIN {points}")
        self.inst.write(":WAV:FORM BYTE")
        self.inst.write(":WAV:UNS 1")
        preamble = [float(value) for value in self.inst.query(":WAV:PRE?").strip().split(",")]
        if len(preamble) < 10:
            self._assert_no_errors()
            raise RuntimeError(f"Unexpected waveform preamble: {preamble}")
        x_increment, x_origin, x_reference = preamble[4:7]
        y_increment, y_origin, y_reference = preamble[7:10]
        raw_bytes = self.inst.query_binary_values(
            ":WAV:DATA?", datatype="B", container=bytes,
            chunk_size=1024 * 1024,
        )
        raw = np.frombuffer(raw_bytes, dtype=np.uint8).astype(float)
        self._assert_no_errors()
        voltages = (raw - y_reference) * y_increment + y_origin
        times = (np.arange(len(raw)) - x_reference) * x_increment + x_origin
        return {
            "channel": channel,
            "points": int(len(raw)),
            "time_s": times.astype(float).tolist(),
            "voltage_v": voltages.astype(float).tolist(),
        }

    def autoscale(self) -> dict[str, int | float]:
        """Autoscale the display and wait for the instrument to finish."""
        original_timeout = self.inst.timeout
        try:
            self.inst.timeout = 60000
            self.inst.write(":AUT")
            if str(self.inst.query("*OPC?")).strip() != "1":
                raise RuntimeError("Scope did not confirm autoscale completion")
            result = {
                "channel": 1,
                "scale_v": float(self.inst.query(":CHAN1:SCAL?")),
                "timebase_s": float(self.inst.query(":TIM:SCAL?")),
            }
            self._assert_no_errors()
            return result
        finally:
            self.inst.timeout = original_timeout

    def set_timebase(self, scale_s: float) -> dict[str, float]:
        self.inst.write(f":TIM:SCAL {scale_s:.12g}")
        result = {"timebase_s": float(self.inst.query(":TIM:SCAL?"))}
        self._assert_no_errors()
        return result

    def set_channel(
        self,
        channel: int,
        scale_v: float | None = None,
        coupling: str | None = None,
        enabled: bool | None = None,
        offset_v: float | None = None,
        probe: float | None = None,
        bw_limit: bool | None = None,
        invert: bool | None = None,
    ) -> dict[str, int | float | str | bool]:
        if channel not in range(1, 5):
            raise ValueError("channel must be between 1 and 4")
        if enabled is not None:
            self.inst.write(f":CHAN{channel}:DISP {1 if enabled else 0}")
        if scale_v is not None:
            self.inst.write(f":CHAN{channel}:SCAL {scale_v:.12g}")
        if coupling is not None:
            self.inst.write(f":CHAN{channel}:COUP {coupling.upper()}")
        if offset_v is not None:
            self.inst.write(f":CHAN{channel}:OFFS {offset_v:.12g}")
        if probe is not None:
            self.inst.write(f":CHAN{channel}:PROB {probe:.12g}")
        if bw_limit is not None:
            self.inst.write(f":CHAN{channel}:BWLimit {'ON' if bw_limit else 'OFF'}")
        if invert is not None:
            self.inst.write(f":CHAN{channel}:INVert {'ON' if invert else 'OFF'}")
        result = {
            "channel": channel,
            "enabled": str(self.inst.query(f":CHAN{channel}:DISP?")).strip() in {"1", "ON"},
            "scale_v": float(self.inst.query(f":CHAN{channel}:SCAL?")),
            "coupling": str(self.inst.query(f":CHAN{channel}:COUP?")).strip().upper(),
            "offset_v": float(self.inst.query(f":CHAN{channel}:OFFS?")),
            "probe": float(self.inst.query(f":CHAN{channel}:PROB?")),
            "bw_limit": str(self.inst.query(f":CHAN{channel}:BWLimit?")).strip().upper() in {"1", "ON"},
            "invert": str(self.inst.query(f":CHAN{channel}:INVert?")).strip().upper() in {"1", "ON"},
        }
        self._assert_no_errors()
        return result

    def acquire(self, mode: str) -> dict[str, str]:
        commands = {"RUN": ":RUN", "STOP": ":STOP", "SINGLE": ":SING"}
        normalized = mode.upper()
        if normalized not in commands:
            raise ValueError(f"Unsupported acquisition mode: {mode}")
        self.inst.write(commands[normalized])
        self._acquisition_state = normalized
        self._assert_no_errors()
        return {"acquisition": normalized}

    def default_setup(self) -> dict[str, Any]:
        self.inst.write("*RST")
        self.inst.query("*OPC?")
        self._acquisition_state = "RUN"
        self._assert_no_errors()
        return self.read_state()

    def clear_display(self) -> dict[str, bool]:
        self.inst.write(":DISP:CLE")
        self._display_clear_count = getattr(self, "_display_clear_count", 0) + 1
        self._assert_no_errors()
        return {"cleared": True, "clear_count": self._display_clear_count}

    def set_horizontal_position(self, position_s: float) -> dict[str, float]:
        self.inst.write(f":TIM:POS {position_s:.12g}")
        position = float(self.inst.query(":TIM:POS?"))
        self._assert_no_errors()
        return {"position_s": position}

    def set_acquisition_type(self, mode: str) -> dict[str, str]:
        normalized = mode.upper()
        modes = {"NORM": "NORM", "PEAK": "PEAK", "AVER": "AVER", "HRES": "HRES"}
        if normalized not in modes:
            raise ValueError(f"Unsupported acquisition type: {mode}")
        self.inst.write(f":ACQ:TYPE {modes[normalized]}")
        selected = str(self.inst.query(":ACQ:TYPE?")).strip().upper()
        self._assert_no_errors()
        aliases = {"NORMAL": "NORM", "AVERAGE": "AVER", "HRESOLUTION": "HRES"}
        return {"type": aliases.get(selected, selected)}

    def set_trigger_sweep(self, mode: str) -> dict[str, str]:
        normalized = mode.upper()
        if normalized not in {"AUTO", "NORM"}:
            raise ValueError("Trigger sweep must be AUTO or NORM")
        wire_mode = "NORM" if normalized == "NORM" else "AUTO"
        self.inst.write(f":TRIG:SWE {wire_mode}")
        selected = str(self.inst.query(":TRIG:SWE?")).strip().upper()
        self._assert_no_errors()
        return {"sweep": "NORM" if selected.startswith("NORM") else selected}

    def force_trigger(self) -> dict[str, bool]:
        self.inst.write(":TRIG:FORC")
        self._force_trigger_count = getattr(self, "_force_trigger_count", 0) + 1
        self._assert_no_errors()
        return {"forced": True, "force_count": self._force_trigger_count}

    def configure_math(
        self, operation: str, enabled: bool = True, source1: int = 1, source2: int = 2,
    ) -> dict[str, Any]:
        op = operation.upper()
        if op not in {"ADD", "SUBT", "MULT"}:
            raise ValueError("Math operation must be ADD, SUBT, or MULT")
        for channel in (source1, source2):
            if channel not in range(1, 5):
                raise ValueError("Math source channels must be between 1 and 4")
        self.inst.write(f":FUNC:OPER {op}")
        self.inst.write(f":FUNC:SOUR1 CHAN{source1}")
        self.inst.write(f":FUNC:SOUR2 CHAN{source2}")
        self.inst.write(f":FUNC:DISP {1 if enabled else 0}")
        result = {
            "operation": str(self.inst.query(":FUNC:OPER?")).strip().upper(),
            "enabled": str(self.inst.query(":FUNC:DISP?")).strip() in {"1", "ON"},
            "source1": source1,
            "source2": source2,
        }
        self._assert_no_errors()
        return result

    def configure_fft(self, enabled: bool, source: int = 1) -> dict[str, Any]:
        if source not in range(1, 5):
            raise ValueError("FFT source channel must be between 1 and 4")
        current = str(self.inst.query(":FUNC:OPER?")).strip().upper()
        if current in {"ADD", "SUBT", "MULT"}:
            self._last_math_operation = current
        operation = "FFT" if enabled else getattr(self, "_last_math_operation", "ADD")
        self.inst.write(f":FUNC:OPER {operation}")
        self.inst.write(f":FUNC:SOUR1 CHAN{source}")
        self.inst.write(f":FUNC:DISP {1 if enabled else 0}")
        result = {
            "enabled": str(self.inst.query(":FUNC:DISP?")).strip() in {"1", "ON"}
                       and str(self.inst.query(":FUNC:OPER?")).strip().upper() == "FFT",
            "source": source,
        }
        self._assert_no_errors()
        return result

    def configure_cursors(
        self, enabled: bool, x1_s: float | None = None, x2_s: float | None = None,
        y1_v: float | None = None, y2_v: float | None = None,
    ) -> dict[str, Any]:
        self.inst.write(f":MARK:MODE {'MAN' if enabled else 'OFF'}")
        if enabled:
            positions = (("X1", x1_s), ("X2", x2_s), ("Y1", y1_v), ("Y2", y2_v))
            for name, value in positions:
                if value is not None:
                    units = "s" if name.startswith("X") else "V"
                    self.inst.write(f":MARKer:{name}Position {value:.12g}{units}")
            result: dict[str, Any] = {
                "enabled": True,
                "mode": str(self.inst.query(":MARK:MODE?")).strip().upper(),
                "x1_s": float(self.inst.query(":MARKer:X1Position?")),
                "x2_s": float(self.inst.query(":MARKer:X2Position?")),
                "y1_v": float(self.inst.query(":MARKer:Y1Position?")),
                "y2_v": float(self.inst.query(":MARKer:Y2Position?")),
            }
        else:
            result = {"enabled": False, "mode": "OFF", "x1_s": None, "x2_s": None,
                      "y1_v": None, "y2_v": None}
        self._assert_no_errors()
        return result

    def setup_slot(self, action: str, slot: int) -> dict[str, Any]:
        if slot not in range(10):
            raise ValueError("Setup slot must be between 0 and 9")
        normalized = action.lower()
        if normalized == "save":
            self.inst.write(f"*SAV {slot}")
            self._setup_slots.add(slot)
            result: dict[str, Any] = {"action": "save", "slot": slot, "slots": sorted(self._setup_slots)}
        elif normalized == "recall":
            self.inst.write(f"*RCL {slot}")
            self.inst.query("*OPC?")
            self._setup_slots.add(slot)
            result = {"action": "recall", "slot": slot, "slots": sorted(self._setup_slots), "state": self.read_state()}
        else:
            raise ValueError("Setup action must be save or recall")
        self._assert_no_errors()
        return result

    def read_state(self) -> dict[str, Any]:
        def number(command: str) -> float:
            return float(self.inst.query(command))

        def enabled(command: str) -> bool:
            return str(self.inst.query(command)).strip().upper() in {"1", "ON"}

        channels = {}
        for channel in range(1, 5):
            channels[channel] = {
                "enabled": enabled(f":CHAN{channel}:DISP?"),
                "scale_v": number(f":CHAN{channel}:SCAL?"),
                "offset_v": number(f":CHAN{channel}:OFFS?"),
                "coupling": str(self.inst.query(f":CHAN{channel}:COUP?")).strip().upper(),
                "probe": number(f":CHAN{channel}:PROB?"),
                "bw_limit": enabled(f":CHAN{channel}:BWLimit?"),
                "invert": enabled(f":CHAN{channel}:INVert?"),
            }
        trigger_source = str(self.inst.query(":TRIG:EDGE:SOUR?")).strip().upper()
        operation = str(self.inst.query(":FUNC:OPER?")).strip().upper()
        fft_enabled = operation == "FFT" and enabled(":FUNC:DISP?")
        cursor_mode = str(self.inst.query(":MARK:MODE?")).strip().upper()
        cursor_enabled = cursor_mode not in {"OFF", "0"}
        source1_reply = str(self.inst.query(":FUNC:SOUR1?")).strip().upper()
        source2_reply = str(self.inst.query(":FUNC:SOUR2?")).strip().upper()
        source1 = int(source1_reply.replace("CHAN", "")) if source1_reply.startswith("CHAN") else 1
        source2 = int(source2_reply.replace("CHAN", "")) if source2_reply.startswith("CHAN") else 2
        sweep_reply = str(self.inst.query(":TRIG:SWE?")).strip().upper()
        sweep = "NORM" if sweep_reply.startswith("NORM") else sweep_reply
        acquisition_reply = str(self.inst.query(":ACQ:TYPE?")).strip().upper()
        acquisition = {"NORMAL": "NORM", "AVERAGE": "AVER", "HRESOLUTION": "HRES"}.get(
            acquisition_reply, acquisition_reply
        )
        operation_condition = int(float(self.inst.query(":OPER:COND?")))
        # InfiniiVision Operation Status Condition register: bit 3 (8) = Run.
        acquisition_state = "RUN" if operation_condition & 8 else "STOP"
        state = {
            "channels": channels,
            "display_clear_count": getattr(self, "_display_clear_count", 0),
            "setup_slots": sorted(getattr(self, "_setup_slots", set())),
            "timebase_s": number(":TIM:SCAL?"),
            "horizontal_position_s": number(":TIM:POS?"),
            "trigger": {
                "source": int(trigger_source.replace("CHAN", "")),
                "level_v": number(f":TRIG:EDGE:LEV? {trigger_source}"),
                "slope": str(self.inst.query(":TRIG:EDGE:SLOP?")).strip().upper(),
                "sweep": sweep,
                "force_count": getattr(self, "_force_trigger_count", 0),
            },
            "acquisition": acquisition,
            "acquisition_state": acquisition_state,
            "math": {
                "operation": operation if operation in {"ADD", "SUBT", "MULT"} else "ADD",
                "enabled": enabled(":FUNC:DISP?") and not fft_enabled,
                "source1": source1,
                "source2": source2,
            },
            "fft": {"enabled": fft_enabled, "source": source1},
            "cursors": {"enabled": cursor_enabled, "mode": cursor_mode,
                        "x1_s": number(":MARKer:X1Position?") if cursor_enabled else None,
                        "x2_s": number(":MARKer:X2Position?") if cursor_enabled else None,
                        "y1_v": number(":MARKer:Y1Position?") if cursor_enabled else None,
                        "y2_v": number(":MARKer:Y2Position?") if cursor_enabled else None},
            "wgen": {
                "enabled": enabled(":WGEN:OUTP?"),
                "function": str(self.inst.query(":WGEN:FUNC?")).strip().upper(),
                "freq_hz": number(":WGEN:FREQ?"), "vpp": number(":WGEN:VOLT?"),
                "offset_v": number(":WGEN:VOLT:OFFS?"),
            },
        }
        self._assert_no_errors()
        return state

    def set_trigger(
        self, channel: int, level_v: float, slope: str = "POS", sweep: str | None = None,
    ) -> dict[str, int | float | str]:
        if channel not in range(1, 5):
            raise ValueError("channel must be between 1 and 4")
        self.inst.write(":TRIG:MODE EDGE")
        self.inst.write(f":TRIG:EDGE:SOUR CHAN{channel}")
        self.inst.write(f":TRIG:EDGE:SLOP {slope.upper()}")
        self.inst.write(f":TRIG:EDGE:LEV {level_v:.12g}")
        if sweep is not None:
            self.inst.write(f":TRIG:SWE {sweep.upper()}")
        source = str(self.inst.query(":TRIG:EDGE:SOUR?")).strip().upper()
        channel_match = re.fullmatch(r"(?:CHAN(?:NEL)?\s*)?([1-4])", source)
        if channel_match is None:
            raise RuntimeError(f"Unexpected scope trigger source readback: {source!r}")
        result = {
            "mode": str(self.inst.query(":TRIG:MODE?")).strip().upper(),
            "channel": int(channel_match.group(1)),
            "slope": str(self.inst.query(":TRIG:EDGE:SLOP?")).strip().upper(),
            "level_v": float(self.inst.query(f":TRIG:EDGE:LEV? CHAN{channel}")),
            "sweep": str(self.inst.query(":TRIG:SWE?")).strip().upper(),
        }
        self._assert_no_errors()
        return result

    def configure_wgen(
        self,
        enabled: bool,
        function: str = "SIN",
        freq_hz: float = 1000.0,
        vpp: float = 1.0,
        offset_v: float = 0.0,
    ) -> dict[str, bool | float | str]:
        # Disable before changing parameters so an energized output never emits
        # a partially updated waveform. Enable only after all settings are set.
        self.inst.write(":WGEN:OUTP 0")
        self.inst.write(f":WGEN:FUNC {function.upper()}")
        self.inst.write(f":WGEN:FREQ {freq_hz:.12g}")
        self.inst.write(f":WGEN:VOLT {vpp:.12g}")
        self.inst.write(f":WGEN:VOLT:OFFS {offset_v:.12g}")
        if enabled:
            self.inst.write(":WGEN:OUTP 1")
        result = {
            "enabled": str(self.inst.query(":WGEN:OUTP?")).strip() in {"1", "ON"},
            "function": str(self.inst.query(":WGEN:FUNC?")).strip().upper(),
            "freq_hz": float(self.inst.query(":WGEN:FREQ?")),
            "vpp": float(self.inst.query(":WGEN:VOLT?")),
            "offset_v": float(self.inst.query(":WGEN:VOLT:OFFS?")),
        }
        self._assert_no_errors()
        return result

    def safe_shutdown(self) -> None:
        """Turn off Gen Out and verify the output state before closing."""
        if self._closed:
            return
        try:
            self.inst.write(":WGEN:OUTP 0")
            output_state = str(self.inst.query(":WGEN:OUTP?")).strip().upper()
            self._assert_no_errors()
            if output_state not in {"0", "OFF"}:
                raise RuntimeError(f"Waveform generator failed to turn off (state={output_state!r})")
        except Exception:
            # The VISA session can be invalidated by a cable pull or an
            # already-completed teardown. There is no live session to command.
            logging.warning("Scope safe shutdown could not reach the VISA session", exc_info=True)

    def close(self, safe: bool = True) -> None:
        if self._closed:
            return
        try:
            if safe:
                self.safe_shutdown()
        finally:
            self._closed = True
            try:
                self.inst.close()
            except Exception:
                logging.debug("Scope VISA session was already closed or unavailable", exc_info=True)
