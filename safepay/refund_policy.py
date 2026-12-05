"""Refund amount by the business's published policy, computed in code (refunds.policy in merchant YAML).

kind: progress_or_period (online school offer, ЗОЗПП art. 32):
  * within `full_days` of payment AND lessons passed <= `full_max_progress_pct` -> full refund;
  * otherwise partial: subscriptions pro rata to the unused period, courses pro rata to the lessons not
    passed. Facts (share of lessons passed, payment date) come from the school's LMS record
    `lms:<order_id>`, never from the chat. The LLM only explains the result to the owner and the client.
"""
from __future__ import annotations

import datetime as dt
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")


def _ts(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))


def compute(cfg, order: dict, facts: dict | None, now: dt.datetime | None = None) -> dict | None:
    pol = (cfg.section("refunds") or {}).get("policy") or {}
    if pol.get("kind") != "progress_or_period":
        return None
    facts = facts or {}
    now = now or dt.datetime.now(dt.timezone.utc)
    paid_at = _ts(facts.get("paid_at") or order.get("paid_at") or order["created_at"])
    days = max(0, (now - paid_at).days)
    if "progress_pct" not in facts:
        return {"decision": "need_facts", "amount": None, "days": days,
                "why": "нет данных из LMS о пройденных уроках — расчёт невозможен, решает владелец"}
    p = Decimal(str(facts["progress_pct"]))
    if p == p.to_integral_value():
        p = p.quantize(Decimal(1))
    full_days, full_max = int(pol.get("full_days", 14)), Decimal(str(pol.get("full_max_progress_pct", 30)))
    paid = sum((Decimal(i["price"]) * int(i["qty"]) for i in order["cart"]), Decimal(0))
    if days <= full_days and p <= full_max:
        return {"decision": "full", "amount": str(paid.quantize(CENT)), "days": days, "progress_pct": str(p),
                "why": f"оплачено {days} дн. назад (≤ {full_days}), пройдено {p}% уроков (≤ {full_max}%) — полный возврат"}
    plans = {pl["sku"]: int(pl["period_days"]) for pl in (cfg.section("subscriptions").get("plans") or [])}
    periods = {**plans, **{k: int(v) for k, v in (pol.get("periods") or {}).items()}}
    amount, parts = Decimal(0), []
    for i in order["cart"]:
        line = Decimal(i["price"]) * int(i["qty"])
        if i["sku"] in periods:
            per = periods[i["sku"]]
            left = max(0, per - days)
            r = line * left / per
            parts.append(f"{i['title']}: не использовано {left} из {per} дн. → {r.quantize(CENT)} ₽")
        else:
            r = line * (100 - min(p, Decimal(100))) / 100
            parts.append(f"{i['title']}: не пройдено {100 - p}% уроков → {r.quantize(CENT)} ₽")
        amount += r
    amount = amount.quantize(CENT, rounding=ROUND_HALF_UP)
    reason = f"оплачено {days} дн. назад" + (f" (> {full_days})" if days > full_days else "") + \
        f", пройдено {p}% уроков" + (f" (> {full_max}%)" if p > full_max else "")
    return {"decision": "partial" if amount > 0 else "deny", "amount": str(amount), "days": days,
            "progress_pct": str(p), "why": reason + " — частичный возврат: " + "; ".join(parts)}
