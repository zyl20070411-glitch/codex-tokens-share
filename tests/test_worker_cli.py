import subprocess
import sys

import pytest

from quota_coordinator.worker_cli import (
    build_command,
    estimate_token_usage,
    parse_reported_token_usage,
    process_task,
    run_local_command,
    truncate_output,
)


def test_build_command_replaces_prompt_placeholder():
    assert build_command('codex exec -- "{prompt}"', "hello") == [
        "codex",
        "exec",
        "--",
        "hello",
    ]


def test_build_command_keeps_quoted_prompt_as_one_argument():
    prompt = 'hello" --danger'

    assert build_command('codex exec -- "{prompt}"', prompt) == [
        "codex",
        "exec",
        "--",
        prompt,
    ]


def test_build_command_appends_prompt_when_no_placeholder():
    assert build_command("codex exec --", "hello") == ["codex", "exec", "--", "hello"]


def test_build_command_prefers_structured_argv():
    assert build_command(
        "ignored",
        "hello",
        command_argv=["codex", "exec", "--", "{prompt}"],
    ) == ["codex", "exec", "--", "hello"]


def test_build_command_supports_windows_style_executable_path():
    assert build_command(r'"C:\Program Files\Codex\codex.exe" exec -- "{prompt}"', "hello") == [
        r"C:\Program Files\Codex\codex.exe",
        "exec",
        "--",
        "hello",
    ]


def test_truncate_output_marks_truncated_text():
    text = truncate_output("abcdef", 4)

    assert text.encode("utf-8") == b"\n[ou"


def test_truncate_output_keeps_final_byte_length_with_marker():
    text = truncate_output("abcdefghijklmnopqrstuvwxyz", 20)

    assert text.endswith("[output truncated]")
    assert len(text.encode("utf-8")) <= 20


def test_truncate_output_preserves_valid_multibyte_utf8():
    text = truncate_output("你好abcdef", 22)

    assert text.startswith("你")
    assert len(text.encode("utf-8")) <= 22
    text.encode("utf-8")


def test_run_local_command_captures_exit_code_and_output():
    result = run_local_command(
        f'"{sys.executable}" -c "import sys; print(\'ok\'); print(\'bad\', file=sys.stderr); sys.exit(7)"',
        "ignored",
        timeout_seconds=5,
        max_output_bytes=100,
    )

    assert result["exit_code"] == 7
    assert result["stdout"] == "ok\n"
    assert result["stderr"] == "bad\n"
    assert result["token_source"] == "estimated"


def test_parse_reported_token_usage_from_output():
    usage = parse_reported_token_usage("input tokens: 12\noutput tokens: 34\ntotal tokens: 46")

    assert usage == {
        "input_tokens": 12,
        "output_tokens": 34,
        "total_tokens": 46,
        "token_source": "reported",
    }


def test_estimate_token_usage_uses_character_count():
    usage = estimate_token_usage("abcd", "abcdefgh", "")

    assert usage == {
        "input_tokens": 1,
        "output_tokens": 2,
        "total_tokens": 3,
        "token_source": "estimated",
    }


def test_run_local_command_estimates_tokens_when_no_reported_usage():
    result = run_local_command(
        f'"{sys.executable}" -c "print(\'abcdefgh\')"',
        "abcd",
        timeout_seconds=5,
        max_output_bytes=100,
    )

    assert result["token_source"] == "estimated"
    assert result["input_tokens"] == 1
    assert result["output_tokens"] >= 2
    assert result["total_tokens"] == result["input_tokens"] + result["output_tokens"]


def test_run_local_command_raises_on_timeout():
    with pytest.raises(subprocess.TimeoutExpired):
        run_local_command(
            f'"{sys.executable}" -c "import time; time.sleep(2)"',
            "ignored",
            timeout_seconds=0.01,
            max_output_bytes=100,
        )


def test_process_task_does_not_fail_task_when_finish_post_fails(monkeypatch):
    client = FakeClient(fail_paths={"/api/workers/tasks/123/finish"})

    monkeypatch.setattr(
        "quota_coordinator.worker_cli.run_local_command",
        lambda *args, **kwargs: {"exit_code": 0, "stdout": "ok", "stderr": ""},
    )

    process_task(client, 9, {"id": 123, "prompt": "hello"}, "codex exec -- {prompt}", None, 5, 100)

    assert "/api/workers/tasks/123/start" in client.paths
    assert "/api/workers/tasks/123/finish" in client.paths
    assert "/api/workers/tasks/123/fail" not in client.paths


def test_process_task_reports_timeout_and_swallows_fail_post_error(monkeypatch):
    client = FakeClient(fail_paths={"/api/workers/tasks/123/fail"})

    def raise_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=["codex"], timeout=1)

    monkeypatch.setattr("quota_coordinator.worker_cli.run_local_command", raise_timeout)

    process_task(client, 9, {"id": 123, "prompt": "hello"}, "codex exec -- {prompt}", None, 5, 100)

    assert "/api/workers/tasks/123/start" in client.paths
    assert "/api/workers/tasks/123/fail" in client.paths


class FakeClient:
    def __init__(self, fail_paths=None):
        self.fail_paths = set(fail_paths or [])
        self.requests = []

    @property
    def paths(self):
        return [path for path, _ in self.requests]

    def post(self, path, json):
        self.requests.append((path, json))
        return FakeResponse(should_fail=path in self.fail_paths)


class FakeResponse:
    def __init__(self, should_fail=False):
        self.should_fail = should_fail

    def raise_for_status(self):
        if self.should_fail:
            raise RuntimeError("post failed")

    def json(self):
        return {"ok": True}
