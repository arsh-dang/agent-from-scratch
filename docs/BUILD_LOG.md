# Build log

Short notes on decisions made while building, newest last. The SPEC and ADRs hold the rules. This file records why they changed.

## 2026-12-20: spec and code disagreed on config errors

SPEC section 5 step 1 said a config failure ends the run with status `error` and reason `config`. The CLI instead exits with code 2 and writes no log, which matches SPEC section 4, AC20 and the missing-key rule. A spec review caught the mismatch.

Decision: the code was right. Config errors happen before a run exists, so there is no log and no `run_end`. We removed the `config` reason from the SPEC, added a note that config errors exit 2 before any log is created, and recorded the choice in [ADR 0005](adr/0005-config-errors-exit-before-logging.md).

Added tests that each kind of config error exits 2, prints `agent: error:` plus a message naming the problem, never echoes the rejected value, and creates no log directory. The tests passed on first run because the behaviour already existed. They now pin it.

Follow-up from the same review round: the argument parser echoed bad values (`invalid int value: 'abc'`) and any unknown flag, so a mistyped `--api-key=...` would have printed the key. `--max-steps` is now validated by the config layer, which never echoes values, abbreviated flags are off, and a re-review found that argparse echoes typed text in more messages than the unknown-argument one (`ignored explicit argument 'X'` for `--no-mcp=X`). So the parser no longer passes its text through: two fixed message shapes are allowed, everything else is one generic message.
