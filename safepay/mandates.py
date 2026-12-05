"""AP2-style mandates, enforced at the merchant before any YooKassa MCP call.

Visa, Mastercard and Stripe check mandates and tokens inside the network. In
Russia there is no such layer, so SafePay Kit checks the same constraints at
the merchant, before calling the YooKassa MCP, and leaves a verifiable trail.

* Intent mandate (``safepay.mandate.intent.1``) — signed by the **owner** in the
  console (a trusted surface, not the LLM): budget, per-order limit, allowed
  SKUs, expiry, max invoices. Human-not-present mode: within it the agent acts
  alone.
* Cart mandate (``safepay.mandate.cart.1``) — signed by the **agent key** for
  one concrete checkout: binds cart_hash + amount + checkout id to the intent
  mandate. Stored, referenced from the invoice intent and the audit log.

Signatures: Ed25519 (``cryptography``). Keys are derived from secrets in the
environment; the model never sees them. Verification needs only public keys.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import uuid
from dataclasses import dataclass
from decimal import Decimal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

INTENT_VCT = "safepay.mandate.intent.1"
CART_VCT = "safepay.mandate.cart.1"
OPEN_VCT = INTENT_VCT          # backwards-compatible names
CHECKOUT_VCT = CART_VCT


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


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def key_from_secret(secret: str | bytes) -> Ed25519PrivateKey:
    seed = hashlib.sha256(secret.encode() if isinstance(secret, str) else secret).digest()
    return Ed25519PrivateKey.from_private_bytes(seed)


def public_b64(pub: Ed25519PublicKey) -> str:
    return _b64(pub.public_bytes(Encoding.Raw, PublicFormat.Raw))


class MandateSigner:
    """Holds the owner key (intent mandates) and the agent key (cart mandates)."""

    def __init__(self, owner_secret: str | bytes | None = None, agent_secret: str | bytes | None = None):
        owner_secret = owner_secret or os.environ.get("SAFEPAY_OWNER_KEY") or os.urandom(32)
        agent_secret = agent_secret or os.environ.get("SAFEPAY_AGENT_KEY") or (
            (owner_secret if isinstance(owner_secret, bytes) else owner_secret.encode()) + b"|agent")
        self._owner = key_from_secret(owner_secret)
        self._agent = key_from_secret(agent_secret)
        self.public = {"owner": public_b64(self._owner.public_key()), "agent": public_b64(self._agent.public_key())}

    def __repr__(self) -> str:
        return f"MandateSigner(owner={self.public['owner'][:8]}…, agent={self.public['agent'][:8]}…)"

    def sign(self, body: dict, role: str = "owner") -> dict:
        body = {k: v for k, v in body.items() if k not in ("sig", "kid", "alg") and not k.startswith("_")}
        body["alg"] = "Ed25519"
        body["kid"] = role
        key = self._owner if role == "owner" else self._agent
        body["sig"] = _b64(key.sign(canonical({k: v for k, v in body.items() if k != "sig"})))
        return body

    def verify(self, mandate: dict, role: str | None = None) -> bool:
        kid = mandate.get("kid")
        if kid not in self.public or (role and kid != role) or mandate.get("alg") != "Ed25519":
            return False
        body = {k: v for k, v in mandate.items() if k != "sig" and not k.startswith("_")}
        pub = Ed25519PublicKey.from_public_bytes(_unb64(self.public[kid]))
        try:
            pub.verify(_unb64(mandate.get("sig", "")), canonical(body))
            return True
        except (InvalidSignature, ValueError):
            return False


def new_intent_mandate(signer: MandateSigner, merchant_id: str, *, budget: Decimal, max_per_order: Decimal,
                       currency: str = "RUB", allowed_skus: list[str] | None = None, hours: int = 72,
                       max_invoices: int = 100, purpose: str = "", issued_by: str = "owner") -> dict:
    now = _utcnow()
    return signer.sign({
        "vct": INTENT_VCT,
        "id": "MD-" + uuid.uuid4().hex[:8].upper(),
        "merchant_id": merchant_id,
        "currency": currency,
        "budget": str(Decimal(budget).quantize(Decimal("0.01"))),
        "max_per_order": str(Decimal(max_per_order).quantize(Decimal("0.01"))),
        "allowed_skus": sorted(allowed_skus) if allowed_skus else None,
        "max_invoices": max_invoices,
        "purpose": purpose,
        "issued_by": issued_by,
        "presence": "human_not_present",
        "iat": _iso(now),
        "exp": _iso(now + dt.timedelta(hours=hours)),
    }, role="owner")


new_open_mandate = new_intent_mandate


def new_cart_mandate(signer: MandateSigner, intent: dict, order: dict) -> dict:
    now = _utcnow()
    return signer.sign({
        "vct": CART_VCT,
        "id": "CM-" + uuid.uuid4().hex[:8].upper(),
        "intent_mandate_id": intent["id"],
        "checkout_id": order["order_id"],
        "cart_hash": order["cart_hash"],
        "amount": order["amount"],
        "currency": order["currency"],
        "iat": _iso(now),
        "exp": _iso(now + dt.timedelta(minutes=15)),
    }, role="agent")


new_checkout_mandate = new_cart_mandate

RECURRING_VCT = "safepay.mandate.recurring.1"


def new_recurring_mandate(signer: MandateSigner, merchant_id: str, *, customer: str, plan_id: str, sku: str,
                          max_amount: Decimal, period_days: int, payment_method_id: str, consent_payment_id: str,
                          consent_record: dict, months: int = 12, currency: str = "RUB") -> dict:
    """The STORE'S OPERATIONAL RULE for merchant-initiated charges (AP2 'recurrence' idea).

    The owner key signs only what the store's agent is allowed to charge. It is not the payer's
    authorization: that is the consent record (exact text shown before the first payment, its sha256,
    shown/accepted timestamps), referenced here by hash and re-checked before every charge."""
    now = _utcnow()
    return signer.sign({
        "vct": RECURRING_VCT,
        "id": "RM-" + uuid.uuid4().hex[:8].upper(),
        "merchant_id": merchant_id,
        "customer": customer,
        "plan_id": plan_id,
        "sku": sku,
        "currency": currency,
        "max_amount": str(Decimal(max_amount).quantize(Decimal("0.01"))),
        "period_days": int(period_days),
        "payment_method_id": payment_method_id,
        "signs": "store_operational_rule",
        "consent": {"consent_event_id": consent_record["consent_event_id"], "hash": consent_record["hash"],
                    "offer_id": consent_record["offer_id"],
                    "shown_at": consent_record["shown_at"], "accepted_at": consent_record["accepted_at"],
                    "first_payment_id": consent_payment_id},
        "presence": "human_not_present",
        "iat": _iso(now),
        "exp": _iso(now + dt.timedelta(days=31 * months)),
    }, role="owner")


def check_recurring_mandate(signer: MandateSigner, m: dict | None, *, amount: Decimal, last_charge_at: str | None,
                            now: dt.datetime | None = None) -> MandateCheck:
    if m is None:
        return MandateCheck(False, ["нет recurring-мандата"])
    if m.get("vct") != RECURRING_VCT or not signer.verify(m, role="owner"):
        return MandateCheck(False, ["подпись recurring-мандата недействительна"])
    now = now or _utcnow()
    reasons = []
    if m.get("_revoked"):
        reasons.append("подписка отменена")
    if _iso(now) > m["exp"]:
        reasons.append("срок recurring-мандата истёк")
    if amount > Decimal(m["max_amount"]):
        reasons.append(f"сумма {amount} больше лимита мандата {m['max_amount']}")
    if last_charge_at:
        nxt = dt.datetime.strptime(last_charge_at[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc) \
            + dt.timedelta(days=int(m["period_days"])) - dt.timedelta(hours=12)
        if now < nxt:
            reasons.append("период мандата ещё не прошёл")
    return MandateCheck(not reasons, reasons)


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


def budget_from_ledger(mandate: dict, balances: dict[str, Decimal], invoices: int) -> Budget:
    """reserve on invoice issued; capture moves it to captured; release frees it."""
    z = Decimal(0)
    reserved = balances.get("reserve", z) - balances.get("release", z) - balances.get("capture", z)
    return Budget(Decimal(mandate["budget"]), max(reserved, z), balances.get("capture", z), invoices)


RESERVING = {"complete_in_progress", "unknown", "awaiting_payment", "authorized"}
CAPTURED = {"completed", "refunded", "partially_refunded"}


def budget_state(mandate: dict, orders: list[dict]) -> Budget:
    """Budget derived from checkout statuses (used for what-if checks before posting to the ledger)."""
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
    """May the agent complete this checkout on its own under this intent mandate?"""
    if mandate is None:
        return MandateCheck(False, ["нет действующего мандата"])
    if mandate.get("vct") != INTENT_VCT or not signer.verify(mandate, role="owner"):
        return MandateCheck(False, ["подпись мандата недействительна"])
    reasons: list[str] = []
    now = now or _utcnow()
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
        reasons.append(f"бюджет мандата исчерпан: осталось {max(b.remaining, type(b.remaining)(0)):.2f}, нужно {amount}")
    if b.invoices >= int(mandate.get("max_invoices", 100)):
        reasons.append("исчерпан лимит числа счетов по мандату")
    return MandateCheck(not reasons, reasons)


check_intent_mandate = check_open_mandate


def check_checkout_mandate(signer: MandateSigner, cm: dict, order: dict) -> MandateCheck:
    if cm.get("vct") != CART_VCT or not signer.verify(cm, role="agent"):
        return MandateCheck(False, ["подпись cart-мандата недействительна"])
    reasons = []
    if cm["checkout_id"] != order["order_id"]:
        reasons.append("мандат выписан на другой заказ")
    if cm["cart_hash"] != order["cart_hash"]:
        reasons.append("корзина изменилась после подписи мандата")
    if cm["amount"] != order["amount"]:
        reasons.append("сумма изменилась после подписи мандата")
    if _iso(_utcnow()) > cm["exp"]:
        reasons.append("cart-мандат просрочен")
    return MandateCheck(not reasons, reasons)


check_cart_mandate = check_checkout_mandate
