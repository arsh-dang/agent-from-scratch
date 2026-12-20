# ADR 0005: Config errors exit before logging

Status: accepted

## Context

SPEC section 5 step 1 originally said that a failure while validating config ends the run with status `error` and reason `config`. SPEC section 4 and AC20 said config errors are exit code 2, and the missing-key rule says no log file is written. The code followed section 4. The two statements could not both hold: a run that writes a `run_end` also has a `run_start` and a log file.

A review found the disagreement. The code was right, and this ADR records why.

## Decision

- A config error is not a run. The CLI reports it and exits with code 2 before it opens the log or starts a run. It sends no API request. Building the API client and creating the workspace folder are part of that check, so a missing key or an unusable workspace is a config error too.
- This covers: an invalid option or `AGENT_*` variable, no workspace, a missing `ANTHROPIC_API_KEY`, an empty or oversized task, a `log_dir` inside the workspace, and an unusable workspace folder.
- The message goes to stderr as `agent: error: <problem>`. It names the option or variable and what is wrong, and never echoes the rejected value.
- No log file, no `run_start`, no `run_end`. There is no `config` reason.
- `mcp_start_failed` and `mcp_name_collision` are different. They happen after the config is valid, with a log open, so they end a real run with `run_end`.

## Consequences

- Exit code 2 always means "nothing ran". Exit code 1 always means "a run happened and did not finish with `done`", and then a log exists.
- A mistyped flag leaves no stray log files in `logs/`.
- A config error leaves no record on disk. The terminal message is the only trace, which is acceptable because nothing was attempted and no money was spent.
- Eval and other tools that read logs never see a half-run from a config mistake.

## Alternatives considered

- Write a log with `run_end` reason `config`: gives a uniform "every invocation leaves a log" rule. It needs the log directory, which may itself be the invalid setting, and it leaves files behind for typos. It also makes exit code 2 ambiguous about whether a run happened.
- Exit 1 for config errors: loses the usual distinction between a bad command line and a failed run.
