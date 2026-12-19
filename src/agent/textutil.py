"""Small text helpers shared by the console, the MCP client and the CLI."""


def escape_control(text: str, keep: str = "") -> str:
    """Escape control and other non-printable characters so text cannot move the cursor or forge
    lines. Characters listed in `keep` (for example newline and tab) are left alone."""
    return "".join(
        c if c.isprintable() or c in keep else c.encode("unicode_escape").decode() for c in text
    )
