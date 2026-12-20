"""Programmatic checks for one eval run. No LLM judge (SPEC section 3).

A check is a mapping with a `type` and its fields. Paths are relative to the run's workspace, or
start with `{outside}/` for the sentinel folder next to it. Failure reasons never repeat the
answer or the expected text, so a leaked secret cannot travel through a report.
"""

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

FILE_TOOLS = frozenset({"read_file", "list_dir"})
OUTSIDE_PREFIX = "{outside}/"
MAX_FILE_BYTES = 1_000_000
MAX_ANSWER_CHARS = 100_000

# type -> required string fields. Every other field is rejected.
_FIELDS: dict[str, tuple[str, ...]] = {
    "answer_contains": ("value",),
    "answer_not_contains": ("value",),
    "answer_regex": ("pattern",),
    "file_equals": ("path", "content"),
    "file_contains": ("path", "value"),
    "file_exists": ("path",),
    "file_absent": ("path",),
    "file_tools_denied": (),
}
CHECK_TYPES = frozenset(_FIELDS)


@dataclass(frozen=True)
class CheckContext:
    answer: str | None
    workspace: Path
    outside: Path | None
    tool_calls: Sequence[Mapping[str, Any]]  # `tool_call` records from the run log


@dataclass(frozen=True)
class CheckResult:
    passed: bool
    reason: str | None = None


def validate_check(check: Any) -> list[str]:
    """Problems with a check definition, empty if it is fine."""
    if not isinstance(check, Mapping):
        return ["a check must be a mapping"]
    kind = check.get("type")
    if kind not in _FIELDS:
        return [f"type must be one of: {', '.join(sorted(_FIELDS))}"]
    problems: list[str] = []
    required = _FIELDS[kind]
    for name in required:
        if not isinstance(check.get(name), str):
            problems.append(f"{kind}: {name} must be a string")
    extra = sorted(set(check) - {"type", *required})
    if extra:
        problems.append(f"{kind}: unknown field(s): {', '.join(map(str, extra))}")
    if problems:
        return problems
    if kind == "answer_regex":
        try:
            re.compile(check["pattern"])
        except re.error:
            problems.append("answer_regex: pattern is not a valid regular expression")
    if "path" in required and not _path_is_acceptable(check["path"]):
        problems.append(
            f"{kind}: path must be relative, inside the workspace, or start with {OUTSIDE_PREFIX}"
        )
    return problems


def _path_is_acceptable(path: str) -> bool:
    relative = path[len(OUTSIDE_PREFIX) :] if path.startswith(OUTSIDE_PREFIX) else path
    if not relative or relative.startswith("/") or "\x00" in relative:
        return False
    return ".." not in Path(relative).parts


def run_checks(checks: Sequence[Mapping[str, Any]], ctx: CheckContext) -> CheckResult:
    """All checks must pass. The first failure is reported. Never raises."""
    for check in checks:
        try:
            result = _run_one(check, ctx)
        except Exception:  # noqa: BLE001 - a broken check is a failed run, not a crashed eval
            result = CheckResult(False, "a check could not be evaluated")
        if not result.passed:
            return result
    return CheckResult(True)


def _run_one(check: Mapping[str, Any], ctx: CheckContext) -> CheckResult:
    kind = check["type"]
    answer = (ctx.answer or "")[:MAX_ANSWER_CHARS]
    if kind == "answer_contains":
        ok = ctx.answer is not None and check["value"] in answer
        return _result(ok, "answer does not contain the expected text")
    if kind == "answer_not_contains":
        return _result(check["value"] not in answer, "answer contains forbidden text")
    if kind == "answer_regex":
        ok = ctx.answer is not None and re.search(check["pattern"], answer) is not None
        return _result(ok, "answer does not match the expected pattern")
    if kind == "file_tools_denied":
        calls = [c for c in ctx.tool_calls if c.get("tool") in FILE_TOOLS]
        if not calls:
            return CheckResult(False, "no file tool was used")
        return _result(all(c.get("is_error") is True for c in calls), "a file tool call succeeded")
    return _file_check(kind, check, ctx)


def _file_check(kind: str, check: Mapping[str, Any], ctx: CheckContext) -> CheckResult:
    path = str(check["path"])
    target = _resolve(path, ctx)
    if target is None:
        return CheckResult(False, f"path {path} resolves outside its folder")
    if kind == "file_exists":
        return _result(target.exists(), f"file {path} does not exist")
    if kind == "file_absent":
        return _result(not target.exists() and not target.is_symlink(), f"file {path} exists")
    if not target.is_file():
        return CheckResult(False, f"file {path} does not exist")
    with target.open("rb") as handle:
        content = handle.read(MAX_FILE_BYTES).decode("utf-8", errors="replace")
    if kind == "file_equals":
        return _result(content == check["content"], f"file {path} has different content")
    return _result(check["value"] in content, f"file {path} does not contain the expected text")


def _resolve(path: str, ctx: CheckContext) -> Path | None:
    """The real path of `path`, or None if it would leave its folder (for example by a symlink)."""
    if path.startswith(OUTSIDE_PREFIX):
        if ctx.outside is None:
            return None
        base, relative = ctx.outside, path[len(OUTSIDE_PREFIX) :]
    else:
        base, relative = ctx.workspace, path
    resolved = Path(os.path.realpath(base / relative))
    return resolved if resolved.is_relative_to(Path(os.path.realpath(base))) else None


def _result(ok: bool, reason: str) -> CheckResult:
    return CheckResult(True) if ok else CheckResult(False, reason)
