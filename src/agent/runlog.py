"""The run log: one JSONL file per run, plus a one-line console summary per step (SPEC section 8).

Record types: `run_start`, `api_call` (one per attempt), `tool_call`, `warning`, `run_end`.
Exactly one `run_end` is written however the run stops. Logging never raises: if the file
cannot be written, the log warns once on the console and the run carries on.

The log holds no API key (it is not part of `Config`) and no response text.
"""

import dataclasses
import json
import os
import re
import secrets
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from agent.config import Config
from agent.llm import ApiResponse, AttemptRecord
from agent.pricing import Usage, cost_usd
from agent.textutil import escape_control
from agent.tools.registry import MIN_SECRET_CHARS, REDACTED, ToolOutcome

MAX_ARGS_CHARS = 500
MAX_TASK_CHARS = 10_000
_RUN_ID = re.compile(r"[0-9A-Za-z_-]{1,64}")

_UNSET: Any = object()


@dataclass(frozen=True)
class RunSummary:
    run_id: str
    path: Path
    status: str
    reason: str | None
    steps: int
    usage: Usage
    cost_usd: float | None  # None when the model has no price entry
    duration_s: float


class RunLog:
    def __init__(
        self,
        config: Config,
        task: str,
        *,
        console: TextIO | None = _UNSET,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], datetime] = lambda: datetime.now(UTC),
        run_id: str | None = None,
        redact: Sequence[str] = (),
    ) -> None:
        self._warned_unsandboxed = False
        self._secrets = tuple(s for s in redact if len(s) >= MIN_SECRET_CHARS)
        self._config = config
        self._task = task
        self._console = sys.stderr if console is _UNSET else console
        self._clock = clock
        self._wall = wall
        self.run_id = (
            run_id if run_id is not None else f"{wall():%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"
        )
        if not _RUN_ID.fullmatch(self.run_id):
            raise ValueError("run_id must be 1-64 characters of letters, digits, '_' or '-'")
        self.path = config.log_dir / f"{self.run_id}.jsonl"
        self._started_at = clock()
        self._fd: int | None = None
        self._degraded = False
        self._started = False
        self._summary: RunSummary | None = None
        self._usage = Usage()
        self._cost = 0.0
        self._cost_known = True
        self._step = _StepTotals()

    # --- records -------------------------------------------------------------

    def start(self) -> None:
        """Write `run_start`. Calling it again does nothing."""
        if self._started:
            return
        self._started = True
        try:
            dump = dataclasses.asdict(self._config)
            # The command line may carry a token; the program name is enough to debug with.
            command = dump.get("mcp_command")
            dump["mcp_command"] = command[0] if command else None
            config_dump: Any = json.loads(json.dumps(dump, default=str))
        except Exception:  # noqa: BLE001 - best effort, never block the run
            config_dump = "<unserialisable config>"
        task = self._task
        if len(task) > MAX_TASK_CHARS:
            task = task[:MAX_TASK_CHARS] + "..."
        self._write("run_start", model=self._config.model, task=task, config=config_dump)
        if cost_usd(self._config.model, Usage()) is None:
            self._warn_no_price()

    def api_call(
        self, step: int, attempt: AttemptRecord, response: ApiResponse | None = None
    ) -> None:
        usage_record: dict[str, int] | None = None
        cost: float | None = 0.0
        stop_reason: str | None = None
        if response is not None:
            usage_record = dataclasses.asdict(response.usage)
            stop_reason = response.stop_reason
            cost = self._account(response.usage)
            self._step.usage += response.usage
            self._step.cost = (
                None if cost is None or self._step.cost is None else self._step.cost + cost
            )
        self._write(
            "api_call",
            step=step,
            attempt=attempt.attempt,
            latency_ms=attempt.latency_ms,
            status=attempt.status,
            stop_reason=stop_reason,
            usage=usage_record,
            cost_usd=cost,
            error=attempt.error,
            delay_s=attempt.delay_s,
        )
        if attempt.error is not None:
            detail = f"{attempt.error} {attempt.status}" if attempt.status else attempt.error
            tail = f"waiting {attempt.delay_s:g} s" if attempt.delay_s is not None else "giving up"
            self._print(f"step {step} | api retry | {detail} | {tail}")

    def tool_call(self, step: int, outcome: ToolOutcome, arguments: Any) -> None:
        try:
            args = json.dumps(arguments, default=str)
        except Exception:  # noqa: BLE001 - circular data, odd keys: the log must not raise
            args = "<unserialisable arguments>"
        if len(args) > MAX_ARGS_CHARS:
            args = args[:MAX_ARGS_CHARS] + "..."
        self._write(
            "tool_call",
            step=step,
            tool=outcome.name,
            source=outcome.source,
            args=args,
            result_chars=outcome.result_chars,
            is_error=outcome.result.is_error,
            duration_ms=round(outcome.duration_ms, 1),
            **({} if outcome.result.sandboxed is None else {"sandboxed": outcome.result.sandboxed}),
        )
        if outcome.result.sandboxed is False and not self._warned_unsandboxed:
            self._warned_unsandboxed = True
            self.warn(
                "run_python ran WITHOUT the OS sandbox (AGENT_ALLOW_UNSANDBOXED_PYTHON): "
                "model-written code could use the network and read the API key"
            )
        name = escape_control(outcome.name)  # model-controlled for an unknown tool
        label = f"{name} (error)" if outcome.result.is_error else name
        self._step.tools.append(label)
        self._step.chars += outcome.result_chars

    def end_step(self, step: int) -> None:
        """Print the one-line console summary for a finished step."""
        totals, self._step = self._step, _StepTotals()
        tools = ", ".join(totals.tools) or "answer"
        size = _size(totals.chars) if totals.tools else "-"
        cost = "$?" if totals.cost is None else f"${totals.cost:.4f}"
        usage = f"{totals.usage.input_tokens:,} in / {totals.usage.output_tokens:,} out"
        self._print(f"step {step} | {tools} | {size} | {usage} | {cost}")

    def warn(self, message: str) -> None:
        """Write a `warning` record and print it on the console."""
        self._write("warning", message=message)
        self._print(f"warning: {escape_control(message)}")

    def cost_so_far(self) -> float | None:
        """Cost of the run so far, or None if the model has no price entry."""
        return self._cost if self._cost_known else None

    def end(self, status: str, reason: str | None = None, steps: int = 0) -> RunSummary:
        """Write the single `run_end` record. Later calls return the first summary unchanged."""
        if self._summary is not None:
            return self._summary
        duration = self._clock() - self._started_at
        cost = self.cost_so_far()
        self._summary = RunSummary(
            self.run_id, self.path, status, reason, steps, self._usage, cost, duration
        )
        self._write(
            "run_end",
            status=status,
            reason=reason,
            steps=steps,
            usage=dataclasses.asdict(self._usage),
            cost_usd=cost,
            duration_s=round(duration, 3),
        )
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        return self._summary

    # --- internals -----------------------------------------------------------

    def _account(self, usage: Usage) -> float | None:
        self._usage += usage
        cost = cost_usd(self._config.model, usage)
        if cost is None:
            self._warn_no_price()
            return None
        self._cost += cost
        return cost

    def _warn_no_price(self) -> None:
        if not self._cost_known:
            return
        self._cost_known = False
        message = (
            f"no price for model {self._config.model!r}; cost is not tracked "
            "and max_cost_usd cannot be enforced"
        )
        self._write("warning", message=message)
        self._print(f"warning: {message}")

    def _write(self, kind: str, **fields: Any) -> None:
        if self._summary is not None and kind != "run_end":
            return  # nothing after run_end
        if self._degraded:
            return
        try:
            record = {"type": kind, "ts": self._wall().isoformat(timespec="milliseconds")}
            record["run_id"] = self.run_id
            record.update(fields)
            line = json.dumps(record, default=str)
            for secret in self._secrets:
                line = line.replace(secret, REDACTED)
                line = line.replace(json.dumps(secret)[1:-1], REDACTED)  # as JSON escapes it
            data = (line + "\n").encode()
        except Exception:  # noqa: BLE001 - one bad record must not stop the log or the run
            self._warn_once("_warned_skip", "log record skipped (could not be built)")
            return
        try:
            if self._fd is None:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                # O_EXCL | O_NOFOLLOW: never reuse or follow something already at the path.
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
                self._fd = os.open(self.path, flags, 0o600)
            while data:
                written = os.write(self._fd, data)
                data = data[written:]
        except OSError as exc:
            self._degraded = True
            self._print(
                f"warning: log write failed ({exc.strerror or type(exc).__name__}); "
                "continuing without the log"
            )

    def _warn_once(self, flag: str, message: str) -> None:
        if not getattr(self, flag, False):
            setattr(self, flag, True)
            self._print(f"warning: {message}")

    def _print(self, line: str) -> None:
        if self._console is None:
            return
        try:
            print(line, file=self._console, flush=True)
        except (OSError, ValueError):
            pass  # a closed or broken console must not stop the run


@dataclass
class _StepTotals:
    usage: Usage = dataclasses.field(default_factory=Usage)
    cost: float | None = 0.0
    tools: list[str] = dataclasses.field(default_factory=list)
    chars: int = 0


def _size(chars: int) -> str:
    return f"{chars} B" if chars < 1024 else f"{chars / 1024:.1f} KB"
