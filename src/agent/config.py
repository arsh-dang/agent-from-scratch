"""Configuration: defaults, then environment variables, then explicit overrides (SPEC section 4).

The API key is deliberately not part of `Config`, so it can never end up in a repr or a log.
"""

import math
import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

EFFORTS = ("low", "medium", "high", "xhigh", "max")
THINKING_MODES = ("auto", "between_tools", "adaptive")
BETWEEN_TOOLS_EFFORTS = ("low", "medium", "high")
BETWEEN_TOOLS_MODELS = ("claude-sonnet-5-5",)  # models where we know the mode is accepted


class ConfigError(ValueError):
    """The configuration is missing something or holds an invalid value."""


@dataclass(frozen=True)
class Config:
    workspace: Path
    model: str = "claude-sonnet-5-5"
    max_steps: int = 20
    max_run_s: float = 600
    max_cost_usd: float = 1.00
    api_timeout_s: float = 60
    tool_timeout_s: float = 30
    python_timeout_s: float = 10
    max_tokens: int = 4096
    max_result_chars: int = 20_000
    max_read_bytes: int = 5_000_000
    effort: str = "medium"
    thinking: str = "auto"
    mcp_command: tuple[str, ...] = ()
    mcp_env: tuple[str, ...] = ()
    mcp_allowlist: tuple[str, ...] = ()
    mcp_require_readonly_hint: bool = True
    allow_unsandboxed_python: bool = False
    log_dir: Path = Path("logs")

    def resolved_thinking(self) -> str | None:
        """`between_tools`, `adaptive`, or None meaning "omit the field"."""
        if self.thinking == "auto":
            return "between_tools" if self.model in BETWEEN_TOOLS_MODELS else None
        return self.thinking

    def thinking_param(self) -> dict[str, str] | None:
        """Value for the request's `thinking` field, or None to leave it out."""
        mode = self.resolved_thinking()
        return None if mode is None else {"type": mode}


def _positive_int(raw: Any) -> int:
    if isinstance(raw, bool):
        raise ConfigError("expected an integer")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError("expected an integer") from exc
    if value <= 0:
        raise ConfigError("must be greater than 0")
    return value


def _positive_float(raw: Any) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError("expected a number") from exc
    if not math.isfinite(value) or value <= 0:
        raise ConfigError("must be a finite number greater than 0")
    return value


def _boolean(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    raise ConfigError("expected true or false")


def _choice(options: Sequence[str]) -> Callable[[Any], str]:
    def parse(raw: Any) -> str:
        if raw not in options:
            raise ConfigError(f"must be one of {', '.join(options)}")
        return str(raw)

    return parse


def _names(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str):
        return tuple(part.strip() for part in raw.split(",") if part.strip())
    return tuple(raw)


def _command(raw: Any) -> tuple[str, ...]:
    """Split into an argv list. Never pass the result to a shell (use shell=False)."""
    if not isinstance(raw, str):
        return tuple(raw)
    try:
        return tuple(shlex.split(raw))
    except ValueError as exc:
        raise ConfigError("not a valid command line (unbalanced quotes?)") from exc


def _nonempty(raw: Any) -> str:
    text = str(raw).strip()
    if not text:
        raise ConfigError("must not be empty")
    return text


# field name -> (environment variable, parser)
_SPEC: dict[str, tuple[str, Callable[[Any], Any]]] = {
    "workspace": ("AGENT_WORKSPACE", lambda raw: Path(_nonempty(raw))),
    "model": ("AGENT_MODEL", _nonempty),
    "max_steps": ("AGENT_MAX_STEPS", _positive_int),
    "max_run_s": ("AGENT_MAX_RUN_S", _positive_float),
    "max_cost_usd": ("AGENT_MAX_COST_USD", _positive_float),
    "api_timeout_s": ("AGENT_API_TIMEOUT_S", _positive_float),
    "tool_timeout_s": ("AGENT_TOOL_TIMEOUT_S", _positive_float),
    "python_timeout_s": ("AGENT_PYTHON_TIMEOUT_S", _positive_float),
    "max_tokens": ("AGENT_MAX_TOKENS", _positive_int),
    "max_result_chars": ("AGENT_MAX_RESULT_CHARS", _positive_int),
    "max_read_bytes": ("AGENT_MAX_READ_BYTES", _positive_int),
    "effort": ("AGENT_EFFORT", _choice(EFFORTS)),
    "thinking": ("AGENT_THINKING", _choice(THINKING_MODES)),
    "mcp_command": ("AGENT_MCP_COMMAND", _command),
    "mcp_env": ("AGENT_MCP_ENV", _names),
    "mcp_allowlist": ("AGENT_MCP_ALLOWLIST", _names),
    "mcp_require_readonly_hint": ("AGENT_MCP_REQUIRE_READONLY_HINT", _boolean),
    "allow_unsandboxed_python": ("AGENT_ALLOW_UNSANDBOXED_PYTHON", _boolean),
    "log_dir": ("AGENT_LOG_DIR", lambda raw: Path(_nonempty(raw))),
}


def load_config(env: Mapping[str, str], overrides: Mapping[str, Any]) -> Config:
    """Build a Config. Precedence, lowest to highest: defaults, `env`, `overrides`.

    An override of None means "not given" (for example an unset CLI flag).
    """
    values: dict[str, Any] = {}
    for name, (env_name, parse) in _SPEC.items():
        raw: Any
        if overrides.get(name) is not None:
            raw, source = overrides[name], f"option {name}"
        elif env_name in env:
            raw, source = env[env_name], env_name
        else:
            continue
        try:
            values[name] = parse(raw)
        except ConfigError as exc:
            raise ConfigError(f"{source}: {exc}") from exc
    unknown = set(overrides) - set(_SPEC)
    if unknown:
        raise ConfigError(f"unknown options: {', '.join(sorted(unknown))}")
    if "workspace" not in values:
        raise ConfigError("workspace is required (set --workspace or AGENT_WORKSPACE)")
    config = Config(**values)
    _check_pairs(config)
    return config


def _check_pairs(config: Config) -> None:
    if "ANTHROPIC_API_KEY" in config.mcp_env:
        raise ConfigError("mcp_env must not include ANTHROPIC_API_KEY (SPEC section 4)")
    if config.resolved_thinking() == "between_tools" and config.effort not in BETWEEN_TOOLS_EFFORTS:
        raise ConfigError(
            f"thinking between_tools works only at {', '.join(BETWEEN_TOOLS_EFFORTS)} effort, "
            f"not {config.effort!r}; use AGENT_THINKING=adaptive for that effort"
        )
