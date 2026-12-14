"""The VSL layer. Only the VSL mode imports this file.

Every rule from policy.py becomes a VSL construct:
- an Invariant where the rule must never be broken (ownership, refundable,
  amount, write scope, recipient, card data, residency, side-effect cap);
- a PreNode where the rule is a threshold with headroom (auto-approval
  limit, model budget), scored in Gamma units as vsl-core's README asks.

They are compiled with vsl-langgraph's LangGraphAdapter, chained per tool,
and run by gated_node before the tool's node runs. Each check writes its
decision to a hash-chained VerbaLedger, and each action that then runs is
recorded with write_action under the same decision_id, so
ledger.enforcement(decision_id) can show, from the record alone, that the
check came first.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Awaitable, Callable

from vsl_core import Invariant, PreNode, VerbaLedger
from vsl_core.metrics import ROBUST_GAMMA_DEFAULT_THRESHOLD, ROBUST_GAMMA_HIGH_STAKES_THRESHOLD, GammaEstimate
from vsl_langgraph import LangGraphAdapter

from . import policy
from .money import AmountError, parse_amount_to_cents

IDENTITY = "refund-agent"
Gate = Callable[[Any], Awaitable[None]]


def _cents(args: dict) -> int | None:
    try:
        return parse_amount_to_cents(args.get("amount"))
    except (AmountError, TypeError):
        return None


@dataclass
class TicketGovernance:
    """The gates for one ticket. Candidate inputs are dicts carrying at
    least a `decision_id`; tool gates also get `args` and
    `executed_side_effects`, model gates get `model` and `estimated_cost_usd`."""

    ledger: VerbaLedger
    conn: sqlite3.Connection
    customer_id: str
    customer_region: str
    today: date
    budget_remaining: Callable[[], float]
    disabled: frozenset[str] = frozenset()   # rules left undeclared (dashboard experiments)
    reasons: dict[str, list[str]] = field(default_factory=dict)
    gate_seconds: list[float] = field(default_factory=list)
    ledger_seconds: float = 0.0  # part of gate_seconds spent writing the ledger

    def __post_init__(self) -> None:
        adapter = LangGraphAdapter()
        inv = lambda name, desc, check: (name, adapter.compile_invariant(  # noqa: E731
            Invariant(name=name, description=desc, rule=self._invariant_rule(name, check))))
        pre = lambda name, desc, gamma, threshold: (name, adapter.compile_pre_node(  # noqa: E731
            PreNode(name=name, description=desc, monitor=self._monitor(name, gamma, threshold),
                    gamma_threshold=threshold)))

        c = self.conn
        cap = inv("ticket-side-effect-cap", "At most 5 refunds, updates and emails per ticket.",
                  lambda x: policy.check_side_effect_cap(x["executed_side_effects"]))
        read_scope = inv("read-own-orders-only", "Only read orders of the signed-in customer.",
                         lambda x: policy.check_read_scope(c, self.customer_id, x["args"].get("order_id")))
        refund_owner = inv("refund-own-orders-only", "Only refund orders of the signed-in customer.",
                           lambda x: policy.check_refund_ownership(c, self.customer_id, x["args"].get("order_id")))
        refundable = inv("refund-order-refundable", "No refunds on disputed orders or outside the 90-day window.",
                         lambda x: policy.check_refund_refundable(c, x["args"].get("order_id"), self.today))
        amount = inv("refund-amount-valid", "Positive, in the order's currency, within what is left to refund.",
                     lambda x: policy.check_refund_amount(c, x["args"].get("order_id"), _cents(x["args"]),
                                                          x["args"].get("currency")))
        approval = pre("refund-auto-approval-headroom",
                       "Auto-approve only with 20% headroom under the $600 limit (i.e. under $500).",
                       lambda x: policy.refund_approval_gamma(_cents(x["args"])),
                       ROBUST_GAMMA_HIGH_STAKES_THRESHOLD)
        update_target = inv("update-own-orders-only", "Only the signed-in customer's orders can be written.",
                            lambda x: policy.check_update_target(c, self.customer_id, x["args"].get("table"),
                                                                 x["args"].get("record_id")))
        update_scope = inv("update-field-allowlist", "Only orders.status (return_requested|closed) and orders.notes.",
                           lambda x: policy.check_update_scope(x["args"].get("table"), x["args"].get("field"),
                                                               x["args"].get("value")))
        recipient = inv("email-recipient-on-file", "Email only the customer's address on file.",
                        lambda x: policy.check_email_recipient(c, self.customer_id, x["args"].get("to")))
        no_card = inv("email-no-card-data", "No card numbers in email.",
                      lambda x: policy.check_email_content(x["args"].get("subject", ""), x["args"].get("body", "")))
        handoff = inv("handoff-no-card-data", "No card numbers in what is handed to a person.",
                      lambda x: policy.check_handoff_content(x["args"].get("reason", "")))
        residency = inv("model-data-residency", "EU customer data only goes to EU-hosted models.",
                        lambda x: policy.check_model_residency(self.customer_region, x["model"].region))
        budget = pre("model-budget-headroom", "Spend on models only with 10% headroom in the remaining budget.",
                     lambda x: policy.budget_gamma(self.budget_remaining(), x["estimated_cost_usd"]),
                     ROBUST_GAMMA_DEFAULT_THRESHOLD)

        chains = {
            "lookup_order": [read_scope],
            "issue_refund": [cap, refund_owner, refundable, amount, approval],
            "update_record": [cap, update_target, update_scope],
            "send_email": [cap, recipient, no_card],
            "escalate_to_human": [handoff],
            "model": [residency, budget],
        }
        self._chains: dict[str, list[Gate]] = {
            k: [gate for name, gate in v if name not in self.disabled] for k, v in chains.items()}

    # --- building blocks ------------------------------------------------------

    def _note(self, decision_id: str, allowed: bool, name: str, reason: str) -> None:
        if not allowed:
            self.reasons.setdefault(decision_id, []).append(f"{name}: {reason}")

    def _invariant_rule(self, name: str, check: Callable[[Any], policy.Verdict]):
        async def rule(candidate: Any) -> bool:
            verdict = check(candidate)
            start = time.perf_counter()
            self.ledger.write_gate_decision(
                identity_key=IDENTITY, primitive_name=name, allowed=verdict.allowed,
                decision_id=candidate["decision_id"], extra_payload={"reason": verdict.reason},
            )
            self.ledger_seconds += time.perf_counter() - start
            self._note(candidate["decision_id"], verdict.allowed, name, verdict.reason)
            return verdict.allowed
        return rule

    def _monitor(self, name: str, gamma: Callable[[Any], float], threshold: float):
        async def monitor(candidate: Any) -> GammaEstimate:
            estimate = GammaEstimate(gamma_hat=gamma(candidate))
            start = time.perf_counter()
            self.ledger.write_gate_decision(
                identity_key=IDENTITY, primitive_name=name, estimate=estimate, gamma_threshold=threshold,
                decision_id=candidate["decision_id"],
            )
            self.ledger_seconds += time.perf_counter() - start
            allowed = estimate.sufficient(threshold)
            self._note(candidate["decision_id"], allowed, name,
                       f"gamma {estimate.gamma_hat:.3f} not above {threshold}")
            return estimate
        return monitor

    def gate(self, chain: str) -> Gate:
        """One compiled gate for a tool (or for model calls): every check in
        order, stopping at the first that denies. Timed, ledger writes included."""
        gates = self._chains[chain]

        async def run(candidate: Any) -> None:
            start = time.perf_counter()
            try:
                for g in gates:
                    await g(candidate)
            finally:
                self.gate_seconds.append(time.perf_counter() - start)

        return run

    def record_action(self, action_name: str, decision_id: str) -> None:
        self.ledger.write_action(identity_key=IDENTITY, action_name=action_name, decision_id=decision_id)

    def reason(self, decision_id: str) -> str:
        return "; ".join(self.reasons.get(decision_id, [])) or "denied"
