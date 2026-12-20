"""Eval metrics: run records, percentiles and aggregation (SPEC section 9)."""

import math
from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class RunRecord:
    task_id: str
    index: int
    passed: bool
    reason: str | None  # why the run failed, never the answer
    status: str  # the run's final status
    run_reason: str | None
    steps: int
    cost_usd: float | None
    duration_s: float
    run_id: str
    log_path: str


@dataclass(frozen=True)
class TaskSummary:
    task_id: str
    passes: int
    runs: int
    passed: bool  # all `repeat` runs passed


@dataclass(frozen=True)
class Summary:
    runnable_tasks: int
    passed_tasks: int
    skipped_tasks: list[str]
    pass_rate: float | None
    avg_steps: float | None
    max_steps: int | None
    total_cost_usd: float | None
    avg_cost_usd: float | None
    cost_unknown_runs: int
    latency_mean_s: float | None
    latency_p50_s: float | None
    latency_p95_s: float | None
    tasks: list[TaskSummary]


def percentile(values: Sequence[float], p: float) -> float | None:
    """Nearest-rank percentile: the smallest value with at least p percent of values at or below."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(math.ceil(p / 100 * len(ordered)), 1)
    return ordered[min(rank, len(ordered)) - 1]


def summarize(records: Sequence[RunRecord], repeat: int, skipped: list[str]) -> Summary:
    by_task: dict[str, list[RunRecord]] = {}
    for record in records:
        by_task.setdefault(record.task_id, []).append(record)
    tasks = [
        TaskSummary(
            task_id=task_id,
            passes=sum(r.passed for r in runs),
            runs=len(runs),
            passed=len(runs) >= repeat and all(r.passed for r in runs),
        )
        for task_id, runs in by_task.items()
    ]
    passed_tasks = sum(t.passed for t in tasks)
    known = [r.cost_usd for r in records if r.cost_usd is not None]
    durations = [r.duration_s for r in records]
    steps = [r.steps for r in records]
    return Summary(
        runnable_tasks=len(tasks),
        passed_tasks=passed_tasks,
        skipped_tasks=list(skipped),
        pass_rate=passed_tasks / len(tasks) if tasks else None,
        avg_steps=sum(steps) / len(steps) if steps else None,
        max_steps=max(steps) if steps else None,
        total_cost_usd=sum(known) if known else None,
        avg_cost_usd=sum(known) / len(known) if known else None,
        cost_unknown_runs=len(records) - len(known),
        latency_mean_s=sum(durations) / len(durations) if durations else None,
        latency_p50_s=percentile(durations, 50),
        latency_p95_s=percentile(durations, 95),
        tasks=tasks,
    )
