"""run_python: restricted subprocess (SPEC section 6, ADR 0003, AC11 to AC13)."""

import ast
import asyncio
import contextlib
import os
import re
import time
from pathlib import Path

import pytest

from agent.tools.python_runner import run_python


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def find_pid(text: str, label: str) -> int:
    match = re.search(rf"{label}=(\d+)", text)
    assert match, f"no {label} in output: {text!r}"
    return int(match.group(1))


async def wait_gone(pid: int, seconds: float = 3.0) -> bool:
    import asyncio

    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        await asyncio.sleep(0.05)
    return not pid_alive(pid)


# --- normal runs -------------------------------------------------------------


async def test_prints_stdout_and_exit_code_zero(workspace: Path) -> None:
    result = await run_python(workspace, "print('hello')")
    assert result.is_error is False
    assert "exit code: 0" in result.text
    assert "hello" in result.text


async def test_nonzero_exit_is_an_error_result(workspace: Path) -> None:
    result = await run_python(workspace, "import sys; sys.exit(3)")
    assert result.is_error is True
    assert "exit code: 3" in result.text


async def test_exception_traceback_from_the_code_is_visible(workspace: Path) -> None:
    result = await run_python(workspace, "1/0")
    assert result.is_error is True
    assert "ZeroDivisionError" in result.text


async def test_stderr_is_reported_separately(workspace: Path) -> None:
    result = await run_python(workspace, "import sys; print('out'); print('err', file=sys.stderr)")
    assert "out" in result.text and "err" in result.text
    assert result.text.index("stdout") < result.text.index("stderr")


async def test_cwd_is_the_workspace(workspace: Path) -> None:
    await run_python(workspace, "open('made.txt', 'w').write('x')")
    assert (workspace / "made.txt").read_text() == "x"


async def test_code_with_unicode_and_quotes(workspace: Path) -> None:
    result = await run_python(workspace, "print('caf\u00e9 \"quoted\" \\'single\\'')")
    assert "caf\u00e9" in result.text


async def test_empty_code_is_an_error(workspace: Path) -> None:
    assert (await run_python(workspace, "")).is_error is True
    assert (await run_python(workspace, "   \n")).is_error is True


async def test_missing_workspace_is_an_error_not_an_exception(tmp_path: Path) -> None:
    result = await run_python(tmp_path / "does-not-exist", "print(1)")
    assert result.is_error is True


async def test_stdin_is_closed(workspace: Path) -> None:
    result = await run_python(workspace, "input()")
    assert result.is_error is True
    assert "EOFError" in result.text


# --- isolation ---------------------------------------------------------------


async def test_environment_is_minimal_and_has_no_secrets(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-reach-child")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_should_not_reach_child")
    result = await run_python(workspace, "import os; print(sorted(os.environ))")
    assert "ANTHROPIC_API_KEY" not in result.text
    assert "GITHUB_TOKEN" not in result.text
    names = set(ast.literal_eval(result.text.split("--- stdout ---")[1].split("---")[0].strip()))
    # __PYVENV_LAUNCHER__ and __CF_USER_TEXT_ENCODING are added by macOS/Python, not by us
    allowed = {
        "PATH", "LANG", "HOME", "TMPDIR", "LC_CTYPE",
        "__PYVENV_LAUNCHER__", "__CF_USER_TEXT_ENCODING",
    }  # fmt: skip
    assert names <= allowed
    assert {"PATH", "HOME"} <= names


async def test_home_is_not_the_real_home(workspace: Path) -> None:
    result = await run_python(workspace, "import os; print('H=' + os.environ['HOME'])")
    assert str(Path.home()) not in result.text.replace(str(workspace), "")


async def test_code_file_is_not_left_in_the_workspace_or_temp(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(scratch))
    await run_python(workspace, "print(1)")
    await run_python(workspace, "1/0")
    assert list(workspace.iterdir()) == []
    assert list(scratch.iterdir()) == []


async def test_code_cannot_see_its_own_file_in_the_workspace(workspace: Path) -> None:
    result = await run_python(workspace, "import os; print(os.listdir('.'))")
    assert "[]" in result.text


# --- limits ------------------------------------------------------------------


async def test_infinite_loop_times_out_and_the_process_is_gone(workspace: Path) -> None:
    code = "import os, time\nprint(f'PID={os.getpid()}', flush=True)\nwhile True: pass"
    started = time.monotonic()
    result = await run_python(workspace, code, timeout_s=0.5)
    assert time.monotonic() - started < 5
    assert result.is_error is True
    assert "timed out after 0.5 s" in result.text
    assert await wait_gone(find_pid(result.text, "PID"))


async def test_grandchild_in_the_same_process_group_is_killed(workspace: Path) -> None:
    code = (
        "import subprocess, sys\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print(f'CHILD={p.pid}', flush=True)\n"
    )
    result = await run_python(workspace, code, timeout_s=5)
    assert await wait_gone(find_pid(result.text, "CHILD"))


async def test_grandchild_holding_the_pipes_does_not_hang_the_call(workspace: Path) -> None:
    code = (
        "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print('parent done')\n"
    )
    started = time.monotonic()
    result = await run_python(workspace, code, timeout_s=10)
    assert time.monotonic() - started < 8
    assert "parent done" in result.text


async def test_huge_output_is_cut_off_and_the_child_stopped(workspace: Path) -> None:
    code = "import sys\nwhile True:\n    sys.stdout.write('x' * 100000)\n    sys.stdout.flush()"
    started = time.monotonic()
    result = await run_python(workspace, code, timeout_s=10, max_chars=1000)
    assert time.monotonic() - started < 8
    assert result.is_error is True
    assert "output exceeded" in result.text
    assert len(result.text) < 5000


