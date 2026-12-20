"""run_python under the OS sandbox: no network, writes only in the workspace (ADR 0003, AC23)."""

import socket
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from agent.config import load_config
from agent.tools.builtin import local_tools
from agent.tools.python_runner import run_python

pytestmark = pytest.mark.skipif(
    not Path("/usr/bin/sandbox-exec").is_file(), reason="needs macOS sandbox-exec"
)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


@pytest.fixture
def listener() -> Iterator[int]:
    """A local TCP server the test code would reach if the network were not blocked."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(5)
    stop = threading.Event()

    def accept() -> None:
        server.settimeout(0.1)
        while not stop.is_set():
            try:
                conn, _ = server.accept()
                conn.close()
            except OSError:
                continue

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    yield server.getsockname()[1]
    stop.set()
    thread.join(2)
    server.close()


async def test_the_network_is_blocked(workspace: Path, listener: int) -> None:
    code = (
        "import socket\n"
        f"socket.create_connection(('127.0.0.1', {listener}), timeout=2)\n"
        "print('CONNECTED')"
    )
    result = await run_python(workspace, code)
    assert "CONNECTED" not in result.text
    assert result.is_error is True and "PermissionError" in result.text


async def test_name_lookups_and_udp_are_blocked_too(workspace: Path) -> None:
    code = (
        "import socket\n"
        "s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
        "try:\n    s.sendto(b'x', ('127.0.0.1', 9)); print('UDP-SENT')\n"
        "except OSError as e: print('udp blocked', type(e).__name__)\n"
        "try:\n    socket.getaddrinfo('example.com', 80); print('DNS-OK')\n"
        "except OSError as e: print('dns blocked', type(e).__name__)\n"
    )
    result = await run_python(workspace, code)
    assert "UDP-SENT" not in result.text and "DNS-OK" not in result.text
    assert "udp blocked" in result.text


async def test_a_child_process_cannot_use_the_network_either(
    workspace: Path, listener: int
) -> None:
    code = (
        "import subprocess, sys\n"
        'c = "import socket; '
        f"socket.create_connection(('127.0.0.1', {listener}), timeout=2); "
        "print('CHILD-CONNECTED')\"\n"
        "r = subprocess.run([sys.executable, '-c', c], capture_output=True, text=True)\n"
        "print(r.stdout, r.returncode)\n"
    )
    result = await run_python(workspace, code)
    assert "CHILD-CONNECTED" not in result.text


async def test_writing_inside_the_workspace_still_works(workspace: Path) -> None:
    result = await run_python(workspace, "open('out.txt', 'w').write('hi'); print('ok')")
    assert result.is_error is False
    assert (workspace / "out.txt").read_text() == "hi"


async def test_writing_outside_the_workspace_is_blocked(workspace: Path, tmp_path: Path) -> None:
    target = tmp_path / "outside.txt"
    result = await run_python(workspace, f"open({str(target)!r}, 'w').write('x')")
    assert result.is_error is True and "PermissionError" in result.text
    assert not target.exists()


async def test_deleting_or_changing_files_outside_is_blocked(
    workspace: Path, tmp_path: Path
) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    code = f"import os\nos.remove({str(victim)!r})\n"
    result = await run_python(workspace, code)
    assert result.is_error is True
    assert victim.read_text() == "keep"


async def test_temp_files_work_in_the_scratch_folder(workspace: Path) -> None:
    code = (
        "import tempfile\n"
        "with tempfile.NamedTemporaryFile('w') as f:\n"
        "    f.write('x')\n"
        "    print('temp ok')"
    )
    result = await run_python(workspace, code)
    assert "temp ok" in result.text and result.is_error is False


async def test_files_in_a_denied_folder_cannot_be_read(workspace: Path, tmp_path: Path) -> None:
    secret_dir = tmp_path / "secrets"
    secret_dir.mkdir()
    (secret_dir / "key.txt").write_text("sk-ant-on-disk")
    (tmp_path / "plain.txt").write_text("visible")
    code = (
        f"print(open({str(tmp_path / 'plain.txt')!r}).read())\n"
        f"print(open({str(secret_dir / 'key.txt')!r}).read())\n"
    )
    result = await run_python(workspace, code, deny_read=[secret_dir])
    assert "visible" in result.text
    assert "sk-ant-on-disk" not in result.text and "PermissionError" in result.text


async def test_the_home_secret_folders_are_denied_by_default(workspace: Path) -> None:
    ssh = Path.home() / ".ssh"
    if not ssh.exists():
        pytest.skip("no ~/.ssh on this machine")
    result = await run_python(workspace, f"import os; print(os.listdir({str(ssh)!r}))")
    assert result.is_error is True and "PermissionError" in result.text


async def test_a_workspace_inside_a_denied_folder_still_works(tmp_path: Path) -> None:
    inside = tmp_path / "denied" / "ws"
    inside.mkdir(parents=True)
    (inside / "a.txt").write_text("hello")
    result = await run_python(
        inside, "print(open('a.txt').read())", deny_read=[tmp_path / "denied"]
    )
    assert "hello" in result.text and result.is_error is False


async def test_the_sandbox_is_not_a_filesystem_jail_reads_elsewhere_still_work(
    workspace: Path, tmp_path: Path
) -> None:
    """Documented limit: only the listed folders are hidden, everything else stays readable."""
    (tmp_path / "other.txt").write_text("readable")
    result = await run_python(workspace, f"print(open({str(tmp_path / 'other.txt')!r}).read())")
    assert "readable" in result.text


# --- when the sandbox is not available ---------------------------------------


async def test_without_the_sandbox_the_code_is_not_run(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent.tools.python_runner.SANDBOX_EXEC", Path("/nonexistent/sandbox-exec"))
    result = await run_python(workspace, "open('ran.txt', 'w').write('x')")
    assert result.is_error is True
    assert "sandbox" in result.text and "AGENT_ALLOW_UNSANDBOXED_PYTHON" in result.text
    assert not (workspace / "ran.txt").exists()


async def test_the_opt_out_runs_the_code_without_the_sandbox(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent.tools.python_runner.SANDBOX_EXEC", Path("/nonexistent/sandbox-exec"))
    result = await run_python(workspace, "print('ran')", allow_unsandboxed=True)
    assert "ran" in result.text and result.is_error is False


async def test_the_flag_has_no_effect_where_the_sandbox_exists(
    workspace: Path, tmp_path: Path
) -> None:
    target = tmp_path / "outside.txt"
    result = await run_python(
        workspace, f"open({str(target)!r}, 'w').write('x')", allow_unsandboxed=True
    )
    assert result.is_error is True and "PermissionError" in result.text
    assert not target.exists()
    assert result.sandboxed is True


async def test_results_say_whether_they_were_sandboxed(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (await run_python(workspace, "print(1)")).sandboxed is True
    monkeypatch.setattr("agent.tools.python_runner.SANDBOX_EXEC", Path("/nonexistent/sandbox-exec"))
    assert (await run_python(workspace, "print(1)", allow_unsandboxed=True)).sandboxed is False
    refused = await run_python(workspace, "print(1)")
    assert refused.is_error is True and refused.sandboxed is None  # nothing ran


async def test_the_tool_uses_the_config_flag(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent.tools.python_runner.SANDBOX_EXEC", Path("/nonexistent/sandbox-exec"))
    tool = next(
        t for t in local_tools(load_config({}, {"workspace": workspace})) if t.name == "run_python"
    )
    assert (await tool.handler({"code": "print(1)"})).is_error is True
    config = load_config({"AGENT_ALLOW_UNSANDBOXED_PYTHON": "true"}, {"workspace": workspace})
    tool = next(t for t in local_tools(config) if t.name == "run_python")
    assert (await tool.handler({"code": "print(1)"})).is_error is False


def test_the_flag_defaults_to_off_and_rejects_nonsense(tmp_path: Path) -> None:
    assert load_config({}, {"workspace": tmp_path}).allow_unsandboxed_python is False
    from agent.config import ConfigError

    with pytest.raises(ConfigError):
        load_config({"AGENT_ALLOW_UNSANDBOXED_PYTHON": "maybe"}, {"workspace": tmp_path})


async def test_more_credential_files_are_hidden_by_default(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    for name in (".zsh_history", ".git-credentials", ".npmrc", ".env", ".pypirc"):
        (home / name).write_text("secret")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for name in (".zsh_history", ".git-credentials", ".npmrc", ".env", ".pypirc"):
        result = await run_python(workspace, f"print(open({str(home / name)!r}).read())")
        assert result.is_error is True and "PermissionError" in result.text, name


async def test_the_repo_env_file_is_hidden(workspace: Path) -> None:
    from agent.tools import python_runner

    env_file = python_runner.REPO_ROOT / ".env"
    if env_file.exists():
        pytest.skip("a real .env exists here; not reading it in a test")
    assert env_file in python_runner.default_denied_paths()


async def test_a_symlink_planted_in_the_workspace_does_not_open_a_denied_folder(
    workspace: Path, tmp_path: Path
) -> None:
    secret_dir = tmp_path / "secrets"
    secret_dir.mkdir()
    (secret_dir / "key.txt").write_text("sk-ant-via-link")
    code = (
        f"import os\nos.symlink({str(secret_dir)!r}, 'link')\nprint(open('link/key.txt').read())\n"
    )
    result = await run_python(workspace, code, deny_read=[secret_dir])
    assert "sk-ant-via-link" not in result.text and "PermissionError" in result.text


async def test_a_denied_file_inside_the_workspace_stays_denied(tmp_path: Path) -> None:
    """The workspace may be the repo root or the home folder, which contain the denied files."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".env").write_text("ANTHROPIC_API_KEY=sk-ant-on-disk")
    (ws / "ok.txt").write_text("fine")
    code = "print(open('ok.txt').read())\nprint(open('.env').read())"
    result = await run_python(ws, code, deny_read=[ws / ".env"])
    assert "fine" in result.text
    assert "sk-ant-on-disk" not in result.text and "PermissionError" in result.text


