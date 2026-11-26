"""Offline gate for the simulated scope backend."""

import inspect
import math
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from drivers.factory import get_scope
from drivers.scope import ScopeDriver


def main() -> None:
    method_names = (
        "__enter__", "__exit__", "identity", "drain_errors", "measure", "screenshot", "waveform",
        "close", "default_setup", "clear_display", "set_horizontal_position", "set_acquisition_type",
        "set_trigger_sweep", "force_trigger", "configure_math", "configure_fft", "configure_cursors",
        "setup_slot", "read_state", "set_trigger",
    )
    with get_scope("sim") as scope:
        assert scope.identity() == "KEYSIGHT TECHNOLOGIES,DSOX1204G,SIM0000001,SIM-1.0"
        assert scope.drain_errors() == []
        for name in method_names:
            sim_signature = inspect.signature(getattr(type(scope), name))
            hardware_signature = inspect.signature(getattr(ScopeDriver, name))
            assert tuple(sim_signature.parameters) == tuple(hardware_signature.parameters), (
                name, sim_signature, hardware_signature
            )

        measurements = {
            quantity: scope.measure(1, quantity)
            for quantity in ("frequency", "vpp", "vrms", "mean", "phase")
        }
        assert 990 <= float(measurements["frequency"]["value"]) <= 1010
        assert 2.3 <= float(measurements["vpp"]["value"]) <= 2.7
        assert math.isfinite(float(measurements["vrms"]["value"]))
        assert math.isfinite(float(measurements["mean"]["value"]))
        assert math.isfinite(float(measurements["phase"]["value"]))

        waveform = scope.waveform(1, points=500)
        assert waveform["points"] == 500
        assert len(waveform["time_s"]) == len(waveform["voltage_v"]) == 500
        assert all(math.isfinite(value) for value in waveform["voltage_v"])
        screenshot = Path(scope.screenshot("data/screenshots/stage2_sim_test.png"))

        try:
            scope.measure(1, "not-a-measurement")
        except ValueError:
            pass
        else:
            raise AssertionError("Invalid quantity did not raise ValueError")

    assert screenshot.is_file() and screenshot.stat().st_size > 10 * 1024
    assert screenshot.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    print(
        "Simulator gate passed: "
        f"frequency={measurements['frequency']['value']:.2f} Hz, "
        f"vpp={measurements['vpp']['value']:.3f} V, "
        f"waveform={waveform['points']} points, "
        f"screenshot={screenshot.stat().st_size} bytes"
    )


if __name__ == "__main__":
    main()
