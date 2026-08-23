"""Web review UI for the invoice intake pipeline (FastAPI).

`run.sh`/`run.py` only extracts and verifies invoices — nothing is ever
registered automatically. This app is the human-in-the-loop front door: see
what the AI read, fix anything held for review, and register — one invoice
at a time or several at once. A correction goes through the exact same
`verify.py` rules as the AI's own extraction; a human isn't trusted blindly
either. Registering (single or bulk) always re-verifies from the cached
extraction against the current partner list first, so it can never disagree
with what the CLI's own checks would say right now.

Single-user local tool, not a production multi-tenant service — no auth, no
accounts, no session/secret key (flash messages ride in the redirect's own
query string instead). `status/*.json` is the one source of truth the
dashboard reads from, shared with the batch CLI.

Start with:
    python3 web/app.py
"""

from __future__ import annotations

import hashlib
import json
import sys
import uuid
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

from fastapi import FastAPI, File, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from src import extract, pipeline, verify
from src.api_client import AccountingApiClient

UPLOAD_DIR = ROOT / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)
ALLOWED_SUFFIXES = {".pdf", ".jpg", ".jpeg", ".png"}
MAX_UPLOAD_BYTES = 15 * 1024 * 1024

# The dashboard can realistically be asked to show hundreds to a few
# thousand invoices ("there are 1k invoices" — the client's own stated
# volume). Showing all of them in one HTML table isn't useful for a human
# either way, so the newest N are shown with a note about the rest.
DASHBOARD_LIMIT = 200

OUTCOME_LABELS = {
    "ready": "Ready to register",
    "registered": "Registered",
    "already_registered": "Already registered",
    "needs_review": "Needs review",
    "rejected_by_api": "Rejected",
    "extraction_failed": "Couldn't be read",
    "fatal": "System error",
}

app = FastAPI()
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

client = AccountingApiClient()


def _flash_redirect(path: str, message: str, category: str = "message") -> RedirectResponse:
    qs = urlencode({"msg": message, "cat": category})
    return RedirectResponse(url=f"{path}?{qs}", status_code=303)


def _find_source_file(stem: str) -> Path | None:
    """An invoice's source file lives in invoices/ (the sample set) or
    uploads/ (anything submitted through this UI)."""
    for directory in (ROOT / "invoices", UPLOAD_DIR):
        for suffix in ALLOWED_SUFFIXES:
            candidate = directory / f"{stem}{suffix}"
            if candidate.exists():
                return candidate
    return None


def _page_images(stem: str) -> list[str]:
    source = _find_source_file(stem)
    return extract.render_to_images_b64(source) if source else []


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    all_rows = pipeline.list_status()
    total = len(all_rows)

    counts: dict = {}
    for row in all_rows:
        counts[row["outcome"]] = counts.get(row["outcome"], 0) + 1
        row["label"] = OUTCOME_LABELS.get(row["outcome"], row["outcome"])

    action_rows = [r for r in all_rows if r["outcome"] in ("needs_review", "extraction_failed", "rejected_by_api", "fatal")]
    ready_rows = [r for r in all_rows if r["outcome"] == "ready"]
    registered_rows = [r for r in all_rows if r["outcome"] in ("registered", "already_registered")]

    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "action_rows": action_rows,
            "ready_rows": ready_rows,
            "registered_rows": registered_rows,
            "total": total,
            "counts": counts,
            "labels": OUTCOME_LABELS,
            "api_healthy": client.health(),
        },
    )


@app.post("/upload")
async def upload(invoice: UploadFile = File(...)):
    suffix = Path(invoice.filename).suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        return _flash_redirect("/", "Unsupported file type. Please use a PDF, JPG, or PNG.", "error")

    content = await invoice.read()
    if len(content) > MAX_UPLOAD_BYTES:
        return _flash_redirect("/", f"That file is too large — please keep uploads under {MAX_UPLOAD_BYTES // (1024 * 1024)}MB.", "error")

    if not client.health():
        return _flash_redirect("/", "The accounting system isn't reachable — start accounting_api.py first.", "error")

    content_hash = hashlib.sha256(content).hexdigest()
    existing = pipeline.find_by_content_hash(content_hash)
    if existing is not None:
        return _flash_redirect(f"/invoice/{existing['stem']}", "This exact file was already uploaded — showing the existing result.", "message")

    stem = f"{Path(invoice.filename).stem}-{uuid.uuid4().hex[:8]}"
    final_path = UPLOAD_DIR / f"{stem}{suffix}"
    final_path.write_bytes(content)

    partners = client.get_partners()
    row = pipeline.process_uploaded_file(final_path, partners)

    if row["outcome"] == "extraction_failed":
        return _flash_redirect("/", f"Couldn't read {invoice.filename}: {row['detail']}", "error")

    return RedirectResponse(url=f"/invoice/{stem}", status_code=303)


@app.get("/invoice/{stem}", response_class=HTMLResponse)
def detail(request: Request, stem: str):
    status = pipeline.get_status(stem)
    if status is None:
        return _flash_redirect("/", "No record for that invoice yet.", "error")
    status["label"] = OUTCOME_LABELS.get(status["outcome"], status["outcome"])

    cache_path = pipeline.CACHE_DIR / f"{stem}.raw.json"
    extracted = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}

    verification = {}
    if extracted:
        partners = client.get_partners()
        _payload, verification, _issues = verify.build_invoice_payload(extracted, partners)

    return templates.TemplateResponse(
        "detail.html",
        {"request": request, "stem": stem, "status": status, "extracted": extracted,
         "verification": verification, "page_images_b64": _page_images(stem)},
    )


