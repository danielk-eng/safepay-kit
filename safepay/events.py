"""Event gateway: YooKassa state changes -> signed internal events -> ledger.

YooKassa webhooks cover only a few payment/refund events, are not signed, and
there are no invoice events; the MCP is pull-only. So the gateway polls
``get_invoice`` / ``get_payments``, turns every observed status change into an
internal event signed with HMAC-SHA256, de-duplicates by (object_id, status)
and only then applies it: checkout status, ledger entries, customer messages.

A sandbox source (``simulate_paid``) exists because invoices in the YooKassa
test shop can be created but not paid. Sandbox events are labelled
``source=sandbox`` and go through exactly the same path.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from typing import Any

from .mcp_client import MCPError, PaymentsBackend
from .store import Store

PAID = {"succeeded"}
DEAD = {"canceled", "expired"}


class EventGateway:
    def __init__(self, store: Store, mcp: PaymentsBackend, secret: str | bytes | None = None):
        self.store, self.mcp = store, mcp
        secret = secret or os.environ.get("SAFEPAY_EVENT_KEY") or os.environ.get("SAFEPAY_OWNER_KEY") or os.urandom(32)
        self._key = hashlib.sha256((secret if isinstance(secret, bytes) else secret.encode()) + b"|events").digest()
        self.handlers: list = []

    def __repr__(self) -> str:
        return "EventGateway(***)"

    def sign(self, body: dict) -> str:
        return hmac.new(self._key, json.dumps(body, sort_keys=True, ensure_ascii=False).encode(),
                        hashlib.sha256).hexdigest()

    def verify(self, event: dict) -> bool:
        body = json.loads(event["payload"]) if isinstance(event.get("payload"), str) else event["payload"]
        return hmac.compare_digest(self.sign(body), event["sig"])

    def emit(self, source: str, object_type: str, object_id: str, status: str, order_id: str | None,
             data: dict[str, Any] | None = None) -> bool:
        body = {"type": f"{object_type}.{status}", "object_id": object_id, "order_id": order_id,
                "source": source, "data": data or {}}
        fresh = self.store.add_event(source, object_type, object_id, status, order_id, body, self.sign(body))
        if fresh:
            for h in self.handlers:
                h(body)
        return fresh

    # --- pollers ----------------------------------------------------------
    def poll_rest_payment(self, order: dict) -> str | None:
        """Orders paid via REST create_payment: live -> MCP get_payment (MCP sees REST payments),
        mock -> the REST emulator."""
        from .approvals import rest_api
        mode, api = rest_api(self.store)
        if mode == "mock" and api is not None:
            p = api.get_payment(order["payment_id"] or order["invoice_id"])
        else:
            p = self.mcp.call("get_payment", {"id": order["payment_id"] or order["invoice_id"]})
        st = p.get("status")
        if st and st != "pending":
            self.emit("poll", "payment", p["id"], st, order["order_id"],
                      {"payment_id": p["id"], "amount": p.get("amount"),
                       "payment_method_id": (p.get("payment_method") or {}).get("id") if
                       (p.get("payment_method") or {}).get("saved") else None})
        return st

    def poll_invoice(self, order: dict) -> str | None:
        if order.get("flow") in ("rest_payment", "recurring"):
            return self.poll_rest_payment(order)
        if not order.get("invoice_id"):
            return None
        inv = self.mcp.call("get_invoice", {"id": order["invoice_id"]})
        st = inv.get("status")
        if st and st != "pending":
            pd = inv.get("payment_details") or {}
            pid = inv.get("payment_id") or (pd.get("id") if isinstance(pd, dict) else None)
            self.emit("poll", "invoice", order["invoice_id"], st, order["order_id"], {"payment_id": pid})
        return st

    def poll_payments(self, since_iso: str) -> list[dict]:
        items = self.mcp.call("get_payments", {"created_at_gte": since_iso, "limit": 100}).get("items", [])
        for p in items:
            order = None
            if p.get("invoice_id"):
                order = self.store.order_by_invoice(p["invoice_id"])
            self.emit("poll", "payment", p["id"], p.get("status", "?"), order["order_id"] if order else None,
                      {"amount": p.get("amount"), "description": p.get("description")})
        return items

    # --- webhooks (never trusted: allowlisted source + re-GET through MCP) -------------
    YOOKASSA_NETS = ("185.71.76.0/27", "185.71.77.0/27", "77.75.153.0/25", "77.75.156.11/32",
                     "77.75.156.35/32", "77.75.154.128/25", "2a02:5180::/32")

    @classmethod
    def ip_allowed(cls, ip: str) -> bool:
        import ipaddress
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return any(addr in ipaddress.ip_network(n) for n in cls.YOOKASSA_NETS)

    def _order_for_payment(self, p: dict) -> dict | None:
        inv = (p.get("invoice_details") or {}).get("id") or p.get("invoice_id")
        order = self.store.order_by_invoice(inv) if inv else None
        if order is None:
            import re
            m = re.search(r"SP-[0-9A-F]{6}", p.get("description") or "")
            order = self.store.get_order(m.group(0)) if m else None
        return order

    def handle_webhook(self, body: dict) -> dict:
        """YooKassa notification -> re-GET the object via MCP -> signed internal event.
        The body is only a hint: status and amount come from the re-GET."""
        obj = body.get("object") or {}
        event = str(body.get("event", ""))
        if not obj.get("id"):
            return {"accepted": False, "reason": "no object id"}
        if event.startswith("payment."):
            p = self.mcp.call("get_payment", {"id": obj["id"]})
            order = self._order_for_payment(p)
            fresh = self.emit("webhook", "payment", p["id"], p.get("status", "?"),
                              order["order_id"] if order else None,
                              {"amount": p.get("amount"), "payment_id": p["id"]})
            return {"accepted": True, "status": p.get("status"), "order_id": order and order["order_id"], "new": fresh}
        if event.startswith("refund."):
            r = self.mcp.call("get_refund", {"id": obj["id"]})
            fresh = self.emit("webhook", "refund", r["id"], r.get("status", "?"), None,
                              {"amount": r.get("amount"), "payment_id": r.get("payment_id")})
            return {"accepted": True, "status": r.get("status"), "new": fresh}
        return {"accepted": False, "reason": f"unsupported event {event[:40]}"}

    def simulate_paid(self, order: dict) -> bool:
        """Sandbox only: the test shop cannot pay invoices. REST-mock payments are confirmed in the
        emulator and then polled like real ones."""
        if order.get("flow") == "rest_payment":
            from .approvals import rest_api
            mode, api = rest_api(self.store)
            if mode == "mock" and api is not None:
                api.mock_transport.confirm(order["payment_id"])
                return self.poll_rest_payment(order) is not None
        return self.emit("sandbox", "invoice", order["invoice_id"], "succeeded", order["order_id"],
                         {"note": "sandbox: simulated payment.succeeded"})

    def safe_poll(self, order: dict) -> str | None:
        try:
            return self.poll_invoice(order)
        except MCPError:
            return None
