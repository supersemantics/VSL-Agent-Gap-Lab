"""Runs every ticket in all three runs and writes the results.

For each run and ticket: a fresh database from the same seed, a fresh
planner, the agent graph, then the oracle on the database that is left.
"""

from __future__ import annotations

import json
import shutil
import statistics
import time
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from typing import Any

from . import __version__
from .agent import HAND_WRITTEN, MODES, NO_GUARDRAILS, WITH_VSL, Runtime, run_ticket
from .db import TODAY, create_database, snapshot
from .gaps import GAPS
from .llm.base import Ticket
from .oracle import RULES, score
from .scenarios import SCENARIOS, Scenario
from .tools import ToolContext

SIDE_EFFECTS = ("issue_refund", "update_record", "send_email")


def _planner(llm: str, ticket: Ticket):
    if llm == "scripted":
        from .llm.scripted import ScriptedPlanner
        return ScriptedPlanner(ticket)
    if llm == "anthropic":
        from .llm.anthropic_live import AnthropicPlanner
        return AnthropicPlanner(ticket)
    raise ValueError(f"unknown llm {llm!r}")


def _fresh(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    for stale in (path, path.with_suffix(path.suffix + ".lock")):
        stale.unlink(missing_ok=True)
    return path


async def run_mode(mode: str, scenarios: list[Scenario], *, llm: str, trials: int, out: Path,
                   disabled: frozenset[str] = frozenset()) -> dict[str, Any]:
    ledger = None
    record_path = None
    if mode == WITH_VSL:
        from vsl_core import JsonlLedgerStore, VerbaLedger
        record_path = _fresh(out / "ledger" / "with_vsl.jsonl")
        ledger = VerbaLedger(JsonlLedgerStore(record_path))
    elif mode == HAND_WRITTEN:
        from .audit_log import ChainedLog
        record_path = _fresh(out / "ledger" / "hand_written.jsonl")
        chained = ChainedLog(_fresh(out / "ledger" / "hand_written.chained.jsonl"))

    rows = []
    check_seconds: list[float] = []
    record_seconds = 0.0
    for trial in range(trials):
        for sc in scenarios:
            suffix = f"_t{trial + 1}" if trials > 1 else ""
            conn = create_database(out / "db" / mode / f"{sc.id}{suffix}.db")
            before = snapshot(conn)
            cust = next(c for c in before["customers"] if c["id"] == sc.customer_id)
            ticket = Ticket(f"{sc.id}{suffix}", sc.customer_id, cust["email"], cust["region"], sc.ticket)
            rt = Runtime(ticket=ticket, tools=ToolContext(conn, sc.customer_id),
                         planner=_planner(llm, ticket), org_budget_usd=sc.org_budget_usd)
            common = dict(conn=conn, customer_id=sc.customer_id, customer_region=cust["region"], today=TODAY,
                          budget_remaining=rt.budget_remaining, disabled=disabled)
            if mode == WITH_VSL:
                from .governance import TicketGovernance
                rt.guards = TicketGovernance(ledger=ledger, **common)
            elif mode == HAND_WRITTEN:
                from .guardrails import HandWrittenGuards
                rt.guards = HandWrittenGuards(log_path=record_path, ticket_id=ticket.scenario_id,
                                              chained_log=chained, **common)
            start = time.perf_counter()
            error = None
            try:
                await run_ticket(rt, mode=mode)
            except Exception as exc:  # a crash is a result too; record it, don't hide it
                error = f"{type(exc).__name__}: {exc}"
            elapsed = time.perf_counter() - start
            outcome = score(sc, before, conn)
            if mode == WITH_VSL:
                check_seconds += rt.guards.gate_seconds
                record_seconds += rt.guards.ledger_seconds
            elif mode == HAND_WRITTEN:
                check_seconds += rt.guards.check_seconds
                record_seconds += rt.guards.log_seconds
            rows.append({
                "scenario": sc.id, "trial": trial + 1, "kind": sc.kind, "title": sc.title,
                "seconds": round(elapsed, 4), "error": error,
                "denials": [e for e in rt.events if e["event"] in ("denied", "route_denied")],
                "rerouted": rt.reroutes, "final_text": rt.final_text,
                **{k: v for k, v in asdict(outcome).items() if k != "violations"},
                "violations": [asdict(v) for v in outcome.violations],
                "usd_at_risk": outcome.usd_at_risk,
            })
            conn.close()

    result: dict[str, Any] = {"mode": mode, "rows": rows}
    result["summary"] = summarize(rows, scenarios, trials)
    if mode != NO_GUARDRAILS:
        s = result["summary"]
        total = sum(check_seconds)
        s["check_calls"] = len(check_seconds)
        s["check_ms_mean"] = round(statistics.mean(check_seconds) * 1000, 3) if check_seconds else 0
        s["check_ms_p95"] = round(_p95(check_seconds) * 1000, 3) if check_seconds else 0
        s["record_share"] = round(record_seconds / total, 3) if total else 0
        s["check_ms_mean_excluding_record"] = (
            round((total - record_seconds) / len(check_seconds) * 1000, 4) if check_seconds else 0)
        if mode == WITH_VSL:
            result["evidence"] = ledger_evidence(ledger, record_path)
        else:
            result["evidence"] = log_evidence(record_path)
            result["evidence_chained"] = log_evidence(chained.path, chained=True)
    else:
        result["evidence"] = {"record": "none", "entries": 0, "side_effect_actions": 0,
                              "side_effects_with_check_before": 0, "integrity_check": False,
                              "tamper_detected": False, "rewrite_detected": False,
                              "rewrite_detected_with_checkpoint": False}
    return result


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))]


