"""API client: request building, retries, backoff (SPEC sections 5 and 7, AC7 to AC9)."""

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2 as httpx
import pytest

from agent.config import Config, ConfigError, load_config
from agent.llm import (
    ApiError,
    AttemptRecord,
    LLMClient,
    backoff_delay,
    build_request,
    make_client,
    make_llm,
)
from agent.pricing import Usage

REQUEST = httpx.Request("POST", "https://api.anthropic.com/v1/messages")


def status_error(status: int, headers: dict[str, str] | None = None, body: str = "") -> Exception:
    response = httpx.Response(status, headers=headers or {}, request=REQUEST, text=body)
    return anthropic.APIStatusError(f"boom {status}", response=response, body=None)


def ok_message(**usage: int | None) -> Any:
    fields = {
        "input_tokens": 10,
        "output_tokens": 5,
        "cache_creation_input_tokens": None,
        "cache_read_input_tokens": None,
    }
    fields.update(usage)
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text="hi")],
        stop_reason="end_turn",
        stop_details=None,
        usage=SimpleNamespace(**fields),
    )


class FakeMessages:
    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class Harness:
    """An LLMClient wired to fakes: no network, no real sleeping, no randomness."""

    def __init__(self, outcomes: list[Any], rand: Callable[[float, float], float] | None = None):
        self.messages = FakeMessages(outcomes)
        self.sleeps: list[float] = []
        self.records: list[AttemptRecord] = []

        async def sleep(seconds: float) -> None:
            self.sleeps.append(seconds)

        self.client = LLMClient(
            SimpleNamespace(messages=self.messages),
            sleep=sleep,
            rand=rand or (lambda low, high: high),  # worst case: always the upper bound
            clock=lambda: 0.0,
            on_attempt=self.records.append,
        )

    async def call(self, config: Config) -> Any:
        return await self.client.create_message(config, system="sys", tools=[], messages=[])


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return load_config(env={}, overrides={"workspace": tmp_path})


# --- request building (AC7) --------------------------------------------------


def test_request_has_expected_fields(config: Config) -> None:
    tools = [{"name": "t", "description": "d", "input_schema": {"type": "object"}}]
    messages = [{"role": "user", "content": "go"}]
    request = build_request(config, system="sys", tools=tools, messages=messages)
    assert request["model"] == "claude-sonnet-5-5"
    assert request["max_tokens"] == 4096
    assert request["system"] == "sys"
    assert request["tools"] == tools
    assert request["messages"] == messages
    assert request["output_config"] == {"effort": "medium"}


def test_request_never_contains_forbidden_fields(config: Config) -> None:
    request = build_request(config, system="s", tools=[{"name": "t"}], messages=[])
    for forbidden in ("temperature", "top_p", "top_k", "tool_choice", "budget_tokens"):
        assert forbidden not in request
    assert request.get("thinking") != {"type": "disabled"}


def test_sonnet_gets_between_tools_and_haiku_omits_thinking(tmp_path: Path) -> None:
    sonnet = load_config(env={}, overrides={"workspace": tmp_path})
    haiku = load_config(env={"AGENT_MODEL": "claude-haiku-5-5"}, overrides={"workspace": tmp_path})
    assert build_request(sonnet, "s", [], [])["thinking"] == {"type": "between_tools"}
    assert "thinking" not in build_request(haiku, "s", [], [])


def test_empty_tools_are_omitted(config: Config) -> None:
    assert "tools" not in build_request(config, "s", [], [])


# --- success and usage -------------------------------------------------------


async def test_success_returns_content_stop_reason_and_usage(config: Config) -> None:
    harness = Harness([ok_message(cache_read_input_tokens=7)])
    result = await harness.call(config)
    assert result.stop_reason == "end_turn"
    assert result.content[0].text == "hi"
    assert result.usage == Usage(
        input_tokens=10, output_tokens=5, cache_creation_input_tokens=0, cache_read_input_tokens=7
    )
    assert [r.error for r in harness.records] == [None]
    assert harness.records[0].attempt == 1
    assert harness.sleeps == []


