# BenchBridge

BenchBridge is a web-based Keysight bench control portal. The DSOX1204G oscilloscope remains the primary instrument, with inventory-driven support for a DC power supply and digital multimeter. FastAPI routes commands through an independent per-device broker lock, safety validation, shadow state, and SQLite audit logging.

The repository also contains a chat agent connected through the MCP SDK and an OpenCode MCP harness that forwards external tool calls to the running FastAPI broker.

## Architecture

```text
+---------------------+          +----------------------+
| React Portal        |          | OpenCode Harness     |
| Virtual Front Panel |          | stdio MCP proxy      |
+----------+----------+          +----------+-----------+
           |                                |
           +---------------+----------------+
                           v
                +------------------------+
                | FastAPI REST +         |
                | WebSockets (/ws/scope) |
                +-----------+------------+
                            |
                            v
                +------------------------+
                | Instrument Registry    |
                | docs/inventory.yaml    |
                +-----------+------------+
                            |
                            v
                +------------------------+
                | Instrument Broker      |
                | Independent lock/state |
                | Per-device safety      |
                | SQLite audit + device_id|
                +-----------+------------+
          +-----------------+-----------------+
          |                 |                 |
          v                 v                 v
   +-------------+   +-------------+   +-------------+
   | Scope       |   | PSU         |   | DMM         |
   | PyVISA/Sim  |   | PyVISA/Sim  |   | PyVISA/Sim  |
   +------+------+   +------+------+   +------+------+
          |                 |                 |
          v                 v                 v
       DSOX1204G        E36103B           34461A
```

The chat agent and OpenCode MCP proxy use the same FastAPI broker as the portal. The stdio MCP process forwards to FastAPI and never opens a second VISA session.

## Technology

- Python 3.14, FastAPI, Uvicorn, Pydantic 2, PyVISA, PyVISA-py, NumPy, and Matplotlib
- SQLite for call, measurement, and artifact audit records
- MCP Python SDK and the OpenAI Python SDK's `AsyncOpenAI` client for agent tool access
- React 18, TypeScript 5.6, Vite 5, Tailwind CSS 4, and React state hooks
- `safety/limits.yaml` for instrument command bounds and allowed values

## Quick start

### Requirements

- Python 3.14
- Node.js and npm
- For chat, a reachable OpenAI-compatible API. The example defaults to local Ollama at `http://localhost:11434/v1`.
- For hardware mode, a DSOX1204G reachable over LAN and a valid VISA resource address

### Install

From the repository root:

```bash
python3.14 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp .env.example .env
cd web/frontend
npm install
cd ../..
```

Edit `.env` if you need a different chat endpoint, model, or VISA address. `.env.example` contains safe placeholders only. `VISA_RESOURCE` uses the PyVISA LAN form, for example `TCPIP::<scope-ip>::INSTR`; replace `<scope-ip>` with the address configured on your scope.

### Run in simulator mode

The simulator requires no attached instrument. From the repository root:

```bash
./web/start.sh sim
```

The script starts FastAPI on port `8000` and Vite on port `5173`. Open <http://localhost:5173>. The Vite development server proxies `/api` and `/ws` requests to FastAPI.

### Run with a live DSOX1204G

Set the correct LAN resource in `.env`, then run:

```bash
./web/start.sh hardware
```

The launcher argument selects the backend and takes precedence over `BENCH_BACKEND` in `.env`. Hardware mode requires a working VISA backend and network access from the host to the oscilloscope. Use `./web/start.sh sim` to switch back to the simulator.

### Run services separately

For development workflows that start each process independently:

```bash
BENCH_BACKEND=sim ./.venv/bin/python -m uvicorn web.api:app --host 0.0.0.0 --port 8000
```

In another terminal:

```bash
cd web/frontend
npm run dev -- --host 0.0.0.0
```

Change `BENCH_BACKEND` to `hardware` for the live scope. The API reads `.env` at startup; environment variables already exported by the process take precedence.

## Configuration

| Variable | Purpose | Default |
| --- | --- | --- |
| `BENCH_BACKEND` | `sim` or `hardware` for direct API startup | `sim` |
| `BENCH_INVENTORY_PATH` | Instrument registry YAML | `docs/inventory.yaml` |
| `VISA_RESOURCE` | Optional PyVISA override for the primary scope | Inventory resource |
| `PSU_VISA_RESOURCE` | Optional PSU PyVISA override | Inventory resource |
| `DMM_VISA_RESOURCE` | Optional DMM PyVISA override | Inventory resource |
| `BENCH_DB_PATH` | SQLite database file | `data/bench.db` |
| `LLM_BASE_URL` | OpenAI-compatible chat API URL | `http://localhost:11434/v1` |
| `LLM_API_KEY` | API token for that endpoint | `ollama` for local Ollama |
| `LLM_MODEL` | Chat model identifier | `qwen3:8b` |
| `LLM_TEMPERATURE` | Agent sampling temperature | `0.1` |
| `LLM_THINK` | Optional provider reasoning flag | `false` |
| `LLM_KEEP_ALIVE` | Optional provider model keep-alive setting | `15m` |

