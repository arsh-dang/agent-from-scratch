"""Command line: wiring, exit codes, MCP lifecycle (SPEC section 4, AC1, AC6, AC15-AC17, AC20)."""

import io
import json
import shlex
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent.cli import MAX_TASK_CHARS, main
from agent.config import Config
from agent.llm import ApiError, ApiResponse, AttemptRecord
from agent.pricing import Usage

SERVER = str(Path(__file__).parent / "fake_mcp_server.py")
USAGE = Usage(input_tokens=100, output_tokens=20)


def text(value: str) -> Any:
    return SimpleNamespace(type="text", text=value)


def tool_use(tool_id: str, name: str, **arguments: Any) -> Any:
    return SimpleNamespace(type="tool_use", id=tool_id, name=name, input=arguments)


def reply(content: list[Any], stop: str = "end_turn") -> ApiResponse:
    return ApiResponse(content=content, stop_reason=stop, usage=USAGE)


class FakeLLM:
    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.calls: list[dict[str, Any]] = []

    async def create_message(
        self,
        config: Config,
        system: str,
        tools: Any,
        messages: Any,
        on_attempt: Callable[[AttemptRecord], None] | None = None,
    ) -> ApiResponse:
        self.calls.append({"config": config, "tools": tools, "messages": list(messages)})
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            if on_attempt:
                on_attempt(AttemptRecord(1, 1.0, error=type(item).__name__))
            raise item
        if on_attempt:
            on_attempt(AttemptRecord(1, 1.0))
        return item  # type: ignore[no-any-return]


class Result:
    def __init__(self, code: int, out: str, err: str, tmp: Path) -> None:
        self.code, self.out, self.err, self.tmp = code, out, err, tmp

    def log_rows(self) -> list[dict[str, Any]]:
        (path,) = list((self.tmp / "logs").glob("*.jsonl"))
        return [json.loads(line) for line in path.read_text().splitlines()]

    def kinds(self) -> list[str]:
        return [r["type"] for r in self.log_rows()]

    @property
    def end(self) -> dict[str, Any]:
        return self.log_rows()[-1]


def run_cli(
    tmp: Path,
    argv: list[str],
    script: list[Any] | None = None,
    env: dict[str, str] | None = None,
    llm: FakeLLM | None = None,
    use_fake: bool = True,
) -> tuple[Result, FakeLLM | None]:
    out, err = io.StringIO(), io.StringIO()
    environment = {"AGENT_LOG_DIR": str(tmp / "logs")}
    environment.update(env or {})
    fake = llm if llm is not None else (FakeLLM(script or []) if use_fake else None)
    code = main(argv, env=environment, llm=fake, stdout=out, stderr=err)
    return Result(code, out.getvalue(), err.getvalue(), tmp), fake


def ws(tmp: Path) -> list[str]:
    return ["--workspace", str(tmp / "ws")]


# --- happy path (AC1) --------------------------------------------------------


def test_a_local_task_ends_done_with_exit_code_0_and_prints_the_answer(tmp_path: Path) -> None:
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws" / "a.txt").write_text("hello")
    script = [
        reply([tool_use("tu_1", "read_file", path="a.txt")], "tool_use"),
        reply([text("The file says hello.")]),
    ]
    result, llm = run_cli(tmp_path, ["read a.txt", *ws(tmp_path)], script)
    assert result.code == 0
    assert result.out == "The file says hello.\n"
    assert result.kinds() == ["run_start", "api_call", "tool_call", "api_call", "run_end"]
    assert result.end["status"] == "done"
    assert llm is not None and len(llm.calls) == 2


def test_the_summary_line_goes_to_stderr(tmp_path: Path) -> None:
    result, _ = run_cli(tmp_path, ["hi", *ws(tmp_path)], [reply([text("ok")])])
    last = result.err.strip().splitlines()[-1]
    assert last.startswith("run ") and "done" in last and "1 step" in last and "$" in last
    assert str(tmp_path / "logs") in last


def test_the_workspace_is_created_if_missing(tmp_path: Path) -> None:
    assert not (tmp_path / "ws" / "deep").exists()
    result, _ = run_cli(
        tmp_path, ["hi", "--workspace", str(tmp_path / "ws" / "deep")], [reply([text("ok")])]
    )
    assert result.code == 0 and (tmp_path / "ws" / "deep").is_dir()


