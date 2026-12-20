# agent-from-scratch

A minimal tool-calling AI agent in Python, built on the Anthropic SDK directly. No agent framework.

The loop is small enough to read in one sitting: send messages, run the tools the model asks for, return the results, and repeat until the model answers or a limit is hit. Every step is logged with tokens and cost, and an eval script measures pass rate, steps, cost and latency.

> **Status: complete (v1).** Everything in the spec is built and tested with fakes (532 tests, no network), and the agent has been run against the real API: 9 of 10 eval tasks passed on both Haiku 5.5 and Sonnet 5.5, and the real `mcp-github-tools` check passed. Known gaps are listed under [Known limits](#known-limits).

## Why this exists

Most agent tutorials hide the interesting parts inside a framework. This project writes them out by hand, spec first, so each decision is visible and tested:

- **The loop** is plain Python over the Messages API, with a step limit, a run-time limit and a cost limit.
- **Tools never raise.** A failure is a `tool_result` with `is_error: true`, so the model can recover.
- **Real numbers.** Token counts and USD cost are logged for every API call, using a price table with a check date.
- **Honest sandboxing.** The file tools cannot leave the workspace. `run_python` is a guard against mistakes, not a security boundary, and the docs say exactly what it does not stop.

## Status

Built and tested (all offline, no API key needed):

- `read_file` and `list_dir` with a workspace path guard: blocks `..`, absolute paths, symlinks pointing out, FIFOs, binary files and oversized files.
- `run_python` in a restricted subprocess with resource limits, a time limit and process-group cleanup. On macOS it also runs under `sandbox-exec`: no network and no writes outside the workspace. It is a guard, not a full security boundary.
- Configuration: defaults, then environment variables, then command-line options, with strict validation.
- Pricing: per-model cost math for Claude Sonnet 5.5 and Claude Haiku 5.5, including Haiku's higher tier above 100,000 prompt tokens.
- API client with retries and exponential backoff with jitter.
- Tool registry with argument validation, timeouts, truncation and error results.
- Agent loop with step, time and cost limits and every stop reason handled.
- JSONL run logs with per-step tokens and cost, and a one-line console summary per step.
- MCP client for [mcp-github-tools](https://github.com/arsh-dang/mcp-github-tools): read-only allowlist plus `readOnlyHint`.
- CLI: `python -m agent "<task>" --workspace DIR`.

- Eval script: `uv run python evals/run_evals.py` runs 10 tasks and reports pass rate, steps, cost and latency. A real run needs `--yes`.

Credentials: `ANTHROPIC_API_KEY`, or sign in once with `ant auth login` (short-lived token for one workspace, no key in the environment).

Real runs (2026-12-20, total cost under 7 cents): Haiku 5.5 passed 9 of 10 tasks, and Sonnet 5.5 passed 9 of 10 at 2.2 steps and $0.006 per task on average. Both missed `fibonacci-20` with the same off-by-one in the model's own code. A manual run against the real `mcp-github-tools` called `repo_stats` and answered correctly.

### Known limits

Fixing these is future work:

- `run_python` code can still read the agent's environment, and a key could leak if the model encodes it and passes it on. The OS sandbox exists on macOS only; elsewhere `run_python` refuses to run unless you opt in. Details: [ADR 0003](docs/adr/0003-sandboxing.md).
- The access token that `ant auth login` produces is not redacted from tool output, and a profile's own `credentials_path` override is not on the read-deny list. [ADR 0004](docs/adr/0004-api-key-billing.md).
- The `open` command was not tested inside the sandbox.
- Nothing limits spend per workspace except the per-run `max_cost_usd`. Set a limit in the Console as well.
- No Linux sandbox, no prompt caching, no streaming.

The full requirements and 25 acceptance criteria are in [docs/SPEC.md](docs/SPEC.md).

## Design in brief

| Topic | Choice | Record |
| --- | --- | --- |
| Framework | None. Anthropic SDK called directly, SDK retries turned off so every attempt is logged | [ADR 0001](docs/adr/0001-no-framework.md) |
| MCP | stdio subprocess, official `mcp` client, allowlisted tools that also carry `readOnlyHint` | [ADR 0002](docs/adr/0002-mcp-connection.md) |
| Sandbox | Path guard for file tools, restricted subprocess plus macOS `sandbox-exec` for `run_python` | [ADR 0003](docs/adr/0003-sandboxing.md), [ADR 0006](docs/adr/0006-sandbox-opt-out-only-where-missing.md) |
| Billing | Anthropic API key, per token. No subscription backend | [ADR 0004](docs/adr/0004-api-key-billing.md) |
| Config errors | Exit code 2 before any log is created | [ADR 0005](docs/adr/0005-config-errors-exit-before-logging.md) |
| Model | `claude-sonnet-5-5` by default, configurable | [SPEC](docs/SPEC.md) |

The loop, with every stop path, is drawn in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Getting started

You need Python 3.11 or newer and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/arsh-dang/agent-from-scratch.git
cd agent-from-scratch
uv sync
```

Run all checks. They need no network and no API key:

```bash
uv run ruff format --check . && uv run ruff check . && uv run mypy && uv run pytest -q
```

## Usage

```bash
# credentials: either an API key (never logged, never passed to subprocesses) ...
export ANTHROPIC_API_KEY=...
# ... or sign in once with the Anthropic CLI: ant auth login

uv run python -m agent "Summarise the files in the workspace" --workspace ./ws
# options: --model M, --max-steps N, --no-mcp
# exit codes: 0 done, 1 any other final status, 2 bad usage or config, 130 interrupted

# evals: 10 tasks, prints pass rate, steps, cost and latency (a real run needs --yes)
uv run python evals/run_evals.py --yes
# options: --tasks ID,ID  --repeat N  --min-pass F  --model M  --no-mcp
```

Real API calls cost money. Set a spend limit in the Anthropic Console. Each run also stops at `max_cost_usd` (default $1.00).

## Configuration

Settings come from defaults, then `AGENT_*` environment variables, then command-line options. The ones you are most likely to change:

| Variable | Default | Meaning |
| --- | --- | --- |
| `AGENT_WORKSPACE` | required | Folder the file tools may touch |
| `AGENT_MODEL` | `claude-sonnet-5-5` | Model ID. Cost is logged only for models in `src/agent/pricing.py` |
| `AGENT_MAX_STEPS` | 20 | API calls per run |
| `AGENT_MAX_COST_USD` | 1.00 | Run stops when cost reaches this |
| `AGENT_MAX_RUN_S` | 600 | Wall-clock cap for a run |
| `AGENT_TOOL_TIMEOUT_S` | 30 | Per-tool timeout |
| `AGENT_PYTHON_TIMEOUT_S` | 10 | `run_python` timeout |
| `AGENT_ALLOW_UNSANDBOXED_PYTHON` | false | allow `run_python` where `sandbox-exec` is missing (no sandbox then, with a warning). No effect on a Mac |
| `AGENT_EFFORT` | `medium` | `low`, `medium`, `high`, `xhigh` or `max` |
| `AGENT_THINKING` | `auto` | `auto`, `between_tools` or `adaptive` |
| `AGENT_MCP_COMMAND` | empty | Command that starts the MCP server. Empty disables MCP |
| `AGENT_MCP_ALLOWLIST` | empty | MCP tool names the model may use |

The complete list, with validation rules, is in [SPEC section 4](docs/SPEC.md).

## Project layout

```
src/agent/
  __main__.py      Entry point for `python -m agent`
  cli.py           Argument parsing, exit codes, summary line
  argparse_safe.py Argument parser whose errors never echo typed text
  runner.py        Wiring for one task: registry, secrets, MCP lifecycle, loop
  loop.py          The agent loop, budgets, stop reasons
  llm.py           SDK wrapper: retries, backoff, credentials, request rules
  config.py        Config dataclass and loader
  pricing.py       Price table and cost math (the only place prices live)
  runlog.py        JSONL run log, console lines, redaction
  mcp_client.py    MCP client: allowlist, read-only hint, caps
  textutil.py      Control-character escaping
  tools/
    registry.py    The one door for tools: validation, timeout, truncation, secrets
    builtin.py     The local tools as registry entries
    local.py       read_file, list_dir
    sandbox.py     Workspace path guard
    python_runner.py  run_python, with the macOS sandbox-exec wrapper
    _launcher.py   Child-side script that sets resource limits
    schema.py      Small JSON-schema validator for tool arguments
    result.py      ToolResult and output truncation
  evals/
    tasks.py       Load and validate evals/tasks.yaml
    checks.py      Programmatic checks, no model judge
    metrics.py     Run records, percentiles, pass rate, cost, latency
    harness.py     One run in a fresh temp workspace
    cli.py         The run_evals command line
evals/
  tasks.yaml       The 10 eval tasks
  run_evals.py     Thin wrapper around src/agent/evals
  results/         Result files (git-ignored)
scripts/
  refresh_memory.py  Refreshes the auto block of docs/PROJECT_MEMORY.md before compaction
tests/             Fake-client tests, fake_mcp_server.py, no network
docs/              SPEC, ARCHITECTURE, BUILD_LOG, PROJECT_MEMORY, adr/
.claude/           Reviewer agents, hooks and settings for Claude Code
```

## Development

The project is built with Claude Code, test first. For each feature, the failing tests are written and shown failing, then the code is written. Before every commit, three read-only reviewer agents in `.claude/agents/` check the diff against the spec, the security rules and the architecture. See [CLAUDE.md](CLAUDE.md) for the working rules, and [docs/BUILD_LOG.md](docs/BUILD_LOG.md) for the decisions made along the way, including where the spec and the code disagreed and which side was right.

## Security notes

- `run_python` is not a full security boundary. On macOS it runs with no network and no writes outside the workspace, which stops injected code from sending your API key out directly, and the key is redacted from tool arguments, results and logs. But the code can still read the agent's environment and most files, and could leak a key through the model by encoding it. Without `sandbox-exec` (Linux) it refuses to run unless you set `AGENT_ALLOW_UNSANDBOXED_PYTHON=true`, and then it warns on every run. Use an API key with a low spend limit that you can revoke, and a container or throwaway account for untrusted tasks. Details: [ADR 0003](docs/adr/0003-sandboxing.md).
- MCP tool descriptions and results are untrusted text. The read-only allowlist limits what an injected instruction could do.
- To report a security issue, open a GitHub issue without exploit details, or contact the owner through their GitHub profile.

## License

MIT. See [LICENSE](LICENSE).
