"""Analysis for the sweep skills: fits, cutoff and peak, simple classification.

Pure functions on measured tables, so they run the same on the simulator and
the hardware and can be unit tested.
"""

from __future__ import annotations

import math
from typing import Any


# Below this the E36103B current readback is noise (it read 0.1 mA with nothing connected).
NO_CURRENT_A = 5e-4


def log_spaced_frequencies(start_hz: float, stop_hz: float, points_per_decade: int) -> list[float]:
    """Frequencies from start to stop, points_per_decade per decade, ends included."""
    if start_hz <= 0 or stop_hz <= start_hz:
        raise ValueError("need 0 < start_hz < stop_hz")
    decades = math.log10(stop_hz / start_hz)
    count = max(2, int(round(decades * points_per_decade)) + 1)
    return [round(start_hz * 10 ** (decades * index / (count - 1)), 6) for index in range(count)]


def linear_steps(start_v: float, stop_v: float, step_v: float) -> list[float]:
    if step_v <= 0 or stop_v < start_v:
        raise ValueError("need step_v > 0 and stop_v >= start_v")
    count = int(math.floor((stop_v - start_v) / step_v + 1e-9)) + 1
    values = [round(start_v + index * step_v, 9) for index in range(count)]
    if stop_v - values[-1] > 1e-9:
        values.append(round(stop_v, 9))
    return values


def _diode_kind(knee_v: float) -> str:
    """Name the part from its turn-on voltage (typical values; colours overlap)."""
    if knee_v < 1.2:
        return "a silicon diode (such as a 1N4148)"
    if knee_v < 2.4:
        return "an LED (likely red, orange, yellow or green)"
    if knee_v < 3.6:
        return "an LED (likely blue or white)"
    return "a diode-like part with a high turn-on voltage"


def analyse_iv(points: list[dict[str, Any]], knee_current_a: float = 1e-3) -> dict[str, Any]:
    """Line fit through the origin (resistance), fit quality and the knee voltage.

    Uses the device voltage (DMM if present, else the PSU readback) and the PSU
    current. Points in constant-current mode are left out of the fit.
    """
    usable = [(float(p["device_v"]), float(p["current_a"])) for p in points
              if p.get("device_v") is not None and p.get("current_a") is not None and p.get("regulation") != "CC"]
    result: dict[str, Any] = {"points_used": len(usable)}
    knee = next((v for v, i in usable if i >= knee_current_a), None)
    result["knee_v_at_1mA"] = knee
    result["max_current_a"] = max((i for _v, i in usable), default=None)
    result["reached_current_limit"] = any(p.get("regulation") == "CC" for p in points)
    conducting = [(v, i) for v, i in usable if v > 0]
    if len(conducting) >= 2 and sum(i * i for _v, i in conducting) > 0:
        # V = R * I through the origin; fit quality from the residual.
        r_ohm = sum(v * i for v, i in conducting) / sum(i * i for _v, i in conducting)
        residual = math.sqrt(sum((v - r_ohm * i) ** 2 for v, i in conducting) / len(conducting))
        span = max(v for v, _i in conducting)
        result["linear_fit_ohm"] = r_ohm
        result["linear_fit_residual_fraction"] = residual / span if span else None
        result["looks_linear"] = (result["linear_fit_residual_fraction"] or 1.0) < 0.02 and max(
            i for _v, i in conducting) > NO_CURRENT_A
    else:
        result.update({"linear_fit_ohm": None, "linear_fit_residual_fraction": None, "looks_linear": False})
    limited = [float(p["device_v"]) for p in points
               if p.get("regulation") == "CC" and p.get("device_v") is not None]
    if (not usable or (result["max_current_a"] or 0.0) < NO_CURRENT_A) and limited:
        # Jumped straight from no current to the limit between two steps (LED, diode).
        result["summary"] = (f"non-linear: no current up to {max((v for v, _i in usable), default=0.0):.3g} V, "
                             f"then at the current limit by {min(limited):.3g} V: diode-like, probably "
                             f"{_diode_kind(min(limited))} (use a finer step for the knee)")
    elif not usable or (result["max_current_a"] or 0.0) < NO_CURRENT_A:
        result["summary"] = ("no measurable current: open circuit, reversed diode or LED, a capacitor (it passes "
                             "no DC current; use a frequency sweep to see it), or a knee above the sweep")
    elif result["looks_linear"]:
        result["summary"] = f"straight line through zero: about {result['linear_fit_ohm']:.4g} ohm"
    elif knee is not None:
        result["summary"] = f"non-linear: current starts near {knee:.3g} V (1 mA): probably {_diode_kind(knee)}"
    else:
        result["summary"] = "non-linear, current stays below 1 mA"
    return result


