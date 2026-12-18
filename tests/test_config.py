"""Config defaults, precedence and validation (SPEC section 4)."""

from pathlib import Path

import pytest

from agent.config import Config, ConfigError, load_config


def test_defaults(tmp_path: Path) -> None:
    config = load_config(env={}, overrides={"workspace": tmp_path})
    assert config.model == "claude-sonnet-5-5"
    assert config.max_steps == 20
    assert config.max_run_s == 600
    assert config.max_cost_usd == 1.00
    assert config.api_timeout_s == 60
    assert config.tool_timeout_s == 30
    assert config.python_timeout_s == 10
    assert config.max_tokens == 4096
    assert config.max_result_chars == 20_000
    assert config.max_read_bytes == 5_000_000
    assert config.effort == "medium"
    assert config.thinking == "auto"
    assert config.mcp_command == ()
    assert config.mcp_allowlist == ()
    assert config.mcp_require_readonly_hint is True
    assert config.log_dir == Path("logs")


def test_precedence_defaults_then_env_then_overrides(tmp_path: Path) -> None:
    env = {"AGENT_MAX_STEPS": "7", "AGENT_MODEL": "claude-haiku-5-5"}
    config = load_config(env=env, overrides={"workspace": tmp_path, "max_steps": 3})
    assert config.max_steps == 3  # override beats env
    assert config.model == "claude-haiku-5-5"  # env beats default


def test_override_none_means_not_given(tmp_path: Path) -> None:
    config = load_config(
        env={"AGENT_MAX_STEPS": "7"}, overrides={"workspace": tmp_path, "max_steps": None}
    )
    assert config.max_steps == 7


def test_workspace_is_required() -> None:
    with pytest.raises(ConfigError, match="workspace"):
        load_config(env={}, overrides={})


def test_workspace_from_env(tmp_path: Path) -> None:
    config = load_config(env={"AGENT_WORKSPACE": str(tmp_path)}, overrides={})
    assert config.workspace == tmp_path


def test_mcp_settings_from_env(tmp_path: Path) -> None:
    env = {
        "AGENT_MCP_COMMAND": "uv run --directory '/some dir' python -m my_mcp.server",
        "AGENT_MCP_ENV": "GITHUB_TOKEN, OTHER",
        "AGENT_MCP_ALLOWLIST": "repo_stats,latest_issues",
        "AGENT_MCP_REQUIRE_READONLY_HINT": "false",
    }
    config = load_config(env=env, overrides={"workspace": tmp_path})
    assert config.mcp_command == (
        "uv", "run", "--directory", "/some dir", "python", "-m", "my_mcp.server",
    )  # fmt: skip
    assert config.mcp_env == ("GITHUB_TOKEN", "OTHER")
    assert config.mcp_allowlist == ("repo_stats", "latest_issues")
    assert config.mcp_require_readonly_hint is False


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("AGENT_MAX_STEPS", "0"),
        ("AGENT_MAX_STEPS", "abc"),
        ("AGENT_MAX_COST_USD", "-1"),
        ("AGENT_TOOL_TIMEOUT_S", "0"),
        ("AGENT_EFFORT", "extreme"),
        ("AGENT_THINKING", "disabled"),
        ("AGENT_MCP_REQUIRE_READONLY_HINT", "maybe"),
    ],
)
def test_invalid_values_rejected(tmp_path: Path, key: str, value: str) -> None:
    with pytest.raises(ConfigError):
        load_config(env={key: value}, overrides={"workspace": tmp_path})


@pytest.mark.parametrize("effort", ["xhigh", "max"])
def test_between_tools_rejects_high_efforts(tmp_path: Path, effort: str) -> None:
    env = {"AGENT_THINKING": "between_tools", "AGENT_EFFORT": effort}
    with pytest.raises(ConfigError, match="between_tools"):
        load_config(env=env, overrides={"workspace": tmp_path})


def test_adaptive_allows_max_effort(tmp_path: Path) -> None:
    env = {"AGENT_THINKING": "adaptive", "AGENT_EFFORT": "max"}
    assert load_config(env=env, overrides={"workspace": tmp_path}).effort == "max"


def test_auto_thinking_resolves_per_model(tmp_path: Path) -> None:
    sonnet = load_config(env={}, overrides={"workspace": tmp_path})
    haiku = load_config(env={"AGENT_MODEL": "claude-haiku-5-5"}, overrides={"workspace": tmp_path})
    assert sonnet.thinking_param() == {"type": "between_tools"}
    assert haiku.thinking_param() is None  # omit the field, adaptive default


def test_config_is_frozen_and_hides_nothing_secret(tmp_path: Path) -> None:
    config = load_config(
        env={"ANTHROPIC_API_KEY": "sk-ant-fake"}, overrides={"workspace": tmp_path}
    )
    assert isinstance(config, Config)
    assert "sk-ant-fake" not in repr(config)
    with pytest.raises(AttributeError):
        config.model = "x"  # type: ignore[misc]


def test_unbalanced_quote_in_mcp_command_is_a_config_error(tmp_path: Path) -> None:
    env = {"AGENT_MCP_COMMAND": "uv run 'unterminated"}
    with pytest.raises(ConfigError, match="AGENT_MCP_COMMAND"):
        load_config(env=env, overrides={"workspace": tmp_path})


@pytest.mark.parametrize(
    "key",
    ["AGENT_MAX_STEPS", "AGENT_MAX_COST_USD", "AGENT_EFFORT", "AGENT_MCP_REQUIRE_READONLY_HINT"],
)
def test_error_messages_never_echo_the_rejected_value(tmp_path: Path, key: str) -> None:
    secret = "sk-ant-pasted-by-mistake"
    with pytest.raises(ConfigError) as info:
        load_config(env={key: secret}, overrides={"workspace": tmp_path})
    assert secret not in str(info.value)


def test_api_key_cannot_be_forwarded_to_the_mcp_server(tmp_path: Path) -> None:
    env = {"AGENT_MCP_ENV": "GITHUB_TOKEN,ANTHROPIC_API_KEY"}
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY"):
        load_config(env=env, overrides={"workspace": tmp_path})


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
@pytest.mark.parametrize("key", ["AGENT_MAX_COST_USD", "AGENT_MAX_RUN_S", "AGENT_TOOL_TIMEOUT_S"])
def test_non_finite_numbers_rejected(tmp_path: Path, key: str, value: str) -> None:
    with pytest.raises(ConfigError):
        load_config(env={key: value}, overrides={"workspace": tmp_path})


def test_bool_override_rejected_for_integer_options(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(env={}, overrides={"workspace": tmp_path, "max_steps": True})


@pytest.mark.parametrize("effort", ["low", "medium", "high"])
def test_between_tools_accepts_low_medium_high(tmp_path: Path, effort: str) -> None:
    env = {"AGENT_THINKING": "between_tools", "AGENT_EFFORT": effort}
    assert load_config(env=env, overrides={"workspace": tmp_path}).effort == effort
