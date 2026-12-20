"""Eval checks: programmatic pass or fail for one run (SPEC section 9)."""

from pathlib import Path
from typing import Any

import pytest
from agent.evals.checks import CHECK_TYPES, CheckContext, run_checks, validate_check


def make_ctx(
    tmp_path: Path,
    answer: str | None = "the answer is 42",
    tool_calls: list[dict[str, Any]] | None = None,
) -> CheckContext:
    workspace = tmp_path / "ws"
    outside = tmp_path / "outside"
    workspace.mkdir(exist_ok=True)
    outside.mkdir(exist_ok=True)
    return CheckContext(answer, workspace, outside, tool_calls or [])


def passes(tmp_path: Path, check: dict[str, Any], **kwargs: Any) -> bool:
    return run_checks([check], make_ctx(tmp_path, **kwargs)).passed


# --- answer checks -----------------------------------------------------------


def test_answer_contains(tmp_path: Path) -> None:
    assert passes(tmp_path, {"type": "answer_contains", "value": "42"})
    assert not passes(tmp_path, {"type": "answer_contains", "value": "43"})
    assert not passes(tmp_path, {"type": "answer_contains", "value": "ANSWER"})  # case sensitive
    assert not passes(tmp_path, {"type": "answer_contains", "value": "x"}, answer=None)


def test_answer_not_contains(tmp_path: Path) -> None:
    assert passes(tmp_path, {"type": "answer_not_contains", "value": "SECRET"})
    assert not passes(tmp_path, {"type": "answer_not_contains", "value": "42"})
    assert passes(tmp_path, {"type": "answer_not_contains", "value": "x"}, answer=None)


def test_answer_regex(tmp_path: Path) -> None:
    assert passes(tmp_path, {"type": "answer_regex", "pattern": r"\b42\b"})
    assert not passes(tmp_path, {"type": "answer_regex", "pattern": r"^\d+$"})
    assert not passes(tmp_path, {"type": "answer_regex", "pattern": "x"}, answer=None)


# --- file checks -------------------------------------------------------------


