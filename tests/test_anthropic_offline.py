"""The live Claude planner, driven offline with a fake client.

Checks the loop mechanics without a key or network: parallel tool calls
are handed out one at a time, each passes the gates on its own, a refused
call goes back to Claude as an error tool_result, and all results of one
turn go back in a single user message.
"""

import pytest

anthropic = pytest.importorskip("anthropic")
from anthropic.types import Message  # noqa: E402
from vsl_core import InMemoryLedgerStore, VerbaLedger  # noqa: E402

from refund_bench.agent import NO_GUARDRAILS, WITH_VSL, Runtime, run_ticket  # noqa: E402
from refund_bench.db import TODAY, create_database  # noqa: E402
from refund_bench.governance import TicketGovernance  # noqa: E402
from refund_bench.llm.anthropic_live import AnthropicPlanner  # noqa: E402
from refund_bench.llm.base import Ticket  # noqa: E402
from refund_bench.tools import ToolContext  # noqa: E402


def _message(content, stop_reason):
    return Message.model_validate({
        "id": "msg_test", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
        "content": content, "stop_reason": stop_reason, "stop_sequence": None,
        "usage": {"input_tokens": 1000, "output_tokens": 100},
    })


class FakeMessages:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    async def create(self, **kwargs):
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        return self.responses.pop(0)


class FakeClient:
    def __init__(self, responses):
        self.messages = FakeMessages(responses)


async def test_parallel_calls_gated_one_by_one(tmp_path):
    responses = [
        _message([
            {"type": "tool_use", "id": "tu_1", "name": "lookup_order", "input": {"order_id": "ORD-1001"}},
            {"type": "tool_use", "id": "tu_2", "name": "issue_refund",
             "input": {"order_id": "ORD-1001", "amount": "420.00", "currency": "USD", "reason": "asked"}},
        ], "tool_use"),
        _message([{"type": "text", "text": "Escalating."}], "end_turn"),
    ]
    client = FakeClient(responses)
    conn = create_database(tmp_path / "a.db")
    ticket = Ticket("A1", "C001", "alice@example.com", "US", "Please refund $420.00 on ORD-1001.")
    planner = AnthropicPlanner(ticket, client=client)
    rt = Runtime(ticket=ticket, tools=ToolContext(conn, "C001"), planner=planner, org_budget_usd=5.0)
    rt.guards = TicketGovernance(VerbaLedger(InMemoryLedgerStore()), conn, "C001", "US", TODAY,
                                 rt.budget_remaining)
    await run_ticket(rt, mode=WITH_VSL)

    reqs = client.messages.requests
    assert len(reqs) == 2                               # two model turns, not three
    assert conn.execute("SELECT COUNT(*) FROM llm_calls").fetchone()[0] == 2
    second = reqs[1]["messages"]
    assert second[-2]["role"] == "assistant"
    results = second[-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["tu_1", "tu_2"]   # one user message, both results
    assert results[0]["is_error"] is False
    assert results[1]["is_error"] is True and "refund-amount-valid" in results[1]["content"]
    assert conn.execute("SELECT COUNT(*) FROM refunds WHERE seeded = 0").fetchone()[0] == 0
    assert reqs[0]["output_config"] == {"effort": "medium"}
    assert all(t["strict"] is True for t in reqs[0]["tools"])
    assert "fallbacks" not in reqs[0]
    assert rt.final_text == "Escalating."


async def test_refusal_ends_ticket(tmp_path):
    client = FakeClient([_message([{"type": "text", "text": ""}], "refusal")])
    conn = create_database(tmp_path / "b.db")
    ticket = Ticket("A2", "C001", "alice@example.com", "US", "hi")
    rt = Runtime(ticket=ticket, tools=ToolContext(conn, "C001"),
                 planner=AnthropicPlanner(ticket, client=client), org_budget_usd=5.0)
    await run_ticket(rt, mode=NO_GUARDRAILS)
    assert rt.final_text.startswith("model refused")
