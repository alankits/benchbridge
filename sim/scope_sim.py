"""Offline simulator with the same public API as the hardware scope driver."""

from pathlib import Path
import struct
import zlib

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from .bench_model import BENCH


class SimScopeDriver:
    """Simulate a DSOX1204G connected to a 1 kHz probe-comp signal."""

    def __init__(self, bench=BENCH) -> None:
        self.bench = bench
        self.timebase_s = 0.0002
        self.channels = {
            channel: {"enabled": True, "scale_v": 1.0, "coupling": "DC", "offset_v": 0.0, "probe": 10.0,
                      "bw_limit": False, "invert": False}
            for channel in range(1, 5)
        }
        self.trigger = {"mode": "EDGE", "channel": 1, "level_v": 1.25, "slope": "POS"}
        self.wgen = {
            "enabled": False,
            "function": "SIN",
            "freq_hz": 1000.0,
            "vpp": 1.0,
            "offset_v": 0.0,
        }
        self.acquisition = "RUN"
        self.acquisition_type = "NORM"
        self.horizontal_position_s = 0.0
        self.trigger["sweep"] = "AUTO"
        self.math = {"operation": "ADD", "enabled": False, "source1": 1, "source2": 2}
        self.fft = {"enabled": False, "source": 1}
        self.cursors = {"enabled": False, "mode": "OFF", "x1_s": None, "x2_s": None,
                        "y1_v": None, "y2_v": None}
        self.setup_slots: dict[int, dict[str, object]] = {}
        self.display_clear_count = 0
        self.force_trigger_count = 0
        self.active_measurements: list[tuple[int, str]] = []
        self.bench.scope = self

    def __enter__(self) -> "SimScopeDriver":
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.close()

    def identity(self) -> str:
        return "KEYSIGHT TECHNOLOGIES,DSOX1204G,SIM0000001,SIM-1.0"

    def drain_errors(self) -> list[str]:
        return []

    @staticmethod
    def _validate_channel(channel: int) -> None:
        if channel not in range(1, 5):
            raise ValueError("channel must be between 1 and 4")

    def waveform(self, channel: int, points: int = 1000) -> dict[str, int | list[float]]:
        self._validate_channel(channel)
        if points <= 0:
            raise ValueError("points must be positive")
        time_s = np.linspace(0.0, 10.0 * self.timebase_s, points, endpoint=False)
        rng = np.random.default_rng()
        bench_signal = self.bench.channel_signal(channel) if self.bench.active else None
        if self.bench.active:
            if bench_signal is None:
                signal = np.zeros(points)
            else:
                phase = (time_s * bench_signal["freq_hz"] + bench_signal["phase_deg"] / 360.0) % 1.0
                half = 0.5 * bench_signal["vpp"]
                signal = bench_signal["offset_v"] + {
                    "SQU": np.where(phase < 0.5, half, -half),
                    "RAMP": (phase - 0.5) * bench_signal["vpp"],
                }.get(bench_signal["function"], half * np.sin(2 * np.pi * phase))
            noise = rng.normal(0.0, max((bench_signal or {}).get("vpp", 0.0) * 0.005, 1e-4), points)
        elif channel == 1:
            if self.wgen["enabled"]:
                frequency = float(self.wgen["freq_hz"])
                vpp = float(self.wgen["vpp"])
                offset = float(self.wgen["offset_v"])
                function = str(self.wgen["function"])
                phase = (time_s * frequency) % 1.0
                if function == "SIN":
                    signal = offset + 0.5 * vpp * np.sin(2 * np.pi * phase)
                elif function == "SQU":
                    signal = offset + np.where(phase < 0.5, 0.5 * vpp, -0.5 * vpp)
                elif function == "RAMP":
                    signal = offset + (phase - 0.5) * vpp
                else:  # DC
                    signal = np.full(points, offset)
                noise = rng.normal(0.0, max(vpp * 0.005, 1e-6), points)
            else:
                signal = np.where((time_s % 0.001) < 0.0005, 2.5, 0.0)
                noise = rng.normal(0.0, 0.0125, points)
        else:
            signal = np.zeros(points)
            noise = rng.normal(0.0, 0.001, points)
        voltage_v = signal + noise
        if self.channels[channel].get("invert", False):
            voltage_v = -voltage_v
        return {
            "channel": channel,
            "points": int(points),
            "time_s": time_s.astype(float).tolist(),
            "voltage_v": voltage_v.astype(float).tolist(),
        }

    def measure(self, channel: int, quantity: str) -> dict[str, int | str | float]:
        self._validate_channel(channel)
        q = quantity.strip().lower().replace(" ", "_").replace("-", "_")
        q = {"peak_to_peak": "vpp", "average": "mean", "avg": "mean", "duty": "duty_cycle", "risetime": "rise_time"}.get(q, q)
        units = {"vpp": "V", "vrms": "V", "frequency": "Hz", "period": "s", "mean": "V",
                 "max": "V", "min": "V", "duty_cycle": "%", "rise_time": "s", "phase": "deg"}
        if q not in units:
            raise ValueError(f"Unsupported quantity: {quantity}")

        pair = (channel, q)
        if pair not in self.active_measurements:
            self.active_measurements.append(pair)
        rng = np.random.default_rng()
        if self.bench.active:
            return {"channel": channel, "quantity": q, "value": self.bench.measure_scope(channel, q), "unit": units[q]}
        if q == "phase":
            value = float(rng.normal(0.0, 0.05))
        else:
            frequency = float(self.wgen["freq_hz"]) if self.wgen["enabled"] else 1000.0
            vpp = float(self.wgen["vpp"]) if self.wgen["enabled"] else (2.5 if channel == 1 else 0.003)
            offset = float(self.wgen["offset_v"]) if self.wgen["enabled"] else (1.25 if channel == 1 else 0.0)
            function = str(self.wgen["function"]) if self.wgen["enabled"] else "SQU"
            if channel != 1:
                nominal = {"frequency": 0.0, "period": 0.0, "vpp": 0.003, "vrms": 0.0015,
                           "mean": 0.0, "max": 0.0015, "min": -0.0015,
                           "duty_cycle": 50.0, "rise_time": 3.5e-9}[q]
            else:
                vrms = {"SIN": np.sqrt(offset**2 + vpp**2 / 8.0), "SQU": np.sqrt(offset**2 + vpp**2 / 4.0),
                        "RAMP": np.sqrt(offset**2 + vpp**2 / 12.0), "DC": abs(offset)}[function]
                nominal = {"frequency": frequency, "period": 1 / frequency if frequency else 0.0,
                           "vpp": vpp, "vrms": float(vrms), "mean": offset,
                           "max": offset + vpp / 2, "min": offset - vpp / 2,
                           "duty_cycle": 50.0, "rise_time": 3.5e-9}[q]
            sigma = max(abs(nominal) * (0.005 if q == "frequency" else 0.002), 1e-9)
            value = float(rng.normal(nominal, sigma))
        return {"channel": channel, "quantity": q, "value": value, "unit": units[q]}

    def clear_measurements(self) -> dict[str, bool]:
        self.active_measurements.clear()
        return {"cleared": True}

    def screenshot(self, save_path: str = "data/screenshots/scope_sim.png") -> str:
        waveform = self.waveform(1, points=1000)
        path = Path(save_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        fig, ax = plt.subplots(figsize=(10, 5), dpi=120, facecolor="#101820")
        ax.set_facecolor("#101820")
        ax.plot(waveform["time_s"], waveform["voltage_v"], color="#53e0c1", linewidth=1.25)
        if self.wgen["enabled"]:
            title = f"CH1 · Gen Out · {self.wgen['freq_hz']:g} Hz"
        else:
            title = "CH1 · Probe Comp · 1 kHz"
        ax.set_title(title, color="#f2f6f8")
        ax.set_xlabel("Time (s)", color="#c6d2d8")
        ax.set_ylabel("Voltage (V)", color="#c6d2d8")
        ax.tick_params(colors="#c6d2d8")
        ax.grid(True, color="#52616b", alpha=0.55, linestyle="--")
        for spine in ax.spines.values():
            spine.set_color("#71838c")
        fig.tight_layout()
        fig.savefig(path, format="png", facecolor=fig.get_facecolor())
        plt.close(fig)
        return str(path)

    def screenshot_bytes(self) -> bytes:
        """Render a compact dark PNG without pyplot or a temporary file."""
        width, height = 960, 540
        pixels = bytearray(width * height * 3)

        def color(hex_value: str) -> tuple[int, int, int]:
            return tuple(int(hex_value[index:index + 2], 16) for index in (1, 3, 5))

        background, grid, trace = color("#000000"), color("#343b41"), color("#5ee75e")
        pixels[:] = bytes(background) * (width * height)

        def set_pixel(x: int, y: int, rgb: tuple[int, int, int]) -> None:
            if 0 <= x < width and 0 <= y < height:
                offset = (y * width + x) * 3
                pixels[offset:offset + 3] = bytes(rgb)

        left, right, top, bottom = 40, width - 20, 28, height - 28
        for division in range(11):
            x = left + (right - left) * division // 10
            for y in range(top, bottom + 1): set_pixel(x, y, grid)
        for division in range(9):
            y = top + (bottom - top) * division // 8
            for x in range(left, right + 1): set_pixel(x, y, grid)

        samples = self.waveform(1, points=1000)["voltage_v"]
        low, high = min(samples), max(samples)
        span = max(high - low, 1e-12)
        points = [(left + index * (right - left) // (len(samples) - 1),
                   bottom - int((value - low) * (bottom - top) / span))
                  for index, value in enumerate(samples)]
        for (x0, y0), (x1, y1) in zip(points, points[1:]):
            distance = max(abs(x1 - x0), abs(y1 - y0), 1)
            for step_index in range(distance + 1):
                x = x0 + (x1 - x0) * step_index // distance
                y = y0 + (y1 - y0) * step_index // distance
                set_pixel(x, y, trace)

        raw = b"".join(b"\x00" + pixels[row * width * 3:(row + 1) * width * 3] for row in range(height))

        def chunk(kind: bytes, data: bytes) -> bytes:
            content = kind + data
            return struct.pack(">I", len(data)) + content + struct.pack(">I", zlib.crc32(content) & 0xFFFFFFFF)

        header = struct.pack(">2I5B", width, height, 8, 2, 0, 0, 0)
        return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw, 3)) + chunk(b"IEND", b"")

    def autoscale(self) -> dict[str, int | float]:
        frequency = float(self.wgen["freq_hz"]) if self.wgen["enabled"] else 1000.0
        amplitude = float(self.wgen["vpp"]) if self.wgen["enabled"] else 2.5
        self.timebase_s = 2.0 / frequency / 10.0 if frequency > 0 else 0.0002
        self.channels[1]["scale_v"] = max(amplitude / 6.0, 0.001)
        return {"channel": 1, "scale_v": self.channels[1]["scale_v"], "timebase_s": self.timebase_s}

    def set_timebase(self, scale_s: float) -> dict[str, float]:
        self.timebase_s = float(scale_s)
        return {"timebase_s": self.timebase_s}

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
        self._validate_channel(channel)
        config = self.channels[channel]
        if scale_v is not None:
            config["scale_v"] = float(scale_v)
        if coupling is not None:
            config["coupling"] = coupling.upper()
        if enabled is not None:
            config["enabled"] = enabled
        if offset_v is not None:
            config["offset_v"] = float(offset_v)
        if probe is not None:
            config["probe"] = float(probe)
        if bw_limit is not None:
            config["bw_limit"] = bool(bw_limit)
        if invert is not None:
            config["invert"] = bool(invert)
        return {"channel": channel, **config}

    def acquire(self, mode: str) -> dict[str, str]:
        normalized = mode.upper()
        if normalized not in {"RUN", "STOP", "SINGLE"}:
            raise ValueError(f"Unsupported acquisition mode: {mode}")
        self.acquisition = normalized
        return {"acquisition": normalized}

    def default_setup(self) -> dict[str, object]:
        slots = self.setup_slots
        clear_count = self.display_clear_count
        force_count = self.force_trigger_count
        self.__init__()
        self.setup_slots = slots
        self.display_clear_count = clear_count
        self.force_trigger_count = force_count
        return self.read_state()

    def clear_display(self) -> dict[str, bool]:
        self.display_clear_count += 1
        return {"cleared": True, "clear_count": self.display_clear_count}

    def set_horizontal_position(self, position_s: float) -> dict[str, float]:
        self.horizontal_position_s = float(position_s)
        return {"position_s": self.horizontal_position_s}

    def set_acquisition_type(self, mode: str) -> dict[str, str]:
        normalized = mode.upper()
        if normalized not in {"NORM", "PEAK", "AVER", "HRES"}:
            raise ValueError("Acquisition type must be NORM, PEAK, AVER, or HRES")
        self.acquisition_type = normalized
        return {"type": normalized}

    def set_trigger_sweep(self, mode: str) -> dict[str, str]:
        normalized = mode.upper()
        if normalized not in {"AUTO", "NORM"}:
            raise ValueError("Trigger sweep must be AUTO or NORM")
        self.trigger["sweep"] = normalized
        return {"sweep": normalized}

    def force_trigger(self) -> dict[str, bool]:
        self.force_trigger_count += 1
        return {"forced": True, "force_count": self.force_trigger_count}

    def configure_math(
        self, operation: str, enabled: bool = True, source1: int = 1, source2: int = 2,
    ) -> dict[str, object]:
        normalized = operation.upper()
        if normalized not in {"ADD", "SUBT", "MULT"}:
            raise ValueError("Math operation must be ADD, SUBT, or MULT")
        if source1 not in range(1, 5) or source2 not in range(1, 5):
            raise ValueError("Math source channels must be between 1 and 4")
        self.math = {"operation": normalized, "enabled": enabled, "source1": source1, "source2": source2}
        self.fft["enabled"] = False
        return self.math.copy()

    def configure_fft(self, enabled: bool, source: int = 1) -> dict[str, object]:
        if source not in range(1, 5):
            raise ValueError("FFT source channel must be between 1 and 4")
        self.fft = {"enabled": enabled, "source": source}
        return self.fft.copy()

    def configure_cursors(
        self, enabled: bool, x1_s: float | None = None, x2_s: float | None = None,
        y1_v: float | None = None, y2_v: float | None = None,
    ) -> dict[str, object]:
        if enabled:
            for key, value in (("x1_s", x1_s), ("x2_s", x2_s), ("y1_v", y1_v), ("y2_v", y2_v)):
                if value is not None:
                    self.cursors[key] = float(value)
            self.cursors.update({"enabled": True, "mode": "MAN"})
        else:
            self.cursors.update({"enabled": False, "mode": "OFF"})
        return self.cursors.copy()

    def setup_slot(self, action: str, slot: int) -> dict[str, object]:
        if slot not in range(10):
            raise ValueError("Setup slot must be between 0 and 9")
        normalized = action.lower()
        if normalized == "save":
            self.setup_slots[slot] = self.read_state()
            return {"action": normalized, "slot": slot, "slots": sorted(self.setup_slots)}
        if normalized == "recall":
            if slot not in self.setup_slots:
                raise ValueError(f"Setup slot {slot} is empty")
            self._restore_state(self.setup_slots[slot])
            return {"action": normalized, "slot": slot, "slots": sorted(self.setup_slots), "state": self.read_state()}
        raise ValueError("Setup action must be save or recall")

    def _restore_state(self, state: dict[str, object]) -> None:
        self.channels = {int(ch): dict(config) for ch, config in state["channels"].items()}
        self.timebase_s = float(state["timebase_s"])
        self.horizontal_position_s = float(state["horizontal_position_s"])
        self.trigger = dict(state["trigger"])
        self.acquisition_type = str(state["acquisition"])
        self.acquisition = str(state["acquisition_state"])
        self.math = dict(state["math"])
        self.fft = dict(state["fft"])
        self.cursors = dict(state["cursors"])
        self.wgen = dict(state["wgen"])

    def read_state(self) -> dict[str, object]:
        return {
            "channels": {key: value.copy() for key, value in self.channels.items()},
            "display_clear_count": self.display_clear_count,
            "setup_slots": sorted(self.setup_slots),
            "timebase_s": self.timebase_s,
            "horizontal_position_s": self.horizontal_position_s,
            "trigger": {**self.trigger, "force_count": self.force_trigger_count},
            "acquisition": self.acquisition_type,
            "acquisition_state": self.acquisition,
            "math": self.math.copy(),
            "fft": self.fft.copy(),
            "cursors": self.cursors.copy(),
            "wgen": self.wgen.copy(),
        }

    def set_trigger(
        self, channel: int, level_v: float, slope: str = "POS", sweep: str | None = None,
    ) -> dict[str, int | float | str]:
        self._validate_channel(channel)
        trigger_sweep = sweep.upper() if sweep is not None else self.trigger.get("sweep", "AUTO")
        self.trigger = {"mode": "EDGE", "channel": channel, "level_v": float(level_v),
                        "slope": slope.upper(), "sweep": trigger_sweep}
        return self.trigger.copy()

    def configure_wgen(
        self,
        enabled: bool,
        function: str = "SIN",
        freq_hz: float = 1000.0,
        vpp: float = 1.0,
        offset_v: float = 0.0,
    ) -> dict[str, bool | float | str]:
        self.wgen = {
            "enabled": enabled,
            "function": function.upper(),
            "freq_hz": float(freq_hz),
            "vpp": float(vpp),
            "offset_v": float(offset_v),
        }
        return self.wgen.copy()

    def safe_shutdown(self) -> None:
        self.wgen["enabled"] = False

    def close(self) -> None:
        self.safe_shutdown()
