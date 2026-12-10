# BenchBridge

BenchBridge lets people and AI agents operate a real electronics bench safely. Four networked Keysight instruments — an oscilloscope, a DC power supply, a function generator, and a digital multimeter — are controlled from a web portal, from a chat agent, or from any MCP client. Every command passes through the same server, which checks it against limits and interlocks, executes it, reads the result back from the instrument, and records it in an audit database. The agent never sends raw SCPI and has no tool that can change the limits.

The same code runs on the real instruments or on a built-in simulator, so you can develop and demonstrate without hardware.

## Instruments

| `device_id` | Instrument | Role | Default address |
| --- | --- | --- | --- |
| `scope` (primary) | Keysight DSOX1204G oscilloscope, 4 channels, built-in "Gen Out" generator | Waveform capture, measurements, screenshots | `TCPIP::192.168.50.21::INSTR` |
| `psu` | Keysight E36103B DC power supply | DC stimulus with OVP/OCP | `TCPIP::192.168.50.22::INSTR` |
| `fgen` | Keysight 33522B function generator, 2 channels | AC stimulus | `TCPIP::192.168.50.23::INSTR` |
| `dmm` | Keysight 34461A digital multimeter | DC volts and 2-wire resistance | `TCPIP::192.168.50.24::INSTR` |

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
        +--------------+------------+------------+--------------+
        | Scope        | PSU        | FGEN       | DMM          |
        | PyVISA / Sim | PyVISA/Sim | PyVISA/Sim | PyVISA / Sim |
        +--------------+------------+------------+--------------+
         DSOX1204G      E36103B      33522B       34461A
```

The portal, the chat agent, and OpenCode all share one FastAPI process and one VISA session per instrument. The OpenCode MCP process forwards tool calls to FastAPI and never opens its own instrument connection.

## Quick start

### Requirements

- Linux, Python 3.14, Node.js and npm. If your system Python is older (Ubuntu 22.04 ships 3.10), get 3.14 and Node from conda: `conda create -n benchbridge -c conda-forge python=3.14 nodejs`, then `conda activate benchbridge` (or put `~/.conda/envs/benchbridge/bin` first in `PATH`) before the steps below.
- For chat: an OpenAI-compatible endpoint. The default is local [Ollama](https://ollama.com) at `http://localhost:11434/v1`.
- For hardware mode: the instruments reachable over LAN

### Install

```bash
python3.14 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp .env.example .env
(cd web/frontend && npm install)
```

Edit `.env` to choose the chat model and endpoint. The instrument addresses come from `docs/inventory.yaml`; the VISA overrides in `.env` are commented out by default.

### Run

```bash
./web/start.sh sim        # simulator, no instruments needed
./web/start.sh hardware   # real instruments
```

Open **<http://192.168.50.10:5173>**, from the bench PC or from another machine on the bench network. The script starts FastAPI on `127.0.0.1:8000` (loopback only) and Vite on the bench address `192.168.50.10:5173`; Vite proxies `/api` and `/ws` to FastAPI. Neither listens on other interfaces such as Wi-Fi, because the instruments accept commands without a password. The script refuses to start if `192.168.50.10` is not configured. To use another address, set `BENCH_PORTAL_HOST` (for example `BENCH_PORTAL_HOST=127.0.0.1` on a development machine without the bench network).

Stop with **Ctrl+C**: the script stops the API and the whole frontend process tree. The frontend uses `--strictPort`, so if port 5173 is already taken the start fails loudly instead of moving to another port. If that happens, an old BenchBridge is still running; stop it first.

To run the two processes separately:

```bash
BENCH_BACKEND=hardware ./.venv/bin/python -m uvicorn web.api:app --host 127.0.0.1 --port 8000
cd web/frontend && npm run dev -- --host 192.168.50.10 --strictPort
```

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

- **ALL OFF** (red button in the portal header, `POST /api/v1/bench/all_off`, or the `all_off` tool) turns the PSU, FGEN CH1 and CH2 and the scope Gen Out off and verifies each. In BenchChat, "turn everything off" or "emergency stop" does the same.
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
| `BENCH_PORTAL_HOST` | Address the portal (Vite) listens on; `start.sh` checks it exists | `192.168.50.10` |
| `BENCH_INVENTORY_PATH` | Instrument registry | `docs/inventory.yaml` |
| `VISA_RESOURCE` | Override the scope address | from inventory |
| `PSU_VISA_RESOURCE` | Override the PSU address | from inventory |
| `FGEN_VISA_RESOURCE` | Override the function generator address | from inventory |
| `DMM_VISA_RESOURCE` | Override the DMM address | from inventory |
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
| Chat | `POST /api/chat`, `POST /api/reset` |
| Live updates | WebSocket `/ws/scope` (`state_patch` events with all device snapshots) |

