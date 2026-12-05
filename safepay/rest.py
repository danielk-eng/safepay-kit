"""YooKassa REST API operations the MCP does not cover (need shopId + secret key).

* 54-FZ receipts: create_payment with a receipt built from the cart. This is
  what makes create_payment work in shops with mandatory fiscalisation, where
  the MCP create_payment returns "Receipt is missing or illegal".
* Two-stage payments (hold + capture): capture=false -> waiting_for_capture ->
  capture or cancel. The agent captures after the service is delivered.
* Every write carries an Idempotence-Key derived from our order id.
"""
from __future__ import annotations

from decimal import Decimal
import uuid
from typing import Any

import httpx

API = "https://api.yookassa.ru/v3"


class RestError(RuntimeError):
    pass


VAT_CODES = {1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12}
PAYMENT_SUBJECTS = {"commodity", "excise", "job", "service", "gambling_bet", "gambling_prize", "lottery",
                    "lottery_prize", "intellectual_activity", "payment", "agent_commission", "composite",
                    "another", "property_right", "non-operating_gain", "insurance_premium", "sales_tax",
                    "resort_fee"}
PAYMENT_MODES = {"full_prepayment", "partial_prepayment", "advance", "full_payment", "partial_payment",
                 "credit", "credit_payment"}


def validate_receipt(receipt: dict, amount: str) -> list[str]:
    """54-FZ receipt checks done before any REST call (the same rules YooKassa applies)."""
    from decimal import Decimal
    errs: list[str] = []
    cust = receipt.get("customer") or {}
    if not (cust.get("email") or cust.get("phone")):
        errs.append("customer.email или customer.phone обязателен")
    items = receipt.get("items") or []
    if not items or len(items) > 100:
        errs.append("в чеке должно быть от 1 до 100 позиций")
    total = Decimal(0)
    for n, i in enumerate(items, 1):
        if not i.get("description") or len(i["description"]) > 128:
            errs.append(f"позиция {n}: description 1–128 символов")
        if i.get("vat_code") not in VAT_CODES:
            errs.append(f"позиция {n}: недопустимый vat_code")
        if i.get("payment_subject") not in PAYMENT_SUBJECTS:
            errs.append(f"позиция {n}: недопустимый payment_subject")
        if i.get("payment_mode") not in PAYMENT_MODES:
            errs.append(f"позиция {n}: недопустимый payment_mode")
        try:
            total += Decimal(i["amount"]["value"]) * Decimal(i["quantity"])
        except Exception:
            errs.append(f"позиция {n}: amount/quantity")
    if items and total != Decimal(amount):
        errs.append(f"сумма позиций {total} не равна сумме платежа {amount}")
    return errs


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
        } for i in order["cart"] if Decimal(str(i["price"])) > 0],
    }


class YooKassaREST:
    def __init__(self, shop_id: str, secret: str, base: str = API, transport: httpx.BaseTransport | None = None):
        """Credentials are passed explicitly; only safepay.approvals reads them from the environment."""
        if not (shop_id and secret):
            raise RestError("shop id and secret key are required")
        if transport is None:
            # The MCP token (OAuth, for mcp.yookassa.ru) is NOT a REST secret key and is never used for REST.
            import os
            mcp_tok = os.environ.get("YOOKASSA_MCP_TOKEN")
            if (mcp_tok and secret == mcp_tok) or not secret.startswith(("test_", "live_")):
                raise RestError("REST needs the shop secret key (test_… / live_…); the MCP token is not accepted")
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

    def refund(self, payment_id: str, amount: dict, key: str | None = None, receipt: dict | None = None) -> dict:
        body: dict[str, Any] = {"payment_id": payment_id, "amount": amount}
        if receipt:
            body["receipt"] = receipt
        return self._post("/refunds", body, key or f"ref-{uuid.uuid4()}")

    def _get(self, path: str, params: dict | None = None) -> dict:
        r = self._http.get(path, params=params or {})
        if r.status_code >= 400:
            raise RestError(f"HTTP {r.status_code}")
        return r.json()

    def get_payment(self, payment_id: str) -> dict:
        return self._get(f"/payments/{payment_id}")

    def list_refunds(self, payment_id: str) -> dict:
        return self._get("/refunds", {"payment_id": payment_id})

    def charge_saved(self, payment_method_id: str, amount: dict, description: str, key: str,
                     receipt: dict | None = None, metadata: dict | None = None) -> dict:
        """Merchant-initiated (recurring) payment with a saved method; only under a recurring mandate."""
        body: dict[str, Any] = {"amount": amount, "capture": True, "payment_method_id": payment_method_id,
                                "description": description[:128], "metadata": metadata or {}}
        if receipt:
            body["receipt"] = receipt
        return self._post("/payments", body, key)

    def payout(self, amount: dict, destination: dict, description: str, key: str,
               metadata: dict | None = None) -> dict:
        return self._post("/payouts", {"amount": amount, "payout_destination_data": destination,
                                       "description": description[:128], "metadata": metadata or {}}, key)
