"""AP2-style spending mandates for the agent, enforced in front of the YooKassa MCP.

Two kinds, shaped after Google AP2 Intent/Cart mandates:

* Open mandate (``safepay.mandate.open.1``) — signed by the merchant owner.
  "The agent may issue invoices for these SKUs, up to X per order, Y in total,
  until <date>". Within it the agent acts with no human in the loop.
* Checkout mandate (``safepay.mandate.checkout.1``) — issued by the agent for
  one concrete cart: binds cart_hash + amount to the open mandate.

Signatures are HMAC-SHA256 with the owner key from the environment
(``SAFEPAY_OWNER_KEY``); the LLM never sees the key. YooKassa does not enforce
mandates at network level, so this module plus the budget ledger is the
enforcement point, and every decision lands in the audit log.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import os
import uuid
from dataclasses import dataclass
from decimal import Decimal

OPEN_VCT = "safepay.mandate.open.1"
CHECKOUT_VCT = "safepay.mandate.checkout.1"


def canonical(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def cart_hash(cart: list[dict]) -> str:
    norm = sorted(({"sku": i["sku"], "qty": int(i["qty"]), "price": str(i["price"])} for i in cart),
                  key=lambda i: i["sku"])
    return hashlib.sha256(canonical(norm)).hexdigest()


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class MandateSigner:
    def __init__(self, key: str | bytes | None = None):
        key = key or os.environ.get("SAFEPAY_OWNER_KEY", "")
        if not key:
            # Demo fallback: a random per-process key. Mandates do not survive restarts.
            key = os.urandom(32)
        self._key = key.encode() if isinstance(key, str) else key

    def __repr__(self) -> str:
        return "MandateSigner(***)"

    def sign(self, body: dict) -> dict:
        body = {k: v for k, v in body.items() if k != "sig"}
        body["sig"] = hmac.new(self._key, canonical(body), hashlib.sha256).hexdigest()
        return body

    def verify(self, mandate: dict) -> bool:
        sig = mandate.get("sig", "")
        body = {k: v for k, v in mandate.items() if k != "sig" and not k.startswith("_")}
        good = hmac.new(self._key, canonical(body), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good)


def new_open_mandate(signer: MandateSigner, merchant_id: str, *, budget: Decimal, max_per_order: Decimal,
                     currency: str = "RUB", allowed_skus: list[str] | None = None, hours: int = 72,
                     max_invoices: int = 100, purpose: str = "", issued_by: str = "owner") -> dict:
    now = _utcnow()
    return signer.sign({
        "vct": OPEN_VCT,
        "id": "MD-" + uuid.uuid4().hex[:8].upper(),
        "merchant_id": merchant_id,
        "currency": currency,
        "budget": str(Decimal(budget).quantize(Decimal("0.01"))),
        "max_per_order": str(Decimal(max_per_order).quantize(Decimal("0.01"))),
        "allowed_skus": sorted(allowed_skus) if allowed_skus else None,
        "max_invoices": max_invoices,
        "purpose": purpose,
        "issued_by": issued_by,
        "iat": _iso(now),
        "exp": _iso(now + dt.timedelta(hours=hours)),
    })


def new_checkout_mandate(signer: MandateSigner, open_mandate: dict, order: dict) -> dict:
    now = _utcnow()
    return signer.sign({
        "vct": CHECKOUT_VCT,
        "id": "CM-" + uuid.uuid4().hex[:8].upper(),
        "open_mandate_id": open_mandate["id"],
        "checkout_id": order["order_id"],
        "cart_hash": order["cart_hash"],
        "amount": order["amount"],
        "currency": order["currency"],
        "iat": _iso(now),
        "exp": _iso(now + dt.timedelta(minutes=15)),
    })


@dataclass
class Budget:
    budget: Decimal
    reserved: Decimal
    captured: Decimal
    invoices: int

    @property
    def remaining(self) -> Decimal:
        return self.budget - self.reserved - self.captured

    def as_dict(self) -> dict:
        return {"budget": str(self.budget), "reserved": str(self.reserved), "captured": str(self.captured),
                "remaining": str(self.remaining), "invoices": self.invoices}


RESERVING = {"creating", "uncertain", "pending"}
CAPTURED = {"paid", "refunded", "partially_refunded"}


def budget_state(mandate: dict, orders: list[dict]) -> Budget:
    """Ledger derived from orders: pending invoices reserve, paid ones capture, expired release."""
    reserved = sum((Decimal(o["amount"]) for o in orders if o["status"] in RESERVING), Decimal(0))
    captured = sum((Decimal(o["amount"]) for o in orders if o["status"] in CAPTURED), Decimal(0))
    n = sum(1 for o in orders if o["status"] in RESERVING | CAPTURED)
    return Budget(Decimal(mandate["budget"]), reserved, captured, n)


@dataclass
class MandateCheck:
    ok: bool
    reasons: list[str]


def check_open_mandate(signer: MandateSigner, mandate: dict | None, order: dict, orders_under: list[dict],
                       now: dt.datetime | None = None) -> MandateCheck:
    """May the agent complete this checkout on its own under this mandate?"""
    if mandate is None:
        return MandateCheck(False, ["нет действующего мандата"])
    reasons: list[str] = []
    now = now or _utcnow()
    if mandate.get("vct") != OPEN_VCT or not signer.verify(mandate):
        return MandateCheck(False, ["подпись мандата недействительна"])
    if mandate.get("_revoked"):
        reasons.append("мандат отозван владельцем")
    if _iso(now) > mandate["exp"]:
        reasons.append(f"срок мандата истёк {mandate['exp']}")
    if order["currency"] != mandate["currency"]:
        reasons.append("валюта не совпадает с мандатом")
    amount = Decimal(order["amount"])
    if amount > Decimal(mandate["max_per_order"]):
        reasons.append(f"сумма {amount} больше лимита на заказ {mandate['max_per_order']}")
    allowed = mandate.get("allowed_skus")
    if allowed:
        bad = [i["sku"] for i in order["cart"] if i["sku"] not in allowed]
        if bad:
            reasons.append(f"товары вне мандата: {', '.join(bad)}")
    others = [o for o in orders_under if o["order_id"] != order["order_id"]]
    b = budget_state(mandate, others)
    if amount > b.remaining:
        reasons.append(f"бюджет мандата исчерпан: осталось {b.remaining}, нужно {amount}")
    if b.invoices >= int(mandate.get("max_invoices", 100)):
        reasons.append("исчерпан лимит числа счетов по мандату")
    return MandateCheck(not reasons, reasons)


def check_checkout_mandate(signer: MandateSigner, cm: dict, order: dict) -> MandateCheck:
    reasons = []
    if cm.get("vct") != CHECKOUT_VCT or not signer.verify(cm):
        return MandateCheck(False, ["подпись checkout-мандата недействительна"])
    if cm["checkout_id"] != order["order_id"]:
        reasons.append("мандат выписан на другой заказ")
    if cm["cart_hash"] != order["cart_hash"]:
        reasons.append("корзина изменилась после подписи мандата")
    if cm["amount"] != order["amount"]:
        reasons.append("сумма изменилась после подписи мандата")
    if _iso(_utcnow()) > cm["exp"]:
        reasons.append("checkout-мандат просрочен")
    return MandateCheck(not reasons, reasons)