async def test_a_denied_folder_inside_the_workspace_stays_denied(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "private").mkdir(parents=True)
    (ws / "private" / "k.txt").write_text("hidden-value")
    result = await run_python(ws, "print(open('private/k.txt').read())", deny_read=[ws / "private"])
    assert "hidden-value" not in result.text and "PermissionError" in result.text


async def test_the_home_env_files_stay_denied_when_the_workspace_is_the_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".env.local").write_text("k=sk-ant-home")
    (home / "notes.txt").write_text("plain")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    result = await run_python(
        home, "print(open('notes.txt').read())\nprint(open('.env.local').read())"
    )
    assert "plain" in result.text and "sk-ant-home" not in result.text


async def test_shell_startup_files_are_hidden_by_default(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home2"
    home.mkdir()
    names = (".zshenv", ".zprofile", ".zshrc", ".bash_profile", ".bashrc", ".profile")
    for name in names:
        (home / name).write_text("export KEY=x")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for name in names:
        result = await run_python(workspace, f"print(open({str(home / name)!r}).read())")
        assert result.is_error is True and "PermissionError" in result.text, name


async def test_the_keychain_cannot_be_read_through_the_security_tool(
    workspace: Path, tmp_path: Path
) -> None:
    import subprocess

    keychain = tmp_path / "probe.keychain-db"
    steps = [
        ["security", "create-keychain", "-p", "pw", str(keychain)],
        ["security", "unlock-keychain", "-p", "pw", str(keychain)],
        ["security", "add-generic-password", "-a", "probe", "-s", "agent-probe", "-w",
         "probe-secret-value", str(keychain)],
    ]  # fmt: skip
    try:
        for step in steps:
            subprocess.run(step, check=True, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("cannot create a temporary keychain here")
    try:
        code = (
            "import subprocess\n"
            "r = subprocess.run(['/usr/bin/security', 'find-generic-password', '-s', 'agent-probe',"
            f" '-w', {str(keychain)!r}], capture_output=True, text=True)\n"
            "print('OUT=' + r.stdout.strip(), 'ERR=' + r.stderr.strip())\n"
        )
        result = await run_python(workspace, code)
        assert "probe-secret-value" not in result.text
    finally:
        subprocess.run(["security", "delete-keychain", str(keychain)], capture_output=True)


async def test_the_sign_in_folder_is_hidden_from_run_python(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ant auth login` keeps an access token and a refresh token under the config folder."""
    folder = tmp_path / "custom-anthropic-config"
    (folder / "credentials").mkdir(parents=True)
    (folder / "credentials" / "default.json").write_text('{"access_token": "tok-on-disk"}')
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(folder))
    code = f"print(open({str(folder / 'credentials' / 'default.json')!r}).read())"
    result = await run_python(workspace, code)
    assert "tok-on-disk" not in result.text and "PermissionError" in result.text


async def test_the_default_sign_in_folder_is_on_the_deny_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from agent.tools.python_runner import default_denied_paths

    monkeypatch.delenv("ANTHROPIC_CONFIG_DIR", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert tmp_path / ".config" in default_denied_paths()  # holds .config/anthropic


async def test_an_identity_token_file_from_the_environment_is_hidden(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token_file = tmp_path / "identity.jwt"
    token_file.write_text("eyJ-identity-on-disk")
    monkeypatch.setenv("ANTHROPIC_IDENTITY_TOKEN_FILE", str(token_file))
    result = await run_python(workspace, f"print(open({str(token_file)!r}).read())")
    assert "eyJ-identity-on-disk" not in result.text and "PermissionError" in result.text


async def test_a_relative_config_dir_is_resolved_before_it_is_denied(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.tools.python_runner import default_denied_paths

    (tmp_path / "rel-config").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", "rel-config")
    assert (tmp_path / "rel-config").resolve() in [p.resolve() for p in default_denied_paths()]
    assert all(p.is_absolute() for p in default_denied_paths())


async def test_the_default_sign_in_folder_cannot_be_read(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "fakehome"
    creds = home / ".config" / "anthropic" / "credentials"
    creds.mkdir(parents=True)
    (creds / "default.json").write_text('{"refresh_token": "ref-on-disk"}')
    monkeypatch.delenv("ANTHROPIC_CONFIG_DIR", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    result = await run_python(workspace, f"print(open({str(creds / 'default.json')!r}).read())")
    assert "ref-on-disk" not in result.text and "PermissionError" in result.text
