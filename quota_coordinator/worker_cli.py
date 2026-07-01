import json
import logging
import math
import os
import re
import shlex
import socket
import subprocess
import time
from typing import Any

import httpx


DEFAULT_SERVER_URL = "http://127.0.0.1:8000"
DEFAULT_CODEX_COMMAND = 'codex exec -- "{prompt}"'
TRUNCATION_MARKER = "\n[output truncated]"
LOGGER = logging.getLogger(__name__)
TOKEN_PATTERNS = {
    "input_tokens": re.compile(r"input\s+tokens?\s*[:=]\s*(\d+)", re.IGNORECASE),
    "output_tokens": re.compile(r"output\s+tokens?\s*[:=]\s*(\d+)", re.IGNORECASE),
    "total_tokens": re.compile(r"total\s+tokens?\s*[:=]\s*(\d+)", re.IGNORECASE),
}


def build_command(
    template: str,
    prompt: str,
    command_argv: list[str] | None = None,
) -> list[str]:
    args = list(command_argv) if command_argv is not None else _split_command_template(template)
    command = [prompt if arg == "{prompt}" else arg for arg in args]
    if "{prompt}" not in args:
        command.append(prompt)
    return command


def truncate_output(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text

    marker = TRUNCATION_MARKER.encode("utf-8")
    if max_bytes <= len(marker):
        return marker[:max_bytes].decode("utf-8", errors="ignore")

    content_bytes = max_bytes - len(marker)
    return encoded[:content_bytes].decode("utf-8", errors="ignore") + TRUNCATION_MARKER


def run_local_command(
    template: str,
    prompt: str,
    timeout_seconds: float,
    max_output_bytes: int,
    command_argv: list[str] | None = None,
) -> dict[str, int | str]:
    completed = subprocess.run(
        build_command(template, prompt, command_argv),
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        check=False,
    )
    stdout = truncate_output(completed.stdout, max_output_bytes)
    stderr = truncate_output(completed.stderr, max_output_bytes)
    token_usage = parse_reported_token_usage(f"{stdout}\n{stderr}")
    if token_usage is None:
        token_usage = estimate_token_usage(prompt, stdout, stderr)
    return {
        "exit_code": completed.returncode,
        "stdout": stdout,
        "stderr": stderr,
        **token_usage,
    }


def parse_reported_token_usage(text: str) -> dict[str, int | str] | None:
    values: dict[str, int] = {}
    for key, pattern in TOKEN_PATTERNS.items():
        match = pattern.search(text)
        if match:
            values[key] = int(match.group(1))
    if not values:
        return None
    input_tokens = values.get("input_tokens")
    output_tokens = values.get("output_tokens")
    total_tokens = values.get("total_tokens")
    if total_tokens is None and input_tokens is not None and output_tokens is not None:
        total_tokens = input_tokens + output_tokens
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "token_source": "reported",
    }


def estimate_token_usage(prompt: str, stdout: str, stderr: str) -> dict[str, int | str]:
    input_tokens = _estimate_tokens(prompt)
    output_tokens = _estimate_tokens(stdout + stderr)
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "token_source": "estimated",
    }


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return math.ceil(len(text) / 4)


def main() -> None:
    server_url = os.environ.get("SERVER_URL", DEFAULT_SERVER_URL).rstrip("/")
    worker_token = _required_env("WORKER_TOKEN")
    worker_name = os.environ.get("WORKER_NAME") or socket.gethostname()
    poll_interval_seconds = _env_float("POLL_INTERVAL_SECONDS", 5.0)
    task_timeout_seconds = _env_float("TASK_TIMEOUT_SECONDS", 3600.0)
    codex_command = os.environ.get("CODEX_COMMAND", DEFAULT_CODEX_COMMAND)
    command_argv = _env_command_argv()
    max_output_bytes = _env_int("MAX_OUTPUT_BYTES", 20000)

    headers = {"Authorization": f"Bearer {worker_token}"}
    with httpx.Client(base_url=server_url, headers=headers, timeout=30.0) as client:
        registered = client.post("/api/workers/register", json={"name": worker_name})
        registered.raise_for_status()
        worker_id = registered.json()["worker_id"]

        while True:
            try:
                _post(client, "/api/workers/heartbeat", {"worker_id": worker_id})
                claimed = _post(
                    client,
                    "/api/workers/claim",
                    {"worker_id": worker_id, "lease_seconds": int(task_timeout_seconds)},
                )
            except Exception:
                LOGGER.exception("Worker heartbeat or claim failed")
                time.sleep(poll_interval_seconds)
                continue

            task = claimed.get("task")
            if task is None:
                time.sleep(poll_interval_seconds)
                continue

            process_task(
                client,
                worker_id,
                task,
                codex_command,
                command_argv,
                task_timeout_seconds,
                max_output_bytes,
            )


def process_task(
    client: httpx.Client,
    worker_id: int,
    task: dict[str, Any],
    command_template: str,
    command_argv: list[str] | None,
    timeout_seconds: float,
    max_output_bytes: int,
) -> None:
    task_id = int(task["id"])
    prompt = str(task["prompt"])
    try:
        _post(client, f"/api/workers/tasks/{task_id}/start", {"worker_id": worker_id})
        result = run_local_command(
            command_template,
            prompt,
            timeout_seconds,
            max_output_bytes,
            command_argv,
        )
    except Exception as exc:
        _safe_fail_task(client, worker_id, task_id, exc)
        return

    try:
        _post(
            client,
            f"/api/workers/tasks/{task_id}/finish",
                {
                    "worker_id": worker_id,
                    "exit_code": result["exit_code"],
                    "stdout": result["stdout"],
                    "stderr": result["stderr"],
                    "input_tokens": result.get("input_tokens"),
                    "output_tokens": result.get("output_tokens"),
                    "total_tokens": result.get("total_tokens"),
                    "token_source": result.get("token_source"),
                },
            )
    except Exception:
        LOGGER.exception("Reporting task finish failed")


def _safe_fail_task(
    client: httpx.Client,
    worker_id: int,
    task_id: int,
    exc: Exception,
) -> None:
    try:
        _post(
            client,
            f"/api/workers/tasks/{task_id}/fail",
            {"worker_id": worker_id, "error_message": str(exc)},
        )
    except Exception:
        LOGGER.exception("Reporting task failure failed")


def _post(client: httpx.Client, path: str, payload: dict[str, Any]) -> dict[str, Any]:
    response = client.post(path, json=payload)
    response.raise_for_status()
    return response.json()


def _split_command_template(template: str) -> list[str]:
    return [_strip_matching_quotes(arg) for arg in shlex.split(template, posix=(os.name != "nt"))]


def _strip_matching_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"{name} is required")
    return value


def _env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    return default if value is None else float(value)


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    return default if value is None else int(value)


def _env_command_argv() -> list[str] | None:
    value = os.environ.get("CODEX_COMMAND_ARGV")
    if value is None:
        return None
    parsed = json.loads(value)
    if not isinstance(parsed, list) or not all(isinstance(arg, str) for arg in parsed):
        raise ValueError("CODEX_COMMAND_ARGV must be a JSON list of strings")
    return parsed


if __name__ == "__main__":
    main()
