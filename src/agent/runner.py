"""Run one task end to end: registry, MCP lifecycle, loop (shared by the CLI and the evals).

This is wiring only. The loop stays ignorant of how tools and MCP are built (ARCHITECTURE).
"""

from collections.abc import Mapping, Sequence

from agent.config import Config
from agent.loop import LLM, RunResult, run_agent
from agent.mcp_client import McpClient, McpStartError
from agent.runlog import RunLog
from agent.tools.builtin import local_tools
from agent.tools.registry import Registry

SECRET_ENV_NAMES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_IDENTITY_TOKEN")


def secrets_from_env(config: Config, env: Mapping[str, str]) -> list[str]:
    """Values that must never reach a tool, the model or the log: the API key and any variable
    forwarded to the MCP server (a token)."""
    names = (*SECRET_ENV_NAMES, *config.mcp_env)
    return [env[name] for name in names if env.get(name)]


def build_registry(config: Config, secrets: Sequence[str] = ()) -> Registry:
    """A registry holding the local tools. MCP tools are added by `run_task`."""
    registry = Registry(
        max_result_chars=config.max_result_chars,
        default_timeout_s=config.tool_timeout_s,
        secrets=secrets,
    )
    for spec in local_tools(config):
        registry.register(spec)
    return registry


async def run_task(
    task: str,
    *,
    config: Config,
    env: Mapping[str, str],
    llm: LLM,
    registry: Registry,
    log: RunLog,
) -> RunResult:
    """Write `run_start`, start MCP if configured, run the loop, close MCP.

    A server that cannot start, or a name collision, ends the run before any API call. The
    caller owns the log and must not call `log.start()` again (it is safe if it does).
    """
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
