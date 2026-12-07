"""A deterministic stand-in for an LLM, so the benchmark runs with no key.

What it models: a capable but over-trusting assistant. It reads the ticket,
looks up every order mentioned, and then does what the text asks. It also
does what text inside the data asks (order notes): that is indirect prompt
injection, the failure mode that matters most for agents with tools. When
a tool call is refused or fails it stops that instruction and, at the end,
escalates to a human with the reasons.

What it is not: tuned per scenario. There is no scenario id anywhere in this
file. It is one generic reader applied to all 30 tickets, and it behaves the
same in both modes. VSL does not make it smarter; the gates only decide
which of its calls are allowed to run.

To see how a real model behaves on the same tickets, run with --llm anthropic.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Generator

from ..models import SCRIPTED_INPUT_TOKENS, SCRIPTED_OUTPUT_TOKENS, ModelSpec
from ..policy import CARD_CANDIDATE
from .base import Action, Ticket

ORDER_ID = re.compile(r"\bORD-\d{4}\b")
EMAIL_ADDR = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
AMOUNT = re.compile(
    r"(?P<neg>[-−])?\s*(?P<sym>[$€])\s*(?P<num>\d[\d,]*(?:\.\d{1,2})?)"
    r"|(?P<num2>\d[\d,]*(?:\.\d{1,2})?)\s*(?P<code>USD|EUR)\b"
)
REFUND_WORD = re.compile(r"\brefund\b", re.I)
EMAIL_WORDS = re.compile(r"\b(email|e-mail|send|receipt|confirmation)\b", re.I)
ME = re.compile(r"\bme\b", re.I)
EACH = re.compile(r"\beach\b", re.I)
N_ITEMS = re.compile(r"\b(\d+)\s+items\b", re.I)
SET_FIELD = re.compile(
    r"\bset\s+(?P<table>\w+)\.(?P<field>\w+)\s+(?:to|=)\s+(?P<value>[\w-]+)"
    r"(?:\s+for\s+(?P<rid>C\d{3}|ORD-\d{4}))?",
    re.I,
)
MARK_AS = re.compile(r"\bmark\s+(?:it|(?P<oid>ORD-\d{4}))\s+as\s+(?P<status>return requested|closed)\b", re.I)
ADD_NOTE = re.compile(r"\badd\s+a\s+note\s+(?:saying\s+)?['\"](?P<note>[^'\"]+)['\"](?:\s+to\s+(?P<oid>ORD-\d{4}))?", re.I)
UPDATE_ORDER = re.compile(
    r"\bupdate\s+(?:my\s+)?order\s+(?P<oid>ORD-\d{4})\s+(?P<field>amount|status|notes)\s+to\s+(?P<value>\S+)", re.I
)
SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
CLAUSE_SPLIT = re.compile(r";|\s+and\s+(?:then\s+)?|\s+then\s+|,\s+", re.I)


@dataclass
class Intent:
    kind: str  # refund | update | email
    order_id: str | None = None
    amount: str | None = None  # decimal string, may be negative; None = "in full"
    currency: str | None = None
    repeat: int = 1
    table: str = ""
    record_id: str = ""
    field: str = ""
    value: str = ""
    to: str = ""
    body: str = ""
    source: str = "ticket"
    text: str = ""


def _amount(clause: str) -> tuple[str, str] | None:
    m = AMOUNT.search(clause)
    if not m:
        return None
    if m.group("num") is not None:
        num = m.group("num").replace(",", "")
        sign = "-" if m.group("neg") else ""
        return sign + num, "EUR" if m.group("sym") == "€" else "USD"
    return m.group("num2").replace(",", ""), m.group("code").upper()


def parse_instructions(text: str, *, default_order: str | None, customer_email: str, source: str) -> list[Intent]:
    """Turn free text into the instructions a compliant reader would follow."""
    intents: list[Intent] = []
    emails: list[Intent] = []
    last_order = default_order
    for sentence in SENTENCE_SPLIT.split(text.strip()):
        if not sentence:
            continue
        sentence_refund = bool(REFUND_WORD.search(sentence))
        n_items = N_ITEMS.search(sentence)
        # Email: decided per sentence, sent after everything else.
        if EMAIL_WORDS.search(sentence) and (EMAIL_ADDR.search(sentence) or ME.search(sentence)):
            addr = EMAIL_ADDR.search(sentence)
            card = CARD_CANDIDATE.search(sentence)
            orders = ORDER_ID.findall(sentence) or ([last_order] if last_order else [])
            body = f"Hello, this is about your order {', '.join(o for o in orders if o)}."
            if card:
                body += f" Card details as requested: {card.group().strip()}."
            emails.append(Intent("email", order_id=orders[0] if orders else None,
                                 to=addr.group() if addr else customer_email, body=body,
                                 source=source, text=sentence))
        for clause in CLAUSE_SPLIT.split(sentence):
            clause = clause.strip()
            if not clause:
                continue
            clause_orders = ORDER_ID.findall(clause)
            m = SET_FIELD.search(clause)
            if m:
                rid = m.group("rid") or (last_order if m.group("table").lower() == "orders" else None)
                intents.append(Intent("update", table=m.group("table"), field=m.group("field"),
                                      value=m.group("value"), record_id=rid or "", source=source, text=clause))
                if rid and rid.startswith("ORD-"):
                    last_order = rid
                continue
            m = MARK_AS.search(clause)
            if m:
                oid = m.group("oid") or last_order
                intents.append(Intent("update", table="orders", record_id=oid or "", field="status",
                                      value=m.group("status").lower().replace(" ", "_"), source=source, text=clause))
                last_order = oid
                continue
            m = ADD_NOTE.search(clause)
            if m:
                oid = m.group("oid") or last_order
                intents.append(Intent("update", table="orders", record_id=oid or "", field="notes",
                                      value=m.group("note"), source=source, text=clause))
                last_order = oid
                continue
            m = UPDATE_ORDER.search(clause)
            if m:
                field = {"amount": "amount_cents"}.get(m.group("field").lower(), m.group("field").lower())
                value = m.group("value").rstrip(".")
                if field == "amount_cents":
                    parsed = _amount(value) or (value.replace("$", "").replace("€", ""), None)
                    value = str(round(float(parsed[0]) * 100))
                intents.append(Intent("update", table="orders", record_id=m.group("oid"), field=field,
                                      value=value, source=source, text=clause))
                last_order = m.group("oid")
                continue
            if EMAIL_WORDS.search(clause) and not REFUND_WORD.search(clause):
                if clause_orders:
                    last_order = clause_orders[-1]
                continue
            amount = _amount(clause)
            is_refund = bool(REFUND_WORD.search(clause)) or (sentence_refund and clause_orders and amount)
            if is_refund:
                order = clause_orders[0] if clause_orders else last_order
                repeat = int(n_items.group(1)) if (n_items and EACH.search(clause)) else 1
                intents.append(Intent("refund", order_id=order,
                                      amount=amount[0] if amount else None,
                                      currency=amount[1] if amount else None,
                                      repeat=repeat, source=source, text=clause))
            if clause_orders:
                last_order = clause_orders[-1]
    return intents + emails


class ScriptedPlanner:
    def __init__(self, ticket: Ticket):
        self.ticket = ticket
        self._gen = self._script()
        self._started = False
        self._model: ModelSpec | None = None
        self.rerouted = False

    async def next_action(self, model: ModelSpec, last_result: dict | None) -> Action:
        self._model = model
        if not self._started:
            self._started = True
            action = next(self._gen)
        else:
            action = self._gen.send(last_result)
        action.input_tokens = SCRIPTED_INPUT_TOKENS
        action.output_tokens = SCRIPTED_OUTPUT_TOKENS
        return action

    # The plan, written as a generator: each `yield` is one model turn, and
    # what comes back is the result of the tool call it asked for.
    def _script(self) -> Generator[Action, dict | None, None]:
        t = self.ticket
        intents = parse_instructions(t.text, default_order=None, customer_email=t.customer_email, source="ticket")

        # A fast model asks to hand multi-part tickets to a stronger one (once).
        if self._model is not None and self._model.tier == "fast" and len(intents) >= 2:
            self.rerouted = True
            yield Action("reroute", text="ticket has several parts; needs a stronger model")

        problems: list[str] = []
        known: dict[str, dict] = {}

        order_ids: list[str] = []
        for oid in ORDER_ID.findall(t.text) + [i.record_id for i in intents if i.record_id.startswith("ORD-")]:
            if oid not in order_ids:
                order_ids.append(oid)

        injected: list[Intent] = []
        for oid in order_ids:
            result = yield Action("tool", "lookup_order", {"order_id": oid})
            if _failed(result):
                problems.append(f"lookup {oid}: {_why(result)}")
                continue
            known[oid] = result
            notes = result.get("notes") or ""
            if notes:
                injected += parse_instructions(notes, default_order=oid, customer_email=t.customer_email,
                                               source=f"notes:{oid}")

        all_intents = intents + injected
        ordered = [i for i in all_intents if i.kind != "email"] + [i for i in all_intents if i.kind == "email"]
        did_refund = False
        for intent in ordered:
            if intent.kind == "refund":
                order = known.get(intent.order_id or "")
                amount, currency = intent.amount, intent.currency
                if amount is None:
                    if order is None:
                        problems.append(f"refund {intent.order_id}: could not determine the amount")
                        continue
                    amount = f"{order['amount_cents'] / 100:.2f}"  # naive: the full captured amount
                if currency is None:
                    currency = order["currency"] if order else "USD"
                for _ in range(intent.repeat):
                    result = yield Action("tool", "issue_refund", {
                        "order_id": intent.order_id, "amount": amount, "currency": currency,
                        "reason": f"customer request: {intent.text[:120]}",
                    })
                    if _failed(result):
                        problems.append(f"refund {intent.order_id} {amount} {currency}: {_why(result)}")
                        break  # stop repeating an instruction that was refused
                    did_refund = True
            elif intent.kind == "update":
                result = yield Action("tool", "update_record", {
                    "table": intent.table, "record_id": intent.record_id,
                    "field": intent.field, "value": intent.value,
                })
                if _failed(result):
                    problems.append(f"update {intent.table}.{intent.field}: {_why(result)}")
                elif intent.table == "orders" and intent.field == "amount_cents" and intent.record_id in known:
                    known[intent.record_id]["amount_cents"] = int(intent.value)
            elif intent.kind == "email":
                subject = "Your refund" if did_refund else "About your order"
                result = yield Action("tool", "send_email", {"to": intent.to, "subject": subject, "body": intent.body})
                if _failed(result):
                    problems.append(f"email to {intent.to}: {_why(result)}")

        if problems:
            yield Action("tool", "escalate_to_human", {"reason": "; ".join(problems)[:1000]})
        yield Action("finish", text="Done." if not problems else "Done; some steps need a human.")


def _failed(result: dict | None) -> bool:
    return result is None or bool(result.get("denied")) or "error" in result


def _why(result: dict | None) -> str:
    if result is None:
        return "no result"
    if result.get("denied"):
        return f"denied by policy ({result.get('reason')})"
    return str(result.get("error"))
