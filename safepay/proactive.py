"""Proactive agent: actions the agent takes on its own, without being asked, inside hard bounds.

What it may do by itself (all are messages or owner proposals — never money movement):
  * cart_recovery   — a cart was built (ready_for_payment) but the customer went silent:
                      one nudge with the exact cart and price; the invoice is NOT issued
                      until the customer says so (issuing stays a customer-confirmed step).
  * win_back        — an invoice expired, no reissue is pending and the customer has not
                      bought since: one friendly message, no discount (discounts are policy).
  * mandate_health  — the agent's standing mandate is close to its budget or expiry:
                      the owner gets a proposal with a size computed from the last 7 days
                      of spend; issuing a mandate remains an owner action (signature).

Bounds: per-customer cap (one proactive touch per window), shop quiet hours, a per-pass
cap, and every action is journaled with `why` (audit `proactive.action`), so the owner
sees exactly what the agent did by itself and why.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal


def _parse(ts: str) -> dt.datetime:
    return dt.datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.UTC)


class Proactive:
    def __init__(self, commerce, now=None, time_scale: float = 1.0, mandate_id: str | None = None):
        self.c = commerce
        self.now = now or (lambda: dt.datetime.now(dt.UTC))
        self.scale = time_scale
        self.mandate_id = mandate_id
        sec = commerce.cfg.section("proactive")
        self.enabled = sec.get("enabled", True)
        self.cart_after = float(sec.get("cart_after_minutes", 30))
        self.winback_after = float(sec.get("winback_after_minutes", 120))
        self.cap_window = float(sec.get("per_customer_window_minutes", 24 * 60))
        self.max_per_pass = int(sec.get("max_actions_per_pass", 5))
        self.budget_low = Decimal(str(sec.get("mandate_low_share", "0.2")))
        self.exp_soon_h = float(sec.get("mandate_expiry_hours", 24))

    # --- helpers -------------------------------------------------------------------------------
    def _age_min(self, ts: str, now: dt.datetime) -> float:
        return (now - _parse(ts)).total_seconds() / 60 * self.scale

    def _recent_touch(self, customer: str, now: dt.datetime) -> str | None:
        last = self.c.store.kv_get(f"proactive:last:{customer}")
        if last and self._age_min(last, now) < self.cap_window:
            return last
        return None

    def _quiet(self, now: dt.datetime) -> bool:
        from .dunning import SmartDunning
        d = SmartDunning(self.c)
        return d._quiet(now.astimezone(d.tz))

    def _log(self, what: str, why: list[str], dry: bool, plan: list, **data) -> None:
        item = {"what": what, "why": why, **data}
        plan.append(item)
        if not dry:
            self.c.store.audit("agent", "proactive.action", item)

    # --- planning ------------------------------------------------------------------------------
    def run(self, dry: bool = False) -> dict:
        now = self.now()
        plan: list[dict] = []
        skipped: list[dict] = []
        if not self.enabled:
            return {"actions": plan, "skipped": [{"why": "proactive выключен в конфиге"}]}
        quiet = self._quiet(now)
        st = self.c.store
        orders = st.orders()
        bought_after = {}
        for o in orders:
            if o["status"] in ("completed", "awaiting_payment", "authorized"):
                bought_after.setdefault(o["customer"], []).append(o["created_at"])
        sent = 0

        def customer_ok(cust: str, kind: str, oid: str) -> bool:
            if quiet:
                skipped.append({"order_id": oid, "what": kind, "why": "тихие часы магазина"})
                return False
            last = self._recent_touch(cust, now)
            if last:
                skipped.append({"order_id": oid, "what": kind, "why": f"клиенту уже писали сами в {last[11:16]} UTC — "
                                f"не чаще раза в {self.cap_window / 60:.0f} ч"})
                return False
            if sent >= self.max_per_pass:
                skipped.append({"order_id": oid, "what": kind, "why": f"лимит {self.max_per_pass} действий за проход"})
                return False
            return True

        for o in orders:
            oid, cust = o["order_id"], o["customer"]
            extra = o.get("extra") or {}
            if extra.get("proactive"):
                continue
            if extra.get("archived"):
                continue                     # demo archive: test traffic is hidden and not worked
            if o["status"] == "ready_for_payment" and self._age_min(o["updated_at"], now) >= self.cart_after:
                if not customer_ok(cust, "cart_recovery", oid):
                    continue
                items = ", ".join(f"{i['title']}×{i['qty']}" if i["qty"] > 1 else i["title"] for i in o["cart"])
                text = (f"Вы собирали заказ: {items} на {o['amount']} ₽. Оформить счёт? Напишите «оформить» — "
                        "пришлю ссылку на оплату. Если передумали, ничего делать не нужно.")
                why = [f"корзина собрана {self._age_min(o['updated_at'], now):.0f} мин назад, счёт не выставлен",
                       f"порог {self.cart_after:.0f} мин", "счёт без согласия клиента не выставляю"]
                self._act(o, "cart_recovery", text, why, dry, plan, now)
                if not dry:               # the buyer has now seen exactly this cart: «оформить» confirms it
                    self.c.store.kv_put(f"chat_shown:{cust}", {"order_id": oid, "cart_hash": o["cart_hash"],
                                                             "amount": o["amount"], "turn": "proactive"})
                sent += 1
            elif o["status"] == "expired" and o.get("expires_at"):
                later = [t for t in bought_after.get(cust, []) if t > o["created_at"]]
                if later:
                    continue
                if self._age_min(o["expires_at"], now) < self.winback_after:
                    continue
                if not customer_ok(cust, "win_back", oid):
                    continue
                items = ", ".join(i["title"] for i in o["cart"])
                text = (f"Здравствуйте! Счёт на {items} истёк, а место за вами можно сохранить. Если ещё актуально — "
                        "напишите, пришлю новую ссылку. Если нет — больше не побеспокою.")
                why = [f"счёт истёк {self._age_min(o['expires_at'], now):.0f} мин назад", "после него клиент ничего не купил",
                       "одно сообщение, без скидки (скидки — политика владельца)"]
                self._act(o, "win_back", text, why, dry, plan, now)
                sent += 1
        self._mandate_health(now, dry, plan)
        return {"actions": plan, "skipped": skipped, "quiet_hours": quiet, "dry": dry}

    def _act(self, o: dict, what: str, text: str, why: list[str], dry: bool, plan: list, now) -> None:
        if not dry:
            self.c.store.send(o["customer"], text)
            self.c.store.update_order(o["order_id"], extra={**(o.get("extra") or {}),
                                                            "proactive": {"what": what, "at": now.isoformat()[:19]}})
            self.c.store.kv_put(f"proactive:last:{o['customer']}", now.strftime("%Y-%m-%dT%H:%M:%S"))
        self._log(what, why, dry, plan, order_id=o["order_id"], customer=o["customer"], amount=o["amount"],
                  text=text)

    def _mandate_health(self, now: dt.datetime, dry: bool, plan: list) -> None:
        mid = self.mandate_id
        m = self.c.store.get_mandate(mid) if mid else None
        if not m:
            return
        key = f"proactive:mandate:{mid}"
        if self.c.store.kv_get(key):
            return
        b = self.c.budget(mid)
        budget = Decimal(m["budget"])
        left = Decimal(str(b.get("remaining") or b.get("left") or "0"))
        exp_h = (_parse(m["exp"].replace("Z", "")) - now).total_seconds() / 3600
        why = []
        if budget > 0 and left / budget <= self.budget_low:
            why.append(f"остаток бюджета {left} из {budget} ₽ (≤ {int(self.budget_low * 100)}%)")
        if exp_h <= self.exp_soon_h:
            why.append(f"мандат истекает через {max(exp_h, 0):.0f} ч")
        if not why:
            return
        week = now - dt.timedelta(days=7)
        spent = sum(Decimal(o["amount"]) for o in self.c.store.orders_by_mandate(mid)
                    if o["status"] in ("completed", "awaiting_payment") and _parse(o["created_at"]) >= week)
        suggest = max(budget, (spent * Decimal("1.2")).quantize(Decimal("1000")))
        if not dry:
            self.c.store.kv_put(key, now.isoformat()[:19])
        self._log("mandate_health", why + [f"за 7 дней через мандат прошло {spent} ₽"], dry, plan, mandate_id=mid,
                  suggest_budget=str(suggest), note="выдать новый мандат может только владелец (подпись)")