def test_the_workspace_can_come_from_the_environment(tmp_path: Path) -> None:
    result, llm = run_cli(
        tmp_path, ["hi"], [reply([text("ok")])], env={"AGENT_WORKSPACE": str(tmp_path / "envws")}
    )
    assert result.code == 0 and llm is not None
    assert llm.calls[0]["config"].workspace == tmp_path / "envws"


def test_flags_override_the_environment_and_the_environment_overrides_defaults(
    tmp_path: Path,
) -> None:
    env = {"AGENT_MAX_STEPS": "5", "AGENT_MODEL": "claude-haiku-5-5"}
    _, llm = run_cli(
        tmp_path, ["hi", *ws(tmp_path), "--max-steps", "2"], [reply([text("ok")])], env=env
    )
    assert llm is not None
    assert llm.calls[0]["config"].max_steps == 2  # flag beats env
    assert llm.calls[0]["config"].model == "claude-haiku-5-5"  # env beats default
    _, llm2 = run_cli(
        tmp_path / "b",
        ["hi", *ws(tmp_path / "b"), "--model", "claude-sonnet-5-5"],
        [reply([text("ok")])],
        env=env,
    )
    assert llm2 is not None and llm2.calls[0]["config"].model == "claude-sonnet-5-5"


def test_control_characters_in_the_answer_are_escaped(tmp_path: Path) -> None:
    result, _ = run_cli(
        tmp_path, ["hi", *ws(tmp_path)], [reply([text("ok \x1b[31mred\x1b[0m\nline two")])]
    )
    assert "\x1b" not in result.out
    assert "line two" in result.out and "\\x1b[31mred" in result.out


# --- exit codes for other statuses -------------------------------------------


def test_max_steps_exits_1_and_still_prints_the_last_text(tmp_path: Path) -> None:
    script = [reply([text("still going"), tool_use("tu_1", "list_dir")], "tool_use")]
    result, _ = run_cli(tmp_path, ["hi", *ws(tmp_path), "--max-steps", "1"], script)
    assert result.code == 1
    assert "still going" in result.out
    assert "max_steps" in result.err


def test_an_api_error_exits_1_with_its_reason(tmp_path: Path) -> None:
    result, _ = run_cli(tmp_path, ["hi", *ws(tmp_path)], [ApiError("http_400", status=400)])
    assert result.code == 1
    assert result.end["status"] == "error" and result.end["reason"] == "http_400"
    assert "http_400" in result.err


def test_an_internal_error_exits_1_and_never_prints_its_text(tmp_path: Path) -> None:
    result, _ = run_cli(tmp_path, ["hi", *ws(tmp_path)], [RuntimeError("sk-ant-secret-text")])
    assert result.code == 1
    assert result.end["reason"] == "internal_error"
    assert "sk-ant-secret-text" not in result.out + result.err
    assert "sk-ant-secret-text" not in (tmp_path / "logs").glob("*.jsonl").__next__().read_text()


def test_ctrl_c_exits_130_with_one_run_end(tmp_path: Path) -> None:
    result, _ = run_cli(tmp_path, ["hi", *ws(tmp_path)], [KeyboardInterrupt()])
    assert result.code == 130
    assert result.end["status"] == "interrupted"
    assert result.kinds().count("run_end") == 1


# --- usage and config errors (exit 2) ----------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--workspace", "x"],
        ["  ", "--workspace", "x"],
        ["hi", "--max-steps", "abc", "--workspace", "x"],
        ["hi", "--unknown-flag", "--workspace", "x"],
    ],
)
def test_bad_usage_exits_2_and_writes_no_log(tmp_path: Path, argv: list[str]) -> None:
    result, _ = run_cli(tmp_path, argv, [])
    assert result.code == 2
    assert not (tmp_path / "logs").exists()


def test_no_workspace_anywhere_exits_2(tmp_path: Path) -> None:
    result, _ = run_cli(tmp_path, ["hi"], [])
    assert result.code == 2 and "workspace" in result.err


def test_invalid_config_exits_2_without_echoing_the_value(tmp_path: Path) -> None:
    result, _ = run_cli(
        tmp_path, ["hi", *ws(tmp_path)], [], env={"AGENT_MAX_STEPS": "banana-value"}
    )
    assert result.code == 2
    assert "AGENT_MAX_STEPS" in result.err and "banana-value" not in result.err


