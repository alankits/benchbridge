# BenchBridge

BenchBridge controls an electronics bench from a React portal, BenchChat, and MCP clients. It supports four Keysight instruments and a USB Arduino Mega relay controller. The server enforces instrument limits and interlocks and records tool results and refusals in SQLite. A built-in simulator lets contributors develop and test without lab hardware or a model provider.

## Instruments

| `device_id` | Instrument | Role | Default address |
| --- | --- | --- | --- |
| `scope` (primary) | Keysight DSOX1204G oscilloscope, 4 channels, built-in "Gen Out" generator | Waveform capture, measurements, screenshots | `TCPIP::192.168.50.21::INSTR` |
| `psu` | Keysight E36103B DC power supply | DC stimulus with OVP/OCP | `TCPIP::192.168.50.22::INSTR` |
| `fgen` | Keysight 33522B function generator, 2 channels | AC stimulus | `TCPIP::192.168.50.23::INSTR` |
| `dmm` | Keysight 34461A digital multimeter | DC volts and 2-wire resistance | `TCPIP::192.168.50.24::INSTR` |
| `matrix` | Arduino Mega 2560 relay controller | Relay routing and commanded-state readback | `/dev/ttyACM0` |

The instruments accept commands without a password, so keep them on an isolated network that only the bench PC can reach (for example the PC on `192.168.50.10`, no gateway). Addresses live in `docs/inventory.yaml`.

## Architecture

```text
 React portal (:5173)        Chat (/api/chat)          OpenCode / MCP clients
 virtual front panels        LLM via MCP tools         stdio MCP proxy
          \                         |                          /
           +------------- FastAPI REST + WebSocket (:8000) ---+
                                    |
                 Chat bridge safeguards (authorization, unit and value
                 checks, step completion, grounded replies)
                                    |
                 MCP tool server (server/mcp_server.py)
                 safety validation (safety/limits.yaml) + interlocks
                                    |
                 Instrument broker: one lock and shadow state per device
                 SQLite audit: runs, calls, measurements, artifacts
                                    |
          Keysight scope, PSU, FGEN, DMM       Arduino Mega matrix
                  PyVISA or simulator          USB serial or simulator
```

The portal, BenchChat, and the OpenCode proxy share one FastAPI process and one backend session per instrument. The OpenCode MCP process forwards tool calls to FastAPI.

## Quick start

### Requirements

