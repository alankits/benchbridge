"""Control-surface and safety gate for simulator or live DSOX1204G."""

import argparse
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.mcp_server import EXPECTED_TOOLS, create_server


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hardware", action="store_true", help="run on the connected DSOX1204G")
    args = parser.parse_args()
    backend = "hardware" if args.hardware else "sim"
    original_cwd = Path.cwd()

    with TemporaryDirectory(prefix="benchbridge-control-") as temp_dir:
        temp = Path(temp_dir)
        try:
            os.chdir(temp)
            service = create_server(backend=backend, db_path=str(temp / "control.db"))
            try:
                tools = {tool.name for tool in service.mcp._tool_manager.list_tools()}
                assert tools == EXPECTED_TOOLS and len(tools) == len(EXPECTED_TOOLS), tools

                timebase = service.scope_set_timebase(0.001)
                channel = service.scope_set_channel(1, scale_v=0.5, coupling="DC", enabled=True)
                trigger = service.scope_set_trigger(1, level_v=1.25, slope="POS")
                autoscale = service.scope_autoscale()
                for result in (timebase, channel, trigger, autoscale):
                    assert result["status"] == "ok" and result["call_id"] > 0, result

                wgen = service.scope_wgen(True, "SIN", 2000.0, 2.0, 0.25)
                assert wgen["status"] == "ok" and wgen["call_id"] > 0, wgen
                assert wgen["enabled"] is True
                if backend == "sim":
                    frequency = service.scope_measure(1, "frequency")
                    vpp = service.scope_measure(1, "vpp")
                    mean = service.scope_measure(1, "mean")
                    wave = service.scope_waveform(1, 500)
                    assert 1950 <= frequency["data"]["value"] <= 2050, frequency
                    assert 1.9 <= vpp["data"]["value"] <= 2.1, vpp
                    assert 0.20 <= mean["data"]["value"] <= 0.30, mean
                    assert wave["status"] == "ok" and wave["points"] == 500, wave

                wgen_off = service.scope_wgen(False, "SIN", 2000.0, 2.0, 0.25)
                assert wgen_off["status"] == "ok" and wgen_off["enabled"] is False, wgen_off

                refused = [
                    service.scope_set_timebase(999.0),
                    service.scope_set_channel(1, scale_v=50.0),
                    service.scope_wgen(True, "SIN", 1000.0, vpp=12.0),
                ]
                for response in refused:
                    assert response["status"] == "refused" and response["call_id"] > 0, response
                    assert response["reason"]

                connection = sqlite3.connect(temp / "control.db")
                try:
                    assert connection.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == (
                        13 if backend == "sim" else 9
                    )
                    assert connection.execute(
                        "SELECT COUNT(*) FROM calls WHERE status = 'refused'"
                    ).fetchone()[0] == 3
                    assert connection.execute(
                        "SELECT COUNT(*) FROM calls WHERE status = 'ok'"
                    ).fetchone()[0] == (10 if backend == "sim" else 6)
                    assert connection.execute("SELECT COUNT(*) FROM calls WHERE duration_ms < 0").fetchone()[0] == 0
                finally:
                    connection.close()
                print(
                    f"Scope control gate passed ({backend}): {len(EXPECTED_TOOLS)} MCP tools; controls and Gen Out off; "
                    "3 safety refusals logged."
                )
            finally:
                service.close()
        finally:
            os.chdir(original_cwd)


if __name__ == "__main__":
    main()
