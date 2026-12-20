# Build log

Short notes on decisions made while building, oldest first, with the commits they came from. The SPEC and ADRs hold the rules. This file records why they changed.

## 2026-12-18: spec first (64529d3, df5c0a8)

The project started with an interview, then `docs/SPEC.md`, a short `CLAUDE.md`, `docs/ARCHITECTURE.md` with a Mermaid loop diagram, and ADRs 0001 to 0004 (no framework, MCP over stdio with an allowlist, a restricted subprocess instead of a container, API billing instead of a subscription). Code came after the spec, and each feature after its failing tests. A later spec commit added the Sonnet 5.5 request rules: no `temperature`, `top_p` or `top_k`, no `thinking: disabled`, no forced `tool_choice` (all return 400), `between_tools` thinking at `medium` effort by default, and the stop reasons that need handling, such as `refusal` and `pause_turn`.

## 2026-12-18: file tools and the readOnlyHint item (027fe45, 3313986, 97eb972)

`read_file` and `list_dir` came first, with a path guard that resolves real paths and requires them to stay inside the workspace, so `..`, absolute paths and symlinks that point out are rejected. `read_file` accepts regular files only, so a FIFO cannot hang a worker thread. The MCP open item closed when `readOnlyHint` and `openWorldHint` were added to both mcp-github-tools tools (in that repository, commit `25c6471`), which let the agent keep the read-only-hint check on. Config and the price table followed. Prices live only in `src/agent/pricing.py`, and tests compute expected costs through `cost_usd` instead of copying price numbers.

## 2026-12-19: the API client, `run_python` and the registry (77d1c3d, cbaffa0, ff4507e)

The API client wraps the SDK with the SDK's own retries off, so every attempt is ours and gets logged. It makes 5 attempts with full-jitter backoff that never waits less than `retry-after`, and it never logs exception text, only the type name and a short reason. `run_python` runs in a temp directory outside the workspace, through a small launcher that sets resource limits in the child (not `preexec_fn`), with a wall-clock timeout and a process-group kill. Python 3.12's `proc.wait()` also waits for the pipes to close, so a grandchild holding them would stall the call. The runner polls `returncode` instead. ADR 0003 states plainly that this is a guard, not a security boundary. The registry became the single door the loop uses: it validates arguments with a small JSON-schema checker, applies timeouts and truncation, and turns every failure into an error result.

## 2026-12-19: run log, loop, MCP client and CLI (667c228, 6076ad1, ef1c706, d3a4d47)

The run log writes one JSONL file per run with per-step tokens and cost, mode 0600, and guarantees exactly one `run_end`. The loop checks time, then cost, then steps before each step, appends the assistant's content unchanged, and gives every `tool_use` exactly one `tool_result`. The MCP client exposes a tool only if it is allowlisted and marked read-only, caps names, descriptions, schemas and results, and disables itself if the connection dies. The CLI maps final statuses to exit codes (0, 1, 2, 130) and owns cleanup, including a real Ctrl-C that leaves no server process behind. Reviewer subagents ran before each commit and caught real problems, for example setup errors that escaped without a `run_end` and argument-parser messages that echoed what the user typed (both fixed with tests first, see the entry below).

## 2026-12-20: spec and code disagreed on config errors

SPEC section 5 step 1 said a config failure ends the run with status `error` and reason `config`. The CLI instead exits with code 2 and writes no log, which matches SPEC section 4, AC20 and the missing-key rule. A spec review caught the mismatch.

Decision: the code was right. Config errors happen before a run exists, so there is no log and no `run_end`. We removed the `config` reason from the SPEC, added a note that config errors exit 2 before any log is created, and recorded the choice in [ADR 0005](adr/0005-config-errors-exit-before-logging.md).

Added tests that each kind of config error exits 2, prints `agent: error:` plus a message naming the problem, never echoes the rejected value, and creates no log directory. The tests passed on first run because the behaviour already existed. They now pin it.

Follow-up from the same review round: the argument parser echoed bad values (`invalid int value: 'abc'`) and any unknown flag, so a mistyped `--api-key=...` would have printed the key. `--max-steps` is now validated by the config layer, which never echoes values, abbreviated flags are off, and a re-review found that argparse echoes typed text in more messages than the unknown-argument one (`ignored explicit argument 'X'` for `--no-mcp=X`). So the parser no longer passes its text through: two fixed message shapes are allowed, everything else is one generic message.

## 2026-12-20: key theft through run_python, and the eval script

A side review pointed out that model-written code in `run_python` could read `ANTHROPIC_API_KEY` and send it out, and that a prompt injection (a file or MCP result) could ask for exactly that. ADR 0003 already admitted it. We chose to reduce it before any real run instead of only documenting it.

What we tried. Dropping the key from the child's environment does nothing: the child can read the parent's. On macOS `sandbox-exec` does block the network and writes outside the workspace, and that is now the default for `run_python`. It does not hide the parent's environment: `sysctl kern.procargs2` still worked under every deny rule we tried, so the ADR says so. We added redaction instead: the registry refuses tool arguments holding a secret and replaces secrets in results, and the run log replaces them too. Encoded leaks through the model are the remaining gap, so the advice is a low-limit, revocable key. Without `sandbox-exec`, `run_python` refuses to run unless the user opts out.

