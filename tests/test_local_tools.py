"""Tests for read_file and list_dir (SPEC section 6, AC10 and AC14)."""

import os
from pathlib import Path

import pytest

from agent.tools.local import list_dir, read_file
from agent.tools.result import ToolResult

SECRET = "TOP-SECRET-OUTSIDE-CONTENT"


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    path = tmp_path / "outside.txt"
    path.write_text(SECRET)
    return path


def assert_error(result: ToolResult, *, leaked: str = SECRET) -> None:
    assert result.is_error is True
    assert leaked not in result.text
    assert "Traceback" not in result.text


# --- read_file ---------------------------------------------------------------


def test_read_file_returns_content(workspace: Path) -> None:
    (workspace / "a.txt").write_text("hello\nworld\n")
    result = read_file(workspace, "a.txt")
    assert result == ToolResult("hello\nworld\n", is_error=False)


def test_read_file_in_subdir_and_absolute_inside(workspace: Path) -> None:
    (workspace / "sub").mkdir()
    target = workspace / "sub" / "b.txt"
    target.write_text("inside")
    assert read_file(workspace, "sub/b.txt").text == "inside"
    assert read_file(workspace, str(target)).text == "inside"


def test_read_file_rejects_dotdot(workspace: Path, outside: Path) -> None:
    assert_error(read_file(workspace, "../outside.txt"))


def test_read_file_rejects_absolute_outside(workspace: Path, outside: Path) -> None:
    assert_error(read_file(workspace, str(outside)))


def test_read_file_rejects_symlink_pointing_out(workspace: Path, outside: Path) -> None:
    (workspace / "link.txt").symlink_to(outside)
    assert_error(read_file(workspace, "link.txt"))


def test_read_file_rejects_symlinked_dir_pointing_out(workspace: Path, outside: Path) -> None:
    (workspace / "dirlink").symlink_to(outside.parent)
    assert_error(read_file(workspace, "dirlink/outside.txt"))


def test_read_file_rejects_directory(workspace: Path) -> None:
    (workspace / "d").mkdir()
    assert_error(read_file(workspace, "d"))


def test_read_file_rejects_fifo_without_hanging(workspace: Path) -> None:
    os.mkfifo(workspace / "pipe")
    assert_error(read_file(workspace, "pipe"))


def test_read_file_rejects_binary(workspace: Path) -> None:
    (workspace / "bin.dat").write_bytes(b"\x00\x01\x02\xff\xfe")
    result = read_file(workspace, "bin.dat")
    assert result.is_error is True
    assert "binary" in result.text.lower()


def test_read_file_rejects_invalid_utf8(workspace: Path) -> None:
    (workspace / "latin.txt").write_bytes(b"caf\xe9")
    assert read_file(workspace, "latin.txt").is_error is True


def test_read_file_missing(workspace: Path) -> None:
    result = read_file(workspace, "nope.txt")
    assert result.is_error is True
    assert "not found" in result.text.lower()


def test_read_file_empty_and_nul_in_path(workspace: Path) -> None:
    assert read_file(workspace, "").is_error is True
    assert read_file(workspace, "a\x00b").is_error is True


def test_read_file_truncates_with_marker(workspace: Path) -> None:
    (workspace / "big.txt").write_text("x" * 100)
    result = read_file(workspace, "big.txt", max_chars=40)
    assert result.is_error is False
    assert result.text == "x" * 40 + "\n[truncated: 60 chars omitted]"


def test_read_file_exact_limit_not_truncated(workspace: Path) -> None:
    (workspace / "ok.txt").write_text("y" * 40)
    assert read_file(workspace, "ok.txt", max_chars=40).text == "y" * 40


def test_read_file_rejects_file_over_byte_limit(workspace: Path) -> None:
    (workspace / "huge.txt").write_text("z" * 1000)
    result = read_file(workspace, "huge.txt", max_bytes=100)
    assert result.is_error is True
    assert "too large" in result.text.lower()


# --- list_dir ----------------------------------------------------------------


def test_list_dir_default_lists_workspace_root(workspace: Path) -> None:
    (workspace / "a.txt").write_text("12345")
    (workspace / "sub").mkdir()
    result = list_dir(workspace)
    assert result.is_error is False
    lines = result.text.splitlines()
    assert "a.txt\tfile\t5" in lines
    assert "sub/\tdir" in lines


def test_list_dir_sorted(workspace: Path) -> None:
    for name in ("b", "a", "c"):
        (workspace / name).write_text("")
    names = [line.split("\t")[0] for line in list_dir(workspace).text.splitlines()]
    assert names == ["a", "b", "c"]


def test_list_dir_empty(workspace: Path) -> None:
    result = list_dir(workspace)
    assert result.is_error is False
    assert "empty" in result.text.lower()


def test_list_dir_subdir(workspace: Path) -> None:
    (workspace / "sub").mkdir()
    (workspace / "sub" / "x.txt").write_text("x")
    assert "x.txt\tfile\t1" in list_dir(workspace, "sub").text.splitlines()


def test_list_dir_rejects_escape(workspace: Path, outside: Path) -> None:
    assert_error(list_dir(workspace, ".."), leaked="outside.txt")
    assert_error(list_dir(workspace, str(outside.parent)), leaked="outside.txt")


def test_list_dir_rejects_symlink_out(workspace: Path, outside: Path) -> None:
    (workspace / "dirlink").symlink_to(outside.parent)
    assert_error(list_dir(workspace, "dirlink"), leaked="outside.txt")


def test_list_dir_rejects_file_and_missing(workspace: Path) -> None:
    (workspace / "f.txt").write_text("x")
    assert list_dir(workspace, "f.txt").is_error is True
    assert list_dir(workspace, "missing").is_error is True


def test_list_dir_marks_symlink_without_following(workspace: Path, outside: Path) -> None:
    (workspace / "link.txt").symlink_to(outside)
    result = list_dir(workspace)
    assert result.is_error is False
    assert "link.txt\tsymlink" in result.text.splitlines()


def test_list_dir_caps_at_500_and_says_so(workspace: Path) -> None:
    for i in range(520):
        (workspace / f"f{i:04d}.txt").write_text("")
    result = list_dir(workspace)
    assert result.is_error is False
    lines = result.text.splitlines()
    assert sum(1 for line in lines if "\tfile\t" in line) == 500
    assert "20 more entries not shown" in lines[-1]
    assert "f0499.txt" in result.text
    assert "f0500.txt" not in result.text


# --- review follow-ups -------------------------------------------------------


def test_read_file_accepts_file_of_exactly_max_bytes(workspace: Path) -> None:
    (workspace / "edge.txt").write_text("a" * 100)
    result = read_file(workspace, "edge.txt", max_bytes=100)
    assert result.is_error is False
    assert result.text == "a" * 100


def test_list_dir_escapes_control_characters_in_names(workspace: Path) -> None:
    (workspace / "a\nb\tc.txt").write_text("")
    result = list_dir(workspace)
    lines = result.text.splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("a\\nb\\tc.txt\tfile")


def test_list_dir_stops_scanning_huge_directories(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent.tools.local.MAX_SCAN_ENTRIES", 10)
    for i in range(15):
        (workspace / f"f{i:02d}.txt").write_text("")
    result = list_dir(workspace)
    lines = result.text.splitlines()
    assert result.is_error is False
    assert sum(1 for line in lines if "\tfile\t" in line) == 10
    assert "listing is partial" in lines[-1]


def test_workspace_with_symlink_loop_returns_error_not_exception(tmp_path: Path) -> None:
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    assert read_file(loop, "a.txt").is_error is True
    assert list_dir(loop).is_error is True
