"""Approval gateway: the only component that can move money out, and the only
holder of the YooKassa REST secret.

The agent can only *propose* refund / capture / cancel (and out-of-mandate
checkouts). A proposal becomes an approval card; the owner decides on a
trusted surface; the gateway re-validates and executes through REST or tells
the owner what to do in the YooKassa dashboard when no secret is configured.

Run in-process (default) or as a separate service: ``uvicorn
safepay.approval_service:app`` with the secret only in *its* environment, and
``SAFEPAY_APPROVAL_URL`` + ``SAFEPAY_APPROVAL_TOKEN`` in the agent's.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import uuid
from decimal import Decimal
from typing import Protocol

import httpx

from .commerce import CheckoutError, Commerce, Result

MONEY_OUT = {"refund", "capture", "cancel", "payout"}


class Executor(Protocol):
    name: str
    def refund(self, order: dict, amount: str, key: str) -> dict: ...
    def capture(self, order: dict, amount: str, key: str) -> dict: ...
    def cancel(self, order: dict, key: str) -> dict: ...


class ManualExecutor:
    """No secret key: the owner performs the action in the YooKassa dashboard."""
    name = "manual"

    def refund(self, order: dict, amount: str, key: str) -> dict:
        return {"status": "waiting_manual",
                "instruction": f"Личный кабинет ЮKassa → Платежи → счёт {order.get('invoice_id')} → Вернуть {amount} ₽"}

    def capture(self, order: dict, amount: str, key: str) -> dict:
        return {"status": "waiting_manual", "instruction": f"ЛК ЮKassa → платёж {order.get('payment_id')} → Подтвердить"}

    def cancel(self, order: dict, key: str) -> dict:
        return {"status": "waiting_manual", "instruction": f"ЛК ЮKassa → платёж {order.get('payment_id')} → Отменить"}


class RestExecutor:
    """Executes approved actions through the YooKassa REST API with Idempotence-Key."""
    name = "rest"

    def __init__(self, api):
        self.api = api

    def __repr__(self) -> str:
        return "RestExecutor(***)"

    def _wrap(self, fn) -> dict:
        from .rest import RestError
        try:
            d = fn()
        except (RestError, httpx.HTTPError) as e:
            return {"status": "failed", "error": str(e)[:200]}
        ok = d.get("status") in ("succeeded", "pending", "canceled", "waiting_for_capture")
        return {"status": "executed" if ok else "failed", "yookassa_id": d.get("id"), "yookassa_status": d.get("status")}

    mock = None  # FakeYooKassaREST when SAFEPAY_REST_MODE=mock

    def _payment_id(self, order: dict) -> str | None:
        pid = order.get("payment_id")
        if self.mock is not None:
            # The emulator never saw payments made through MCP invoices (or sandbox events):
            # register them once so refunds/captures behave like the real API would.
            pid = pid or f"sandbox-{order.get('invoice_id') or order['order_id']}"
            self.mock.adopt(pid, order["amount"], order["currency"], order["order_id"])
        return pid

    def refund(self, order: dict, amount: str, key: str) -> dict:
        pid = self._payment_id(order)
        if not pid:
            return {"status": "failed", "error": "у заказа нет payment_id"}
        return self._wrap(lambda: self.api.refund(pid, {"value": amount, "currency": order["currency"]}, key))

    def capture(self, order: dict, amount: str, key: str) -> dict:
        pid = order.get("payment_id")
        return self._wrap(lambda: self.api.capture(pid, {"value": amount, "currency": order["currency"]}))

    def cancel(self, order: dict, key: str) -> dict:
        return self._wrap(lambda: self.api.cancel(order.get("payment_id")))


def rest_mode() -> str:
    """SAFEPAY_REST_MODE = live | mock | manual. Default: live with keys, otherwise mock."""
    mode = os.environ.get("SAFEPAY_REST_MODE", "").lower()
    has_keys = bool(os.environ.get("YOOKASSA_SHOP_ID") and os.environ.get("YOOKASSA_SECRET_KEY"))
    if mode == "live" and not has_keys:
        return "manual"
    return mode if mode in ("live", "mock", "manual") else ("live" if has_keys else "mock")


def rest_api(store=None):
    """The single place that reads the REST secret. Returns (mode, YooKassaREST | None)."""
    from .rest import YooKassaREST
    mode = rest_mode()
    if mode == "live":
        return mode, YooKassaREST(os.environ["YOOKASSA_SHOP_ID"], os.environ["YOOKASSA_SECRET_KEY"])
    if mode == "mock" and store is not None:
        from .rest_mock import FakeYooKassaREST
        t = FakeYooKassaREST(store)
        api = YooKassaREST("mock-shop", "mock-secret", base="https://api.yookassa.ru/v3", transport=t)
        api.mock_transport = t
        return mode, api
    return "manual", None


def executor_from_env(store=None) -> Executor:
    mode, api = rest_api(store)
    if api is None:
        return ManualExecutor()
    ex = RestExecutor(api)
    ex.name = f"rest-{mode}"
    if mode == "mock":
        ex.mock = api.mock_transport
    return ex


class RemoteExecutor:
    """Agent side when the approval service runs as a separate process: no secret here."""
    name = "remote"

    def __init__(self, url: str, token: str):
        self.url, self._token = url.rstrip("/"), token

    def __repr__(self) -> str:
        return f"RemoteExecutor({self.url})"

    def _call(self, action: str, payload: dict) -> dict:
        body = json.dumps({"action": action, **payload}, sort_keys=True, ensure_ascii=False)
        sig = hmac.new(self._token.encode(), body.encode(), hashlib.sha256).hexdigest()
        r = httpx.post(f"{self.url}/execute", content=body, timeout=30,
                       headers={"content-type": "application/json", "x-signature": sig})
        return r.json() if r.status_code < 500 else {"status": "failed", "error": f"HTTP {r.status_code}"}

    def refund(self, order, amount, key):
        return self._call("refund", {"order": order, "amount": amount, "key": key})

    def capture(self, order, amount, key):
        return self._call("capture", {"order": order, "amount": amount, "key": key})

    def cancel(self, order, key):
        return self._call("cancel", {"order": order, "key": key})


def default_executor(store=None) -> Executor:
    url, token = os.environ.get("SAFEPAY_APPROVAL_URL"), os.environ.get("SAFEPAY_APPROVAL_TOKEN")
    return RemoteExecutor(url, token) if url and token else executor_from_env(store)


class ApprovalGateway:
    def __init__(self, commerce: Commerce, executor: Executor | None = None):
        self.c = commerce
        self.executor = executor or default_executor(commerce.store)

    def propose(self, kind: str, order_id: str, amount: str, reason: str, recommendation: str = "approve",
                rationale: str = "", requested_by: str = "agent") -> dict:
        if kind not in MONEY_OUT | {"checkout"}:
            raise CheckoutError(f"неизвестное действие {kind}")
        for ap in self.c.store.approvals("pending"):
            if ap["kind"] == kind and ap["order_id"] == order_id:
                return ap
        ap = self.c.store.add_approval(kind, order_id, amount, reason[:500], recommendation, rationale[:600],
                                       requested_by)
        self.c.store.audit(requested_by, f"{kind}.proposed", {"approval_id": ap["approval_id"], "order_id": order_id,
                                                              "amount": amount, "recommendation": recommendation})
        return ap

    def refunded_so_far(self, order: dict) -> Decimal:
        """Max of the local ledger and YooKassa (refunds made in the dashboard count too)."""
        local = sum((Decimal(e["amount"]) for e in self.c.store.ledger(order_id=order["order_id"])
                     if e["type"] == "refund"), Decimal(0))
        remote = Decimal(0)
        if order.get("payment_id"):
            try:
                items = self.c.mcp.call("get_refunds", {"payment_id": order["payment_id"]}).get("items", [])
                remote = sum((Decimal(r["amount"]["value"]) for r in items
                              if r.get("status") in ("succeeded", "pending")), Decimal(0))
            except Exception:  # test shop: get_refunds is forbidden; the ledger is the source of truth
                pass
        return max(local, remote)

    def decide(self, approval_id: str, approve: bool, owner: str, amount: str | None = None) -> Result:
        """Owner's one-click decision. The only path that moves money out."""
        ap = self.c.store.get_approval(approval_id)
        if not ap or ap["status"] != "pending":
            return Result(False, "invalid", "заявка не найдена или уже обработана")
        if not self.c.store.cas_approval(approval_id, "pending", "approved" if approve else "rejected", owner):
            return Result(False, "invalid", "заявка уже обработана")
        self.c.store.audit(owner, f"{ap['kind']}.{'approved' if approve else 'rejected'}",
                           {"approval_id": approval_id})
        if ap["kind"] == "payout":
            if not approve:
                return Result(True, "rejected", "выплата отклонена владельцем")
            from .payouts import PayoutDesk
            rec = PayoutDesk(self.c).execute(ap, owner)
            self.c.store.set_approval(approval_id, rec["status"], owner)
            return Result(rec["status"] != "failed", rec["status"], "выплата исполнена" if rec["status"] != "failed"
                          else f"выплата не прошла: {rec.get('error')}", rec)
        order = self.c.store.get_order(ap["order_id"])
        if ap["kind"] == "checkout":
            if not approve:
                if order["status"] in ("pending_approval", "ready_for_payment"):
                    self.c.cancel(order["order_id"], owner)
                return Result(True, "rejected", "заказ отклонён владельцем")
            if order["status"] == "pending_approval":
                self.c.store.cas_status(order["order_id"], "pending_approval", "ready_for_payment")
            return self.c.complete_checkout(ap["order_id"], owner_approved=True)
        if not approve:
            return Result(True, "rejected", "отклонено владельцем")
        key = f"{ap['kind']}-{approval_id}-{uuid.uuid5(uuid.NAMESPACE_OID, approval_id).hex[:12]}"
        if ap["kind"] == "refund":
            final = Decimal(amount or ap["amount"])
            remaining = Decimal(order["amount"]) - self.refunded_so_far(order)  # re-validate right before money moves
            if order["status"] not in ("completed", "partially_refunded") or final <= 0 or final > remaining:
                self.c.store.set_approval(approval_id, "failed", owner)
                return Result(False, "failed", f"к возврату доступно {remaining} ₽")
            res = self.executor.refund(order, str(final.quantize(Decimal("0.01"))), key)
            if res["status"] in ("executed", "waiting_manual"):
                self.c.store.post(order["order_id"], "refund", str(final), order.get("mandate_id"), ref=approval_id)
                new = "refunded" if final >= remaining else "partially_refunded"
                self.c.store.cas_status(order["order_id"], order["status"], new)
                self.c.events.emit("gateway", "refund", approval_id, res["status"], order["order_id"],
                                   {"amount": str(final), "executor": self.executor.name})
                self.c.store.send(order["customer"], f"Возврат {final} ₽ по заказу {order['order_id']} одобрен."
                                  + (" Деньги придут в течение нескольких дней." if res["status"] == "executed" else ""))
        elif ap["kind"] == "capture":
            res = self.executor.capture(order, amount or ap["amount"], key)
            if res["status"] == "executed":
                self.c.refresh_status(order["order_id"])
        else:
            res = self.executor.cancel(order, key)
            if res["status"] == "executed":
                self.c.refresh_status(order["order_id"])
        self.c.store.set_approval(approval_id, res["status"], owner)
        self.c.store.audit("gateway", f"{ap['kind']}.executed", {"approval_id": approval_id,
                                                                 "executor": self.executor.name, **res})
        return Result(res["status"] != "failed", res["status"], "решение исполнено", res)
