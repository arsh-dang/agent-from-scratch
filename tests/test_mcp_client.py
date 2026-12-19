"""MCP client against tests/fake_mcp_server.py (SPEC section 6, AC15 to AC18, ADR 0002)."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import mcp.types as mt
import pytest

from agent.config import Config, load_config
from agent.mcp_client import (
    MAX_DESCRIPTION_CHARS,
    MAX_PAGES,
    MAX_TOOLS,
    McpClient,
    McpStartError,
    result_to_text,
)
from agent.tools.builtin import local_tools
from agent.tools.registry import Registry, ToolDisconnected

SERVER = str(Path(__file__).parent / "fake_mcp_server.py")


def make_config(tmp_path: Path, **overrides: Any) -> Config:
    base: dict[str, Any] = {
        "workspace": tmp_path / "ws",
        "log_dir": tmp_path / "logs",
        "mcp_command": (sys.executable, SERVER),
        "mcp_allowlist": ("echo",),
        "tool_timeout_s": 20,
    }
    base.update(overrides)
    return load_config(env={}, overrides=base)


def local_names() -> set[str]:
    return {"read_file", "list_dir", "run_python"}


class Warnings:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def __call__(self, message: str) -> None:
        self.messages.append(message)


def client(
    config: Config, env: dict[str, str] | None = None, warnings: Warnings | None = None
) -> McpClient:
    return McpClient(config, env or {}, local_names(), warnings or Warnings())


def build_registry(config: Config, mcp: McpClient, **kwargs: Any) -> Registry:
    options: dict[str, Any] = {"max_result_chars": 500, "default_timeout_s": 20}
    options.update(kwargs)
    registry = Registry(**options)
    for spec in local_tools(config):
        registry.register(spec)
    for spec in mcp.tool_specs():
        registry.register(spec)
    return registry


# --- discovery and exposure (AC15) -------------------------------------------


async def test_allowlisted_read_only_tool_is_exposed_with_its_schema(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    async with client(config) as mcp:
        specs = mcp.tool_specs()
        assert [s.name for s in specs] == ["echo"]
        assert specs[0].source == "mcp"
        assert specs[0].input_schema["type"] == "object"
        assert "text" in specs[0].input_schema["properties"]
        assert specs[0].description.startswith("Return the text")


async def test_a_tool_without_the_read_only_hint_is_not_exposed_and_warns(tmp_path: Path) -> None:
    config = make_config(tmp_path, mcp_allowlist=("echo", "write_thing", "unannotated"))
    warnings = Warnings()
    async with client(config, warnings=warnings) as mcp:
        assert [s.name for s in mcp.tool_specs()] == ["echo"]
    text = "\n".join(warnings.messages)
    assert "write_thing" in text and "unannotated" in text


async def test_hint_check_can_be_turned_off(tmp_path: Path) -> None:
    config = make_config(
        tmp_path, mcp_allowlist=("echo", "write_thing"), mcp_require_readonly_hint=False
    )
    async with client(config) as mcp:
        assert sorted(s.name for s in mcp.tool_specs()) == ["echo", "write_thing"]


async def test_an_allowlisted_name_the_server_lacks_warns(tmp_path: Path) -> None:
    config = make_config(tmp_path, mcp_allowlist=("echo", "ghost"))
    warnings = Warnings()
    async with client(config, warnings=warnings) as mcp:
        assert [s.name for s in mcp.tool_specs()] == ["echo"]
    assert any("ghost" in m for m in warnings.messages)


async def test_tools_not_in_the_allowlist_are_not_exposed(tmp_path: Path) -> None:
    config = make_config(tmp_path, mcp_allowlist=())
    async with client(config) as mcp:
        assert mcp.tool_specs() == []


async def test_a_name_the_api_would_reject_is_not_exposed_and_warns(tmp_path: Path) -> None:
    config = make_config(tmp_path, mcp_allowlist=("echo", "x" * 100))
    warnings = Warnings()
    async with client(config, warnings=warnings) as mcp:
        assert [s.name for s in mcp.tool_specs()] == ["echo"]
    assert any("not a valid tool name" in m for m in warnings.messages)


async def test_long_descriptions_are_cut(tmp_path: Path) -> None:
    config = make_config(tmp_path, mcp_allowlist=("wordy",))
    async with client(config) as mcp:
        (spec,) = mcp.tool_specs()
        assert len(spec.description) <= MAX_DESCRIPTION_CHARS
        assert spec.description.endswith("...")


async def test_a_name_that_collides_with_a_local_tool_fails_startup(tmp_path: Path) -> None:
    config = make_config(tmp_path, mcp_allowlist=("read_file",))
    with pytest.raises(McpStartError) as caught:
        async with client(config):
            pass
    assert caught.value.reason == "mcp_name_collision"


# --- calls through the registry ----------------------------------------------


async def test_a_call_goes_through_the_registry_and_returns_text(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    async with client(config) as mcp:
        registry = build_registry(config, mcp)
        outcome = await registry.execute("echo", {"text": "hi"})
        assert outcome.source == "mcp"
        assert outcome.result.is_error is False
        assert outcome.result.text == "echo:hi"


async def test_bad_arguments_are_rejected_before_the_server(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    async with client(config) as mcp:
        registry = build_registry(config, mcp)
        outcome = await registry.execute("echo", {"text": 5})
        assert outcome.result.is_error is True
        assert "invalid arguments" in outcome.result.text


async def test_a_name_outside_the_allowlist_never_reaches_the_server(tmp_path: Path) -> None:
    log = tmp_path / "calls.log"
    config = make_config(tmp_path, mcp_env=("FAKE_MCP_LOG",))
    async with client(config, env={"FAKE_MCP_LOG": str(log)}) as mcp:
        registry = build_registry(config, mcp)
        outcome = await registry.execute("write_thing", {"text": "sneaky"})
        assert outcome.result.is_error is True
        assert "unknown tool" in outcome.result.text
    assert not log.exists()


async def test_a_server_side_tool_error_is_an_error_result_and_mcp_stays_available(
    tmp_path: Path,
) -> None:
    config = make_config(tmp_path, mcp_allowlist=("echo", "fail"))
    async with client(config) as mcp:
        registry = build_registry(config, mcp)
        failed = await registry.execute("fail", {})
        assert failed.result.is_error is True
        assert (await registry.execute("echo", {"text": "again"})).result.is_error is False


async def test_a_long_result_is_truncated_by_the_registry(tmp_path: Path) -> None:
    config = make_config(tmp_path, mcp_allowlist=("big",))
    async with client(config) as mcp:
        registry = build_registry(config, mcp, max_result_chars=100)
        outcome = await registry.execute("big", {"chars": 5000})
        assert "[truncated:" in outcome.result.text
        assert len(outcome.result.text) < 200


async def test_a_non_text_block_becomes_a_placeholder(tmp_path: Path) -> None:
    config = make_config(tmp_path, mcp_allowlist=("picture",))
    async with client(config) as mcp:
        registry = build_registry(config, mcp)
        outcome = await registry.execute("picture", {})
        assert outcome.result.is_error is False
        assert "image" in outcome.result.text and "not shown" in outcome.result.text


# --- timeouts and crashes (AC17) ---------------------------------------------


async def test_a_timeout_disables_all_mcp_tools_but_local_tools_still_work(tmp_path: Path) -> None:
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws" / "a.txt").write_text("hello")
    config = make_config(tmp_path, mcp_allowlist=("echo", "slow"))
    async with client(config) as mcp:
        registry = build_registry(config, mcp, default_timeout_s=1)
        slow = await registry.execute("slow", {"seconds": 30})
        assert slow.result.is_error is True and "timed out" in slow.result.text
        after = await registry.execute("echo", {"text": "x"})
        assert after.result.is_error is True and "unavailable" in after.result.text
        local = await registry.execute("read_file", {"path": "a.txt"})
        assert local.result.is_error is False and "hello" in local.result.text


async def test_a_server_crash_mid_call_disables_mcp_and_the_run_continues(tmp_path: Path) -> None:
    config = make_config(tmp_path, mcp_allowlist=("echo", "crash"))
    async with client(config) as mcp:
        registry = build_registry(config, mcp)
        crashed = await asyncio.wait_for(registry.execute("crash", {}), timeout=20)
        assert crashed.result.is_error is True
        after = await registry.execute("echo", {"text": "x"})
        assert after.result.is_error is True and "unavailable" in after.result.text


async def test_a_call_after_the_server_died_is_an_error_not_an_exception(tmp_path: Path) -> None:
    config = make_config(tmp_path, mcp_allowlist=("echo", "crash"))
    async with client(config) as mcp:
        specs = {s.name: s for s in mcp.tool_specs()}
        registry = build_registry(config, mcp)
        await registry.execute("crash", {})
        with pytest.raises(ToolDisconnected):  # the raw handler signals the dead backend
            await asyncio.wait_for(specs["echo"].handler({"text": "x"}), timeout=20)


# --- startup failures (AC16) -------------------------------------------------


async def test_a_missing_command_is_mcp_start_failed(tmp_path: Path) -> None:
    config = make_config(tmp_path, mcp_command=("/definitely/not/a/program",))
    with pytest.raises(McpStartError) as caught:
        async with client(config):
            pass
    assert caught.value.reason == "mcp_start_failed"
    assert "/definitely" not in str(caught.value)  # no raw exception text


async def test_a_server_that_exits_immediately_is_mcp_start_failed(tmp_path: Path) -> None:
    config = make_config(tmp_path, mcp_command=(sys.executable, "-c", "raise SystemExit(3)"))
    with pytest.raises(McpStartError) as caught:
        async with client(config):
            pass
    assert caught.value.reason == "mcp_start_failed"


async def test_a_server_that_never_answers_times_out_at_startup(tmp_path: Path) -> None:
    config = make_config(
        tmp_path,
        mcp_command=(sys.executable, "-c", "import time; time.sleep(60)"),
        tool_timeout_s=1,
    )
    with pytest.raises(McpStartError) as caught:
        async with client(config):
            pass
    assert caught.value.reason == "mcp_start_failed"


async def test_no_command_configured_is_mcp_start_failed(tmp_path: Path) -> None:
    config = make_config(tmp_path, mcp_command=())
    with pytest.raises(McpStartError) as caught:
        async with client(config):
            pass
    assert caught.value.reason == "mcp_start_failed"


# --- environment (AC18) ------------------------------------------------------


async def test_only_listed_variables_and_the_sdk_safe_defaults_reach_the_server(
    tmp_path: Path,
) -> None:
    config = make_config(tmp_path, mcp_allowlist=("env_names",), mcp_env=("GITHUB_TOKEN",))
    env = {
        "ANTHROPIC_API_KEY": "sk-ant-never",
        "GITHUB_TOKEN": "ghp_listed",
        "UNLISTED_SECRET": "nope",
        "PATH": "/usr/bin:/bin",
    }
    async with client(config, env=env) as mcp:
        registry = build_registry(config, mcp)
        outcome = await registry.execute("env_names", {})
    names = set(outcome.result.text.split(","))
    assert "GITHUB_TOKEN" in names
    assert "ANTHROPIC_API_KEY" not in names
    assert "UNLISTED_SECRET" not in names


async def test_a_listed_variable_missing_from_the_environment_is_just_absent(
    tmp_path: Path,
) -> None:
    config = make_config(tmp_path, mcp_allowlist=("env_names",), mcp_env=("GITHUB_TOKEN",))
    async with client(config, env={}) as mcp:
        registry = build_registry(config, mcp)
        outcome = await registry.execute("env_names", {})
    assert "GITHUB_TOKEN" not in outcome.result.text.split(",")


# --- result conversion -------------------------------------------------------


def test_text_blocks_are_joined_and_other_blocks_become_placeholders() -> None:
    result = mt.CallToolResult(
        content=[
            mt.TextContent(type="text", text="one"),
            mt.ImageContent(type="image", data="AAAA", mime_type="image/png"),
            mt.TextContent(type="text", text="two"),
        ]
    )
    text, is_error = result_to_text(result)
    assert text == "one\n[image content not shown]\ntwo"
    assert is_error is False


def test_is_error_is_carried_over() -> None:
    result = mt.CallToolResult(content=[mt.TextContent(type="text", text="bad")], is_error=True)
    assert result_to_text(result) == ("bad", True)


def test_structured_content_is_used_when_there_are_no_blocks() -> None:
    result = mt.CallToolResult(content=[], structured_content={"a": 1})
    text, _ = result_to_text(result)
    assert text == '{"a": 1}'


def test_an_empty_result_has_a_visible_placeholder() -> None:
    assert result_to_text(mt.CallToolResult(content=[])) == ("[empty result]", False)


def test_an_unexpected_result_object_is_an_error_not_a_crash() -> None:
    text, is_error = result_to_text(SimpleNamespace())  # type: ignore[arg-type]
    assert is_error is True and "unexpected" in text


# --- review round: untrusted server input ------------------------------------


async def test_a_huge_input_schema_is_not_exposed_and_warns(tmp_path: Path) -> None:
    config = make_config(
        tmp_path, mcp_allowlist=("echo", "huge_schema"), mcp_env=("FAKE_MCP_HUGE_SCHEMA",)
    )
    warnings = Warnings()
    async with client(config, env={"FAKE_MCP_HUGE_SCHEMA": "1"}, warnings=warnings) as mcp:
        assert [s.name for s in mcp.tool_specs()] == ["echo"]
    assert any("schema is too large" in m for m in warnings.messages)


async def test_control_characters_in_a_description_are_escaped_but_newlines_stay(
    tmp_path: Path,
) -> None:
    config = make_config(tmp_path, mcp_allowlist=("messy_description",))
    async with client(config) as mcp:
        (spec,) = mcp.tool_specs()
    assert "\x1b" not in spec.description
    assert "\\x1b" in spec.description
    assert "line one\nline two" in spec.description


async def test_control_characters_in_a_result_are_escaped(tmp_path: Path) -> None:
    config = make_config(tmp_path, mcp_allowlist=("escapes",))
    async with client(config) as mcp:
        registry = build_registry(config, mcp)
        text = (await registry.execute("escapes", {})).result.text
    assert "\x1b" not in text and "\x07" not in text
    assert "\\x1b[31mtext" in text
    assert "line two\ttab" in text


async def test_the_tool_list_is_capped(tmp_path: Path) -> None:
    allow = tuple(f"bulk_{i}" for i in range(MAX_TOOLS + 5))
    config = make_config(tmp_path, mcp_allowlist=allow, mcp_env=("FAKE_MCP_MANY_TOOLS",))
    warnings = Warnings()
    async with client(
        config, env={"FAKE_MCP_MANY_TOOLS": str(MAX_TOOLS + 5)}, warnings=warnings
    ) as mcp:
        assert len(mcp.tool_specs()) <= MAX_TOOLS
    assert any("more than" in m for m in warnings.messages)


def test_result_text_stops_accumulating_at_the_limit() -> None:
    blocks = [mt.TextContent(type="text", text="y" * 1000) for _ in range(1000)]
    text, _ = result_to_text(mt.CallToolResult(content=blocks), limit=2500)
    assert 2500 <= len(text) < 4000
    assert text.endswith("[more content not shown]")


def test_structured_content_is_capped_too() -> None:
    result = mt.CallToolResult(content=[], structured_content={"k": "z" * 100_000})
    text, _ = result_to_text(result, limit=500)
    assert len(text) < 700


async def test_server_stderr_is_discarded(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    config = make_config(tmp_path, mcp_allowlist=("noisy",))
    async with client(config) as mcp:
        registry = build_registry(config, mcp)
        outcome = await registry.execute("noisy", {})
    assert outcome.result.text == "noisy"
    captured = capfd.readouterr()
    assert "SERVER-STDERR-MARKER" not in captured.err + captured.out


async def test_the_api_key_in_the_real_process_environment_never_reaches_the_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-in-the-real-environ")
    monkeypatch.setenv("SOME_OTHER_SECRET", "nope")
    config = make_config(tmp_path, mcp_allowlist=("env_names",))
    async with client(config, env=dict(__import__("os").environ)) as mcp:
        registry = build_registry(config, mcp)
        names = set((await registry.execute("env_names", {})).result.text.split(","))
    assert "ANTHROPIC_API_KEY" not in names and "SOME_OTHER_SECRET" not in names
    assert {"PATH", "HOME"} <= names  # the SDK's safe defaults are there


class PagingSession:
    """A stub session whose list_tools never stops paginating."""

    def __init__(self) -> None:
        self.calls = 0

    async def list_tools(self, *, params: Any = None) -> mt.ListToolsResult:
        self.calls += 1
        tool = mt.Tool(name=f"t{self.calls}", input_schema={"type": "object"})
        return mt.ListToolsResult(tools=[tool], next_cursor=f"c{self.calls}")


async def test_pagination_is_capped_and_warns(tmp_path: Path) -> None:
    warnings = Warnings()
    mcp = McpClient(make_config(tmp_path), {}, local_names(), warnings)
    session = PagingSession()
    tools = await mcp._list_tools(session)  # type: ignore[arg-type]  # noqa: SLF001
    assert session.calls == MAX_PAGES and len(tools) == MAX_PAGES
    assert any("pages" in m for m in warnings.messages)


async def test_non_exception_base_exceptions_are_not_start_failures(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    mcp = client(config)

    async def boom(stack: Any) -> None:
        raise SystemExit(7)

    mcp._connect = boom  # type: ignore[method-assign,assignment]  # noqa: SLF001
    with pytest.raises(SystemExit):
        await mcp.__aenter__()
