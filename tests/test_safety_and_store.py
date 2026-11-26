"""Offline safety and SQLite persistence gate."""

import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from data import DataStore
from drivers.factory import get_scope
from safety import SafetyRefusalError, SafetyValidator


def assert_refused(callable_, expected_text: str) -> None:
    try:
        callable_()
    except SafetyRefusalError as exc:
        assert expected_text in str(exc), str(exc)
    else:
        raise AssertionError("Expected SafetyRefusalError")


def main() -> None:
    validator = SafetyValidator()
    validator.validate_measure(1, "vpp")
    validator.validate_waveform(4, 500)
    assert_refused(lambda: validator.validate_measure(9, "vpp"), "channel=9")
    assert_refused(lambda: validator.validate_measure(0, "vpp"), "channel=0")
    assert_refused(lambda: validator.validate_waveform(1, 5000), "1000")
    assert_refused(lambda: validator.validate_waveform(1, 5), "10")
    assert_refused(lambda: validator.validate_measure(1, "dc_current"), "vpp")

    with TemporaryDirectory(prefix="benchbridge-stage3-") as temp_dir:
        base = Path(temp_dir)
        db_path = base / "test_bench.db"
        screenshot_path = base / "simulated_scope.png"
        with get_scope("sim") as scope:
            screenshot = Path(scope.screenshot(str(screenshot_path)))
            measurement = scope.measure(1, "frequency")

        with DataStore(db_path) as store:
            run_id = store.start_run("stage3 offline verification", backend="sim")
            ok_call = store.log_call(
                run_id, "measure", {"channel": 1, "quantity": "frequency"},
                "ok", measurement, None, 1.25,
            )
            refused_call = store.log_call(
                run_id, "measure", {"channel": 9, "quantity": "vpp"},
                "refused", None, "Requested channel=9; allowed channels from limits.yaml: [1, 2, 3, 4]", 0.4,
            )
            store.log_measurement(
                ok_call, "scope", measurement["quantity"], float(measurement["value"]),
                str(measurement["unit"]), {"channel": 1, "backend": "sim"},
            )
            artifact_id = store.log_artifact(ok_call, str(screenshot))

        connection = sqlite3.connect(db_path)
        try:
            assert connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
            assert connection.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 2
            assert connection.execute("SELECT COUNT(*) FROM measurements").fetchone()[0] == 1
            assert connection.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 1
            run = connection.execute(
                "SELECT task, model_name, backend, operator FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            assert run == ("stage3 offline verification", "manual", "sim", "local")
            statuses = connection.execute(
                "SELECT status FROM calls ORDER BY id"
            ).fetchall()
            assert statuses == [("ok",), ("refused",)]
            arguments = json.loads(connection.execute(
                "SELECT arguments_json FROM calls WHERE id = ?", (ok_call,)
            ).fetchone()[0])
            assert arguments == {"channel": 1, "quantity": "frequency"}
            stored_measurement = connection.execute(
                "SELECT instrument_id, quantity, value, unit FROM measurements WHERE call_id = ?",
                (ok_call,),
            ).fetchone()
            assert stored_measurement == (
                "scope", "frequency", float(measurement["value"]), str(measurement["unit"])
            )
            artifact = connection.execute(
                "SELECT id, path, sha256 FROM artifacts"
            ).fetchone()
            assert artifact[0] == artifact_id
            assert artifact[1] == str(screenshot)
            assert len(artifact[2]) == 64
            assert artifact[2] == hashlib.sha256(screenshot.read_bytes()).hexdigest()
        finally:
            connection.close()

    print("Safety/store gate passed: 5 refusals checked; 1 run, 2 calls, 1 measurement, 1 artifact.")


if __name__ == "__main__":
    main()