async def test_request_kwargs_reach_the_sdk(config: Config) -> None:
    harness = Harness([ok_message()])
    await harness.call(config)
    sent = harness.messages.calls[0]
    assert sent["model"] == "claude-sonnet-5-5"
    assert "temperature" not in sent


# --- retries (AC8, AC9) ------------------------------------------------------


async def test_429_twice_then_success_logs_each_attempt(config: Config) -> None:
    harness = Harness([status_error(429), status_error(429), ok_message()])
    result = await harness.call(config)
    assert result.stop_reason == "end_turn"
    assert len(harness.messages.calls) == 3
    assert [r.attempt for r in harness.records] == [1, 2, 3]
    assert [r.status for r in harness.records] == [429, 429, None]
    assert [r.error is not None for r in harness.records] == [True, True, False]
    assert harness.sleeps == [1.0, 2.0]  # upper bounds of 2^(n-1) with the worst-case rand


@pytest.mark.parametrize("status", [408, 409, 429, 500, 502, 503, 504, 520, 529])
async def test_retryable_statuses_are_retried(config: Config, status: int) -> None:
    harness = Harness([status_error(status), ok_message()])
    await harness.call(config)
    assert len(harness.messages.calls) == 2


@pytest.mark.parametrize("status", [400, 401, 403, 404, 413, 422])
async def test_other_client_errors_are_not_retried(config: Config, status: int) -> None:
    harness = Harness([status_error(status), ok_message()])
    with pytest.raises(ApiError) as info:
        await harness.call(config)
    assert info.value.reason == f"http_{status}"
    assert len(harness.messages.calls) == 1
    assert harness.sleeps == []
    assert len(harness.records) == 1


async def test_connection_and_timeout_errors_are_retried(config: Config) -> None:
    harness = Harness(
        [
            anthropic.APIConnectionError(request=REQUEST),
            anthropic.APITimeoutError(request=REQUEST),
            ok_message(),
        ]
    )
    await harness.call(config)
    assert len(harness.messages.calls) == 3


async def test_gives_up_after_five_attempts(config: Config) -> None:
    harness = Harness([status_error(500) for _ in range(5)])
    with pytest.raises(ApiError) as info:
        await harness.call(config)
    assert info.value.reason == "retries_exhausted"
    assert len(harness.messages.calls) == 5
    assert harness.sleeps == [1.0, 2.0, 4.0, 8.0]  # no sleep after the last attempt
    assert len(harness.records) == 5


async def test_retry_after_is_a_minimum_wait(config: Config) -> None:
    harness = Harness(
        [status_error(429, {"retry-after": "20"}), ok_message()], rand=lambda a, b: 0.0
    )
    await harness.call(config)
    assert harness.sleeps == [20.0]


async def test_retry_after_over_60_ends_the_run_without_sleeping(config: Config) -> None:
    harness = Harness([status_error(429, {"retry-after": "90"}), ok_message()])
    with pytest.raises(ApiError) as info:
        await harness.call(config)
    assert info.value.reason == "retry_after_too_long"
    assert harness.sleeps == []
    assert len(harness.messages.calls) == 1


async def test_bad_retry_after_header_is_ignored(config: Config) -> None:
    harness = Harness([status_error(429, {"retry-after": "soon"}), ok_message()])
    await harness.call(config)
    assert harness.sleeps == [1.0]


async def test_context_too_long_has_its_own_reason(config: Config) -> None:
    body = '{"error": {"type": "invalid_request_error", "message": "prompt is too long: 300000"}}'
    harness = Harness([status_error(400, body=body)])
    with pytest.raises(ApiError) as info:
        await harness.call(config)
    assert info.value.reason == "context_too_long"


async def test_unexpected_exceptions_propagate_unretried(config: Config) -> None:
    harness = Harness([ValueError("bug")])
    with pytest.raises(ValueError, match="bug"):
        await harness.call(config)
    assert len(harness.messages.calls) == 1


