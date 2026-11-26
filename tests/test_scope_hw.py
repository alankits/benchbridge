"""Explicit hardware gate for the live DSOX1204G (requires the bench LAN)."""

import math
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from drivers import ScopeDriver


def main() -> None:
    with ScopeDriver() as scope:
        identity = scope.identity()
        measurements = {
            quantity: scope.measure(1, quantity)
            for quantity in ("vpp", "frequency", "vrms", "mean")
        }
        screenshot = Path(scope.screenshot("data/screenshots/stage1_test.png"))
        waveform = scope.waveform(1, points=500)

    print(f"Identity: {identity}")
    print("CH1: " + ", ".join(
        f"{name}={measurement['value']:.6g} {measurement['unit']}"
        for name, measurement in measurements.items()
    ))
    print(f"Screenshot: {screenshot} ({screenshot.stat().st_size} bytes)")
    finite_voltages = all(math.isfinite(value) for value in waveform["voltage_v"])
    print(f"Waveform: {waveform['points']} points; finite voltages={finite_voltages}")

    assert "CN61037232" in identity, identity
    frequency = float(measurements["frequency"]["value"])
    assert 900 <= frequency <= 1100, f"CH1 frequency out of range: {frequency} Hz"
    assert screenshot.is_file() and screenshot.stat().st_size > 10 * 1024
    assert waveform["points"] > 0
    assert finite_voltages


if __name__ == "__main__":
    main()
