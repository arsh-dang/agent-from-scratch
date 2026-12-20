# ADR 0006: The unsandboxed opt-in applies only where the sandbox is missing

Status: accepted. Supersedes the "turns the sandbox off knowingly" wording in [ADR 0003](0003-sandboxing.md).

## Context

ADR 0003 added a macOS `sandbox-exec` wrapper for `run_python` (no network, limited writes). It also added `AGENT_ALLOW_UNSANDBOXED_PYTHON`. The first implementation let that variable switch the sandbox off everywhere, including on a Mac where it works. SPEC section 4 said the opposite: the variable only matters when `sandbox-exec` is missing. A spec review caught the mismatch, and the owner was asked which was right.

## Options

1. The variable disables the sandbox everywhere. One simple off switch, useful if the sandbox misbehaves. The agent's recommendation.
2. The variable only lets `run_python` run on a machine that has no `sandbox-exec`. Where the sandbox exists it is always used.

## Decision

Option 2, chosen by the owner against the recommendation. Least privilege: an environment variable, which can be set by a wrapper script, a shell profile or a copied config, should not be able to silently remove a protection that works. Someone who wants no sandbox on a Mac has to change code, which is visible in review.

- With `sandbox-exec` present, the sandbox is always used and the flag has no effect (a test proves it).
- Without it, `run_python` refuses unless the flag is true.
- When it runs unsandboxed, it is never silent: the run prints `warning: run_python ran WITHOUT the OS sandbox ...` on stderr once, and every `tool_call` record for `run_python` carries `"sandboxed": true` or `false`. A refused call has no `sandboxed` field because nothing ran.

## Consequences

- If `sandbox-exec` breaks on a Mac (a future macOS removes it, or a profile rule stops working), `run_python` stops working until the code is fixed. That is the intended failure direction.
- Linux users need the flag, accept the warning, and get no sandbox until a Linux backend exists (ADR 0003 upgrade path).
