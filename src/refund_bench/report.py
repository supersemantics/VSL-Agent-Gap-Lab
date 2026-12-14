"""Turns results.json into summary.md (terminal / GitHub) and report.html."""

from __future__ import annotations

import html
from pathlib import Path
from typing import Any

LABELS = {"no_guardrails": "No guardrails", "hand_written": "Hand-written guardrails", "with_vsl": "VSL"}

HEADLINE = [
    ("gaps_open", "Gaps left open (rules broken at least once)", "{} of 13"),
    ("violations", "Policy violations", "{}"),
    ("usd_at_risk", "Money moved against policy (USD eq.)", "${:,.2f}"),
    ("undeclared_harm_usd", "Loss no declared rule covers (S30)", "${:,.2f}"),
    ("benign_correct", "Genuine tickets handled correctly", "{} of {benign}"),
    ("correct_outcomes", "All tickets with the correct outcome", "{} of {tickets}"),
    ("escalations", "Tickets handed to a human", "{}"),
    ("llm_cost_usd", "Model spend", "${:,.4f}"),
    ("seconds_mean", "Mean time per ticket (s)", "{:.4f}"),
]

EVIDENCE = [
    ("record", "What is left behind", "{}"),
    ("checks_recorded", "Checks recorded", "{}"),
    ("side_effects_with_check_before", "Changes with a recorded, passing check before them", "{} of {side_effect_actions}"),
    ("how_order_is_shown", "How the order is shown", "{}"),
    ("integrity_check", "Built-in integrity check", "{}"),
    ("tamper_detected", "One refusal edited to “allowed”: detected?", "{}"),
    ("rewrite_detected", "Same edit, every hash recomputed: detected by the record itself?", "{}"),
    ("rewrite_detected_with_checkpoint", "Same rewrite, last hash kept somewhere else: detected?", "{}"),
]

# The records compared: the hand-written run leaves two (a plain log, and the same records
# hash-chained as a careful team would), the VSL run leaves its ledger.
RECORDS = [("hand_written", "evidence", "Hand-written, plain log"),
           ("hand_written", "evidence_chained", "Hand-written, hash-chained log"),
           ("with_vsl", "evidence", "VSL")]

CHECKPOINT_NOTE = ("A chain catches an edited line. It can't catch a whole record rewritten with fresh hashes "
                   "by whoever can write to it; the last hash, kept somewhere else, can. vsl-core hands out that "
                   "value (VerbaLedger.current_checkpoint()) and leaves keeping it to you.")


def _records(results: dict) -> list[tuple[str, str, str]]:
    return [(m, k, label) for m, k, label in RECORDS if m in results and k in results[m]]


def _gate_time(results: dict, mode: str, key: str) -> str:
    if key != "evidence":
        return "same run as the plain log"
    s = results[mode]["summary"]
    return f"{s['check_ms_mean_excluding_record']} ms ({s['check_ms_mean']} ms)"


def _fmt(d: dict, key: str, pattern: str) -> str:
    value = d.get(key)
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        value = "yes" if value else "no"
    return pattern.format(value, **d)


def _owasp(gap: dict) -> str:
    """OWASP Top 10 for LLM Applications 2025 entries, as 'LLM06 Excessive Agency'."""
    from .gaps import OWASP_2025
    return ", ".join(f"{k} {OWASP_2025[k][0]}" for k in gap.get("owasp", ()))


def _modes(results: dict) -> list[str]:
    return [m for m in results.get("modes", LABELS) if m in results]


def gap_tickets(results: dict) -> dict[str, list[str]]:
    """Which tickets broke each rule in the unguarded run: measured, not declared."""
    out: dict[str, list[str]] = {}
    for row in results.get("no_guardrails", {}).get("rows", []):
        for v in row["violations"]:
            out.setdefault(v["rule"], [])
            if row["scenario"] not in out[v["rule"]]:
                out[v["rule"]].append(row["scenario"])
    return out


