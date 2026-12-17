"""USB-only bring-up. Disconnect relay loads before running this check."""
import time

import serial


def verify(port):
    def check(command, expected):
        port.write((command + "\n").encode("ascii"))
        reply = port.read_until(b"\n", 80).decode("ascii").rstrip("\r\n")
        print(f"{command} -> {reply}", flush=True)
        if not (reply.startswith("ERR ") if expected == "ERR" else reply == expected):
            raise RuntimeError(f"Expected {expected!r}, received {reply!r}")

    off = "0" * 16
    check("ID?", "MATRIX,1,1.0.0")
    try:
        check("PING", "PONG")
        check("STATE?", off)
        check("SET 1 1", "OK")
        check("SET 2 1", "ERR")
        check("STATE?", "1" + "0" * 15)
        check("SLOT 1", "OK")
        check("SET 7 1", "ERR")
        check("STATE?", "1000110000000000")
        check("ALLOFF", "OK")
        check("STATE?", off)
        check("SET 3 1", "OK")
        check("SET 4 1", "ERR")
        check("SLOT 6", "OK")
        check("STATE?", "0010000000000011")
        print("Idle for 5.5 seconds")
        time.sleep(5.5)
        check("STATE?", off)
    finally:
        check("ALLOFF", "OK")


if __name__ == "__main__":
    with serial.Serial("/dev/ttyACM0", 115200, timeout=2, write_timeout=2, exclusive=True) as port:
        time.sleep(2.5)
        port.reset_input_buffer()
        verify(port)
