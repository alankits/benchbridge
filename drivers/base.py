"""Structural interface shared by instrument driver adapters."""

import logging
from typing import Any, Protocol

from pyvisa.errors import InvalidSession


def visa_session_open(resource: Any) -> bool:
    """Check the local VISA handle before attempting cleanup I/O."""
    if resource is None:
        return False
    try:
        return getattr(resource, "session", True) is not None
    except InvalidSession:
        return False


def close_visa_session(resource: Any) -> None:
    """Close a live resource or manager, allowing for loss during teardown."""
    try:
        if visa_session_open(resource):
            resource.close()
    except InvalidSession:
        pass
    except Exception:
        logging.getLogger(__name__).debug("Could not close VISA session", exc_info=True)


class InstrumentDriver(Protocol):
    """Small lifecycle interface for a configured instrument adapter."""

    def identity(self) -> str: ...

    def close(self) -> None: ...


class PowerSupply(InstrumentDriver, Protocol):
    def configure(self, voltage_v: float, current_limit_a: float) -> dict[str, Any]: ...
    def set_output(self, enabled: bool) -> dict[str, Any]: ...
    def measure(self) -> dict[str, Any]: ...


class DigitalMultimeter(InstrumentDriver, Protocol):
    def configure(self, function: str) -> dict[str, Any]: ...
    def read(self) -> dict[str, Any]: ...
