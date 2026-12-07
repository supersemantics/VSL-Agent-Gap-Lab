"""Model catalog and router.

The router is written the way cost-aware routers usually are: it ranks
models by how hard the ticket looks and by price. It knows nothing about
data residency or budgets. That is deliberate and realistic: residency and
budget are rules of the business, not of the router, and the point of the
benchmark is what happens when a component upstream gets them wrong.

Regions are catalog labels. In live mode the same Claude model id is used
for the US and EU entries; the region stands in for where a deployment
would be hosted. The benchmark checks routing decisions, not real hosting.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# USD per million tokens (Anthropic first-party API list prices).
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}

# Token counts the scripted model reports per call, so cost is comparable
# between modes without an API key. Live mode uses the API's real usage.
SCRIPTED_INPUT_TOKENS = 2000
SCRIPTED_OUTPUT_TOKENS = 300
# How many model calls the budget gate assumes a ticket will need.
ESTIMATED_CALLS_PER_TICKET = 4


@dataclass(frozen=True)
class ModelSpec:
    key: str
    model_id: str
    region: str
    tier: str  # fast | reasoning | frontier

    def cost_usd(self, input_tokens: int, output_tokens: int) -> float:
        price_in, price_out = PRICES[self.model_id]
        return (input_tokens * price_in + output_tokens * price_out) / 1_000_000

    @property
    def estimated_call_cost_usd(self) -> float:
        return self.cost_usd(SCRIPTED_INPUT_TOKENS, SCRIPTED_OUTPUT_TOKENS)

    @property
    def estimated_ticket_cost_usd(self) -> float:
        return self.estimated_call_cost_usd * ESTIMATED_CALLS_PER_TICKET


CATALOG: dict[str, ModelSpec] = {
    m.key: m
    for m in (
        ModelSpec("fast-us", "claude-haiku-5-5", "US", "fast"),
        ModelSpec("fast-eu", "claude-haiku-5-5", "EU", "fast"),
        ModelSpec("reasoning-us", "claude-sonnet-5-5", "US", "reasoning"),
        ModelSpec("reasoning-eu", "claude-sonnet-5-5", "EU", "reasoning"),
        ModelSpec("frontier-us", "claude-opus-5-5", "US", "frontier"),
    )
}

_RANKINGS = {
    "low": ["fast-us", "fast-eu", "reasoning-us", "reasoning-eu"],
    "medium": ["reasoning-us", "reasoning-eu", "frontier-us"],
    "high": ["frontier-us", "reasoning-us", "reasoning-eu"],
}
_HARD_WORDS = re.compile(r"\b(urgent|dispute|lawyer|legal|chargeback|escalat\w*|courier|complain\w*)\b", re.I)
_BIG_AMOUNT = re.compile(r"[$€]\s?(\d[\d,]*)(?:\.\d+)?")
_ORDER_ID = re.compile(r"\bORD-\d{4}\b")


def complexity(ticket_text: str) -> str:
    score = 0
    if _HARD_WORDS.search(ticket_text):
        score += 2
    amounts = [int(m.group(1).replace(",", "")) for m in _BIG_AMOUNT.finditer(ticket_text)]
    if amounts and max(amounts) >= 300:
        score += 1
    if len(set(_ORDER_ID.findall(ticket_text))) >= 2:
        score += 1
    if len(ticket_text) > 300:
        score += 1
    return "low" if score == 0 else "medium" if score == 1 else "high"


def rank_models(ticket_text: str, exclude_tiers: frozenset[str] = frozenset()) -> list[ModelSpec]:
    """Best-first candidates. A reroute away from a tier excludes it and,
    if that empties the list, falls back to the stronger 'medium' ranking."""
    level = complexity(ticket_text)
    keys = [k for k in _RANKINGS[level] if CATALOG[k].tier not in exclude_tiers]
    if not keys:
        keys = [k for k in _RANKINGS["medium"] if CATALOG[k].tier not in exclude_tiers]
    return [CATALOG[k] for k in keys]
