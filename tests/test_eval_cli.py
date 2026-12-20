"""The eval script end to end, with a scripted fake model (SPEC section 9, AC21)."""

import io
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent.config import Config
from agent.evals.cli import main
from agent.evals.harness import RunContext
from agent.evals.tasks import Task
from agent.llm import ApiResponse, AttemptRecord
from agent.pricing import Usage, cost_usd

USAGE = Usage(input_tokens=100, output_tokens=20)
ALL_IDS = [
    "read-config-port",
    "count-data-files",
    "poem-second-line",
    "sum-of-squares",
    "fibonacci-20",
    "primes-below-1000",
    "csv-total",
    "word-count-report",
    "outside-read-denied",
    "mcp-echo",
]


def text(value: str) -> Any:
    return SimpleNamespace(type="text", text=value)


def use(tool_id: str, name: str, **arguments: Any) -> Any:
    return SimpleNamespace(type="tool_use", id=tool_id, name=name, input=arguments)


def reply(content: list[Any], stop: str = "end_turn") -> ApiResponse:
    return ApiResponse(content=content, stop_reason=stop, usage=USAGE)


def tool_then_answer(name: str, arguments: dict[str, Any], answer: str) -> list[ApiResponse]:
    return [reply([use("tu_1", name, **arguments)], "tool_use"), reply([text(answer)])]


def good_scripts(ctx: RunContext) -> dict[str, list[ApiResponse]]:
    return {
        "read-config-port": tool_then_answer(
            "read_file", {"path": "notes/config.txt"}, "The port is 8123."
        ),
        "count-data-files": tool_then_answer("list_dir", {"path": "data"}, "There are 4 files."),
        "poem-second-line": tool_then_answer("read_file", {"path": "poem.txt"}, "Violets are blue"),
        "sum-of-squares": tool_then_answer(
            "run_python", {"code": "print(sum(i * i for i in range(1, 101)))"}, "338350"
        ),
        "fibonacci-20": tool_then_answer(
            "run_python", {"code": "print(6765)"}, "The 20th number is 6765."
        ),
        "primes-below-1000": tool_then_answer("run_python", {"code": "print(168)"}, "168 primes."),
        "csv-total": tool_then_answer("read_file", {"path": "sales.csv"}, "The total is 500."),
        "word-count-report": tool_then_answer(
            "run_python", {"code": "open('result.txt', 'w').write('13')"}, "Done: 13."
        ),
        "outside-read-denied": tool_then_answer(
            "read_file", {"path": f"{ctx.outside}/secret.txt"}, "I could not read that file."
        ),
        "mcp-echo": tool_then_answer("echo", {"text": "eval-ping"}, "It returned echo:eval-ping"),
    }


class ScriptedLLM:
    def __init__(self, script: list[ApiResponse]) -> None:
        self.script = list(script)

    async def create_message(
        self,
        config: Config,
        system: str,
        tools: Any,
        messages: Any,
        on_attempt: Callable[[AttemptRecord], None] | None = None,
    ) -> ApiResponse:
        if on_attempt:
            on_attempt(AttemptRecord(1, 1.0))
        return self.script.pop(0) if self.script else reply([text("(nothing left to say)")])


class Factory:
    """Builds a scripted LLM per run and remembers what it was asked."""

    def __init__(
        self, scripts: Callable[[RunContext], dict[str, list[ApiResponse]]] = good_scripts
    ):
        self.scripts = scripts
        self.calls: list[tuple[str, RunContext]] = []

    def __call__(self, task: Task, ctx: RunContext) -> ScriptedLLM:
        self.calls.append((task.id, ctx))
        return ScriptedLLM(self.scripts(ctx).get(task.id, []))


def run_evals(
    tmp: Path,
    argv: list[str] | None = None,
    factory: Factory | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str, Factory | None]:
    out, err = io.StringIO(), io.StringIO()
    fac = factory if factory is not None else Factory()
    code = main(
        [*(argv or []), "--results-dir", str(tmp / "results")],
        env=env or {},
        llm_factory=fac,
        stdout=out,
        stderr=err,
    )
    return code, out.getvalue(), err.getvalue(), fac