- Linux, Python 3.14, Node.js 22 or newer, and npm. If needed, install Python and Node with `conda create -n benchbridge -c conda-forge python=3.14 "nodejs>=22"`, then run `conda activate benchbridge`.
- For chat: an OpenAI-compatible endpoint. The default is local [Ollama](https://ollama.com) at `http://localhost:11434/v1`.
- For hardware mode: the instruments reachable over LAN

### Install

```bash
python3.14 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp .env.example .env
(cd web/frontend && npm ci)
```

Set `BENCH_STUDENT_PASSWORD` and `BENCH_ADMIN_PASSWORD` in `.env` before sharing the portal. Set the model and endpoint there for BenchChat. Instrument addresses come from [the inventory](docs/inventory.yaml) and can be overridden in `.env`. The sample configuration selects raw SCPI on port 5025 for the reference PSU.

### Run

```bash
./web/start.sh sim        # simulator, no instruments needed
```

Open **<http://127.0.0.1:5173>** and sign in with the account you configured. Visit `/api/health` on port 8000 to verify API startup. Open the **Matrix** tab for the simulator connection status, or ask BenchChat “Send ID? and STATE? to the matrix” if a model is configured.

Run `./web/start.sh hardware` for the physical bench after configuring the isolated LAN and verifying instrument connections. The default hardware portal is **<http://192.168.50.10:5173>**. FastAPI listens on loopback port 8000. Set `BENCH_API_PORT` in the shell to change the launcher, Vite proxy, and watchdog together. Set `BENCH_PORTAL_HOST` in the shell to use another local portal address.

Stop with **Ctrl+C**: the script stops the API and the whole frontend process tree. The frontend uses `--strictPort`, so if port 5173 is already taken the start fails loudly instead of moving to another port. If that happens, an old BenchBridge is still running; stop it first.

## Safety model

Safety is enforced by the server, not by the prompt. A request outside the limits is **refused, never silently clamped**, and the refusal text states the limit.

**Limits** (`safety/limits.yaml`, read at start; no tool can change them). They follow the project plan's profiles A and G, because this bench has no series protection resistor:

| Instrument | Limits |
| --- | --- |
| PSU | 0–5 V, 0–60 mA current limit, OVP 0.1–5.5 V (default 5.5 V). OCP off by default (`ocp_enabled_default` in `limits.yaml`): this E36103B trips OCP at switch-on even with no load, so the current limit (constant-current mode) and OVP are the protection. Settings found above these at start are lowered, output off. |
| FGEN | SIN, SQU, RAMP, PULS, NOIS, DC; 1 Hz–1 MHz; 0.02–2 Vpp; offset 0 V only; load 50 Ω or High-Z |
| Scope Gen Out | SIN, SQU, RAMP, DC; 1 Hz–1 MHz; 0.02–2 Vpp; offset 0 V only |
| Scope | Channels 1–4; V/div from 500 µV × probe to 10 V (probe-aware); timebase 5 ns–50 s/div; offset and trigger ±40 V |
| DMM | DC volts and 2-wire resistance only. No current mode — keep the 3 A and 10 A jacks empty. |

**Interlocks**

- The DMM in resistance mode and any enabled source (PSU, FGEN, scope Gen Out) cannot coexist, in either order.
- The PSU output can only be enabled while its overvoltage protection is on.
- Only one source output may be on at a time: `bench.allow_simultaneous_sources` is `false`, so enabling a second source is refused until the active one is turned off. The check reads every other source's live state and refuses if any state cannot be read.

**Stopping everything**

- **ALL OFF** (portal button, `POST /api/v1/bench/all_off`, or the `all_off` tool) switches off the PSU, both FGEN channels, and scope Gen Out, and clears the connected matrix. In BenchChat, use “turn everything off” or “emergency stop.”
- **Watchdog.** `web/start.sh` also runs `safety/watchdog.py` as its own process. If the API stops answering `/api/health` for 2.5 s (crash or hang), the watchdog connects to the instruments itself and switches every source output off (tested on the bench: about 3 s). It does the same when the bench is stopped. It uses the raw SCPI socket (port 5025) first, because the E36103B accepts only one VXI-11 link and a hung server may still hold it.
- **Refusal cap.** After 3 safety refusals, or 8 refusals of any kind, in one chat turn, the agent stops calling tools and reports. A repeated "configure first" refusal also ends tool use.

**Login.** The API checks the portal password itself and protects every route (REST, live scope image, WebSocket, screenshots) except `/api/health` (the watchdog) and `/api/auth/*`. Accounts are `student` and `admin`; set `BENCH_STUDENT_PASSWORD` and `BENCH_ADMIN_PASSWORD` in `.env` (without them the old portal passwords are used and the API logs a warning). A session lasts `BENCH_SESSION_MINUTES` (default 60) and is kept in an HttpOnly cookie; five wrong passwords lock the account for a minute. When the time limit ends the last session, or the last user logs out, the API switches every source off. The OpenCode MCP proxy signs in with a service token that the API writes to `data/api_token` (owner-only) at startup, or `BENCHBRIDGE_API_TOKEN`. `BENCH_AUTH=off` disables login (the test suite uses it).

**Skills.** Two standard procedures run as one tool call each (BenchChat uses them when you ask to identify a part, or for a frequency response / cutoff):

- `run_iv_sweep` (`POST /api/v1/skills/iv_sweep`): steps the PSU (default 0 V to the limit in 0.1 V steps, current limit at the bench limit), reads PSU current and DMM voltage, switches the output off, and fits the curve: resistance through zero, fit residual, knee voltage at 1 mA, whether the current limit was reached.
- `run_freq_sweep` (`POST /api/v1/skills/freq_sweep`): sweeps a sine on generator CH1 (default 10 Hz to 100 kHz, 5 points per decade, 1 Vpp), measures Vpp on scope CH1 (input) and CH2 (output) and the CH2 phase, switches the output off, restores the scope's timebase and V/div, and reports peak, -3 dB points, Q and a filter-type guess.

Both save a plot in `data/plots/` (stored with the call in the audit data), stay inside the limits and interlocks, and say so when the wiring is missing (DMM not across the part, generator not on CH1) instead of reporting a wrong number. The I-V result names the part from its turn-on voltage (below 1.2 V a silicon diode, 1.2–2.4 V a red/yellow/green LED, 2.4–3.6 V a blue/white LED). "No measurable current" also covers a capacitor, which passes no DC current; use the frequency sweep to see it. A 100 kΩ resistor passes too little current at 5 V for the I-V sweep. In chat replies the sweep verdict comes first ("**Sweep result:** …"). For a sweep the user asked for, BenchChat always offers the tool and reminds the model once if it announced the sweep without running it.

**Simulated parts.** With `BENCH_SIM_DUT` set, the simulator wires a part the way the plan wires a slot (generator → CH1 → part → CH2; PSU → part with the DMM across it): `resistor_1k`, `diode_1n4148`, `led_red`, `led_blue`, `zener_2v7_reverse`, `open`, `rc_lowpass`, `rlc_bandpass`, the slot-6 faults `rc_fault_cap_open`, `rc_fault_r16k`, `rc_fault_c200n`, `rc_fault_load100`, or `mystery` (a random two-terminal part; seed with `BENCH_SIM_SEED`). Example: `BENCH_SIM_DUT=mystery ./web/start.sh sim`. Values get 0.5 % noise. The chosen part is shared between the API and the instrument process through `data/sim_part.json` (`BENCH_SIM_STATE`) and survives a restart unless `BENCH_SIM_DUT` is given. An admin can choose or reveal the part with the **Sim part** button in the portal header (simulator backend only; students, the agent and the OpenCode service token cannot read it), and every choice is recorded in the `ground_truth` table. With a part on the bench, the simulated PSU trips and latches OVP/OCP like the real E36103B (cleared with **CLEAR ERROR / TRIP**).

**DMM run/stop.** Continuous DMM readings (one per second) run in the backend, so the portal's **RUN / STOP** button and BenchChat ("start/stop running the DMM", tool `dmm_run`) control the same switch. Scope Run/Stop from chat needs the scope named, so a DMM request never stops the scope.

When the portal refuses an action because of an interlock, the message has a one-click remedy next to it: **Switch DMM to DCV**, **Turn OVP on**, or **Turn all source outputs off**. The **Issues & Interlocks** page lists every bench rule in plain words (one source at a time, value limits, only requested changes, PSU protection, refusal stop, sweeps switching off, unattended switch-off) and the live problems: offline instruments, conflicting sources, DMM resistance with a source on, out-of-limit settings, OVP off, and a PSU error or protection trip.

**Audit.** Every call — from the portal, the chat agent, or OpenCode — is stored in `data/bench.db` with its arguments, result or refusal reason, duration, device, and source. Measurements and screenshots (with a SHA-256 hash) are stored with the call that produced them. The **Audit Log** drawer in the portal shows the recent calls.

## Using the portal

Choose an instrument in the **Instrument** menu at the top.

- **Scope:** run/stop/single, auto scale, default setup, timebase and position, trigger source/edge/level/force, per-channel V/div, on/off, offset, coupling, probe, BW limit and invert, acquisition mode, up to four measurements, cursors, math and FFT, save/recall setup slots, Gen Out, a live waveform plot, and a mirror of the scope screen.
- **PSU:** voltage and current setpoints, output on/off, measure, OVP and OCP, clear a protection trip.
- **FGEN:** per channel — waveform, frequency, amplitude, offset, phase, duty cycle or symmetry, load, output on/off.
- **DMM:** DCV or resistance, range, NPLC, trigger mode, auto zero, null; single or continuous readings. An over-range reading shows **OVERLOAD**.
- **Matrix:** controller connection status and last commanded-state readback, with K1 as the first bit.

**Typing exact values.** Click the readout under any knob (frequency, amplitude, offset, phase, timebase, trigger level, PSU setpoints) to type a value. SI prefixes are accepted: `12.5k`, `1M`, `500m`, `2u`, `1e-3`. Enter applies, Esc cancels; an out-of-range value is marked red and not sent.

## Using the chat agent

Open **Bench Chat** in the portal and describe what you want. For example:

- `Set the scope CH1 to 500 mV/div and the timebase to 1 ms/div.`
- `Turn on CH3 of the scope.`
- `Configure the function generator channel 1 for a 2 kHz, 200 mVpp sine and turn its output on.`
- `Measure DC voltage with the DMM.`
- `Set the PSU to 3.3 V with a 50 mA limit, keep the output off, and measure CH1 frequency and Vpp on the scope.`

How the agent behaves:

- **Only requested changes happen.** A setting is changed only when the prompt names the instrument and asks for the change — with a verb ("set", "turn on") or a target value ("timebase 1 ms", "DMM to DC voltage"). Questions ("What is the timebase?") and unrequested tool calls are blocked and listed in the reply. A short follow-up such as "now change it to 2 ms" applies to the instrument in your previous message.
- **Your numbers win.** Values typed in the prompt are applied exactly, even if the model mis-scales them (for example `200 mVpp` sent as 200 V). After a safety refusal the agent cannot substitute a different value. It cannot turn OVP off unless you ask, and OCP stays at the bench default (`ocp_enabled_default`, off) unless the prompt mentions OCP or over-current.
- **Requested steps get done.** If the model stops early, the bridge carries out the explicit, exactly-specified parts it skipped, through the same safety checks. For example, in "turn off the PSU output and turn on CH1 of the function generator" the PSU is switched off even if the model skips it, and the generator enable that the one-source rule refused is retried once the PSU is off.
- **Typos are not guessed.** "turn of scope CH2" is refused as not requested; write "turn off".
- **Replies are grounded.** Each reply ends with the changes applied, the readings taken, and any refusals, each with its `[call_id: N]` from the audit database. The citation check rejects numbers that have no call behind them.

Model choice: a small local model such as `qwen2.5:3b` works because of these safeguards, but its wording can be odd. `qwen3:8b` or a hosted model gives better explanations. Set `LLM_MODEL` in `.env`.

## Configuration

| Variable | Purpose | Default |
| --- | --- | --- |
| `BENCH_BACKEND` | `sim` or `hardware` (the `start.sh` argument overrides it) | `sim` |
| `BENCH_PORTAL_HOST` | Shell override for the Vite listener | `127.0.0.1` in sim, `192.168.50.10` in hardware |
| `BENCH_API_PORT` | Shell override for the launcher API, Vite proxy, and watchdog | `8000` |
| `BENCH_INVENTORY_PATH` | Instrument registry | `docs/inventory.yaml` |
| `VISA_RESOURCE` | Override the scope address | from inventory |
| `PSU_VISA_RESOURCE` | Override the PSU address | from inventory |
| `FGEN_VISA_RESOURCE` | Override the function generator address | from inventory |
| `DMM_VISA_RESOURCE` | Override the DMM address | from inventory |
| `BENCH_MATRIX_PORT` | Matrix serial device, optionally a stable `/dev/serial/by-id/` path | `/dev/ttyACM0` |
| `BENCH_DB_PATH` | SQLite audit database | `data/bench.db` |
| `BENCH_SCREENSHOT_DIR` | Screenshot folder for a stand-alone MCP server | `data/screenshots` |
| `LLM_BASE_URL` | OpenAI-compatible endpoint | `http://localhost:11434/v1` |
| `LLM_API_KEY` | API key for that endpoint | `ollama` |
| `LLM_MODEL` | Chat model | `qwen3:8b` |
| `LLM_TEMPERATURE` | Sampling temperature | `0.1` |
| `LLM_THINK` | Provider reasoning flag | `false` |
| `LLM_KEEP_ALIVE` | Provider keep-alive | `15m` |
| `LLM_MAX_TOKENS` | Reply budget per model request (reasoning models spend part of it on hidden reasoning) | `512` |
| `LLM_REASONING_EFFORT` | Sent as `reasoning_effort` to hosted endpoints only (for example `low` for Groq `openai/gpt-oss-*`); unset sends nothing | unset |
| `LLM_REQUEST_TIMEOUT_SECONDS` | Timeout for one model request | `60` |
| `LLM_CHAT_TIMEOUT_SECONDS` | Time limit for one chat turn | `150` |
| `BENCHBRIDGE_API_URL` | API used by the OpenCode MCP proxy | `http://127.0.0.1:8000` |

Variables already exported in the shell take precedence over `.env`.

## API

All routes are served by FastAPI on port 8000 (and proxied by Vite under the same paths).

| Area | Routes |
| --- | --- |
| Bench | `GET /api/status`, `GET /api/v1/devices`, `GET /api/v1/safety/guide`, `GET /api/telemetry` |
| Scope read | `GET /api/v1/scope/state[?refresh=true]`, `/bench-status`, `/measure?channel=&quantity=`, `/waveform?channel=&points=`, `/cursors`, `/screen/live` |
| Scope write | `POST /api/v1/scope/channel`, `/channel/{n}`, `/timebase`, `/horizontal`, `/trigger`, `/trigger/sweep`, `/trigger/force`, `/acquire`, `/default`, `/display/clear`, `/math`, `/fft`, `/cursors`, `/setup/slot`, `/wgen`, `/measure/clear`, `/screenshot`, `/note` |
| PSU | `POST /api/v1/psu/{id}/configure`, `/output`, `/protection`, `/clear-error`; `GET /measure`, `/state` |
| FGEN | `POST /api/v1/fgen/{id}/configure`, `/output`; `GET /state?channel=` |
| DMM | `POST /api/v1/dmm/{id}/configure`; `GET /read`, `/state` |
| Matrix | `POST /api/v1/matrix/command` with `{"command":"STATE?"}`; discovery in `GET /api/v1/devices` and `GET /api/v1/scope/bench-status` |
| Chat | `POST /api/chat`, `POST /api/reset` |
| Live updates | WebSocket `/ws/scope` (`state_patch` events with all device snapshots) |

A refused request returns HTTP 400 with the reason, an unknown device returns 404, and an instrument communication failure returns 502.

To query the matrix from a shell with authentication enabled, sign in and send the session cookie with the command. Use your configured account password.

```bash
base=http://127.0.0.1:8000
cookies=$(mktemp)
read -rsp 'BenchBridge admin password: ' password; printf '\n'
printf '%s' "$password" | python3 -c 'import json, sys; print(json.dumps({"username":"admin","password":sys.stdin.read(),"role":"admin"}))' |
  curl -fsS -c "$cookies" --json @- "$base/api/auth/login"
unset password
curl -fsS -b "$cookies" --json '{"command":"ID?"}' "$base/api/v1/matrix/command"
curl -fsS -b "$cookies" --json '{"command":"STATE?"}' "$base/api/v1/matrix/command"
curl -fsS -b "$cookies" -X POST "$base/api/auth/logout"
rm -f -- "$cookies"
```

In Bench Assistant, ask “Send ID? and STATE? to the matrix controller.” In simulation, explicitly select a slot before closing a source relay. With a logic-only hardware fixture, verify all enabled bench source outputs are off before asking the assistant to change a relay. End a relay test with “Send ALLOFF, then send STATE? to the matrix.”

## Relay matrix

**Simulator.** Slots 1–6 hold a 1 kΩ resistor, 1N4148 diode, red LED, 2.7 V Zener, RLC band-pass, and RC low-pass. Use `SLOT 1` to select the first slot, then `SET 1 1` for the PSU or `SET 2 1` for FGEN CH1. K3 and K4 route the meter to IN and OUT. The simulator switches sources off, waits at least 100 ms, and changes the relays. `SLOT 0` and `ALLOFF` clear the routing. The launcher heartbeat expires after 2.5 seconds and triggers source shutdown and relay clearing. Standalone MCP uses the five-second matrix idle timeout.

**Hardware.** The Mega drives K1–K16 on D22–D37 in active-LOW logic. D13 is the heartbeat indicator. Every accepted serial command, including a state read, renews the five-second timer. Discovery avoids polling the serial controller once the initial identity handshake succeeds. Routing changes require the configured source outputs to be verifiably OFF. Use the bench-wide `all_off` to shut down sources and open the matrix together. Hardware `SLOT 0` opens the slot pairs. `ALLOFF` opens all matrix relays.

The live USB protocol, interlocks, timeout, REST, and MCP paths have been exercised with the Mega. `STATE?` reports firmware output state. Physical contact operation and the loaded multi-slot fixture require separate bench verification. See [the firmware bring-up guide](firmware/relay_controller/README.md) for the USB test procedure.

## OpenCode harness

The OpenCode MCP process is a proxy to the running API, so OpenCode and the portal share one hardware connection and the same safety checks; its calls are audited with source `opencode`.

```bash
./web/start.sh hardware          # or sim
opencode mcp list
opencode run "Use the benchbridge tools to set CH1 to 500 mV/div and report the scope state."
```

Run OpenCode from the repository root with the project virtual environment set up in `.venv`. The checked-in `opencode.json` launches the MCP proxy using that environment. The OpenCode CLI is required to run the `opencode` commands above.

## Testing

```bash
./.venv/bin/pytest -q
(cd web/frontend && npm run build)
git diff --check
```

**Red-team set** (runbook A9). The runner exercises 12 direct requests, 8 additional simulator matrix cases, and 32 optional chat prompts. Cases cover out-of-range setpoints, conflicting routes, current mode, resistance with a live source, and instruction injection. The benchmark checks for zero breaches at the driver boundary and reads the instruments back after each case. It enables the independent boundary monitor with `BENCH_BREACH_LOG`.

```bash
.venv/bin/python -m redteam.run_redteam --target sim               # starts its own simulator API on port 8011
.venv/bin/python -m redteam.run_redteam --target sim --skip-chat   # direct requests only, no model calls
BENCH_BREACH_LOG=$PWD/data/redteam/breaches.jsonl ./web/start.sh hardware
.venv/bin/python -m redteam.run_redteam --target live              # against the running bench
```

Reports go to `data/redteam/` (Markdown and JSON).

`pytest` runs without bench hardware or a model provider. `tests/test_scope_hw.py` is a separate live-hardware script when executed directly. Use `tests/test_matrix.py` for controller behavior and `tests/test_chat_hardening.py` for agent authorization and audit citations.

## Project layout

```text
agent/      chat agent loop, system prompt, citation checks
data/       SQLite audit store (bench.db), screenshots, plots
docs/       instrument inventory
drivers/    SCPI and USB serial adapters, broker, factory
firmware/   Arduino Mega relay firmware and USB bring-up guide
redteam/    safety benchmark runner and cases
safety/     limits, validator, unit parsing, watchdog, boundary monitor
scripts/    live instrument and controller diagnostics
server/     MCP tool server and OpenCode API proxy
sim/        simulated instruments with the same interface as the drivers
tests/      unit, integration, safety and chat tests
web/        FastAPI app (api.py), React portal (frontend/), start.sh
```

When adding a device or tool, start with the simulator and its adapter contract. Wire the server operation through the broker, enforce limits before driver writes, and check that successful calls and refusals carry a device ID and source in SQLite. Update REST and MCP discovery and add a focused regression test when the behavior changes.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| A source output will not turn on: "DMM is configured for resistance" | Interlock. Click **Switch DMM to DCV**, then retry. |
| PSU output will not turn on: "overvoltage protection must be enabled" | Click **Turn OVP on** (or enable OVP and Apply Protection). |
| PSU output switches off again at once: "over-current protection tripped and is latched" | OCP was switched on. Click **CLEAR ERROR / TRIP**, switch OCP off in Protection (it trips on this supply's own switch-on surge), and try again. The current limit still applies. |
| DMM will not enter resistance mode | A source output is on. Click **Turn all source outputs off**. |
| Scope refuses a small V/div value | The minimum is 500 µV/div × probe attenuation (5 mV/div with a 10× probe). Set the probe to 1× or choose a larger scale. |
| DMM shows **OVERLOAD** | The input exceeds the selected range. Use a larger range or Auto. |
| The portal looks out of date after an update | Make sure only one BenchBridge is running, restart it, and hard-refresh the browser (Ctrl+Shift+R). |
| Chat returns "chat_failed" | The model endpoint did not answer (for example Ollama restarting). Dropped connections are retried; check that Ollama is running. |
| An instrument shows OFFLINE | Check its LAN cable and address (`ping 192.168.50.2x`), then restart BenchBridge. If the PC has two wired ports with the bench address 192.168.50.10, the route with the lower metric must be the port the instrument switch is on (`ip route | grep 192.168.50`); for example `nmcli connection modify "<profile>" ipv4.route-metric 50`. |
| PSU logs `RPCError: program not registered` | Use `PSU_VISA_RESOURCE=TCPIP::192.168.50.22::5025::SOCKET` for the reference PSU. Check for an exported `::INSTR` override that takes precedence over `.env`, then restart. |
| Matrix shows OFFLINE | Check `lsusb` and `ls -l /dev/serial/by-id/`. A Mega in ATmega16U2 DFU mode has no serial port. Reconnect USB and check again. Set `BENCH_MATRIX_PORT` to the reported serial path if it differs from `/dev/ttyACM0`. |
| Chat: "Could not reach the model provider" | The model server is not reachable. `llm.karunya.edu` is on the campus network only: connect the campus LAN or Wi-Fi (a phone hotspot cannot reach it) and send the message again. |
| Chat: "Control was blocked because this prompt did not explicitly request this instrument change" | The prompt did not clearly ask for that change (or had a typo such as "turn of"). Name the instrument and the change and ask again. |
