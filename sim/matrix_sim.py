"""Controller simulation with a lazy watchdog evaluated before every request."""
import time

from drivers.matrix import IDENTITY, validate


class MatrixSim:
    def __init__(self, clock=time.monotonic, timeout_s=5):
        self.clock = clock
        self.timeout_s = timeout_s
        self.last = clock()
        self.active = set()

    def command(self, command):
        now = self.clock()
        if self.timeout_s is not None and now - self.last > self.timeout_s:
            self.active.clear()
        validate(command)
        if command == "ALLOFF":
            self.active.clear()
        elif command.startswith("SLOT "):
            slot = int(command[-1])
            self.active.difference_update(range(5, 17))
            if slot:
                self.active.update((3 + 2 * slot, 4 + 2 * slot))
        elif command.startswith("SET "):
            _, channel, value = command.split()
            n = int(channel)
            if value == "0":
                self.active.discard(n)
            else:
                if n <= 4 and ((n - 1) ^ 1) + 1 in self.active:
                    raise ValueError("ERR interlock")
                if n >= 5 and any(k >= 5 and (k-1)//2 != (n-1)//2 for k in self.active):
                    raise ValueError("ERR interlock")
                self.active.add(n)
        self.last = now
        if command == "STATE?":
            return "".join("1" if n in self.active else "0" for n in range(1, 17))
        return {"PING": "PONG", "ID?": IDENTITY}.get(command, "OK")

    def close(self):
        self.active.clear()


SOURCE_RELAYS = {1: "psu", 2: "fgen"}
METER_RELAYS = {3: "IN", 4: "OUT"}
COLD_SWITCH_S = 0.100
HEARTBEAT_TIMEOUT_S = 5


class SimMatrixRouter:
    """Bench policy over the simulator's firmware-compatible relay protocol."""

    def __init__(self):
        self.driver = MatrixSim(timeout_s=None)
        self.engaged = False

    @property
    def slot(self):
        pairs = self.driver.active.intersection(range(5, 17))
        return (min(pairs) - 3) // 2 if pairs else 0

    @property
    def source(self):
        return next((name for relay, name in SOURCE_RELAYS.items() if relay in self.driver.active), None)

    @property
    def meter(self):
        return next((node for relay, node in METER_RELAYS.items() if relay in self.driver.active), None)

    def check_mutation(self, command):
        if not command.startswith("SET "):
            return
        _, channel, value = command.split()
        relay = int(channel)
        if relay > 4:
            raise ValueError("Slot relays must be switched as pairs with SLOT 0..6")
        if value == "1":
            if not self.slot:
                raise ValueError("Select a slot before routing a source or meter")
            if ((relay - 1) ^ 1) + 1 in self.driver.active:
                raise ValueError("ERR interlock: open the conflicting route first")

    def snapshot(self, output_on):
        phase = "IDLE"
        if self.slot:
            phase = "OUTPUT_ON" if output_on else "SOURCE_SELECTED" if self.source else "SLOT_SELECTED"
        return {"slot": self.slot, "source": self.source, "meter": self.meter, "phase": phase,
                "relays": "".join("1" if n in self.driver.active else "0" for n in range(1, 17))}