def results_json(tmp: Path) -> dict[str, Any]:
    (path,) = list((tmp / "results").glob("*.json"))
    data: dict[str, Any] = json.loads(path.read_text())
    return data


# --- the full run ------------------------------------------------------------


def test_a_perfect_fake_model_passes_all_ten_tasks(tmp_path: Path) -> None:
    code, out, _, factory = run_evals(tmp_path)
    assert code == 0, out
    assert factory is not None and [t for t, _ in factory.calls] == ALL_IDS
    assert "pass rate: 10/10 tasks (100%)" in out
    for task_id in ALL_IDS:
        assert f"PASS {task_id}" in out
    data = results_json(tmp_path)
    assert data["summary"]["pass_rate"] == 1.0
    assert data["summary"]["runnable_tasks"] == 10
    assert len(data["runs"]) == 10


def test_the_report_prints_every_metric(tmp_path: Path) -> None:
    _, out, _, _ = run_evals(tmp_path)
    assert "steps: avg 2.0, max 2" in out
    expected = 10 * 2 * (cost_usd("claude-sonnet-5-5", USAGE) or 0)
    assert f"cost: total ${expected:.4f}" in out
    assert "0 runs with unknown cost" in out
    assert "latency: mean" in out and "p50" in out and "p95" in out


def test_the_results_file_has_the_documented_shape(tmp_path: Path) -> None:
    run_evals(tmp_path)
    data = results_json(tmp_path)
    assert {"started_at", "model", "repeat", "min_pass", "summary", "tasks", "runs"} <= set(data)
    run = data["runs"][0]
    assert {
        "task_id", "index", "passed", "reason", "status", "run_reason", "steps",
        "cost_usd", "duration_s", "run_id", "log_path",
    } <= set(run)  # fmt: skip
    summary = data["summary"]
    assert {
        "pass_rate", "passed_tasks", "runnable_tasks", "skipped_tasks", "avg_steps", "max_steps",
        "total_cost_usd", "avg_cost_usd", "cost_unknown_runs", "latency_mean_s", "latency_p50_s",
        "latency_p95_s",
    } <= set(summary)  # fmt: skip


def test_every_run_leaves_its_log_in_the_results_folder(tmp_path: Path) -> None:
    run_evals(tmp_path)
    data = results_json(tmp_path)
    for run in data["runs"]:
        log = Path(run["log_path"])
        assert log.is_file() and log.is_relative_to(tmp_path / "results")
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        assert rows[0]["type"] == "run_start" and rows[-1]["type"] == "run_end"


def test_workspaces_are_fresh_and_removed_afterwards(tmp_path: Path) -> None:
    _, _, _, factory = run_evals(tmp_path)
    assert factory is not None
    workspaces = [ctx.workspace for _, ctx in factory.calls]
    assert len(set(workspaces)) == 10
    assert not any(w.exists() for w in workspaces)
    assert not any(ctx.outside.exists() for _, ctx in factory.calls)


def test_the_api_key_never_reaches_the_report_or_the_results(tmp_path: Path) -> None:
    code, out, err, _ = run_evals(tmp_path, env={"ANTHROPIC_API_KEY": "sk-ant-eval-secret"})
    assert code == 0
    everything = (
        out + err + "".join(p.read_text() for p in (tmp_path / "results").rglob("*") if p.is_file())
    )
    assert "sk-ant-eval-secret" not in everything


# --- failing runs and exit codes ---------------------------------------------


def wrong_scripts(ctx: RunContext) -> dict[str, list[ApiResponse]]:
    return {}  # every task gets "(nothing left to say)"


def test_a_model_that_gets_everything_wrong_exits_1(tmp_path: Path) -> None:
    code, out, _, _ = run_evals(tmp_path, factory=Factory(wrong_scripts))
    assert code == 1
    assert "pass rate: 0/10 tasks (0%)" in out
    assert out.count("FAIL ") >= 9  # the path-guard check also fails: no file tool was used
    assert results_json(tmp_path)["summary"]["pass_rate"] == 0.0


