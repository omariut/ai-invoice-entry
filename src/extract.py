"""Render an invoice (PDF or JPG) to image(s) and read it with a vision LLM.

Every invoice — digital-text PDF, scanned-image PDF, or plain JPG scan — goes
through the same path: render to PNG page image(s), send to the vision LLM,
get back raw JSON. There is no separate text-parsing path, because supplier
layouts vary enough that a parser tuned to a few samples does not generalize
(the client's own words: "invoices come in all sorts of layouts depending on
the supplier").

The LLM's job stops at reading the pixels. It reports line items *and* the
totals printed on the invoice as two separate things, so verify.py can
recompute the totals from the lines and cross-check them against what the
model says it actually read — catching a misread digit without needing any
self-reported confidence score.
"""

from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path

import pdfplumber
from openai import OpenAI
from PIL import Image

VISION_MODEL = os.getenv("VISION_MODEL")
RENDER_RESOLUTION = 200  # dpi for rasterizing PDF pages

EXTRACTION_PROMPT = """You are reading a Japanese business invoice (image(s) below \
— possibly multiple pages of the same invoice). Extract the data and return ONLY a \
single JSON object (no markdown fences, no commentary) with exactly this shape:

{
  "invoice_number": string,
  "issue_date": "YYYY-MM-DD",
  "due_date": "YYYY-MM-DD",
  "registration_no": string,
  "supplier_name_as_printed": string,
  "lines": [
    {"description": string, "quantity": integer or null, "unit": string,
     "unit_price": integer or null, "amount": integer, "tax_rate": 10 or 8}
  ],
  "printed_subtotal": integer or null,
  "printed_tax_amount": integer or null,
  "printed_total_amount": integer or null
}

Rules:
- Convert Japanese-era dates (e.g. 令和6年1月7日) to ISO YYYY-MM-DD.
- "registration_no" is the 登録番号 (starts with T followed by 13 digits), not the
  invoice number.
- "amount" is required for every line. "quantity" and "unit_price" may be null if
  the invoice does not print them for that line (e.g. a lump-sum freight charge).
- "printed_*" fields are whatever the invoice prints as 小計/消費税/合計 or
  御請求金額 — report them as printed even if they look inconsistent with the
  line items. Do not compute them yourself; just read them. Use null if a
  field is not printed anywhere.
- If a page spans a multi-page line-item table, merge all pages into one
  "lines" array in reading order.
"""


def _client() -> OpenAI:
    return OpenAI(
        base_url="https://openrouter.ai/api/v1",
        api_key=os.environ["OPENROUTER_API_KEY"],
    )


def page_count(path: Path) -> int:
    """Number of pages this file would render to — checked before rendering
    so an oversized PDF can be rejected without paying for the render or the
    LLM call. A JPG/PNG is always exactly one page."""
    if path.suffix.lower() != ".pdf":
        return 1
    with pdfplumber.open(path) as pdf:
        return len(pdf.pages)


def render_to_images_b64(path: Path, resolution: int = RENDER_RESOLUTION) -> list[str]:
    """Render an invoice file to a list of base64-encoded PNGs, one per page."""
    if path.suffix.lower() == ".pdf":
        images = []
        with pdfplumber.open(path) as pdf:
            for page in pdf.pages:
                img = page.to_image(resolution=resolution).original
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                images.append(base64.b64encode(buf.getvalue()).decode())
        return images

    # JPG (or any other raster image): use as-is, no PDF rendering needed.
    img = Image.open(path).convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return [base64.b64encode(buf.getvalue()).decode()]


def call_vision_llm(images_b64: list[str]) -> tuple[dict, dict]:
    """Send page image(s) to the vision LLM and parse its JSON reply.

    Returns (extracted_dict, usage_dict) where usage_dict has prompt/completion
    token counts for cost accounting.
    """
    content = [{"type": "text", "text": EXTRACTION_PROMPT}]
    for b64 in images_b64:
        content.append(
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}
        )

    resp = _client().chat.completions.create(
        model=VISION_MODEL,
        messages=[{"role": "user", "content": content}],
        max_tokens=4000,
        timeout=90,  # give up rather than hang indefinitely on a stalled call
        # This model defaults to "max" reasoning effort, its priciest
        # setting. Measured A/B on invoice_02.pdf: "low" cut completion
        # tokens 2,511 -> 1,394 (total 13,046 -> 11,929, -9%) with identical
        # extraction (same 26 lines, same totals, same IDs) — a consistent,
        # repeatable cost reduction (confirmed again on a separate run
        # through this exact code path). Wall-clock time also dropped in
        # that A/B (93.6s -> 48.9s) but varies run to run regardless of
        # this setting (network/server load — this project has seen the
        # same invoice range 28-94s even before this change), so treat the
        # token/cost cut as the reliable win, latency as a likely bonus.
        # Then stress-tested against invoice_07.jpg specifically — the one
        # invoice with a documented history of misreading its registration
        # number under default effort — for 5 runs: 5/5 read it correctly,
        # each in 7-12.6s. No observed accuracy cost.
        # usage.include: true asks OpenRouter to return real cost accounting
        # (resp.usage.cost) instead of us projecting one from token counts —
        # the actual dollar amount OpenRouter charged for this call.
        extra_body={"reasoning": {"effort": "low"}, "usage": {"include": True}},
    )

    raw = resp.choices[0].message.content or ""
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.startswith("json"):
            raw = raw[4:]
    extracted = json.loads(raw)

    usage = {}
    if resp.usage is not None:
        usage = {
            "prompt_tokens": resp.usage.prompt_tokens,
            "completion_tokens": resp.usage.completion_tokens,
            "total_tokens": resp.usage.total_tokens,
            # Real dollar cost from OpenRouter itself, not a projection —
            # present only when usage.include was honored by the provider.
            "cost_usd": getattr(resp.usage, "cost", None),
        }
    return extracted, usage


def extract_invoice(path: Path, cache_dir: Path, force: bool = False) -> tuple[dict, dict]:
    """Extract one invoice, caching the raw LLM JSON so re-runs don't re-bill.

    Returns (extracted_dict, usage_dict). usage_dict is empty on a cache hit.
    """
    cache_path = cache_dir / f"{path.stem}.raw.json"
    if cache_path.exists() and not force:
        return json.loads(cache_path.read_text(encoding="utf-8")), {}

    images_b64 = render_to_images_b64(path)
    extracted, usage = call_vision_llm(images_b64)

    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps(extracted, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return extracted, usage
