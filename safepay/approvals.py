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
    secret = os.environ.get("YOOKASSA_SECRET_KEY") or ""
    has_keys = bool(os.environ.get("YOOKASSA_SHOP_ID") and secret
                    and secret != os.environ.get("YOOKASSA_MCP_TOKEN")      # MCP token != REST key, never reused
                    and secret.startswith(("test_", "live_")))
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

    def refund_position(self, order: dict) -> tuple[Decimal, bool, dict]:
        """Refunded amount de-duplicated by YooKassa refund id. (amount, reliable, detail)

        Local ledger entries carry the refund id as `ref` once a refund is confirmed.
        Remote refunds (MCP get_refunds) are counted once each; a local entry is added
        only if its id is not among them. If the remote list is available and a local
        entry cannot be matched to it, the two sources cannot be reconciled safely ->
        reliable=False and the caller must route to manual review (never max())."""
        local = [(e["ref"] or "", Decimal(e["amount"])) for e in self.c.store.ledger(order_id=order["order_id"])
                 if e["type"] == "refund"]
        remote: list[tuple[str, Decimal]] | None = None
        pid = order.get("payment_id")
        if pid:
            try:
                items = self.c.mcp.call("get_refunds", {"payment_id": pid, "limit": 100}).get("items", [])
                remote = [(r["id"], Decimal(r["amount"]["value"])) for r in items
                          if r.get("status") in ("succeeded", "pending")]
            except Exception:  # test shop: get_refunds is forbidden; the ledger is the source of truth
                remote = None
        if not remote:
            return sum((a for _, a in local), Decimal(0)), True, {"source": "ledger", "local": len(local)}
        ids = {rid for rid, _ in remote}
        unmatched = [(ref, a) for ref, a in local if ref not in ids]
        total = sum((a for _, a in remote), Decimal(0)) + sum((a for _, a in unmatched), Decimal(0))
        return total, not unmatched, {"source": "ledger+yookassa", "remote": len(remote), "local": len(local),
                                      "unmatched_local": [r for r, _ in unmatched]}

    def refunded_so_far(self, order: dict) -> Decimal:
        return self.refund_position(order)[0]

    def refunds_in_flight(self, order: dict, exclude: str | None = None) -> Decimal:
        """Approved refunds not yet verified still reserve the amount (no double approvals)."""
        return sum((Decimal(a["amount"]) for a in self.c.store.approvals()
                    if a["kind"] == "refund" and a["order_id"] == order["order_id"] and a["approval_id"] != exclude
                    and a["status"] in ("waiting_manual_execution", "verification_pending")), Decimal(0))

    def confirm_manual(self, approval_id: str, owner: str, refund_id: str | None = None) -> Result:
        """Owner says the manual refund was done in the YooKassa dashboard. The ledger is written
        only after verification: by get_refunds when available, else by the owner's explicit
        confirmation with the YooKassa refund id (recorded as such)."""
        ap = self.c.store.get_approval(approval_id)
        if not ap or ap["kind"] != "refund" or ap["status"] not in ("waiting_manual_execution",
                                                                   "verification_pending"):
            return Result(False, "invalid", "нет возврата, ожидающего ручного исполнения")
        order = self.c.store.get_order(ap["order_id"])
        amount = Decimal(ap["amount"])
        found, verified_by = None, None
        if order.get("payment_id"):
            try:
                items = self.c.mcp.call("get_refunds", {"payment_id": order["payment_id"], "limit": 100}).get("items", [])
                booked = {e["ref"] for e in self.c.store.ledger(order_id=order["order_id"]) if e["type"] == "refund"}
                for r in items:
                    if r.get("status") == "succeeded" and Decimal(r["amount"]["value"]) == amount \
                            and r["id"] not in booked and (not refund_id or r["id"] == refund_id):
                        found, verified_by = r["id"], "get_refunds"
                        break
            except Exception:
                pass
        if not found and refund_id:
            found, verified_by = refund_id.strip()[:64], "owner_confirmation"
        if not found:
            self.c.store.set_approval(approval_id, "verification_pending", owner)
            return Result(False, "verification_pending",
                          "возврат пока не виден в ЮKassa; укажите id возврата из личного кабинета для подтверждения")
        return self._book_refund(ap, order, amount, found, verified_by, owner)

    def _book_refund(self, ap: dict, order: dict, amount: Decimal, refund_id: str, verified_by: str,
                     owner: str) -> Result:
        self.c.store.post(order["order_id"], "refund", str(amount), order.get("mandate_id"), ref=refund_id)
        total = self.refunded_so_far(order)
        new = "refunded" if total >= Decimal(order["amount"]) else "partially_refunded"
        if order["status"] in ("completed", "partially_refunded"):
            self.c.store.cas_status(order["order_id"], order["status"], new)
        self.c.store.set_approval(ap["approval_id"], "verified" if verified_by != "rest" else "executed", owner)
        self.c.store.set_approval_detail(ap["approval_id"], {"refund_id": refund_id, "verified_by": verified_by})
        self.c.events.emit("gateway", "refund", refund_id, "succeeded", order["order_id"],
                           {"amount": str(amount), "verified_by": verified_by, "approval_id": ap["approval_id"]})
        self.c.store.audit("gateway", "refund.booked", {"approval_id": ap["approval_id"], "refund_id": refund_id,
                                                        "amount": str(amount), "verified_by": verified_by})
        self.c.store.send(order["customer"], f"Возврат {amount} ₽ по заказу {order['order_id']} оформлен. "
                                             "Деньги придут в течение нескольких дней.")
        return Result(True, "executed" if verified_by == "rest" else "verified", "возврат проведён",
                      {"refund_id": refund_id, "verified_by": verified_by})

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
            expect = {"cart_hash": ap.get("cart_hash"), "amount": ap["amount"], "currency": ap.get("currency")}
            if not ap.get("cart_hash") or ap["cart_hash"] != order["cart_hash"] or ap["amount"] != order["amount"] \
                    or (ap.get("currency") or order["currency"]) != order["currency"]:
                self.c.store.set_approval(approval_id, "stale", owner)
                self.c.store.audit("guard", "checkout.approval_mismatch", {"approval_id": approval_id,
                                                                          "order_id": order["order_id"]})
                return Result(False, "stale", "заказ изменился после создания заявки — одобрение не применено")
            if order["status"] == "pending_approval":
                self.c.store.cas_status(order["order_id"], "pending_approval", "ready_for_payment")
            return self.c.complete_checkout(ap["order_id"], owner_approved=True, expect=expect)
        if not approve:
            return Result(True, "rejected", "отклонено владельцем")
        key = f"{ap['kind']}-{approval_id}-{uuid.uuid5(uuid.NAMESPACE_OID, approval_id).hex[:12]}"
        if ap["kind"] == "refund":
            final = Decimal(amount or ap["amount"])
            refunded, reliable, detail = self.refund_position(order)  # re-validate right before money moves
            if not reliable:
                self.c.store.set_approval(approval_id, "manual_review", owner)
                self.c.store.set_approval_detail(approval_id, detail)
                return Result(False, "manual_review", "возвраты в учёте и в ЮKassa не сводятся однозначно — "
                                                      "нужна ручная сверка перед новым возвратом", detail)
            remaining = Decimal(order["amount"]) - refunded - self.refunds_in_flight(order, exclude=approval_id)
            if order["status"] not in ("completed", "partially_refunded") or final <= 0 or final > remaining:
                self.c.store.set_approval(approval_id, "failed", owner)
                return Result(False, "failed", f"к возврату доступно {remaining} ₽")
            if final != Decimal(ap["amount"]):
                self.c.store.db.execute("UPDATE approvals SET amount=? WHERE approval_id=?",
                                        (str(final.quantize(Decimal("0.01"))), approval_id))
                ap = self.c.store.get_approval(approval_id)
            res = self.executor.refund(order, str(final.quantize(Decimal("0.01"))), key)
            if res["status"] == "executed" and res.get("yookassa_id"):
                out = self._book_refund(ap, order, final, res["yookassa_id"], "rest", owner)
                return Result(True, "executed", "возврат исполнен через REST", {**res, **out.data})
            if res["status"] == "waiting_manual":
                # nothing is booked yet: the ledger changes only after the refund is verified
                self.c.store.set_approval(approval_id, "waiting_manual_execution", owner)
                self.c.store.set_approval_detail(approval_id, {"instruction": res.get("instruction")})
                self.c.store.audit("gateway", "refund.waiting_manual_execution", {"approval_id": approval_id,
                                                                                  "amount": str(final)})
                return Result(True, "waiting_manual_execution",
                              "одобрено; выполните возврат в личном кабинете ЮKassa и подтвердите", res)
            self.c.store.set_approval(approval_id, "failed", owner)
            self.c.store.audit("gateway", "refund.failed", {"approval_id": approval_id, **res})
            return Result(False, "failed", "возврат не прошёл", res)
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
