# CLAUDE.md

Minimal tool-calling agent in Python. Anthropic SDK direct, no framework.

Read first: `docs/PROJECT_MEMORY.md` (auto-refreshed before compaction), `docs/SPEC.md`, `docs/ARCHITECTURE.md`, `docs/adr/`.

## Status
Done: `read_file`, `list_dir`, `run_python`, config, pricing, API client with retries, tool registry, run log, agent loop, MCP client, CLI. Evals, macOS sandbox for `run_python`, secret redaction, CLI sign-in. Project complete (v1); AC22 met by real runs. Known gaps are in README "Known limits". Write failing tests first, show them fail, then implement.

## Rules
- Follow SPEC.md. If code and spec disagree, ask which is right, then fix one.
- No agent frameworks (ADR 0001). API billing only, API key or `ant auth login` sign-in, never a subscription (ADR 0004).
- Model default `claude-sonnet-5-5`. Request rules in SPEC section 5: no `temperature`/`top_p`/`top_k`, no `thinking: disabled`, no forced `tool_choice`. All return 400.
- Default is `thinking: {"type": "between_tools"}` at `medium` effort. Do not send other fields with `between_tools`.
- Append assistant `response.content` to messages unchanged.
- Every `tool_use` gets one `tool_result`, even on error or timeout.
- Tools never raise out of the loop. Return `is_error` results.
- File tools resolve real paths, stay inside the workspace, read regular files only.
- `run_python` is a guard, not a security boundary (ADR 0003). Do not describe it as a jail. It runs under `sandbox-exec` (no network) on macOS and refuses without it. Secret values are redacted by the registry and the log.
- MCP tools: read-only allowlist plus `readOnlyHint` (ADR 0002). Never forward `ANTHROPIC_API_KEY` to subprocesses or the MCP server.
- Prices live only in `agent/pricing.py`. Never copy price numbers into docs or code elsewhere.
- Never log `str(exc)`, `repr(exc)` or headers of an SDK or unexpected exception. Log the type name and `ApiError.reason` only.
- Every run writes exactly one `run_end`, whatever the status.
- Tests use a fake client and `tests/fake_mcp_server.py`. No network, no API key.
- Real API calls cost money. Ask the user before every paid run. Tests use fakes.
- Commit per feature. Ask before each push to origin.
- After finishing a feature, run spec-reviewer, security-reviewer and architecture-reviewer before committing.

## Layout (planned)
- `src/agent/` loop, config, llm, tools, mcp_client, runlog
- `evals/` tasks.yaml, run_evals.py, results/
- `tests/` fake-client tests, fake_mcp_server.py
- `docs/` SPEC, ARCHITECTURE, adr/

## Commands
- All checks: `uv run ruff format --check . && uv run ruff check . && uv run mypy && uv run pytest -q`
- Format and fix: `uv run ruff format . && uv run ruff check --fix .`
- Setup: `uv sync`

## Run command
- `uv run python -m agent "task" --workspace ./ws` (calls the real API: ask first)

## Commands (planned)
- `uv run python evals/run_evals.py`

## Hooks
`.claude/settings.json` runs ruff after edits and pytest on stop. Tests must pass without network.