`web/start.sh` chooses the backend from its first argument (`sim` by default), then exports it for FastAPI and the MCP child process. The `.env` `BENCH_BACKEND` value applies when starting the API directly.

## API and features

The REST scope API is under `/api/v1/scope/`:

- `GET /state`, `GET /measure`, `GET /cursors`, and `GET /waveform`
- `POST /channel`, `/timebase`, `/horizontal`, `/trigger`, `/trigger/sweep`, and `/trigger/force`
- `POST /acquire`, `/default`, `/display/clear`, `/math`, `/fft`, `/cursors`, `/setup/slot`, and `/wgen`
- `POST /screenshot` captures a display image and returns its same-origin `/screenshots/...` URL
- WebSocket `/ws/scope` publishes `state_patch` events to portal clients

Multi-instrument routes include `GET /api/v1/devices`, `POST /api/v1/psu/{device_id}/configure`, `/output`, `GET /api/v1/psu/{device_id}/measure`, `POST /api/v1/dmm/{device_id}/configure`, and `GET /api/v1/dmm/{device_id}/read`. Device state patches include registry snapshots while retaining the existing scope `state` field.

Existing endpoints remain available: `/api/status`, `/api/telemetry`, `/api/chat`, `/api/reset`, and `/screenshots/...`.

The portal includes channel, timebase, trigger, acquisition, math/FFT, cursor, and function-generator controls; a live waveform plot and screenshot mirror; measurements; chat; and the SQLite-backed audit view. Instrument writes are validated against `safety/limits.yaml` and serialized by the broker.

## Instrument Inventory and Safety

`docs/inventory.yaml` is the instrument registry. Each `devices` entry has a unique `device_id`, `type`, `model`, `visa_resource`, `enabled`, and `safety.profile`. `primary_device_id` stays set to `scope`, preserving the DSOX1204G as the default console. The shipped entries configure `scope`, `psu` (Keysight E36103B), and `dmm` (Keysight 34461A). Add instruments by appending an entry and implementing a matching driver adapter in `drivers/` and simulator in `sim/`.

Safety profiles live in `safety/limits.yaml` under `scope` and `devices`. The PSU profile caps voltage at 12 V and current at 1 A; the DMM profile allows DCV, ACV, DCI, and resistance with conservative readback caps. An inventory entry can select a profile or provide tighter per-device safety bounds. Set `enabled: false` to keep a configured device visible while making its tools unavailable.

Inventory VISA resources are defaults. `.env` may override them using `VISA_RESOURCE`, `PSU_VISA_RESOURCE`, and `DMM_VISA_RESOURCE`. Set `BENCH_INVENTORY_PATH` to select a different inventory YAML file.

## Validation

From the repository root:

```bash
./.venv/bin/pytest -q
```

Build the frontend:

```bash
cd web/frontend
npm run build
```

## OpenCode Harness

The OpenCode MCP process is an HTTP proxy. It does not create a PyVISA driver; each tool request goes to the already-running FastAPI service with `X-BenchBridge-Source: opencode`. The API applies the normal safety checks, broker lock, SQLite audit source, shadow state update, and WebSocket broadcast. OpenCode and the React portal therefore share one hardware connection.

Start BenchBridge in simulator mode (or use `hardware` for the live DSOX1204G):

```bash
./web/start.sh sim
```

In another terminal at the repository root, OpenCode reads the project `opencode.json` and starts the MCP proxy:

```bash
opencode mcp list
opencode run "Use the benchbridge tools to set CH1 to 500 mV/div, set the timebase to 1 ms/div, and report the resulting scope state."
```

Watch the React portal at <http://localhost:5173>; the controls should update as calls complete. To control the physical scope, start the first terminal with `./web/start.sh hardware` and set `VISA_RESOURCE` in `.env`. `BENCHBRIDGE_API_URL` defaults to `http://127.0.0.1:8000` in the project OpenCode configuration. See [OpenCode MCP server configuration](https://opencode.ai/docs/mcp-servers/) for local stdio server configuration details.

The repository configuration uses `.venv/bin/python` and `server/mcp_server.py`. Create `.venv` and install the project dependencies before starting OpenCode.

## Roadmap

| Phase | Scope | Status |
| --- | --- | --- |
| 1 | Backend engine, simulator, broker, safety, and audit foundation | Complete |
| 2 | Interactive React instrument portal | Complete |
| 3 | REST/WebSocket frontend-backend integration | Complete |
| 4 | Expanded agent workflows and operator automation | Complete |
| 5 | OpenCode Harness integration | Complete |
| 6 | Multi-instrument bench, device-aware audit, and final polish | Complete |

The current registry includes the DSOX1204G, E36103B PSU, and 34461A DMM. The Keysight 33522B external function generator remains a future instrument adapter.