async def test_output_under_the_cap_is_not_cut(workspace: Path) -> None:
    result = await run_python(workspace, "print('y' * 500)", max_chars=1000)
    assert "y" * 500 in result.text
    assert "output exceeded" not in result.text


async def test_output_between_the_cap_and_four_times_it_is_truncated_not_killed(
    workspace: Path,
) -> None:
    result = await run_python(workspace, "print('z' * 2000)", max_chars=1000)
    assert result.is_error is False
    assert "[truncated:" in result.text
    assert "output exceeded" not in result.text


async def test_stderr_alone_overflowing_stops_the_child(workspace: Path) -> None:
    code = "import sys\nwhile True:\n    sys.stderr.write('e' * 100000)\n    sys.stderr.flush()"
    result = await run_python(workspace, code, timeout_s=10, max_chars=1000)
    assert result.is_error is True
    assert "output exceeded" in result.text


async def test_file_size_limit_stops_runaway_writes(workspace: Path) -> None:
    code = (
        "with open('big.bin', 'wb') as f:\n"
        "    for _ in range(100):\n"
        "        f.write(b'0' * 1_000_000)\n"
    )
    result = await run_python(workspace, code, timeout_s=10)
    assert result.is_error is True
    assert (workspace / "big.bin").stat().st_size <= 11_000_000


async def test_setsid_grandchild_cannot_hang_the_call(workspace: Path) -> None:
    """Known limit (ADR 0003): a setsid grandchild survives. It must not stall the agent."""
    code = (
        "import subprocess, sys\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],\n"
        "                     start_new_session=True)\n"
        "print(f'ESCAPED={p.pid}', flush=True)\n"
    )
    started = time.monotonic()
    result = await run_python(workspace, code, timeout_s=10)
    elapsed = time.monotonic() - started
    escaped = find_pid(result.text, "ESCAPED")
    try:
        assert elapsed < 6
        assert result.is_error is False
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(escaped, 9)


# --- never raises ------------------------------------------------------------


async def test_code_with_lone_surrogate_is_an_error_not_an_exception(workspace: Path) -> None:
    result = await run_python(workspace, "print('\ud800')")
    assert result.is_error is True


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
async def test_invalid_timeout_is_an_error_not_an_exception(
    workspace: Path, timeout: float
) -> None:
    result = await run_python(workspace, "print(1)", timeout_s=timeout)
    assert result.is_error is True
    assert "timeout" in result.text


async def test_unwritable_temp_dir_is_an_error_not_an_exception(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> str:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("tempfile.mkdtemp", broken)
    result = await run_python(workspace, "print(1)")
    assert result.is_error is True
    assert "Traceback" not in result.text


# --- cleanup on every path ---------------------------------------------------


@pytest.fixture
def scratch_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(scratch))
    return scratch


async def test_scratch_is_removed_after_timeout_and_after_output_overflow(
    workspace: Path, scratch_dir: Path
) -> None:
    await run_python(workspace, "while True: pass", timeout_s=0.3)
    await run_python(workspace, "while True: print('x' * 100000)", timeout_s=10, max_chars=500)
    assert list(scratch_dir.iterdir()) == []


async def test_spawn_failure_is_an_error_and_cleans_up(
    workspace: Path, scratch_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*args: object, **kwargs: object) -> None:
        raise OSError(2, "No such file or directory")

    monkeypatch.setattr("asyncio.create_subprocess_exec", broken)
    result = await run_python(workspace, "print(1)")
    assert result.is_error is True
    assert "could not start" in result.text
    assert list(scratch_dir.iterdir()) == []


async def test_cancellation_kills_the_child_and_removes_scratch(
    workspace: Path, scratch_dir: Path
) -> None:
    pid_file = workspace / "pid.txt"
    code = f"import os, time\nopen({str(pid_file)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)"
    task = asyncio.create_task(run_python(workspace, code, timeout_s=30))
    for _ in range(100):
        if pid_file.exists() and pid_file.read_text():
            break
        await asyncio.sleep(0.05)
    pid = int(pid_file.read_text())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await wait_gone(pid)
    assert list(scratch_dir.iterdir()) == []


async def test_open_file_limit_is_applied(workspace: Path) -> None:
    code = "files = [open('f%d' % i, 'w') for i in range(400)]\nprint('opened', len(files))"
    result = await run_python(workspace, code, timeout_s=10)
    assert result.is_error is True
    assert "Too many open files" in result.text


# --- security review follow-ups ----------------------------------------------


async def test_code_cannot_raise_its_resource_limits_back(workspace: Path) -> None:
    code = (
        "import resource\n"
        "soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)\n"
        "print('FSIZE', soft, hard)\n"
        "try:\n"
        "    resource.setrlimit(resource.RLIMIT_FSIZE, (resource.RLIM_INFINITY,) * 2)\n"
        "    print('RAISED')\n"
        "except (ValueError, OSError):\n"
        "    print('REFUSED')\n"
    )
    result = await run_python(workspace, code)
    assert "REFUSED" in result.text
    assert "RAISED" not in result.text
    soft, hard = (int(x) for x in re.search(r"FSIZE (\d+) (\d+)", result.text).groups())  # type: ignore[union-attr]
    assert soft == hard <= 10_000_000


async def test_scratch_with_a_locked_directory_is_still_removed(
    workspace: Path, scratch_dir: Path
) -> None:
    code = "import os\nos.mkdir(os.path.expanduser('~/locked'), 0o000)\nprint('made')"
    result = await run_python(workspace, code)
    assert "made" in result.text
    assert list(scratch_dir.iterdir()) == []
