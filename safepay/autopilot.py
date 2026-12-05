"""Autonomous loop: event polling, smart dunning, reissue, ledger reconciliation.

Every tick, without a human:
1. polls awaiting invoices through the event gateway (MCP get_invoice);
2. reminds customers about unpaid invoices on the merchant's schedule;
3. re-issues an expired invoice once, if it still fits the mandate;
4. ``reconcile()`` compares the local ledger with YooKassa (get_payments / get_refunds).
"""
from __future__ import annotations

import datetime as dt
import os
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Callable

from .commerce import Commerce
from .mcp_client import MCPError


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
    proactive: list[dict] = field(default_factory=list)
    usage: list[dict] = field(default_factory=list)
    ms: dict = field(default_factory=dict)          # where the pass spent its time: poll / proactive / usage

    def as_dict(self) -> dict:
        return self.__dict__.copy()


class Autopilot:
    def __init__(self, commerce: Commerce, now: Callable[[], dt.datetime] | None = None,
                 time_scale: float | None = None, llm=None, smart: bool | None = None):
        self.c = commerce
        self.llm = llm
        self.smart = commerce.cfg.section("dunning").get("smart", True) if smart is None else smart
        self.now = now or (lambda: dt.datetime.now(dt.timezone.utc))
        # Demo knob: SAFEPAY_TIME_SCALE=60 turns "remind after 60 min" into 60 seconds.
        self.time_scale = time_scale or float(os.environ.get("SAFEPAY_TIME_SCALE", "1"))
        self.last_tick: dt.datetime | None = None
        self.last_report: TickReport | None = None
        self._polled: dict[str, float] = {}     # order_id -> monotonic time of the last invoice poll
        self.mandate_provider = None   # set by the Kit: returns the standing mandate the agent works under

    @property
    def store(self):
        return self.c.store

    def tick(self, budget_s: float | None = None) -> TickReport:
        """One pass. With ``budget_s`` (console polling on serverless) invoice polls stop once the time is up;
        the least recently polled orders go first, so new invoices are seen at once and old ones in turn."""
        self.last_tick = self.now()
        t0 = time.monotonic()
        rep = TickReport()
        for order in self.store.orders(status="authorized"):
            self.c.events.safe_poll(order)
        waiting = self.store.orders(status="awaiting_payment")
        if budget_s is not None:        # owner-released test invoices cannot be paid: not worth a poll per console refresh
            waiting = [o for o in waiting if not (o.get("extra") or {}).get("cap_released")]
        waiting.sort(key=lambda o: self._polled.get(o["order_id"], 0.0))
        for order in waiting:
            if budget_s is not None and time.monotonic() - t0 > budget_s:
                break
            rep.checked += 1
            oid = order["order_id"]
            self._polled[oid] = time.monotonic()
            try:
                self.c.events.poll_invoice(order)
            except MCPError as e:
                rep.errors.append(f"{oid}: {e}")
                continue
            st = self.store.get_order(oid)["status"]
            if st == "completed":
                rep.paid.append(oid)
                continue
            if st == "expired":
                rep.expired.append(oid)
                self._reissue(order, rep)
                continue
            self._maybe_remind(order, rep)
        rep.ms["poll"] = int((time.monotonic() - t0) * 1000)
        self._thank_paid(rep)
        t1 = time.monotonic()
        try:
            from .proactive import Proactive
            mid = self.mandate_provider() if self.mandate_provider else None
            pro = Proactive(self.c, now=self.now, time_scale=self.time_scale, mandate_id=mid)
            rep.proactive = [{k: a.get(k) for k in ("what", "order_id", "customer", "mandate_id")}
                             for a in pro.run()["actions"]]
        except Exception as e:  # proactive must never break dunning
            rep.errors.append(f"proactive: {e}")
        rep.ms["proactive"] = int((time.monotonic() - t1) * 1000)
        t2 = time.monotonic()
        try:
            if self.c.cfg.section("usage").get("meters"):
                from .metering import Metering
                rep.usage = Metering(self.c, now=self.now).tick(mid)
        except Exception as e:  # usage billing must never break dunning
            rep.errors.append(f"usage: {e}")
        rep.ms["usage"] = int((time.monotonic() - t2) * 1000)
        self.last_report = rep
        if rep.paid or rep.reminded or rep.expired or rep.proactive or rep.usage:
            self.store.audit("autopilot", "tick", rep.as_dict())
        return rep

    def _thank_paid(self, rep: TickReport) -> None:
        """Close the loop for orders completed by any event source (poll, sandbox, webhook)."""
        for o in self.store.orders(status="completed"):
            marker = f"Оплата по заказу {o['order_id']} получена"
            if not any(m["text"].startswith(marker) for m in self.store.outbox(o["customer"])):
                self.store.send(o["customer"], f"{marker}, спасибо! {self._items(o)} — всё подтверждено.")
                if o["order_id"] not in rep.paid:
                    rep.paid.append(o["order_id"])

    # --- dunning --------------------------------------------------------
    def _maybe_remind(self, order: dict, rep: TickReport) -> None:
        from .ab import assign
        arm = assign(self.store, order, self.c.cfg)       # live A/B: sticky, deterministic arm per order
        if arm is not None:
            order = self.store.get_order(order["order_id"])
        if (arm == "smart") or (arm is None and self.smart):
            return self._smart_remind(order, rep)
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

    def _smart_remind(self, order: dict, rep: TickReport) -> None:
        from .dunning import SmartDunning
        planner = SmartDunning(self.c, self.llm)
        now = self.now()
        d = planner.decide(order, now, self.time_scale)
        if d.action != "send":
            return
        n = int(order["reminders_sent"])
        extra = dict(order.get("extra") or {})
        extra["dunning"] = (extra.get("dunning") or []) + [{"at": now.strftime("%Y-%m-%dT%H:%M:%S"),
                                                           "channel": d.channel, "why": d.why, "tone": d.tone,
                                                           "channel_why": d.channel_why, "rules": d.rules}]
        prefix = "" if d.channel == "chat" else f"[{d.channel}] "
        self.store.send(order["customer"], prefix + d.text)
        self.store.update_order(order["order_id"], reminders_sent=n + 1, extra=extra)
        self.store.audit("autopilot", "dunning.reminder", {"order_id": order["order_id"], "touch": n + 1,
                                                           "channel": d.channel, "why": d.why})
        rep.reminded.append(order["order_id"])

    def _reissue(self, order: dict, rep: TickReport) -> None:
        if not self.c.cfg.reissue_expired or order["intent_key"].startswith("reissue:"):
            self.store.send(order["customer"], f"Счёт по заказу {order['order_id']} истёк. Напишите, если ещё актуально.")
            return
        r = self.c.create_checkout(order["customer"], [{"sku": i["sku"], "qty": i["qty"]} for i in order["cart"]],
                                   idempotency_key=f"reissue:{order['order_id']}", mandate_id=order.get("mandate_id"))
        new_id = r.data["order"]["order_id"]
        done = self.c.complete_checkout(new_id)
        if done.ok and done.status == "awaiting_payment":
            rep.reissued.append(new_id)
            self.store.send(order["customer"], f"Предыдущая ссылка истекла, вот новая для заказа {new_id} "
                                               f"на {done.data['order']['amount']} ₽: {done.data['url']}")
            self.store.audit("autopilot", "dunning.reissued", {"old": order["order_id"], "new": new_id})

    # --- reconciliation (G8) ----------------------------------------------
    def reconcile(self, since: dt.datetime | None = None) -> dict:
        """Ledger vs checkouts vs YooKassa (MCP get_payments / get_refunds)."""
        since = since or (self.now() - dt.timedelta(days=1))
        since_s = since.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        orders = [o for o in self.store.orders() if o["created_at"] >= since_s]
        anomalies: list[str] = []
        try:
            payments = self.c.events.poll_payments(since_s)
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
        for p in (p for p in payments if p.get("status") == "succeeded"):
            oid = next((k for k in ours if k in (p.get("description") or "")), None)
            if oid is None and p.get("invoice_id"):
                oid = next((k for k, o in ours.items() if o.get("invoice_id") == p["invoice_id"]), None)
            if oid is None:
                anomalies.append(f"оплата {p['id'][:8]}… на {p['amount']['value']} ₽ без заказа в SafePay")
            elif ours[oid]["status"] == "awaiting_payment":
                anomalies.append(f"{oid}: в ЮKassa оплачен, у нас ожидает — обновляю")
                self.c.events.poll_invoice(ours[oid])
        # ledger consistency: every issued invoice has a reserve; every completed one a capture
        for o in orders:
            types = {e["type"] for e in self.store.ledger(order_id=o["order_id"])}
            if o["status"] in ("awaiting_payment", "completed", "expired") and "reserve" not in types:
                anomalies.append(f"{o['order_id']}: нет проводки reserve")
            if o["status"] == "completed" and "capture" not in types:
                anomalies.append(f"{o['order_id']}: оплачен, но нет проводки capture")
            if o["status"] == "unknown":
                anomalies.append(f"{o['order_id']}: создание счёта не подтверждено — нужна проверка в ЛК")
        orders = [o for o in self.store.orders() if o["created_at"] >= since_s]
        by_status: dict[str, int] = {}
        for o in orders:
            by_status[o["status"]] = by_status.get(o["status"], 0) + 1
        def total(st):
            return str(sum((Decimal(o["amount"]) for o in orders if o["status"] == st), Decimal(0)))
        sandbox = sum(1 for e in self.store.events(500) if e["source"] == "sandbox")
        report = {"since": since_s, "orders": len(orders), "by_status": by_status,
                  "paid_sum": total("completed"), "pending_sum": total("awaiting_payment"),
                  "yookassa_payments": len(payments), "yookassa_refunds": len(refunds) if refunds_ok else None,
                  "sandbox_events": sandbox, "anomalies": anomalies}
        self.store.audit("autopilot", "reconcile", {k: v for k, v in report.items() if k != "anomalies"}
                         | {"anomalies": len(anomalies)})
        return report

    @staticmethod
    def _items(order: dict) -> str:
        return ", ".join(f"{i['title']} ×{i['qty']}" if i["qty"] > 1 else i["title"] for i in order["cart"])
