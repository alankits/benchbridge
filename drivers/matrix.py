"""Line protocol for the USB Mega relay matrix."""
import os
import re
import time

import serial

IDENTITY = "MATRIX,1,1.0.0"
READ_COMMANDS = frozenset({"ID?", "PING", "STATE?"})


def matrix_device_config():
    return {"device_id": "matrix", "type": "matrix", "model": "Mega 2560",
            "visa_resource": os.getenv("BENCH_MATRIX_PORT") or "/dev/ttyACM0", "enabled": True}


def validate(command):
    if not re.fullmatch(r"ID\?|PING|STATE\?|ALLOFF|SLOT [0-6]|SET (?:[1-9]|1[0-6]) [01]", command):
        raise ValueError("Invalid matrix command")


class MatrixDriver:
    def __init__(self, port="/dev/ttyACM0"):
        self.port = serial.Serial(port, 115200, timeout=1, write_timeout=1, exclusive=True)
        try:
            time.sleep(2.5)  # Opening the port resets the Mega.
            self.port.reset_input_buffer()
            try:
                self.command("ID?")
            except OSError:
                # A reconnect can leave a partial reply in the stream.
                # Retry only this read-only handshake before accepting writes.
                self.port.reset_input_buffer()
                self.command("ID?")
        except Exception:
            self.port.close()
            raise

    def command(self, command):
        validate(command)
        self.port.write((command + "\n").encode("ascii"))
        raw = self.port.read_until(b"\n", 80)
        if not raw.endswith(b"\n"):
            raise TimeoutError("Incomplete matrix reply")
        try:
            reply = raw.decode("ascii").rstrip("\r\n")
        except UnicodeDecodeError as exc:
            raise OSError("Non-ASCII matrix reply") from exc
        if reply.startswith("ERR "):
            raise ValueError(reply)
        expected = {"ID?": IDENTITY, "PING": "PONG"}.get(command, "OK")
        if command == "STATE?":
            if re.fullmatch("[01]{16}", reply):
                return reply
        elif reply == expected:
            return reply
        raise OSError(f"Unexpected matrix reply {reply!r}")

    def close(self):
        try:
            self.command("ALLOFF")
        finally:
            self.port.close()
