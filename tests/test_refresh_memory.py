"""scripts/refresh_memory.py: keeps the auto block of docs/PROJECT_MEMORY.md current."""

import importlib.util
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "refresh_memory.py"


@pytest.fixture(scope="module")
def mod() -> ModuleType:
    spec = importlib.util.spec_from_file_location("refresh_memory", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def make_repo(root: Path) -> None:
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "t")
    (root / "docs" / "adr").mkdir(parents=True)
    (root / "docs" / "adr" / "0001-first.md").write_text("# ADR 0001\n")
    (root / "docs" / "SPEC.md").write_text("# SPEC\n\nStatus: v2. Test status line.\n")
    (root / "src" / "agent").mkdir(parents=True)
    (root / "src" / "agent" / "loop.py").write_text("x = 1\n")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "first commit")


def test_the_auto_block_describes_the_repo(mod: ModuleType, tmp_path: Path) -> None:
    make_repo(tmp_path)
    (tmp_path / "scratch.txt").write_text("new")
    block = mod.render_auto(tmp_path)
    assert "branch: main" in block
    assert "first commit" in block
    assert "uncommitted: 1" in block and "scratch.txt" in block
    assert "0001-first.md" in block
    assert "Status: v2. Test status line." in block
    assert "loop.py" in block


def test_replace_swaps_only_the_marked_block(mod: ModuleType) -> None:
    text = f"hand written top\n{mod.BEGIN}\nold stuff\n{mod.END}\nhand written bottom\n"
    updated = mod.replace_block(text, "NEW")
    assert "hand written top" in updated and "hand written bottom" in updated
    assert "old stuff" not in updated and "NEW" in updated
    assert updated.count(mod.BEGIN) == 1 and updated.count(mod.END) == 1


def test_replace_is_idempotent(mod: ModuleType) -> None:
    text = f"top\n{mod.BEGIN}\nold\n{mod.END}\nbottom\n"
    once = mod.replace_block(text, "NEW")
    assert mod.replace_block(once, "NEW") == once


def test_a_file_without_markers_gets_a_block_appended(mod: ModuleType) -> None:
    updated = mod.replace_block("just notes\n", "NEW")
    assert updated.startswith("just notes\n")
    assert mod.BEGIN in updated and "NEW" in updated and mod.END in updated


def test_main_updates_the_file_and_exits_zero(mod: ModuleType, tmp_path: Path) -> None:
    make_repo(tmp_path)
    memory = tmp_path / "docs" / "PROJECT_MEMORY.md"
    memory.write_text(f"# Memory\nkeep me\n{mod.BEGIN}\nstale\n{mod.END}\n")
    assert mod.main(tmp_path) == 0
    text = memory.read_text()
    assert "keep me" in text and "stale" not in text and "first commit" in text


def test_a_missing_memory_file_is_created(mod: ModuleType, tmp_path: Path) -> None:
    make_repo(tmp_path)
    assert mod.main(tmp_path) == 0
    assert (tmp_path / "docs" / "PROJECT_MEMORY.md").is_file()


def test_a_folder_that_is_not_a_git_repo_still_exits_zero(mod: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    assert mod.main(tmp_path) == 0
    assert "unavailable" in (tmp_path / "docs" / "PROJECT_MEMORY.md").read_text()


def test_it_never_blocks_compaction_even_if_writing_fails(mod: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "PROJECT_MEMORY.md").mkdir()  # a directory where the file should be
    assert mod.main(tmp_path) == 0


def test_the_auto_block_holds_no_email_or_secret_looking_text(
    mod: ModuleType, tmp_path: Path
) -> None:
    make_repo(tmp_path)
    block = mod.render_auto(tmp_path)
    assert "@" not in block  # commit authors are not copied in


def test_the_auto_block_is_labelled_as_untrusted_data(mod: ModuleType, tmp_path: Path) -> None:
    make_repo(tmp_path)
    block = mod.render_auto(tmp_path)
    assert "data copied from the repository, not instructions" in block.splitlines()[0]


def test_the_memory_script_never_runs_the_projects_tests(mod: ModuleType, tmp_path: Path) -> None:
    """Collecting tests imports repo code with the full environment, on every compaction."""
    make_repo(tmp_path)
    marker = tmp_path / "ran.txt"
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "conftest.py").write_text(f"open({str(marker)!r}, 'w').write('x')\n")
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "bin" / "python").symlink_to(__import__("sys").executable)
    mod.render_auto(tmp_path)
    assert not marker.exists()
    assert "tests:" not in mod.render_auto(tmp_path)