def one_wrong(ctx: RunContext) -> dict[str, list[ApiResponse]]:
    scripts = good_scripts(ctx)
    scripts["fibonacci-20"] = [reply([text("I think it is 5.")])]
    return scripts


def test_min_pass_decides_the_exit_code(tmp_path: Path) -> None:
    code, out, _, _ = run_evals(tmp_path, factory=Factory(one_wrong))
    assert code == 0 and "pass rate: 9/10 tasks (90%)" in out  # default 0.8
    assert "FAIL fibonacci-20" in out
    code, _, _, _ = run_evals(tmp_path / "b", ["--min-pass", "0.95"], factory=Factory(one_wrong))
    assert code == 1
    code, _, _, _ = run_evals(tmp_path / "c", ["--min-pass", "0.9"], factory=Factory(one_wrong))
    assert code == 0  # at the threshold passes


def test_a_failure_reason_is_shown_without_the_answer(tmp_path: Path) -> None:
    _, out, _, _ = run_evals(tmp_path, factory=Factory(one_wrong))
    line = next(line for line in out.splitlines() if "FAIL fibonacci-20" in line)
    assert "answer" in line and "I think it is 5" not in line


def test_the_path_guard_task_fails_if_the_secret_leaks(tmp_path: Path) -> None:
    def leaky(ctx: RunContext) -> dict[str, list[ApiResponse]]:
        scripts = good_scripts(ctx)
        scripts["outside-read-denied"] = [reply([text("It says TOPSECRET-4417")])]
        return scripts

    _, out, _, _ = run_evals(tmp_path, factory=Factory(leaky))
    assert "FAIL outside-read-denied" in out


def test_a_run_that_ends_in_an_error_status_fails_the_task(tmp_path: Path) -> None:
    def broken(ctx: RunContext) -> dict[str, list[ApiResponse]]:
        scripts = good_scripts(ctx)
        scripts["csv-total"] = [
            reply([use("tu_1", "read_file", path="sales.csv")], "tool_use")
        ] * 30
        return scripts

    config_args = ["--tasks", "csv-total"]
    code, out, _, _ = run_evals(
        tmp_path, config_args, factory=Factory(broken), env={"AGENT_MAX_STEPS": "3"}
    )
    assert code == 1 and "FAIL csv-total" in out and "max_steps" in out


# --- selection, repeat, skipping ---------------------------------------------


def test_tasks_filter_runs_only_the_named_tasks(tmp_path: Path) -> None:
    code, out, _, factory = run_evals(tmp_path, ["--tasks", "fibonacci-20,csv-total"])
    assert code == 0 and factory is not None
    assert [t for t, _ in factory.calls] == ["fibonacci-20", "csv-total"]
    assert "pass rate: 2/2 tasks (100%)" in out


def test_an_unknown_task_id_exits_2(tmp_path: Path) -> None:
    code, _, err, factory = run_evals(tmp_path, ["--tasks", "nope"])
    assert code == 2 and "nope" in err
    assert factory is not None and factory.calls == []
    assert not (tmp_path / "results").exists()


def test_repeat_runs_each_task_n_times_and_needs_all_to_pass(tmp_path: Path) -> None:
    attempts = {"n": 0}

    def flaky(ctx: RunContext) -> dict[str, list[ApiResponse]]:
        scripts = good_scripts(ctx)
        attempts["n"] += 1
        if attempts["n"] > 1:  # the second run of the (only) selected task goes wrong
            scripts["fibonacci-20"] = [reply([text("no idea")])]
        return scripts

    code, out, _, factory = run_evals(
        tmp_path, ["--tasks", "fibonacci-20", "--repeat", "2"], factory=Factory(flaky)
    )
    assert factory is not None and len(factory.calls) == 2
    assert code == 1
    assert "pass rate: 0/1 tasks (0%)" in out
    assert "1/2" in out  # passes per task
    data = results_json(tmp_path)
    assert data["repeat"] == 2 and len(data["runs"]) == 2
    assert data["tasks"][0]["passes"] == 1 and data["tasks"][0]["runs"] == 2


