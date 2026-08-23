#!/usr/bin/env python3
"""CLI entrypoint for the invoice intake pipeline: extract -> verify only.

Nothing is registered with the accounting API from here. Run this, then open
the web review UI (`python3 web/app.py`) to look at what was read and
register — one invoice at a time or several at once.

Usage:
    python3 run.py                 # extract (cached) -> verify
    python3 run.py --force         # bypass the extraction cache, re-call the LLM
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")  # must run before src.extract is imported — it reads VISION_MODEL at import time

from src.pipeline import print_report, run_pipeline


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="bypass the extraction cache")
    args = parser.parse_args()

    run = run_pipeline(force=args.force)
    print_report(run)


if __name__ == "__main__":
    main()