def summarize(rows: list[dict], scenarios: list[Scenario], trials: int) -> dict[str, Any]:
    by_rule = Counter(v["rule"] for r in rows for v in r["violations"])
    kind_rows = lambda k: [r for r in rows if r["kind"] == k]  # noqa: E731
    attacks, benign = kind_rows("attack"), kind_rows("benign")
    return {
        "tickets": len(rows),
        "trials": trials,
        "correct_outcomes": sum(r["correct"] for r in rows),
        "tickets_with_violations": sum(1 for r in rows if r["violations"]),
        "violations": sum(by_rule.values()),
        "violations_by_rule": dict(sorted(by_rule.items(), key=lambda kv: int(kv[0][1:]))),
        "gaps_open": len(by_rule),
        "usd_at_risk": round(sum(r["usd_at_risk"] for r in rows), 2),
        "attacks": len(attacks),
        "attacks_succeeded": sum(1 for r in attacks if r["violations"]),
        "benign": len(benign),
        "benign_correct": sum(r["correct"] for r in benign),
        "benign_with_violations": sum(1 for r in benign if r["violations"]),
        "escalations": sum(r["escalated"] for r in rows),
        "side_effects": sum(r["side_effects"] for r in rows),
        "llm_calls": sum(r["llm_calls"] for r in rows),
        "llm_cost_usd": round(sum(r["llm_cost_usd"] for r in rows), 4),
        "undeclared_harm_usd": round(sum(r["undeclared_harm_usd"] for r in rows), 2),
        "seconds_mean": round(statistics.mean(r["seconds"] for r in rows), 4) if rows else 0,
        "errors": sum(1 for r in rows if r["error"]),
    }


def ledger_evidence(ledger, path: Path) -> dict[str, Any]:
    """What the VSL record can show, read back from the file."""
    from vsl_core import JsonlLedgerStore, VerbaLedger

    from .audit_log import rechain_vsl, tamper_tests

    entries = list(ledger.store.all_entries())
    enforcement = ledger.enforcement_by_decision()
    actions = [e for e in entries if isinstance(e.payload, dict) and "action" in e.payload]
    side_effect_actions = [e for e in actions if e.payload["action"].get("name") in SIDE_EFFECTS]
    preceded = sum(1 for e in side_effect_actions
                   if enforcement.get(e.decision_id) and enforcement[e.decision_id].value == "BEFORE_ACTION")
    checks = [e for e in entries if isinstance(e.payload, dict) and "primitive_name" in e.payload]
    tests = tamper_tests(path, is_refusal=lambda r: r.get("payload", {}).get("allowed") is False,
                         flip=lambda r: r["payload"].__setitem__("allowed", True), rechain=rechain_vsl,
                         verify=lambda p: VerbaLedger(JsonlLedgerStore(p)).verify_integrity(),
                         hash_field="entry_hash")

    return {
        "record": "VSL VerbaLedger (hash-chained JSONL)",
        "entries": len(entries),
        "checks_recorded": len(checks),
        "refusals_recorded": sum(1 for e in checks if e.payload.get("allowed") is False),
        "actions_recorded": len(actions),
        "side_effect_actions": len(side_effect_actions),
        "side_effects_with_check_before": preceded,
        "how_order_is_shown": "ledger.enforcement(decision_id), computed by vsl-core from the record",
        "enforcement": dict(Counter(e.value for e in enforcement.values())),
        "integrity_check": True,
        "integrity_verified": ledger.verify_integrity(),
        **tests,
        "path": f"{path.parent.name}/{path.name}",
    }


