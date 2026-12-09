"""Read-only, configuration-driven validation for scope tool arguments."""

from pathlib import Path
from copy import deepcopy
import math
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from .units import normalize_fgen_load, parse_dmm_range


class SafetyRefusalError(Exception):
    """Raised when a requested tool argument exceeds the configured limits."""


class MeasureArguments(BaseModel):
    model_config = ConfigDict(strict=True)

    channel: int
    quantity: str


class WaveformArguments(BaseModel):
    model_config = ConfigDict(strict=True)

    channel: int
    points: int


class TimebaseArguments(BaseModel):
    model_config = ConfigDict(strict=True)

    scale_s: float


class ChannelConfigArguments(BaseModel):
    model_config = ConfigDict(strict=True)

    channel: int
    scale_v: float | None
    coupling: str | None
    enabled: bool | None
    offset_v: float | None = None
    probe: float | None = None
    bw_limit: bool | None = None
    invert: bool | None = None


class TriggerArguments(BaseModel):
    model_config = ConfigDict(strict=True)

    channel: int
    level_v: float
    slope: str
    sweep: str | None = None


class WaveGeneratorArguments(BaseModel):
    model_config = ConfigDict(strict=True)

    enabled: bool
    function: str
    freq_hz: float
    vpp: float
    offset_v: float


class HorizontalPositionArguments(BaseModel):
    model_config = ConfigDict(strict=True)
    position_s: float


class MathArguments(BaseModel):
    model_config = ConfigDict(strict=True)
    operation: str
    enabled: bool
    source1: int
    source2: int


class FftArguments(BaseModel):
    model_config = ConfigDict(strict=True)
    enabled: bool
    source: int


class CursorArguments(BaseModel):
    model_config = ConfigDict(strict=True)
    enabled: bool
    x1_s: float | None = None
    x2_s: float | None = None
    y1_v: float | None = None
    y2_v: float | None = None


class SetupSlotArguments(BaseModel):
    model_config = ConfigDict(strict=True)
    action: str
    slot: int


class ModeArguments(BaseModel):
    model_config = ConfigDict(strict=True)
    mode: str


