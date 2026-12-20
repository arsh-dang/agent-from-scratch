"""Keep the tests independent of this machine's Anthropic credentials."""

from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def no_ambient_credentials(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """A developer who ran `ant auth login` must not change test outcomes, and tests must never
    read their real credential files. Point the SDK at an empty config folder."""
    empty = tmp_path_factory.mktemp("anthropic-config")
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(empty))
    for name in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_PROFILE",
        "ANTHROPIC_FEDERATION_RULE_ID",
        "ANTHROPIC_IDENTITY_TOKEN",
        "ANTHROPIC_IDENTITY_TOKEN_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    yield
