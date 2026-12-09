"""Check that a fresh run reproduces the published results.

    python scripts/check_results.py <published results.json> <fresh results.json>

Everything is compared except what is expected to differ between machines
and releases: timings, the benchmark version, and the installed package
versions. Exits 1 and lists the differences if anything else changed.
"""
from __future__ import annotations

import json
import sys
from typing import Any

# Wall-clock measurements: they vary from machine to machine and run to run.
TIMING_KEYS = {"seconds", "seconds_mean", "check_ms_mean", "check_ms_p95",
               "check_ms_mean_excluding_record", "record_share"}
# Describe the environment, not the outcome.
TOP_LEVEL_SKIP = {"benchmark_version", "packages"}


def strip(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: strip(v) for k, v in value.items() if k not in TIMING_KEYS}
    if isinstance(value, list):
        return [strip(v) for v in value]
    return value


def diff(a: Any, b: Any, path: str, out: list[str]) -> None:
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b)):
            if key not in a or key not in b:
                out.append(f"{path}.{key}: only in {'fresh' if key in b else 'published'}")
            else:
                diff(a[key], b[key], f"{path}.{key}", out)
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (x, y) in enumerate(zip(a, b)):
            diff(x, y, f"{path}[{i}]", out)
    elif a != b:
        out.append(f"{path}: published {json.dumps(a)[:120]} / fresh {json.dumps(b)[:120]}")


def main(published_path: str, fresh_path: str) -> int:
    # utf-8-sig also reads files saved with a byte-order mark (PowerShell redirection adds one).
    with open(published_path, encoding="utf-8-sig") as f:
        published = json.load(f)
    with open(fresh_path, encoding="utf-8-sig") as f:
        fresh = json.load(f)
    for key in TOP_LEVEL_SKIP:
        published.pop(key, None)
        fresh.pop(key, None)
    differences: list[str] = []
    diff(strip(published), strip(fresh), "results", differences)
    if differences:
        print(f"{len(differences)} difference(s) from the published results:")
        for line in differences[:50]:
            print("  " + line)
        return 1
    print("Fresh run matches the published results (timings and versions aside).")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1], sys.argv[2]))
