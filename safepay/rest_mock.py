"""In-process emulator of the YooKassa REST API v3 (the parts SafePay uses).

The shop's secret key is not available during the hackathon, so every REST
feature (54-FZ receipts, hold/capture, refunds, recurring charges with a saved
payment method, payouts) runs against this emulator when SAFEPAY_REST_MODE=mock.
It is an httpx transport, so ``YooKassaREST`` sends the very same HTTP requests
it would send to api.yookassa.ru; switching to live is one env var.

State lives in the merchant store (kv table), so it survives serverless cold
starts. Behaviour mirrors the documented API: Idempotence-Key replay, receipt
validation in shops with mandatory receipts, statuses pending ->
waiting_for_capture / succeeded / canceled, refund limits, saved methods.
Declines for smart-retry demos: ``decline(payment_method_id, n, reason)``.
"""
from __future__ import annotations

import datetime as dt
import json
import uuid
from decimal import Decimal

import httpx

from .rest import validate_receipt


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class FakeYooKassaREST(httpx.BaseTransport):
    def __init__(self, store, require_receipt: bool = True):
        self.store, self.require_receipt = store, require_receipt

    # --- state helpers -----------------------------------------------------
    def _get(self, kind: str, oid: str):
        return self.store.kv_get(f"restmock:{kind}:{oid}")

    def _put(self, kind: str, obj: dict) -> dict:
        self.store.kv_put(f"restmock:{kind}:{obj['id']}", obj)
        return obj

    def _all(self, kind: str) -> list[dict]:
        return list(self.store.kv_prefix(f"restmock:{kind}:").values())

    @staticmethod
    def _resp(code: int, body: dict) -> httpx.Response:
        return httpx.Response(code, json=body)

    @staticmethod
    def _bad(desc: str, code: str = "invalid_request", status: int = 400) -> httpx.Response:
        return httpx.Response(status, json={"type": "error", "code": code, "description": desc})

    # --- demo controls ------------------------------------------------------
    def decline(self, payment_method_id: str, times: int = 1, reason: str = "insufficient_funds") -> None:
        self.store.kv_put(f"restmock:decline:{payment_method_id}", {"times": times, "reason": reason})

    def confirm(self, payment_id: str, method: str = "bank_card") -> dict:
        """Sandbox payer completes the confirmation page."""
        p = self._get("payment", payment_id)
        if not p or p["status"] != "pending":
            return p or {}
        pm = {"type": method, "id": str(uuid.uuid4()), "saved": bool(p.pop("_save", False)),
              "title": "Bank card *4444", "card": {"last4": "4444", "card_type": "MasterCard"}}
        p["payment_method"] = pm
        p["paid"] = True
        p["status"] = "succeeded" if p["capture"] else "waiting_for_capture"
        if p["status"] == "succeeded":
            p["captured_at"] = _now()
        if pm["saved"]:
            self.store.kv_put(f"restmock:method:{pm['id']}", {"id": pm["id"], "saved": True, "type": method})
        return self._put("payment", p)

    def adopt(self, payment_id: str, amount: str, currency: str, order_id: str) -> None:
        """Register a payment that was made outside the emulator (MCP invoice / sandbox event)."""
        if not self._get("payment", payment_id):
            self._put("payment", {"id": payment_id, "status": "succeeded", "paid": True, "test": True,
                                  "amount": {"value": amount, "currency": currency}, "capture": True,
                                  "metadata": {"order_id": order_id, "adopted_from": "mcp_invoice"},
                                  "created_at": _now(), "refunded_amount": {"value": "0.00", "currency": currency}})

    # --- transport ------------------------------------------------------------
    def handle_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.split("/v3", 1)[-1]
        if request.method == "POST":
            key = request.headers.get("Idempotence-Key")
            if not key:
                return self._bad("Idempotence-Key header is required")
            seen = self.store.kv_get(f"restmock:idem:{key}")
            if seen:
                return self._resp(200, self._get(seen["kind"], seen["id"]) or {})
            body = json.loads(request.content or b"{}")
            resp, kind = self._post(path, body)
            if resp.status_code == 200:
                self.store.kv_put(f"restmock:idem:{key}", {"kind": kind, "id": resp.json()["id"]})
            return resp
        if request.method == "GET":
            return self._get_route(path, dict(request.url.params))
        return self._bad("method not allowed", status=405)

    def _post(self, path: str, b: dict) -> tuple[httpx.Response, str]:
        parts = path.strip("/").split("/")
        if parts == ["payments"]:
            return self._create_payment(b), "payment"
        if len(parts) == 3 and parts[0] == "payments" and parts[2] in ("capture", "cancel"):
            return self._capture_cancel(parts[1], parts[2], b), "payment"
        if parts == ["refunds"]:
            return self._refund(b), "refund"
        if parts == ["payouts"]:
            return self._payout(b), "payout"
        return self._bad("unknown endpoint", status=404), ""

    def _create_payment(self, b: dict) -> httpx.Response:
        try:
            amount = Decimal(b["amount"]["value"])
        except Exception:
            return self._bad("amount is required")
        if amount <= 0:
            return self._bad("amount must be positive")
        if self.require_receipt and not b.get("receipt"):
            return self._bad("Receipt is missing or illegal")
        if b.get("receipt"):
            errs = validate_receipt(b["receipt"], b["amount"]["value"])
            if errs:
                return self._bad("Receipt is missing or illegal: " + "; ".join(errs))
        p = {"id": "mock-" + uuid.uuid4().hex[:24], "status": "pending", "paid": False, "test": True,
             "amount": b["amount"], "description": b.get("description", ""), "metadata": b.get("metadata", {}),
             "capture": bool(b.get("capture", True)), "created_at": _now(), "refundable": True,
             "receipt_registration": "pending" if b.get("receipt") else None, "refunded_amount": {
                 "value": "0.00", "currency": b["amount"]["currency"]}}
        pm_id = b.get("payment_method_id")
        if pm_id:  # merchant-initiated charge with a saved method
            if not self.store.kv_get(f"restmock:method:{pm_id}"):
                return self._bad("payment_method_id is not saved", status=400)
            dec = self.store.kv_get(f"restmock:decline:{pm_id}")
            p["payment_method"] = {"type": "bank_card", "id": pm_id, "saved": True}
            if dec and dec.get("times", 0) > 0:
                dec["times"] -= 1
                self.store.kv_put(f"restmock:decline:{pm_id}", dec)
                p.update(status="canceled", cancellation_details={"party": "payment_network", "reason": dec["reason"]})
            else:
                p.update(status="succeeded" if p["capture"] else "waiting_for_capture", paid=True)
                if p["receipt_registration"]:
                    p["receipt_registration"] = "succeeded"
        else:
            p["confirmation"] = {"type": "redirect",
                                 "confirmation_url": f"https://yoomoney.ru/checkout/payments/v2/contract?orderId={p['id']}"}
            if b.get("save_payment_method"):
                p["_save"] = True
        return self._resp(200, self._put("payment", p))

    def _capture_cancel(self, pid: str, op: str, b: dict) -> httpx.Response:
        p = self._get("payment", pid)
        if not p:
            return self._bad("payment not found", "not_found", 404)
        if op == "capture":
            if p["status"] != "waiting_for_capture":
                return self._bad(f"payment is {p['status']}")
            if b.get("amount"):
                if Decimal(b["amount"]["value"]) > Decimal(p["amount"]["value"]):
                    return self._bad("capture amount exceeds authorized")
                p["amount"] = b["amount"]
            p.update(status="succeeded", captured_at=_now())
        else:
            if p["status"] not in ("waiting_for_capture", "pending"):
                return self._bad(f"payment is {p['status']}")
            p.update(status="canceled", cancellation_details={"party": "merchant", "reason": "canceled_by_merchant"})
        return self._resp(200, self._put("payment", p))

    def _refund(self, b: dict) -> httpx.Response:
        p = self._get("payment", b.get("payment_id", ""))
        if not p:
            return self._bad("payment not found", "not_found", 404)
        if p["status"] != "succeeded":
            return self._bad("refund is possible only for succeeded payments")
        amt = Decimal(b["amount"]["value"])
        done = Decimal(p["refunded_amount"]["value"])
        if amt <= 0 or done + amt > Decimal(p["amount"]["value"]):
            return self._bad("refund amount exceeds the available amount")
        p["refunded_amount"]["value"] = str((done + amt).quantize(Decimal("0.01")))
        self._put("payment", p)
        r = {"id": "mock-rf-" + uuid.uuid4().hex[:20], "payment_id": p["id"], "status": "succeeded",
             "amount": b["amount"], "created_at": _now(), "description": b.get("description", "")}
        return self._resp(200, self._put("refund", r))

    def _payout(self, b: dict) -> httpx.Response:
        dest = b.get("payout_destination_data") or {}
        if dest.get("type") not in ("bank_card", "yoo_money", "sbp"):
            return self._bad("payout_destination_data.type must be bank_card, yoo_money or sbp")
        if Decimal(b["amount"]["value"]) <= 0:
            return self._bad("amount must be positive")
        po = {"id": "mock-po-" + uuid.uuid4().hex[:20], "status": "succeeded", "amount": b["amount"],
              "payout_destination": {"type": dest["type"]}, "description": b.get("description", ""),
              "metadata": b.get("metadata", {}), "created_at": _now(), "test": True}
        return self._resp(200, self._put("payout", po))

    def _get_route(self, path: str, params: dict) -> httpx.Response:
        parts = path.strip("/").split("/")
        if len(parts) == 2 and parts[0] in ("payments", "refunds", "payouts"):
            obj = self._get(parts[0][:-1], parts[1])
            return self._resp(200, obj) if obj else self._bad("not found", "not_found", 404)
        if parts == ["refunds"]:
            items = [r for r in self._all("refund") if not params.get("payment_id")
                     or r["payment_id"] == params["payment_id"]]
            return self._resp(200, {"type": "list", "items": items})
        if parts == ["payments"]:
            return self._resp(200, {"type": "list", "items": self._all("payment")[-100:]})
        return self._bad("unknown endpoint", status=404)