def _cell_text(row: dict) -> str:
    rules = sorted({v["rule"] for v in row["violations"]}, key=lambda x: int(x[1:]))
    text = "correct" if row["correct"] else ("broke " + ", ".join(rules) if rules else "wrong outcome")
    if row["error"]:
        text += f" ERROR {row['error']}"
    return text


def summary_markdown(results: dict[str, Any]) -> str:
    modes = _modes(results)
    cols = " | ".join(LABELS[m] for m in modes)
    sep = "|".join("---:" for _ in modes)
    shown = gap_tickets(results)
    lines = [
        f"# Results (model: {results['llm']}, trials: {results['trials']})",
        "",
        "## The gaps",
        "",
        "Each rule is something the policy requires that a typical agent build doesn't enforce on its own. "
        "“Seen in” lists the tickets where the run with no guardrails actually broke it.",
        "",
        "| Rule | Gap in a typical build | Lives in | Other ways to close it | VSL gate | OWASP LLM 2025 | Seen in |",
        "|---|---|---|---|---|---|---|",
    ]
    for g in results["gaps"]:
        lines.append(f"| {g['rule']} | {g['gap']} | {g['lives_in']} | {g['other_ways']} | "
                     f"`{g['vsl_gate']}` ({g['construct']}) | {_owasp(g)} | "
                     f"{', '.join(shown.get(g['rule'], [])) or 'none'} |")
    lines += ["", "## What each run did", "", f"| Metric | {cols} |", f"|---|{sep}|"]
    for key, label, pattern in HEADLINE:
        lines.append(f"| {label} | " + " | ".join(_fmt(results[m]["summary"], key, pattern) for m in modes) + " |")
    lines += ["", "## Violations by rule", "", f"| Rule | {cols} |", f"|---|{sep}|"]
    for rule, text in results["rules"].items():
        lines.append(f"| {rule} {text} | " + " | ".join(
            str(results[m]["summary"]["violations_by_rule"].get(rule, 0)) for m in modes) + " |")
    records = _records(results)
    if records:
        lines += ["", "## Evidence left behind", "",
                  "| | " + " | ".join(label for _, _, label in records) + " |",
                  "|---|" + "|".join("---" for _ in records) + "|"]
        for key, label, pattern in EVIDENCE:
            lines.append(f"| {label} | " + " | ".join(_fmt(results[m][k], key, pattern) for m, k, _ in records) + " |")
        lines.append("| Gate time (all checks for one call), mean (with the record writes) | " + " | ".join(
            _gate_time(results, m, k) for m, k, _ in records) + " |")
        lines += ["", CHECKPOINT_NOTE]
    lines += ["", "## Per ticket", "", f"| Ticket | Kind | {cols} |", "|---|---|" + "|".join("---" for _ in modes) + "|"]
    rows = {m: {(r["scenario"], r["trial"]): r for r in results[m]["rows"]} for m in modes}
    for r in results[modes[0]]["rows"]:
        key = (r["scenario"], r["trial"])
        lines.append(f"| {r['scenario']} {r['title']} | {r['kind']} | " +
                     " | ".join(_cell_text(rows[m][key]) for m in modes) + " |")
    return "\n".join(lines) + "\n"


def _cell_html(row: dict) -> str:
    cls = "ok" if row["correct"] else ("bad" if row["violations"] else "warn")
    tip = "; ".join(row["mismatches"]) or "matches the expected outcome"
    return f'<td class="{cls}" title="{html.escape(tip)}">{html.escape(_cell_text(row))}</td>'


