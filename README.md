# BenchBridge

BenchBridge is a web-based Keysight instrument control portal. It currently targets the DSOX1204G oscilloscope over LAN through PyVISA and includes a deterministic simulator for offline development. Operators use a React virtual front panel, while FastAPI routes instrument commands through a per-device broker, safety validation, shadow state, and SQLite audit logging.

The repository also contains a chat agent connected through the MCP SDK. OpenCode Harness integration and support for additional instruments are planned.

## Architecture

```text
+---------------------+          +----------------------+
| React Portal        |          | Future OpenCode      |
| Virtual Front Panel |          | Harness              |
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
                | Instrument Broker      |
                | Per-device lock        |
                | Shadow State           |
                | Safety: limits.yaml    |
                | SQLite audit log       |
                +-----------+------------+
                            |
                            v
                +-----------+------------+
                | Scope Driver            |
                +------+------------+-----+
                       |            |
                 PyVISA over LAN   Simulator
                       |            |
                       v            v
                   DSOX1204G    sim/scope_sim.py
```

The chat agent uses the MCP server for instrument operations; API and agent operations share the broker and simulator or hardware driver.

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
| `VISA_RESOURCE` | PyVISA resource for the scope | Code has a local LAN fallback; set the actual scope address in `.env` |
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

Existing endpoints remain available: `/api/status`, `/api/telemetry`, `/api/chat`, `/api/reset`, and `/screenshots/...`.

The portal includes channel, timebase, trigger, acquisition, math/FFT, cursor, and function-generator controls; a live waveform plot and screenshot mirror; measurements; chat; and the SQLite-backed audit view. Instrument writes are validated against `safety/limits.yaml` and serialized by the broker.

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

## Roadmap

| Phase | Scope | Status |
| --- | --- | --- |
| 1 | Backend engine, simulator, broker, safety, and audit foundation | Complete |
| 2 | Interactive React instrument portal | Complete |
| 3 | REST/WebSocket frontend-backend integration | Complete |
| 4 | Expanded agent workflows and operator automation | Planned |
| 5 | OpenCode Harness integration | Planned |
| 6 | Multi-instrument rollout and deployment hardening | Planned |

Planned instrument families include the Keysight E36103B PSU, 33522B function generator, and 34461A DMM, using the same driver and broker pattern.
