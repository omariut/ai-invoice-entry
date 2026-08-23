"""Orchestrates the invoice intake pipeline: extract -> verify -> (human registers).

For every file in invoices/:
  1. Render to image(s) and read with the vision LLM (cached — see extract.py).
  2. Deterministically verify what came back (see verify.py).
  3. Write a status record: "ready" if it passed every check, "needs_review"
     if it didn't, "extraction_failed" if the LLM call itself failed.

Nothing is registered with the accounting API from this module's batch path.
Registration is a separate, explicit step a human takes from the web review
UI (web/app.py) — one invoice at a time or several at once — after looking at
what the AI read. `register_stem`/`register_many` below are what that click
calls; they always re-verify from the cached extraction against the current
partner list first, so a registration can never disagree with what verify.py
would say right now.

Status is one JSON file per invoice under status/, keyed by filename stem —
not a database. At this project's real scale (single admin, hundreds to a
few thousand invoices) reading every file to list them is fast enough that a
database buys nothing but a schema to maintain.
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from . import extract, verify
from .api_client import AccountingApiClient, ApiError

INVOICE_DIR = Path("invoices")
CACHE_DIR = Path("extracted")
STATUS_DIR = Path("status")
SUPPORTED_SUFFIXES = {".pdf", ".jpg", ".jpeg"}


def _log(message: str) -> None:
    print(message, flush=True)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Status store — plain JSON files, one per invoice.
# ---------------------------------------------------------------------------

def _status_row(
    stem: str,
    file_name: str,
    *,
    outcome: str,
    detail: str,
    issues: list[str] | None = None,
    content_hash: str | None = None,
    extracted: dict | None = None,
    usage: dict | None = None,
    elapsed_s: float | None = None,
    accounting_id: str | None = None,
) -> dict:
    extracted = extracted or {}
    usage = usage or {}
    return {
        "stem": stem,
        "file": file_name,
        "outcome": outcome,
        "detail": detail,
        "accounting_id": accounting_id,
        "issues": issues or [],
        "content_hash": content_hash,
        "invoice_number": extracted.get("invoice_number"),
        "supplier_name": extracted.get("supplier_name_as_printed"),
        "issue_date": extracted.get("issue_date"),
        "total_amount": extracted.get("printed_total_amount"),
        "elapsed_s": elapsed_s,
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "cost_usd": usage.get("cost_usd"),
        "updated_at": _now(),
    }


def _write_status(stem: str, row: dict) -> None:
    STATUS_DIR.mkdir(exist_ok=True)
    (STATUS_DIR / f"{stem}.json").write_text(
        json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def get_status(stem: str) -> dict | None:
    path = STATUS_DIR / f"{stem}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def list_status() -> list[dict]:
    """Every invoice's latest status, newest first."""
    if not STATUS_DIR.exists():
        return []
    rows = [json.loads(p.read_text(encoding="utf-8")) for p in STATUS_DIR.glob("*.json")]
    rows.sort(key=lambda r: r.get("updated_at", ""), reverse=True)
    return rows


def find_by_content_hash(content_hash: str) -> dict | None:
    """Reject/redirect a duplicate upload — same file bytes submitted twice
    should never trigger a second LLM call."""
    for row in list_status():
        if row.get("content_hash") == content_hash:
            return row
    return None


# ---------------------------------------------------------------------------
# Extract + verify (no registration)
# ---------------------------------------------------------------------------

def verify_only(extracted: dict, partners: list[dict]) -> dict:
    """Run verify.py's checks and translate the result into an outcome, with
    no side effect on the accounting API either way."""
    payload, verification, issues = verify.build_invoice_payload(extracted, partners)
    if issues:
        return {
            "outcome": "needs_review",
            "detail": "; ".join(issues),
            "issues": issues,
            "verification": verification,
        }
    return {
        "outcome": "ready",
        "detail": f"ready to register as {payload['invoice_number']} (¥{payload['total_amount']:,})",
        "issues": [],
        "verification": verification,
    }


