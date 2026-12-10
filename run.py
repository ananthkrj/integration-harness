#!/usr/bin/env python3
"""FDE Integration Harness CLI.

    python run.py --adapter commure            # full pipeline against the mock platform
    python run.py --adapter commure            # run again: idempotency skips everything
    python run.py --adapter commure --reset    # wipe ledger/outbox and start fresh
    python run.py --adapter commure --live     # deliver downstream for real ($SLACK_WEBHOOK_URL)
    python run.py --list
"""

from __future__ import annotations

import argparse
import sys

from core.adapter import list_adapters, load_adapter
from core.pipeline import run


def main() -> int:
    p = argparse.ArgumentParser(description="FDE integration harness")
    p.add_argument("--adapter", help="adapter name under adapters/")
    p.add_argument("--reset", action="store_true", help="clear idempotency ledger + outbox first")
    p.add_argument("--live", action="store_true", help="deliver downstream messages for real")
    p.add_argument("--seed", type=int, default=7, help="fault-injection seed for the mock platform")
    p.add_argument("--verbose", "-v", action="store_true", help="show every normalization fix")
    p.add_argument("--list", action="store_true", help="list available adapters")
    args = p.parse_args()

    if args.list or not args.adapter:
        print("adapters:", ", ".join(list_adapters()) or "none")
        return 0 if args.list else 2
    return run(load_adapter(args.adapter), live=args.live, reset=args.reset, seed=args.seed, verbose=args.verbose)


if __name__ == "__main__":
    sys.exit(main())
