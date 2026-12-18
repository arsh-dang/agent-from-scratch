"""Path guard for the file tools (ADR 0003).

This stops `..`, absolute paths and symlinks that leave the workspace for our own file
tools. It does not constrain code run by `run_python`.
"""

from pathlib import Path


class PathError(Exception):
    """The requested path is invalid or outside the workspace."""


def resolve_in_workspace(workspace: Path, raw: str) -> Path:
    """Return the real path for `raw`, which must lie inside `workspace`.

    Relative paths are taken from the workspace root. Symlinks are resolved before the
    containment check, so a link pointing out of the workspace is rejected.
    """
    if not raw or not raw.strip():
        raise PathError("path must not be empty")
    if "\x00" in raw:
        raise PathError("path contains a NUL byte")
    try:
        root = workspace.resolve()
        target = (root / raw).resolve()  # an absolute `raw` replaces `root`
    except (OSError, RuntimeError, ValueError) as exc:
        raise PathError(f"cannot resolve path: {exc.__class__.__name__}") from exc
    if not target.is_relative_to(root):
        raise PathError(f"path is outside the workspace: {raw!r}")
    return target
