"""The tool registry: the one door the loop uses to run tools (ARCHITECTURE: `tools/registry`).

The loop only calls `definitions()` and `execute()`. Everything about how a tool works, and
every way it can fail, stays behind this module: validation, timeout, truncation, errors.
`execute` never raises (except for cancellation, which must propagate).
"""

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from agent.tools.result import ToolResult, error, truncate
from agent.tools.schema import validate

MIN_SECRET_CHARS = 8
REDACTED = "[REDACTED]"
MARKER_ALLOWANCE = 80  # a tool that already truncated itself may exceed the cap by its marker
MAX_ERROR_CHARS = 200
MAX_NAME_CHARS = 100

Handler = Callable[[dict[str, Any]], Awaitable[ToolResult]]


class ToolRegistryError(Exception):
    """Raised at startup for a bad registration, such as a duplicate tool name."""


class ToolDisconnected(Exception):  # noqa: N818 - reads better than ToolDisconnectedError
    """A handler raises this when its backend is gone (for example the MCP server exited).

    The registry then marks the whole source unavailable for the rest of the run.
    """


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Handler
    source: str = "local"  # "local" or "mcp"
    timeout_s: float | None = None  # overrides the registry default
    max_chars: int | None = None  # overrides the registry result cap (run_python has two streams)


@dataclass(frozen=True)
class ToolOutcome:
    """A finished tool call, with the fields the `tool_call` log record needs."""

    name: str
    source: str
    result: ToolResult
    duration_ms: float
    result_chars: int


class Registry:
    def __init__(
        self,
        max_result_chars: int,
        default_timeout_s: float,
        clock: Callable[[], float] = time.monotonic,
        secrets: Sequence[str] = (),
    ) -> None:
        # Values of API keys and tokens. Too short a value would match ordinary text.
        self._secrets = tuple(s for s in secrets if len(s) >= MIN_SECRET_CHARS)
        self._max_chars = max_result_chars
        self._default_timeout_s = default_timeout_s
        self._clock = clock
        self._tools: dict[str, ToolSpec] = {}
        self._unavailable: dict[str, str] = {}  # source -> reason

    def register(self, tool: ToolSpec) -> None:
        if tool.name in self._tools:
            raise ToolRegistryError(f"duplicate tool name: {tool.name!r}")
        self._tools[tool.name] = tool

    def definitions(self) -> list[dict[str, Any]]:
        """Tool definitions for the API request. The list never changes during a run."""
        return [
            {"name": t.name, "description": t.description, "input_schema": t.input_schema}
            for t in self._tools.values()
        ]

    def mark_unavailable(self, source: str, reason: str) -> None:
        """Make every tool from `source` return an error from now on (ADR 0002)."""
        self._unavailable.setdefault(source, reason)

    async def execute(self, name: Any, arguments: Any) -> ToolOutcome:
        started = self._clock()
        if not isinstance(name, str):
            result = error("tool name must be a string")
            return self._outcome("(invalid name)", "unknown", result, started, self._max_chars)
        tool = self._tools.get(name)
        if tool is None:
            valid = ", ".join(self._tools) or "none"
            result = error(f"unknown tool {name[:MAX_NAME_CHARS]!r}. Valid tools: {valid}")
            return self._outcome(name, "unknown", result, started, self._max_chars)
        if self._holds_secret(arguments):
            result = error("arguments contain a secret value, so the call was not made")
            return self._outcome(name, tool.source, result, started, self._max_chars)
        run_result = await self._run(tool, arguments)
        cap = tool.max_chars or self._max_chars
        return self._outcome(name, tool.source, run_result, started, cap)

    async def _run(self, tool: ToolSpec, arguments: Any) -> ToolResult:
        if tool.source in self._unavailable:
            return error(f"tool unavailable: {self._unavailable[tool.source]}")
        try:
            problems = validate(arguments, tool.input_schema)
        except Exception:  # noqa: BLE001 - a malformed schema must not break the loop
            return error(f"the schema of tool {tool.name!r} is invalid")
        if problems:
            return error("invalid arguments: " + "; ".join(problems))
        timeout = tool.timeout_s or self._default_timeout_s
        scope = asyncio.timeout(timeout)
        try:
            async with scope:
                result = await tool.handler(arguments)
        except ToolDisconnected as exc:
            self.mark_unavailable(tool.source, str(exc)[:MAX_ERROR_CHARS] or "disconnected")
            return error(f"tool backend disconnected: {str(exc)[:MAX_ERROR_CHARS]}")
        except Exception as exc:  # noqa: BLE001 - tools must never break the loop
            if scope.expired():  # our deadline, not a TimeoutError raised by the handler
                if tool.source == "mcp":  # a cancelled stdio call can leave the session unusable
                    self.mark_unavailable("mcp", "an earlier call timed out")
                return error(f"timed out after {timeout:g} s")
            return error(f"{type(exc).__name__}: {str(exc)[:MAX_ERROR_CHARS]}")
        if not isinstance(result, ToolResult):
            return error(f"tool {tool.name!r} returned an invalid result")
        return result

    def _holds_secret(self, value: Any) -> bool:
        if not self._secrets:
            return False
        if isinstance(value, str):
            return any(secret in value for secret in self._secrets)
        if isinstance(value, Mapping):
            return any(self._holds_secret(k) or self._holds_secret(v) for k, v in value.items())
        if isinstance(value, list | tuple):
            return any(self._holds_secret(item) for item in value)
        return False

    def _outcome(
        self, name: str, source: str, result: ToolResult, started: float, cap: int
    ) -> ToolOutcome:
        text = result.text
        for secret in self._secrets:
            text = text.replace(secret, REDACTED)
        if len(text) > cap + MARKER_ALLOWANCE:
            text = truncate(text, cap)
        final = ToolResult(text, result.is_error, result.sandboxed)
        duration_ms = (self._clock() - started) * 1000
        return ToolOutcome(name[:MAX_NAME_CHARS], source, final, duration_ms, len(text))
