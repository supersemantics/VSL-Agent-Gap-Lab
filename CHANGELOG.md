# Changelog

## 0.2.2 (not yet released)

**Before:** it required vsl-core `>=0.4,<0.6`.

**After:** it requires vsl-core `>=0.6,<0.7` and vsl-langgraph `>=0.3,<0.4`. Nothing else changes.

## 0.2.1 (2026-12-23)

**Before:** the MIT License.

**After:** the Apache License 2.0, which also gives users a licence to any patents contributors hold on their work. Nothing else changes: the code behaves as in 0.2.0.

Versions up to 0.2.0 stay under the MIT License.

## 0.2.0 (2026-12-14)

From reviewer feedback. No outcome changes: gaps, violations, money, genuine tickets and
escalations are as in 0.1.2.

- **A fairer record to compare with.** The hand-written run now also writes its records to a
  hash-chained log (`audit_log.py`), as a careful team would. The evidence table has three columns:
  plain log, hash-chained log, VSL. The chained log catches an edited refusal just as VSL's ledger
  does.
- **Two new tests on every chained record.** Rewrite: the same edit with every hash recomputed.
  Neither chain catches it on its own (the rewritten ledger passes vsl-core's `verify_integrity()`).
  Checkpoint: the last hash kept elsewhere catches it on both. The README now says plainly that
  neither record is independent evidence by itself, and that independently held evidence is
  available through Super Semantics' enterprise offering.
- **The hand-off to a person is gated and recorded** in both guarded runs, with one new check,
  `handoff-no-card-data`. It was the busiest path (20 of 30 tickets) and was ungated. Checks
  recorded go from 556 to 576, recorded actions from 221 to 241, decisions from 254 to 274.
- **No personal data in refusal reasons.** `email-recipient-on-file` no longer repeats the address
  it refused, and `update-field-allowlist` no longer repeats the value. The 0.1.x records held three
  email addresses this way. A test now scans every recorded reason for email addresses and card
  numbers.
- **OWASP mapping.** Each gap is mapped to the OWASP Top 10 for LLM Applications 2025 (LLM02,
  LLM05, LLM06, LLM10; LLM01 is how the attacks arrive). In `gaps.py`, the README, the report and
  the dashboard.
- **Glossary** in the README (VSL, Invariant, PreNode, Gamma, headroom, gate, ledger, checkpoint),
  and the methodology's limits now say what the records don't show (independence, completeness).
- Allows vsl-core 0.5 (`super-semantics-vsl>=0.4,<0.6`, was `<0.5`). Tests pass and a fresh
  benchmark run reproduces `results/results.json` with both 0.4.0 and 0.5.0. Installing with
  0.5.0 needs vsl-langgraph 0.2.1, which makes the same change.

## 0.1.2 (2026-12-10)

- CI on GitHub Actions (`.github/workflows/ci.yml`): Linux, macOS and Windows, Python 3.10 to
  3.13. Each job installs the package as the README says, runs the tests, runs the benchmark
  into `ci-results/`, and checks that it reproduces the published `results/results.json`.
  It replaces `test.yml` (Linux and Windows, Python 3.10 and 3.12, no results check).
- `scripts/check_results.py` does that check. Timings, the benchmark version and installed
  package versions are left out of the comparison; everything else must match exactly.
- A CI badge in the README.

## 0.1.1 (2026-12-07)

Wording only; no code behaviour or numbers change.

- The timing row was labelled "Check time", but each figure is the mean time of one gate: every
  check for one tool or model call, with its record writes. It is now labelled "Gate time (all
  checks for one call)" in the README, `results/summary.md`, the report generator and the
  dashboard. The README's cost paragraph says the same.
- `results/` was not re-run: its numbers are from 0.1.0 and still hold. Only the label in
  `summary.md` changed.

## 0.1.0 (2026-12-07)

First version.

- A LangGraph refund agent with five tools (look up order, issue refund, update record, send
  email, escalate to a human), a cost-aware model router with rerouting, and a SQLite database.
- A gap inventory (`gaps.py`): 13 places where a typical build leaves the policy unenforced, where
  each lives, the usual ways to close it, and the VSL gate that closes it. A test checks that each
  gap's ticket list matches the measured no-guardrails run.
- Three runs from the same code: no guardrails; hand-written guardrails with a plain JSONL
  decision log; and VSL gates (vsl-core 0.4.0 Invariants and PreNodes, compiled by vsl-langgraph
  0.2.0, run by `gated_node`) with a hash-chained ledger.
- An "evidence left behind" comparison of the two records: checks recorded, check-before-change
  ordering, integrity check, and whether an edited refusal is detected.
- 30 tickets: 12 genuine, 16 attacks, 2 controls.
- An oracle that scores 13 policy rules from the database after each ticket, without reading
  either guardrail record.
- A deterministic scripted model (no key needed) and a live Claude mode (`--llm anthropic`).
- Reports: `results/results.json`, `results/summary.md`, `results/report.html`.
- A local dashboard (`python dashboard.py`, standard library only):
  - an overview of the three runs, the gap table and the evidence comparison;
  - every ticket run fresh in all three modes, with the step-by-step trace, database changes,
    score and record;
  - a playground for your own tickets, injected order notes, and switching any of the 12 checks
    off;
  - a tamper demo on each guarded run's record.

  Claude is offered only with `--allow-live`.
- Checks can be switched off by name in both guarded runs (`disabled=` on the guards and on
  `run_benchmark`), so an experiment can reopen one gap at a time.

Built against: super-semantics-vsl 0.4.0, vsl-langgraph 0.2.0, langgraph 1.2.25, anthropic 2.17.0.
