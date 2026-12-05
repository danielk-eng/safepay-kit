"""x402-style "pay per request" adapter with fiat settlement through YooKassa.

Coinbase x402 revives HTTP 402 for machine payments in stablecoins. Here the
same handshake settles in rubles through a YooKassa invoice, and the paying
agent must prove who it is (G9):

1. GET /x402/{merchant}/{sku} signed by the agent  -> 402 + payment requirements
   (order id, amount, invoice URL from MCP create_invoice)
2. the invoice is paid on the YooKassa page (sandbox: owner simulates payment.succeeded)
3. same GET with X-PAYMENT: <order_id>             -> 200 + resource once the
   event gateway has marked the order completed, 402 otherwise.

Agent signature headers (Ed25519, like HTTP Message Signatures / Web Bot Auth):
    X-Agent-Key-Id:  key id from the merchant allowlist (merchant yaml: x402.agents)
    X-Agent-Created: unix seconds; rejected outside ±max_skew_seconds
    X-Agent-Nonce:   random, single use (stored in the nonces table)
    X-Agent-Signature: base64url Ed25519 over "METHOD\\nPATH\\nCREATED\\nNONCE\\nX-PAYMENT"
The verified key id becomes the client identity, so one agent cannot settle
another agent's invoice. Repeated 402s for the same agent and SKU reuse the
same invoice (idempotent).
"""
from __future__ import annotations

import base64
import hashlib
import time
from dataclasses import dataclass
from typing import Any
from collections.abc import Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from .commerce import Commerce

SCHEME = "yookassa-invoice"


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def signing_string(method: str, path: str, created: str, nonce: str, payment: str = "") -> bytes:
    return f"{method.upper()}\n{path}\n{created}\n{nonce}\n{payment}".encode()


def sign_request(private_key: Ed25519PrivateKey, key_id: str, method: str, path: str, payment: str = "",
                 created: int | None = None, nonce: str | None = None) -> dict[str, str]:
    """Client helper for external agents."""
    import os
    created_s = str(int(created if created is not None else time.time()))
    nonce = nonce or os.urandom(12).hex()
    sig = private_key.sign(signing_string(method, path, created_s, nonce, payment))
    h = {"X-Agent-Key-Id": key_id, "X-Agent-Created": created_s, "X-Agent-Nonce": nonce,
         "X-Agent-Signature": _b64e(sig)}
    if payment:
        h["X-PAYMENT"] = payment
    return h


@dataclass
class AgentCheck:
    ok: bool
    agent: str | None = None
    error: str = ""


def agent_keys(com: Commerce) -> dict[str, str]:
    """Allowlisted agent keys: the merchant YAML plus keys the owner registered at runtime (kv)."""
    keys = dict(((com.cfg.x402 or {}).get("agents")) or {})
    for k, v in com.store.kv_prefix("x402:agentkey:").items():
        keys.setdefault(k.split(":", 2)[2], v["pub"])
    return keys


def register_agent(com: Commerce, kid: str, pub: str, actor: str = "owner") -> dict:
    """Owner registers a buyer agent's public key (Ed25519, raw 32 bytes, base64url) under a key id."""
    import re
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", kid or ""):
        raise ValueError("key id: 1-40 символов [A-Za-z0-9._-]")
    try:
        Ed25519PublicKey.from_public_bytes(_b64d(pub))
    except Exception:
        raise ValueError("pub: нужен публичный ключ Ed25519 (32 байта, base64url)") from None
    existing = agent_keys(com).get(kid)
    if existing and existing != pub:
        raise ValueError("этот key id уже занят другим ключом")
    com.store.kv_put(f"x402:agentkey:{kid}", {"pub": pub})
    com.store.audit(actor, "x402.agent_registered", {"agent": kid})
    from .kya import fingerprint
    return {"kid": kid, "fp": fingerprint(pub)}


def _kya_failed(com, kid, pub, why):
    try:
        from .kya import registry
        registry().failed(com, kid, pub, why)
    except Exception:
        pass


def verify_agent(com: Commerce, method: str, path: str, headers: Mapping[str, str],
                 now: float | None = None) -> AgentCheck:
    conf = com.cfg.x402 or {}
    agents: dict = agent_keys(com)
    kid = headers.get("x-agent-key-id")
    if not kid:
        if conf.get("require_signature", bool(agents)):
            return AgentCheck(False, error="agent signature required (X-Agent-Key-Id / X-Agent-Signature)")
        return AgentCheck(True, None)
    pub = agents.get(kid)
    if not pub:
        return AgentCheck(False, error="unknown agent key id")
    created, nonce, sig = headers.get("x-agent-created", ""), headers.get("x-agent-nonce", ""), \
        headers.get("x-agent-signature", "")
    if not (created.isdigit() and nonce and sig and len(nonce) <= 64):
        return AgentCheck(False, error="incomplete signature headers")
    skew = int(conf.get("max_skew_seconds", 300))
    if abs((now or time.time()) - int(created)) > skew:
        return AgentCheck(False, error="signature expired")
    try:
        Ed25519PublicKey.from_public_bytes(_b64d(pub)).verify(
            _b64d(sig), signing_string(method, path, created, nonce, headers.get("x-payment", "")))
    except (InvalidSignature, ValueError):
        _kya_failed(com, kid, pub, "bad signature")
        return AgentCheck(False, error="bad signature")
    if not com.store.use_nonce(f"x402:{kid}:{nonce}"):  # replay protection, after the signature is valid
        _kya_failed(com, kid, pub, "replay")
        return AgentCheck(False, error="nonce already used")
    from .kya import registry
    ok, why = registry().admit(com, kid, pub)     # Know Your Agent: one identity across all businesses
    if not ok:
        com.store.audit("kya", "agent.refused", {"agent": kid, "why": why})
        return AgentCheck(False, error=why)
    com.store.audit("x402", "agent.verified", {"agent": kid})
    return AgentCheck(True, kid)


def _key(client: str, sku: str) -> str:
    return "x402:" + hashlib.sha256(f"{client}|{sku}".encode()).hexdigest()[:24]


def requirements(com: Commerce, client: str, sku: str, mandate_id: str | None) -> dict[str, Any]:
    r = com.create_checkout(f"x402:{client}"[:64], [{"sku": sku, "qty": 1}], idempotency_key=_key(client, sku),
                            mandate_id=mandate_id)
    order = r.data["order"]
    oid = order["order_id"]
    status = order["status"]
    if status in ("ready_for_payment", "pending_approval"):
        done = com.complete_checkout(oid)
        status = done.status
        order = done.data.get("order") or order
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
            "payer": client,
            "orderId": oid,
            "paymentUrl": order.get("url"),
            "expiresAt": order.get("expires_at"),
            "status": status,
        }],
    }


def settle(com: Commerce, client: str, sku: str, payment_header: str) -> tuple[bool, dict]:
    order = com.store.get_order(payment_header.strip())
    if not order or order["intent_key"] != _key(client, sku):
        return False, {"error": "unknown payment reference"}
    if order["status"] == "awaiting_payment":
        com.events.safe_poll(order)
        order = com.store.get_order(order["order_id"])
    if order["status"] != "completed":
        return False, {"error": "invoice not paid yet", "status": order["status"], "paymentUrl": order.get("url")}
    com.store.audit("x402", "settled", {"order_id": order["order_id"], "sku": sku, "agent": client})
    receipt = {"orderId": order["order_id"], "amount": order["amount"], "currency": order["currency"],
               "invoiceId": order.get("invoice_id"), "scheme": SCHEME, "payer": client}
    return True, receipt
