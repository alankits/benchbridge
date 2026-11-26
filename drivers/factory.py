"""Select a simulated or live scope backend."""

from sim import SimScopeDriver

from .scope import ScopeDriver


def get_scope(
    backend: str = "sim",
    resource: str = "TCPIP::192.168.50.21::INSTR",
) -> ScopeDriver | SimScopeDriver:
    """Return the selected scope driver, defaulting to the offline simulator."""
    if backend == "sim":
        return SimScopeDriver()
    if backend == "hardware":
        return ScopeDriver(resource)
    raise ValueError(f"Unsupported scope backend: {backend}")
