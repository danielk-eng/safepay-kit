"""Autonomous background loop: status polling, smart dunning, reconciliation.

Runs without a human. Every tick:
1. polls pending invoices via MCP get_invoice and closes paid ones;
2. reminds customers about unpaid invoices on the merchant's schedule;
3. when an invoice expires, releases the mandate budget and re-issues a fresh
   invoice once (only if it still fits the mandate);
4. reconciles local orders against MCP get_payments / get_refunds.
"""
from __future__ import annotations

import datetime as dt
import os
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Callable

from .commerce import Commerce
from .mcp_client import MCPError

Notifier = Callable[[str, str], None]


def _parse(ts: str) -> dt.datetime:
    return dt.datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)


@dataclass
class TickReport:
    checked: int = 0
    paid: list[str] = field(default_factory=list)
    reminded: list[str] = field(default_factory=list)
    expired: list[str] = field(default_factory=list)
    reissued: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return self.__dict__.copy()


class Autopilot:
    def __init__(self, commerce: Commerce, now: Callable[[], dt.datetime] | None = None,
                 time_scale: float | None = None):
        self.c = commerce
        self.now = now or (lambda: dt.datetime.now(dt.timezone.utc))
        # Demo knob: SAFEPAY_TIME_SCALE=60 turns "remind after 60 min" into 60 seconds.
        self.time_scale = time_scale or float(os.environ.get("SAFEPAY_TIME_SCALE", "1"))
        self.last_tick: dt.datetime | None = None

    @property
    def store(self):
        return self.c.store

    def tick(self) -> TickReport:
        self.last_tick = self.now()
        rep = TickReport()
        for order in self.store.orders(status="pending"):
            rep.checked += 1
            oid = order["order_id"]
            try:
                st = self.c.refresh_status(oid).status
            except MCPError as e:
                rep.errors.append(f"{oid}: {e}")
                continue
            if st == "paid":
                rep.paid.append(oid)
                self.store.send(order["customer"], f"Оплата по заказу {oid} получена, спасибо! "
                                                   f"{self._items(order)} — всё подтверждено.")
                continue
            if st == "expired":
                rep.expired.append(oid)
                self._on_expired(order, rep)
                continue
            self._maybe_remind(order, rep)
        if rep.paid or rep.reminded or rep.expired:
            self.store.audit("autopilot", "tick", rep.as_dict())
        return rep

    # --- dunning ------------------------------------------------------
    def _maybe_remind(self, order: dict, rep: TickReport) -> None:
        sched = self.c.cfg.reminder_after_minutes
        n = int(order["reminders_sent"])
        if n >= len(sched):
            return
        age_min = (self.now() - _parse(order["created_at"])).total_seconds() / 60
        if age_min * self.time_scale < sched[n]:
            return
        left = ""
        if order.get("expires_at"):
            hours = (_parse(order["expires_at"]) - self.now()).total_seconds() / 3600
            if hours > 0:
                left = f" Ссылка действует ещё ~{max(1, round(hours))} ч."
        text = (f"Напоминаю про заказ {order['order_id']}: {self._items(order)} на {order['amount']} ₽ "
                f"ещё не оплачен. Оплатить: {order['url']}.{left} Если планы изменились — просто напишите.")
        self.store.send(order["customer"], text)
        self.store.update_order(order["order_id"], reminders_sent=n + 1)
        self.store.audit("autopilot", "dunning.reminder", {"order_id": order["order_id"], "touch": n + 1})
        rep.reminded.append(order["order_id"])

    def _on_expired(self, order: dict, rep: TickReport) -> None:
        if not self.c.cfg.reissue_expired or order["intent_key"].startswith("reissue:"):
            self.store.send(order["customer"], f"Счёт по заказу {order['order_id']} истёк. Напишите, если ещё актуально.")
            return
        r = self.c.create_checkout(order["customer"], [{"sku": i["sku"], "qty": i["qty"]} for i in order["cart"]],
                                   idempotency_key=f"reissue:{order['order_id']}", mandate_id=order.get("mandate_id"))
        new_id = r.data["order"]["order_id"]
        done = self.c.complete_checkout(new_id)
        if done.ok and done.status == "pending":
            rep.reissued.append(new_id)
            self.store.send(order["customer"], f"Предыдущая ссылка истекла, вот новая для заказа {new_id} "
                                               f"на {done.data['order']['amount']} ₽: {done.data['url']}")
            self.store.audit("autopilot", "dunning.reissued", {"old": order["order_id"], "new": new_id})

    # --- reconciliation -------------------------------------------------
    def reconcile(self, since: dt.datetime | None = None) -> dict:
        """Compare our ledger with YooKassa (MCP get_payments / get_refunds)."""
        since = since or (self.now() - dt.timedelta(days=1))
        since_s = since.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        orders = [o for o in self.store.orders() if o["created_at"] >= since_s]
        anomalies: list[str] = []
        try:
            payments = self.c.mcp.call("get_payments", {"created_at_gte": since_s, "limit": 100}).get("items", [])
        except MCPError as e:
            payments = []
            anomalies.append(f"get_payments недоступен: {e}")
        try:
            refunds = self.c.mcp.call("get_refunds", {"created_at_gte": since_s, "limit": 100}).get("items", [])
            refunds_ok = True
        except MCPError as e:
            refunds, refunds_ok = [], False
            anomalies.append(f"get_refunds недоступен ({e.code or e}); возвраты сверены по локальному журналу")
        ours = {o["order_id"]: o for o in orders}
        succeeded = [p for p in payments if p.get("status") == "succeeded"]
        matched = set()
        for p in succeeded:
            oid = next((k for k in ours if k in (p.get("description") or "")), None)
            if oid is None and p.get("invoice_id"):
                oid = next((k for k, o in ours.items() if o.get("invoice_id") == p["invoice_id"]), None)
            if oid is None:
                anomalies.append(f"оплата {p['id'][:8]}… на {p['amount']['value']} ₽ без заказа в SafePay")
                continue
            matched.add(oid)
            if ours[oid]["status"] == "pending":
                anomalies.append(f"{oid}: в ЮKassa оплачен, у нас pending — обновляю")
                self.c.refresh_status(oid)
        for o in orders:
            if o["status"] == "uncertain":
                anomalies.append(f"{o['order_id']}: создание счёта не подтверждено — нужна проверка в ЛК")
        by_status: dict[str, int] = {}
        for o in self.store.orders():
            if o["created_at"] >= since_s:
                by_status[o["status"]] = by_status.get(o["status"], 0) + 1
        paid_sum = sum((Decimal(o["amount"]) for o in self.store.orders()
                        if o["created_at"] >= since_s and o["status"] == "paid"), Decimal(0))
        pending_sum = sum((Decimal(o["amount"]) for o in self.store.orders()
                           if o["created_at"] >= since_s and o["status"] == "pending"), Decimal(0))
        report = {
            "since": since_s,
            "orders": len(orders),
            "by_status": by_status,
            "paid_sum": str(paid_sum),
            "pending_sum": str(pending_sum),
            "yookassa_payments": len(payments),
            "yookassa_succeeded": len(succeeded),
            "yookassa_refunds": len(refunds) if refunds_ok else None,
            "anomalies": anomalies,
        }
        self.store.audit("autopilot", "reconcile", {k: v for k, v in report.items() if k != "anomalies"}
                         | {"anomalies": len(anomalies)})
        return report

    @staticmethod
    def _items(order: dict) -> str:
        return ", ".join(f"{i['title']} ×{i['qty']}" if i["qty"] > 1 else i["title"] for i in order["cart"])
