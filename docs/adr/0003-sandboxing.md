# ADR 0003: Restricted subprocess, OS sandbox and path guard, not a full security boundary

Status: accepted. Amended 2026-12-20: macOS `sandbox-exec` (no network, limited writes) and secret redaction added after a review pointed out that prompt injection could send the API key out.

## Context

`read_file`, `list_dir` and `run_python` should stay inside a workspace folder. `run_python` runs model-written code, which can loop forever, use lots of memory, print huge output, spawn processes, or touch files it should not. A real boundary needs containers or VMs. We chose a lighter approach for v1 and state plainly what it does not stop.

## Decision

File tools (`read_file`, `list_dir`):
- Resolve every path with `realpath` and require it to be inside the resolved workspace. This blocks `..`, absolute paths and symlinks pointing out.
- `read_file` accepts regular files only, checked with `stat` before opening. FIFOs, devices and directories are rejected, so a read cannot hang a worker thread.

`run_python`:
- The code goes into a temp file in a fresh temp directory outside the workspace, deleted in a `finally` block on every path. The workspace stays clean, so `list_dir` and `file_absent` checks are not disturbed.
- The child is `python -I` started through a small launcher script. The launcher sets resource limits in the child, then runs the code file with `runpy`. We do not use `preexec_fn`, which is unsafe when the parent has threads.
- Launch with `asyncio.create_subprocess_exec`, `cwd` set to the workspace, `start_new_session=True`, stdin closed.
- Environment: a minimal allowed set only (`PATH` limited to system directories, `LANG`, and `HOME` pointing at the temp directory). No API keys or tokens. A test checks this.
- Limits set by the launcher with `resource.setrlimit`: CPU seconds (timeout rounded up, plus 1), written file size (10 MB), open files (256) and address space (4 GiB). Both the soft and the hard limit are lowered, so the code cannot raise them back. Address-space limits apply on Linux and are unreliable on macOS. A limit the OS refuses is skipped, and the wall-clock timeout still applies.
- Wall-clock timeout (10 s default). On timeout, kill the whole process group.
- Output is read in chunks. Each stream holds at most `4 * max_result_chars` bytes (so multibyte text is not cut under the character cap), and the text is then truncated to `max_result_chars` with the standard marker. When a stream passes the byte cap, the child is stopped and the result says the output exceeded the cap.
- The runner never uses `proc.wait()`. In Python 3.12 it also waits for the pipes to close, so a grandchild that inherited them would stall the call. It polls `returncode`, kills the process group, keeps draining the pipes to EOF (discarding past the cap), and bounds every wait after the kill. A process that escaped with `setsid` can therefore not hang the agent, though it survives (listed below).
- `RLIMIT_NPROC` is not set. It counts every process of the user, so a low value makes `fork` fail for all code, and a high one does nothing. Fork storms are bounded only by the timeout and the group kill. The SPEC open item is closed this way.
- Result: exit code, stdout and stderr, with errors flagged (see SPEC section 6).

