"""Credentials: an API key, or the profile that `ant auth login` leaves on disk (ADR 0004)."""

import json
import os
import time
from pathlib import Path

import pytest

from agent.config import ConfigError, load_config
from agent.llm import LLMClient, make_client, make_llm
from agent.runner import secrets_from_env


def write_profile(
    config_dir: Path, *, token: str = "tok-signed-in-0123", name: str = "default"
) -> None:
    (config_dir / "configs").mkdir(parents=True, exist_ok=True)
    (config_dir / "credentials").mkdir(parents=True, exist_ok=True)
    (config_dir / "configs" / f"{name}.json").write_text(
        json.dumps({"authentication": {"type": "user_oauth"}, "organization_id": "org-test"})
    )
    cred = config_dir / "credentials" / f"{name}.json"
    cred.write_text(json.dumps({"access_token": token, "expires_at": int(time.time()) + 3600}))
    cred.chmod(0o600)
    (config_dir / "configs" / f"{name}.json").chmod(0o600)
    (config_dir / "configs").chmod(0o700)
    (config_dir / "credentials").chmod(0o700)
    config_dir.chmod(0o700)


@pytest.fixture
def config(tmp_path: Path):  # type: ignore[no-untyped-def]
    return load_config({}, {"workspace": tmp_path})


def config_dir() -> Path:
    return Path(os.environ["ANTHROPIC_CONFIG_DIR"])


def test_a_signed_in_profile_works_without_an_api_key(config) -> None:  # type: ignore[no-untyped-def]
    write_profile(config_dir())
    client = make_client(config, os.environ)
    assert client.api_key is None
    assert client.max_retries == 0
    assert isinstance(make_llm(config, os.environ), LLMClient)


def test_the_api_key_wins_over_a_signed_in_profile(config) -> None:  # type: ignore[no-untyped-def]
    write_profile(config_dir())
    client = make_client(config, env={"ANTHROPIC_API_KEY": "sk-ant-test-key"})
    assert client.api_key == "sk-ant-test-key"


def test_with_neither_the_message_names_both_ways_to_sign_in(config) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ConfigError) as caught:
        make_client(config, os.environ)
    message = str(caught.value)
    assert "ANTHROPIC_API_KEY" in message and "ant auth login" in message


def test_a_broken_profile_is_a_config_error_that_does_not_echo_the_file(config) -> None:  # type: ignore[no-untyped-def]
    directory = config_dir()
    write_profile(directory)
    (directory / "configs" / "default.json").write_text('{"authentication": SECRET-CONTENT-123')
    with pytest.raises(ConfigError) as caught:
        make_client(config, os.environ)
    assert "SECRET-CONTENT-123" not in str(caught.value)
    assert "ant auth login" in str(caught.value)


def test_a_profile_missing_its_credentials_is_a_config_error(config) -> None:  # type: ignore[no-untyped-def]
    directory = config_dir()
    write_profile(directory)
    (directory / "credentials" / "default.json").unlink()
    with pytest.raises(ConfigError):
        make_llm(config, os.environ)


def test_a_sign_in_is_not_used_with_a_custom_environment(config) -> None:  # type: ignore[no-untyped-def]
    """The SDK reads the real environment, so a caller-built `env` must not silently borrow it."""
    write_profile(config_dir())
    with pytest.raises(ConfigError):
        make_client(config, env={})


def test_an_auth_token_in_the_environment_counts_as_a_secret(tmp_path: Path) -> None:
    config = load_config({}, {"workspace": tmp_path})
    env = {
        "ANTHROPIC_AUTH_TOKEN": "tok-0123456789abcdef",
        "ANTHROPIC_API_KEY": "sk-ant-0123456789",
        "ANTHROPIC_IDENTITY_TOKEN": "eyJhbGciOi.identity.token",
    }
    assert set(secrets_from_env(config, env)) == set(env.values())


def test_the_signed_in_token_never_appears_in_the_error_or_repr(config) -> None:  # type: ignore[no-untyped-def]
    write_profile(config_dir(), token="tok-must-not-leak-9999")
    client = make_client(config, os.environ)
    assert "tok-must-not-leak-9999" not in repr(client)


def test_an_expired_sign_in_that_cannot_refresh_is_a_config_error_not_a_leak(config) -> None:  # type: ignore[no-untyped-def]
    directory = config_dir()
    write_profile(directory, token="tok-expired-must-not-leak")
    (directory / "configs" / "default.json").write_text(
        json.dumps(
            {
                "authentication": {"type": "user_oauth", "client_id": "client-test"},
                "organization_id": "org-test",
                "base_url": "http://127.0.0.1:9",  # nothing listens here: the refresh must fail
            }
        )
    )
    credentials = directory / "credentials" / "default.json"
    credentials.write_text(
        json.dumps(
            {
                "access_token": "tok-expired-must-not-leak",
                "refresh_token": "ref-secret-1",
                "expires_at": int(time.time()) - 10,
            }
        )  # fmt: skip
    )
    credentials.chmod(0o600)
    with pytest.raises(ConfigError) as caught:
        make_client(config, os.environ)
    assert "tok-expired-must-not-leak" not in str(caught.value)
    assert "ref-secret-1" not in str(caught.value)


def test_an_auth_token_alone_is_accepted_as_a_credential(
    config,
    monkeypatch: pytest.MonkeyPatch,  # type: ignore[no-untyped-def]
) -> None:
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok-bearer-0123456789")
    client = make_client(config, os.environ)
    assert client.api_key is None
    assert "tok-bearer-0123456789" not in repr(client)
