"""Prices and cost math. The only place price numbers live (SPEC section 4).

Values are USD per million tokens, from the Anthropic model pages, checked on the
`checked` date. A model that is not listed gets `cost_usd = None`. Never guess a price.
"""

from dataclasses import dataclass

MTOK = 1_000_000


@dataclass(frozen=True)
class Usage:
    """Token counts from one API response (the four fields SPEC section 8 logs)."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
            self.cache_creation_input_tokens + other.cache_creation_input_tokens,
            self.cache_read_input_tokens + other.cache_read_input_tokens,
        )

    @property
    def prompt_tokens(self) -> int:
        """Everything on the input side, used to pick a price tier."""
        return self.input_tokens + self.cache_creation_input_tokens + self.cache_read_input_tokens


@dataclass(frozen=True)
class PriceTier:
    input: float
    output: float
    cache_write_5m: float
    cache_read: float


@dataclass(frozen=True)
class ModelPricing:
    base: PriceTier
    checked: str
    long: PriceTier | None = None  # higher rates for prompts over `long_threshold` tokens
    long_threshold: int | None = None

    def tier_for(self, usage: Usage) -> PriceTier:
        if (
            self.long
            and self.long_threshold is not None
            and usage.prompt_tokens > self.long_threshold
        ):
            return self.long
        return self.base


# Cache reads cost 5% of base input on Sonnet 5.5 (so $0.10) and 10% on Haiku 5.5, per the
# model pages. Each model page lists the exact figure; copy from there, not by ratio.
PRICING: dict[str, ModelPricing] = {
    "claude-sonnet-5-5": ModelPricing(
        base=PriceTier(input=2.0, output=10.0, cache_write_5m=2.50, cache_read=0.10),
        checked="2026-12-18",
    ),
    "claude-haiku-5-5": ModelPricing(
        base=PriceTier(input=0.10, output=0.50, cache_write_5m=0.125, cache_read=0.01),
        long=PriceTier(input=0.50, output=2.50, cache_write_5m=0.625, cache_read=0.05),
        long_threshold=100_000,
        checked="2026-12-18",
    ),
}


def cost_usd(model: str, usage: Usage) -> float | None:
    """Cost of one response in USD, or None when the model has no price entry."""
    pricing = PRICING.get(model)
    if pricing is None:
        return None
    tier = pricing.tier_for(usage)
    return (
        usage.input_tokens * tier.input
        + usage.output_tokens * tier.output
        + usage.cache_creation_input_tokens * tier.cache_write_5m
        + usage.cache_read_input_tokens * tier.cache_read
    ) / MTOK
