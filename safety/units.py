"""Small, strict unit parser for instrument values accepted from tool calls."""

from __future__ import annotations

import math
import re
from typing import Any


_NUMBER_AND_UNIT = re.compile(
    r"^\s*(?P<number>[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(?P<unit>.*?)\s*$"
)


def parse_dmm_range(value: Any, function: str) -> str | float:
    """Parse a DMM range as AUTO or base-unit magnitude (V or ohms).

    Voltage accepts V, mV, uV/µV and kV. Resistance accepts ohm/Ω,
    kohm/kΩ and Mohm/MΩ; a bare ``k`` or ``M`` suffix means kΩ or MΩ.
    Plain numbers are already in the selected function's base unit.
    """
    if value is None or (isinstance(value, str) and value.strip().upper() == "AUTO"):
        return "AUTO"
    mode = str(function).strip().upper()
    if mode not in {"DCV", "RES"}:
        raise ValueError(f"Unsupported DMM function for range parsing: {function!r}")
    if isinstance(value, bool):
        raise ValueError("DMM range must be a number with optional units, or AUTO")
    if isinstance(value, (int, float)):
        magnitude = float(value)
    elif isinstance(value, str):
        match = _NUMBER_AND_UNIT.fullmatch(value)
        if not match:
            raise ValueError(f"Invalid DMM range {value!r}; use a number with units or AUTO")
        try:
            magnitude = float(match.group("number"))
        except ValueError as exc:
            raise ValueError(f"Invalid DMM range {value!r}") from exc
        unit = match.group("unit").strip()
        if mode == "DCV":
            voltage_units = {
                "": 1.0, "V": 1.0, "v": 1.0,
                "mV": 1e-3, "mv": 1e-3, "uV": 1e-6, "uv": 1e-6,
                "µV": 1e-6, "µv": 1e-6, "μV": 1e-6, "μv": 1e-6,
                "kV": 1e3, "KV": 1e3, "kv": 1e3, "MV": 1e6,
            }
            multiplier = voltage_units.get(unit)
            if multiplier is None:
                raise ValueError(f"Range {value!r} is not a voltage range; use V, mV, or AUTO")
        else:
            resistance_units = {
                "": 1.0, "ohm": 1.0, "ohms": 1.0, "ω": 1.0,
                "kohm": 1e3, "kOhm": 1e3, "KOhm": 1e3, "kohms": 1e3,
                "kΩ": 1e3, "KΩ": 1e3, "k": 1e3, "K": 1e3,
                "Mohm": 1e6, "MOhm": 1e6, "MΩ": 1e6,
                "mohm": 1e-3, "mOhm": 1e-3, "mΩ": 1e-3,
            }
            multiplier = resistance_units.get(unit)
            if multiplier is None:
                raise ValueError(f"Range {value!r} is not a resistance range; use ohm, kohm, or AUTO")
        magnitude *= multiplier
    else:
        raise ValueError("DMM range must be a number with optional units, or AUTO")

    if not math.isfinite(magnitude):
        raise ValueError("DMM range must be finite")
    return magnitude


def normalize_fgen_load(value: Any) -> str:
    """Normalize common high-impedance and 50-ohm load names to SCPI values."""
    text = str(value).strip().upper()
    compact = re.sub(r"[\s_]+", " ", text)
    if compact in {
        "INF", "INFINITY", "INFINITE", "HIGH", "HIGH Z", "HIGH-Z", "HIGHZ",
        "HIGH IMPEDANCE", "HIGH-IMPEDANCE", "OPEN", "OPEN CIRCUIT",
    }:
        return "INF"
    if compact in {"50", "50 OHM", "50 OHMS", "50Ω", "50 Ω"}:
        return "50"
    try:
        numeric = float(text)
    except ValueError:
        numeric = math.nan
    if math.isfinite(numeric) and math.isclose(numeric, 50.0, rel_tol=1e-12, abs_tol=1e-12):
        return "50"
    raise ValueError(
        f"Unsupported function-generator load {value!r}; use 'INF' (high impedance / high-Z) or '50' (50 ohms)."
    )
