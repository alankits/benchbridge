from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pyvisa.errors import InvalidSession

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from drivers import fgen
from drivers.dmm import DigitalMultimeterDriver
from drivers.fgen import FunctionGeneratorDriver
from drivers.psu import PowerSupplyDriver
from drivers.scope import ScopeDriver


class ClosedInstrument:
    write = Mock()
    query = Mock()
    close = Mock()

    @property
    def session(self):
        raise InvalidSession()


@pytest.mark.parametrize("driver_type", [ScopeDriver, PowerSupplyDriver, FunctionGeneratorDriver, DigitalMultimeterDriver])
@pytest.mark.parametrize("instrument", [None, ClosedInstrument()], ids=["failed-open", "invalidated"])
def test_driver_teardown_skips_closed_or_missing_visa_session(driver_type, instrument):
    driver = driver_type.__new__(driver_type)
    if instrument is not None:
        driver.inst = instrument
    if isinstance(driver, ScopeDriver):
        driver.safe_shutdown()
    driver.close()
    driver.close()
    if instrument is not None:
        instrument.write.assert_not_called()
        instrument.query.assert_not_called()
        instrument.close.assert_not_called()


def test_failed_generator_startup_does_not_retry_io_on_a_closed_session(monkeypatch):
    class ClosingInstrument:
        closed = False
        close = Mock()
        query = Mock()

        @property
        def session(self):
            if self.closed:
                raise InvalidSession()
            return 123

        def write(self, command):
            assert command == ":OUTP1 OFF" and not self.closed
            self.closed = True
            raise InvalidSession()

    instrument = ClosingInstrument()
    instrument.write = Mock(wraps=instrument.write)
    manager = SimpleNamespace(open_resource=Mock(return_value=instrument), close=Mock())
    monkeypatch.setattr(fgen.pyvisa, "ResourceManager", lambda _: manager)
    assert not instrument.closed
    with pytest.raises(ConnectionError, match="Could not initialize 33522B safely") as failure:
        FunctionGeneratorDriver("TCPIP::fgen::INSTR")
    assert isinstance(failure.value.__cause__, InvalidSession)
    instrument.write.assert_called_once_with(":OUTP1 OFF")
    instrument.query.assert_not_called()
    instrument.close.assert_not_called()
    manager.close.assert_not_called()
