"""Deterministic verification of what the vision LLM read.

Nothing here trusts the LLM's own confidence. Four checks, each independent
of the model's self-assessment:

1. Required fields are present and well-formed (dates parse, at least one
   line with an amount).
2. The supplier resolves to exactly one partner_code via the printed
   registration_no (登録番号) — an exact match against GET /partners, not a
   fuzzy name match. No match means no code, and code without a valid
   partner_code cannot be registered regardless of anything else.
3. The printed supplier name is cross-checked against the *matched* partner's
   name/aliases. Registration-number matching alone has a blind spot: a
   misread that happens to land on a different, valid, registered partner's
   number would pass an exact-match check silently — worse than no match at
   all, since nothing about it looks wrong. Requiring the printed name to
   also agree with the matched partner means a false match needs two
   independent fields to be wrong in a way that happens to agree, which is a
   much rarer failure than one misread digit.
4. subtotal/tax/total are recomputed from the LLM's own line items using the
   accounting API's exact rule (tax per code, on that code's subtotal,
   floored) and cross-checked against the totals the LLM separately read as
   printed on the invoice. A mismatch here means the LLM misread a line or a
   total — not a rounding quirk, since the same rule is used on both sides.

An invoice with any issue is marked ok=False and never reaches the API; it is
written to review/ instead for a human to fix.
"""

from __future__ import annotations

import math
import re

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TAX_RATE_TO_CODE = {10: "T10", 8: "T08"}
TAX_RATE_BY_CODE = {"T10": 0.10, "T08": 0.08}

# Legal-entity affixes that vary in how a supplier's name gets printed
# (full legal form on a letterhead vs. a shortened alias elsewhere) but carry
# no identifying information themselves — stripped before comparing names.
_ENTITY_AFFIXES = ["株式会社", "有限会社", "合同会社", "(株)", "（株）", "(有)", "（有）"]


def _find_partner_by_reg_no(partners: list[dict], registration_no: str) -> dict | None:
    for p in partners:
        if p.get("registration_no") == registration_no:
            return p
    return None


def _normalize_name(name: str) -> str:
    result = name.strip()
    for affix in _ENTITY_AFFIXES:
        result = result.replace(affix, "")
    return result.strip()


def _printed_name_matches_partner(printed_name: str, partner: dict) -> bool:
    if not printed_name:
        return False
    printed = _normalize_name(printed_name)
    candidates = [partner.get("name", "")] + list(partner.get("aliases") or [])
    for candidate in candidates:
        normalized = _normalize_name(candidate)
        if not normalized:
            continue
        if printed == normalized or printed in normalized or normalized in printed:
            return True
    return False


def build_invoice_payload(extracted: dict, partners: list[dict]) -> tuple[dict | None, dict, list[str]]:
    """Turn raw LLM extraction into an API-ready payload plus a verification report.

    Returns (payload_or_None, verification_details, issues). payload is None
    if issues were found; verification_details always contains the computed
    numbers for transparency (useful in review/ output either way).
    """
    issues: list[str] = []

    invoice_number = extracted.get("invoice_number") or None
    if not invoice_number:
        issues.append("invoice_number not found")

    issue_date = extracted.get("issue_date")
    if not issue_date or not DATE_RE.match(issue_date):
        issues.append(f"issue_date missing or not YYYY-MM-DD: {issue_date!r}")
        issue_date = None

    due_date = extracted.get("due_date")
    if not due_date or not DATE_RE.match(due_date):
        issues.append(f"due_date missing or not YYYY-MM-DD: {due_date!r}")
        due_date = None

    registration_no = extracted.get("registration_no") or None
    partner = _find_partner_by_reg_no(partners, registration_no) if registration_no else None
    partner_code = partner["partner_code"] if partner else None
    supplier_name_as_printed = extracted.get("supplier_name_as_printed") or ""
    if not registration_no:
        issues.append("registration_no (登録番号) not found on the invoice")
    elif not partner:
        issues.append(
            f"registration_no {registration_no!r} does not match any partner in the master "
            f"(supplier as printed: {supplier_name_as_printed!r})"
        )
    elif not _printed_name_matches_partner(supplier_name_as_printed, partner):
        # registration_no matched *a* partner, but the printed name doesn't
        # agree with that partner's name/aliases — a misread digit that
        # happened to collide with a different, valid partner's number would
        # look exactly like this. Treat it as untrustworthy, not confirmed.
        issues.append(
            f"registration_no {registration_no!r} matched partner {partner_code} "
            f"({partner['name']!r}), but the printed supplier name "
            f"{supplier_name_as_printed!r} does not match that partner's name or "
            f"aliases — possible registration_no misread onto the wrong supplier"
        )

    raw_lines = extracted.get("lines") or []
    if not raw_lines:
        issues.append("no line items found")

    lines = []
    for i, item in enumerate(raw_lines):
        amount = item.get("amount")
        if not isinstance(amount, int):
            issues.append(f"line {i}: amount is not an integer: {amount!r}")
            continue
        tax_rate = item.get("tax_rate")
        tax_code = TAX_RATE_TO_CODE.get(tax_rate)
        if tax_code is None:
            issues.append(f"line {i}: unrecognized tax_rate: {tax_rate!r}")
            continue
        lines.append(
            {
                "description": item.get("description") or "(no description)",
                "quantity": item.get("quantity"),
                "unit": item.get("unit") or "式",
                "unit_price": item.get("unit_price"),
                "amount": amount,
                "tax_code": tax_code,
            }
        )

    verification: dict = {"lines_parsed": len(lines), "lines_raw": len(raw_lines)}

    if not lines or issues:
        # Can't safely compute totals without every line being well-formed.
        return None, verification, issues

    computed_subtotal = sum(l["amount"] for l in lines)
    subtotal_by_code: dict = {}
    for l in lines:
        subtotal_by_code[l["tax_code"]] = subtotal_by_code.get(l["tax_code"], 0) + l["amount"]
    tax_by_code = {
        code: math.floor(sub * TAX_RATE_BY_CODE[code]) for code, sub in subtotal_by_code.items()
    }
    computed_tax = sum(tax_by_code.values())
    computed_total = computed_subtotal + computed_tax

    verification.update(
        {
            "computed_subtotal": computed_subtotal,
            "computed_tax": computed_tax,
            "computed_total": computed_total,
            "tax_by_code": tax_by_code,
            "printed_subtotal": extracted.get("printed_subtotal"),
            "printed_tax_amount": extracted.get("printed_tax_amount"),
            "printed_total_amount": extracted.get("printed_total_amount"),
        }
    )

    printed_subtotal = extracted.get("printed_subtotal")
    if printed_subtotal is not None and printed_subtotal != computed_subtotal:
        issues.append(
            f"computed subtotal {computed_subtotal} != printed subtotal {printed_subtotal}"
        )
    printed_tax = extracted.get("printed_tax_amount")
    if printed_tax is not None and printed_tax != computed_tax:
        issues.append(f"computed tax {computed_tax} != printed tax {printed_tax}")
    printed_total = extracted.get("printed_total_amount")
    if printed_total is not None and printed_total != computed_total:
        issues.append(f"computed total {computed_total} != printed total {printed_total}")

    if issues:
        return None, verification, issues

    payload = {
        "partner_code": partner_code,
        "invoice_number": invoice_number,
        "issue_date": issue_date,
        "due_date": due_date,
        "currency": "JPY",
        "lines": lines,
        "subtotal": computed_subtotal,
        "tax_amount": computed_tax,
        "total_amount": computed_total,
    }
    return payload, verification, issues