@pytest.mark.parametrize(
    ("argv_extra", "env", "named", "rejected"),
    [
        (["--max-steps", "0"], {}, "max_steps", None),
        ([], {"AGENT_EFFORT": "bogus-value"}, "AGENT_EFFORT", "bogus-value"),
        ([], {"AGENT_MAX_COST_USD": "-12345.678"}, "AGENT_MAX_COST_USD", "12345.678"),
        ([], {"AGENT_MAX_STEPS": "banana-steps"}, "AGENT_MAX_STEPS", "banana-steps"),
        ([], {"AGENT_THINKING": "between_tools", "AGENT_EFFORT": "max"}, "between_tools", None),
        ([], {"AGENT_MCP_ENV": "ANTHROPIC_API_KEY"}, "ANTHROPIC_API_KEY", None),
        ([], {"AGENT_MCP_COMMAND": "unbalanced 'quote-text"}, "AGENT_MCP_COMMAND", "quote-text"),
    ],
)
def test_a_config_error_names_the_problem_on_stderr_and_exits_2_before_any_log(
    tmp_path: Path, argv_extra: list[str], env: dict[str, str], named: str, rejected: str | None
) -> None:
    result, llm = run_cli(tmp_path, ["hi", *ws(tmp_path), *argv_extra], [], env=env)
    assert result.code == 2
    assert result.err.startswith("agent: error: ")
    assert named in result.err
    if rejected is not None:
        assert rejected not in result.err  # the rejected value is never echoed
    assert result.out == ""
    assert llm is not None and llm.calls == []
    assert not (tmp_path / "logs").exists()  # a config error happens before a run exists


def test_a_bad_flag_value_is_never_echoed_by_the_argument_parser(tmp_path: Path) -> None:
    result, _ = run_cli(tmp_path, ["hi", *ws(tmp_path), "--max-steps", "notanumber-xyz"], [])
    assert result.code == 2
    assert "max_steps" in result.err
    assert "notanumber-xyz" not in result.err


def test_an_unrecognised_flag_is_not_echoed_in_case_it_holds_a_secret(tmp_path: Path) -> None:
    result, _ = run_cli(tmp_path, ["hi", *ws(tmp_path), "--api-key=sk-ant-typed-by-mistake"], [])
    assert result.code == 2
    assert "invalid command line" in result.err
    assert "sk-ant-typed-by-mistake" not in result.err
    assert not (tmp_path / "logs").exists()


@pytest.mark.parametrize(
    "extra",
    [
        ["--no-mcp=sk-ant-typed-secret"],
        ["--help=sk-ant-typed-secret"],
        ["--max-steps", "--sk-ant-typed-secret"],
        ["--max-steps=sk-ant-typed-secret"],
        ["--workspace"],
        ["sk-ant-typed-secret-second-task"],
        ["--sk-ant-typed-secret"],
        ["--mo=sk-ant-typed-secret"],
        ["-x", "sk-ant-typed-secret"],
    ],
)
def test_no_command_line_error_ever_echoes_what_was_typed(tmp_path: Path, extra: list[str]) -> None:
    result, _ = run_cli(tmp_path, ["hi", "--workspace", str(tmp_path / "ws"), *extra], [])
    assert result.code == 2
    assert "sk-ant-typed-secret" not in result.out + result.err
    assert result.err.startswith("agent: error: ")
    assert not (tmp_path / "logs").exists()


def test_a_missing_task_names_what_is_required(tmp_path: Path) -> None:
    result, _ = run_cli(tmp_path, ["--workspace", str(tmp_path / "ws")], [])
    assert result.code == 2 and "required" in result.err and "task" in result.err


def test_a_flag_missing_its_value_names_the_flag(tmp_path: Path) -> None:
    result, _ = run_cli(tmp_path, ["hi", "--workspace"], [])
    assert (
        result.code == 2 and "--workspace" in result.err and "expected one argument" in result.err
    )


def test_zero_max_steps_exits_2(tmp_path: Path) -> None:
    result, _ = run_cli(tmp_path, ["hi", *ws(tmp_path), "--max-steps", "0"], [])
    assert result.code == 2


def test_an_oversized_task_exits_2(tmp_path: Path) -> None:
    result, _ = run_cli(tmp_path, ["x" * (MAX_TASK_CHARS + 1), *ws(tmp_path)], [])
    assert result.code == 2 and "task" in result.err


def test_a_missing_api_key_exits_2_before_any_request(tmp_path: Path) -> None:
    result, _ = run_cli(tmp_path, ["hi", *ws(tmp_path)], use_fake=False, env={})
    assert result.code == 2
    assert "ANTHROPIC_API_KEY" in result.err
    assert not (tmp_path / "logs").exists()


