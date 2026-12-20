"""Load and validate the eval task file (SPEC section 9)."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from agent.evals.checks import validate_check

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_TASKS_FILE = REPO_ROOT / "evals" / "tasks.yaml"
CATEGORIES = ("lookup", "python", "mixed", "path_guard", "mcp")
_ID = re.compile(r"[a-z0-9-]{1,40}")
_FIELDS = {"id", "category", "prompt", "setup_files", "check", "needs_mcp", "mcp_allowlist"}


class TaskFileError(Exception):
    """The task file cannot be used. The message is safe to print."""


@dataclass(frozen=True)
class Task:
    id: str
    category: str
    prompt: str
    setup_files: dict[str, str]
    checks: tuple[dict[str, Any], ...]
    needs_mcp: bool = False
    mcp_allowlist: tuple[str, ...] = ()


def load_tasks(path: Path) -> list[Task]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError:
        raise TaskFileError("cannot read the task file") from None
    except yaml.YAMLError:
        raise TaskFileError("the task file is not valid YAML") from None
    if not isinstance(raw, Mapping) or "tasks" not in raw:
        raise TaskFileError("the task file must be a mapping with a 'tasks' list")
    entries = raw["tasks"]
    if not isinstance(entries, list):
        raise TaskFileError("'tasks' must be a list")
    if not entries:
        raise TaskFileError("the task file has no tasks")
    tasks: list[Task] = []
    seen: set[str] = set()
    for number, entry in enumerate(entries, start=1):
        task = _parse(entry, number)
        if task.id in seen:
            raise TaskFileError(f"duplicate task id {task.id!r}")
        seen.add(task.id)
        tasks.append(task)
    return tasks


def _parse(entry: Any, number: int) -> Task:
    if not isinstance(entry, Mapping):
        raise TaskFileError(f"task #{number}: each task must be a mapping")
    task_id = entry.get("id")
    if not isinstance(task_id, str) or not _ID.fullmatch(task_id):
        raise TaskFileError(f"task #{number}: id must match [a-z0-9-]{{1,40}}")
    where = f"task {task_id!r}"
    unknown = sorted(set(map(str, entry)) - _FIELDS)
    if unknown:
        raise TaskFileError(f"{where}: unknown field(s): {', '.join(unknown)}")
    prompt = entry.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise TaskFileError(f"{where}: prompt must be a non-empty string")
    category = entry.get("category")
    if category not in CATEGORIES:
        raise TaskFileError(f"{where}: category must be one of {', '.join(CATEGORIES)}")
    needs_mcp = entry.get("needs_mcp", False)
    if not isinstance(needs_mcp, bool):
        raise TaskFileError(f"{where}: needs_mcp must be true or false")
    allowlist = entry.get("mcp_allowlist", [])
    if not isinstance(allowlist, list) or not all(isinstance(n, str) for n in allowlist):
        raise TaskFileError(f"{where}: mcp_allowlist must be a list of names")
    if needs_mcp and not allowlist:
        raise TaskFileError(f"{where}: a task that needs MCP must set mcp_allowlist")
    return Task(
        id=task_id,
        category=str(category),
        prompt=prompt,
        setup_files=_setup_files(entry.get("setup_files", {}), where),
        checks=_checks(entry.get("check"), where),
        needs_mcp=needs_mcp,
        mcp_allowlist=tuple(allowlist),
    )


def _setup_files(raw: Any, where: str) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        raise TaskFileError(f"{where}: setup_files must be a mapping of path to text")
    files: dict[str, str] = {}
    for name, content in raw.items():
        if not isinstance(name, str) or not isinstance(content, str):
            raise TaskFileError(f"{where}: setup_files paths and contents must be text")
        parts = Path(name).parts
        if not name or name.startswith("/") or ".." in parts or "\x00" in name:
            raise TaskFileError(
                f"{where}: setup_files path must be relative and inside the workspace"
            )
        files[name] = content
    return files


def _checks(raw: Any, where: str) -> tuple[dict[str, Any], ...]:
    if raw is None:
        raise TaskFileError(f"{where}: check is required")
    items = raw if isinstance(raw, list) else [raw]
    if not items:
        raise TaskFileError(f"{where}: check is empty")
    for item in items:
        problems = validate_check(item)
        if problems:
            raise TaskFileError(f"{where}: check: {problems[0]}")
    return tuple(dict(item) for item in items)
