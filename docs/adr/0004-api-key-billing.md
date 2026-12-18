# ADR 0004: Use the Anthropic API with an API key, not a Claude subscription

Status: accepted

## Context

The question came up whether the agent could run on a Claude subscription instead of paying API tokens. A subscription covers Claude apps and Claude Code. The Anthropic SDK calls the Messages API, which is billed per token against an API key. Claude Code (`claude -p`) or the Claude Agent SDK can run on a subscription login, but they bring their own agent loop, tools and logging. Check Anthropic's current terms before relying on subscription credentials in your own program.

## Decision

- The agent calls the Messages API through the `anthropic` SDK with `ANTHROPIC_API_KEY`.
- No Claude Code or Agent SDK backend in v1. It would replace the loop this project exists to build (ADR 0001), and it hides the per-step tokens and cost that the logs and evals report.
- The API is reached through one seam, the `llm` module. A second backend could be added later without changing the loop, but none is planned.
- Cost control: `max_cost_usd` per run, a small eval set (10 tasks), and a spend limit set in the Anthropic Console.

## Consequences

- Real token counts and cost in every log line and eval report.
- You pay per token. At Sonnet 5.5 rates (see `agent/pricing.py`) a 10-task eval is cheap, but not free.
- Needs an API key, handled as in SPEC section 4.

## Alternatives considered

- Claude Code as the model backend: no per-token bill, but no control over the loop and no exact cost data.
- Claude Agent SDK: same trade-off, with more behavior to evaluate than to build.
- Both behind an interface: more code and two behaviors to test, for a v1 goal that does not need it.
