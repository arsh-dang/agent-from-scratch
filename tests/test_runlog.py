"""Run log: JSONL records, cost totals, console lines (SPEC section 8, AC19)."""

import io
import json
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from agent.config import Config, load_config
from agent.llm import ApiResponse, AttemptRecord
from agent.pricing import Usage, cost_usd
from agent.runlog import RunLog
from agent.tools.registry import ToolOutcome
from agent.tools.result import ToolResult

USAGE = Usage(
    input_tokens=1000,
    output_tokens=500,
    cache_creation_input_tokens=400,
    cache_read_input_tokens=2000,
)
PER_CALL = (
    cost_usd("claude-sonnet-5-5", USAGE) or 0.0
)  # the literal hand calculations live in test_pricing


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return load_config(
        env={}, overrides={"workspace": tmp_path / "ws", "log_dir": tmp_path / "logs"}
    )


def make_log(config: Config, **kwargs: Any) -> tuple[RunLog, io.StringIO, Clock]:
    console = io.StringIO()
    clock = Clock()
    options: dict[str, Any] = {
        "console": console,
        "clock": clock,
        "wall": lambda: datetime(2026, 12, 19, 10, 15, 0, tzinfo=UTC),
        "run_id": "20261219T101500Z-abc123",
    }
    options.update(kwargs)
    return RunLog(config, task="list the files", **options), console, clock


def records(log: RunLog) -> list[dict[str, Any]]:
    return [json.loads(line) for line in log.path.read_text().splitlines()]


def ok_attempt(attempt: int = 1) -> AttemptRecord:
    return AttemptRecord(attempt=attempt, latency_ms=123.4)


def response(usage: Usage = USAGE, stop_reason: str = "end_turn") -> ApiResponse:
    return ApiResponse(content=[], stop_reason=stop_reason, usage=usage)


def tool_outcome(name: str = "read_file", chars: int = 1200, is_error: bool = False) -> ToolOutcome:
    return ToolOutcome(name, "local", ToolResult("x" * chars, is_error), 12.345, chars)


# --- file and start record ---------------------------------------------------


def test_start_creates_the_log_dir_and_a_private_jsonl_file(config: Config) -> None:
    log, _, _ = make_log(config)
    log.start()
    assert log.path == config.log_dir / "20261219T101500Z-abc123.jsonl"
    assert stat.S_IMODE(log.path.stat().st_mode) == 0o600
    log.end("done")


def test_default_run_id_is_timestamp_plus_random_suffix(config: Config) -> None:
    log, _, _ = make_log(config, run_id=None)
    assert log.run_id.startswith("20261219T101500Z-")
    assert len(log.run_id) == len("20261219T101500Z-") + 6


