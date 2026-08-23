"""Orchestrates the invoice intake pipeline: extract -> verify -> register/flag.

For every file in invoices/:
  1. Render to image(s) and read with the vision LLM (cached — see extract.py).
  2. Deterministically verify what came back (see verify.py).
  3. If verification passes, register with the accounting API.
     If it doesn't, write review/<file>.json and move on — nothing gets
     registered on a guess.

Runs sequentially and fails soft per-invoice: one bad extraction or one
network error does not stop the rest of the batch, except UNAUTHORIZED,
which means every subsequent call will fail identically and stops the run.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from . import extract, verify
from .api_client import AccountingApiClient, ApiError

INVOICE_DIR = Path("invoices")
CACHE_DIR = Path("extracted")
REVIEW_DIR = Path("review")
SUPPORTED_SUFFIXES = {".pdf", ".jpg", ".jpeg"}


def run_pipeline(force: bool = False, dry_run: bool = False) -> dict:
    client = AccountingApiClient()
    if not client.health():
        raise SystemExit(
            "Accounting API is not reachable at http://localhost:8080 — "
            "start it first (see README.md)."
        )
    partners = client.get_partners()

    REVIEW_DIR.mkdir(exist_ok=True)
    files = sorted(
        p for p in INVOICE_DIR.iterdir() if p.suffix.lower() in SUPPORTED_SUFFIXES
    )

    results = []
    total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    for path in files:
        t0 = time.monotonic()
        row = {"file": path.name}
        try:
            extracted, usage = extract.extract_invoice(path, CACHE_DIR, force=force)
            for k in total_usage:
                total_usage[k] += usage.get(k, 0)
        except Exception as exc:
            row.update(outcome="extraction_failed", detail=str(exc))
            results.append(row)
            _write_review(path, {"error": f"extraction failed: {exc}"})
            continue

        payload, verification, issues = verify.build_invoice_payload(extracted, partners)
        row["elapsed_s"] = round(time.monotonic() - t0, 2)

        if issues:
            row.update(outcome="needs_review", detail="; ".join(issues))
            results.append(row)
            _write_review(path, {"extracted": extracted, "verification": verification, "issues": issues})
            continue

        if dry_run:
            row.update(outcome="verified_dry_run", detail=f"would register {payload['invoice_number']}")
            results.append(row)
            continue

        try:
            outcome = client.register_invoice(payload)
        except ApiError as exc:
            # UNAUTHORIZED or similar — nothing downstream will succeed either.
            row.update(outcome="fatal", detail=str(exc))
            results.append(row)
            raise SystemExit(str(exc)) from exc

        if outcome["outcome"] == "registered":
            row.update(
                outcome="registered",
                detail=f"accounting_id={outcome['data']['accounting_id']}",
            )
        elif outcome["outcome"] == "duplicate":
            row.update(outcome="already_registered", detail="idempotent no-op")
        else:
            row.update(outcome="rejected_by_api", detail=json.dumps(outcome["error"], ensure_ascii=False))
            _write_review(
                path,
                {"extracted": extracted, "verification": verification, "api_error": outcome["error"]},
            )
        results.append(row)

    return {"results": results, "usage": total_usage}


def _write_review(path: Path, content: dict) -> None:
    out = REVIEW_DIR / f"{path.stem}.json"
    out.write_text(json.dumps(content, ensure_ascii=False, indent=2), encoding="utf-8")


def print_report(run: dict) -> None:
    results = run["results"]
    print(f"\n{'file':<20} {'outcome':<20} {'s':<6} detail")
    print("-" * 90)
    for row in results:
        elapsed = row.get("elapsed_s", "")
        print(f"{row['file']:<20} {row['outcome']:<20} {elapsed!s:<6} {row.get('detail', '')}")

    counts: dict = {}
    for row in results:
        counts[row["outcome"]] = counts.get(row["outcome"], 0) + 1
    print("\nSummary:", ", ".join(f"{k}={v}" for k, v in counts.items()))

    usage = run["usage"]
    if usage["total_tokens"]:
        print(
            f"LLM usage this run: {usage['prompt_tokens']} prompt + "
            f"{usage['completion_tokens']} completion = {usage['total_tokens']} tokens"
        )