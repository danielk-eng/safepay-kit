"""Open agentic checkout API (REST, ACP-style session lifecycle) on top of the same guarded core.

Any external shopping agent can buy from the merchant without the chat UI:

  POST /acp/v1/{merchant}/checkout_sessions                 create   (items, buyer)
  GET  /acp/v1/{merchant}/checkout_sessions/{id}            retrieve
  POST /acp/v1/{merchant}/checkout_sessions/{id}            update   (items, buyer)
  POST /acp/v1/{merchant}/checkout_sessions/{id}/complete   issue the YooKassa payment object
  POST /acp/v1/{merchant}/checkout_sessions/{id}/cancel     cancel

Conventions borrowed from public agentic-commerce drafts: amounts in minor units,
Idempotency-Key on every POST (same key + same body -> replay, same key + other
body -> 409), Request-Id echoed back, API-Version header, `messages[]` for errors.
This is our own open endpoint; it does not claim compatibility with any network's
checkout or token scheme.

Agent identity, strongest first:
  * Ed25519 request signature (same keys as x402, merchant yaml `x402.agents`);
    signs METHOD, path, created, nonce and `Content-Digest: sha-256=<b64>` of the body;
  * Bearer token from SAFEPAY_MCP_TOKENS;
  * anonymous, only if the merchant allows it (`acp.allow_anonymous`, default true).
Every session goes through the same mandates, risk scoring, intent store, ledger and events.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
from decimal import Decimal
from typing import Any
from collections.abc import Mapping

from .commerce import CheckoutError, Commerce

API_VERSION = "2026-12-01"
STATUS = {
    "ready_for_payment": "ready_for_payment",
    "pending_approval": "requires_approval",
    "complete_in_progress": "in_progress",
    "unknown": "in_progress",
    "awaiting_payment": "awaiting_payment",
    "authorized": "awaiting_payment",
    "completed": "completed",
    "refunded": "completed",
    "partially_refunded": "completed",
    "canceled": "canceled",
    "expired": "expired",
}
PREFIX = "cs_"


def minor(amount: str | Decimal) -> int:
    return int((Decimal(str(amount)) * 100).quantize(Decimal(1)))


def body_digest(body: bytes) -> str:
    return "sha-256=" + base64.b64encode(hashlib.sha256(body).digest()).decode()


class AcpError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message

    def as_dict(self) -> dict:
        return {"type": "error", "code": self.code, "message": self.message}


def authenticate(com: Commerce, method: str, path: str, headers: Mapping[str, str], body: bytes) -> str:
    """Return the agent identity or raise AcpError(401)."""
    from .mcp_server import parse_tokens
    from .x402 import verify_agent

    h = {k.lower(): v for k, v in headers.items()}
    if h.get("x-agent-key-id"):
        digest = body_digest(body)
        if body and h.get("content-digest") != digest:
            raise AcpError(400, "bad_digest", "Content-Digest does not match the body")
        chk = verify_agent(com, method, path, {**h, "x-payment": digest if body else ""})
        if not chk.ok:
            raise AcpError(401, "bad_signature", chk.error)
        return f"sig.{chk.agent}"
    auth = h.get("authorization", "")
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        for known, (_role, subject) in parse_tokens().items():
            if hmac.compare_digest(known, tok):
                return f"tok.{subject}"
        raise AcpError(401, "bad_token", "unknown bearer token")
    import os
    if not com.cfg.section("acp").get("allow_anonymous", True) or os.environ.get("SAFEPAY_PUBLIC_DEMO", "0") != "1":
        raise AcpError(401, "auth_required", "agent signature or bearer token required")
    return "anon"


class AcpService:
    def __init__(self, commerce: Commerce, mandate_id: str | None = None):
        self.c = commerce
        self.mandate_id = mandate_id

    # --- helpers ---------------------------------------------------------------
    def _order(self, session_id: str, agent: str) -> dict:
        oid = session_id[len(PREFIX):] if session_id.startswith(PREFIX) else ""
        o = self.c.store.get_order(oid) if oid else None
        if not o or not o["customer"].startswith(f"acp:{agent}:"):
            raise AcpError(404, "not_found", "checkout session not found")  # one agent never sees another's
        return o

    @staticmethod
    def _items(raw: Any) -> list[dict]:
        if not isinstance(raw, list) or not raw:
            raise AcpError(400, "invalid_items", "items must be a non-empty list of {id, quantity}")
        out = []
        for it in raw[:20]:
            if not isinstance(it, dict) or not it.get("id"):
                raise AcpError(400, "invalid_items", "each item needs an id")
            out.append({"sku": str(it["id"])[:64], "qty": int(it.get("quantity", 1))})
        return out

    def session(self, o: dict, messages: list[dict] | None = None) -> dict:
        cur = o["currency"]
        lines = [{"id": f"li_{i}", "item": {"id": c["sku"], "quantity": c["qty"]}, "title": c.get("title"),
                  "base_amount": minor(c.get("list_price") or c["price"]) * c["qty"],
                  "discount": (minor(c.get("list_price") or c["price"]) - minor(c["price"])) * c["qty"],
                  "subtotal": minor(c["price"]) * c["qty"], "tax": 0, "total": minor(c["price"]) * c["qty"]}
                 for i, c in enumerate(o["cart"])]
        total = minor(o["amount"])
        base_total = sum(x["base_amount"] for x in lines)
        extra = o.get("extra") or {}
        st = STATUS.get(o["status"], o["status"])
        s = {
            "id": PREFIX + o["order_id"],
            "status": st,
            "currency": cur.lower(),
            "line_items": lines,
            "totals": [{"type": "items_base_amount", "display_text": "Товары", "amount": base_total}]
            + ([{"type": "discount", "display_text": "Скидка по договорённости агентов", "amount": base_total - total}]
               if base_total != total else [])
            + [{"type": "total", "display_text": "Итого", "amount": total}],
            "buyer": {"email": extra.get("email")} if extra.get("email") else None,
            "payment_provider": {"provider": "yookassa",
                                 "supported_payment_methods": ["invoice", "card"],
                                 "note": "invoice = MCP ЮKassa create_invoice; card = payment with 54-FZ receipt"},
            "fulfillment": {"type": "digital_service"},
            "risk": {k: extra["risk"][k] for k in ("score", "level")} if extra.get("risk") else None,
            "messages": messages or [],
            "links": [{"type": "terms_of_use", "url": self.c.cfg.raw.get("terms_url", "")}]
            if self.c.cfg.raw.get("terms_url") else [],
        }
        if o.get("url") and st in ("awaiting_payment",):
            s["continue_url"] = o["url"]           # the buyer pays on the YooKassa page
            s["expires_at"] = o.get("expires_at")
        if st == "completed":
            s["order"] = {"id": o["order_id"], "checkout_session_id": s["id"], "payment_id": o.get("invoice_id")}
        if st == "requires_approval":
            s["messages"] = s["messages"] + [{"type": "info", "code": "owner_review",
                                              "content": "заказ ждёт подтверждения владельца магазина"}]
        return s

    # --- lifecycle ---------------------------------------------------------------
    def create(self, agent: str, body: dict, idem_key: str) -> dict:
        items = self._items(body.get("items"))
        email = str(((body.get("buyer") or {}).get("email")) or "")[:120] or None
        buyer = hashlib.sha256((email or idem_key).encode()).hexdigest()[:10]
        try:
            r = self.c.create_checkout(f"acp:{agent}:{buyer}"[:64], items,
                                       idempotency_key=f"acp:{agent}:{idem_key}"[:120],
                                       mandate_id=body.get("mandate_id") or self.mandate_id,
                                       quote=body.get("quote"), quote_buyer=agent)
        except CheckoutError as e:
            raise AcpError(400, "invalid_items", str(e)) from None
        o = self.c.store.get_order(r.data["order"]["order_id"])
        if email and not (o.get("extra") or {}).get("email"):
            o = self.c.store.update_order(o["order_id"], extra={**(o.get("extra") or {}), "email": email})
        self.c.store.audit("acp", "session.created", {"order_id": o["order_id"], "agent": agent})
        return self.session(o)

    def get(self, agent: str, session_id: str) -> dict:
        o = self._order(session_id, agent)
        if o["status"] in ("awaiting_payment", "authorized"):
            self.c.events.safe_poll(o)
            o = self.c.store.get_order(o["order_id"])
        return self.session(o)

    def update(self, agent: str, session_id: str, body: dict) -> dict:
        o = self._order(session_id, agent)
        if body.get("items") is not None:
            try:
                self.c.update_cart(o["order_id"], self._items(body["items"]))
            except CheckoutError as e:
                raise AcpError(409, "invalid_state", str(e)) from None
        email = ((body.get("buyer") or {}).get("email"))
        if email:
            o = self.c.store.get_order(o["order_id"])
            self.c.store.update_order(o["order_id"], extra={**(o.get("extra") or {}), "email": str(email)[:120]})
        return self.session(self.c.store.get_order(o["order_id"]))

    def complete(self, agent: str, session_id: str, body: dict) -> dict:
        o = self._order(session_id, agent)
        method = str(((body.get("payment_data") or {}).get("method")) or "invoice")
        if method not in ("invoice", "card"):
            raise AcpError(400, "unsupported_payment_method", "method must be invoice or card")
        email = ((body.get("buyer") or {}).get("email")) or (o.get("extra") or {}).get("email")
        if method == "card" and not email:
            raise AcpError(400, "buyer_email_required", "card payment needs buyer.email for the 54-FZ receipt")
        r = self.c.complete_checkout(o["order_id"], flow="rest_payment" if method == "card" else "invoice",
                                     customer_email=email if method == "card" else None)
        msgs = [] if r.ok else [{"type": "error" if r.status not in ("pending_approval",) else "info",
                                 "code": r.status, "content": r.message}]
        self.c.store.audit("acp", "session.complete", {"order_id": o["order_id"], "agent": agent,
                                                       "status": r.status, "method": method})
        return self.session(self.c.store.get_order(o["order_id"]), msgs)

    def cancel(self, agent: str, session_id: str) -> dict:
        o = self._order(session_id, agent)
        if o["status"] not in ("ready_for_payment", "pending_approval"):
            raise AcpError(409, "invalid_state", f"session is {STATUS.get(o['status'], o['status'])}; "
                                                 "paid or issued sessions are refunded via the owner")
        self.c.cancel(o["order_id"], f"acp:{agent}")
        return self.session(self.c.store.get_order(o["order_id"]))


def idempotent(store, merchant: str, agent: str, key: str | None, body: bytes, fn) -> tuple[int, dict]:
    """Same key + same body -> stored response; same key + different body -> 409."""
    if not key:
        raise AcpError(400, "idempotency_key_required", "Idempotency-Key header is required")
    if len(key) > 128:
        raise AcpError(400, "bad_idempotency_key", "Idempotency-Key too long")
    k = f"acp:{merchant}:{agent}:{key}"
    h = hashlib.sha256(body).hexdigest()
    prev = store.idem_get(k)
    if prev:
        if prev.get("hash") != h:
            raise AcpError(409, "idempotency_conflict", "Idempotency-Key reused with a different request body")
        return prev["status"], {**prev["body"], "_replayed": True}
    try:
        code, out = 200, fn()
    except AcpError as e:
        code, out = e.status, {"messages": [e.as_dict()]}
    store.idem_put(k, {"hash": h, "status": code, "body": out})
    return code, out


__all__ = ["AcpService", "AcpError", "authenticate", "idempotent", "body_digest", "minor", "API_VERSION"]


def negotiate(commerce, agent: str, body: dict) -> dict:
    """POST /acp/v1/{merchant}/negotiations: {"items": [...], "offer": {"amount": "10000.00"},
    "negotiation_id": "NG-..."} -> accepted (with a signed quote) | counter | closed."""
    from .negotiation import Negotiator
    items = AcpService._items(body.get("items"))
    offer = (body.get("offer") or {}).get("amount") if isinstance(body.get("offer"), dict) else body.get("offer")
    try:
        r = Negotiator(commerce).negotiate(agent, items, offer, body.get("negotiation_id"))
    except CheckoutError as e:
        raise AcpError(400, "invalid_request", str(e)) from None
    commerce.store.audit("acp", "negotiation.round", {"agent": agent, "negotiation_id": r.get("negotiation_id"),
                                                       "status": r.get("status")})
    return r
