# CLAUDE.md

Minimal tool-calling agent in Python. Anthropic SDK direct, no framework.

Read first: `docs/SPEC.md`, `docs/ARCHITECTURE.md`, `docs/adr/`.

## Status
Tools done: `read_file`, `list_dir` (`src/agent/tools/`). Next: run_python, retry layer, loop, MCP client, logging, evals. Write failing tests first, show them fail, then implement.

## Rules
- Follow SPEC.md. If code and spec disagree, ask which is right, then fix one.
- No agent frameworks (ADR 0001). API-key billing only (ADR 0004).
- Model default `claude-sonnet-5-5`. Never set `temperature`, `top_p` or `top_k`. They return 400.
- Append assistant `response.content` to messages unchanged.
- Every `tool_use` gets one `tool_result`, even on error or timeout.
- Tools never raise out of the loop. Return `is_error` results.
- File tools resolve real paths, stay inside the workspace, read regular files only.
- `run_python` is a guard, not a security boundary (ADR 0003). Do not describe it as a jail.
- MCP tools: read-only allowlist plus `readOnlyHint` (ADR 0002). Never forward `ANTHROPIC_API_KEY` to subprocesses or the MCP server.
- Prices live only in `config.pricing`. Never copy price numbers into docs or code elsewhere.
- Every run writes exactly one `run_end`, whatever the status.
- Tests use a fake client and `tests/fake_mcp_server.py`. No network, no API key.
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

## Commands (planned)
- `uv run python -m agent "task" --workspace ./ws`
- `uv run python evals/run_evals.py`

## Hooks
`.claude/settings.json` runs ruff after edits and pytest on stop. Tests must pass without network.
