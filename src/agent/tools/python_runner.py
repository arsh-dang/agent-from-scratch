"""run_python: run model-written code in a restricted subprocess (ADR 0003).

On macOS the child runs under `sandbox-exec`: no network, writes only in the workspace and the
scratch folder, and a few secret folders cannot be read. That stops a prompt injection from
sending the API key out over the network. It is still not a security boundary: other files stay
readable, and the child can read the agent's own environment. Where `sandbox-exec` is missing the
code is not run unless the user opted in (`AGENT_ALLOW_UNSANDBOXED_PYTHON`), and the opt-in never
switches off a sandbox that exists.
"""

import asyncio
import contextlib
import math
import os
import shutil
import signal
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

from agent.tools.result import DEFAULT_MAX_CHARS, ToolResult, error, truncate

LAUNCHER = Path(__file__).with_name("_launcher.py")
SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")
# Folders under the real home that hold credentials. Reads are denied there.
SECRET_HOME_DIRS = (
    ".ssh", ".aws", ".gnupg", ".config", ".claude", ".netrc", ".docker", ".kube",
    ".env", ".env.local", ".npmrc", ".pypirc", ".git-credentials", ".gitconfig",
    ".zsh_history", ".bash_history", ".python_history", "Library/Keychains",
    ".zshenv", ".zprofile", ".zshrc", ".bash_profile", ".bashrc", ".profile", ".terraform.d",
)  # fmt: skip
REPO_ROOT = Path(__file__).resolve().parents[3]
REPO_SECRET_FILES = (".env", ".env.local")
# Keychain services: without this `security find-generic-password` reads the login keychain.
_DENIED_MACH_SERVICES = (
    "com.apple.SecurityServer",
    "com.apple.securityd",
    "com.apple.secd",
    "com.apple.security.agent",
)
_DEVICE_WRITES = ("/dev/null", "/dev/dtracehelper", "/dev/tty", "/dev/stdout", "/dev/stderr")
NO_SANDBOX_MESSAGE = (
    "run_python is disabled: the OS sandbox (sandbox-exec) is not available here, and running "
    "model-written code without it could leak secrets. Set AGENT_ALLOW_UNSANDBOXED_PYTHON=true "
    "to run it anyway on this machine."
)
READ_CHUNK = 65_536
DRAIN_GRACE_S = 1.0
POLL_S = 0.02


async def run_python(
    workspace: Path,
    code: str,
    *,
    timeout_s: float = 10,
    max_chars: int = DEFAULT_MAX_CHARS,
    deny_read: Sequence[Path] = (),
    allow_unsandboxed: bool = False,
) -> ToolResult:
    """Run `code` with the workspace as cwd. Never raises; failures are error results."""
    if not code.strip():
        return error("code must not be empty")
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        return error("timeout must be a finite number greater than 0")
    if not workspace.is_dir():
        return error("workspace directory not found")
    # The flag only matters where the sandbox is missing: it never turns a working one off.
    use_sandbox = SANDBOX_EXEC.is_file()
    if not use_sandbox and not allow_unsandboxed:
        return error(NO_SANDBOX_MESSAGE)

    try:
        scratch = Path(tempfile.mkdtemp(prefix="agent-py-"))  # outside the workspace
    except OSError as exc:
        return error(f"could not create a scratch directory: {exc.strerror or 'OSError'}")
    proc: asyncio.subprocess.Process | None = None
    readers: list[asyncio.Task[None]] = []
    killed = False
    try:
        code_file = scratch / "main.py"
        try:
            code_file.write_text(code, encoding="utf-8")
        except (OSError, UnicodeEncodeError) as exc:
            return error(f"could not write the code file: {type(exc).__name__}")
        env = {
            "PATH": "/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "HOME": str(scratch),
            "TMPDIR": str(scratch),
        }
        wrapper = _sandbox_prefix(workspace, scratch, deny_read) if use_sandbox else []
        try:
            proc = await asyncio.create_subprocess_exec(
                *wrapper,
                sys.executable,
                "-B",  # no .pyc writes: the sandbox allows writes only in the workspace and scratch
                "-I",
                "-X",
                "utf8",
                str(LAUNCHER),
                str(code_file),
                str(math.ceil(timeout_s) + 1),
                cwd=workspace,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,  # own process group, so one kill reaches children
            )
        except OSError as exc:
            return error(f"could not start python: {exc.strerror or type(exc).__name__}")

        cap = max_chars * 4  # bytes held per stream; characters are cut to max_chars later
        overflow = asyncio.Event()
        out, err = bytearray(), bytearray()
        assert proc.stdout is not None and proc.stderr is not None
        readers = [
            asyncio.create_task(_drain(proc.stdout, out, cap, overflow)),
            asyncio.create_task(_drain(proc.stderr, err, cap, overflow)),
        ]

        # Not `proc.wait()`: it also waits for the pipes to close, and a grandchild that
        # inherited them would stall us until the timeout. `returncode` is set at exit.
        deadline = asyncio.get_running_loop().time() + timeout_s
        while proc.returncode is None and not overflow.is_set():
            if asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(POLL_S)
        timed_out = proc.returncode is None and not overflow.is_set()
        exceeded = overflow.is_set()

        _kill_group(proc)  # also removes children that outlived the parent
        killed = True
        await _await_exit(proc)
        await asyncio.wait(readers, timeout=DRAIN_GRACE_S)
        return _format(
            proc.returncode, out, err, timed_out, exceeded, timeout_s, max_chars, use_sandbox
        )
    finally:
        if proc is not None:
            if not killed:  # cancelled or failed before the normal kill; never kill twice
                _kill_group(proc)
            _close_transport(proc)
        for reader in readers:
            reader.cancel()
        _remove_tree(scratch)


