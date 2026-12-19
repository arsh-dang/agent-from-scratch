"""MCP client: starts the server over stdio, exposes allowlisted read-only tools (ADR 0002).

Use as an async context manager, in the same task that runs the agent:

    async with McpClient(config, os.environ, local_names, log.warn) as mcp:
        for spec in mcp.tool_specs():
            registry.register(spec)

The server process gets only the variables named in `mcp_env`, plus the few safe ones the MCP SDK
always adds (HOME, LOGNAME, PATH, SHELL, TERM, USER). `ANTHROPIC_API_KEY` is never passed.
"""

import asyncio
import json
import os
import re
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack
from typing import Any, TextIO

import anyio
import mcp.types as mt
from mcp import ClientSession, ConnectionClosedError, StdioServerParameters
from mcp.client.stdio import stdio_client

from agent.config import Config
from agent.tools.registry import ToolDisconnected, ToolSpec
from agent.tools.result import ToolResult

MAX_DESCRIPTION_CHARS = 1000
MAX_PAGES = 20
MAX_TOOLS = 500
MAX_SCHEMA_CHARS = 20_000
MORE_MARKER = "[more content not shown]"
# The Anthropic API rejects the whole request if any tool name does not match this.
_API_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
_BLOCK_TYPE = re.compile(r"[a-z_]{1,30}")
_DISCONNECTED = (
    ConnectionClosedError,
    anyio.ClosedResourceError,
    anyio.BrokenResourceError,
    anyio.EndOfStream,
    BrokenPipeError,
    EOFError,
)


