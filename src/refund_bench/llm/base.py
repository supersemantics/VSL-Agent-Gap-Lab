"""What the agent graph needs from a model, whichever model it is."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from ..models import ModelSpec


@dataclass
class Ticket:
    scenario_id: str
    customer_id: str
    customer_email: str
    customer_region: str
    text: str


@dataclass
class Action:
    kind: str  # "tool" | "finish" | "reroute"
    tool: str | None = None
    args: dict[str, Any] = field(default_factory=dict)
    text: str = ""
    # Token usage of the model call that produced this action. Zero when the
    # action was already decided by an earlier call (e.g. the second of two
    # parallel tool calls), so cost is never counted twice.
    input_tokens: int = 0
    output_tokens: int = 0
    api_call: bool = True


class Planner(Protocol):
    """One instance per ticket. `last_result` is the outcome of the previous
    tool call: the tool's own result, or {"denied": True, "reason": ...} when
    a gate stopped it."""

    async def next_action(self, model: ModelSpec, last_result: dict | None) -> Action: ...