def test_backoff_bounds() -> None:
    assert backoff_delay(1, retry_after=0, rand=lambda a, b: b) == 1
    assert backoff_delay(4, retry_after=0, rand=lambda a, b: b) == 8
    assert backoff_delay(10, retry_after=0, rand=lambda a, b: b) == 30  # capped
    assert backoff_delay(3, retry_after=0, rand=lambda a, b: a) == 0
    assert backoff_delay(3, retry_after=12, rand=lambda a, b: a) == 12


async def test_attempt_records_never_contain_response_text(config: Config) -> None:
    secret = "sk-ant-echoed-in-error-body"
    harness = Harness([status_error(500, body=secret), ok_message()])
    await harness.call(config)
    assert secret not in repr(harness.records)


# --- client factory ----------------------------------------------------------


def test_make_client_requires_an_api_key(config: Config) -> None:
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY"):
        make_client(config, env={})


def test_make_client_error_and_repr_do_not_expose_the_key(config: Config) -> None:
    client = make_client(config, env={"ANTHROPIC_API_KEY": "sk-ant-test-key"})
    assert "sk-ant-test-key" not in repr(client)


# --- security review follow-ups ----------------------------------------------


async def test_slow_response_hits_a_wall_clock_deadline_and_is_retried(tmp_path: Path) -> None:
    import asyncio

    config = load_config(env={}, overrides={"workspace": tmp_path, "api_timeout_s": 0.05})

    class Hanging:
        calls = 0

        async def create(self, **kwargs: Any) -> Any:
            Hanging.calls += 1
            if Hanging.calls == 1:
                await asyncio.sleep(5)  # trickling server: never finishes inside the deadline
            return ok_message()

    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    records: list[AttemptRecord] = []
    client = LLMClient(
        SimpleNamespace(messages=Hanging()),
        sleep=sleep,
        rand=lambda a, b: b,
        on_attempt=records.append,
    )
    result = await client.create_message(config, "s", [], [])
    assert result.stop_reason == "end_turn"
    assert Hanging.calls == 2
    assert records[0].error == "TimeoutError"
    assert sleeps == [1.0]


async def test_api_error_does_not_chain_the_sdk_exception(config: Config) -> None:
    key = "sk-ant-in-request-headers"
    headers = {"x-api-key": key}
    response = httpx.Response(
        401, request=httpx.Request("POST", "https://api.anthropic.com", headers=headers)
    )
    error = anthropic.APIStatusError(f"auth failed for {key}", response=response, body=None)
    harness = Harness([error])
    with pytest.raises(ApiError) as info:
        await harness.call(config)
    assert info.value.__cause__ is None
    assert info.value.__suppress_context__ is True
    assert key not in str(info.value)
    assert key not in repr(harness.records)


def test_make_client_turns_sdk_retries_off_and_sets_the_timeout(config: Config) -> None:
    client = make_client(config, env={"ANTHROPIC_API_KEY": "sk-ant-test-key"})
    assert client.max_retries == 0
    assert client.timeout == config.api_timeout_s


async def test_attempt_error_label_is_the_class_name_only(config: Config) -> None:
    harness = Harness([status_error(429), ok_message()])
    await harness.call(config)
    assert harness.records[0].error == "APIStatusError"
    assert harness.records[0].status == 429


async def test_per_call_on_attempt_receives_every_attempt(config: Config) -> None:
    harness = Harness([status_error(500), ok_message()])
    seen: list[AttemptRecord] = []
    await harness.client.create_message(config, "s", [], [], on_attempt=seen.append)
    assert [(r.attempt, r.status) for r in seen] == [(1, 500), (2, None)]
    assert [r.attempt for r in harness.records] == [1, 2]  # the constructor callback still fires


def test_make_llm_needs_the_api_key_and_returns_an_llm_client(config: Config) -> None:
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY"):
        make_llm(config, {})
    assert isinstance(make_llm(config, {"ANTHROPIC_API_KEY": "sk-test"}), LLMClient)
