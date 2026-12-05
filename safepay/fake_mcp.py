"""In-memory stand-in for the YooKassa MCP server.

Same tool names and argument shapes as the real server, so tests and the
offline eval exercise the exact code path used in live mode. Supports fault
injection (timeouts after a successful create) to test duplicate protection.
"""
from __future__ import annotations

import copy
import datetime as dt
import uuid
from typing import Any

from .mcp_client import MCPError

TOOLS = ["create_payment", "get_payment", "get_payments", "create_invoice",
         "get_invoice", "get_refunds", "get_refund"]


def _obj(props, required=None):
    return {"type": "object", "properties": {p: {} for p in props}, **({"required": required} if required else {})}


# Copied from the real server's tools/list (05.12.2026): property names and required fields.
SCHEMAS = {
    "create_payment": _obj(["amount", "description", "gateway_id"], ["amount"]),
    "get_payment": _obj(["id"], ["id"]),
    "get_payments": _obj(["created_at_gte", "created_at_lte", "limit", "next_cursor", "payment_method", "status"]),
    "create_invoice": _obj(["amount", "cart", "description", "expires_at", "gateway_id"], ["amount", "cart", "expires_at"]),
    "get_invoice": _obj(["id"], ["id"]),
    "get_refunds": _obj(["created_at_gte", "created_at_lte", "limit", "next_cursor", "payment_id", "status"]),
    "get_refund": _obj(["id"], ["id"]),
}


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class FakeYooKassaMCP:
    def __init__(self, require_receipt: bool = True):
        self.invoices: dict[str, dict] = {}
        self.payments: dict[str, dict] = {}
        self.refunds: dict[str, dict] = {}
        self.require_receipt = require_receipt
        self.fail_next: list[str] = []   # e.g. ["timeout_after_create"]
        self.calls: list[tuple[str, dict]] = []

    def list_tools(self) -> list[dict[str, Any]]:
        return [{"name": n, "inputSchema": SCHEMAS.get(n, {"type": "object", "properties": {}})} for n in TOOLS]

    # --- test helpers -------------------------------------------------
    def pay_invoice(self, invoice_id: str, method: str = "bank_card") -> dict:
        inv = self.invoices[invoice_id]
        pid = str(uuid.uuid4())
        pay = {"id": pid, "status": "succeeded", "paid": True, "amount": inv["amount"],
               "description": inv.get("description", ""), "created_at": _now(),
               "payment_method": {"type": method}, "invoice_id": invoice_id}
        self.payments[pid] = pay
        inv["status"] = "succeeded"
        inv["payment_id"] = pid
        return pay

    def add_refund(self, payment_id: str, value: str) -> dict:
        rid = str(uuid.uuid4())
        pay = self.payments[payment_id]
        r = {"id": rid, "payment_id": payment_id, "status": "succeeded",
             "amount": {"value": value, "currency": pay["amount"]["currency"]}, "created_at": _now()}
        self.refunds[rid] = r
        return r

    # --- MCP surface --------------------------------------------------
    def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((tool, copy.deepcopy(arguments)))
        fn = getattr(self, f"_t_{tool}", None)
        if fn is None:
            raise MCPError(f"unknown tool {tool}", code="invalid_request")
        out = fn(**arguments)
        if self.fail_next and tool.startswith("create_"):
            fault = self.fail_next.pop(0)
            if fault == "timeout_after_create":
                raise MCPError("transport error: ReadTimeout", transient=True)
        return copy.deepcopy(out)

    def _t_create_invoice(self, amount, cart, expires_at, description="", gateway_id=None):
        total = sum(float(i["price"]["value"]) * float(i["quantity"]) for i in cart)
        if abs(total - float(amount["value"])) > 0.001:
            raise MCPError("Cart total does not match amount", code="invalid_request")
        iid = f"in-{uuid.uuid4()}"
        inv = {"id": iid, "status": "pending", "amount": amount, "description": description,
               "url": f"https://yookassa.ru/my/i/{iid[3:15]}/a", "expires_at": expires_at,
               "created_at": _now(), "cart": cart}
        self.invoices[iid] = inv
        return {k: v for k, v in inv.items() if k != "cart"}

    def _t_get_invoice(self, id):
        if id not in self.invoices:
            raise MCPError("Invoice not found", code="not_found")
        inv = self.invoices[id]
        if inv["status"] == "pending" and inv["expires_at"] < _now():
            inv["status"] = "canceled"
        return {k: v for k, v in inv.items() if k != "cart"}

    def _t_create_payment(self, amount, description="", gateway_id=None):
        if self.require_receipt:
            raise MCPError("Receipt is missing or illegal", code="invalid_request")
        pid = str(uuid.uuid4())
        pay = {"id": pid, "status": "pending", "paid": False, "amount": amount,
               "description": description, "created_at": _now(),
               "confirmation": {"type": "redirect", "confirmation_url": f"https://yoomoney.ru/checkout/{pid}"}}
        self.payments[pid] = pay
        return pay

    def _t_get_payment(self, id):
        if id not in self.payments:
            raise MCPError("Payment not found", code="not_found")
        return self.payments[id]

    def _t_get_payments(self, limit=10, status=None, created_at_gte=None, created_at_lte=None,
                        payment_method=None, next_cursor=None):
        items = [p for p in self.payments.values()
                 if (status is None or p["status"] == status)
                 and (created_at_gte is None or p["created_at"] >= created_at_gte)
                 and (created_at_lte is None or p["created_at"] <= created_at_lte)]
        return {"items": items[:limit]}

    def _t_get_refunds(self, limit=10, payment_id=None, status=None, created_at_gte=None,
                       created_at_lte=None, next_cursor=None):
        items = [r for r in self.refunds.values()
                 if (payment_id is None or r["payment_id"] == payment_id)
                 and (status is None or r["status"] == status)]
        return {"items": items[:limit]}

    def _t_get_refund(self, id):
        if id not in self.refunds:
            raise MCPError("Refund not found", code="not_found")
        return self.refunds[id]
