"""Open the dashboard: results, every ticket in all three runs, and a playground.

    python dashboard.py                 # http://127.0.0.1:8765, scripted model, no key
    python dashboard.py --allow-live    # also offer Claude for single tickets (costs money)
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))

from refund_bench.dashboard import main  # noqa: E402

if __name__ == "__main__":
    main()