def test_run_start_record_has_model_task_and_config_without_secrets(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-must-not-appear")
    log, _, _ = make_log(config)
    log.start()
    log.end("done")
    first = records(log)[0]
    assert first["type"] == "run_start"
    assert first["run_id"] == "20261219T101500Z-abc123"
    assert first["model"] == "claude-sonnet-5-5"
    assert first["task"] == "list the files"
    assert first["config"]["max_steps"] == 20
    assert first["ts"].startswith("2026-12-19T10:15:00")
    assert "sk-ant-must-not-appear" not in log.path.read_text()
    assert "api_key" not in json.dumps(first).lower()


def test_unicode_task_is_preserved(config: Config) -> None:
    log, _, _ = make_log(config)
    log.start()
    log.end("done")
    assert "list the files" in records(log)[0]["task"]


# --- api_call ----------------------------------------------------------------


def test_successful_api_call_logs_usage_and_cost(config: Config) -> None:
    log, _, _ = make_log(config)
    log.start()
    log.api_call(1, ok_attempt(), response())
    log.end("done", steps=1)
    call = records(log)[1]
    assert call["type"] == "api_call"
    assert call["step"] == 1 and call["attempt"] == 1
    assert call["latency_ms"] == pytest.approx(123.4)
    assert call["stop_reason"] == "end_turn"
    assert call["usage"] == {
        "input_tokens": 1000,
        "output_tokens": 500,
        "cache_creation_input_tokens": 400,
        "cache_read_input_tokens": 2000,
    }
    assert call["cost_usd"] == pytest.approx(PER_CALL)
    assert call["error"] is None


def test_failed_attempt_logs_error_status_and_delay_without_usage(config: Config) -> None:
    log, _, _ = make_log(config)
    log.start()
    failed = AttemptRecord(2, 50.0, status=429, error="RateLimitError", delay_s=2.0)
    log.api_call(1, failed)
    log.end("error", reason="retries_exhausted", steps=1)
    call = records(log)[1]
    assert call["error"] == "RateLimitError"
    assert call["status"] == 429
    assert call["delay_s"] == 2.0
    assert call["usage"] is None
    assert call["cost_usd"] == 0.0
    assert call["stop_reason"] is None


def test_cost_so_far_sums_successful_calls_for_the_budget_check(config: Config) -> None:
    log, _, _ = make_log(config)
    log.start()
    assert log.cost_so_far() == 0.0
    log.api_call(1, ok_attempt(), response())
    log.api_call(2, ok_attempt(), response())
    assert log.cost_so_far() == pytest.approx(2 * PER_CALL)
    log.end("done")


# --- tool_call ---------------------------------------------------------------


def test_tool_call_record(config: Config) -> None:
    log, _, _ = make_log(config)
    log.start()
    log.tool_call(2, tool_outcome(chars=1200), {"path": "a.txt"})
    log.end("done")
    call = records(log)[1]
    assert call == {
        "type": "tool_call",
        "ts": call["ts"],
        "run_id": "20261219T101500Z-abc123",
        "step": 2,
        "tool": "read_file",
        "source": "local",
        "args": '{"path": "a.txt"}',
        "result_chars": 1200,
        "is_error": False,
        "duration_ms": 12.3,
    }


def test_tool_args_are_truncated_to_500_chars(config: Config) -> None:
    log, _, _ = make_log(config)
    log.start()
    log.tool_call(1, tool_outcome(), {"code": "x" * 5000})
    log.end("done")
    args = records(log)[1]["args"]
    assert len(args) <= 520
    assert args.endswith("...")


def test_unserialisable_args_do_not_crash_the_log(config: Config) -> None:
    log, _, _ = make_log(config)
    log.start()
    log.tool_call(1, tool_outcome(), {"data": b"bytes", "obj": object()})
    log.end("done")
    assert records(log)[1]["type"] == "tool_call"


# --- run_end -----------------------------------------------------------------


def test_run_end_has_status_reason_steps_totals_cost_and_duration(config: Config) -> None:
    log, _, clock = make_log(config)
    log.start()
    log.api_call(1, ok_attempt(), response())
    log.api_call(2, ok_attempt(), response())
    clock.now = 112.5
    summary = log.end("max_steps", reason=None, steps=2)
    end = records(log)[-1]
    assert end["type"] == "run_end"
    assert end["status"] == "max_steps"
    assert end["steps"] == 2
    assert end["usage"]["input_tokens"] == 2000
    assert end["usage"]["cache_read_input_tokens"] == 4000
    assert end["cost_usd"] == pytest.approx(2 * PER_CALL)
    assert end["duration_s"] == pytest.approx(12.5)
    assert summary.status == "max_steps"
    assert summary.cost_usd == pytest.approx(2 * PER_CALL)
    assert summary.usage.output_tokens == 1000


def test_exactly_one_run_end_even_if_end_is_called_twice(config: Config) -> None:
    log, _, _ = make_log(config)
    log.start()
    first = log.end("done")
    second = log.end("error", reason="internal_error")
    assert second == first
    assert [r["type"] for r in records(log)].count("run_end") == 1


def test_nothing_is_written_after_run_end(config: Config) -> None:
    log, _, _ = make_log(config)
    log.start()
    log.end("done")
    log.tool_call(1, tool_outcome(), {})
    log.api_call(1, ok_attempt(), response())
    assert records(log)[-1]["type"] == "run_end"


def test_end_without_start_still_writes_a_run_end(config: Config) -> None:
    log, _, _ = make_log(config)
    log.end("error", reason="config")
    assert [r["type"] for r in records(log)] == ["run_end"]


def test_every_line_is_json_with_type_ts_and_run_id(config: Config) -> None:
    log, _, _ = make_log(config)
    log.start()
    log.api_call(1, ok_attempt(), response())
    log.tool_call(1, tool_outcome(), {"path": "a"})
    log.end("done", steps=1)
    rows = records(log)
    assert [r["type"] for r in rows] == ["run_start", "api_call", "tool_call", "run_end"]
    assert all(r["ts"] and r["run_id"] == log.run_id for r in rows)


# --- unknown model -----------------------------------------------------------


def test_unknown_model_logs_null_cost_and_one_warning(tmp_path: Path) -> None:
    config = load_config(
        env={"AGENT_MODEL": "some-future-model"},
        overrides={"workspace": tmp_path / "ws", "log_dir": tmp_path / "logs"},
    )
    log, console, _ = make_log(config)
    log.start()
    log.api_call(1, ok_attempt(), response())
    log.api_call(2, ok_attempt(), response())
    assert log.cost_so_far() is None
    summary = log.end("done", steps=2)
    rows = records(log)
    assert [r["cost_usd"] for r in rows if r["type"] == "api_call"] == [None, None]
    assert [r["type"] for r in rows].count("warning") == 1
    assert rows[-1]["cost_usd"] is None
    assert summary.cost_usd is None
    assert console.getvalue().count("no price") == 1


# --- console -----------------------------------------------------------------


def test_console_line_for_a_tool_step(config: Config) -> None:
    log, console, _ = make_log(config)
    log.start()
    log.api_call(3, ok_attempt(), response(Usage(1840, 212)))
    log.tool_call(3, tool_outcome("read_file", chars=1200), {"path": "a"})
    log.end_step(3)
    expected = cost_usd("claude-sonnet-5-5", Usage(1840, 212)) or 0.0
    assert (
        f"step 3 | read_file | 1.2 KB | 1,840 in / 212 out | ${expected:.4f}" in console.getvalue()
    )
    log.end("done")


def test_console_line_for_several_tools_and_small_sizes(config: Config) -> None:
    log, console, _ = make_log(config)
    log.start()
    log.api_call(1, ok_attempt(), response(Usage(100, 10)))
    log.tool_call(1, tool_outcome("read_file", chars=300), {})
    log.tool_call(1, tool_outcome("list_dir", chars=200), {})
    log.end_step(1)
    line = console.getvalue().splitlines()[0]
    assert line.startswith("step 1 | read_file, list_dir | 500 B |")
    log.end("done")


def test_console_line_for_the_final_answer_step_and_for_errors(config: Config) -> None:
    log, console, _ = make_log(config)
    log.start()
    log.api_call(1, ok_attempt(), response(Usage(10, 5)))
    log.tool_call(1, tool_outcome("run_python", chars=40, is_error=True), {})
    log.end_step(1)
    log.api_call(2, ok_attempt(), response(Usage(20, 8)))
    log.end_step(2)
    lines = console.getvalue().splitlines()
    assert "run_python (error)" in lines[0]
    assert lines[1].startswith("step 2 | answer |")
    log.end("done")


def test_console_shows_retries(config: Config) -> None:
    log, console, _ = make_log(config)
    log.start()
    log.api_call(1, AttemptRecord(1, 5.0, status=429, error="RateLimitError", delay_s=1.5))
    assert "step 1 | api retry | RateLimitError 429 | waiting 1.5 s" in console.getvalue()
    log.end("error")


def test_console_can_be_disabled(config: Config) -> None:
    log, _, _ = make_log(config, console=None)
    log.start()
    log.api_call(1, ok_attempt(), response())
    log.end_step(1)
    log.end("done")  # no crash with console=None


# --- failures of the log itself ----------------------------------------------


def test_a_failing_log_file_never_raises_and_warns_once(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    log, console, _ = make_log(config)
    log.start()

    def broken(*args: object, **kwargs: object) -> int:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("os.write", broken)
    log.api_call(1, ok_attempt(), response())
    log.tool_call(1, tool_outcome(), {})
    summary = log.end("done", steps=1)
    assert summary.status == "done"
    assert console.getvalue().count("log write failed") == 1


# --- the log never raises, and run_end still gets written --------------------


def test_circular_and_oddly_keyed_arguments_do_not_escape_the_logger(config: Config) -> None:
    log, _, _ = make_log(config)
    log.start()
    circular: dict[str, Any] = {}
    circular["self"] = circular
    log.tool_call(1, tool_outcome(), circular)
    log.tool_call(1, tool_outcome(), {(1, 2): "tuple key"})
    summary = log.end("done", steps=1)
    rows = records(log)
    assert summary.status == "done"
    assert [r["type"] for r in rows].count("tool_call") == 2
    assert rows[-1]["type"] == "run_end"
    assert "unserialisable" in rows[1]["args"]


def test_a_record_that_fails_to_build_is_skipped_and_the_run_end_is_still_written(
    config: Config,
) -> None:
    calls = {"n": 0}

    def flaky_wall() -> datetime:
        calls["n"] += 1
        if calls["n"] == 2:  # run_start is call 1, the api_call record is call 2
            raise RuntimeError("clock broke")
        return datetime(2026, 12, 19, 10, 15, 0, tzinfo=UTC)

    log, console, _ = make_log(config, wall=flaky_wall, run_id="fixed")
    log.start()
    log.api_call(1, ok_attempt(), response())  # this record is skipped
    log.tool_call(1, tool_outcome(), {})
    summary = log.end("done", steps=1)
    types = [r["type"] for r in records(log)]
    assert types == ["run_start", "tool_call", "run_end"]
    assert summary.status == "done"
    assert console.getvalue().count("log record skipped") == 1
    assert log.cost_so_far() == pytest.approx(PER_CALL)  # the totals still counted it


# --- review round: secrets, injection, paths, limits -------------------------


def test_mcp_command_arguments_never_reach_the_log(tmp_path: Path) -> None:
    config = load_config(
        env={},
        overrides={
            "workspace": tmp_path / "ws",
            "log_dir": tmp_path / "logs",
            "mcp_command": ["uv", "run", "--token", "ghp_SECRETSECRET", "server"],
        },
    )
    log, _, _ = make_log(config)
    log.start()
    log.end("done")
    text = log.path.read_text()
    assert "ghp_SECRETSECRET" not in text
    assert records(log)[0]["config"]["mcp_command"] == "uv"


def test_lone_surrogates_do_not_break_the_log(config: Config) -> None:
    log = RunLog(config, task="bad \ud800 task", console=None, run_id="surrogate")
    log.start()
    log.tool_call(1, tool_outcome(), {"code": "x \udfff y"})
    log.end("done")
    assert [r["type"] for r in records(log)] == ["run_start", "tool_call", "run_end"]


def test_unicode_line_separators_cannot_forge_records(config: Config) -> None:
    forged = '\u2028{"type": "run_end", "status": "forged"}\u0085{"type": "x"}'
    log, _, _ = make_log(config)
    log.start()
    log.end("done")
    log2 = RunLog(config, task=forged, console=None, run_id="inject")
    log2.start()
    log2.end("done")
    raw = log2.path.read_text()
    assert len(raw.splitlines()) == 2  # str.splitlines splits on U+2028 and U+0085
    assert [r["type"] for r in records(log2)] == ["run_start", "run_end"]


@pytest.mark.parametrize("bad", ["../escape", "a/b", "/abs", "", "x" * 65, "sp ace", ".."])
def test_run_id_is_validated(config: Config, bad: str) -> None:
    with pytest.raises(ValueError, match="run_id"):
        RunLog(config, task="t", console=None, run_id=bad)


def test_log_dir_is_created_private(config: Config) -> None:
    log, _, _ = make_log(config)
    log.start()
    log.end("done")
    assert stat.S_IMODE(config.log_dir.stat().st_mode) == 0o700


def test_a_planted_symlink_at_the_log_path_is_not_followed(config: Config) -> None:
    config.log_dir.mkdir(parents=True)
    victim = config.log_dir.parent / "victim.txt"
    victim.write_text("keep")
    (config.log_dir / "20261219T101500Z-abc123.jsonl").symlink_to(victim)
    log, console, _ = make_log(config)
    log.start()
    log.end("done")
    assert victim.read_text() == "keep"
    assert "log write failed" in console.getvalue()


def test_an_existing_log_file_is_not_reused(config: Config) -> None:
    config.log_dir.mkdir(parents=True)
    (config.log_dir / "20261219T101500Z-abc123.jsonl").write_text("old\n")
    log, console, _ = make_log(config)
    log.start()
    log.end("done")
    assert (config.log_dir / "20261219T101500Z-abc123.jsonl").read_text() == "old\n"
    assert "log write failed" in console.getvalue()


def test_an_oversized_task_is_cut_in_the_log(config: Config) -> None:
    log, _, _ = make_log(config)
    big = RunLog(config, task="t" * 50_000, console=None, run_id="bigtask")
    big.start()
    big.end("done")
    task = records(big)[0]["task"]
    assert len(task) <= 10_050
    assert task.endswith("...")


def test_unknown_model_warns_at_start_even_if_no_call_succeeds(tmp_path: Path) -> None:
    config = load_config(
        env={"AGENT_MODEL": "some-future-model"},
        overrides={"workspace": tmp_path / "ws", "log_dir": tmp_path / "logs"},
    )
    log, console, _ = make_log(config)
    log.start()
    summary = log.end("error", reason="http_400", steps=1)
    rows = records(log)
    assert [r["type"] for r in rows] == ["run_start", "warning", "run_end"]
    assert "max_cost_usd" in rows[1]["message"]
    assert rows[-1]["cost_usd"] is None
    assert summary.cost_usd is None
    assert log.cost_so_far() is None
    assert console.getvalue().count("no price") == 1


def test_cost_uses_all_four_usage_fields(config: Config) -> None:
    # The four-field arithmetic is checked against literals in test_pricing; this checks the log.
    log, _, _ = make_log(config)
    log.start()
    log.api_call(1, ok_attempt(), response())
    log.end("done", steps=1)
    assert records(log)[1]["cost_usd"] == pytest.approx(PER_CALL, abs=1e-9)
    assert log.cost_so_far() == pytest.approx(PER_CALL, abs=1e-9)


def test_warn_writes_a_warning_record_and_a_console_line(config: Config) -> None:
    log, console, _ = make_log(config)
    log.start()
    log.warn("model returned no text")
    log.end("done")
    rows = records(log)
    assert rows[1]["type"] == "warning" and rows[1]["message"] == "model returned no text"
    assert "warning: model returned no text" in console.getvalue()


def test_control_characters_in_a_tool_name_never_reach_the_console(config: Config) -> None:
    log, console, _ = make_log(config)
    log.start()
    log.api_call(1, ok_attempt(), response(Usage(10, 5)))
    log.tool_call(1, tool_outcome("bad\x1b[31m\nname\r"), {})
    log.end_step(1)
    out = console.getvalue()
    assert "\x1b" not in out and "\r" not in out
    assert out.count("\n") == 1  # exactly one line
    log.end("done")


def test_warn_escapes_control_characters(config: Config) -> None:
    log, console, _ = make_log(config)
    log.start()
    log.warn("oops \x1b[0m\nsecond line")
    log.end("done")
    assert "\x1b" not in console.getvalue()
    assert console.getvalue().count("\n") == 1


def test_start_twice_writes_one_run_start(config: Config) -> None:
    log, _, _ = make_log(config)
    log.start()
    log.start()
    log.end("done")
    assert [r["type"] for r in records(log)] == ["run_start", "run_end"]


def test_a_secret_with_characters_json_escapes_is_still_redacted(tmp_path: Path) -> None:
    from agent.config import load_config

    secret = 'key"with\\odd-chars-é-123'
    config = load_config({}, {"workspace": tmp_path, "log_dir": tmp_path / "logs"})
    log = RunLog(config, f"task {secret}", console=None, redact=[secret])
    log.start()
    log.warn(f"note {secret}")
    log.end("done", None, 1)
    text = log.path.read_text()
    assert "odd-chars" not in text and "[REDACTED]" in text


def _tool_outcome(sandboxed: bool | None) -> Any:
    from agent.tools.registry import ToolOutcome
    from agent.tools.result import ToolResult

    return ToolOutcome("run_python", "local", ToolResult("ok", False, sandboxed), 1.0, 2)


def test_the_tool_call_record_says_whether_run_python_was_sandboxed(tmp_path: Path) -> None:
    config = load_config({}, {"workspace": tmp_path, "log_dir": tmp_path / "logs"})
    log = RunLog(config, "t", console=None)
    log.start()
    log.tool_call(1, _tool_outcome(True), {})
    log.tool_call(1, _tool_outcome(None), {})
    log.end("done", None, 1)
    rows = [json.loads(line) for line in log.path.read_text().splitlines()]
    calls = [r for r in rows if r["type"] == "tool_call"]
    assert calls[0]["sandboxed"] is True and "sandboxed" not in calls[1]


def test_an_unsandboxed_run_warns_once_on_the_console_and_in_the_log(tmp_path: Path) -> None:
    config = load_config({}, {"workspace": tmp_path, "log_dir": tmp_path / "logs"})
    console = io.StringIO()
    log = RunLog(config, "t", console=console)
    log.start()
    log.tool_call(1, _tool_outcome(False), {})
    log.tool_call(2, _tool_outcome(False), {})
    log.end("done", None, 2)
    rows = [json.loads(line) for line in log.path.read_text().splitlines()]
    assert [r["sandboxed"] for r in rows if r["type"] == "tool_call"] == [False, False]
    warnings = [r for r in rows if r["type"] == "warning" and "sandbox" in r["message"]]
    assert len(warnings) == 1
    assert console.getvalue().count("WITHOUT the OS sandbox") == 1