def _crossing(f1: float, g1: float, f2: float, g2: float, target: float) -> float:
    """Frequency where gain crosses target, interpolated on log(f) and dB."""
    db1, db2, dbt = (20 * math.log10(max(x, 1e-12)) for x in (g1, g2, target))
    if db2 == db1:
        return f1
    fraction = (dbt - db1) / (db2 - db1)
    return 10 ** (math.log10(f1) + fraction * (math.log10(f2) - math.log10(f1)))


def analyse_frequency_response(points: list[dict[str, Any]]) -> dict[str, Any]:
    """Peak, -3 dB points and a first guess at the filter type from a gain table."""
    usable = [p for p in points if p.get("gain") is not None]
    if len(usable) < 3:
        return {"points_used": len(usable), "type_guess": "not determined",
                "summary": "too few valid points (is the output connected to scope CH2?)"}
    freqs = [float(p["freq_hz"]) for p in usable]
    gains = [float(p["gain"]) for p in usable]
    peak_index = max(range(len(gains)), key=gains.__getitem__)
    peak_gain = gains[peak_index]
    target = peak_gain / math.sqrt(2)
    lower = upper = None
    for index in range(peak_index, 0, -1):
        if gains[index - 1] < target <= gains[index]:
            lower = _crossing(freqs[index - 1], gains[index - 1], freqs[index], gains[index], target)
            break
    for index in range(peak_index, len(gains) - 1):
        if gains[index] >= target > gains[index + 1]:
            upper = _crossing(freqs[index], gains[index], freqs[index + 1], gains[index + 1], target)
            break
    flatness = max(gains) / max(min(gains), 1e-12)
    if flatness < 1.12:                                     # under 1 dB of change
        type_guess = "flat (no filtering in range)"
    elif lower is None and upper is not None:
        type_guess = "low-pass"
    elif lower is not None and upper is None:
        type_guess = "high-pass"
    elif lower is not None and upper is not None:
        type_guess = "band-pass"
    else:
        type_guess = "not determined"
    result: dict[str, Any] = {
        "points_used": len(usable), "peak_gain": peak_gain, "peak_freq_hz": freqs[peak_index],
        "peak_gain_db": 20 * math.log10(max(peak_gain, 1e-12)),
        "lower_3db_hz": lower, "upper_3db_hz": upper, "type_guess": type_guess,
        "low_freq_gain": gains[0], "high_freq_gain": gains[-1],
    }
    if type_guess == "band-pass" and lower and upper:
        result["centre_freq_hz"] = math.sqrt(lower * upper)
        result["q"] = result["centre_freq_hz"] / (upper - lower)
    phase_at = {"low-pass": upper, "high-pass": lower}.get(type_guess)
    if phase_at:
        nearest = min(usable, key=lambda p: abs(math.log10(float(p["freq_hz"]) / phase_at)))
        result["phase_near_cutoff_deg"] = nearest.get("phase_deg")
    summary = {"low-pass": f"low-pass, -3 dB at {upper or 0:.4g} Hz",
               "high-pass": f"high-pass, -3 dB at {lower or 0:.4g} Hz",
               "band-pass": f"band-pass, peak {peak_gain:.3g} at {freqs[peak_index]:.4g} Hz"}.get(type_guess, type_guess)
    result["summary"] = summary + " (sweep resolution limits the accuracy; run a finer sweep around it)"
    return result
