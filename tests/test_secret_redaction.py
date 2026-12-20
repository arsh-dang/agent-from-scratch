"""The registry never passes a secret to a tool or back to the model (SPEC section 6, AC24)."""

from typing import Any

from agent.tools.registry import Registry, ToolSpec
from agent.tools.result import ToolResult

SECRET = "sk-ant-api03-abcdefghijklmnop"
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
    "additionalProperties": False,
}


def make(secrets: list[str], seen: list[str] | None = None, reply: str | None = None) -> Registry:
    async def handler(args: dict[str, Any]) -> ToolResult:
        if seen is not None:
            seen.append(args["text"])
        return ToolResult(reply if reply is not None else f"echo:{args['text']}")

    registry = Registry(max_result_chars=1000, default_timeout_s=5, secrets=secrets)
    registry.register(ToolSpec("echo", "Echo. Use when testing.", SCHEMA, handler))
    return registry


async def test_a_secret_in_a_result_is_replaced() -> None:
    outcome = await make([SECRET], reply=f"the key is {SECRET}!").execute("echo", {"text": "x"})
    assert SECRET not in outcome.result.text
    assert "[REDACTED]" in outcome.result.text and "the key is" in outcome.result.text


async def test_a_secret_in_arguments_stops_the_call_before_the_tool_runs() -> None:
    seen: list[str] = []
    outcome = await make([SECRET], seen).execute("echo", {"text": f"search {SECRET}"})
    assert seen == []
    assert outcome.result.is_error is True
    assert SECRET not in outcome.result.text and "secret" in outcome.result.text


async def test_a_secret_split_across_a_json_escape_is_still_caught() -> None:
    seen: list[str] = []
    registry = make([SECRET], seen)
    outcome = await registry.execute("echo", {"text": SECRET.replace("-", "\u002d")})
    assert seen == [] and outcome.result.is_error is True


async def test_many_secrets_and_repeats_are_all_replaced() -> None:
    other = "ghp_0123456789abcdefghij"
    reply = f"{SECRET} {other} {SECRET}"
    outcome = await make([SECRET, other], reply=reply).execute("echo", {"text": "x"})
    assert SECRET not in outcome.result.text and other not in outcome.result.text
    assert outcome.result.text.count("[REDACTED]") == 3


async def test_short_or_empty_secrets_are_ignored() -> None:
    outcome = await make(["", "abc"], reply="abc abc").execute("echo", {"text": "abc"})
    assert outcome.result.text == "abc abc" and outcome.result.is_error is False


async def test_a_secret_in_an_error_result_is_replaced_too() -> None:
    async def failing(args: dict[str, Any]) -> ToolResult:
        raise RuntimeError(f"bad {SECRET}")

    registry = Registry(max_result_chars=1000, default_timeout_s=5, secrets=[SECRET])
    registry.register(ToolSpec("boom", "Boom. Use when testing.", SCHEMA, failing))
    outcome = await registry.execute("boom", {"text": "x"})
    assert SECRET not in outcome.result.text and outcome.result.is_error is True


async def test_without_secrets_nothing_changes() -> None:
    outcome = await make([]).execute("echo", {"text": "hello"})
    assert outcome.result.text == "echo:hello"


async def test_a_secret_in_an_mcp_source_result_is_replaced_too() -> None:
    async def handler(args: dict[str, Any]) -> ToolResult:
        return ToolResult(f"remote says {SECRET}")

    registry = Registry(max_result_chars=1000, default_timeout_s=5, secrets=[SECRET])
    registry.register(
        ToolSpec("remote", "Remote. Use when testing.", SCHEMA, handler, source="mcp")
    )
    outcome = await registry.execute("remote", {"text": "x"})
    assert SECRET not in outcome.result.text and "[REDACTED]" in outcome.result.text
