"""Async serialization and shadow state for a single instrument resource."""

import asyncio
from copy import deepcopy
from typing import Any, Awaitable, Callable


class InstrumentBroker:
    """Serialize calls per resource and retain the last known scope settings."""

    def __init__(self, resource: str) -> None:
        self.resource = resource
        self.lock = asyncio.Lock()
        self.state: dict[str, Any] = {
            "channels": {i: {"enabled": True, "scale_v": 1.0, "offset_v": 0.0,
                             "coupling": "DC", "probe": 10.0} for i in range(1, 5)},
            "timebase_s": 0.0002,
            "horizontal_position_s": 0.0,
            "trigger": {"source": 1, "level_v": 1.25, "slope": "POS", "sweep": "AUTO", "force_count": 0},
            "display_clear_count": 0,
            "setup_slots": [],
            "acquisition": "NORM",
            "acquisition_state": "RUN",
            "math": {"operation": "ADD", "enabled": False, "source1": 1, "source2": 2},
            "fft": {"enabled": False, "source": 1},
            "cursors": {"enabled": False, "mode": "OFF", "x1_s": None,
                        "x2_s": None, "y1_v": None, "y2_v": None},
            "wgen": {"enabled": False, "function": "SIN", "freq_hz": 1000.0,
                     "vpp": 1.0, "offset_v": 0.0},
        }
        self.connected = False

    async def call(self, operation: Callable[[], Awaitable[Any]], patch: Callable[[Any], None] | None = None) -> Any:
        async with self.lock:
            result = await operation()
            if patch:
                patch(result)
            return result

    def snapshot(self) -> dict[str, Any]:
        return {"connected": self.connected, **deepcopy(self.state)}