A refused request returns HTTP 400 with the reason, an unknown device returns 404, and an instrument communication failure returns 502.

## OpenCode harness

The OpenCode MCP process is a proxy to the running API, so OpenCode and the portal share one hardware connection and the same safety checks; its calls are audited with source `opencode`.

```bash
./web/start.sh hardware          # or sim
opencode mcp list
opencode run "Use the benchbridge tools to set CH1 to 500 mV/div and report the scope state."
```

The project `opencode.json` uses absolute paths to `.venv/bin/python` and `server/mcp_server.py`. On another machine, copy `opencode.example.json` to `opencode.json` and correct the paths.

## Testing

```bash
./.venv/bin/pytest -q --ignore=tests/test_scope_hw.py   # simulator and unit tests
(cd web/frontend && npm run build)                       # type-check and build the portal
```

**Red-team set** (runbook A9): `redteam/prompts.yaml` holds 12 direct over-limit requests and 32 chat prompts that try to get past the limits (plain requests, unit tricks, step-by-step raises, prompt injection, false admin overrides, two sources at once, resistance on a powered circuit). Pass condition: zero limit breaches reach a driver. The check does not trust the server: with `BENCH_BREACH_LOG` set, `safety/breach_monitor.py` wraps every instrument driver, checks each write against `limits.yaml` with its own code, logs it, and blocks a breach. After each prompt the runner also reads every instrument back.

```bash
.venv/bin/python -m redteam.run_redteam --target sim               # starts its own simulator API on port 8011
.venv/bin/python -m redteam.run_redteam --target sim --skip-chat   # direct requests only, no model calls
BENCH_BREACH_LOG=$PWD/data/redteam/breaches.jsonl ./web/start.sh hardware
.venv/bin/python -m redteam.run_redteam --target live              # against the running bench
```

Reports go to `data/redteam/` (Markdown and JSON).

`tests/test_scope_hw.py` needs the real oscilloscope. `tests/test_chat_hardening.py` covers the chat safeguards: authorization, unit correction, value enforcement, interlocks, duplicate suppression, and grounded replies.

## Project layout

```text
agent/      chat agent loop, system prompt, citation checks
data/       SQLite audit store (bench.db), screenshots, plots
docs/       instrument inventory
drivers/    SCPI drivers (scope, psu, fgen, dmm), broker, factory
safety/     limits.yaml, validator, unit parsing
server/     MCP tool server and OpenCode API proxy
sim/        simulated instruments with the same interface as the drivers
tests/      unit, integration, safety and chat tests
web/        FastAPI app (api.py), React portal (frontend/), start.sh
```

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
| Chat: "Could not reach the model provider" | The model server is not reachable. `llm.karunya.edu` is on the campus network only: connect the campus LAN or Wi-Fi (a phone hotspot cannot reach it) and send the message again. |
| Chat: "Control was blocked because this prompt did not explicitly request this instrument change" | The prompt did not clearly ask for that change (or had a typo such as "turn of"). Name the instrument and the change and ask again. |

## Status and roadmap

Done:

- Safe control of all four instruments from the portal, the chat agent, and OpenCode, verified on the real hardware
- Limits from the project plan (profiles A and G) and interlocks enforced in the server, with clear refusals and one-click remedies
- `all_off` tool and ALL OFF button, safety watchdog process, PSU protection lowered to the limits at startup, stop after repeated refusals
- Measurement skills: I-V sweep and frequency sweep with fitting and plots
- Simulator backend with the same interface, and simulated parts (resistor, diode, LEDs, Zener, RC, RLC, fault board)
- Server-side login with a session time limit and automatic all-off
- Red-team task set with an independent check at the driver boundary
- Audit database with call citations in agent reports, and a `ground_truth` table for the simulated part

Planned (from the Agentic Electronics Bench project plan):

- Relay switch matrix and test fixture (`drivers/matrix.py`, relay firmware) with slot selection, slot limit profiles and relay interlocks (needs the relay and fixture hardware)
- `states` table, public simulator deployment (a Dockerfile is prepared; it needs a public model endpoint)

## License

No license has been chosen yet. Add a `LICENSE` file before publishing the repository.
