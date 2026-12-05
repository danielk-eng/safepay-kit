"""Browser mandate wallet (#10★): the *customer* signs what their agent may buy.

Owner-side mandates limit what the shop's agent may sell. This is the other half
(AP2's user-signed intent): the buyer's own key, generated in the browser with
WebCrypto Ed25519 (non-extractable, kept in IndexedDB), signs a spending mandate
for their shopping agent. The server stores ONLY the public key.

  enroll   POST public key. First key per customer is trust-on-first-use; any
           further key must be co-signed by an active key (no silent takeover).
  mandate  {merchant, customer, max_amount, max_orders, allowed_skus, exp} signed
           by the customer's key -> verified and stored.
  confirm  step-up: sign one order (order_id + cart_hash + amount) when it falls
           outside every mandate.
  revoke   a key or a mandate, proven by a signature from an active key.

Once a customer is enrolled, NO checkout for them issues a payment object unless a
live user mandate covers it (amount, count, SKUs, expiry, key not revoked) or the
order was confirmed individually. The proof goes into the order and dispute packs.
Canonical form = JSON with sorted keys, no spaces, UTF-8 (same in the browser).
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import uuid
from decimal import Decimal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

USER_VCT = "safepay.mandate.user.1"
ISSUED = {"awaiting_payment", "authorized", "completed", "refunded", "partially_refunded", "complete_in_progress"}


def canonical(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _b64d(s: str) -> bytes:
    s = s.strip()
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _ts(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


class WalletError(Exception):
    pass


class Wallet:
    def __init__(self, commerce, now=None):
        self.c = commerce
        self.now = now or _now
        self.enabled = commerce.cfg.section("wallet").get("enabled", True)

    # --- keys ------------------------------------------------------------------
    def keys(self, customer: str, active_only: bool = True) -> dict[str, dict]:
        ks = self.c.store.kv_prefix(f"wallet:key:{customer}:")
        return {k.rsplit(":", 1)[1]: v for k, v in ks.items() if not active_only or not v.get("revoked")}

    def enrolled(self, customer: str) -> bool:
        return self.enabled and bool(self.keys(customer))

    def _verify(self, customer: str, kid: str, payload: dict, sig: str) -> dict:
        key = self.keys(customer).get(kid)
        if not key:
            raise WalletError("ключ не найден или отозван")
        try:
            Ed25519PublicKey.from_public_bytes(_b64d(key["public_key"])).verify(_b64d(sig), canonical(payload))
        except (InvalidSignature, ValueError):
            raise WalletError("подпись не прошла проверку") from None
        return key

    def enroll(self, customer: str, public_key: str, label: str = "", cosign: dict | None = None) -> dict:
        try:
            raw = _b64d(public_key)
            Ed25519PublicKey.from_public_bytes(raw)
        except Exception:
            raise WalletError("нужен публичный ключ Ed25519 (32 байта, base64url)") from None
        existing = self.keys(customer)
        kid = "wk_" + uuid.uuid5(uuid.NAMESPACE_OID, public_key).hex[:10]
        if kid in existing:
            return {"kid": kid, **existing[kid]}
        if existing:
            if not cosign or cosign.get("kid") not in existing:
                raise WalletError("у клиента уже есть ключ: новый ключ должен подписать один из действующих")
            self._verify(customer, cosign["kid"], {"action": "add_key", "customer": customer,
                                                   "public_key": public_key}, cosign.get("sig", ""))
        rec = {"public_key": public_key, "label": label[:60], "created_at": _iso(self.now()), "revoked": False}
        self.c.store.kv_put(f"wallet:key:{customer}:{kid}", rec)
        self.c.store.audit("wallet", "key.enrolled", {"customer": customer, "kid": kid, "tofu": not existing})
        return {"kid": kid, **rec}

    # --- mandates ----------------------------------------------------------------
    def submit_mandate(self, customer: str, kid: str, mandate: dict, sig: str) -> dict:
        m = dict(mandate)
        if m.get("vct") != USER_VCT or m.get("customer") != customer or m.get("merchant") != self.c.cfg.merchant_id:
            raise WalletError("мандат не для этого клиента или магазина")
        try:
            Decimal(str(m["max_amount"]))
            exp, iat = _ts(m["exp"]), _ts(m["iat"])
        except Exception:
            raise WalletError("нужны max_amount, iat и exp") from None
        now = self.now()
        if iat > now + dt.timedelta(minutes=5) or exp <= now or exp - iat > dt.timedelta(days=31):
            raise WalletError("срок мандата некорректен (не больше 31 дня)")
        self._verify(customer, kid, m, sig)
        mid = str(m.get("id") or "")
        if not mid.startswith("UM-") or len(mid) > 40:
            raise WalletError("id мандата должен начинаться с UM-")
        if self.c.store.kv_get(f"wallet:mandate:{mid}"):
            raise WalletError("мандат с таким id уже есть")
        rec = {"mandate": m, "kid": kid, "sig": sig, "revoked": False, "received_at": _iso(now)}
        self.c.store.kv_put(f"wallet:mandate:{mid}", rec)
        self.c.store.audit("wallet", "user_mandate.signed", {"customer": customer, "id": mid, "kid": kid,
                                                             "max_amount": m["max_amount"], "exp": m["exp"]})
        return {"id": mid, **rec}

    def mandates(self, customer: str | None = None) -> list[dict]:
        out = [v for v in self.c.store.kv_prefix("wallet:mandate:").values()
               if customer is None or v["mandate"]["customer"] == customer]
        return sorted(out, key=lambda v: v["received_at"])

    def confirm_order(self, customer: str, kid: str, order_id: str, sig: str) -> dict:
        o = self.c.store.get_order(order_id)
        if not o or o["customer"] != customer:
            raise WalletError("заказ не найден")
        payload = {"action": "confirm_order", "order_id": order_id, "cart_hash": o["cart_hash"], "amount": o["amount"]}
        self._verify(customer, kid, payload, sig)
        self.c.store.kv_put(f"wallet:confirm:{order_id}", {"kid": kid, "sig": sig, "payload": payload,
                                                          "at": _iso(self.now())})
        self.c.store.audit("wallet", "order.confirmed", {"customer": customer, "order_id": order_id, "kid": kid})
        return {"ok": True, "order_id": order_id}

    def revoke(self, customer: str, kid: str, target: str, sig: str) -> dict:
        """target = key id (wk_...) or mandate id (UM-...). Signed {"action":"revoke","target":...}."""
        self._verify(customer, kid, {"action": "revoke", "customer": customer, "target": target}, sig)
        if target.startswith("wk_"):
            k = f"wallet:key:{customer}:{target}"
            rec = self.c.store.kv_get(k)
            if not rec:
                raise WalletError("ключ не найден")
            rec["revoked"] = True
            self.c.store.kv_put(k, rec)
        else:
            k = f"wallet:mandate:{target}"
            rec = self.c.store.kv_get(k)
            if not rec or rec["mandate"]["customer"] != customer:
                raise WalletError("мандат не найден")
            rec["revoked"] = True
            self.c.store.kv_put(k, rec)
        self.c.store.audit("wallet", "revoked", {"customer": customer, "target": target, "by": kid})
        return {"ok": True, "revoked": target}

    # --- enforcement ---------------------------------------------------------------
    def covering(self, order: dict) -> tuple[dict | None, list[str]]:
        """Find the proof that the human authorized this order. (proof, reasons-if-none)."""
        cust = order["customer"]
        conf = self.c.store.kv_get(f"wallet:confirm:{order['order_id']}")
        if conf and conf["payload"]["cart_hash"] == order["cart_hash"] and conf["payload"]["amount"] == order["amount"] \
                and conf["kid"] in self.keys(cust):
            return {"type": "order_confirmation", "kid": conf["kid"], "sig": conf["sig"]}, []
        reasons = []
        now = self.now()
        for rec in reversed(self.mandates(cust)):
            m = rec["mandate"]
            if rec["revoked"]:
                reasons.append(f"{m['id']}: отозван")
                continue
            if rec["kid"] not in self.keys(cust):
                reasons.append(f"{m['id']}: ключ отозван")
                continue
            if _ts(m["exp"]) <= now:
                reasons.append(f"{m['id']}: истёк")
                continue
            skus = m.get("allowed_skus")
            if skus and any(i["sku"] not in skus for i in order["cart"]):
                reasons.append(f"{m['id']}: товар вне списка")
                continue
            used = [o for o in self.c.store.orders(customer=cust) if o["order_id"] != order["order_id"]
                    and (o.get("extra") or {}).get("user_mandate") == m["id"] and o["status"] in ISSUED]
            spent = sum((Decimal(o["amount"]) for o in used), Decimal(0))
            if spent + Decimal(order["amount"]) > Decimal(str(m["max_amount"])):
                reasons.append(f"{m['id']}: лимит {m['max_amount']} ₽, уже {spent} ₽")
                continue
            if m.get("max_orders") and len(used) >= int(m["max_orders"]):
                reasons.append(f"{m['id']}: исчерпано число заказов")
                continue
            try:                                                   # re-verify the signature at use time
                self._verify(cust, rec["kid"], m, rec["sig"])
            except WalletError:
                reasons.append(f"{m['id']}: подпись не сходится")
                continue
            return {"type": "user_mandate", "id": m["id"], "kid": rec["kid"], "sig": rec["sig"]}, []
        return None, reasons or ["нет подписанного мандата покупателя"]


__all__ = ["Wallet", "WalletError", "USER_VCT", "canonical"]