OS sandbox (added 2026-12-20). On macOS the child runs under `/usr/bin/sandbox-exec` with a generated profile:
- `deny network*`: no TCP, UDP or DNS, also for grandchildren. A test connects to a local listener and must fail.
- `deny file-write*` everywhere except the workspace, the scratch folder and a few device files. The code cannot delete or change files elsewhere.
- `deny file-read*` for credential folders under the real home (`.ssh`, `.aws`, `.gnupg`, `.config`, `.claude`, `.netrc`, `.docker`, `.kube`, shell histories, `.npmrc`, `.pypirc`, `.git-credentials`, `.gitconfig`, `.env` files in the home and the repository, `Library/Keychains`), then the workspace and scratch folder are allowed again, so a workspace inside one of them still works. Callers may add more folders (`deny_read`).
- `deny mach-lookup` for the keychain services (`SecurityServer`, `securityd`, `secd`, `security.agent`). Without it a sandboxed child could run `/usr/bin/security find-generic-password -w` and read keychain items (checked with a throwaway keychain). Python and `ssl` still work.
- A denied path inside the workspace (the repository's `.env` when the workspace is the repo root) is denied again after the workspace is allowed, because later profile rules win.
- The deny list also covers shell startup files and histories, which often export keys. It is a deny list, not an allow list: anything not named stays readable.
- Checked on macOS and found blocked inside the sandbox: `curl`, `nscurl`, `launchctl submit`, `osascript` running `touch`, DNS lookups. Not tested: `open`.
- Paths go in as `-D` parameters and are real paths (symlinks resolved), never pasted into the profile text.
- Where `sandbox-exec` is missing (Linux, for now) `run_python` refuses to run and says so. `AGENT_ALLOW_UNSANDBOXED_PYTHON=true` lets it run without a sandbox, but only where `sandbox-exec` is missing. Where the sandbox exists the flag has no effect, and an unsandboxed run warns and is logged with `sandboxed: false` ([ADR 0006](0006-sandbox-opt-out-only-where-missing.md), which replaced an earlier wording that let the flag switch the sandbox off everywhere).
- `TMPDIR` points at the scratch folder and `python -B` skips `.pyc` writes, because writes elsewhere are denied.

Secret redaction (same date). The registry and the run log know the secret values: `ANTHROPIC_API_KEY` and any variable forwarded to the MCP server. A tool call whose arguments contain a secret is refused before the tool runs. A secret in a tool result or an error is replaced with `[REDACTED]` before the model sees it, and the log replaces it too. Values under 8 characters are ignored.

## What this does not stop

- **Reading the agent's own secrets.** The child runs as the same OS user and can still read the parent's environment (checked on macOS: `sysctl kern.procargs2` works under the sandbox, and none of the deny rules we tried stopped it). So model-written code can recover `ANTHROPIC_API_KEY`. What changed is that it can no longer send it anywhere directly: the network is denied and writes outside the workspace are denied.
- **Leaks through the model.** The code can print the key, encoded so redaction does not match (base64, reversed, split). The model then sees it and could put it into an MCP tool argument or its answer. Redaction catches the plain value only, and the MCP tools are read-only, but a read-only call can still carry a string to a remote service. Use a key with a low spend limit that you can revoke. For stronger protection keep the key out of the process environment, or run the agent in a container or a separate OS account.
- Reading files elsewhere on disk. Only the credential folders listed above are hidden. A `.env` file in another folder is readable.
- The sandbox exists on macOS only. `sandbox-exec` is deprecated by Apple but still works.
- A grandchild that calls `setsid` or daemonizes leaves the process group and survives the kill.
- Memory limits on macOS.
- Writes inside the workspace: the code can replace or delete any file there and create symlinks. There is a per-file size limit (10 MB) but no total disk cap, and `HOME` (the scratch directory) is writable and unbounded until the run ends.
- An orphaned child if the agent process is killed with SIGKILL: the child has its own session and no parent-death signal, so only `RLIMIT_CPU` bounds it, and a sleeping child lives on.
- Native-level attacks.

This is a guard against mistakes, runaway code and the simplest key theft, not against a hostile model. The word "sandbox" in these docs means this guard and nothing stronger.

## Consequences

- Fast, no Docker, easy to test (infinite loops, big output, path escapes, FIFOs).
- Weaker isolation than a container. Run the agent in a throwaway account or container if tasks are not trusted.
- On a machine without `sandbox-exec`, `run_python` is off until the user opts out.
- The eval's path-guard task covers the file tools only. It makes no claim about code inside `run_python`.

## Upgrade path

Swap the runner for a Docker container behind the same function: `--network none`, read-only root, workspace as the only mount, memory and CPU caps. The tool interface does not change. Do this before running untrusted tasks or letting others use the agent.

## Alternatives considered

- Docker from the start: real isolation, but needs Docker and adds start-up time and complexity.
- `RestrictedPython` or in-process `exec`: weak, easy to bypass, and a crash takes down the agent.
- Linux seccomp or namespaces: platform specific, not built yet. macOS `sandbox-exec` is now used (see above).
- No `run_python`: removes the risk and a core requirement.
