# ADR 0001: No agent framework

Status: accepted

## Context

The project goal is a minimal agent that is easy to understand, test and measure. Frameworks such as LangChain or LlamaIndex bundle loops, memory, tool abstractions and retries. The Anthropic SDK already provides typed requests, responses and tool-use blocks.

## Decision

Use the Anthropic Python SDK (`AsyncAnthropic`) directly. Write the loop, retry layer, tool registry and logging ourselves. Allowed dependencies beyond the SDK: `mcp` (needed for the MCP client, see ADR 0002) and `pyyaml` for eval tasks.

The SDK's own retry is turned off (`max_retries=0`) so our layer controls and logs every attempt.

## Consequences

- The whole control flow is visible and fits in one module. Behavior is easy to reason about and test with a fake client.
- Logging of tokens, cost and each retry is exact, with no framework hooks to learn.
- We carry the maintenance: message format details (such as returning thinking blocks unchanged and answering every `tool_use`), retries, truncation.
- No built-in features such as memory, streaming or tracing. These are non-goals for v1.
- Few dependencies means a small attack and upgrade surface.

## Alternatives considered

- LangChain or LangGraph: heavy abstraction, hides the request and response details we want to measure.
- A higher-level SDK tool runner: shorter code, but hides step counting, per-tool timeouts and per-attempt logging.
- Claude Agent SDK: full agent runtime. Too much behavior we would not control or evaluate.
