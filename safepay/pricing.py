"""Deterministic promotions from the merchant's published rules (merchant YAML `promotions:`).

The model never computes a price. It may only pass an item option the buyer chose (e.g. a morning
pass); every fact that earns a discount (birthday, an active pass for a gap-free renewal, first visit)
comes from the business's own records (profile set by the owner/CRM), never from the chat.

Rule kinds:
  option        - the buyer picked a restricted variant (morning: weekdays before 16:00)  -> pct
  birthday      - today within +-days of the customer's birthday (from the profile)         -> pct
  renewal       - the customer has an active pass and renews before it ends (no gap)       -> pct
  free_with     - first visit: this sku is free when bought together with one of `with`    -> 100%
Stacking: `best_only` (default) - one discount per line, the largest; ties by rule order.
"""
from __future__ import annotations

import datetime as dt
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

CENT = Decimal("0.01")


def money(v: Decimal) -> Decimal:
    return v.quantize(CENT, rounding=ROUND_HALF_UP)


def today_for(cfg) -> dt.date:
    tz = ZoneInfo((cfg.section("dunning") or {}).get("timezone", "Europe/Moscow"))
    return dt.datetime.now(tz).date()


def _bday_distance(today: dt.date, mmdd: str) -> int | None:
    try:
        m, d = (int(x) for x in mmdd.split("-")[-2:])
    except Exception:
        return None
    best = None
    for y in (today.year - 1, today.year, today.year + 1):
        try:
            b = dt.date(y, m, d)
        except ValueError:                 # 29 Feb in a non-leap year -> 28 Feb
            b = dt.date(y, 2, 28)
        dist = abs((b - today).days)
        best = dist if best is None else min(best, dist)
    return best


def eligible(rule: dict, line: dict, cart_skus: set[str], profile: dict, today: dt.date) -> str | None:
    """Why this rule applies to the line, or None."""
    skus = rule.get("skus")
    if skus and line["sku"] not in skus:
        return None
    kind = rule.get("kind")
    if kind == "option":
        return rule.get("why") if line.get("options", {}).get(rule["option"]) else None
    if kind == "birthday":
        dist = _bday_distance(today, str(profile.get("birthday") or ""))
        return f"день рождения ({profile['birthday']}), ±{rule.get('days', 7)} дн." if dist is not None \
            and dist <= int(rule.get("days", 7)) else None
    if kind == "renewal":
        until = profile.get("pass_until")
        try:
            ok = until and dt.date.fromisoformat(str(until)) >= today
        except ValueError:
            ok = False
        return f"продление без перерыва (текущий абонемент до {until})" if ok else None
    if kind == "free_with":
        if profile.get("visited") or not (cart_skus & set(rule.get("with") or [])):
            return None
        return rule.get("why") or "первое занятие бесплатно при покупке абонемента в тот же день"
    return None


def apply(cfg, lines: list[dict], profile: dict | None = None, today: dt.date | None = None) -> list[dict]:
    """lines: [{sku, title, price (catalog), qty, options}] -> same lines with the final unit price and
    `list_price` + `discount` when a rule applied. Pure function: same inputs, same amounts."""
    promo = cfg.section("promotions") or {}
    rules = promo.get("rules") or []
    if not rules:
        return lines
    profile, today = profile or {}, today or today_for(cfg)
    skus = {ln["sku"] for ln in lines}
    out = []
    for ln in lines:
        best = None
        for r in rules:
            why = eligible(r, ln, skus, profile, today)
            if why and (best is None or Decimal(str(r["pct"])) > Decimal(str(best[0]["pct"]))):
                best = (r, why)
        ln = dict(ln)
        if best:
            base = Decimal(ln["price"])
            pct = Decimal(str(best[0]["pct"]))
            ln["list_price"] = str(money(base))
            ln["price"] = str(money(base * (100 - pct) / 100))
            ln["discount"] = {"rule": best[0]["id"], "pct": str(pct), "why": best[1]}
        out.append(ln)
    return out


def describe(cfg) -> list[dict]:
    p = cfg.section("promotions") or {}
    return [{"id": r["id"], "kind": r["kind"], "pct": r["pct"], "skus": r.get("skus"), "why": r.get("why", ""),
             "source": r.get("source", "")} for r in p.get("rules") or []] + \
        ([{"stacking": p.get("stacking", "best_only")}] if p.get("rules") else [])
