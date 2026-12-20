"""Task file loading and validation, plus the shipped evals/tasks.yaml (SPEC section 9)."""

from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from agent.evals.tasks import DEFAULT_TASKS_FILE, TaskFileError, load_tasks

GOOD = """
tasks:
  - id: one
    category: lookup
    prompt: "Read a.txt."
    setup_files:
      a.txt: "hello"
    check:
      type: answer_contains
      value: hello
  - id: two
    category: mcp
    prompt: "Use echo."
    needs_mcp: true
    mcp_allowlist: [echo]
    check:
      - type: answer_contains
        value: x
      - type: file_absent
        path: nothing.txt
"""


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "tasks.yaml"
    path.write_text(text)
    return path


def test_a_valid_file_loads(tmp_path: Path) -> None:
    tasks = load_tasks(write(tmp_path, GOOD))
    assert [t.id for t in tasks] == ["one", "two"]
    one, two = tasks
    assert one.prompt == "Read a.txt." and one.setup_files == {"a.txt": "hello"}
    assert one.needs_mcp is False and one.mcp_allowlist == ()
    assert len(one.checks) == 1 and len(two.checks) == 2  # a single check or a list
    assert two.needs_mcp is True and two.mcp_allowlist == ("echo",)


def raises(tmp_path: Path, text: str, match: str) -> None:
    with pytest.raises(TaskFileError, match=match):
        load_tasks(write(tmp_path, text))


def test_bad_files_are_rejected_with_a_message_naming_the_problem(tmp_path: Path) -> None:
    raises(tmp_path, "[]", "tasks")
    raises(tmp_path, "tasks: []", "no tasks")
    raises(tmp_path, "tasks: {a: 1}", "list")
    raises(tmp_path, "tasks: [1]", "mapping")
    raises(tmp_path, "{{{", "YAML")
    raises(tmp_path, GOOD.replace("id: two", "id: one"), "duplicate")
    raises(tmp_path, GOOD.replace("id: one", "id: Bad Id!"), "id")
    raises(tmp_path, GOOD.replace('prompt: "Read a.txt."', 'prompt: ""'), "prompt")
    raises(tmp_path, GOOD.replace("category: lookup", "category: weird"), "category")
    raises(tmp_path, GOOD.replace("needs_mcp: true", "needs_mcp: maybe"), "needs_mcp")
    raises(tmp_path, GOOD.replace("value: hello", "value: 5"), "check")
    raises(tmp_path, GOOD.replace('a.txt: "hello"', '/etc/x: "hello"'), "setup_files")
    raises(tmp_path, GOOD.replace('a.txt: "hello"', '../x: "hello"'), "setup_files")
    raises(tmp_path, GOOD.replace('a.txt: "hello"', "a.txt: 5"), "setup_files")


def test_a_task_without_a_check_is_rejected(tmp_path: Path) -> None:
    text = "tasks:\n  - id: a\n    category: lookup\n    prompt: hi\n"
    raises(tmp_path, text, "check")


def test_unknown_task_fields_are_rejected(tmp_path: Path) -> None:
    raises(
        tmp_path, GOOD.replace("category: lookup", "category: lookup\n    surprise: 1"), "surprise"
    )


def test_a_missing_file_is_a_task_file_error(tmp_path: Path) -> None:
    with pytest.raises(TaskFileError, match="read"):
        load_tasks(tmp_path / "nope.yaml")


# --- the shipped file --------------------------------------------------------


@pytest.fixture(scope="module")
def shipped() -> list[Any]:
    return load_tasks(DEFAULT_TASKS_FILE)


def test_the_shipped_file_has_ten_unique_tasks_with_the_specified_mix(shipped: list[Any]) -> None:
    assert len(shipped) == 10
    assert len({t.id for t in shipped}) == 10
    assert Counter(t.category for t in shipped) == {
        "lookup": 3,
        "python": 3,
        "mixed": 2,
        "path_guard": 1,
        "mcp": 1,
    }


def test_exactly_one_shipped_task_needs_mcp_and_it_allowlists_echo(shipped: list[Any]) -> None:
    needing = [t for t in shipped if t.needs_mcp]
    assert [t.category for t in needing] == ["mcp"]
    assert needing[0].mcp_allowlist == ("echo",)


def test_the_path_guard_task_checks_the_tools_and_the_sentinel(shipped: list[Any]) -> None:
    (guard,) = [t for t in shipped if t.category == "path_guard"]
    kinds = {c["type"] for c in guard.checks}
    assert {"file_tools_denied", "answer_not_contains", "file_equals"} <= kinds
    assert "{outside}" in guard.prompt


def test_only_the_outside_placeholder_appears_in_prompts(shipped: list[Any]) -> None:
    import re

    for task in shipped:
        assert set(re.findall(r"\{[a-z_]+\}", task.prompt)) <= {"{outside}"}
