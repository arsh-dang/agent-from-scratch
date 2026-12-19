"""Cost math and the pricing table (SPEC section 8)."""

import pytest

from agent.pricing import PRICING, Usage, cost_usd


def test_sonnet_cost_matches_hand_calculation() -> None:
    usage = Usage(
        input_tokens=1000,
        output_tokens=500,
        cache_creation_input_tokens=400,
        cache_read_input_tokens=2000,
    )
    # 1000*$2 + 500*$10 + 400*$2.50 + 2000*$0.10, all per million tokens
    assert cost_usd("claude-sonnet-5-5", usage) == pytest.approx(0.0082)


def test_zero_usage_costs_nothing() -> None:
    assert cost_usd("claude-sonnet-5-5", Usage()) == 0.0


def test_haiku_short_prompt_uses_base_tier() -> None:
    usage = Usage(input_tokens=100_000, output_tokens=1_000_000)
    # prompt of exactly 100,000 tokens is still the base tier
    assert cost_usd("claude-haiku-5-5", usage) == pytest.approx(0.10 * 0.1 + 0.50)


def test_haiku_long_prompt_uses_long_tier() -> None:
    usage = Usage(input_tokens=100_001, output_tokens=1_000_000)
    assert cost_usd("claude-haiku-5-5", usage) == pytest.approx(100_001 * 0.50 / 1e6 + 2.50)


def test_haiku_tier_counts_cache_tokens_in_prompt_size() -> None:
    usage = Usage(input_tokens=10, cache_read_input_tokens=100_000)
    assert cost_usd("claude-haiku-5-5", usage) == pytest.approx((10 * 0.50 + 100_000 * 0.05) / 1e6)


def test_unknown_model_returns_none() -> None:
    assert cost_usd("some-other-model", Usage(input_tokens=5)) is None


def test_every_entry_records_check_date() -> None:
    assert PRICING
    for entry in PRICING.values():
        assert len(entry.checked) == 10  # YYYY-MM-DD


def test_usage_addition_sums_every_field() -> None:
    total = Usage(1, 2, 3, 4) + Usage(10, 20, 30, 40)
    assert total == Usage(11, 22, 33, 44)
