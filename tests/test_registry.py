"""Tool registry: lookup, validation, timeout, truncation, errors (SPEC sections 6 and 7)."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from agent.config import Config, load_config
from agent.tools.builtin import local_tools
from agent.tools.registry import Registry, ToolDisconnected, ToolRegistryError, ToolSpec
from agent.tools.result import ToolResult

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
    "additionalProperties": False,
}


def spec(name: str = "echo", handler: Any = None, **kwargs: Any) -> ToolSpec:
    async def default(args: dict[str, Any]) -> ToolResult:
        return ToolResult(f"echo:{args['text']}")

    return ToolSpec(
        name=name,
        description=f"Tool {name}. Use when testing.",
        input_schema=SCHEMA,
        handler=handler or default,
        **kwargs,
    )


def registry(**kwargs: Any) -> Registry:
    options: dict[str, Any] = {"max_result_chars": 100, "default_timeout_s": 5}
    options.update(kwargs)
    return Registry(**options)


# --- definitions and lookup --------------------------------------------------


def test_definitions_match_the_anthropic_tool_format() -> None:
    reg = registry()
    reg.register(spec("a"))
    reg.register(spec("b"))
    defs = reg.definitions()
    assert [d["name"] for d in defs] == ["a", "b"]
    assert set(defs[0]) == {"name", "description", "input_schema"}
    assert defs[0]["input_schema"] == SCHEMA


def test_duplicate_names_are_a_startup_error() -> None:
    reg = registry()
    reg.register(spec("a"))
    with pytest.raises(ToolRegistryError, match="a"):
        reg.register(spec("a"))


async def test_unknown_tool_lists_valid_names() -> None:
    reg = registry()
    reg.register(spec("alpha"))
    outcome = await reg.execute("nope", {})
    assert outcome.result.is_error is True
    assert "alpha" in outcome.result.text
    assert "nope" in outcome.result.text


# --- execution ---------------------------------------------------------------


async def test_successful_call_returns_result_and_log_fields() -> None:
    reg = registry()
    reg.register(spec("echo", source="local"))
    outcome = await reg.execute("echo", {"text": "hi"})
    assert outcome.result == ToolResult("echo:hi")
    assert outcome.name == "echo"
    assert outcome.source == "local"
    assert outcome.result_chars == len("echo:hi")
    assert outcome.duration_ms >= 0


@pytest.mark.parametrize(
    "args",
    [{}, {"text": 5}, {"text": "x", "extra": 1}, "text=hi", None],
)
async def test_invalid_arguments_never_reach_the_handler(args: Any) -> None:
    called = False

    async def handler(a: dict[str, Any]) -> ToolResult:
        nonlocal called
        called = True
        return ToolResult("ran")

    reg = registry()
    reg.register(spec("echo", handler=handler))
    outcome = await reg.execute("echo", args)
    assert outcome.result.is_error is True
    assert "invalid arguments" in outcome.result.text
    assert called is False


async def test_handler_exception_returns_type_and_message_without_traceback() -> None:
    async def boom(args: dict[str, Any]) -> ToolResult:
        raise ValueError("bad thing")

    reg = registry()
    reg.register(spec("echo", handler=boom))
    outcome = await reg.execute("echo", {"text": "x"})
    assert outcome.result.is_error is True
    assert "ValueError" in outcome.result.text
    assert "bad thing" in outcome.result.text
    assert "Traceback" not in outcome.result.text


async def test_long_exception_messages_are_cut() -> None:
    async def boom(args: dict[str, Any]) -> ToolResult:
        raise RuntimeError("x" * 5000)

    reg = registry()
    reg.register(spec("echo", handler=boom))
    outcome = await reg.execute("echo", {"text": "x"})
    assert len(outcome.result.text) < 400


async def test_timeout_returns_an_error_result() -> None:
    async def slow(args: dict[str, Any]) -> ToolResult:
        await asyncio.sleep(5)
        return ToolResult("never")

    reg = registry(default_timeout_s=0.05)
    reg.register(spec("echo", handler=slow))
    outcome = await reg.execute("echo", {"text": "x"})
    assert outcome.result.is_error is True
    assert "timed out after 0.05 s" in outcome.result.text


async def test_per_tool_timeout_overrides_the_default() -> None:
    async def slow(args: dict[str, Any]) -> ToolResult:
        await asyncio.sleep(0.2)
        return ToolResult("done")

    reg = registry(default_timeout_s=0.05)
    reg.register(spec("echo", handler=slow, timeout_s=2))
    outcome = await reg.execute("echo", {"text": "x"})
    assert outcome.result == ToolResult("done")


async def test_cancellation_is_not_swallowed() -> None:
    started = asyncio.Event()

    async def hang(args: dict[str, Any]) -> ToolResult:
        started.set()
        await asyncio.sleep(60)
        return ToolResult("never")

    reg = registry(default_timeout_s=30)
    reg.register(spec("echo", handler=hang))
    task = asyncio.create_task(reg.execute("echo", {"text": "x"}))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


# --- truncation --------------------------------------------------------------


async def test_oversized_result_is_truncated_with_the_marker() -> None:
    async def big(args: dict[str, Any]) -> ToolResult:
        return ToolResult("x" * 1000)

    reg = registry(max_result_chars=100)
    reg.register(spec("echo", handler=big))
    outcome = await reg.execute("echo", {"text": "x"})
    assert outcome.result.text.startswith("x" * 100 + "\n[truncated: 900 chars omitted]")
    assert outcome.result_chars == len(outcome.result.text)


async def test_result_already_truncated_by_the_tool_is_not_truncated_twice() -> None:
    already = "x" * 100 + "\n[truncated: 50 chars omitted]"

    async def tool(args: dict[str, Any]) -> ToolResult:
        return ToolResult(already)

    reg = registry(max_result_chars=100)
    reg.register(spec("echo", handler=tool))
    outcome = await reg.execute("echo", {"text": "x"})
    assert outcome.result.text == already


async def test_error_results_are_truncated_too_and_keep_their_flag() -> None:
    async def tool(args: dict[str, Any]) -> ToolResult:
        return ToolResult("e" * 1000, is_error=True)

    reg = registry(max_result_chars=100)
    reg.register(spec("echo", handler=tool))
    outcome = await reg.execute("echo", {"text": "x"})
    assert outcome.result.is_error is True
    assert "[truncated:" in outcome.result.text


# --- availability (ADR 0002) -------------------------------------------------


async def test_mark_unavailable_blocks_calls_but_keeps_definitions() -> None:
    reg = registry()
    reg.register(spec("m1", source="mcp"))
    reg.register(spec("l1", source="local"))
    reg.mark_unavailable("mcp", "server crashed")
    blocked = await reg.execute("m1", {"text": "x"})
    assert blocked.result.is_error is True
    assert "unavailable" in blocked.result.text and "server crashed" in blocked.result.text
    assert (await reg.execute("l1", {"text": "x"})).result.is_error is False
    assert [d["name"] for d in reg.definitions()] == ["m1", "l1"]  # list stays stable


async def test_an_mcp_timeout_disables_all_mcp_tools_for_the_run() -> None:
    async def slow(args: dict[str, Any]) -> ToolResult:
        await asyncio.sleep(5)
        return ToolResult("never")

    reg = registry(default_timeout_s=0.05)
    reg.register(spec("m1", handler=slow, source="mcp"))
    reg.register(spec("m2", source="mcp"))
    first = await reg.execute("m1", {"text": "x"})
    assert "timed out" in first.result.text
    second = await reg.execute("m2", {"text": "x"})
    assert second.result.is_error is True
    assert "unavailable" in second.result.text


async def test_a_local_timeout_does_not_disable_anything() -> None:
    async def slow(args: dict[str, Any]) -> ToolResult:
        await asyncio.sleep(5)
        return ToolResult("never")

    reg = registry(default_timeout_s=0.05)
    reg.register(spec("slow", handler=slow, source="local"))
    reg.register(spec("ok", source="local"))
    await reg.execute("slow", {"text": "x"})
    assert (await reg.execute("ok", {"text": "x"})).result.is_error is False


# --- the built-in local tools -----------------------------------------------


@pytest.fixture
def config(tmp_path: Path) -> Config:
    ws = tmp_path / "ws"
    ws.mkdir()
    return load_config(env={}, overrides={"workspace": ws})


def local_registry(config: Config) -> Registry:
    reg = Registry(config.max_result_chars, config.tool_timeout_s)
    for tool in local_tools(config):
        reg.register(tool)
    return reg


def test_builtin_tools_are_registered_with_useful_descriptions(config: Config) -> None:
    defs = {d["name"]: d for d in local_registry(config).definitions()}
    assert set(defs) == {"read_file", "list_dir", "run_python"}
    for definition in defs.values():
        assert len(definition["description"]) > 40
        assert "workspace" in definition["description"].lower()


async def test_builtin_read_and_list_round_trip(config: Config) -> None:
    (config.workspace / "a.txt").write_text("hello")
    reg = local_registry(config)
    assert (await reg.execute("read_file", {"path": "a.txt"})).result.text == "hello"
    assert "a.txt\tfile\t5" in (await reg.execute("list_dir", {})).result.text


async def test_builtin_path_escape_is_an_error(config: Config) -> None:
    reg = local_registry(config)
    outcome = await reg.execute("read_file", {"path": "../../etc/passwd"})
    assert outcome.result.is_error is True
    assert outcome.source == "local"


async def test_builtin_run_python_executes_in_the_workspace(config: Config) -> None:
    reg = local_registry(config)
    outcome = await reg.execute("run_python", {"code": "open('o.txt','w').write('x'); print(6*7)"})
    assert outcome.result.is_error is False
    assert "42" in outcome.result.text
    assert (config.workspace / "o.txt").read_text() == "x"


async def test_builtin_run_python_gets_a_longer_registry_timeout_than_its_own(
    config: Config,
) -> None:
    run_python = next(t for t in local_tools(config) if t.name == "run_python")
    assert run_python.timeout_s is not None
    assert run_python.timeout_s > config.python_timeout_s


async def test_builtin_rejects_unknown_arguments(config: Config) -> None:
    reg = local_registry(config)
    outcome = await reg.execute("read_file", {"path": "a", "mode": "w"})
    assert outcome.result.is_error is True
    assert "invalid arguments" in outcome.result.text


# --- execute never raises ----------------------------------------------------


async def test_malformed_schema_returns_an_error_result_not_an_exception() -> None:
    bad = ToolSpec(
        name="bad",
        description="Tool with a broken schema.",
        input_schema={"type": "object", "properties": 5},
        handler=lambda args: asyncio.sleep(0, ToolResult("x")),  # type: ignore[arg-type, return-value]
    )
    reg = registry()
    reg.register(bad)
    outcome = await reg.execute("bad", {"a": 1})
    assert outcome.result.is_error is True
    assert "schema" in outcome.result.text


@pytest.mark.parametrize("returned", [None, "plain text", 42, {"text": "x"}])
async def test_handler_returning_a_non_result_is_an_error(returned: Any) -> None:
    async def wrong(args: dict[str, Any]) -> Any:
        return returned

    reg = registry()
    reg.register(spec("echo", handler=wrong))
    outcome = await reg.execute("echo", {"text": "x"})
    assert outcome.result.is_error is True
    assert "invalid result" in outcome.result.text


async def test_a_timeout_raised_inside_the_handler_is_not_the_registry_timeout() -> None:
    async def inner_timeout(args: dict[str, Any]) -> ToolResult:
        raise TimeoutError("upstream gave up")

    reg = registry(default_timeout_s=30)
    reg.register(spec("m1", handler=inner_timeout, source="mcp"))
    reg.register(spec("m2", source="mcp"))
    outcome = await reg.execute("m1", {"text": "x"})
    assert outcome.result.is_error is True
    assert "TimeoutError" in outcome.result.text
    assert "timed out after" not in outcome.result.text
    assert (await reg.execute("m2", {"text": "x"})).result.is_error is False  # not disabled


# --- review round 2 ----------------------------------------------------------


async def test_run_python_with_both_streams_at_the_cap_keeps_stderr(config: Config) -> None:
    reg = local_registry(config)
    cap = config.max_result_chars
    code = (
        "import sys\n"
        f"sys.stdout.write('o' * {cap + 100})\n"
        f"sys.stderr.write('e' * {cap + 100})\n"
        "raise SystemExit(1)\n"
    )
    outcome = await reg.execute("run_python", {"code": code})
    assert outcome.result.is_error is True
    assert "--- stderr ---" in outcome.result.text
    assert outcome.result.text.count("[truncated:") == 2  # once per stream, never re-cut


async def test_unknown_tool_reports_source_unknown() -> None:
    outcome = await registry().execute("nope", {})
    assert outcome.source == "unknown"


async def test_tool_disconnected_disables_the_mcp_source() -> None:
    async def crashed(args: dict[str, Any]) -> ToolResult:
        raise ToolDisconnected("server exited")

    reg = registry()
    reg.register(spec("m1", handler=crashed, source="mcp"))
    reg.register(spec("m2", source="mcp"))
    first = await reg.execute("m1", {"text": "x"})
    assert first.result.is_error is True
    second = await reg.execute("m2", {"text": "x"})
    assert "unavailable" in second.result.text and "server exited" in second.result.text


@pytest.mark.parametrize("name", [None, 5, ["a"], {"a": 1}])
async def test_non_string_tool_name_is_an_error_not_an_exception(name: Any) -> None:
    outcome = await registry().execute(name, {})
    assert outcome.result.is_error is True
    assert isinstance(outcome.name, str)


async def test_logged_tool_name_is_cut_to_100_chars() -> None:
    outcome = await registry().execute("n" * 5000, {})
    assert len(outcome.name) <= 100


async def test_the_sandboxed_flag_survives_the_registry() -> None:
    async def handler(args: dict[str, Any]) -> ToolResult:
        return ToolResult("ok", False, False)

    reg = registry()
    reg.register(spec(handler=handler))
    outcome = await reg.execute("echo", {"text": "x"})
    assert outcome.result.sandboxed is False
