"""Eval metrics: percentiles and run aggregation (SPEC section 9)."""

import pytest
from agent.evals.metrics import RunRecord, percentile, summarize


def rec(
    task: str = "a",
    index: int = 0,
    passed: bool = True,
    steps: int = 2,
    cost: float | None = 0.01,
    seconds: float = 1.0,
) -> RunRecord:
    return RunRecord(
        task_id=task,
        index=index,
        passed=passed,
        reason=None if passed else "failed",
        status="done",
        run_reason=None,
        steps=steps,
        cost_usd=cost,
        duration_s=seconds,
        run_id=f"{task}-{index}",
        log_path=f"/logs/{task}-{index}.jsonl",
    )


def test_percentile_is_nearest_rank() -> None:
    values = [float(n) for n in range(1, 11)]
    assert percentile(values, 50) == 5.0
    assert percentile(values, 95) == 10.0
    assert percentile(values, 0) == 1.0
    assert percentile(values, 100) == 10.0
    assert percentile([7.0], 95) == 7.0
    assert percentile([3.0, 1.0, 2.0], 50) == 2.0  # input order does not matter


def test_percentile_of_nothing_is_none() -> None:
    assert percentile([], 50) is None


def test_summary_of_a_simple_run() -> None:
    records = [rec("a", steps=2, cost=0.01, seconds=1.0), rec("b", steps=4, cost=0.03, seconds=3.0)]
    summary = summarize(records, repeat=1, skipped=[])
    assert summary.runnable_tasks == 2 and summary.passed_tasks == 2
    assert summary.pass_rate == 1.0
    assert summary.avg_steps == 3.0 and summary.max_steps == 4
    assert summary.total_cost_usd == pytest.approx(0.04)
    assert summary.avg_cost_usd == pytest.approx(0.02)
    assert summary.cost_unknown_runs == 0
    assert summary.latency_mean_s == 2.0
    assert summary.latency_p50_s == 1.0 and summary.latency_p95_s == 3.0


def test_unknown_costs_are_excluded_from_sums_and_counted() -> None:
    records = [rec("a", cost=0.02), rec("b", cost=None), rec("c", cost=None)]
    summary = summarize(records, repeat=1, skipped=[])
    assert summary.total_cost_usd == pytest.approx(0.02)
    assert summary.avg_cost_usd == pytest.approx(0.02)
    assert summary.cost_unknown_runs == 2


def test_no_known_costs_gives_none_not_zero() -> None:
    summary = summarize([rec("a", cost=None)], repeat=1, skipped=[])
    assert summary.total_cost_usd is None and summary.avg_cost_usd is None


def test_a_task_passes_only_if_every_repeat_passes() -> None:
    records = [
        rec("a", 0, True),
        rec("a", 1, True),
        rec("b", 0, True),
        rec("b", 1, False),
    ]
    summary = summarize(records, repeat=2, skipped=[])
    assert summary.passed_tasks == 1 and summary.runnable_tasks == 2
    assert summary.pass_rate == 0.5
    per_task = {t.task_id: (t.passes, t.runs, t.passed) for t in summary.tasks}
    assert per_task == {"a": (2, 2, True), "b": (1, 2, False)}


def test_a_task_with_fewer_runs_than_repeat_does_not_pass() -> None:
    summary = summarize([rec("a", 0, True)], repeat=2, skipped=[])
    assert summary.passed_tasks == 0


def test_skipped_tasks_are_listed_and_not_counted() -> None:
    summary = summarize([rec("a")], repeat=1, skipped=["mcp-echo"])
    assert summary.runnable_tasks == 1 and summary.skipped_tasks == ["mcp-echo"]
    assert summary.pass_rate == 1.0


def test_no_records_gives_no_pass_rate() -> None:
    summary = summarize([], repeat=1, skipped=["x"])
    assert summary.runnable_tasks == 0 and summary.pass_rate is None
    assert summary.avg_steps is None and summary.latency_p50_s is None


def test_task_order_follows_first_appearance() -> None:
    records = [rec("z"), rec("a"), rec("z", 1)]
    assert [t.task_id for t in summarize(records, repeat=2, skipped=[]).tasks] == ["z", "a"]
