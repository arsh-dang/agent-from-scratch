# ADR 0003: Restricted subprocess and path guard, not a security boundary

Status: accepted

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

## What this does not stop

- **Reading the agent's own secrets.** The child runs as the same OS user. It can read the parent's environment, for example `/proc/<ppid>/environ` on Linux or `ps eww` on macOS, and so recover `ANTHROPIC_API_KEY` and `GITHUB_TOKEN`, then send them out over the network. Scrubbing the child's own environment does not prevent this. Real protection needs a container or a separate OS account for `run_python`. Until then, treat any key in the agent's environment as readable by model-written code.
- Network access. The code can use sockets, and `curl` stays runnable if it is on the allowed `PATH`.
- Reading or writing files outside the workspace by absolute path from inside Python, if the OS user may.
- A grandchild that calls `setsid` or daemonizes leaves the process group and survives the kill.
- Memory limits on macOS.
- Writes inside the workspace: the code can replace or delete any file there and create symlinks. There is a per-file size limit (10 MB) but no total disk cap, and `HOME` (the scratch directory) is writable and unbounded until the run ends.
- An orphaned child if the agent process is killed with SIGKILL: the child has its own session and no parent-death signal, so only `RLIMIT_CPU` bounds it, and a sleeping child lives on.
- Native-level attacks.

This is a guard against mistakes and runaway code, not against a hostile model. The word "sandbox" in these docs means this guard and nothing stronger.

## Consequences

- Fast, no Docker, easy to test (infinite loops, big output, path escapes, FIFOs).
- Weaker isolation. Run the agent in a throwaway account or container if tasks are not trusted.
- The eval's path-guard task covers the file tools only. It makes no claim about code inside `run_python`.

## Upgrade path

Swap the runner for a Docker container behind the same function: `--network none`, read-only root, workspace as the only mount, memory and CPU caps. The tool interface does not change. Do this before running untrusted tasks or letting others use the agent.

## Alternatives considered

- Docker from the start: real isolation, but needs Docker and adds start-up time and complexity.
- `RestrictedPython` or in-process `exec`: weak, easy to bypass, and a crash takes down the agent.
- macOS `sandbox-exec`, or Linux seccomp or namespaces: stronger but platform specific.
- No `run_python`: removes the risk and a core requirement.
