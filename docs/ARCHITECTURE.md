# Architecture

See `docs/SPEC.md` for requirements. This file shows how the pieces fit.

## The loop

```mermaid
flowchart TD
    A0(["Command line + environment"]) --> A1{"Config valid?"}
    A1 -- no --> XC(["Exit 2 with a message. No log, no run_end"])
    A1 -- yes --> A(["Start: task + config"])
    A --> B["Open log, start MCP, build tool list"]
    B --> B1{"Setup ok?"}
    B1 -- no --> XE(["Stop: error, mcp_start_failed or mcp_name_collision"])
    B1 -- yes --> C["messages = user task"]
    C --> D{"Over time, cost or step limit?"}
    D -- "time or cost" --> XB(["Stop: budget"])
    D -- steps --> XS(["Stop: max_steps"])
    D -- no --> E["step += 1, call API via retry layer"]
    E --> E1["Log one api_call per attempt"]
    E1 --> F{"API call ok?"}
    F -- "no: retries spent or non-retryable" --> XE
    F -- yes --> G["Append response.content to messages unchanged"]
    G --> H{"stop_reason"}
    H -- end_turn --> X3(["Stop: done, return text answer"])
    H -- max_tokens --> X4(["Stop: truncated"])
    H -- refusal --> X5(["Stop: refused"])
    H -- pause_turn --> D
    H -- "other, or tool_use with no blocks" --> XE
    H -- tool_use --> I["Next tool_use block, in order"]
    I --> J{"Known, allowed, args valid?"}
    J -- no --> K["is_error result"]
    J -- yes --> L["Run with timeout"]
    L --> M{"Finished in time?"}
    M -- no --> K
    M -- yes --> N["Truncate result"]
    K --> O["Log tool_call"]
    N --> O
    O --> P{"More blocks?"}
    P -- yes --> I
    P -- no --> Q["Append one user message with all tool_results"]
    Q --> D
```

Outside the diagram, two things apply on every path:

- Ctrl-C at any point leads to status `interrupted`. An uncaught exception leads to status `error`, reason `internal_error`.
- A `finally` block closes MCP, kills child processes, deletes temp files and writes exactly one `run_end`.
- A config error is not a run. It exits 2 before the log is opened, so there is no log and no `run_end` (ADR 0005).

## Components

- `config`: frozen dataclass from defaults, env, CLI. Holds limits, model, effort and thinking mode. The API key is not part of it.
- `pricing`: the price table and `cost_usd`. The only place price numbers live.
- `loop`: the state machine above. Owns `messages`, the step counter and the budget checks. Knows nothing about how tools work.
- `llm`: thin wrapper over `AsyncAnthropic` with `max_retries=0`. Adds the retry and backoff layer and logs each attempt. It is the one seam to the API (ADR 0004).
- `tools/registry`: maps tool name to schema, handler and source. Validates args, applies timeout and truncation, refuses arguments holding a secret, redacts secrets in results, and returns a result or an `is_error` result.
- `tools/schema`: a small JSON-schema validator for tool arguments. Messages never echo values.
- `tools/builtin`: the local tools as registry entries (schemas, model-facing descriptions, handlers).
- `tools/local`: `read_file`, `list_dir`.
- `tools/python_runner`: `run_python`, the restricted-subprocess runner. On macOS it wraps the child in `sandbox-exec` (no network, limited writes, credential folders unreadable). `tools/_launcher.py` is the child-side script that sets resource limits and runs the code.
- `tools/sandbox`: the workspace path guard (ADR 0003).
- `argparse_safe`: argument parser whose errors never echo typed text. Used by both scripts.
- `runner`: shared wiring for one task (registry, secrets list, MCP lifecycle, loop). Used by the CLI and the evals.
- `cli` (and `__main__`): parses arguments and validates the config first (any error exits 2 with no log, ADR 0005), then builds the config, registry, log and MCP client, runs the loop, prints the answer and a summary line, maps the final status to an exit code. It owns cleanup: it closes MCP in its own `async with`.
- `textutil`: control-character escaping used by the console, the MCP client and the CLI.
- `mcp_client`: starts mcp-github-tools over stdio, lists tools, filters by allowlist and read-only hint, converts schemas, forwards calls, tracks availability.
- `runlog`: JSONL writer and console line printer. Computes cost from usage and `pricing`, keeps run totals, and guarantees one `run_end`. Never raises.
- `evals/` package (`checks`, `tasks`, `metrics`, `harness`, `cli`): temp workspace per run, runs the loop through `runner`, applies programmatic checks, aggregates metrics. `evals/run_evals.py` is a thin wrapper and `evals/tasks.yaml` holds the 10 tasks.
- `tests/fake_mcp_server.py`: small MCP server used by tests and the MCP eval task.

## Data flow for one tool call

1. The model returns a `tool_use` block with `id`, `name`, `input`.
2. The registry looks up `name`, rejects unknown or non-allowlisted names, and validates `input` against the schema.
3. The handler runs under `asyncio.wait_for`. Local blocking work uses `asyncio.to_thread` only for operations that cannot block forever (file tools check for regular files first). `run_python` and MCP use async subprocess and async calls.
4. The result string is truncated, wrapped as `tool_result` with the same `id`, and logged.

## Dependencies

- `anthropic`, `mcp`, `pyyaml`. Dev: `pytest`, `ruff`. Everything else is standard library.

## Failure containment

- Tool failures stay inside `tool_result`. The loop stops only on a limit, an API failure, truncation, refusal, setup failure, interrupt or internal error.
- An MCP crash or timeout disables MCP tools only. The run continues.
- `run_python` runs in its own session so a timeout kills the process group. Processes that leave the group are a known gap.
