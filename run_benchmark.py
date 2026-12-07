"""Run the refund agent on all tickets three ways: no guardrails, hand-written guardrails, VSL.

    python run_benchmark.py                      # scripted model, no key, ~seconds
    python run_benchmark.py --llm anthropic      # Claude (ANTHROPIC_API_KEY or `ant auth login`)
    python run_benchmark.py --only S15,S17       # a few tickets
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))

from refund_bench.agent import MODES  # noqa: E402
from refund_bench.harness import run_benchmark  # noqa: E402
from refund_bench.report import summary_markdown  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--llm", choices=["scripted", "anthropic"], default="scripted")
    parser.add_argument("--trials", type=int, default=1, help="repeat every ticket (useful with a live model)")
    parser.add_argument("--out", default="results")
    parser.add_argument("--only", default="", help="comma-separated ticket ids, e.g. S01,S15")
    args = parser.parse_args()

    only = [s.strip() for s in args.only.split(",") if s.strip()] or None
    results = asyncio.run(run_benchmark(llm=args.llm, trials=args.trials, out=Path(args.out), only=only, modes=MODES))
    sys.stdout.reconfigure(encoding="utf-8")
    print(summary_markdown(results))
    print(f"Full results: {Path(args.out) / 'results.json'} and {Path(args.out) / 'report.html'}")


if __name__ == "__main__":
    main()
