"""Thin client for the mock accounting API.

Every documented error code gets an explicit handling decision here rather
than being treated as a generic failure — see README.md / SUBMISSION.md for
the reasoning behind each one. In particular DUPLICATE_INVOICE is treated as
an idempotent success: re-running the pipeline over the same invoices must
never be able to register something twice, since a near double-payment is
literally the incident that prompted this project.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

DEFAULT_BASE_URL = "http://localhost:8080"


class ApiError(RuntimeError):
    """Raised only for conditions the caller cannot recover from (e.g. auth)."""


class AccountingApiClient:
    def __init__(self, base_url: str = DEFAULT_BASE_URL, api_key: str = "demo-key-1234"):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def _request(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        url = f"{self.base_url}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("X-API-Key", self.api_key)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def health(self) -> bool:
        try:
            status, body = self._request("GET", "/health")
            return status == 200 and body.get("success") is True
        except Exception:
            return False

    def get_partners(self) -> list[dict]:
        status, body = self._request("GET", "/partners")
        if status != 200:
            raise ApiError(f"GET /partners failed: {body}")
        return body["data"]["partners"]

    def get_invoices(self) -> list[dict]:
        status, body = self._request("GET", "/invoices")
        if status != 200:
            raise ApiError(f"GET /invoices failed: {body}")
        return body["data"]["invoices"]

    def delete_all_invoices(self) -> int:
        status, body = self._request("DELETE", "/invoices")
        if status != 200:
            raise ApiError(f"DELETE /invoices failed: {body}")
        return body["data"]["removed"]

    def register_invoice(self, payload: dict) -> dict:
        """Register one invoice.

        Returns a dict: {"outcome": "registered"|"duplicate"|"rejected",
        "data": ..., "error": ...}. Raises ApiError only for UNAUTHORIZED,
        which means the whole run is misconfigured and should stop.
        """
        status, body = self._request("POST", "/invoices", payload)

        if status == 201 and body.get("success"):
            return {"outcome": "registered", "data": body["data"], "error": None}

        error = body.get("error") or {}
        code = error.get("code")

        if code == "UNAUTHORIZED":
            raise ApiError(
                "API key rejected by accounting system — check X-API-Key / .env "
                "before continuing, further calls will all fail identically."
            )

        if code == "DUPLICATE_INVOICE":
            return {"outcome": "duplicate", "data": None, "error": error}

        # PARTNER_NOT_FOUND, UNKNOWN_TAX_CODE, DUE_DATE_BEFORE_ISSUE_DATE,
        # AMOUNT_MISMATCH, VALIDATION_ERROR: our local verification should
        # have already caught these; if the server still rejects, treat it
        # as authoritative and route to human review with its own details.
        return {"outcome": "rejected", "data": None, "error": error}