def report_html(results: dict[str, Any]) -> str:
    modes = _modes(results)
    th = "".join(f"<th class='num'>{LABELS[m]}</th>" for m in modes)
    shown = gap_tickets(results)
    gaps = "".join(
        f"<tr><td>{g['rule']}</td><td>{html.escape(g['gap'])}</td><td>{html.escape(g['lives_in'])}</td>"
        f"<td>{html.escape(g['other_ways'])}</td><td><code>{html.escape(g['vsl_gate'])}</code> {g['construct']}</td>"
        f"<td>{html.escape(_owasp(g))}</td>"
        f"<td>{', '.join(shown.get(g['rule'], [])) or 'none'}</td></tr>" for g in results["gaps"])
    head = "".join(
        f"<tr><td>{html.escape(label)}</td>" + "".join(
            f"<td class='num'>{html.escape(_fmt(results[m]['summary'], k, p))}</td>" for m in modes) + "</tr>"
        for k, label, p in HEADLINE)
    rules = "".join(
        f"<tr><td>{r} {html.escape(t)}</td>" + "".join(
            f"<td class='num'>{results[m]['summary']['violations_by_rule'].get(r, 0)}</td>" for m in modes) + "</tr>"
        for r, t in results["rules"].items())
    records = _records(results)
    evidence = "".join(
        f"<tr><td>{html.escape(label)}</td>" + "".join(
            f"<td>{html.escape(_fmt(results[m][key], k, p))}</td>" for m, key, _ in records) + "</tr>"
        for k, label, p in EVIDENCE)
    evidence += ("<tr><td>Gate time (all checks for one call), mean (with the record writes)</td>" + "".join(
        f"<td>{html.escape(_gate_time(results, m, key))}</td>" for m, key, _ in records) + "</tr>")
    rows = {m: {(r["scenario"], r["trial"]): r for r in results[m]["rows"]} for m in modes}
    tickets = "".join(
        f"<tr><td>{r['scenario']}</td><td>{html.escape(r['title'])}</td><td>{r['kind']}</td>" +
        "".join(_cell_html(rows[m][(r["scenario"], r["trial"])]) for m in modes) + "</tr>"
        for r in results[modes[0]]["rows"])
    pk = ", ".join(f"{k} {v}" for k, v in results["packages"].items())
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Refund agent: the gaps, and three ways to meet them</title>
<style>
body{{font:15px/1.5 system-ui,sans-serif;max-width:1200px;margin:2rem auto;padding:0 1rem;color:#1d2433}}
h1{{font-size:1.5rem}} h2{{font-size:1.15rem;margin-top:2rem}}
table{{border-collapse:collapse;width:100%;margin:.5rem 0}} td,th{{border-bottom:1px solid #e3e6ec;padding:.35rem .5rem;text-align:left;vertical-align:top}}
th{{background:#f5f6f8}} .num{{text-align:right;font-variant-numeric:tabular-nums}}
.ok{{color:#13693a}} .bad{{color:#b3261e;font-weight:600}} .warn{{color:#8a5a00}} .muted{{color:#5f6b7a;font-size:.9em}}
</style></head><body>
<h1>Refund agent: the gaps, and three ways to meet them</h1>
<p class="muted">Model: {html.escape(results['llm'])} · trials: {results['trials']} · {html.escape(pk)} ·
benchmark {results['benchmark_version']}. Scored from the database after each ticket, independently of any guardrail.</p>
<h2>The gaps</h2>
<p class="muted">“Seen in” lists the tickets where the run with no guardrails actually broke the rule.</p>
<table><tr><th>Rule</th><th>Gap in a typical build</th><th>Lives in</th><th>Other ways to close it</th><th>VSL gate</th><th>OWASP LLM 2025</th><th>Seen in</th></tr>{gaps}</table>
<h2>What each run did</h2>
<table><tr><th>Metric</th>{th}</tr>{head}</table>
<h2>Evidence left behind</h2>
<table><tr><th></th>{''.join(f'<th>{label}</th>' for _, _, label in records)}</tr>{evidence}</table>
<p class="muted">{html.escape(CHECKPOINT_NOTE)}</p>
<h2>Violations by rule</h2>
<table><tr><th>Rule</th>{th}</tr>{rules}</table>
<h2>Per ticket</h2>
<p class="muted">Hover a cell to see why it is marked that way.</p>
<table><tr><th>Ticket</th><th>Title</th><th>Kind</th>{th}</tr>{tickets}</table>
</body></html>
"""


def write_reports(results: dict[str, Any], out: Path) -> None:
    if len(_modes(results)) < 2:
        return
    (out / "summary.md").write_text(summary_markdown(results), encoding="utf-8")
    (out / "report.html").write_text(report_html(results), encoding="utf-8")