def test_an_uncreatable_workspace_exits_2(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    result, _ = run_cli(tmp_path, ["hi", "--workspace", str(blocker / "sub")], [])
    assert result.code == 2 and "workspace" in result.err


def test_a_log_dir_inside_the_workspace_exits_2(tmp_path: Path) -> None:
    env = {"AGENT_LOG_DIR": str(tmp_path / "ws" / "logs")}
    result, llm = run_cli(tmp_path, ["hi", *ws(tmp_path)], [], env=env)
    assert result.code == 2 and "log_dir" in result.err
    assert llm is not None and llm.calls == []
    assert not (tmp_path / "ws" / "logs").exists()


def test_the_workspace_itself_as_log_dir_exits_2(tmp_path: Path) -> None:
    env = {"AGENT_LOG_DIR": str(tmp_path / "ws")}
    result, _ = run_cli(tmp_path, ["hi", *ws(tmp_path)], [], env=env)
    assert result.code == 2 and "log_dir" in result.err


def test_a_log_dir_next_to_the_workspace_is_fine(tmp_path: Path) -> None:
    result, _ = run_cli(tmp_path, ["hi", *ws(tmp_path)], [reply([text("ok")])])
    assert result.code == 0


def test_a_created_workspace_is_private(tmp_path: Path) -> None:
    import stat

    run_cli(tmp_path, ["hi", "--workspace", str(tmp_path / "fresh")], [reply([text("ok")])])
    assert stat.S_IMODE((tmp_path / "fresh").stat().st_mode) == 0o700


# --- MCP (AC15 to AC17) ------------------------------------------------------


def mcp_env(allowlist: str = "echo", command: str | None = None) -> dict[str, str]:
    return {
        "AGENT_MCP_COMMAND": command or f"{shlex.quote(sys.executable)} {shlex.quote(SERVER)}",
        "AGENT_MCP_ALLOWLIST": allowlist,
        "AGENT_TOOL_TIMEOUT_S": "20",
    }


def test_mcp_tools_reach_the_api_request_and_calls_work_end_to_end(tmp_path: Path) -> None:
    script = [
        reply([tool_use("tu_1", "echo", text="hi")], "tool_use"),
        reply([text("done")]),
    ]
    result, llm = run_cli(tmp_path, ["use echo", *ws(tmp_path)], script, env=mcp_env())
    assert result.code == 0 and llm is not None
    names = [t["name"] for t in llm.calls[0]["tools"]]
    assert names == ["read_file", "list_dir", "run_python", "echo"]
    tool_result = llm.calls[1]["messages"][2]["content"][0]
    assert tool_result["content"] == "echo:hi" and tool_result["is_error"] is False
    assert [r["source"] for r in result.log_rows() if r["type"] == "tool_call"] == ["mcp"]


def test_no_mcp_flag_skips_a_broken_mcp_config(tmp_path: Path) -> None:
    env = mcp_env(command="/definitely/not/a/program")
    result, llm = run_cli(
        tmp_path, ["hi", *ws(tmp_path), "--no-mcp"], [reply([text("ok")])], env=env
    )
    assert result.code == 0 and llm is not None
    assert [t["name"] for t in llm.calls[0]["tools"]] == ["read_file", "list_dir", "run_python"]


def test_a_server_that_cannot_start_ends_the_run_with_mcp_start_failed(tmp_path: Path) -> None:
    env = mcp_env(command="/definitely/not/a/program")
    result, llm = run_cli(tmp_path, ["hi", *ws(tmp_path)], [reply([text("never")])], env=env)
    assert result.code == 1
    assert llm is not None and llm.calls == []  # no API call was made
    assert result.kinds() == ["run_start", "run_end"]
    assert result.end["status"] == "error" and result.end["reason"] == "mcp_start_failed"
    assert result.end["steps"] == 0
    assert "mcp_start_failed" in result.err and "--no-mcp" in result.err


def test_a_name_collision_ends_the_run_with_mcp_name_collision(tmp_path: Path) -> None:
    result, llm = run_cli(tmp_path, ["hi", *ws(tmp_path)], [], env=mcp_env("read_file"))
    assert result.code == 1 and llm is not None and llm.calls == []
    assert result.end["reason"] == "mcp_name_collision"


def test_mcp_warnings_are_logged_after_run_start(tmp_path: Path) -> None:
    result, _ = run_cli(
        tmp_path, ["hi", *ws(tmp_path)], [reply([text("ok")])], env=mcp_env("echo,ghost")
    )
    assert result.kinds()[:2] == ["run_start", "warning"]
    assert "ghost" in result.log_rows()[1]["message"]


def test_a_server_crash_mid_run_disables_mcp_and_the_run_finishes(tmp_path: Path) -> None:
    script = [
        reply([tool_use("tu_1", "crash")], "tool_use"),
        reply([tool_use("tu_2", "echo", text="x")], "tool_use"),
        reply([text("carried on")]),
    ]
    result, llm = run_cli(tmp_path, ["hi", *ws(tmp_path)], script, env=mcp_env("echo,crash"))
    assert result.code == 0 and llm is not None
    results = llm.calls[2]["messages"][4]["content"]
    assert results[0]["is_error"] is True and "unavailable" in results[0]["content"]


def test_an_exception_during_mcp_setup_is_internal_error_with_one_run_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(self: Any) -> Any:
        raise RuntimeError("sk-ant-secret-from-setup")

    monkeypatch.setattr("agent.runner.McpClient.tool_specs", explode)
    result, llm = run_cli(tmp_path, ["hi", *ws(tmp_path)], [reply([text("never")])], env=mcp_env())
    assert result.code == 1 and llm is not None and llm.calls == []
    assert result.kinds().count("run_end") == 1
    assert result.end["status"] == "error" and result.end["reason"] == "internal_error"
    everything = (
        result.out + result.err + "".join(p.read_text() for p in (tmp_path / "logs").glob("*"))
    )
    assert "sk-ant-secret-from-setup" not in everything
    assert "RuntimeError" in everything


# --- the real entry point ----------------------------------------------------


def test_python_dash_m_agent_help_works(tmp_path: Path) -> None:
    done = subprocess.run(
        [sys.executable, "-I", "-m", "agent", "--help"],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=tmp_path,
        check=False,
    )
    assert done.returncode == 0 and "--workspace" in done.stdout


def test_python_dash_m_agent_without_a_key_exits_2(tmp_path: Path) -> None:
    done = subprocess.run(
        [sys.executable, "-I", "-m", "agent", "hello", "--workspace", str(tmp_path / "ws")],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=tmp_path,
        check=False,
        # An empty config folder and a fake HOME: a real `ant auth login` on this machine must
        # never be found, or this test would make a paid API call.
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path),
            "ANTHROPIC_CONFIG_DIR": str(tmp_path / "no-sign-in"),
        },
    )
    assert done.returncode == 2 and "ANTHROPIC_API_KEY" in done.stderr


