"""Safety watchdog: turn every source output off when the bench server stops.

Runs as its own process (started by web/start.sh). Once a second it asks the
API for /api/health. After the server has answered at least once, a silence
longer than the trip time opens fresh VISA connections to the PSU, the
function generator and the oscilloscope, and switches every source output off
without going through the server. It also does this when it is told to stop
while the server is already down, so stopping the bench never leaves an
output on.

    python -m safety.watchdog --backend hardware
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any, Callable
from urllib.error import URLError
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from drivers.factory import load_inventory  # noqa: E402

LOG = logging.getLogger("benchbridge.watchdog")
SIM_HEARTBEAT_TIMEOUT_S = 2.5


def renew_sim_heartbeat(path: Path) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(str(time.monotonic()), encoding="ascii")
    temporary.replace(path)


def sim_heartbeat_fresh(path: Path, timeout_s: float = SIM_HEARTBEAT_TIMEOUT_S) -> bool:
    try:
        age = time.monotonic() - float(path.read_text(encoding="ascii"))
    except (OSError, ValueError):
        return False
    return 0 <= age < timeout_s

# (device type, commands that switch the outputs off, query and accepted OFF replies)
OFF_COMMANDS: dict[str, tuple[list[str], list[tuple[str, set[str]]]]] = {
    "psu": ([":OUTP OFF"], [(":OUTP?", {"0", "OFF"})]),
    "fgen": ([":OUTP1 OFF", ":OUTP2 OFF"], [(":OUTP1?", {"0", "OFF"}), (":OUTP2?", {"0", "OFF"})]),
    "oscilloscope": ([":WGEN:OUTP 0"], [(":WGEN:OUTP?", {"0", "OFF"})]),
}


def server_alive(url: str, timeout_s: float = 1.0) -> bool:
    try:
        with urlopen(url, timeout=timeout_s) as response:
            return 200 <= response.status < 300
    except (URLError, OSError, ValueError):
        return False


def _socket_resource(resource: str) -> str | None:
    """TCPIP::host::INSTR -> TCPIP::host::5025::SOCKET (Keysight raw SCPI port)."""
    parts = resource.split("::")
    if len(parts) == 3 and parts[0].upper().startswith("TCPIP") and parts[2].upper() == "INSTR":
        return f"{parts[0]}::{parts[1]}::5025::SOCKET"
    return None


def _switch_off(open_resource: Callable[[str], Any], device: dict[str, Any]) -> str | None:
    """Switch one instrument's outputs off and verify. Returns a problem or None.

    The raw SCPI socket (port 5025) is tried first: the E36103B accepts only one
    VXI-11 link, so while a hung server still holds it a new link is refused,
    and that refusal takes 5 s. The VXI-11 resource is the fallback (the
    DSOX1204G does not answer on the socket).
    """
    writes, checks = OFF_COMMANDS[str(device["type"])]
    resource = str(device["visa_resource"])
    candidates = [item for item in (_socket_resource(resource), resource) if item]
    last_error = "no resource"
    for candidate in candidates:
        inst = None
        try:
            inst = open_resource(candidate)
            inst.timeout = 1500
            if candidate.upper().endswith("SOCKET"):
                inst.read_termination = "\n"
                inst.write_termination = "\n"
            for command in writes:
                inst.write(command)
            for query, off_replies in checks:
                reply = str(inst.query(query)).strip().upper()
                if reply not in off_replies:
                    return f"{device['device_id']}: {query} returned {reply!r}"
            return None
        except Exception as exc:  # try the next way in
            last_error = f"{candidate}: {exc}"
        finally:
            if inst is not None:
                try:
                    inst.close()
                except Exception:
                    pass
    return f"{device['device_id']}: {last_error}"


def visa_all_off(devices: list[dict[str, Any]], open_resource: Callable[[str], Any] | None = None) -> list[str]:
    """Switch every source output off directly over VISA, all instruments at once.

    Returns the problems found (empty when every output is verified OFF).
    """
    rm = None
    if open_resource is None:
        import pyvisa
        rm = pyvisa.ResourceManager("@py")
        open_resource = rm.open_resource
    targets = [device for device in devices
               if str(device.get("type")) in OFF_COMMANDS and device.get("enabled", False)]
    try:
        with ThreadPoolExecutor(max_workers=max(1, len(targets))) as pool:
            results = list(pool.map(lambda device: _switch_off(open_resource, device), targets))
    finally:
        if rm is not None:
            try:
                rm.close()
            except Exception:
                pass
    return [problem for problem in results if problem]


class Watchdog:
    def __init__(self, url: str, backend: str, trip_after_s: float = 2.5, interval_s: float = 0.5,
                 all_off: Callable[[], list[str]] | None = None,
                 alive: Callable[[], bool] | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self.url = url
        self.backend = backend
        self.trip_after_s = trip_after_s
        self.interval_s = interval_s
        heartbeat = os.environ.get("BENCH_SIM_HEARTBEAT")
        self.heartbeat = Path(heartbeat) if backend == "sim" and heartbeat else None
        self.devices = load_inventory()["devices"]
        self._all_off = all_off or (lambda: visa_all_off(self.devices))
        self._alive = alive or (lambda: server_alive(self.url))
        self._clock = clock
        self.armed = False          # true once the server has answered
        self.tripped = False        # outputs already switched off for this outage
        self.last_seen = clock()
        self.stopping = False

    def trip(self, reason: str) -> None:
        LOG.warning("Server unreachable (%s): switching every source output OFF", reason)
        if self.backend != "hardware":
            LOG.warning("Simulator heartbeat expired; the instrument service switches outputs OFF and clears relays")
            self.tripped = True
            return
        problems = self._all_off()
        if problems:
            LOG.error("Watchdog could not verify every output OFF: %s", "; ".join(problems))
        else:
            LOG.warning("Watchdog: PSU, FGEN CH1/CH2 and scope Gen Out verified OFF")
        self.tripped = True

    def step(self) -> None:
        if self._alive():
            if self.heartbeat is not None:
                renew_sim_heartbeat(self.heartbeat)
            if not self.armed:
                LOG.info("Server is up; watchdog armed (trips after %.1f s of silence)", self.trip_after_s)
            self.armed, self.tripped, self.last_seen = True, False, self._clock()
            return
        silent_for = self._clock() - self.last_seen
        if self.armed and not self.tripped and silent_for >= self.trip_after_s:
            self.trip(f"no answer for {silent_for:.1f} s")

    def shutdown(self) -> None:
        """Called on SIGTERM/SIGINT: outputs go off if the server is already gone."""
        if self.armed and not self.tripped and not self._alive():
            self.trip("bench stopped")
        if self.heartbeat is not None:
            self.heartbeat.unlink(missing_ok=True)

    def run(self) -> None:
        def handle(_signum: int, _frame: Any) -> None:
            self.stopping = True
        signal.signal(signal.SIGTERM, handle)
        signal.signal(signal.SIGINT, handle)
        LOG.info("Watchdog watching %s (backend %s)", self.url, self.backend)
        while not self.stopping:
            self.step()
            for _ in range(max(1, int(self.interval_s * 10))):
                if self.stopping:
                    break
                time.sleep(0.1)
        self.shutdown()
        LOG.info("Watchdog stopped")


def main(argv: list[str] | None = None) -> int:
    from agent.config import load_project_env

    load_project_env()
    parser = argparse.ArgumentParser(description="BenchBridge safety watchdog")
    parser.add_argument("--backend", choices=["sim", "hardware"], default="sim")
    parser.add_argument("--url", default="http://127.0.0.1:8000/api/health")
    parser.add_argument("--trip-after", type=float, default=2.5, help="seconds of silence before outputs go off")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s watchdog %(levelname)s %(message)s")
    Watchdog(args.url, args.backend, trip_after_s=args.trip_after).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
