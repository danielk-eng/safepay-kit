"""x402-style "pay per request" adapter with fiat settlement through YooKassa.

Coinbase x402 revives HTTP 402 for machine payments in stablecoins. Here the
same handshake settles in rubles through a YooKassa invoice:

1. GET /x402/{merchant}/{sku}                -> 402 + JSON payment requirements
   (order_id, amount, invoice URL from MCP create_invoice)
2. a human or a pre-authorised wallet pays the invoice on the YooKassa page
3. GET /x402/{merchant}/{sku} with header X-PAYMENT: <order_id>
   -> server checks MCP get_invoice; 200 + resource once paid, 402 otherwise.

Repeated 402s for the same client and SKU reuse the same invoice (idempotent).
"""
from __future__ import annotations

import hashlib
from typing import Any

from .commerce import Commerce

SCHEME = "yookassa-invoice"


def _key(client: str, sku: str) -> str:
    return "x402:" + hashlib.sha256(f"{client}|{sku}".encode()).hexdigest()[:24]


def requirements(com: Commerce, client: str, sku: str, mandate_id: str | None) -> dict[str, Any]:
    r = com.create_checkout(f"x402:{client}"[:64], [{"sku": sku, "qty": 1}], idempotency_key=_key(client, sku),
                            mandate_id=mandate_id)
    oid = r.data["order"]["order_id"]
    done = com.complete_checkout(oid)
    order = done.data.get("order") or r.data["order"]
    return {
        "x402Version": 1,
        "error": "payment required",
        "accepts": [{
            "scheme": SCHEME,
            "network": "yookassa",
            "maxAmountRequired": order["amount"],
            "currency": order["currency"],
            "resource": sku,
            "payTo": com.cfg.merchant_id,
            "orderId": oid,
            "paymentUrl": order.get("url"),
            "expiresAt": order.get("expires_at"),
            "status": done.status,
        }],
    }


def settle(com: Commerce, client: str, sku: str, payment_header: str) -> tuple[bool, dict]:
    order = com.store.get_order(payment_header.strip())
    if not order or order["intent_key"] != _key(client, sku):
        return False, {"error": "unknown payment reference"}
    if order["status"] == "pending":
        order = com.refresh_status(order["order_id"]).data["order"]
    if order["status"] != "paid":
        return False, {"error": "invoice not paid yet", "status": order["status"], "paymentUrl": order.get("url")}
    com.store.audit("x402", "settled", {"order_id": order["order_id"], "sku": sku})
    receipt = {"orderId": order["order_id"], "amount": order["amount"], "currency": order["currency"],
               "invoiceId": order.get("invoice_id"), "scheme": SCHEME}
    return True, receipt