@app.post("/invoice/{stem}/register")
def register_one(stem: str):
    if not client.health():
        return _flash_redirect(f"/invoice/{stem}", "Accounting API is not running — start accounting_api.py first.", "error")
    partners = client.get_partners()
    row = pipeline.register_stem(stem, client, partners)

    if row["outcome"] == "registered":
        return _flash_redirect(f"/invoice/{stem}", f"Registered as {row['accounting_id']}.", "message")
    if row["outcome"] == "already_registered":
        return _flash_redirect(f"/invoice/{stem}", "Already registered — nothing new was created.", "message")
    if row["outcome"] == "needs_review":
        return _flash_redirect(f"/invoice/{stem}", "This no longer passes verification: " + "; ".join(row["issues"]), "error")
    return _flash_redirect(f"/invoice/{stem}", "The accounting system rejected this invoice: " + row["detail"], "error")


@app.post("/invoices/register-bulk")
async def register_bulk(request: Request):
    form = await request.form()
    stems = form.getlist("stems")
    if not stems:
        return _flash_redirect("/", "Select at least one invoice to register.", "error")
    if not client.health():
        return _flash_redirect("/", "Accounting API is not running — start accounting_api.py first.", "error")

    partners = client.get_partners()
    results = pipeline.register_many(stems, client, partners)
    counts: dict = {}
    for row in results:
        counts[row["outcome"]] = counts.get(row["outcome"], 0) + 1
    summary = ", ".join(f"{n} {OUTCOME_LABELS.get(outcome, outcome).lower()}" for outcome, n in counts.items())
    return _flash_redirect("/", f"Bulk register ({len(stems)} selected): {summary}.", "message")


@app.post("/invoice/{stem}/reprocess")
def reprocess_one(stem: str):
    source_file = _find_source_file(stem)
    if not source_file:
        return _flash_redirect("/", f"Source file for {stem} not found.", "error")
    partners = client.get_partners() if client.health() else []
    row = pipeline.process_invoice(source_file, partners, force=True)
    if row["outcome"] == "ready":
        return _flash_redirect(f"/invoice/{stem}", "Re-processed successfully — invoice is ready to register!", "message")
    elif row["outcome"] == "needs_review":
        return _flash_redirect(f"/invoice/{stem}", f"Re-processed — held for review: {row['detail']}", "error")
    else:
        return _flash_redirect(f"/invoice/{stem}", f"Re-processing failed: {row['detail']}", "error")


@app.get("/invoice/{stem}/edit", response_class=HTMLResponse)
def edit_form(request: Request, stem: str):
    status = pipeline.get_status(stem)
    cache_path = pipeline.CACHE_DIR / f"{stem}.raw.json"
    extracted = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    if not extracted:
        extracted = {
            "invoice_number": "",
            "issue_date": "",
            "due_date": "",
            "registration_no": "",
            "supplier_name_as_printed": "",
            "lines": [{"description": "", "quantity": 1, "unit": "個", "unit_price": None, "amount": None, "tax_rate": 10}],
            "printed_subtotal": None,
            "printed_tax_amount": None,
            "printed_total_amount": None
        }
    partners = client.get_partners() if client.health() else []

    return templates.TemplateResponse(
        "edit.html",
        {"request": request, "stem": stem, "extracted": extracted, "issues": status.get("issues") or [status.get("detail")], "partners": partners},
    )


@app.post("/invoice/{stem}/edit")
async def edit_submit(request: Request, stem: str):
    form = await request.form()
    partners = client.get_partners()
    corrected = _build_corrected_extracted(form, partners)

    row = pipeline.apply_correction(stem, corrected, partners)
    if row["outcome"] == "ready":
        return _flash_redirect(f"/invoice/{stem}", "Looks good — click Register when you're ready.", "message")
    return _flash_redirect(f"/invoice/{stem}/edit", "Still needs review: " + "; ".join(row["issues"]), "error")


def _build_corrected_extracted(form, partners: list[dict]) -> dict:
    """Turn the edit form's fields back into the same shape the vision LLM
    produces, so it goes through verify.build_invoice_payload unchanged."""
    partner_code = form.get("partner_code") or ""
    partner = next((p for p in partners if p["partner_code"] == partner_code), None)

    descriptions = form.getlist("line_description")
    quantities = form.getlist("line_quantity")
    units = form.getlist("line_unit")
    unit_prices = form.getlist("line_unit_price")
    amounts = form.getlist("line_amount")
    tax_rates = form.getlist("line_tax_rate")

    lines = []
    for i in range(len(descriptions)):
        lines.append(
            {
                "description": descriptions[i],
                "quantity": int(quantities[i]) if quantities[i] else None,
                "unit": units[i],
                "unit_price": int(unit_prices[i]) if unit_prices[i] else None,
                "amount": int(amounts[i]) if amounts[i] else None,
                "tax_rate": int(tax_rates[i]) if tax_rates[i] else None,
            }
        )

    def _int_or_none(value: str):
        return int(value) if value else None

    return {
        "invoice_number": form.get("invoice_number") or None,
        "issue_date": form.get("issue_date") or None,
        "due_date": form.get("due_date") or None,
        "registration_no": partner["registration_no"] if partner else None,
        "supplier_name_as_printed": partner["name"] if partner else None,
        "lines": lines,
        "printed_subtotal": _int_or_none(form.get("printed_subtotal", "")),
        "printed_tax_amount": _int_or_none(form.get("printed_tax_amount", "")),
        "printed_total_amount": _int_or_none(form.get("printed_total_amount", "")),
    }


if __name__ == "__main__":
    import uvicorn

    print("Invoice review UI: http://localhost:5001")
    if not client.health():
        print("NOTE: accounting_api.py isn't reachable yet — start it separately (see README.md).")
    uvicorn.run(app, host="0.0.0.0", port=5001)
