"""The one place that talks to the Messages API (ARCHITECTURE: `llm`).

It builds requests that follow the Sonnet 5.5 rules in SPEC section 5, and wraps every call in
the retry layer from SPEC section 7. The SDK's own retries are turned off, so each attempt is
visible to the logger.
"""

import asyncio
import math
import os
import random
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, cast

import anthropic
from anthropic.lib.credentials import default_credentials

from agent.config import Config, ConfigError
from agent.pricing import Usage

MAX_ATTEMPTS = 5
BACKOFF_CAP_S = 30.0
MAX_RETRY_AFTER_S = 60.0
RETRYABLE_STATUSES = frozenset({408, 409, 429})
CONTEXT_TOO_LONG_MARKERS = ("prompt is too long", "context window", "too many tokens")


class ApiError(Exception):
    """The API call failed for good. `reason` becomes the run's `reason` field."""

    def __init__(self, reason: str, *, status: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status


@dataclass(frozen=True)
class AttemptRecord:
    """One API attempt, for the `api_call` log record. Holds no response text on purpose."""

    attempt: int
    latency_ms: float
    status: int | None = None
    error: str | None = None
    delay_s: float | None = None


@dataclass(frozen=True)
class ApiResponse:
    content: list[Any]  # append to `messages` unchanged
    stop_reason: str | None
    usage: Usage
    stop_details: Any = None


class _Messages(Protocol):
    async def create(self, **kwargs: Any) -> Any: ...


class _Client(Protocol):
    @property
    def messages(self) -> _Messages: ...


def build_request(
    config: Config,
    system: str,
    tools: Sequence[Mapping[str, Any]],
    messages: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Request kwargs. Never sets temperature, top_p, top_k, tool_choice or thinking disabled."""
    request: dict[str, Any] = {
        "model": config.model,
        "max_tokens": config.max_tokens,
        "system": system,
        "messages": list(messages),
        "output_config": {"effort": config.effort},
    }
    if tools:
        request["tools"] = list(tools)
    thinking = config.thinking_param()
    if thinking is not None:
        request["thinking"] = thinking
    return request


def backoff_delay(attempt: int, retry_after: float, rand: Callable[[float, float], float]) -> float:
    """Wait after failed attempt `attempt` (1-based): full jitter, never below `retry_after`."""
    upper = min(BACKOFF_CAP_S, 2.0 ** (attempt - 1))
    return max(retry_after, rand(0.0, upper))


NO_CREDENTIALS = (
    "no credentials: set ANTHROPIC_API_KEY, or sign in with `ant auth login` "
    "(a short-lived token for one workspace)"
)


def make_client(config: Config, env: Mapping[str, str]) -> anthropic.AsyncAnthropic:
    """The SDK client: retries off (ours are logged), per-request timeout from config.

    Credentials, first match wins: `ANTHROPIC_API_KEY` in `env`, then whatever the SDK finds for
    a CLI sign-in (a profile under `~/.config/anthropic/`, or `ANTHROPIC_CONFIG_DIR`) or in
    `ANTHROPIC_AUTH_TOKEN`. The SDK reads those from the process environment, so the sign-in
    path is used only when `env` is `os.environ`: a caller-built mapping never borrows ambient
    credentials. Resolving a sign-in may refresh an expired token over the network, bounded by the
    SDK's own timeout rather than `api_timeout_s`.
    Nothing is read from a credential file here, and no error text from the SDK is passed on:
    it can quote file contents.
    """
    api_key = env.get("ANTHROPIC_API_KEY")
    if api_key:
        return anthropic.AsyncAnthropic(
            api_key=api_key, max_retries=0, timeout=config.api_timeout_s
        )
    if env is not os.environ:
        raise ConfigError(NO_CREDENTIALS)
    try:
        found = default_credentials()
        if found is None:
            raise ConfigError(NO_CREDENTIALS)
        found.provider()  # read (refresh if expired) now, so a bad sign-in fails here
        return anthropic.AsyncAnthropic(max_retries=0, timeout=config.api_timeout_s)
    except ConfigError:
        raise
    except Exception:  # noqa: BLE001 - a broken profile: say so, never echo the SDK's text
        raise ConfigError(NO_CREDENTIALS + " (the saved sign-in could not be used)") from None


def make_llm(config: Config, env: Mapping[str, str]) -> "LLMClient":
    """A ready-to-use `LLMClient` on a real SDK client. Raises ConfigError without a key."""
    return LLMClient(cast("_Client", make_client(config, env)))


class LLMClient:
    def __init__(
        self,
        client: _Client,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rand: Callable[[float, float], float] = random.uniform,
        clock: Callable[[], float] = time.monotonic,
        on_attempt: Callable[[AttemptRecord], None] | None = None,
        max_attempts: int = MAX_ATTEMPTS,
    ) -> None:
        self._client = client
        self._sleep = sleep
        self._rand = rand
        self._clock = clock
        self._on_attempt = on_attempt or (lambda record: None)
        self._max_attempts = max_attempts

    async def create_message(
        self,
        config: Config,
        system: str,
        tools: Sequence[Mapping[str, Any]],
        messages: Sequence[Mapping[str, Any]],
        on_attempt: Callable[[AttemptRecord], None] | None = None,
    ) -> ApiResponse:
        """One API call with retries. `on_attempt` also gets every attempt, besides the
        constructor callback, so the caller can tag attempts with its own step number."""

        def report(record: AttemptRecord) -> None:
            self._on_attempt(record)
            if on_attempt is not None:
                on_attempt(record)

        request = build_request(config, system, tools, messages)
        for attempt in range(1, self._max_attempts + 1):
            started = self._clock()
            try:
                message = await asyncio.wait_for(
                    self._client.messages.create(**request), timeout=config.api_timeout_s
                )
            except anthropic.APIStatusError as exc:
                status, retry_after = exc.status_code, _retry_after(exc)
                label = type(exc).__name__
                if not _is_retryable_status(status):
                    self._record(report, attempt, started, status, label)
                    reason = "context_too_long" if _context_too_long(exc) else f"http_{status}"
                    # `from None`: the SDK exception carries request headers, including the API key.
                    raise ApiError(reason, status=status) from None
            except (anthropic.APIConnectionError, TimeoutError) as exc:
                # TimeoutError is our own wall-clock deadline: httpx timeouts are per phase and
                # a slow trickle can outlast them.
                status, retry_after, label = None, 0.0, type(exc).__name__
            else:
                self._record(report, attempt, started, None, None)
                return ApiResponse(
                    content=list(message.content),
                    stop_reason=message.stop_reason,
                    usage=_usage(message.usage),
                    stop_details=getattr(message, "stop_details", None),
                )

            if retry_after > MAX_RETRY_AFTER_S:
                self._record(report, attempt, started, status, label)
                raise ApiError("retry_after_too_long", status=status)
            if attempt == self._max_attempts:
                self._record(report, attempt, started, status, label)
                raise ApiError("retries_exhausted", status=status)
            delay = backoff_delay(attempt, retry_after, self._rand)
            self._record(report, attempt, started, status, label, delay)
            await self._sleep(delay)
        raise AssertionError("unreachable: the loop always returns or raises")  # pragma: no cover

    def _record(
        self,
        report: Callable[[AttemptRecord], None],
        attempt: int,
        started: float,
        status: int | None,
        error: str | None,
        delay_s: float | None = None,
    ) -> None:
        latency_ms = (self._clock() - started) * 1000
        report(AttemptRecord(attempt, latency_ms, status, error, delay_s))


def _is_retryable_status(status: int) -> bool:
    return status in RETRYABLE_STATUSES or status >= 500


def _retry_after(exc: anthropic.APIStatusError) -> float:
    """Seconds from the `retry-after` header, or 0 when absent or unusable."""
    raw = exc.response.headers.get("retry-after")
    try:
        value = float(raw) if raw is not None else 0.0
    except ValueError:
        return 0.0
    return value if math.isfinite(value) and value > 0 else 0.0


def _context_too_long(exc: anthropic.APIStatusError) -> bool:
    if exc.status_code != 400:
        return False
    try:
        text = exc.response.text.lower()
    except Exception:  # noqa: BLE001 - an unreadable body just means "not recognised"
        return False
    return any(marker in text for marker in CONTEXT_TOO_LONG_MARKERS)


def _usage(raw: Any) -> Usage:
    return Usage(
        input_tokens=raw.input_tokens or 0,
        output_tokens=raw.output_tokens or 0,
        cache_creation_input_tokens=getattr(raw, "cache_creation_input_tokens", None) or 0,
        cache_read_input_tokens=getattr(raw, "cache_read_input_tokens", None) or 0,
    )