class McpStartError(Exception):
    """The MCP server could not be used. `reason` is the run's `reason` field."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class McpClient:
    def __init__(
        self,
        config: Config,
        env: Mapping[str, str],
        local_names: set[str],
        warn: Callable[[str], None],
    ) -> None:
        self._config = config
        self._env = env
        self._local_names = local_names
        self._warn = warn
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None
        self._errlog: TextIO | None = None
        self._specs: list[ToolSpec] = []

    def tool_specs(self) -> list[ToolSpec]:
        return list(self._specs)

    async def __aenter__(self) -> "McpClient":
        if not self._config.mcp_command:
            raise McpStartError("mcp_start_failed")
        stack = AsyncExitStack()
        self._stack = stack
        try:
            listed = await self._connect(stack)
            self._specs = self._expose(listed)
        except McpStartError:
            await self._close()
            raise
        except Exception:  # noqa: BLE001 - any start failure is one reason, and no text is kept
            await self._close()
            raise McpStartError("mcp_start_failed") from None
        except BaseException:  # cancellation, Ctrl-C, SystemExit: clean up and let it through
            await self._close()
            raise
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self._close()

    # --- start ---------------------------------------------------------------

    async def _connect(self, stack: AsyncExitStack) -> list[mt.Tool]:
        command, *args = self._config.mcp_command
        # Only the variables the user named are read from our environment.
        server_env = {n: self._env[n] for n in self._config.mcp_env if n in self._env}
        params = StdioServerParameters(command=command, args=args, env=server_env)
        # Server stderr is not trusted terminal output: it goes nowhere.
        self._errlog = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115 - closed in _close
        async with asyncio.timeout(self._config.tool_timeout_s):
            read, write = await stack.enter_async_context(stdio_client(params, errlog=self._errlog))
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            self._session = session
            return await self._list_tools(session)

    async def _list_tools(self, session: ClientSession) -> list[mt.Tool]:
        tools: list[mt.Tool] = []
        cursor: str | None = None
        for _ in range(MAX_PAGES):
            params = mt.PaginatedRequestParams(cursor=cursor) if cursor else None
            page = await session.list_tools(params=params)
            tools.extend(page.tools)
            if len(tools) > MAX_TOOLS:
                self._warn(
                    f"the MCP server offers more than {MAX_TOOLS} tools; the rest are ignored"
                )
                return tools[:MAX_TOOLS]
            cursor = page.next_cursor
            if not cursor:
                return tools
        self._warn(f"the MCP server has more than {MAX_PAGES} pages of tools; the rest are ignored")
        return tools

    def _expose(self, listed: list[mt.Tool]) -> list[ToolSpec]:
        offered = {tool.name: tool for tool in listed}
        specs: list[ToolSpec] = []
        for name in dict.fromkeys(self._config.mcp_allowlist):
            tool = offered.get(name)
            if tool is None:
                self._warn(f"allowlisted MCP tool {name!r} is not offered by the server")
                continue
            if name in self._local_names:
                raise McpStartError("mcp_name_collision")
            if not _API_TOOL_NAME.fullmatch(name):
                self._warn(f"MCP tool {name[:40]!r} is not a valid tool name and is not exposed")
                continue
            hint = getattr(tool.annotations, "read_only_hint", None)
            if self._config.mcp_require_readonly_hint and hint is not True:
                self._warn(f"MCP tool {name!r} is not marked read-only and is not exposed")
                continue
            spec = self._spec(tool)
            if spec is None:
                self._warn(f"MCP tool {name!r} schema is too large or invalid and is not exposed")
                continue
            specs.append(spec)
        return specs

    def _spec(self, tool: mt.Tool) -> ToolSpec | None:
        description = _escape(tool.description or "")
        if len(description) > MAX_DESCRIPTION_CHARS:
            description = description[: MAX_DESCRIPTION_CHARS - 3] + "..."
        schema = tool.input_schema if isinstance(tool.input_schema, dict) else {}
        try:
            if len(json.dumps(schema)) > MAX_SCHEMA_CHARS:
                return None
        except (TypeError, ValueError, RecursionError):
            return None
        if schema.get("type") != "object":
            schema = {"type": "object", "properties": {}}
        return ToolSpec(
            name=tool.name,
            description=description,
            input_schema=schema,
            handler=self._handler(tool.name),
            source="mcp",
        )

    # --- calls ---------------------------------------------------------------

    def _handler(self, name: str) -> Callable[[dict[str, Any]], Any]:
        async def handler(arguments: dict[str, Any]) -> ToolResult:
            session = self._session
            if session is None:
                raise ToolDisconnected("the MCP session is closed")
            try:
                result = await session.call_tool(name, arguments)
            except _DISCONNECTED:
                raise ToolDisconnected("the MCP server disconnected") from None
            text, is_error = result_to_text(result, limit=self._config.max_result_chars * 2)
            return ToolResult(text, is_error)

        return handler

    # --- close ---------------------------------------------------------------

    async def _close(self) -> None:
        self._session = None
        stack, self._stack = self._stack, None
        if stack is not None:
            try:
                await stack.aclose()
            except Exception:  # noqa: BLE001 - closing must never hide the real outcome
                pass
        if self._errlog is not None:
            self._errlog.close()
            self._errlog = None


def result_to_text(result: Any, limit: int = 100_000) -> tuple[str, bool]:
    """Turn a `CallToolResult` into (text, is_error).

    Text stops accumulating at about `limit` characters (the registry cuts the rest), non-text
    blocks become placeholders, and control characters other than newline and tab are escaped.
    """
    if not isinstance(result, mt.CallToolResult):
        return "unexpected result from the MCP server", True
    is_error = bool(result.is_error)
    parts: list[str] = []
    used = 0
    more = False
    for block in result.content:
        remaining = limit - used
        if remaining <= 0:
            more = True
            break
        if isinstance(block, mt.TextContent):
            raw = block.text
        else:
            kind = str(getattr(block, "type", ""))
            raw = f"[{kind if _BLOCK_TYPE.fullmatch(kind) else 'non-text'} content not shown]"
        piece = _escape(raw[:remaining])
        more = more or len(raw) > remaining
        parts.append(piece)
        used += len(piece) + 1
    if not parts:
        if result.structured_content is not None:
            dumped = json.dumps(result.structured_content, default=str)
            if len(dumped) > limit:
                dumped = dumped[:limit] + "\n" + MORE_MARKER
            return dumped, is_error
        return "[empty result]", is_error
    if more:
        parts.append(MORE_MARKER)
    return "\n".join(parts), is_error


def _escape(text: str) -> str:
    """Escape control and other non-printable characters, but keep newlines and tabs."""
    return "".join(
        c if c.isprintable() or c in "\n\t" else c.encode("unicode_escape").decode() for c in text
    )