def process_invoice(path: Path, partners: list[dict], *, force: bool = False, cache_dir: Path = CACHE_DIR) -> dict:
    """Extract (cached) + verify one invoice file already sitting in invoices/."""
    t0 = time.monotonic()
    stem = path.stem
    content_hash = hashlib.sha256(path.read_bytes()).hexdigest()

    cache_hit = (cache_dir / f"{stem}.raw.json").exists() and not force
    _log(f"[{path.name}] " + ("extraction cached — skipping the LLM call" if cache_hit else "rendering to image(s) and calling the vision LLM ..."))

    try:
        extracted, usage = extract.extract_invoice(path, cache_dir, force=force)
    except Exception as exc:
        _log(f"[{path.name}] extraction failed: {exc}")
        row = _status_row(stem, path.name, outcome="extraction_failed", detail=str(exc), content_hash=content_hash, elapsed_s=round(time.monotonic() - t0, 2))
        _write_status(stem, row)
        return row

    if usage.get("total_tokens"):
        _log(f"[{path.name}] extracted — {usage['total_tokens']} tokens ({usage['prompt_tokens']} prompt + {usage['completion_tokens']} completion)")

    verify_row = verify_only(extracted, partners)
    _log(f"[{path.name}] {verify_row['outcome']}: {verify_row['detail']}")
    row = _status_row(
        stem, path.name,
        outcome=verify_row["outcome"], detail=verify_row["detail"], issues=verify_row["issues"],
        content_hash=content_hash, extracted=extracted, usage=usage,
        elapsed_s=round(time.monotonic() - t0, 2),
    )
    _write_status(stem, row)
    return row


def process_uploaded_file(path: Path, partners: list[dict]) -> dict:
    """Extract + verify a file already saved under uploads/ (web upload path).

    Deletes the file if extraction fails — a failed upload shouldn't leave an
    orphaned file with no usable status.
    """
    stem = path.stem
    t0 = time.monotonic()
    content_hash = hashlib.sha256(path.read_bytes()).hexdigest()

    try:
        extracted, usage = extract.extract_invoice(path, CACHE_DIR, force=True)
    except Exception as exc:
        path.unlink(missing_ok=True)
        row = _status_row(stem, path.name, outcome="extraction_failed", detail=str(exc), content_hash=content_hash, elapsed_s=round(time.monotonic() - t0, 2))
        _write_status(stem, row)
        return row

    verify_row = verify_only(extracted, partners)
    row = _status_row(
        stem, path.name,
        outcome=verify_row["outcome"], detail=verify_row["detail"], issues=verify_row["issues"],
        content_hash=content_hash, extracted=extracted, usage=usage,
        elapsed_s=round(time.monotonic() - t0, 2),
    )
    _write_status(stem, row)
    return row