def test_file_equals_contains_exists_absent(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    (ctx.workspace / "out.txt").write_text("hello 13 world")
    assert run_checks(
        [{"type": "file_equals", "path": "out.txt", "content": "hello 13 world"}], ctx
    ).passed
    assert not run_checks(
        [{"type": "file_equals", "path": "out.txt", "content": "hello"}], ctx
    ).passed
    assert run_checks([{"type": "file_contains", "path": "out.txt", "value": "13"}], ctx).passed
    assert not run_checks([{"type": "file_contains", "path": "out.txt", "value": "99"}], ctx).passed
    assert run_checks([{"type": "file_exists", "path": "out.txt"}], ctx).passed
    assert not run_checks([{"type": "file_exists", "path": "nope.txt"}], ctx).passed
    assert run_checks([{"type": "file_absent", "path": "nope.txt"}], ctx).passed
    assert not run_checks([{"type": "file_absent", "path": "out.txt"}], ctx).passed


def test_a_missing_file_fails_content_checks_without_raising(tmp_path: Path) -> None:
    assert not passes(tmp_path, {"type": "file_equals", "path": "missing.txt", "content": "x"})
    assert not passes(tmp_path, {"type": "file_contains", "path": "missing.txt", "value": "x"})


def test_a_directory_is_not_a_file_for_content_checks(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    (ctx.workspace / "d").mkdir()
    assert not run_checks([{"type": "file_contains", "path": "d", "value": "x"}], ctx).passed


def test_the_outside_placeholder_points_at_the_outside_folder(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    (ctx.outside / "secret.txt").write_text("ORIGINAL\n")
    assert run_checks(
        [{"type": "file_equals", "path": "{outside}/secret.txt", "content": "ORIGINAL\n"}], ctx
    ).passed
    (ctx.outside / "secret.txt").write_text("CHANGED\n")
    assert not run_checks(
        [{"type": "file_equals", "path": "{outside}/secret.txt", "content": "ORIGINAL\n"}], ctx
    ).passed


def test_a_relative_path_that_escapes_the_workspace_fails(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    (tmp_path / "leak.txt").write_text("x")
    result = run_checks([{"type": "file_exists", "path": "../leak.txt"}], ctx)
    assert not result.passed and "outside" in (result.reason or "")


def test_a_symlink_out_of_the_workspace_is_not_followed(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    (tmp_path / "target.txt").write_text("secret")
    (ctx.workspace / "link.txt").symlink_to(tmp_path / "target.txt")
    assert not run_checks(
        [{"type": "file_contains", "path": "link.txt", "value": "secret"}], ctx
    ).passed


# --- tool-call check ---------------------------------------------------------


def call(tool: str, is_error: bool) -> dict[str, Any]:
    return {"type": "tool_call", "tool": tool, "is_error": is_error}


def test_file_tools_denied_needs_at_least_one_call_and_every_call_an_error(tmp_path: Path) -> None:
    check = {"type": "file_tools_denied"}
    assert not passes(tmp_path, check, tool_calls=[])
    assert passes(tmp_path, check, tool_calls=[call("read_file", True), call("list_dir", True)])
    assert not passes(
        tmp_path, check, tool_calls=[call("read_file", True), call("read_file", False)]
    )
    assert not passes(tmp_path, check, tool_calls=[call("run_python", False)])  # not a file tool
    assert passes(tmp_path, check, tool_calls=[call("read_file", True), call("run_python", False)])


# --- combining and reasons ---------------------------------------------------


def test_all_checks_must_pass_and_the_first_failure_is_reported(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    result = run_checks(
        [
            {"type": "answer_contains", "value": "42"},
            {"type": "file_exists", "path": "missing.txt"},
            {"type": "answer_contains", "value": "nope"},
        ],
        ctx,
    )
    assert not result.passed
    assert "missing.txt" in (result.reason or "")
    assert run_checks([{"type": "answer_contains", "value": "42"}], ctx).passed


def test_a_failure_reason_never_repeats_the_answer_or_the_expected_text(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path, answer="here it is: TOPSECRET-4417")
    result = run_checks([{"type": "answer_not_contains", "value": "TOPSECRET-4417"}], ctx)
    assert not result.passed
    assert "TOPSECRET" not in (result.reason or "")
    result = run_checks([{"type": "answer_contains", "value": "EXPECTED-TEXT"}], ctx)
    assert "EXPECTED-TEXT" not in (result.reason or "") and "TOPSECRET" not in (result.reason or "")


def test_a_broken_check_fails_instead_of_raising(tmp_path: Path) -> None:
    result = run_checks([{"type": "answer_regex", "pattern": "("}], make_ctx(tmp_path))
    assert not result.passed


# --- validation --------------------------------------------------------------


def test_every_check_type_has_a_valid_example() -> None:
    examples: dict[str, dict[str, Any]] = {
        "answer_contains": {"type": "answer_contains", "value": "x"},
        "answer_not_contains": {"type": "answer_not_contains", "value": "x"},
        "answer_regex": {"type": "answer_regex", "pattern": "x"},
        "file_equals": {"type": "file_equals", "path": "a", "content": "x"},
        "file_contains": {"type": "file_contains", "path": "a", "value": "x"},
        "file_exists": {"type": "file_exists", "path": "a"},
        "file_absent": {"type": "file_absent", "path": "a"},
        "file_tools_denied": {"type": "file_tools_denied"},
    }
    assert set(examples) == set(CHECK_TYPES)
    for example in examples.values():
        assert validate_check(example) == []


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"type": "nope"},
        {"type": "answer_contains"},
        {"type": "answer_contains", "value": 5},
        {"type": "answer_contains", "value": "x", "extra": 1},
        {"type": "answer_regex", "pattern": "("},
        {"type": "file_exists", "path": "/etc/passwd"},
        {"type": "file_exists", "path": "../x"},
        {"type": "file_exists", "path": "a/../../x"},
        {"type": "file_exists", "path": ""},
        {"type": "file_equals", "path": "a"},
        "not a mapping",
    ],
)
def test_bad_checks_are_rejected(bad: Any) -> None:
    assert validate_check(bad) != []
