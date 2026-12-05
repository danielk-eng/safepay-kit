"""YooKassa REST API operations the MCP does not cover (need shopId + secret key).

* 54-FZ receipts: create_payment with a receipt built from the cart. This is
  what makes create_payment work in shops with mandatory fiscalisation, where
  the MCP create_payment returns "Receipt is missing or illegal".
* Two-stage payments (hold + capture): capture=false -> waiting_for_capture ->
  capture or cancel. The agent captures after the service is delivered.
* Every write carries an Idempotence-Key derived from our order id.
"""
from __future__ import annotations

import os
import uuid
from typing import Any

import httpx

API = "https://api.yookassa.ru/v3"


class RestError(RuntimeError):
    pass


def build_receipt(order: dict, customer_email: str | None = None, customer_phone: str | None = None,
                  vat_code: int = 1, payment_subject: str = "service") -> dict[str, Any]:
    """54-FZ receipt from the cart. vat_code 1 = без НДС (типично для УСН)."""
    if not (customer_email or customer_phone):
        raise ValueError("для чека нужен email или телефон покупателя")
    customer = {"email": customer_email} if customer_email else {"phone": customer_phone}
    return {
        "customer": customer,
        "items": [{
            "description": i["title"][:128],
            "quantity": f"{int(i['qty']):d}.00",
            "amount": {"value": i["price"], "currency": order["currency"]},
            "vat_code": vat_code,
            "payment_mode": "full_payment",
            "payment_subject": payment_subject,
        } for i in order["cart"]],
    }


class YooKassaREST:
    def __init__(self, shop_id: str | None = None, secret: str | None = None, base: str = API,
                 transport: httpx.BaseTransport | None = None):
        shop_id = shop_id or os.environ.get("YOOKASSA_SHOP_ID", "")
        secret = secret or os.environ.get("YOOKASSA_SECRET_KEY", "")
        if not (shop_id and secret):
            raise RestError("YOOKASSA_SHOP_ID / YOOKASSA_SECRET_KEY are not set")
        self._http = httpx.Client(base_url=base, auth=(shop_id, secret), timeout=30, transport=transport)

    def __repr__(self) -> str:
        return "YooKassaREST(***)"

    def _post(self, path: str, body: dict, idem: str) -> dict:
        r = self._http.post(path, json=body, headers={"Idempotence-Key": idem})
        if r.status_code >= 400:
            try:
                d = r.json()
                msg = f"{d.get('code')}: {d.get('description')}"
            except Exception:
                msg = f"HTTP {r.status_code}"
            raise RestError(msg)
        return r.json()

    def create_payment(self, order: dict, *, receipt: dict | None = None, capture: bool = True,
                       return_url: str | None = None, save_method: bool = False) -> dict:
        body: dict[str, Any] = {
            "amount": {"value": order["amount"], "currency": order["currency"]},
            "capture": capture,
            "description": f"Заказ {order['order_id']}"[:128],
            "confirmation": {"type": "redirect", "return_url": return_url or "https://yookassa.ru"},
            # REST has metadata, MCP does not: link the payment to our order explicitly.
            "metadata": {"order_id": order["order_id"], "source": "safepay-kit"},
        }
        if receipt:
            body["receipt"] = receipt
        if save_method:
            body["save_payment_method"] = True
        return self._post("/payments", body, f"pay-{order['order_id']}-{int(capture)}")

    def capture(self, payment_id: str, amount: dict | None = None) -> dict:
        body = {"amount": amount} if amount else {}
        return self._post(f"/payments/{payment_id}/capture", body, f"cap-{payment_id}")

    def cancel(self, payment_id: str) -> dict:
        return self._post(f"/payments/{payment_id}/cancel", {}, f"cancel-{payment_id}")

    def refund(self, payment_id: str, amount: dict, key: str | None = None) -> dict:
        return self._post("/refunds", {"payment_id": payment_id, "amount": amount}, key or f"ref-{uuid.uuid4()}")