The eval script came in the same stretch: logic in `src/agent/evals/`, a thin `evals/run_evals.py`, 10 tasks, a `--yes` guard for paid runs. Shared wiring moved to `runner.py` and the safe argument parser to `argparse_safe.py`.

## 2026-12-20: the sandbox opt-out, decided against the agent's recommendation

The first sandbox code let `AGENT_ALLOW_UNSANDBOXED_PYTHON=true` switch the sandbox off even on a Mac where it works. SPEC section 4 said the flag only applies where `sandbox-exec` is missing. A spec review flagged the mismatch, and I asked which was right. My recommendation was the code: one simple off switch. The owner chose the spec.

Their reasoning, which we adopted: least privilege. An environment variable can be set by a wrapper script or a copied config, and it should not silently disable a protection that works. So the sandbox is always used where it exists, the flag only allows running where it is missing, and an unsandboxed run warns on stderr and logs `sandboxed: false` so it is never silent. Recorded in [ADR 0006](adr/0006-sandbox-opt-out-only-where-missing.md). The cost is that a broken `sandbox-exec` stops `run_python` until the code is fixed, which is the intended failure direction.

The same review round also checked a claim that `launchctl submit`, `osascript` and DNS could get around the sandbox. On this Mac the sandbox blocked all three: the `launchctl` command worked when run outside it and failed inside it. `open` was not tested. The default deny list grew (shell histories, `.npmrc`, `.pypirc`, git credentials, `.env` files, keychains).

A second security review found two real holes, both fixed with tests first. The workspace read-allow came after the read-denies, so a workspace that contained a denied path (the repo root holding `.env`) cancelled the deny. And a sandboxed child could read keychain items through `/usr/bin/security`, because mach lookups were open (confirmed with a throwaway keychain). Also removed: the memory script's pytest collection, which would have imported repo test code with the full environment on every compaction.

## 2026-12-20: CLI sign-in as a credential

The owner pasted the Claude Platform authentication page, which describes `ant auth login`: a short-lived token for one workspace, no key to copy. It fits the key-theft concern, because nothing long-lived has to sit in the agent's environment. `make_client` now accepts the API key or whatever the SDK finds for a sign-in, resolves it once at startup so a bad sign-in is a config error before any log, and never passes on the SDK's error text (it can quote file contents). The profile folder holds a refresh token as well, so it is on the `run_python` read-deny list, including a custom `ANTHROPIC_CONFIG_DIR`. A shared test fixture points the SDK at an empty folder so a developer's real sign-in never changes test results. ADR 0004 amended. Not yet checked against a real sign-in: the `ant` CLI is not installed here, so only fake profiles were tested.

Review follow-ups on the sign-in: it only applies to the real process environment (the SDK reads `os.environ`, so a caller-built mapping must not borrow it), `ANTHROPIC_AUTH_TOKEN` is accepted and treated as a secret (a default I chose, the owner can reverse it), the identity-token file and a relative config dir are on the read-deny list, and an expired token that cannot refresh is a config error that quotes nothing.

## 2026-12-20: first real run

Signed in with `ant auth login` (installer ran through Homebrew), confirmed the agent resolves the sign-in with no API key in the environment, then ran the 10 evals on Haiku 5.5 with `AGENT_MAX_COST_USD=0.50`, so the worst case was $5. Result: 9/10 passed, total cost $0.0026, 2.0 steps per task, latency mean 2.3 s and p95 3.4 s. The one failure, `fibonacci-20`, was a model error: its loop ran 18 times instead of 19 and printed F(19). The path-guard task passed, so the file tools refused the outside read against a real model. The Sonnet 5.5 run for AC22 and the real mcp-github-tools check are still open.

Sonnet 5.5, same setup and $0.50 per-run cap: 9/10 passed (90%, so AC22's 80% bar is met), $0.0592 total, 2.2 steps on average (max 3), latency mean 5.2 s and p95 9.0 s. `fibonacci-20` failed again, and the logs show both models wrote the same off-by-one (`range(18)` from F(1), F(2) prints F(19)). We checked the task: the prompt is clear and 6765 is right, so we kept it as a genuine, if repeatable, model mistake instead of loosening the check. The manual check against the real mcp-github-tools is still open.

Manual check against the real mcp-github-tools (no token, Haiku 5.5, allowlist `repo_stats` and `latest_issues`, launched with `uv run --directory ~/Documents/FastMCP python -m my_mcp.server`): the model called `repo_stats` for this repository and reported the stars and language correctly. 2 steps, $0.0004, 3.8 s, no warnings. With the Sonnet run above, AC22 is complete.

## 2026-12-20: v1 declared complete

All spec items are built and AC22 is met by real runs. The owner chose to close v1 with the known gaps recorded rather than fix them first: the sandbox covers macOS only and cannot hide the agent's environment from model code, the resolved sign-in token and a profile's `credentials_path` override are not covered by redaction or the deny list, `open` was not tested in the sandbox, and no per-workspace spend limit is set. They are listed in the README under Known limits.

One test slip while closing v1: `test_python_dash_m_agent_without_a_key_exits_2` starts the agent as a subprocess with a minimal environment, so once a real `ant auth login` existed it found that sign-in and made a real API call ($0.0022) instead of exiting 2. The shared fixture only protects the pytest process, not subprocesses. The test now gets a fake HOME and an empty `ANTHROPIC_CONFIG_DIR`. Any new subprocess test of the CLI must do the same.
