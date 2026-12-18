---
name: add-mcp-tool
description: Add new FastMCP tool w/ input validation, docstring, spec entry, server registration, pytest test. Use when asked to add or expose new tool.
---
1. Read docs/ARCHITECTURE.md codemap + src/my_mcp/tools/repo_stats.py = pattern.
2. docs/SPEC.md first: tool behavior + error codes. Spec → code.
3. Failing test first: tests/test_<name>.py. Run, confirm fail. Mock HTTP w/ respx; never hit api.github.com.
4. Impl src/my_mcp/tools/<name>.py. Docstring: purpose, when to use, inputs, output shape.
   - Validate inputs. Errors via errors.py; never raise bare exceptions out of tool.
   - GitHub calls → src/my_mcp/github.py. Tool never imports httpx.
   - stdio: no print() to stdout, log to stderr. Never log GITHUB_TOKEN or put in error.
5. Register in src/my_mcp/server.py (`mcp.tool(<name>)`) + extend tests/test_server.py.
6. Run `uv run ruff check . && uv run mypy src && uv run pytest -q`. Show output as evidence.
7. New dependency or transport change → read ADR-0002 in docs/adr/ first, then draft new ADR.
8. security-reviewer agent before any commit or push.
