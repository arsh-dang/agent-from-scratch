"""`python evals/run_evals.py`: run the eval tasks and report (SPEC section 9, AC21).

Exit codes: 0 pass rate meets `--min-pass`, 1 it does not, 2 bad usage, a bad task file, nothing
runnable, or a real run that was not confirmed with `--yes`, 130 interrupted.
"""

import asyncio
import dataclasses
import json
import math
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from agent.argparse_safe import SafeParser, UsageError
from agent.config import Config, ConfigError, load_config
from agent.evals.harness import LLMFactory, mcp_command, run_one
from agent.evals.metrics import RunRecord, Summary, summarize
from agent.evals.tasks import DEFAULT_TASKS_FILE, REPO_ROOT, Task, TaskFileError, load_tasks
from agent.llm import make_llm
from agent.runner import secrets_from_env
from agent.textutil import escape_control

DEFAULT_RESULTS_DIR = REPO_ROOT / "evals" / "results"
DEFAULT_MIN_PASS = 0.8


def _parser() -> SafeParser:
    parser = SafeParser(prog="run_evals", description="Run the agent eval tasks.")
    parser.add_argument("--tasks", help="comma separated task ids (default: all)")
    parser.add_argument("--repeat", default="1", help="runs per task; all must pass (default 1)")
    parser.add_argument(
        "--min-pass", default=str(DEFAULT_MIN_PASS), help="pass rate needed (0 to 1)"
    )
    parser.add_argument("--model", help="model name (default claude-sonnet-5-5)")
    parser.add_argument("--no-mcp", action="store_true", help="skip tasks that need MCP")
    parser.add_argument("--yes", action="store_true", help="confirm that a real run costs money")
    parser.add_argument("--tasks-file", type=Path, default=DEFAULT_TASKS_FILE)
    parser.add_argument("--results-dir", type=Path, default=DEFAULT_RESULTS_DIR)
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    llm_factory: LLMFactory | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run the evals. `llm_factory` is for tests; without it a real, paid client is used."""
    environment = os.environ if env is None else env
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr

    def fail(message: str) -> int:
        print(f"run_evals: error: {escape_control(message)}", file=err, flush=True)
        return 2

    try:
        args = _parser().parse_args(argv)
    except UsageError as exc:
        return fail(str(exc))
    except SystemExit as exc:  # --help
        return exc.code if isinstance(exc.code, int) else 0
    repeat = _whole_number(args.repeat)
    min_pass = _fraction(args.min_pass)
    if repeat is None or repeat < 1:
        return fail("--repeat must be a whole number of at least 1")
    if min_pass is None:
        return fail("--min-pass must be a number from 0 to 1")

    try:
        tasks = load_tasks(args.tasks_file)
    except TaskFileError as exc:
        return fail(str(exc))
    if args.tasks:
        wanted = [name.strip() for name in args.tasks.split(",") if name.strip()]
        unknown = [name for name in wanted if name not in {t.id for t in tasks}]
        if unknown:
            return fail(f"unknown task id(s): {', '.join(name[:60] for name in unknown)}")
        tasks = [t for t in tasks if t.id in wanted]

    # Only AGENT_* settings are read, so a stray variable cannot change an eval run.
    agent_env = {k: v for k, v in environment.items() if k.startswith("AGENT_")}
    try:
        config = load_config(agent_env, {"workspace": args.results_dir, "model": args.model})
    except ConfigError as exc:
        return fail(str(exc))

    mcp = () if args.no_mcp else mcp_command()
    runnable = [t for t in tasks if not t.needs_mcp or mcp]
    skipped = [t.id for t in tasks if t.needs_mcp and not mcp]
    if not runnable:
        return fail("no runnable tasks (the MCP task needs MCP, and MCP is off or unavailable)")

    factory = llm_factory
    if factory is None:
        try:
            llm = make_llm(config, environment)
        except ConfigError as exc:
            return fail(str(exc))
        runs = len(runnable) * repeat
        worst = runs * config.max_cost_usd
        notice = (
            f"This is a real run: {runs} runs, each stopped at ${config.max_cost_usd:.2f}, "
            f"so the worst case is ${worst:.2f}."
        )
        if not args.yes:
            print(f"{notice} Re-run with --yes to go ahead.", file=err, flush=True)
            return 2
        print(notice, file=err, flush=True)
        factory = lambda task, ctx: llm  # noqa: E731 - one shared real client

    secret_values = secrets_from_env(config, environment)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    args.results_dir.mkdir(parents=True, exist_ok=True)
    logs_dir = args.results_dir / f"{stamp}-logs"
    records: list[RunRecord] = []
    interrupted = False
    try:
        asyncio.run(
            _run_all(
                runnable,
                repeat,
                agent_env,
                logs_dir,
                args.model,
                factory,
                mcp,
                records,
                err,
                secret_values,
            )
        )
    except KeyboardInterrupt:
        interrupted = True
        print("interrupted: reporting the runs finished so far", file=err, flush=True)

    summary = summarize(records, repeat, skipped)
    path = args.results_dir / f"{stamp}.json"
    _write_results(path, config, repeat, min_pass, stamp, summary, records)
    _print_report(out, config, repeat, summary, records, path)
    if interrupted:
        return 130
    rate = summary.pass_rate
    return 0 if rate is not None and rate >= min_pass else 1


async def _run_all(
    tasks: list[Task],
    repeat: int,
    env: Mapping[str, str],
    logs_dir: Path,
    model: str | None,
    factory: LLMFactory,
    mcp: Sequence[str],
    records: list[RunRecord],
    err: TextIO,
    secret_values: Sequence[str],
) -> None:
    total = len(tasks) * repeat
    for task in tasks:
        for index in range(repeat):
            print(f"[{len(records) + 1}/{total}] {task.id}", file=err, flush=True)
            records.append(
                await run_one(
                    task,
                    index,
                    env=env,
                    logs_dir=logs_dir,
                    model=model,
                    llm_factory=factory,
                    mcp=mcp,
                    secrets=secret_values,
                )
            )


def _print_report(
    out: TextIO,
    config: Config,
    repeat: int,
    summary: Summary,
    records: Sequence[RunRecord],
    path: Path,
) -> None:
    def say(line: str = "") -> None:
        print(line, file=out, flush=True)

    say(f"model: {config.model} | repeat {repeat}")
    for task in summary.tasks:
        runs = [r for r in records if r.task_id == task.task_id]
        steps = sum(r.steps for r in runs) / len(runs)
        costs = [r.cost_usd for r in runs if r.cost_usd is not None]
        cost = f"${sum(costs):.4f}" if costs else "$?"
        failure = next((r.reason for r in runs if not r.passed), None)
        reason = f"  {escape_control(failure or '')}" if not task.passed else ""
        verdict = "PASS" if task.passed else "FAIL"
        counts = f"{task.passes}/{task.runs}"
        say(f"{verdict} {task.task_id}  {counts}  steps {steps:.1f}  {cost}{reason}")
    say()
    rate = summary.pass_rate or 0.0
    say(f"pass rate: {summary.passed_tasks}/{summary.runnable_tasks} tasks ({rate * 100:.0f}%)")
    say(f"steps: avg {_num(summary.avg_steps, '.1f')}, max {summary.max_steps}")
    if summary.total_cost_usd is None:
        say(f"cost: unknown for all runs ({summary.cost_unknown_runs} runs with unknown cost)")
    else:
        avg = _num(summary.avg_cost_usd, ".4f")
        say(
            f"cost: total ${summary.total_cost_usd:.4f}, avg ${avg} per run, "
            f"{summary.cost_unknown_runs} runs with unknown cost"
        )
    mean, p50, p95 = (
        _num(v, ".1f")
        for v in (summary.latency_mean_s, summary.latency_p50_s, summary.latency_p95_s)
    )
    say(f"latency: mean {mean}s, p50 {p50}s, p95 {p95}s")
    if summary.skipped_tasks:
        say(f"skipped: {', '.join(summary.skipped_tasks)}")
    say(f"results: {path}")


def _write_results(
    path: Path,
    config: Config,
    repeat: int,
    min_pass: float,
    stamp: str,
    summary: Summary,
    records: Sequence[RunRecord],
) -> None:
    data = {
        "started_at": stamp,
        "model": config.model,
        "repeat": repeat,
        "min_pass": min_pass,
        "summary": {k: v for k, v in dataclasses.asdict(summary).items() if k != "tasks"},
        "tasks": [dataclasses.asdict(t) for t in summary.tasks],
        "runs": [dataclasses.asdict(r) for r in records],
    }
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _num(value: float | None, spec: str) -> str:
    return "n/a" if value is None else format(value, spec)


def _whole_number(raw: str) -> int | None:
    try:
        return int(raw)
    except ValueError:
        return None


def _fraction(raw: str) -> float | None:
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) and 0.0 <= value <= 1.0 else None
