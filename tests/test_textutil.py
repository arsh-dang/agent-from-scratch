"""Control-character escaping shared by the console, the MCP client and the CLI."""

from agent.textutil import escape_control


def test_printable_text_is_unchanged() -> None:
    assert escape_control("plain text, ünïcode ✓") == "plain text, ünïcode ✓"


def test_control_characters_are_escaped() -> None:
    assert escape_control("a\x1b[31mb\x07\r\nc") == "a\\x1b[31mb\\x07\\r\\nc"


def test_kept_characters_stay() -> None:
    assert escape_control("a\tb\nc\x1b", keep="\n\t") == "a\tb\nc\\x1b"


def test_invisible_unicode_is_escaped() -> None:
    assert escape_control("a\u200bb\u2028c") == "a\\u200bb\\u2028c"