def default_denied_paths() -> list[Path]:
    """Files and folders `run_python` code may not read: credentials under the real home, and the
    repository's own `.env` files (the usual place for `ANTHROPIC_API_KEY`)."""
    home = Path.home()
    paths = [home / name for name in SECRET_HOME_DIRS] + [REPO_ROOT / n for n in REPO_SECRET_FILES]
    # Sign-in files the SDK reads: the config folder (default is under .config, covered above) and
    # a workload-identity token file. A profile's own `credentials_path` override is not covered.
    for name in ("ANTHROPIC_CONFIG_DIR", "ANTHROPIC_IDENTITY_TOKEN_FILE"):
        value = os.environ.get(name)
        if value:
            paths.append(Path(value).expanduser().resolve())
    return paths


def _real(path: Path) -> str:
    return os.path.realpath(path)


def _sandbox_prefix(workspace: Path, scratch: Path, deny_read: Sequence[Path]) -> list[str]:
    """`sandbox-exec` arguments that run the next command with no network and limited writes.

    Paths are passed as `-D` parameters, never pasted into the profile, so a path cannot inject
    profile syntax. Later rules win in the profile, so the workspace and scratch folder are
    allowed again after the read denials (a workspace may sit inside a denied folder).
    """
    denied = [_real(p) for p in [*default_denied_paths(), *deny_read]]
    params = {"WS": _real(workspace), "SCRATCH": _real(scratch)}
    rules = [
        "(version 1)",
        "(allow default)",
        "(deny network*)",
        "(deny mach-lookup "
        + " ".join(f'(global-name "{n}")' for n in _DENIED_MACH_SERVICES)
        + ")",
        "(deny file-write* (require-not (require-any "
        '(subpath (param "WS")) (subpath (param "SCRATCH")) '
        + " ".join(f'(literal "{device}")' for device in _DEVICE_WRITES)
        + ")))",
    ]
    for index, path in enumerate(denied):
        params[f"DENY{index}"] = path
        rules.append(f'(deny file-read* (subpath (param "DENY{index}")))')
    rules.append('(allow file-read* (subpath (param "WS")) (subpath (param "SCRATCH")))')
    # Later rules win, so a denied path that lies inside the workspace (the repo's .env when the
    # workspace is the repo root) must be denied again after the workspace was allowed.
    roots = [Path(params["WS"]), Path(params["SCRATCH"])]
    for index, path in enumerate(denied):
        if any(Path(path).is_relative_to(root) for root in roots):
            rules.append(f'(deny file-read* (subpath (param "DENY{index}")))')
    command = [str(SANDBOX_EXEC)]
    for name, value in params.items():
        command += ["-D", f"{name}={value}"]
    return [*command, "-p", "\n".join(rules)]


async def _drain(
    stream: asyncio.StreamReader, buffer: bytearray, cap: int, overflow: asyncio.Event
) -> None:
    """Read a stream to EOF, holding at most `cap` bytes and flagging when more arrives.

    It keeps reading (and discarding) after the cap: if nobody drained the pipe, it would never
    reach EOF and the process transport would never close.
    """
    while chunk := await stream.read(READ_CHUNK):
        room = max(cap - len(buffer), 0)
        buffer.extend(chunk[:room])
        if len(chunk) > room:
            overflow.set()


async def _await_exit(proc: asyncio.subprocess.Process) -> None:
    """Wait briefly for the exit status. Never `proc.wait()`: a process that escaped the group
    (setsid) can hold the pipes open forever, and that must not stall the agent."""
    for _ in range(int(DRAIN_GRACE_S * 2 / POLL_S)):
        if proc.returncode is not None:
            return
        await asyncio.sleep(POLL_S)


def _close_transport(proc: asyncio.subprocess.Process) -> None:
    """Release the pipe file descriptors even if a process that escaped the group keeps them open.

    asyncio has no public call for this, hence the private attribute.
    """
    transport = getattr(proc, "_transport", None)
    if transport is not None:
        with contextlib.suppress(Exception):
            transport.close()


def _remove_tree(path: Path) -> None:
    """Delete `path`, even if the code left a directory with no permissions inside it."""
    for root, dirs, _files in os.walk(path):  # top-down: fix modes before descending
        for name in dirs:
            with contextlib.suppress(OSError):
                os.chmod(Path(root) / name, 0o700)
    shutil.rmtree(path, ignore_errors=True)


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


def _format(
    returncode: int | None,
    out: bytearray,
    err: bytearray,
    timed_out: bool,
    exceeded: bool,
    timeout_s: float,
    max_chars: int,
    sandboxed: bool,
) -> ToolResult:
    lines = []
    if timed_out:
        lines.append(f"timed out after {timeout_s:g} s")
    if exceeded:
        lines.append(f"[output exceeded {max_chars} chars; process stopped]")
    lines.append(f"exit code: {returncode}")
    for label, data in (("stdout", out), ("stderr", err)):
        text = truncate(data.decode("utf-8", errors="replace"), max_chars)
        lines += [f"--- {label} ---", text]
    failed = timed_out or exceeded or returncode != 0
    return ToolResult("\n".join(lines), is_error=failed, sandboxed=sandboxed)
