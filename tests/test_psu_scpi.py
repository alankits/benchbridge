from drivers.psu import PowerSupplyDriver


def test_psu_socket_uses_newlines_from_the_first_command(monkeypatch):
    resource = "TCPIP::psu::5025::SOCKET"

    class SocketInstrument:
        read_termination = None
        write_termination = None

        def write(self, command):
            if self.write_termination != "\n":
                raise TimeoutError("Socket command is missing its newline")
            assert command == ":OUTP OFF"

        def query(self, command):
            if self.read_termination != "\n" or self.write_termination != "\n":
                raise TimeoutError("Socket query or response is missing its newline")
            return {":SYST:ERR?": "+0,No error", "*IDN?": "Keysight Technologies,E36103B"}[command]

        def close(self):
            pass

    class ResourceManager:
        def open_resource(self, address):
            assert address == resource
            return SocketInstrument()

    monkeypatch.setattr("drivers.psu.pyvisa.ResourceManager", lambda _: ResourceManager())

    driver = PowerSupplyDriver(resource)
    try:
        assert driver.identity() == "Keysight Technologies,E36103B"
    finally:
        driver.close()