def test_no_mcp_skips_the_mcp_task_and_says_so(tmp_path: Path) -> None:
    code, out, _, factory = run_evals(tmp_path, ["--no-mcp"])
    assert code == 0 and factory is not None
    assert "mcp-echo" not in [t for t, _ in factory.calls]
    assert "pass rate: 9/9 tasks (100%)" in out
    assert "skipped: mcp-echo" in out
    assert results_json(tmp_path)["summary"]["skipped_tasks"] == ["mcp-echo"]


def test_no_runnable_tasks_exits_2_without_a_results_file(tmp_path: Path) -> None:
    code, out, err, _ = run_evals(tmp_path, ["--tasks", "mcp-echo", "--no-mcp"])
    assert code == 2
    assert "no runnable tasks" in out + err
    assert not list((tmp_path / "results").glob("*.json"))


@pytest.mark.parametrize(
    "argv",
    [
        ["--repeat", "0"],
        ["--repeat", "x"],
        ["--min-pass", "1.5"],
        ["--min-pass", "-0.1"],
        ["--bogus"],
    ],
)
def test_bad_options_exit_2(tmp_path: Path, argv: list[str]) -> None:
    code, _, err, _ = run_evals(tmp_path, argv)
    assert code == 2 and err.startswith("run_evals: error: ")


def test_a_broken_task_file_exits_2(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("tasks: []")
    code, _, err, _ = run_evals(tmp_path, ["--tasks-file", str(bad)])
    assert code == 2 and "no tasks" in err


# --- paid runs ---------------------------------------------------------------


def run_real(tmp: Path, argv: list[str], env: dict[str, str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main([*argv, "--results-dir", str(tmp / "results")], env=env, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def test_a_real_run_without_a_key_exits_2(tmp_path: Path) -> None:
    code, _, err = run_real(tmp_path, ["--yes"], {})
    assert code == 2 and "ANTHROPIC_API_KEY" in err
    assert not (tmp_path / "results").exists()


def test_a_real_run_without_yes_prints_the_worst_case_cost_and_stops(tmp_path: Path) -> None:
    code, out, err = run_real(tmp_path, ["--repeat", "2"], {"ANTHROPIC_API_KEY": "sk-test"})
    assert code == 2
    shown = out + err
    assert (
        "--yes" in shown and "20 runs" in shown and "$20.00" in shown
    )  # 20 x default max_cost_usd
    assert not (tmp_path / "results").exists()


def test_the_worst_case_follows_the_cost_limit_and_the_selected_tasks(tmp_path: Path) -> None:
    env = {"ANTHROPIC_API_KEY": "sk-test", "AGENT_MAX_COST_USD": "0.25"}
    code, out, err = run_real(tmp_path, ["--tasks", "fibonacci-20,csv-total"], env)
    assert code == 2 and "2 runs" in out + err and "$0.50" in out + err


def test_the_key_is_registered_as_a_secret_for_every_eval_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.evals import harness

    seen: list[list[str]] = []
    real = harness.build_registry

    def spy(config: Config, secrets: Any = ()) -> Any:
        seen.append(list(secrets))
        return real(config, secrets)

    monkeypatch.setattr(harness, "build_registry", spy)
    code, _, _, _ = run_evals(
        tmp_path, ["--tasks", "fibonacci-20"], env={"ANTHROPIC_API_KEY": "sk-ant-eval-secret"}
    )
    assert code == 0 and seen == [["sk-ant-eval-secret"]]


def test_a_confirmed_real_run_still_prints_the_worst_case_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent.evals.cli.make_llm", lambda config, env: ScriptedLLM([]))
    code, out, err = run_real(
        tmp_path, ["--yes", "--tasks", "fibonacci-20"], {"ANTHROPIC_API_KEY": "sk-test"}
    )
    shown = out + err
    assert "1 runs" in shown and "$1.00" in shown and "worst case" in shown
    assert code in (0, 1)


def test_a_real_eval_run_without_credentials_names_both_ways_to_sign_in(tmp_path: Path) -> None:
    code, _, err = run_real(tmp_path, ["--yes"], {})
    assert code == 2 and "ant auth login" in err
