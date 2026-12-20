"""Command line entry point (SPEC section 4): `python -m agent "<task>" --workspace DIR`.

The CLI owns the lifecycle: it reads the config, builds the registry, starts and closes the MCP
client, and maps the final status to an exit code. Exit codes: 0 done, 1 any other final status,
2 bad usage or config, 130 interrupted.
"""

import argparse
import asyncio
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import NoReturn, TextIO

from agent.config import Config, ConfigError, load_config
from agent.llm import make_llm
from agent.loop import LLM, RunResult, run_agent
from agent.mcp_client import McpClient, McpStartError
from agent.runlog import RunLog
from agent.textutil import escape_control
from agent.tools.builtin import local_tools
from agent.tools.registry import Registry

MAX_TASK_CHARS = 50_000
EXIT_DONE, EXIT_FAILED, EXIT_USAGE, EXIT_INTERRUPTED = 0, 1, 2, 130


class _UsageError(Exception):
    pass


# argparse puts what the user typed into many of its messages (an unknown flag, a bad value,
# `ignored explicit argument 'X'`). A mistyped `--api-key=...` must not reach the terminal or a
# shared log, so only these two fixed shapes are shown. Their only variable parts come from the
# parser's own option and argument names, never from the input. Everything else is generic.
_SAFE_USAGE_ERRORS = (
    re.compile(r"the following arguments are required: [a-z, ]+"),
    re.compile(r"argument --?[a-z-]+: expected one argument"),
)
GENERIC_USAGE_ERROR = "invalid command line (details not shown, in case an argument holds a secret)"


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        if not any(pattern.fullmatch(message) for pattern in _SAFE_USAGE_ERRORS):
            message = GENERIC_USAGE_ERROR
        raise _UsageError(message)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="agent", description="A small tool-calling agent.", allow_abbrev=False)
    parser.add_argument("task", help="what the agent should do")
    parser.add_argument("--workspace", type=Path, help="folder the file tools may touch")
    parser.add_argument("--model", help="model name (default claude-sonnet-5-5)")
    # A string, so config validation reports a bad value without echoing it (argparse would).
    parser.add_argument("--max-steps", help="most API calls in one run (default 20)")
    parser.add_argument("--no-mcp", action="store_true", help="do not start the MCP server")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    llm: LLM | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run the agent once. `llm` is for tests: without it a real client is built from the env."""
    environment = os.environ if env is None else env
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr

    def fail(message: str) -> int:
        print(f"agent: error: {escape_control(message)}", file=err, flush=True)
        return EXIT_USAGE

    try:
        args = _parser().parse_args(argv)
    except _UsageError as exc:
        return fail(str(exc))
    except SystemExit as exc:  # --help
        return exc.code if isinstance(exc.code, int) else EXIT_DONE
    task: str = args.task
    if not task.strip():
        return fail("the task is empty")
    if len(task) > MAX_TASK_CHARS:
        return fail(f"the task is longer than {MAX_TASK_CHARS} characters")

    overrides = {
        "workspace": args.workspace,
        "model": args.model,
        "max_steps": args.max_steps,
        "mcp_command": () if args.no_mcp else None,
    }
    try:
        config = load_config(environment, overrides)
        if llm is None:
            llm = make_llm(config, environment)
    except ConfigError as exc:
        return fail(str(exc))
    if config.log_dir.resolve().is_relative_to(config.workspace.resolve()):
        # The file tools could read the logs, which hold the task and tool output.
        return fail("log_dir must not be inside the workspace")
    try:
        config.workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        return fail("cannot create the workspace folder")

    registry = Registry(
        max_result_chars=config.max_result_chars, default_timeout_s=config.tool_timeout_s
    )
    for spec in local_tools(config):
        registry.register(spec)
    log = RunLog(config, task, console=err)
    try:
        result = asyncio.run(_run(task, config, environment, llm, registry, log))
    except KeyboardInterrupt:  # Ctrl-C before the loop took over, for example during MCP startup
        result = RunResult.from_summary(log.end("interrupted", "user_interrupt"), None)
    except Exception as exc:  # noqa: BLE001 - a bug in setup must still end the run cleanly
        log.warn(f"unexpected {type(exc).__name__} while setting up the run")  # type name only
        result = RunResult.from_summary(log.end("error", "internal_error"), None)
    return _report(result, log, out, err)


async def _run(
    task: str,
    config: Config,
    env: Mapping[str, str],
    llm: LLM,
    registry: Registry,
    log: RunLog,
) -> RunResult:
    log.start()  # before MCP, so startup warnings land after `run_start`
    if not config.mcp_command:
        return await run_agent(task, config=config, llm=llm, registry=registry, log=log)
    local_names = {spec.name for spec in local_tools(config)}
    try:
        async with McpClient(config, env, local_names, log.warn) as mcp:
            for spec in mcp.tool_specs():
                registry.register(spec)
            return await run_agent(task, config=config, llm=llm, registry=registry, log=log)
    except McpStartError as exc:
        return RunResult.from_summary(log.end("error", exc.reason, 0), None)


def _report(result: RunResult, log: RunLog, out: TextIO, err: TextIO) -> int:
    if result.answer:
        print(escape_control(result.answer, keep="\n\t"), file=out, flush=True)
    reason = f" ({result.reason})" if result.reason else ""
    cost = "$?" if result.cost_usd is None else f"${result.cost_usd:.4f}"
    steps = f"{result.steps} step" + ("" if result.steps == 1 else "s")
    print(
        f"run {result.run_id}: {result.status}{reason} | {steps} | {cost} | "
        f"{result.duration_s:.1f}s | log: {log.path}",
        file=err,
        flush=True,
    )
    if result.reason in ("mcp_start_failed", "mcp_name_collision"):
        print(
            "hint: fix mcp_command and mcp_allowlist, or pass --no-mcp to run without MCP",
            file=err,
            flush=True,
        )
    if result.status == "done":
        return EXIT_DONE
    return EXIT_INTERRUPTED if result.status == "interrupted" else EXIT_FAILED
