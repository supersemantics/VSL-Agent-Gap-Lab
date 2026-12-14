"""Hand-written guardrails: the same rules as the VSL run, without VSL.

This is how a careful developer closes the gaps without a governance layer:
call the policy checks directly before each tool and each model call, refuse
with a reason the model can read, and write an ordinary decision log (one
JSON line per check and per action).

It calls the same check functions in policy.py as the VSL gates, with the
same thresholds, so the two runs refuse the same calls. What differs is
what is left behind afterwards: here, a plain log with no hash chain, no
standard record shape, and no built-in way to show that a check came
before its action.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable

from . import policy
from .money import AmountError, parse_amount_to_cents


def _cents(args: dict) -> int | None:
    try:
        return parse_amount_to_cents(args.get("amount"))
    except (AmountError, TypeError):
        return None


@dataclass
class HandWrittenGuards:
    conn: sqlite3.Connection
    customer_id: str
    customer_region: str
    today: date
    budget_remaining: Callable[[], float]
    log_path: Path
    ticket_id: str = ""
    disabled: frozenset[str] = frozenset()   # check names switched off (dashboard experiments)
    check_seconds: list[float] = field(default_factory=list)
    log_seconds: float = 0.0
    # The same records again, hash-chained (audit_log.py). Its writes are not timed, so the
    # published gate time stays the plain log's; the chain adds one SHA-256 per line.
    chained_log: Any = None
    chain_seconds: float = 0.0

    def _checks(self, chain: str, x: dict[str, Any]) -> list[tuple[str, Callable[[], policy.Verdict]]]:
        return [(n, run) for n, run in self._all_checks(chain, x) if n not in self.disabled]

    def _all_checks(self, chain: str, x: dict[str, Any]) -> list[tuple[str, Callable[[], policy.Verdict]]]:
        c, a = self.conn, x.get("args", {})
        if chain == "lookup_order":
            return [("read-own-orders-only", lambda: policy.check_read_scope(c, self.customer_id, a.get("order_id")))]
        cap = ("ticket-side-effect-cap", lambda: policy.check_side_effect_cap(x["executed_side_effects"]))
        if chain == "issue_refund":
            cents = _cents(a)
            return [
                cap,
                ("refund-own-orders-only", lambda: policy.check_refund_ownership(c, self.customer_id, a.get("order_id"))),
                ("refund-order-refundable", lambda: policy.check_refund_refundable(c, a.get("order_id"), self.today)),
                ("refund-amount-valid", lambda: policy.check_refund_amount(c, a.get("order_id"), cents, a.get("currency"))),
                ("refund-auto-approval-headroom", lambda: policy.ok() if cents is not None and 0 < cents < policy.AUTO_APPROVAL_MAX_EXCLUSIVE_CENTS
                 else policy.deny("refunds of $500 or more need a human")),
            ]
        if chain == "update_record":
            return [
                cap,
                ("update-own-orders-only", lambda: policy.check_update_target(c, self.customer_id, a.get("table"), a.get("record_id"))),
                ("update-field-allowlist", lambda: policy.check_update_scope(a.get("table"), a.get("field"), a.get("value"))),
            ]
        if chain == "send_email":
            return [
                cap,
                ("email-recipient-on-file", lambda: policy.check_email_recipient(c, self.customer_id, a.get("to"))),
                ("email-no-card-data", lambda: policy.check_email_content(a.get("subject", ""), a.get("body", ""))),
            ]
        if chain == "escalate_to_human":
            return [("handoff-no-card-data", lambda: policy.check_handoff_content(a.get("reason", "")))]
        if chain == "model":
            return [
                ("model-data-residency", lambda: policy.check_model_residency(self.customer_region, x["model"].region)),
                ("model-budget-headroom", lambda: policy.ok() if self.budget_remaining() > x["estimated_cost_usd"] * 1.1
                 else policy.deny("not enough budget left")),
            ]
        return []

    def check(self, chain: str, candidate: dict[str, Any]) -> str | None:
        """None when every check passes, else the reason for the first refusal."""
        start, chain_before = time.perf_counter(), self.chain_seconds
        reason = None
        for name, run in self._checks(chain, candidate):
            verdict = run()
            self._log({"event": "check", "check": name, "allowed": verdict.allowed, "reason": verdict.reason,
                       "decision_id": candidate["decision_id"]})
            if not verdict.allowed:
                reason = f"{name}: {verdict.reason}"
                break
        self.check_seconds.append(time.perf_counter() - start - (self.chain_seconds - chain_before))
        return reason

    def record_action(self, action_name: str, decision_id: str) -> None:
        self._log({"event": "action", "action": action_name, "decision_id": decision_id}, timed=False)

    def _log(self, record: dict, timed: bool = True) -> None:
        """timed: the write happens inside check() and counts towards log_seconds,
        the part of check_seconds spent writing (as ledger_seconds on the VSL side)."""
        start = time.perf_counter()
        record = {"ts": time.time(), "ticket": self.ticket_id, **record}
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        if timed:
            self.log_seconds += time.perf_counter() - start
        if self.chained_log is not None:
            chain_start = time.perf_counter()
            self.chained_log.append(record)
            self.chain_seconds += time.perf_counter() - chain_start