class SafetyValidator:
    """Validate scope calls against the limits file without modifying it."""

    def __init__(self, limits_path: str | Path | None = None) -> None:
        self._limits_path = Path(limits_path) if limits_path else Path(__file__).with_name("limits.yaml")
        with self._limits_path.open("r", encoding="utf-8") as stream:
            loaded: Any = yaml.safe_load(stream)
        if not isinstance(loaded, dict) or not isinstance(loaded.get("scope"), dict):
            raise ValueError(f"Invalid scope limits configuration: {self._limits_path}")
        bench = loaded.get("bench", {})
        if not isinstance(bench, dict):
            raise ValueError(f"Invalid bench safety configuration: {self._limits_path}")
        allow_simultaneous = bench.get("allow_simultaneous_sources", False)
        if not isinstance(allow_simultaneous, bool):
            raise ValueError("bench.allow_simultaneous_sources must be a YAML boolean")
        self._limits: dict[str, Any] = loaded

    def get_limits(self) -> dict[str, Any]:
        """Return a copy so callers cannot mutate the loaded configuration."""
        return deepcopy(self._limits)

    def get_source_policy(self) -> dict[str, Any]:
        """Return validated bench wiring policy, defaulting safely to single-source."""
        bench = self._limits.get("bench", {})
        allow_simultaneous = bool(bench.get("allow_simultaneous_sources", False))
        return {
            "allow_simultaneous_sources": allow_simultaneous,
            "mode": "multi_source" if allow_simultaneous else "single_source",
            "wiring_description": str(bench.get(
                "wiring_description",
                "Simultaneous source outputs are disabled by the bench policy." if not allow_simultaneous
                else "Simultaneous source outputs are enabled by the bench wiring policy.",
            )),
            "source_ids": ["psu", "fgen", "scope"],
            "dmm_resistance_requires_all_sources_off": True,
        }

    def _validate_channel(self, channel: int) -> None:
        allowed = self._limits["scope"]["valid_channels"]
        if channel not in allowed:
            raise SafetyRefusalError(f"Requested channel={channel}; allowed channels from limits.yaml: {allowed}")

    def validate_measure(self, channel: int, quantity: str) -> None:
        try:
            args = MeasureArguments(channel=channel, quantity=quantity)
        except ValidationError as exc:
            raise SafetyRefusalError(f"Invalid measure arguments channel={channel!r}, quantity={quantity!r}: {exc}") from exc
        self._validate_channel(args.channel)
        allowed = self._limits["scope"]["allowed_quantities"]
        if args.quantity not in allowed:
            raise SafetyRefusalError(
                f"Requested quantity={args.quantity!r}; allowed quantities from limits.yaml: {allowed}"
            )

    def validate_waveform(self, channel: int, points: int) -> None:
        try:
            args = WaveformArguments(channel=channel, points=points)
        except ValidationError as exc:
            raise SafetyRefusalError(f"Invalid waveform arguments channel={channel!r}, points={points!r}: {exc}") from exc
        self._validate_channel(args.channel)
        scope_limits = self._limits["scope"]
        minimum = scope_limits["min_waveform_points"]
        maximum = scope_limits["max_waveform_points"]
        if args.points < minimum or args.points > maximum:
            raise SafetyRefusalError(
                f"Requested points={args.points}; allowed waveform points from limits.yaml: {minimum} to {maximum}"
            )

    @staticmethod
    def _model(model_type: type[BaseModel], values: dict[str, Any], description: str) -> BaseModel:
        try:
            return model_type(**values)
        except ValidationError as exc:
            requested = ", ".join(f"{key}={value!r}" for key, value in values.items())
            raise SafetyRefusalError(f"Invalid {description} request ({requested}): {exc}") from exc

    @staticmethod
    def _range(name: str, value: float, minimum: float, maximum: float, units: str = "") -> None:
        if not math.isfinite(value) or value < minimum or value > maximum:
            suffix = f" {units}" if units else ""
            raise SafetyRefusalError(
                f"Requested {name}={value}; allowed range from limits.yaml is {minimum} to {maximum}{suffix}"
            )

    def validate_autoscale(self) -> None:
        """Preflight an argument-free autoscale against the configured scale policy."""
        scope = self._limits["scope"]
        if scope["min_timebase_s"] <= 0 or scope["max_timebase_s"] < scope["min_timebase_s"]:
            raise SafetyRefusalError("Autoscale refused: invalid timebase bounds in limits.yaml")
        if scope["min_vdiv"] <= 0 or scope["max_vdiv"] < scope["min_vdiv"]:
            raise SafetyRefusalError("Autoscale refused: invalid vertical scale bounds in limits.yaml")

    def validate_timebase(self, scale_s: float) -> None:
        args = self._model(TimebaseArguments, {"scale_s": scale_s}, "timebase")
        value = args.scale_s
        scope = self._limits["scope"]
        self._range("scale_s", value, scope["min_timebase_s"], scope["max_timebase_s"], "s/div")

    def validate_channel_config(
        self,
        channel: int,
        scale_v: float | None,
        coupling: str | None,
        enabled: bool | None,
        offset_v: float | None = None,
        probe: float | None = None,
        bw_limit: bool | None = None,
        invert: bool | None = None,
    ) -> None:
        args = self._model(ChannelConfigArguments, {
            "channel": channel, "scale_v": scale_v, "coupling": coupling, "enabled": enabled,
            "offset_v": offset_v, "probe": probe,
            "bw_limit": bw_limit, "invert": invert,
        }, "channel configuration")
        self._validate_channel(args.channel)
        settings = (args.scale_v, args.coupling, args.enabled, args.offset_v, args.probe, args.bw_limit, args.invert)
        if all(value is None for value in settings):
            raise SafetyRefusalError(
                f"scope_set_channel for CH{args.channel} has no setting to change. Pass at least one of "
                "enabled, scale_v, coupling, offset_v, probe, bw_limit, or invert; "
                f"to turn CH{args.channel} on, call scope_set_channel(channel={args.channel}, enabled=true)."
            )
        scope = self._limits["scope"]
        if args.scale_v is not None:
            self._range("scale_v", args.scale_v, scope["min_vdiv"], scope["max_vdiv"], "V/div")
        if args.coupling is not None:
            allowed = scope["allowed_couplings"]
            if args.coupling.upper() not in allowed:
                raise SafetyRefusalError(
                    f"Requested coupling={args.coupling!r}; allowed couplings from limits.yaml: {allowed}"
                )
        if args.offset_v is not None:
            self._range("offset_v", args.offset_v, scope["min_offset_v"], scope["max_offset_v"], "V")
        if args.probe is not None and args.probe not in scope["allowed_probe_attenuations"]:
            raise SafetyRefusalError(
                f"Requested probe attenuation={args.probe}; allowed values from limits.yaml: {scope['allowed_probe_attenuations']}"
            )

    def validate_trigger(self, channel: int, level_v: float, slope: str, sweep: str | None = None) -> None:
        args = self._model(TriggerArguments, {
            "channel": channel, "level_v": level_v, "slope": slope, "sweep": sweep,
        }, "trigger")
        self._validate_channel(args.channel)
        scope = self._limits["scope"]
        self._range("level_v", args.level_v, scope["min_trigger_level_v"], scope["max_trigger_level_v"], "V")
        allowed = scope["allowed_trigger_slopes"]
        if args.slope.upper() not in allowed:
            raise SafetyRefusalError(
                f"Requested slope={args.slope!r}; allowed trigger slopes from limits.yaml: {allowed}"
            )
        if args.sweep is not None and args.sweep.upper() not in scope["allowed_trigger_sweeps"]:
            raise SafetyRefusalError(
                f"Requested trigger sweep={args.sweep!r}; allowed values from limits.yaml: {scope['allowed_trigger_sweeps']}"
            )

    def validate_wgen(
        self,
        enabled: bool,
        function: str,
        freq_hz: float,
        vpp: float,
        offset_v: float,
    ) -> None:
        args = self._model(WaveGeneratorArguments, {
            "enabled": enabled, "function": function, "freq_hz": freq_hz,
            "vpp": vpp, "offset_v": offset_v,
        }, "wave generator")
        limits = self._limits["scope"]["wgen"]
        allowed = limits["allowed_functions"]
        if args.function.upper() not in allowed:
            raise SafetyRefusalError(
                f"Requested function={args.function!r}; allowed functions from limits.yaml: {allowed}"
            )
        self._range("freq_hz", args.freq_hz, limits["min_freq_hz"], limits["max_freq_hz"], "Hz")
        self._range("vpp", args.vpp, limits["min_vpp"], limits["max_vpp"], "Vpp")
        self._range("offset_v", args.offset_v, limits["min_offset_v"], limits["max_offset_v"], "V")

    def validate_psu(self, device_limits: dict[str, Any], voltage_v: float, current_limit_a: float,
                     ovp_level_v: float | None = None) -> None:
        if not math.isfinite(voltage_v) or not device_limits["min_voltage_v"] <= voltage_v <= device_limits["max_voltage_v"]:
            raise SafetyRefusalError(
                f"Requested voltage_v={voltage_v}; allowed range from limits.yaml is "
                f"{device_limits['min_voltage_v']} to {device_limits['max_voltage_v']} V"
            )
        if not math.isfinite(current_limit_a) or not device_limits["min_current_limit_a"] <= current_limit_a <= device_limits["max_current_limit_a"]:
            raise SafetyRefusalError(
                f"Requested current_limit_a={current_limit_a}; allowed range from limits.yaml is "
                f"{device_limits['min_current_limit_a']} to {device_limits['max_current_limit_a']} A"
            )
        if ovp_level_v is not None:
            self._range("ovp_level_v", ovp_level_v, device_limits["min_ovp_v"], device_limits["max_ovp_v"], "V")

    def validate_fgen(self, device_limits: dict[str, Any], function: str, freq_hz: float,
                      vpp: float, offset_v: float, load: str,
                      phase_deg: float = 0.0, duty_cycle: float = 50.0) -> None:
        allowed = device_limits["allowed_functions"]
        normalized = function.upper()
        if normalized not in allowed:
            raise SafetyRefusalError(f"Requested function={function!r}; allowed functions from limits.yaml: {allowed}")
        if normalized not in {"DC", "NOIS"}:
            self._range("freq_hz", freq_hz, device_limits["min_freq_hz"], device_limits["max_freq_hz"], "Hz")
        self._range("vpp", vpp, device_limits["min_vpp"], device_limits["max_vpp"], "Vpp")
        self._range("offset_v", offset_v, device_limits["min_offset_v"], device_limits["max_offset_v"], "V")
        self._range("phase_deg", phase_deg, device_limits["min_phase_deg"], device_limits["max_phase_deg"], "degrees")
        if normalized in {"SQU", "RAMP", "PULS"}:
            self._range("duty_cycle", duty_cycle, device_limits["min_duty_cycle"], device_limits["max_duty_cycle"], "%")
        try:
            normalized_load = normalize_fgen_load(load)
        except ValueError as exc:
            raise SafetyRefusalError(str(exc)) from exc
        allowed_loads = [str(value).upper() for value in device_limits["allowed_loads"]]
        load_allowed = normalized_load in allowed_loads
        if not load_allowed:
            try:
                requested_load = float(normalized_load)
                load_allowed = any(
                    math.isclose(requested_load, float(allowed), rel_tol=1e-12, abs_tol=1e-12)
                    for allowed in allowed_loads
                    if allowed != "INF"
                )
            except ValueError:
                load_allowed = False
        if not load_allowed:
            raise SafetyRefusalError(f"Requested load={load!r}; allowed output loads from limits.yaml: {allowed_loads}")

    def validate_dmm_function(self, device_limits: dict[str, Any], function: str) -> None:
        allowed = device_limits["allowed_functions"]
        if function not in allowed:
            raise SafetyRefusalError(f"Requested DMM function={function!r}; allowed functions from limits.yaml: {allowed}")

    def validate_dmm_settings(self, device_limits: dict[str, Any], function: str, range_value: str | float,
                              nplc: float, trigger: str, null_offset_v: float) -> None:
        self.validate_dmm_function(device_limits, function)
        parsed_range = parse_dmm_range(range_value, function)
        if parsed_range != "AUTO":
            maximum = device_limits["max_voltage_v"] if function == "DCV" else device_limits["max_resistance_ohm"]
            self._range("range", parsed_range, 0.001, maximum,
                        "V" if function == "DCV" else "ohm")
        if nplc not in device_limits["allowed_nplc"]:
            raise SafetyRefusalError(f"Requested NPLC={nplc}; allowed values from limits.yaml: {device_limits['allowed_nplc']}")
        if trigger not in device_limits["allowed_trigger_modes"]:
            raise SafetyRefusalError(f"Requested trigger={trigger!r}; allowed values from limits.yaml: {device_limits['allowed_trigger_modes']}")
        self._range("null_offset_v", null_offset_v, -device_limits["max_null_offset_v"],
                    device_limits["max_null_offset_v"], "V")

    def validate_default_setup(self) -> None:
        return None

    def validate_clear_display(self) -> None:
        return None

    def validate_horizontal_position(self, position_s: float) -> None:
        args = self._model(HorizontalPositionArguments, {"position_s": position_s}, "horizontal position")
        scope = self._limits["scope"]
        self._range("position_s", args.position_s, scope["min_horizontal_position_s"],
                    scope["max_horizontal_position_s"], "s")

    def validate_acquisition_type(self, mode: str) -> None:
        args = self._model(ModeArguments, {"mode": mode}, "acquisition type")
        allowed = self._limits["scope"]["allowed_acquisition_types"]
        if args.mode.upper() not in allowed:
            raise SafetyRefusalError(f"Requested acquisition type={mode!r}; allowed values from limits.yaml: {allowed}")

    def validate_trigger_sweep(self, mode: str) -> None:
        args = self._model(ModeArguments, {"mode": mode}, "trigger sweep")
        allowed = self._limits["scope"]["allowed_trigger_sweeps"]
        if args.mode.upper() not in allowed:
            raise SafetyRefusalError(f"Requested trigger sweep={mode!r}; allowed values from limits.yaml: {allowed}")

    def validate_force_trigger(self) -> None:
        return None

    def validate_math(self, operation: str, enabled: bool, source1: int, source2: int) -> None:
        args = self._model(MathArguments, {"operation": operation, "enabled": enabled,
                                           "source1": source1, "source2": source2}, "math")
        allowed = self._limits["scope"]["allowed_math_operations"]
        if args.operation.upper() not in allowed:
            raise SafetyRefusalError(f"Requested math operation={operation!r}; allowed operations from limits.yaml: {allowed}")
        self._validate_channel(args.source1)
        self._validate_channel(args.source2)

    def validate_fft(self, enabled: bool, source: int) -> None:
        args = self._model(FftArguments, {"enabled": enabled, "source": source}, "FFT")
        self._validate_channel(args.source)

    def validate_cursors(
        self, enabled: bool, x1_s: float | None, x2_s: float | None,
        y1_v: float | None, y2_v: float | None,
    ) -> None:
        args = self._model(CursorArguments, {"enabled": enabled, "x1_s": x1_s,
                                            "x2_s": x2_s, "y1_v": y1_v, "y2_v": y2_v}, "cursor")
        scope = self._limits["scope"]
        for name, value in (("x1_s", args.x1_s), ("x2_s", args.x2_s)):
            if value is not None:
                self._range(name, value, scope["min_cursor_x"], scope["max_cursor_x"], "s or Hz")
        for name, value in (("y1_v", args.y1_v), ("y2_v", args.y2_v)):
            if value is not None:
                self._range(name, value, scope["min_cursor_y"], scope["max_cursor_y"], "V")

    def validate_setup_slot(self, action: str, slot: int) -> None:
        args = self._model(SetupSlotArguments, {"action": action, "slot": slot}, "setup slot")
        scope = self._limits["scope"]
        if args.action.lower() not in {"save", "recall"}:
            raise SafetyRefusalError("Setup action must be save or recall")
        if not scope["setup_slot_min"] <= args.slot <= scope["setup_slot_max"]:
            raise SafetyRefusalError(
                f"Requested setup slot={args.slot}; allowed slots from limits.yaml are "
                f"{scope['setup_slot_min']} to {scope['setup_slot_max']}"
            )