def test_a_real_ctrl_c_during_mcp_startup_exits_130_and_leaves_no_server_behind(
    tmp_path: Path,
) -> None:
    import os
    import signal
    import time

    pid_file = tmp_path / "server.pid"
    hang = f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(120)"
    env = {
        "PATH": "/usr/bin:/bin",
        "ANTHROPIC_API_KEY": "sk-test-not-real",  # never used: the run stops before any request
        "AGENT_LOG_DIR": str(tmp_path / "logs"),
        "AGENT_MCP_COMMAND": f"{shlex.quote(sys.executable)} -c {shlex.quote(hang)}",
        "AGENT_MCP_ALLOWLIST": "echo",
        "AGENT_TOOL_TIMEOUT_S": "60",
    }
    proc = subprocess.Popen(
        [sys.executable, "-I", "-m", "agent", "hello", "--workspace", str(tmp_path / "ws")],
        env=env,
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 30
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert pid_file.exists(), "the fake server never started"
        time.sleep(0.5)
        proc.send_signal(signal.SIGINT)
        _, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 130
    (log_file,) = list((tmp_path / "logs").glob("*.jsonl"))
    rows = [json.loads(line) for line in log_file.read_text().splitlines()]
    assert [r["type"] for r in rows].count("run_end") == 1
    assert rows[-1]["status"] == "interrupted"
    server_pid = int(pid_file.read_text())
    for _ in range(50):  # the server is killed with its process group; allow a moment
        try:
            os.kill(server_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(server_pid, signal.SIGKILL)
        raise AssertionError("the MCP server process was left running")
    assert "Traceback" not in err


# --- secrets never travel (AC24) ----------------------------------------------

KEY = "sk-ant-api03-test-key-0123456789"


def test_a_key_found_in_a_file_is_hidden_from_the_model_the_log_and_the_answer(
    tmp_path: Path,
) -> None:
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws" / "notes.txt").write_text(f"the key is {KEY}")
    script = [
        reply([tool_use("tu_1", "read_file", path="notes.txt")], "tool_use"),
        reply([text("done")]),
    ]
    result, llm = run_cli(
        tmp_path, ["read it", *ws(tmp_path)], script, env={"ANTHROPIC_API_KEY": KEY}
    )
    assert result.code == 0
    assert llm is not None
    sent = json.dumps(llm.calls[1]["messages"], default=lambda o: getattr(o, "__dict__", str(o)))
    assert KEY not in sent and "[REDACTED]" in sent
    for path in (tmp_path / "logs").glob("*"):
        assert KEY not in path.read_text()


def test_a_key_in_tool_arguments_is_refused_and_not_logged(tmp_path: Path) -> None:
    (tmp_path / "ws").mkdir()
    script = [
        reply([tool_use("tu_1", "read_file", path=KEY)], "tool_use"),
        reply([text("done")]),
    ]
    result, _ = run_cli(tmp_path, ["go", *ws(tmp_path)], script, env={"ANTHROPIC_API_KEY": KEY})
    row = next(r for r in result.log_rows() if r["type"] == "tool_call")
    assert row["is_error"] is True
    for path in (tmp_path / "logs").glob("*"):
        assert KEY not in path.read_text()


def test_the_task_text_is_redacted_in_the_log_too(tmp_path: Path) -> None:
    (tmp_path / "ws").mkdir()
    result, _ = run_cli(
        tmp_path, [f"my key is {KEY}", *ws(tmp_path)], [reply([text("ok")])],
        env={"ANTHROPIC_API_KEY": KEY},
    )  # fmt: skip
    assert result.code == 0
    for path in (tmp_path / "logs").glob("*"):
        assert KEY not in path.read_text()


def test_mcp_env_values_count_as_secrets_too(tmp_path: Path) -> None:
    from agent.config import load_config
    from agent.runner import secrets_from_env

    config = load_config({"AGENT_MCP_ENV": "GITHUB_TOKEN"}, {"workspace": tmp_path})
    env = {"ANTHROPIC_API_KEY": KEY, "GITHUB_TOKEN": "ghp_0123456789abcdef", "OTHER": "zzzzzzzzzz"}
    assert set(secrets_from_env(config, env)) == {KEY, "ghp_0123456789abcdef"}
    assert secrets_from_env(config, {}) == []


def test_the_cli_run_with_the_opt_out_warns_on_stderr_and_logs_sandboxed_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent.tools.python_runner.SANDBOX_EXEC", Path("/nonexistent/sandbox-exec"))
    (tmp_path / "ws").mkdir()
    script = [
        reply([tool_use("tu_1", "run_python", code="print(41 + 1)")], "tool_use"),
        reply([text("42")]),
    ]
    result, _ = run_cli(
        tmp_path, ["go", *ws(tmp_path)], script, env={"AGENT_ALLOW_UNSANDBOXED_PYTHON": "true"}
    )
    assert result.code == 0
    assert "WITHOUT the OS sandbox" in result.err
    call = next(r for r in result.log_rows() if r["type"] == "tool_call")
    assert call["sandboxed"] is False


def test_without_the_sandbox_and_without_the_opt_out_run_python_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent.tools.python_runner.SANDBOX_EXEC", Path("/nonexistent/sandbox-exec"))
    (tmp_path / "ws").mkdir()
    script = [
        reply([tool_use("tu_1", "run_python", code="print(1)")], "tool_use"),
        reply([text("could not")]),
    ]
    result, _ = run_cli(tmp_path, ["go", *ws(tmp_path)], script)
    call = next(r for r in result.log_rows() if r["type"] == "tool_call")
    assert call["is_error"] is True and "sandboxed" not in call
    assert "WITHOUT the OS sandbox" not in result.err


def test_without_any_credentials_the_cli_exits_2_naming_both_ways_and_writes_no_log(
    tmp_path: Path,
) -> None:
    (tmp_path / "ws").mkdir()
    result, _ = run_cli(tmp_path, ["go", *ws(tmp_path)], use_fake=False, env={})
    assert result.code == 2
    assert "ANTHROPIC_API_KEY" in result.err and "ant auth login" in result.err
    assert not (tmp_path / "logs").exists()
