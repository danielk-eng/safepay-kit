"""Smart dunning: the agent decides when, how and with what words to chase an unpaid invoice.

Timing is decided by code from evidence (explainable, testable, cheap):
* never in the merchant's quiet hours (local time zone of the shop);
* the customer's own habit: the local hour at which they paid before;
* the last-chance touch about 2 hours before ``expires_at``;
* a minimum gap between touches and a maximum number of touches;
* paydays (5th and 20th by default) make a touch more likely to convert.
The LLM picks the channel among the allowed ones and writes the text from the
order facts; code inserts the amount and the payment link, so the model can
neither change the sum nor drop the link. Without an LLM a template is used.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from statistics import median
from zoneinfo import ZoneInfo

DUNNING_SYSTEM = """Ты пишешь короткое напоминание об оплате от лица магазина. Верни JSON:
{"channel": "<один из разрешённых>", "text": "<1–2 предложения без суммы и без ссылки, их добавит система>",
 "tone": "<мягкий|нейтральный|срочный>"}. Не угрожай, не дави, не обещай скидок, которых нет в фактах."""


def _parse(s: str) -> dt.datetime:
    return dt.datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)


@dataclass
class DunningDecision:
    action: str                       # send | wait | stop
    why: list[str] = field(default_factory=list)
    next_check: dt.datetime | None = None
    channel: str = "chat"
    text: str = ""
    tone: str = "мягкий"

    def as_dict(self) -> dict:
        return {"action": self.action, "why": self.why, "channel": self.channel, "tone": self.tone,
                "next_check": self.next_check.isoformat()[:16] if self.next_check else None, "text": self.text}


class SmartDunning:
    def __init__(self, commerce, llm=None):
        self.c, self.llm = commerce, llm
        sec = commerce.cfg.section("dunning")
        self.tz = ZoneInfo(sec.get("timezone", "Europe/Moscow"))
        self.quiet = tuple(sec.get("quiet_hours", [22, 9]))
        self.channels = list(sec.get("channels", ["chat"]))
        self.max_touches = int(sec.get("max_touches", 3))
        self.min_gap_min = float(sec.get("min_gap_minutes", 45))
        self.first_after_min = float(sec.get("first_after_minutes",
                                             (commerce.cfg.reminder_after_minutes or (60,))[0]))
        self.last_call_hours = float(sec.get("last_call_hours", 2))
        self.paydays = tuple(sec.get("paydays", [5, 20]))

    # --- evidence --------------------------------------------------------------
    def _quiet(self, local: dt.datetime) -> bool:
        start, end = self.quiet
        h = local.hour
        return h >= start or h < end if start > end else start <= h < end

    def _after_quiet(self, now: dt.datetime) -> dt.datetime:
        local = now.astimezone(self.tz)
        end = self.quiet[1]
        nxt = local.replace(hour=end, minute=5, second=0, microsecond=0)
        if nxt <= local:
            nxt += dt.timedelta(days=1)
        return nxt.astimezone(dt.timezone.utc)

    def habit_hour(self, customer: str) -> int | None:
        hours = []
        for o in self.c.store.orders(customer=customer):
            for e in self.c.store.ledger(order_id=o["order_id"]):
                if e["type"] == "capture":                       # the moment the money arrived
                    hours.append(_parse(e["ts"]).astimezone(self.tz).hour)
        return int(median(hours)) if hours else None

    # --- decision --------------------------------------------------------------
    def decide(self, order: dict, now: dt.datetime, time_scale: float = 1.0) -> DunningDecision:
        n = int(order["reminders_sent"])
        why: list[str] = []
        if order["status"] != "awaiting_payment":
            return DunningDecision("stop", [f"заказ {order['status']}"])
        if n >= self.max_touches:
            return DunningDecision("stop", [f"уже {n} напоминания — больше не беспокоим"])
        created = _parse(order["created_at"])
        age_min = (now - created).total_seconds() / 60 * time_scale
        log = (order.get("extra") or {}).get("dunning", [])
        if log:
            gap = (now - _parse(log[-1]["at"])).total_seconds() / 60 * time_scale
            if gap < self.min_gap_min:
                return DunningDecision("wait", [f"с прошлого касания {gap:.0f} мин < {self.min_gap_min:.0f}"],
                                       now + dt.timedelta(minutes=(self.min_gap_min - gap) / time_scale))
        local = now.astimezone(self.tz)
        if self._quiet(local):
            return DunningDecision("wait", [f"тихие часы магазина ({local:%H:%M} по {self.tz.key})"],
                                   self._after_quiet(now))
        left_h = None
        if order.get("expires_at"):
            left_h = (_parse(order["expires_at"]) - now).total_seconds() / 3600 * time_scale
            if left_h <= 0:
                return DunningDecision("stop", ["счёт истёк — перевыпуск решает автопилот"])
        last_call = left_h is not None and left_h <= self.last_call_hours
        if age_min < self.first_after_min and not last_call:
            return DunningDecision("wait", [f"рано: {age_min:.0f} из {self.first_after_min:.0f} мин"],
                                   created + dt.timedelta(minutes=self.first_after_min / time_scale))
        habit = self.habit_hour(order["customer"])
        if last_call:
            why.append(f"до истечения счёта {left_h:.1f} ч — последнее напоминание")
        elif habit is not None and n > 0 and abs(local.hour - habit) > 2 and (left_h is None or left_h > 6):
            target = local.replace(hour=habit, minute=0, second=0, microsecond=0)
            if target <= local:
                target += dt.timedelta(days=1)
            return DunningDecision("wait", [f"клиент обычно платит около {habit}:00 — подождём"],
                                   target.astimezone(dt.timezone.utc))
        else:
            why.append(f"прошло {age_min:.0f} мин с выставления, касание {n + 1} из {self.max_touches}")
        if local.day in self.paydays:
            why.append("день зарплаты — выше шанс оплаты")
        if habit is not None and abs(local.hour - habit) <= 2:
            why.append(f"обычное время оплат клиента ({habit}:00)")
        d = DunningDecision("send", why, tone="срочный" if last_call else ("мягкий" if n == 0 else "нейтральный"))
        # left_h is in shop-time (scaled for the demo); the customer sees wall-clock hours
        self._write(order, d, left_h / time_scale if left_h is not None else None, habit)
        return d

    def _write(self, order: dict, d: DunningDecision, left_h: float | None, habit: int | None) -> None:
        items = ", ".join(f"{i['title']} ×{i['qty']}" if i["qty"] > 1 else i["title"] for i in order["cart"])
        tail = f" Сумма {order['amount']} ₽, оплатить: {order['url']}."
        if left_h is not None and left_h > 0:
            tail += f" Ссылка действует ещё ~{max(1, round(left_h))} ч."
        base = (f"Напоминаю про заказ {order['order_id']}: {items}." if d.tone != "срочный" else
                f"Ссылка на оплату заказа {order['order_id']} ({items}) скоро истечёт.")
        d.channel, d.text = self.channels[0], base
        if self.llm:
            try:
                facts = {"магазин": self.c.cfg.name, "тон магазина": self.c.cfg.tone, "состав": items,
                         "касание": int(order["reminders_sent"]) + 1, "почему сейчас": d.why,
                         "осталось часов": round(left_h, 1) if left_h else None, "каналы": self.channels,
                         "желаемый тон": d.tone}
                from concurrent.futures import ThreadPoolExecutor
                ex = ThreadPoolExecutor(max_workers=1)
                fut = ex.submit(self.llm.json, DUNNING_SYSTEM, str(facts))
                ex.shutdown(wait=False)
                v = fut.result(timeout=float(self.c.cfg.section("dunning").get("llm_timeout_s", 12)))
                if v.get("channel") in self.channels:
                    d.channel = v["channel"]
                txt = str(v.get("text") or "").strip()
                if txt and "http" not in txt and len(txt) < 400:
                    d.text = txt
                d.why.append("текст и канал выбрал агент (LLM)")
            except Exception:
                d.why.append("LLM недоступна — шаблон")
        d.text = d.text.rstrip(".") + "." + tail + " Если планы изменились — просто напишите."
