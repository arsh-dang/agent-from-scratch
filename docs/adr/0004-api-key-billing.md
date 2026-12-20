# ADR 0004: Use the Anthropic API (API key or CLI sign-in), not a Claude subscription

Status: accepted. Amended 2026-12-20: a Console CLI sign-in is also accepted.

## Context

The question came up whether the agent could run on a Claude subscription instead of paying API tokens. A subscription covers Claude apps and Claude Code. The Anthropic SDK calls the Messages API, which is billed per token against an API key. Claude Code (`claude -p`) or the Claude Agent SDK can run on a subscription login, but they bring their own agent loop, tools and logging. Check Anthropic's current terms before relying on subscription credentials in your own program.

## Decision

- The agent calls the Messages API through the `anthropic` SDK with `ANTHROPIC_API_KEY`, or with a Console CLI sign-in (`ant auth login`). The sign-in gives the SDK a short-lived access token for one workspace, found on disk under `~/.config/anthropic/` (or `ANTHROPIC_CONFIG_DIR`). Both are Console billing per token, so this is still not a subscription. The key wins when both exist. A bare `ANTHROPIC_AUTH_TOKEN` in the environment is accepted too (the SDK's own documented credential), and counts as a secret. The sign-in path only runs when the agent is given the real process environment, so a mapping built by a caller never borrows ambient credentials.
- The sign-in is used because no long-lived key has to sit in the agent's environment, which `run_python` code could read (ADR 0003). The profile files, which also hold a refresh token, are on the `run_python` read-deny list. The agent never reads them itself: the SDK does. Known limits: the token the SDK resolves from a profile is not registered for redaction (only environment secrets are), and a profile's own `credentials_path` override is not on the deny list. Resolving an expired token may refresh it over the network at startup, bounded by the SDK's timeout.
- No Claude Code or Agent SDK backend in v1. It would replace the loop this project exists to build (ADR 0001), and it hides the per-step tokens and cost that the logs and evals report.
- The API is reached through one seam, the `llm` module. A second backend could be added later without changing the loop, but none is planned.
- Cost control: `max_cost_usd` per run, a small eval set (10 tasks), and a spend limit set in the Anthropic Console.

## Consequences

- Real token counts and cost in every log line and eval report.
- You pay per token. At Sonnet 5.5 rates (see `agent/pricing.py`) a 10-task eval is cheap, but not free.
- Needs an API key or a sign-in, handled as in SPEC section 4. A broken sign-in is a config error that never quotes the profile.
- The SDK reads `os.environ` for its own settings, so the sign-in only works when the agent is given the real environment (the CLI does this).

## Alternatives considered

- Claude Code as the model backend: no per-token bill, but no control over the loop and no exact cost data.
- Claude Agent SDK: same trade-off, with more behavior to evaluate than to build.
- Both behind an interface: more code and two behaviors to test, for a v1 goal that does not need it.
