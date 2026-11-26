"""End-to-end Ollama -> OpenAI client -> MCP simulator verification."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.error import URLError
from urllib.request import urlopen


def available_model() -> str:
    tags_url = os.environ.get("OLLAMA_TAGS_URL", "http://localhost:11434/api/tags")
    try:
        with urlopen(tags_url, timeout=5) as response:
            payload = json.loads(response.read())
    except (OSError, URLError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Ollama is not reachable at {tags_url}: {exc}") from exc
    models = payload.get("models", [])
    if not models:
        raise RuntimeError(f"Ollama returned no installed models from {tags_url}")
    names = [str(item.get("name", "")) for item in models if item.get("name")]
    if "qwen3:8b" in names:
        return "qwen3:8b"
    for item in models:
        if item.get("name") and "tools" in item.get("capabilities", []):
            return str(item["name"])
    return names[0]


def main() -> None:
    model = available_model()
    task = (
        "Characterise the signal on CH1. Report its frequency, Vpp, Vrms, and mean voltage, "
        "take a screenshot as evidence, and cite the call_id for every value."
    )
    project_root = Path(__file__).resolve().parents[1]
    with TemporaryDirectory(prefix="benchbridge-agent-e2e-") as temp_dir:
        temp = Path(temp_dir)
        env = os.environ.copy()
        # This test discovers an installed Ollama model, so it must not inherit
        # a Gemini/hosted provider URL from the user's .env configuration.
        env["LLM_BASE_URL"] = "http://localhost:11434/v1"
        env["LLM_API_KEY"] = "ollama"
        env["LLM_MODEL"] = model
        env["BENCH_DB_PATH"] = str(temp / "bench.db")
        env["BENCH_SCREENSHOT_DIR"] = str(temp / "screenshots")
        command = [
            sys.executable, "-m", "agent.run_agent", "--backend", "sim",
            "--model", model, "--task", task,
        ]
        completed = subprocess.run(
            command,
            cwd=project_root,
            env=env,
            text=True,
            capture_output=True,
            timeout=int(os.environ.get("AGENT_E2E_TIMEOUT", "600")),
        )
        output = completed.stdout + completed.stderr
        print(f"Selected Ollama model: {model}")
        print(output)
        assert completed.returncode == 0, f"Agent failed with exit code {completed.returncode}"
        assert "CITATION CHECK: PASS" in output
        assert "TOOL: bench_status" in output
        assert "TOOL: scope_measure" in output
        assert "TOOL: scope_screenshot" in output
        assert "FINAL REPORT" in output


if __name__ == "__main__":
    main()
