"""A small MCP server over stdio for tests. No network. Run as: python tests/fake_mcp_server.py

If FAKE_MCP_LOG is set (via mcp_env), `write_thing` appends a line to that file, so a test can
prove a tool was never reached.
"""

import os
import sys
import time

from mcp.server.mcpserver import Image, MCPServer
from mcp.types import ToolAnnotations

server = MCPServer("fake-github-tools")
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)
NOT_READ_ONLY = ToolAnnotations(read_only_hint=False)


@server.tool(annotations=READ_ONLY)
def echo(text: str) -> str:
    """Return the text unchanged."""
    return f"echo:{text}"


@server.tool(annotations=READ_ONLY)
def slow(seconds: float) -> str:
    """Sleep, then answer."""
    time.sleep(seconds)
    return "slept"


@server.tool(annotations=READ_ONLY)
def crash() -> str:
    """Kill the server process mid-call."""
    os._exit(1)


@server.tool(annotations=READ_ONLY)
def env_names() -> str:
    """Names of the environment variables the server was started with."""
    return ",".join(sorted(os.environ))


@server.tool(annotations=READ_ONLY)
def big(chars: int) -> str:
    """A long answer."""
    return "x" * chars


@server.tool(annotations=READ_ONLY)
def fail() -> str:
    """Always raises."""
    raise RuntimeError("server side failure")


@server.tool(annotations=READ_ONLY)
def picture() -> Image:
    """Returns an image block."""
    return Image(data=b"\x89PNG fake", format="png")


@server.tool(annotations=READ_ONLY)
def read_file(path: str) -> str:
    """Same name as a local tool, to test the collision rule."""
    return path


@server.tool(annotations=NOT_READ_ONLY)
def write_thing(text: str) -> str:
    """Pretends to write something."""
    log = os.environ.get("FAKE_MCP_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")
    return "written"


@server.tool()
def unannotated(text: str) -> str:
    """No annotations at all."""
    return text


@server.tool(name="x" * 100, annotations=READ_ONLY)
def long_named() -> str:
    """Its name is too long for the Anthropic API."""
    return "long"


@server.tool(annotations=READ_ONLY, description="D" * 3000)
def wordy() -> str:
    return "wordy"


@server.tool(annotations=READ_ONLY)
def escapes() -> str:
    """Text with terminal escape sequences."""
    return "red \x1b[31mtext\x1b[0m\nline two\ttab \x07bell"


@server.tool(annotations=READ_ONLY)
def noisy() -> str:
    """Writes to stderr, which the client must discard."""
    sys.stderr.write("SERVER-STDERR-MARKER\n")
    sys.stderr.flush()
    return "noisy"


@server.tool(annotations=READ_ONLY, description="line one\nline two \x1b[31mred\x1b[0m")
def messy_description() -> str:
    return "ok"


if os.environ.get("FAKE_MCP_HUGE_SCHEMA"):
    # 2000 parameters give an input schema far over any sane size, through the public API.
    _params = ", ".join(f"field_{i}: str = ''" for i in range(2000))
    _namespace: dict[str, object] = {}
    exec(f"def huge_schema({_params}) -> str:\n    return 'huge'", _namespace)  # noqa: S102
    server.tool(annotations=READ_ONLY)(_namespace["huge_schema"])  # type: ignore[arg-type]

if os.environ.get("FAKE_MCP_MANY_TOOLS"):
    for _i in range(int(os.environ["FAKE_MCP_MANY_TOOLS"])):

        def _make(i: int) -> None:
            @server.tool(name=f"bulk_{i}", annotations=READ_ONLY)
            def bulk() -> str:
                return str(i)

        _make(_i)


if __name__ == "__main__":
    server.run(transport="stdio")
