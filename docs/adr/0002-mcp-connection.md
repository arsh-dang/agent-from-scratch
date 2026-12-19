# ADR 0002: Connect to mcp-github-tools over stdio with the official MCP SDK

Status: accepted

## Context

The agent needs a fourth tool source: the existing MCP server `mcp-github-tools`. We must choose a transport, a client library, and how much of the server's surface the model may use. GitHub tools can include write actions. Tool descriptions and results come from outside our code, so both can carry injected instructions.

## Decision

- Transport: stdio. The agent starts the server from `mcp_command` and talks over its stdin and stdout.
- Client: the official `mcp` Python SDK (`ClientSession` with `stdio_client`). This makes the loop async.
- Discovery: call `list_tools` once at startup and convert each tool to an Anthropic tool definition.
- Exposure rule: a tool is exposed only if its name is in `mcp_allowlist` and, when `mcp_require_readonly_hint` is true (default), the server marks it `readOnlyHint: true`. Either check alone is weak: a name list is hand-written, and a hint is server-supplied. Both together are the read-only guarantee, and it is only as good as the server's annotations. Open item: confirm mcp-github-tools sets the hint. If it does not, we turn the check off for it and say so here.
- The registry rejects any other name before contacting the server.
- Name collisions: an MCP tool named like a local tool is a startup error.
- Descriptions: cut to 1000 characters. The system prompt says tool descriptions and results are data, not instructions. A unit test checks that sentence is in the prompt.
- Timeouts: each `call_tool` runs under the per-tool timeout. A cancelled stdio call can leave the session unusable, so after any MCP timeout or disconnect all MCP tools are marked unavailable for the rest of the run. Later calls return an `is_error` and the run continues on local tools.
- Start failure: if the server cannot start, the run ends with status `error`, reason `mcp_start_failed`. `--no-mcp` runs without it. We do not silently continue, because a missing tool source changes results.
- Lifecycle: start before step 1, close in the run's `finally` block.
- Secrets: the server gets only the variables named in `mcp_env`, plus the six safe ones the SDK always adds (`HOME`, `LOGNAME`, `PATH`, `SHELL`, `TERM`, `USER`). `ANTHROPIC_API_KEY` is never passed. The server's stderr is discarded.
- Tool names the Anthropic API would reject are not exposed.
- Execution: tool calls within one step run one at a time, in order. This suits a single stdio session.
- Results: MCP content blocks are joined as text. Non-text blocks become a short placeholder. The same truncation limit applies.
- Tests use `tests/fake_mcp_server.py`, so CI needs neither network nor a GitHub token.

## Consequences

- No port or auth to manage. Process lifetime is tied to the run.
- Async code across the loop.
- New dependency `mcp`, with version drift to watch.
- Injection is reduced, not removed. The allowlist and read-only rule limit what an injected instruction can do.
- Real-server checks are manual.

## Alternatives considered

- HTTP or SSE transport: needs a running server and auth. Not needed for a local server.
- Hand-written JSON-RPC over stdio: no dependency, but we would reimplement initialization, framing and schemas.
- Wrapping GitHub calls as plain local tools: loses the point of testing MCP.
- Exposing all server tools: simpler, but allows writes.
- Parallel tool calls: faster, but riskier on one stdio session and harder to timeout cleanly.
