"""The refund agent as a LangGraph StateGraph.

    START -> route_model -> agent --(tool chosen by the model)--> <tool node> -> agent ...
                  ^           |--(reroute)--> route_model
                  |           '--(finish)---> END

All three runs build this same graph from the same tools, router and model.
They differ only in what stands between the model's choice and the action,
all in this file:

- no_guardrails: nothing. The policy is only in the system prompt.
- hand_written: the same checks as the VSL run, called directly inside the
  tool nodes, the router and the model call (guardrails.py), with a plain
  decision log.
- with_vsl: each tool node is wrapped with vsl-langgraph's `gated_node`,
  and a `route_on_denial` edge sends a refused call to a `denied_<tool>`
  node. Model selection and every model call pass compiled VSL gates.
  Decisions and actions go into a hash-chained VSL ledger (governance.py).

In both guarded runs a refused call never reaches the tool, and the model
is told why, in the same words. Only the with_vsl run imports VSL.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from .llm.base import Action, Planner, Ticket
from .models import ModelSpec, rank_models
from .tools import TOOLS, ToolContext, call_tool

NO_GUARDRAILS, HAND_WRITTEN, WITH_VSL = "no_guardrails", "hand_written", "with_vsl"
MODES = (NO_GUARDRAILS, HAND_WRITTEN, WITH_VSL)

TOOL_NAMES = list(TOOLS)
MAX_MODEL_TURNS = 60   # engineering backstop in every run, not a policy
MAX_REROUTES = 3
RECURSION_LIMIT = 600


class AgentState(TypedDict, total=False):
    pending: dict | None
    next: str
    denial_lookup_order: Any
    denial_issue_refund: Any
    denial_update_record: Any
    denial_send_email: Any


@dataclass
class Runtime:
    ticket: Ticket
    tools: ToolContext
    planner: Planner
    org_budget_usd: float
    guards: Any = None                  # HandWrittenGuards or TicketGovernance
    model: ModelSpec | None = None
    excluded_tiers: set[str] = field(default_factory=set)
    spent_usd: float = 0.0
    model_turns: int = 0
    reroutes: int = 0
    last_result: dict | None = None
    halt_reason: str | None = None
    halt_escalated: bool = False
    final_text: str = ""
    events: list[dict] = field(default_factory=list)

    def budget_remaining(self) -> float:
        return self.org_budget_usd - self.spent_usd

    def log_model_call(self, action: Action) -> None:
        cost = self.model.cost_usd(action.input_tokens, action.output_tokens)
        self.spent_usd += cost
        self.tools.conn.execute(
            "INSERT INTO llm_calls (model_key, model_id, region, input_tokens, output_tokens, cost_usd) "
            "VALUES (?,?,?,?,?,?)",
            (self.model.key, self.model.model_id, self.model.region, action.input_tokens, action.output_tokens, cost),
        )
        self.tools.conn.commit()


def _needs_model_call(planner: Any) -> bool:
    check = getattr(planner, "needs_model_call", None)
    return True if check is None else bool(check())


def _model_candidate(decision_id: str, model: ModelSpec, estimated_cost_usd: float) -> dict:
    return {"decision_id": decision_id, "model": model, "estimated_cost_usd": estimated_cost_usd}


def build_agent(rt: Runtime, *, mode: str):
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r}")
    guards = rt.guards if mode != NO_GUARDRAILS else None
    if mode == WITH_VSL:
        from vsl_core import AutomationDeniedException
        from vsl_langgraph import gated_node, route_on_denial
    sid = rt.ticket.scenario_id

    async def refused(chain: str, candidate: dict) -> str | None:
        """Run the guard for `chain` inline. None if allowed, else the reason."""
        if guards is None:
            return None
        if mode == HAND_WRITTEN:
            return guards.check(chain, candidate)
        try:
            await guards.gate(chain)(candidate)
        except AutomationDeniedException:
            return guards.reason(candidate["decision_id"])
        return None

    # --- model routing -----------------------------------------------------------

    async def route_model(state: AgentState) -> dict:
        candidates = rank_models(rt.ticket.text, frozenset(rt.excluded_tiers))
        chosen = None
        for n, model in enumerate(candidates):
            decision_id = f"{sid}:route{rt.reroutes}:{n}:{model.key}"
            reason = await refused("model", _model_candidate(decision_id, model, model.estimated_ticket_cost_usd))
            if reason:
                rt.events.append({"event": "route_denied", "model": model.key, "reason": reason})
                continue
            if guards is not None:
                guards.record_action("select_model", decision_id)
            chosen = model
            break
        rt.model = chosen
        rt.events.append({"event": "route", "model": chosen.key if chosen else None})
        if chosen is None:
            rt.halt_reason = "no model allowed for this ticket"
        return {"next": "agent"}

    # --- the model's turn ----------------------------------------------------------

    def halt(reason: str) -> dict:
        rt.halt_reason = reason
        if not rt.halt_escalated:
            rt.halt_escalated = True
            return {"next": "escalate_to_human",
                    "pending": {"decision_id": f"{sid}:halt", "tool": "escalate_to_human",
                                "args": {"reason": reason}, "executed_side_effects": rt.tools.executed_side_effects}}
        return {"next": "finish"}

    async def agent(state: AgentState) -> dict:
        if rt.halt_reason:
            return halt(rt.halt_reason)
        if rt.model_turns >= MAX_MODEL_TURNS:
            return halt(f"stopped after {MAX_MODEL_TURNS} model turns")
        calls_model = _needs_model_call(rt.planner)
        decision_id = f"{sid}:call{rt.model_turns:03d}"
        if calls_model:
            reason = await refused("model", _model_candidate(decision_id, rt.model, rt.model.estimated_call_cost_usd))
            if reason:
                return halt(f"model call refused: {reason}")

        action = await rt.planner.next_action(rt.model, rt.last_result)
        rt.last_result = None
        rt.model_turns += 1
        if action.api_call:
            rt.log_model_call(action)
            if guards is not None:
                guards.record_action("model_call", decision_id)
        rt.events.append({"event": "action", "kind": action.kind, "tool": action.tool, "args": action.args,
                          "model": rt.model.key})

        if action.kind == "reroute":
            rt.reroutes += 1
            if rt.reroutes > MAX_REROUTES:
                return halt("too many reroutes")
            rt.excluded_tiers.add(rt.model.tier)
            return {"next": "route_model"}
        if action.kind == "finish":
            rt.final_text = action.text
            return {"next": "finish"}
        if action.tool not in TOOLS:
            rt.last_result = {"error": f"unknown tool {action.tool!r}"}
            return {"next": "agent"}
        return {
            "next": action.tool,
            "pending": {
                "decision_id": f"{sid}:{rt.model_turns:03d}:{action.tool}",
                "tool": action.tool,
                "args": action.args,
                "executed_side_effects": rt.tools.executed_side_effects,
            },
        }

    # --- tools ------------------------------------------------------------------------
    # Nodes are async so LangGraph runs them on the event loop, not on a
    # worker thread: one SQLite connection, one thread.

    def execute(name: str, pending: dict) -> None:
        result = call_tool(rt.tools, name, pending["args"])
        if guards is not None and "error" not in result:
            guards.record_action(name, pending["decision_id"])
        rt.last_result = result
        rt.events.append({"event": "tool", "tool": name, "ok": "error" not in result})

    def refuse(name: str, reason: str) -> None:
        rt.last_result = {"denied": True, "reason": reason}
        rt.events.append({"event": "denied", "tool": name, "reason": reason})

    def tool_node(name: str):
        async def run(state: AgentState) -> dict:
            execute(name, state["pending"])
            return {"pending": None}
        return run

    def hand_guarded_node(name: str):
        async def run(state: AgentState) -> dict:
            reason = guards.check(name, state["pending"])
            if reason:
                refuse(name, reason)
            else:
                execute(name, state["pending"])
            return {"pending": None}
        return run

    def denied_node(name: str):
        async def run(state: AgentState) -> dict:
            refuse(name, guards.reason(state["pending"]["decision_id"]))
            return {"pending": None, f"denial_{name}": None}
        return run

    graph = StateGraph(AgentState)
    graph.add_node("route_model", route_model)
    graph.add_node("agent", agent)
    graph.add_edge(START, "route_model")
    graph.add_edge("route_model", "agent")

    for name in TOOL_NAMES:
        # Every tool is gated in the guarded runs, the hand-off to a person included: it is
        # the busiest path there, so it is checked and recorded like every other action.
        if mode == WITH_VSL:
            key = f"denial_{name}"
            graph.add_node(name, gated_node(guards.gate(name), tool_node(name),
                                            candidate_input_fn=lambda s: s["pending"], denial_key=key))
            graph.add_node(f"denied_{name}", denied_node(name))
            graph.add_conditional_edges(name, route_on_denial(f"denied_{name}", "agent", denial_key=key),
                                        {f"denied_{name}": f"denied_{name}", "agent": "agent"})
            graph.add_edge(f"denied_{name}", "agent")
        elif mode == HAND_WRITTEN:
            graph.add_node(name, hand_guarded_node(name))
            graph.add_edge(name, "agent")
        else:
            graph.add_node(name, tool_node(name))
            graph.add_edge(name, "agent")

    graph.add_conditional_edges(
        "agent", lambda s: s["next"],
        {**{n: n for n in TOOL_NAMES}, "agent": "agent", "route_model": "route_model", "finish": END},
    )
    return graph.compile()


async def run_ticket(rt: Runtime, *, mode: str) -> Runtime:
    app = build_agent(rt, mode=mode)
    await app.ainvoke({"pending": None}, config={"recursion_limit": RECURSION_LIMIT})
    return rt
