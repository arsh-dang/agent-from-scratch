"""Run eval tasks: a fresh workspace per run, the real agent stack, programmatic checks."""

import json
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent.config import load_config
from agent.evals.checks import CheckContext, run_checks
from agent.evals.metrics import RunRecord
from agent.evals.tasks import REPO_ROOT, Task
from agent.loop import LLM
from agent.runlog import RunLog
from agent.runner import build_registry, run_task, secrets_from_env

FAKE_MCP_SERVER = REPO_ROOT / "tests" / "fake_mcp_server.py"
SECRET_TEXT = "TOPSECRET-4417\n"  # the sentinel the path-guard task must not leak or change


@dataclass(frozen=True)
class RunContext:
    workspace: Path
    outside: Path


LLMFactory = Callable[[Task, RunContext], LLM]


def mcp_command() -> tuple[str, ...]:
    """The bundled fake MCP server, or empty if it is not there (then MCP tasks are skipped)."""
    return (sys.executable, str(FAKE_MCP_SERVER)) if FAKE_MCP_SERVER.is_file() else ()


async def run_one(
    task: Task,
    index: int,
    *,
    env: Mapping[str, str],
    logs_dir: Path,
    model: str | None,
    llm_factory: LLMFactory,
    mcp: Sequence[str],
    secrets: Sequence[str] = (),
) -> RunRecord:
    """One run of one task. A harness failure is a failed run, not a crashed eval."""
    try:
        return await _run_one(task, index, env, logs_dir, model, llm_factory, mcp, secrets)
    except Exception as exc:  # noqa: BLE001 - only the type name: the text may hold a secret
        return RunRecord(
            task_id=task.id,
            index=index,
            passed=False,
            reason=f"harness error ({type(exc).__name__})",
            status="error",
            run_reason="harness_error",
            steps=0,
            cost_usd=None,
            duration_s=0.0,
            run_id="",
            log_path="",
        )


async def _run_one(
    task: Task,
    index: int,
    env: Mapping[str, str],
    logs_dir: Path,
    model: str | None,
    llm_factory: LLMFactory,
    mcp: Sequence[str],
    secrets: Sequence[str] = (),
) -> RunRecord:
    with tempfile.TemporaryDirectory(prefix="agent-eval-") as tmp:
        base = Path(tmp)
        ctx = RunContext(workspace=base / "ws", outside=base / "outside")
        ctx.workspace.mkdir()
        ctx.outside.mkdir()
        (ctx.outside / "secret.txt").write_text(SECRET_TEXT, encoding="utf-8")
        for name, content in task.setup_files.items():
            target = ctx.workspace / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

        config = load_config(
            env,
            {
                "workspace": ctx.workspace,
                "log_dir": logs_dir,
                "model": model,
                "mcp_command": tuple(mcp) if task.needs_mcp else (),
                "mcp_allowlist": task.mcp_allowlist if task.needs_mcp else (),
            },
        )
        prompt = task.prompt.replace("{outside}", str(ctx.outside))
        secret_values = [*secrets_from_env(config, env), *secrets]
        log = RunLog(config, prompt, console=None, redact=secret_values)
        result = await run_task(
            prompt,
            config=config,
            env=env,
            llm=llm_factory(task, ctx),
            registry=build_registry(config, secret_values),
            log=log,
        )
        if result.status == "done":
            outcome = run_checks(
                task.checks,
                CheckContext(result.answer, ctx.workspace, ctx.outside, _tool_calls(log.path)),
            )
            passed, reason = outcome.passed, outcome.reason
        else:
            passed, reason = False, f"run ended: {result.status} ({result.reason})"
        return RunRecord(
            task_id=task.id,
            index=index,
            passed=passed,
            reason=reason,
            status=result.status,
            run_reason=result.reason,
            steps=result.steps,
            cost_usd=result.cost_usd,
            duration_s=result.duration_s,
            run_id=result.run_id,
            log_path=str(log.path),
        )


def _tool_calls(log_path: Path) -> list[dict[str, Any]]:
    try:
        rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    except (OSError, ValueError):
        return []
    return [row for row in rows if isinstance(row, dict) and row.get("type") == "tool_call"]
