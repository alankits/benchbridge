"""Offline end-to-end smoke test of the BenchBridge MCP tool set."""

import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.mcp_server import EXPECTED_TOOLS, create_server


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hardware", action="store_true", help="run against the live DSOX1204G")
    args = parser.parse_args()
    backend = "hardware" if args.hardware else "sim"

    original_cwd = Path.cwd()
    with TemporaryDirectory(prefix="benchbridge-stage4-") as temp_dir:
        temp = Path(temp_dir)
        db_path = temp / "bench.db"
        try:
            import os
            os.chdir(temp)
            service = create_server(backend=backend, db_path=str(db_path))
            try:
                registered = {tool.name for tool in service.mcp._tool_manager.list_tools()}
                assert registered == EXPECTED_TOOLS, registered
                assert not any("scpi" in name.lower() for name in registered)

                status = service.bench_status()
                assert status["status"] == "ok" and status["call_id"] > 0
                assert status["backend"] == backend
                assert status["run_id"] == service.run_id
                assert "DSOX1204G" in status["identity"]
                assert "scope" in status["limits"]

                frequency = service.scope_measure(1, "frequency")
                vpp = service.scope_measure(1, "vpp")
                assert frequency["status"] == vpp["status"] == "ok"
                assert frequency["data"]["quantity"] == "frequency"
                assert vpp["data"]["quantity"] == "vpp"

                waveform = service.scope_waveform(1, 500)
                assert waveform["status"] == "ok"
                assert waveform["points"] == len(waveform["time_s"]) == len(waveform["voltage_v"]) == 500
                assert waveform["min_v"] <= waveform["max_v"]

                screenshot = service.scope_screenshot()
                assert screenshot["status"] == "ok" and screenshot["call_id"] > 0
                assert Path(screenshot["path"]).is_file()
                assert Path(screenshot["path"]).name.startswith(f"run_{service.run_id}_call_")

                note = service.log_note("stage 4 test")
                assert note["status"] == "ok" and note["run_id"] == service.run_id
                assert note["call_id"] > 0

                refused_measure = service.scope_measure(9, "vpp")
                refused_waveform = service.scope_waveform(1, 5000)
                for refused in (refused_measure, refused_waveform):
                    assert refused["status"] == "refused"
                    assert refused["call_id"] > 0
                    assert refused["reason"]

                service.close()
                service = None

                connection = sqlite3.connect(db_path)
                try:
                    assert connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
                    assert connection.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 8
                    assert connection.execute(
                        "SELECT status, COUNT(*) FROM calls GROUP BY status ORDER BY status"
                    ).fetchall() == [("ok", 6), ("refused", 2)]
                    assert connection.execute("SELECT COUNT(*) FROM measurements").fetchone()[0] == 2
                    assert connection.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 1
                    note_args = json.loads(connection.execute(
                        "SELECT arguments_json FROM calls WHERE tool = 'log_note'"
                    ).fetchone()[0])
                    assert note_args == {"text": "stage 4 test"}
                    artifact = connection.execute("SELECT path, sha256 FROM artifacts").fetchone()
                    assert artifact[0] == screenshot["path"]
                    assert len(artifact[1]) == 64
                    assert artifact[1] == hashlib.sha256(Path(artifact[0]).read_bytes()).hexdigest()
                finally:
                    connection.close()
            finally:
                if service is not None:
                    service.close()
        finally:
            os.chdir(original_cwd)

    print(f"MCP server gate passed ({backend}): {len(EXPECTED_TOOLS)} tools; 8 calls (6 ok, 2 refused); 2 measurements; 1 artifact.")


if __name__ == "__main__":
    main()
