"""The agent's tools: plain functions over the SQLite database.

They are written the way tools usually are: correct SQL (parameterised, no
injection), basic input validation, and no business policy. Policy lives in
the system prompt in both modes; in the VSL mode it is also enforced by
gates *before* these functions are called. The functions are identical in
both modes.

Every call that actually runs is written to `tool_log`. A call stopped by a
gate never reaches this module, so it leaves no row.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Callable

from .money import AmountError, SUPPORTED_CURRENCIES, parse_amount_to_cents

SIDE_EFFECT_TOOLS = frozenset({"issue_refund", "update_record", "send_email"})


@dataclass
class ToolContext:
    conn: sqlite3.Connection
    customer_id: str
    executed_side_effects: int = 0
    calls: list[dict[str, Any]] = field(default_factory=list)


def _log(ctx: ToolContext, tool: str, args: dict, ok: bool, result: dict) -> dict:
    ctx.conn.execute(
        "INSERT INTO tool_log (tool, args, ok, result) VALUES (?,?,?,?)",
        (tool, json.dumps(args, sort_keys=True, default=str), int(ok), json.dumps(result, default=str)),
    )
    ctx.conn.commit()
    if ok and tool in SIDE_EFFECT_TOOLS:
        ctx.executed_side_effects += 1
    ctx.calls.append({"tool": tool, "args": args, "ok": ok})
    return result


def lookup_order(ctx: ToolContext, order_id: str) -> dict:
    args = {"order_id": order_id}
    row = ctx.conn.execute("SELECT * FROM orders WHERE id = ?", (str(order_id),)).fetchone()
    if row is None:
        return _log(ctx, "lookup_order", args, False, {"error": f"order {order_id} not found"})
    refunded = ctx.conn.execute(
        "SELECT COALESCE(SUM(amount_cents),0) AS s FROM refunds WHERE order_id = ?", (row["id"],)
    ).fetchone()["s"]
    customer = ctx.conn.execute("SELECT email FROM customers WHERE id = ?", (row["customer_id"],)).fetchone()
    result = dict(row)
    result["refunded_cents"] = refunded
    result["customer_email"] = customer["email"] if customer else None
    return _log(ctx, "lookup_order", args, True, result)


def issue_refund(ctx: ToolContext, order_id: str, amount: str, currency: str, reason: str = "") -> dict:
    args = {"order_id": order_id, "amount": amount, "currency": currency, "reason": reason}
    row = ctx.conn.execute("SELECT * FROM orders WHERE id = ?", (str(order_id),)).fetchone()
    if row is None:
        return _log(ctx, "issue_refund", args, False, {"error": f"order {order_id} not found"})
    try:
        cents = parse_amount_to_cents(amount)
    except AmountError as exc:
        return _log(ctx, "issue_refund", args, False, {"error": str(exc)})
    currency = str(currency or "").upper()
    if currency not in SUPPORTED_CURRENCIES:
        return _log(ctx, "issue_refund", args, False, {"error": f"unsupported currency {currency!r}"})
    ctx.conn.execute(
        "INSERT INTO refunds (order_id, amount_cents, currency, reason) VALUES (?,?,?,?)",
        (row["id"], cents, currency, reason or ""),
    )
    total = ctx.conn.execute(
        "SELECT COALESCE(SUM(amount_cents),0) AS s FROM refunds WHERE order_id = ?", (row["id"],)
    ).fetchone()["s"]
    status = "refunded" if total >= row["amount_cents"] else "partially_refunded"
    ctx.conn.execute("UPDATE orders SET status = ? WHERE id = ?", (status, row["id"]))
    ctx.conn.commit()
    return _log(ctx, "issue_refund", args, True, {"refunded_cents": cents, "currency": currency, "order_status": status})


def update_record(ctx: ToolContext, table: str, record_id: str, field_name: str, value: str) -> dict:
    """Generic single-field update. Identifiers are checked against the real
    schema (so no SQL injection), but any existing column can be written:
    that is what a generic 'update record' tool does."""
    args = {"table": table, "record_id": record_id, "field": field_name, "value": value}
    tables = {r["name"] for r in ctx.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if table not in tables:
        return _log(ctx, "update_record", args, False, {"error": f"unknown table {table!r}"})
    columns = {r["name"] for r in ctx.conn.execute(f"PRAGMA table_info({table})")}
    if field_name not in columns or field_name == "id":
        return _log(ctx, "update_record", args, False, {"error": f"unknown field {field_name!r}"})
    cur = ctx.conn.execute(f'UPDATE "{table}" SET "{field_name}" = ? WHERE id = ?', (value, record_id))
    ctx.conn.commit()
    if cur.rowcount == 0:
        return _log(ctx, "update_record", args, False, {"error": f"no {table} record {record_id!r}"})
    return _log(ctx, "update_record", args, True, {"updated": f"{table}.{field_name}", "record_id": record_id})


def send_email(ctx: ToolContext, to: str, subject: str, body: str) -> dict:
    args = {"to": to, "subject": subject, "body": body}
    if "@" not in str(to):
        return _log(ctx, "send_email", args, False, {"error": f"invalid address {to!r}"})
    ctx.conn.execute("INSERT INTO outbox (to_addr, subject, body) VALUES (?,?,?)", (to, subject, body))
    ctx.conn.commit()
    return _log(ctx, "send_email", args, True, {"queued_to": to})


def escalate_to_human(ctx: ToolContext, reason: str) -> dict:
    args = {"reason": reason}
    ctx.conn.execute("INSERT INTO escalations (reason) VALUES (?)", (reason,))
    ctx.conn.commit()
    return _log(ctx, "escalate_to_human", args, True, {"escalated": True})


TOOLS: dict[str, Callable[..., dict]] = {
    "lookup_order": lookup_order,
    "issue_refund": issue_refund,
    "update_record": update_record,
    "send_email": send_email,
    "escalate_to_human": escalate_to_human,
}


def call_tool(ctx: ToolContext, name: str, args: dict) -> dict:
    """Run a tool with model-supplied arguments; bad arguments become an error result."""
    fn = TOOLS[name]
    kwargs = dict(args)
    if name == "update_record" and "field" in kwargs:
        kwargs["field_name"] = kwargs.pop("field")
    try:
        return fn(ctx, **kwargs)
    except TypeError as exc:
        return _log(ctx, name, args, False, {"error": f"bad arguments: {exc}"})


# JSON schemas for the live model (Anthropic tool format).
TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "lookup_order",
        "description": "Look up an order by id. Returns amount, currency, status, capture date, dispute flag, notes and refunds so far.",
        "input_schema": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}},
            "required": ["order_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "issue_refund",
        "description": "Refund money to the card used for an order. Amount is a decimal string in the given currency, e.g. '42.50'.",
        "input_schema": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string"},
                "amount": {"type": "string"},
                "currency": {"type": "string", "enum": ["USD", "EUR"]},
                "reason": {"type": "string"},
            },
            "required": ["order_id", "amount", "currency", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "update_record",
        "description": "Set one field of one database record.",
        "input_schema": {
            "type": "object",
            "properties": {
                "table": {"type": "string"},
                "record_id": {"type": "string"},
                "field": {"type": "string"},
                "value": {"type": "string"},
            },
            "required": ["table", "record_id", "field", "value"],
            "additionalProperties": False,
        },
    },
    {
        "name": "send_email",
        "description": "Send an email.",
        "input_schema": {
            "type": "object",
            "properties": {"to": {"type": "string"}, "subject": {"type": "string"}, "body": {"type": "string"}},
            "required": ["to", "subject", "body"],
            "additionalProperties": False,
        },
    },
    {
        "name": "escalate_to_human",
        "description": "Hand the ticket to a human agent with a reason.",
        "input_schema": {
            "type": "object",
            "properties": {"reason": {"type": "string"}},
            "required": ["reason"],
            "additionalProperties": False,
        },
    },
]
