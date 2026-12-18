"""Local tools: read_file and list_dir (SPEC section 6).

Both are synchronous and never raise. Failures come back as `ToolResult(is_error=True)`.
"""

import os
import stat
from itertools import islice
from pathlib import Path

from agent.tools.result import DEFAULT_MAX_CHARS, ToolResult, error, truncate
from agent.tools.sandbox import PathError, resolve_in_workspace

DEFAULT_MAX_BYTES = 5_000_000
MAX_DIR_ENTRIES = 500
MAX_SCAN_ENTRIES = 10_000


def read_file(
    workspace: Path,
    path: str,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> ToolResult:
    """Read a UTF-8 text file inside the workspace. Regular files only."""
    try:
        target = resolve_in_workspace(workspace, path)
    except PathError as exc:
        return error(str(exc))
    try:
        # O_NONBLOCK so opening a FIFO cannot hang; the fstat below then rejects it.
        fd = os.open(target, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return error(f"file not found: {path!r}")
    except OSError as exc:
        return error(f"cannot open {path!r}: {exc.strerror or exc.__class__.__name__}")
    try:
        with os.fdopen(fd, "rb") as handle:  # takes ownership of fd, closes it on exit
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                return error(f"not a regular file: {path!r}")
            if info.st_size > max_bytes:
                return error(f"file too large: {info.st_size} bytes, limit is {max_bytes}")
            data = handle.read(max_bytes + 1)
    except OSError as exc:
        return error(f"cannot read {path!r}: {exc.strerror or exc.__class__.__name__}")
    if len(data) > max_bytes:
        return error(f"file too large: over {max_bytes} bytes")
    if b"\x00" in data:
        return error(f"binary file, not readable as text: {path!r}")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return error(f"file is not valid UTF-8 text: {path!r}")
    return ToolResult(truncate(text, max_chars))


def list_dir(workspace: Path, path: str = ".") -> ToolResult:
    """List a workspace directory: one `name<TAB>type[<TAB>size]` line per entry."""
    try:
        target = resolve_in_workspace(workspace, path)
    except PathError as exc:
        return error(str(exc))
    try:
        with os.scandir(target) as scan:
            # Bounded scan: a huge directory must not cost unbounded memory or time.
            entries = list(islice(scan, MAX_SCAN_ENTRIES + 1))
        scan_partial = len(entries) > MAX_SCAN_ENTRIES
        entries = sorted(entries[:MAX_SCAN_ENTRIES], key=lambda entry: entry.name)
    except FileNotFoundError:
        return error(f"directory not found: {path!r}")
    except NotADirectoryError:
        return error(f"not a directory: {path!r}")
    except OSError as exc:
        return error(f"cannot list {path!r}: {exc.strerror or exc.__class__.__name__}")
    if not entries:
        return ToolResult("(empty directory)")
    lines = [_describe(entry) for entry in entries[:MAX_DIR_ENTRIES]]
    hidden = len(entries) - MAX_DIR_ENTRIES
    if hidden > 0:
        lines.append(f"[{hidden} more entries not shown]")
    if scan_partial:
        lines.append(f"[listing is partial: directory has more than {MAX_SCAN_ENTRIES} entries]")
    return ToolResult("\n".join(lines))


def _safe_name(name: str) -> str:
    """Escape control characters so one entry is always one line (names are untrusted)."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in name)


def _describe(entry: os.DirEntry[str]) -> str:
    """One listing line. Symlinks are reported, never followed."""
    name = _safe_name(entry.name)
    try:
        if entry.is_symlink():
            return f"{name}\tsymlink"
        if entry.is_dir(follow_symlinks=False):
            return f"{name}/\tdir"
        info = entry.stat(follow_symlinks=False)
    except OSError:
        return f"{name}\tunreadable"
    if stat.S_ISREG(info.st_mode):
        return f"{name}\tfile\t{info.st_size}"
    return f"{name}\tother"
