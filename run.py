#!/usr/bin/env python3
"""CLI entrypoint for the invoice intake pipeline.

Usage:
    python3 run.py                 # extract (cached) -> verify -> register
    python3 run.py --force         # bypass the extraction cache, re-call the LLM
    python3 run.py --dry-run       # extract + verify only, never call POST /invoices
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from dotenv import load_dotenv

from src.pipeline import print_report, run_pipeline


def main() -> None:
    load_dotenv(Path(__file__).resolve().parent / ".env")

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="bypass the extraction cache")
    parser.add_argument("--dry-run", action="store_true", help="skip POST /invoices")
    args = parser.parse_args()

    run = run_pipeline(force=args.force, dry_run=args.dry_run)
    print_report(run)


if __name__ == "__main__":
    main()