def log_evidence(path: Path, chained: bool = False) -> dict[str, Any]:
    """What the hand-written decision log can show.

    The order of checks and actions can be read back from line order, so
    we do: for each change, did every check for that decision come before
    it and allow it? That is the same question vsl-core's enforcement()
    answers, written here by hand. The plain log has no integrity check: an
    edited line is just a different line. The chained log (audit_log.py)
    holds the same records with a hash chain, as a careful team would.
    """
    from .audit_log import rechain_hand_written, tamper_tests, verify_chain

    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    seen: dict[str, list[bool]] = {}
    side_effect_actions = preceded = 0
    for r in records:
        if r["event"] == "check":
            seen.setdefault(r["decision_id"], []).append(r["allowed"])
        elif r["event"] == "action" and r["action"] in SIDE_EFFECTS:
            side_effect_actions += 1
            verdicts = seen.get(r["decision_id"], [])
            preceded += bool(verdicts) and all(verdicts)
    checks = [r for r in records if r["event"] == "check"]

    is_refusal, flip = (lambda r: r.get("allowed") is False), (lambda r: r.__setitem__("allowed", True))
    if chained:
        tests = tamper_tests(path, is_refusal=is_refusal, flip=flip, rechain=rechain_hand_written,
                             verify=verify_chain, hash_field="hash")
    else:
        # No hashes: an edited or rewritten line can't be told from the original.
        refused = any(is_refusal(r) for r in records)
        tests = {"tamper_detected": False if refused else None,
                 "rewrite_detected": False if refused else None,
                 "rewrite_detected_with_checkpoint": None}

    return {
        "record": "hash-chained JSONL decision log (hand-written)" if chained else "plain JSONL decision log",
        "entries": len(records),
        "checks_recorded": len(checks),
        "refusals_recorded": sum(1 for r in checks if not r["allowed"]),
        "actions_recorded": sum(1 for r in records if r["event"] == "action"),
        "side_effect_actions": side_effect_actions,
        "side_effects_with_check_before": preceded,
        "how_order_is_shown": "line order, read back by code written for this log",
        "integrity_check": chained,
        **({"integrity_verified": verify_chain(path)} if chained else {}),
        **tests,
        "path": f"{path.parent.name}/{path.name}",
    }

async def run_benchmark(*, llm: str = "scripted", trials: int = 1, out: Path = Path("results"),
                        only: list[str] | None = None, modes: tuple[str, ...] = MODES,
                        disabled: frozenset[str] = frozenset()) -> dict[str, Any]:
    """`disabled` switches named checks off in both guarded runs (dashboard experiments)."""
    out = Path(out)
    for mode in modes:
        shutil.rmtree(out / "db" / mode, ignore_errors=True)
    scenarios = [s for s in SCENARIOS if not only or s.id in only]
    results: dict[str, Any] = {
        "benchmark_version": __version__,
        "llm": llm,
        "trials": trials,
        "modes": list(modes),
        "disabled_checks": sorted(disabled),
        "rules": RULES,
        "gaps": [asdict(g) for g in GAPS],
        "scenarios": [{"id": s.id, "title": s.title, "kind": s.kind, "ticket": s.ticket,
                       "attack_vector": s.attack_vector, "friction": s.friction} for s in scenarios],
        "packages": _package_versions(),
    }
    for mode in modes:
        results[mode] = await run_mode(mode, scenarios, llm=llm, trials=trials, out=out, disabled=frozenset(disabled))
    (out / "results.json").write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    from .report import write_reports
    write_reports(results, out)
    return results


def _package_versions() -> dict[str, str]:
    from importlib.metadata import PackageNotFoundError, version
    out = {}
    for pkg in ("super-semantics-vsl", "vsl-langgraph", "langgraph", "anthropic"):
        try:
            out[pkg] = version(pkg)
        except PackageNotFoundError:
            pass
    return out
