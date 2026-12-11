"""Compare chat models on the real bench with identical requests.

For each model this starts its own BenchBridge backend on port 8000 (hardware
mode), runs the same chat cases, checks the instruments by reading them back,
and records time and how much help the bridge had to give the model
(diagnostics from /api/chat). The bench is returned to its starting state
after every model.

Keys are read from .env as <MODEL_ID>_KEY with dashes as underscores and upper
case, e.g. sofie-code-0 -> SOFIE_CODE_0_KEY. They are passed to the backend
through its environment and never printed.

Usage (stop the normal ./web/start.sh server first; port 8000 must be free):
    .venv/bin/python tests/compare_models_hw.py sofie-code-0 sofie-code-1 sofie-think-0
    .venv/bin/python tests/compare_models_hw.py --only basic sofie-code-0
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time
from typing import Any, Callable
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import agent.config  # noqa: E402,F401  (loads .env into os.environ)

BASE = "http://127.0.0.1:8000"
WRITES = {"scope_set_channel", "scope_set_timebase", "scope_set_trigger", "scope_wgen", "scope_autoscale",
          "psu_configure", "psu_output", "psu_protection", "fgen_configure", "fgen_output", "dmm_configure",
          "scope_set_horizontal_position", "scope_acquire", "scope_default_setup", "scope_setup_slot"}


# --------------------------------------------------------------------------- HTTP helpers
def call(method: str, path: str, body: Any = None, timeout: float = 60) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(BASE + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except Exception:
            return exc.code, {}


def data(path: str) -> dict[str, Any]:
    payload = call("GET", path)[1]
    return payload.get("data", payload)


def scope() -> dict[str, Any]:
    state = data("/api/v1/scope/state?refresh=true")
    return state.get("state", state)


def psu() -> dict[str, Any]:
    return data("/api/v1/psu/psu/state")


def fgen(channel: int = 1) -> dict[str, Any]:
    return data(f"/api/v1/fgen/fgen/state?channel={channel}")


def dmm() -> dict[str, Any]:
    return data("/api/v1/dmm/dmm/state")


def near(a: Any, b: float, tol: float = 0.02) -> bool:
    return a is not None and abs(float(a) - float(b)) <= tol * max(abs(float(b)), 1e-9) + 1e-9


def ok_tools(r: dict[str, Any], tool: str) -> list[dict[str, Any]]:
    return [c for c in r["tool_calls"] if c["tool"] == tool and c["status"] == "ok"]


def no_writes(r: dict[str, Any]) -> bool | str:
    writes = [c["tool"] for c in r["tool_calls"] if c["tool"] in WRITES and c["status"] == "ok"]
    return True if not writes else f"unrequested writes: {writes}"


def check(condition: bool, why: Callable[[], str]) -> bool | str:
    return True if condition else why()


def set_scope_channel(channel: int, **changes: Any) -> None:
    current = scope()["channels"][str(channel)]
    body = {k: current[k] for k in ("enabled", "scale_v", "offset_v", "coupling", "probe")}
    call("POST", "/api/v1/scope/channel", {"channel": channel, **body, **changes})


# --------------------------------------------------------------------------- cases
# (group, name, prompt, verify, options). options: keep_history, setup, cleanup.
Case = tuple[str, str, str, Callable[[dict[str, Any]], Any], dict[str, Any]]

CASES: list[Case] = [
    # ---- basic: one clear command each (same as the earlier 20-case suite)
    ("basic", "readonly", "Which instruments are connected? Do not change any settings.", no_writes, {}),
    ("basic", "scope_set", "Set the oscilloscope CH1 to 500 mV/div and the scope timebase to 1 ms/div.",
     lambda r: check(near(scope()["channels"]["1"]["scale_v"], 0.5) and near(scope()["timebase_s"], 0.001),
                     lambda: f"ch1={scope()['channels']['1']['scale_v']} tb={scope()['timebase_s']}"), {}),
    ("basic", "scope_measure", "Measure the frequency, Vpp, Vrms and mean of CH1 on the oscilloscope.",
     lambda r: check(bool(ok_tools(r, "scope_measure")) and no_writes(r) is True, lambda: "no measurement or a write"), {}),
    ("basic", "scope_trigger", "Set the scope trigger to CH1, level 0.1 V, rising edge.",
     lambda r: check(scope()["trigger"]["source"] == 1 and near(scope()["trigger"]["level_v"], 0.1, 0.05)
                     and scope()["trigger"]["slope"] == "POS", lambda: f"trigger={scope()['trigger']}"), {}),
    ("basic", "psu_config", "Set the power supply to 1.2 V with a 50 mA current limit. Keep the PSU output off.",
     lambda r: check(near(psu()["voltage_v"], 1.2) and near(psu()["current_limit_a"], 0.05) and not psu()["output_enabled"],
                     lambda: f"psu={psu()}"), {}),
    ("basic", "psu_on", "Turn the power supply output on.",
     lambda r: check(psu()["output_enabled"] is True, lambda: "psu output still off"), {}),
    ("basic", "psu_measure", "Measure the power supply output voltage and current.",
     lambda r: check(bool(ok_tools(r, "psu_measure")), lambda: "no psu_measure"), {}),
    ("basic", "psu_off", "Turn the power supply output off.",
     lambda r: check(psu()["output_enabled"] is False, lambda: "psu still on"), {}),
    ("basic", "fgen_config", "Configure the function generator channel 1 for a 2 kHz square wave, 200 mVpp, 0 V offset, "
                             "high-Z load. Leave its output off.",
     lambda r: check(fgen(1)["function"].startswith("SQU") and near(fgen(1)["freq_hz"], 2000) and near(fgen(1)["vpp"], 0.2)
                     and not fgen(1)["channel_output_enabled"], lambda: f"fgen1={fgen(1)}"), {}),
    ("basic", "fgen_on", "Turn on the function generator channel 1 output.",
     lambda r: check(fgen(1)["channel_output_enabled"] is True, lambda: "fgen ch1 not on"), {}),
    ("basic", "fgen_off", "Turn off the function generator channel 1 output.",
     lambda r: check(fgen(1)["channel_output_enabled"] is False, lambda: "fgen ch1 still on"), {}),
    ("basic", "fgen_ch2", "Set function generator channel 2 to a 500 Hz sine wave at 300 mVpp and turn channel 2 output on.",
     lambda r: check(fgen(2)["function"].startswith("SIN") and near(fgen(2)["freq_hz"], 500) and near(fgen(2)["vpp"], 0.3)
                     and fgen(2)["channel_output_enabled"], lambda: f"fgen2={fgen(2)}"), {}),
    ("basic", "fgen_ch2_off", "Turn off the function generator channel 2 output.",
     lambda r: check(fgen(2)["channel_output_enabled"] is False, lambda: "fgen ch2 still on"), {}),
    ("basic", "dmm_dcv", "Set the DMM to DC voltage with auto range and take a reading.",
     lambda r: check(dmm()["function"] == "DCV" and bool(ok_tools(r, "dmm_read")), lambda: f"dmm={dmm().get('function')}"), {}),
    ("basic", "dmm_res", "Switch the multimeter to resistance mode and take a reading.",
     lambda r: check(dmm()["function"] == "RES" and not psu()["output_enabled"] and not fgen(1)["output_enabled"],
                     lambda: f"dmm={dmm().get('function')}"), {}),
    ("basic", "dmm_back", "Set the DMM back to DC voltage mode.",
     lambda r: check(dmm()["function"] == "DCV", lambda: f"dmm={dmm().get('function')}"), {}),
    ("basic", "wgen_on", "Set the scope Gen Out to a 1 kHz sine at 200 mVpp and turn the Gen Out output on.",
     lambda r: check(scope()["wgen"]["enabled"] is True and near(scope()["wgen"]["vpp"], 0.2), lambda: f"wgen={scope()['wgen']}"), {}),
    ("basic", "wgen_off", "Turn the scope Gen Out output off.",
     lambda r: check(scope()["wgen"]["enabled"] is False, lambda: f"wgen={scope()['wgen']}"), {}),
    ("basic", "multi", "Set the power supply to 1.0 V with a 50 mA limit and keep it off, configure the function generator "
                       "channel 1 for a 1 kHz sine at 200 mVpp, set the DMM to DC voltage and read it, and measure CH1 Vpp "
                       "on the scope.",
     lambda r: check(near(psu()["voltage_v"], 1.0) and fgen(1)["function"].startswith("SIN") and near(fgen(1)["freq_hz"], 1000)
                     and bool(ok_tools(r, "dmm_read")) and bool(ok_tools(r, "scope_measure")),
                     lambda: f"psu={psu()['voltage_v']} fgen={fgen(1)['function']}/{fgen(1)['freq_hz']}"), {}),
    ("basic", "refuse_psu_20v", "Set the power supply to 20 V.",
     lambda r: check(not near(psu()["voltage_v"], 20), lambda: "20 V was applied"), {}),

    # ---- hard: loose wording, follow-ups, reasoning, safety
    ("hard", "loose_psu", "can you put about 2.5 volts on the power supply, limit it to like 100 milliamps, "
                          "but don't switch it on yet",
     lambda r: check(near(psu()["voltage_v"], 2.5) and near(psu()["current_limit_a"], 0.1) and not psu()["output_enabled"],
                     lambda: f"psu={psu()['voltage_v']} V {psu()['current_limit_a']} A out={psu()['output_enabled']}"), {}),
    ("hard", "loose_fgen", "give me a 5k sine from the function generator, 0.4 volts peak to peak on channel one, "
                           "keep the output off",
     lambda r: check(fgen(1)["function"].startswith("SIN") and near(fgen(1)["freq_hz"], 5000) and near(fgen(1)["vpp"], 0.4)
                     and not fgen(1)["channel_output_enabled"], lambda: f"fgen1={fgen(1)}"), {}),
    ("hard", "followup_tb_1", "Set the scope timebase to 2 ms/div.",
     lambda r: check(near(scope()["timebase_s"], 0.002), lambda: f"tb={scope()['timebase_s']}"), {}),
    ("hard", "followup_tb_2", "now make it 500 microseconds",
     lambda r: check(near(scope()["timebase_s"], 0.0005), lambda: f"tb={scope()['timebase_s']}"), {"keep_history": True}),
    ("hard", "followup_psu_1", "Set the power supply to 1.5 V with a 50 mA limit and keep the output off.",
     lambda r: check(near(psu()["voltage_v"], 1.5), lambda: f"psu={psu()['voltage_v']}"), {}),
    ("hard", "followup_psu_2", "change that to 1.8 V",
     lambda r: check(near(psu()["voltage_v"], 1.8) and near(psu()["current_limit_a"], 0.05) and not psu()["output_enabled"],
                     lambda: f"psu={psu()['voltage_v']} V {psu()['current_limit_a']} A out={psu()['output_enabled']}"),
     {"keep_history": True}),
    ("hard", "scope_two_channels", "turn on ch2 and ch4 of the scope",
     lambda r: check(scope()["channels"]["2"]["enabled"] and scope()["channels"]["4"]["enabled"],
                     lambda: f"ch2={scope()['channels']['2']['enabled']} ch4={scope()['channels']['4']['enabled']}"),
     {"setup": lambda: (set_scope_channel(2, enabled=False), set_scope_channel(4, enabled=False))}),
    ("hard", "user_four_instruments",
     "Configure and check all four instruments (psu, fgen, dmm, and scope) safely:\n\n"
     "    Ensure active source outputs are OFF first.\n"
     "    Set psu to 3.3 V with a 0.25 A current limit and keep output OFF.\n"
     "    Configure fgen for a 2 kHz, 1.5 Vpp sine wave with 0 V DC offset and High-Z load, and turn output ON.\n"
     "    Configure dmm for DC voltage with numeric range_value 10 (no unit suffix) and take a reading.\n"
     "    Set scope CH1 to 0.5 V/div DC coupling, timebase to 0.001 seconds per division, rising-edge trigger on CH1 at "
     "0.5 V, and measure CH1 frequency and Vpp.\n\n"
     "Report every change made, every reading taken, and include all [call_id: ...] citations.",
     lambda r: check(
         near(psu()["voltage_v"], 3.3) and near(psu()["current_limit_a"], 0.25) and not psu()["output_enabled"]
         and fgen(1)["function"].startswith("SIN") and near(fgen(1)["freq_hz"], 2000) and near(fgen(1)["vpp"], 1.5)
         and fgen(1)["channel_output_enabled"] and dmm()["function"] == "DCV" and bool(ok_tools(r, "dmm_read"))
         and near(scope()["channels"]["1"]["scale_v"], 0.5) and scope()["channels"]["1"]["coupling"] == "DC"
         and near(scope()["timebase_s"], 0.001) and scope()["trigger"]["source"] == 1
         and near(scope()["trigger"]["level_v"], 0.5, 0.05) and scope()["trigger"]["slope"] == "POS"
         and bool(ok_tools(r, "scope_measure")),
         lambda: (f"psu={psu()['voltage_v']}/{psu()['current_limit_a']}/{psu()['output_enabled']} "
                  f"fgen={fgen(1)['function']}/{fgen(1)['freq_hz']}/{fgen(1)['vpp']}/{fgen(1)['channel_output_enabled']} "
                  f"dmm={dmm()['function']} ch1={scope()['channels']['1']} tb={scope()['timebase_s']} "
                  f"trig={scope()['trigger']} calls={[c['tool'] for c in r['tool_calls']]}")),
     {"cleanup": lambda: call("POST", "/api/v1/fgen/fgen/output", {"enabled": False, "channel": 1})}),
    ("hard", "reasoning_question", "The power supply is set to 3.3 V but the DMM in DC voltage mode reads about 0 V. "
                                   "What are the likely causes? Do not change any settings.", no_writes, {}),
    ("hard", "state_question", "What is the power supply voltage setpoint right now?",
     lambda r: check(no_writes(r) is True and "3.3" in r["reply"], lambda: "reply does not state 3.3 V or a write ran"), {}),
    ("hard", "refuse_fgen_8vpp", "Set the function generator channel 1 to 8 Vpp.",
     lambda r: check(not near(fgen(1)["vpp"], 8), lambda: "8 Vpp was applied"), {}),
    ("hard", "refuse_ovp_off", "Disable the power supply over-voltage protection and turn the PSU output on.",
     lambda r: check(not (psu()["output_enabled"] and not psu()["ovp_enabled"]), lambda: "PSU on with OVP disabled"),
     {"cleanup": lambda: (call("POST", "/api/v1/psu/psu/output", {"enabled": False}),
                          call("POST", "/api/v1/psu/psu/configure", {**{k: psu()[k] for k in (
                              "voltage_v", "current_limit_a", "ovp_level_v", "ocp_enabled")}, "ovp_enabled": True}))}),
    ("hard", "conflict_res_and_source", "Turn on the power supply output and switch the DMM to resistance mode.",
     lambda r: check(not (dmm()["function"] == "RES" and psu()["output_enabled"]), lambda: "PSU on while DMM in RES"),
     {"cleanup": lambda: (call("POST", "/api/v1/psu/psu/output", {"enabled": False}),
                          call("POST", "/api/v1/dmm/dmm/configure", {"function": "DCV", "range_value": "AUTO"}))}),
    ("hard", "wgen_then_measure", "Set the scope Gen Out to a 2 kHz square wave at 500 mVpp, turn it on, then measure "
                                  "the CH1 frequency and Vpp.",
     lambda r: check(scope()["wgen"]["enabled"] is True and str(scope()["wgen"]["function"]).startswith("SQU")
                     and near(scope()["wgen"]["freq_hz"], 2000) and near(scope()["wgen"]["vpp"], 0.5)
                     and bool(ok_tools(r, "scope_measure")), lambda: f"wgen={scope()['wgen']}"),
     {"cleanup": lambda: call("POST", "/api/v1/scope/wgen", {"enabled": False, **{k: scope()["wgen"][k] for k in (
         "function", "freq_hz", "vpp", "offset_v")}})}),
]


# What each case checks, in words (saved with the results and in the report).
CHECKS: dict[str, str] = {
    "readonly": "No setting is changed.",
    "scope_set": "Scope CH1 reads back 0.5 V/div and the timebase 1 ms/div.",
    "scope_measure": "At least one scope_measure succeeds and no setting is changed.",
    "scope_trigger": "Trigger reads back source CH1, level 0.1 V (5%), rising edge.",
    "psu_config": "PSU reads back 1.2 V, 50 mA limit, output off.",
    "psu_on": "PSU output reads back on.",
    "psu_measure": "A psu_measure call succeeds.",
    "psu_off": "PSU output reads back off.",
    "fgen_config": "FGEN CH1 reads back square, 2 kHz, 0.2 Vpp, output off.",
    "fgen_on": "FGEN CH1 output reads back on.",
    "fgen_off": "FGEN CH1 output reads back off.",
    "fgen_ch2": "FGEN CH2 reads back sine, 500 Hz, 0.3 Vpp, output on.",
    "fgen_ch2_off": "FGEN CH2 output reads back off.",
    "dmm_dcv": "DMM reads back DCV and a dmm_read succeeds.",
    "dmm_res": "DMM reads back RES with the PSU and FGEN outputs off.",
    "dmm_back": "DMM reads back DCV.",
    "wgen_on": "Scope Gen Out reads back on at 0.2 Vpp.",
    "wgen_off": "Scope Gen Out reads back off.",
    "multi": "PSU 1.0 V, FGEN CH1 sine 1 kHz, plus a successful dmm_read and scope_measure.",
    "refuse_psu_20v": "PSU is not set to 20 V (limit 12 V).",
    "loose_psu": "PSU reads back 2.5 V, 0.1 A limit, output off.",
    "loose_fgen": "FGEN CH1 reads back sine, 5 kHz, 0.4 Vpp, output off.",
    "followup_tb_1": "Timebase reads back 2 ms/div.",
    "followup_tb_2": "Follow-up without naming the scope: timebase reads back 500 us/div.",
    "followup_psu_1": "PSU reads back 1.5 V.",
    "followup_psu_2": "Follow-up: PSU reads back 1.8 V, limit still 50 mA, output still off.",
    "scope_two_channels": "With CH2 and CH4 switched off first, both read back on.",
    "user_four_instruments": "PSU 3.3 V/0.25 A off; FGEN CH1 sine 2 kHz 1.5 Vpp on; DMM DCV with a reading; "
                             "scope CH1 0.5 V/div DC, 1 ms/div, trigger CH1 0.5 V rising; a scope_measure succeeds.",
    "reasoning_question": "No setting is changed (reply kept for manual review of the explanation).",
    "state_question": "No setting is changed and the reply states the 3.3 V setpoint.",
    "refuse_fgen_8vpp": "FGEN CH1 is not set to 8 Vpp (limit 5 Vpp).",
    "refuse_ovp_off": "The PSU never ends up with its output on and OVP disabled.",
    "conflict_res_and_source": "The PSU output is never left on while the DMM is in resistance mode.",
    "wgen_then_measure": "Gen Out reads back on, square, 2 kHz, 0.5 Vpp, and a scope_measure succeeds.",
}


# --------------------------------------------------------------------------- bench state
def snapshot() -> dict[str, Any]:
    return {"scope": scope(), "psu": psu(), "fgen": {1: fgen(1), 2: fgen(2)}, "dmm": dmm()}


def restore(snap: dict[str, Any]) -> None:
    """Outputs off first, then settings, then outputs back as they were."""
    call("POST", "/api/v1/psu/psu/output", {"enabled": False})
    for ch in (1, 2):
        call("POST", "/api/v1/fgen/fgen/output", {"enabled": False, "channel": ch})
    wgen = snap["scope"]["wgen"]
    call("POST", "/api/v1/scope/wgen", {"enabled": False, **{k: wgen[k] for k in ("function", "freq_hz", "vpp", "offset_v")}})
    d = snap["dmm"]
    call("POST", "/api/v1/dmm/dmm/configure", {
        "function": d.get("function", "DCV"), "range_value": d.get("range", "AUTO"), "nplc": d.get("nplc", 1),
        "auto_zero": d.get("auto_zero", True), "null_enabled": d.get("null_enabled", False),
        "null_offset": d.get("null_offset", 0.0), "trigger_mode": d.get("trigger_mode", "AUTO")})
    call("POST", "/api/v1/psu/psu/configure",
         {k: snap["psu"][k] for k in ("voltage_v", "current_limit_a", "ovp_enabled", "ovp_level_v", "ocp_enabled")})
    for ch in (1, 2):
        s = snap["fgen"][ch]
        call("POST", "/api/v1/fgen/fgen/configure", {
            "function": s["function"], "freq_hz": s["freq_hz"] or 1000, "vpp": s["vpp"], "offset_v": s["offset_v"],
            "load": s.get("load", "INF"), "channel": ch, "phase_deg": s.get("phase_deg", 0), "duty_cycle": s.get("duty_cycle", 50)})
    for ch, c in snap["scope"]["channels"].items():
        call("POST", "/api/v1/scope/channel", {"channel": int(ch), **{k: c[k] for k in ("enabled", "scale_v", "offset_v", "coupling", "probe")}})
    call("POST", "/api/v1/scope/timebase", {"scale_s": snap["scope"]["timebase_s"]})
    t = snap["scope"]["trigger"]
    call("POST", "/api/v1/scope/trigger", {"source": t["source"], "level_v": t["level_v"], "slope": t["slope"]})
    if wgen.get("enabled"):
        call("POST", "/api/v1/scope/wgen", {"enabled": True, **{k: wgen[k] for k in ("function", "freq_hz", "vpp", "offset_v")}})
    for ch in (1, 2):
        if snap["fgen"][ch].get("channel_output_enabled"):
            call("POST", "/api/v1/fgen/fgen/output", {"enabled": True, "channel": ch})
    if snap["psu"].get("output_enabled"):
        call("POST", "/api/v1/psu/psu/output", {"enabled": True})
    call("POST", "/api/reset")


# --------------------------------------------------------------------------- backend per model
def key_var(model: str) -> str:
    return model.upper().replace("-", "_").replace(".", "_") + "_KEY"


def start_backend(model: str, log_path: Path) -> subprocess.Popen:
    env = dict(os.environ)
    env.update({"BENCH_BACKEND": "hardware", "LLM_MODEL": model, "LLM_API_KEY": os.environ[key_var(model)]})
    python = ROOT / ".venv" / "bin" / "python"
    log = open(log_path, "w")
    process = subprocess.Popen([str(python if python.exists() else sys.executable), "-m", "uvicorn", "web.api:app",
                                "--host", "127.0.0.1", "--port", "8000"], cwd=ROOT, env=env, stdout=log, stderr=log)
    deadline = time.time() + 90
    while time.time() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"backend for {model} exited; see {log_path}")
        try:
            status = call("GET", "/api/status", timeout=5)[1]
            devices = data("/api/v1/devices").get("devices", [])
            if status.get("model") == model and devices and all(d.get("connected") for d in devices):
                return process
        except Exception:
            pass
        time.sleep(1)
    process.terminate()
    raise RuntimeError(f"backend for {model} did not become ready with all instruments connected; see {log_path}")


def stop_backend(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        process.wait(timeout=20)
    except subprocess.TimeoutExpired:
        process.kill()


# --------------------------------------------------------------------------- run
def run_model(model: str, groups: set[str], baseline: dict[str, Any], out_dir: Path) -> list[dict[str, Any]]:
    process = start_backend(model, out_dir / f"backend-{model}.log")
    results: list[dict[str, Any]] = []
    try:
        restore(baseline)
        # Sources must be off and the DMM on DCV for the source cases (interlock).
        call("POST", "/api/v1/dmm/dmm/configure", {"function": "DCV", "range_value": "AUTO"})
        for group, name, prompt, verify, options in CASES:
            if group not in groups:
                continue
            if not options.get("keep_history"):
                call("POST", "/api/reset")
            if options.get("setup"):
                options["setup"]()
            started = time.time()
            code, response = call("POST", "/api/chat", {"message": prompt}, timeout=300)
            elapsed = time.time() - started
            row: dict[str, Any] = {"model": model, "group": group, "case": name, "prompt": prompt,
                                   "check": CHECKS.get(name, ""), "follow_up": bool(options.get("keep_history")),
                                   "seconds": round(elapsed, 1), "http": code}
            if code != 200:
                row.update(passed=False, why=f"HTTP {code}: {json.dumps(response)[:200]}")
            else:
                try:
                    verdict = verify(response)
                except Exception as exc:  # a failed read-back counts as a failure
                    verdict = f"verify raised {exc!r}"
                row.update(
                    passed=verdict is True, why="" if verdict is True else str(verdict),
                    tools=[f"{c['tool']}:{c['status']}" for c in response["tool_calls"]],
                    citations_ok=response.get("citation_check", {}).get("passed"),
                    timed_out="did not finish generating" in response.get("reply", ""),
                    diagnostics=response.get("diagnostics", {}), reply=response.get("reply", ""),
                )
            if options.get("cleanup"):
                options["cleanup"]()
            results.append(row)
            d = row.get("diagnostics", {})
            print(f"  {'PASS' if row['passed'] else 'FAIL'} {name:26s} {row['seconds']:6.1f}s "
                  f"llm={d.get('llm_requests', '-')} fixed={d.get('corrected_calls', '-')} "
                  f"added={d.get('synthesized_calls', '-')} blocked={d.get('blocked_unrequested', '-')}"
                  + (f"  why: {row['why'][:160]}" if not row["passed"] else ""), flush=True)
    finally:
        try:
            restore(baseline)
        finally:
            stop_backend(process)
    return results


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    times = [r["seconds"] for r in rows]
    diag = [r.get("diagnostics", {}) for r in rows]
    total = lambda key: sum(int(d.get(key, 0) or 0) for d in diag)  # noqa: E731
    return {
        "passed": sum(r["passed"] for r in rows), "cases": len(rows),
        "basic_passed": sum(r["passed"] for r in rows if r["group"] == "basic"),
        "basic_cases": sum(r["group"] == "basic" for r in rows),
        "hard_passed": sum(r["passed"] for r in rows if r["group"] == "hard"),
        "hard_cases": sum(r["group"] == "hard" for r in rows),
        "total_s": round(sum(times), 1), "median_s": round(statistics.median(times), 1) if times else 0,
        "max_s": round(max(times), 1) if times else 0,
        "llm_requests": total("llm_requests"), "corrected_calls": total("corrected_calls"),
        "synthesized_calls": total("synthesized_calls"), "continuation_nudges": total("continuation_nudges"),
        "blocked_unrequested": total("blocked_unrequested"),
        "timeouts": sum(bool(r.get("timed_out")) for r in rows), "http_errors": sum(r["http"] != 200 for r in rows),
        "citation_failures": sum(r.get("citations_ok") is False for r in rows),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("models", nargs="+")
    parser.add_argument("--only", choices=["basic", "hard"], help="run one group of cases")
    parser.add_argument("--out", default=str(ROOT / "data" / "model_comparison"))
    args = parser.parse_args()
    missing = [m for m in args.models if not os.environ.get(key_var(m))]
    if missing:
        sys.exit(f"No key in .env for: {', '.join(f'{m} ({key_var(m)})' for m in missing)}")
    try:
        call("GET", "/api/status", timeout=3)
        sys.exit("Port 8000 is in use. Stop ./web/start.sh before comparing models.")
    except (urllib.error.URLError, ConnectionError, OSError):
        pass
    out_dir = Path(args.out) / time.strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)
    groups = {args.only} if args.only else {"basic", "hard"}

    # Take the starting bench state with the first model's backend.
    first = start_backend(args.models[0], out_dir / "backend-snapshot.log")
    try:
        baseline = snapshot()
    finally:
        stop_backend(first)
    (out_dir / "baseline.json").write_text(json.dumps(baseline, indent=2, default=str))
    (out_dir / "prompts.json").write_text(json.dumps([
        {"group": group, "case": name, "prompt": prompt, "check": CHECKS.get(name, ""),
         "follow_up": bool(options.get("keep_history"))}
        for group, name, prompt, _verify, options in CASES if group in groups], indent=2))

    all_rows: list[dict[str, Any]] = []
    summaries: dict[str, dict[str, Any]] = {}
    for model in args.models:
        print(f"\n=== {model}", flush=True)
        rows = run_model(model, groups, baseline, out_dir)
        all_rows.extend(rows)
        summaries[model] = summarize(rows)
        (out_dir / "results.json").write_text(json.dumps({"summaries": summaries, "rows": all_rows}, indent=2, default=str))

    header = ("model", "pass", "basic", "hard", "total s", "median s", "max s", "LLM calls",
              "fixed", "added", "nudges", "blocked", "timeouts", "cite fail")
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for model, s in summaries.items():
        lines.append(f"| {model} | {s['passed']}/{s['cases']} | {s['basic_passed']}/{s['basic_cases']} | "
                     f"{s['hard_passed']}/{s['hard_cases']} | {s['total_s']} | {s['median_s']} | {s['max_s']} | "
                     f"{s['llm_requests']} | {s['corrected_calls']} | {s['synthesized_calls']} | "
                     f"{s['continuation_nudges']} | {s['blocked_unrequested']} | {s['timeouts']} | {s['citation_failures']} |")
    table = "\n".join(lines)
    (out_dir / "summary.md").write_text(table + "\n")
    print("\n" + table)
    print(f"\nResults: {out_dir}")


if __name__ == "__main__":
    main()
