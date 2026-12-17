# Mega 2560 USB bring-up

Install Arduino CLI and the `arduino:avr` core. Run the USB verification from the
repository root with only the Mega connected. The script drives several GPIO
pins. Leave the relay board, coil supply, and fixture disconnected. Close any
serial monitors and stop BenchBridge before opening the port directly.

```bash
arduino-cli core install arduino:avr
arduino-cli board list
arduino-cli compile --fqbn arduino:avr:mega firmware/relay_controller
```

To install or update the sketch, use the port shown by `board list`. Once the
sketch is installed, the verification script can run by itself.

```bash
arduino-cli upload --fqbn arduino:avr:mega --port /dev/ttyACM0 --verify firmware/relay_controller
./.venv/bin/python scripts/verify_matrix.py
```

The sketch preloads HIGH before enabling outputs. K1 through K16 correspond to
D22 through D37 in order, active LOW. D13 lights on a valid command and clears
on timeout. During reset before setup the sketch cannot control the pins.
Check reset bias and actual contact behavior separately before connecting loads.

Each request is one ASCII line at 115200 baud. Use ID?, PING, STATE?, ALLOFF,
SLOT 0 through SLOT 6, or SET n b with n from 1 through 16 and b either 0 or 1.
STATE? reports commanded state, K1 first. Each 1 means active. K1/K2 and K3/K4
are mutually exclusive within each pair. Slots 1 through 6 use consecutive
pairs starting with K5/K6. SLOT 0 clears only K5 through K16. SET may operate
one member of a slot but cannot mix slots.

Every accepted request, including `STATE?` and `ALLOFF`, renews the five-second
timeout and lights D13. Leave the serial link idle to test the timeout. Use
`ALLOFF` and check for `0000000000000000` before disconnecting.

The MCP tool `matrix_command` takes one command string. Its authenticated HTTP
equivalent is `POST /api/v1/matrix/command` with a JSON body such as
`{"command":"STATE?"}`. The `reply` field holds the controller response.
Hardware mode uses `BENCH_MATRIX_PORT` (default `/dev/ttyACM0`) and verifies
`ID?` when it opens the port. Set `BENCH_MATRIX_PORT` to a stable
`/dev/serial/by-id/` path if Linux assigns different port numbers after reconnects.

For a separate K1 module check, keep the relay contacts isolated from external
power. Observe D22 relative to Mega GND during a K1 command, then check COM–NO
continuity with the contacts isolated. K1 should command LOW when active and
HIGH after `ALLOFF`. A firmware state reply verifies the commanded output.
The contact measurement verifies the physical switch.