def apply_correction(stem: str, corrected: dict, partners: list[dict]) -> dict:
    """Human-edited fields from the web review form, replacing the cached
    extraction for this invoice and re-verifying — the same rules the AI's
    own output goes through, so a human isn't trusted blindly either.

    Does not register. The result is either "ready" (show a Register button)
    or "needs_review" (still needs another look).
    """
    CACHE_DIR.mkdir(exist_ok=True)
    (CACHE_DIR / f"{stem}.raw.json").write_text(
        json.dumps(corrected, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    verify_row = verify_only(corrected, partners)
    existing = get_status(stem) or {}
    row = dict(existing)
    row.update(
        outcome=verify_row["outcome"],
        detail=verify_row["detail"],
        issues=verify_row["issues"],
        invoice_number=corrected.get("invoice_number"),
        supplier_name=corrected.get("supplier_name_as_printed"),
        issue_date=corrected.get("issue_date"),
        total_amount=corrected.get("printed_total_amount"),
        updated_at=_now(),
    )
    _write_status(stem, row)
    return row


# ---------------------------------------------------------------------------
# Registration — the human-triggered step, single or bulk.
# ---------------------------------------------------------------------------

def register_stem(stem: str, client: AccountingApiClient, partners: list[dict]) -> dict:
    """Register one invoice. Re-verifies from the cached extraction against
    the current partner list first — if anything about the world changed
    since this was marked "ready" (e.g. the partner master), it gets
    re-flagged instead of registered on stale trust.
    """
    existing = get_status(stem)
    if existing is None:
        raise ValueError(f"no status found for {stem!r}")

    cache_path = CACHE_DIR / f"{stem}.raw.json"
    extracted = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    payload, verification, issues = verify.build_invoice_payload(extracted, partners)

    row = dict(existing)
    row["updated_at"] = _now()

    # Preserve core fields if missing from existing status record
    if payload:
        row["invoice_number"] = row.get("invoice_number") or payload.get("invoice_number")
        row["supplier_name"] = row.get("supplier_name") or extracted.get("supplier_name_as_printed")
        row["issue_date"] = row.get("issue_date") or payload.get("issue_date")
        if row.get("total_amount") is None:
            row["total_amount"] = payload.get("total_amount")

    if issues:
        row.update(outcome="needs_review", detail="; ".join(issues), issues=issues)
        _write_status(stem, row)
        return row

    try:
        result = client.register_invoice(payload)
    except ApiError:
        row.update(outcome="fatal", detail="accounting API rejected the request — check credentials")
        _write_status(stem, row)
        raise

    if result["outcome"] == "registered":
        accounting_id = result["data"]["accounting_id"]
        row.update(outcome="registered", accounting_id=accounting_id, detail=f"accounting_id={accounting_id}", issues=[])
    elif result["outcome"] == "duplicate":
        accounting_id = existing.get("accounting_id")
        if not accounting_id:
            try:
                registered_list = client.get_invoices()
                for rec in registered_list:
                    if rec.get("partner_code") == payload.get("partner_code") and rec.get("invoice_number") == payload.get("invoice_number"):
                        accounting_id = rec.get("accounting_id")
                        break
            except Exception:
                pass
        row.update(
            outcome="already_registered",
            accounting_id=accounting_id,
            detail=f"accounting_id={accounting_id}" if accounting_id else "already registered in accounting system",
            issues=[]
        )
    else:
        error = result["error"]
        row.update(outcome="rejected_by_api", detail=json.dumps(error, ensure_ascii=False), issues=[error.get("message", "rejected by the accounting API")])

    _write_status(stem, row)
    return row


def register_many(stems: list[str], client: AccountingApiClient, partners: list[dict]) -> list[dict]:
    return [register_stem(stem, client, partners) for stem in stems]


# ---------------------------------------------------------------------------
# CLI batch entrypoint
# ---------------------------------------------------------------------------

def run_pipeline(force: bool = False) -> dict:
    client = AccountingApiClient()
    if not client.health():
        raise SystemExit(
            "Accounting API is not reachable at http://localhost:8080 — "
            "start it first (see README.md)."
        )
    partners = client.get_partners()

    files = sorted(p for p in INVOICE_DIR.iterdir() if p.suffix.lower() in SUPPORTED_SUFFIXES)

    results = []
    total_usage = {"prompt_tokens": 0, "completion_tokens": 0}
    for path in files:
        row = process_invoice(path, partners, force=force)
        total_usage["prompt_tokens"] += row.get("prompt_tokens") or 0
        total_usage["completion_tokens"] += row.get("completion_tokens") or 0
        results.append(row)
    total_usage["total_tokens"] = total_usage["prompt_tokens"] + total_usage["completion_tokens"]

    return {"results": results, "usage": total_usage}


def print_report(run: dict) -> None:
    results = run["results"]
    print(f"\n{'file':<20} {'outcome':<16} {'s':<6} detail")
    print("-" * 90)
    for row in results:
        elapsed = row.get("elapsed_s", "")
        print(f"{row['file']:<20} {row['outcome']:<16} {elapsed!s:<6} {row.get('detail', '')}")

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
    print(
        "\nNothing was registered automatically. Run `python3 web/app.py` and open "
        "http://localhost:5001 to review and register (single or bulk)."
    )
