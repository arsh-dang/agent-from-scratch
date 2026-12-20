"""Result type shared by all tools, and the truncation rule from SPEC section 7."""

from dataclasses import dataclass

DEFAULT_MAX_CHARS = 20_000


@dataclass(frozen=True)
class ToolResult:
    """What a tool returns. Failures are results with `is_error=True`, never exceptions."""

    text: str
    is_error: bool = False
    sandboxed: bool | None = None  # run_python only: did it run under the OS sandbox?


def error(message: str) -> ToolResult:
    return ToolResult(message, is_error=True)


def truncate(text: str, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """Cut `text` to `max_chars` and append the standard marker when something was dropped."""
    if len(text) <= max_chars:
        return text
    omitted = len(text) - max_chars
    return f"{text[:max_chars]}\n[truncated: {omitted} chars omitted]"
