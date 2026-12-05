"""Owner analytics agent (#8): natural-language questions over the shop's own data,
answered ONLY through a fixed set of vetted query templates.

The model never writes SQL. It picks a template name and parameters (validated
against a schema with bounds); the code runs the computation over orders and the
ledger and returns exact numbers; the model then phrases the answer, and every
number in the reply comes from the result object. Without an LLM a keyword
router picks the template, so the feature works offline too.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import statistics
from collections import Counter, defaultdict
from decimal import Decimal

from .risk import channel_of

PAID = {"completed", "refunded", "partially_refunded"}
ISSUED = {"awaiting_payment", "authorized"} | PAID | {"expired"}


def _ts(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def _m(d: Decimal) -> str:
    return str(d.quantize(Decimal("0.01")))


class Analytics:
    def __init__(self, commerce, billing=None, now=None):
        self.c = commerce
        self.billing = billing
        self.now = now or (lambda: dt.datetime.now(dt.timezone.utc))

    # --- data helpers ---------------------------------------------------------
    def _orders(self, days: int) -> list[dict]:
        since = self.now() - dt.timedelta(days=days)
        return [o for o in self.c.store.orders() if _ts(o["created_at"]) >= since]

    def _money(self, o: dict) -> tuple[Decimal, Decimal]:
        cap = ref = Decimal(0)
        for e in self.c.store.ledger(order_id=o["order_id"]):
            if e["type"] == "capture":
                cap += Decimal(e["amount"])
            elif e["type"] == "refund":
                ref += Decimal(e["amount"])
        if o["status"] in PAID and cap == 0:
            cap = Decimal(o["amount"])
        return cap, ref

    # --- templates ------------------------------------------------------------
    def revenue(self, days: int = 7, group_by: str = "day") -> dict:
        rows: dict[str, list[Decimal]] = defaultdict(lambda: [Decimal(0), Decimal(0), 0])
        for o in self._orders(days):
            if o["status"] not in PAID:
                continue
            cap, ref = self._money(o)
            keys = ([o["created_at"][:10]] if group_by == "day" else
                    [i["sku"] for i in o["cart"]] if group_by == "sku" else [channel_of(o["customer"])])
            for k in keys:
                r = rows[k]
                r[0] += cap if group_by != "sku" else Decimal(next(i for i in o["cart"] if i["sku"] == k)["price"])
                r[1] += ref if group_by != "sku" else 0
                r[2] += 1
        gross = sum((r[0] for r in rows.values()), Decimal(0))
        refunds = sum((r[1] for r in rows.values()), Decimal(0))
        return {"days": days, "group_by": group_by, "gross": _m(gross), "refunds": _m(refunds),
                "net": _m(gross - refunds),
                "rows": [{"key": k, "gross": _m(v[0]), "refunds": _m(v[1]), "orders": v[2]}
                         for k, v in sorted(rows.items())]}

    def conversion(self, days: int = 7) -> dict:
        by: dict[str, Counter] = defaultdict(Counter)
        for o in self._orders(days):
            ch = channel_of(o["customer"])
            for c in (ch, "all"):
                by[c]["created"] += 1
                by[c]["issued"] += o["status"] in ISSUED
                by[c]["paid"] += o["status"] in PAID
        return {"days": days, "funnel": [{"channel": ch, "created": c["created"], "issued": c["issued"],
                                          "paid": c["paid"],
                                          "paid_rate": round(c["paid"] / c["created"], 3) if c["created"] else 0}
                                         for ch, c in sorted(by.items())]}

    def top_products(self, days: int = 30, n: int = 5) -> dict:
        qty: Counter = Counter()
        money: dict[str, Decimal] = defaultdict(Decimal)
        titles = {}
        for o in self._orders(days):
            if o["status"] in PAID:
                for i in o["cart"]:
                    qty[i["sku"]] += i["qty"]
                    money[i["sku"]] += Decimal(i["price"]) * i["qty"]
                    titles[i["sku"]] = i.get("title", i["sku"])
        return {"days": days, "items": [{"sku": s, "title": titles[s], "qty": q, "revenue": _m(money[s])}
                                        for s, q in qty.most_common(n)]}

    def avg_check(self, days: int = 30) -> dict:
        vals = [Decimal(o["amount"]) for o in self._orders(days) if o["status"] in PAID]
        return {"days": days, "orders": len(vals), "avg": _m(sum(vals, Decimal(0)) / len(vals)) if vals else "0.00",
                "median": _m(Decimal(str(statistics.median(vals)))) if vals else "0.00"}

    def refunds_summary(self, days: int = 30) -> dict:
        n, total, reasons = 0, Decimal(0), Counter()
        for o in self._orders(days):
            _cap, ref = self._money(o)
            if ref:
                n += 1
                total += ref
        for ap in self.c.store.approvals():
            if ap["kind"] == "refund":
                reasons[(ap.get("reason") or "")[:60]] += 1
        return {"days": days, "orders_refunded": n, "refunded": _m(total),
                "top_reasons": [{"reason": r, "count": c} for r, c in reasons.most_common(3)]}

    def unpaid(self, days: int = 7) -> dict:
        items = [{"order_id": o["order_id"], "customer": o["customer"], "amount": o["amount"],
                  "reminders": o.get("reminders_sent", 0), "expires_at": o.get("expires_at")}
                 for o in self._orders(days) if o["status"] in ("awaiting_payment", "authorized")]
        return {"days": days, "count": len(items),
                "amount": _m(sum((Decimal(i["amount"]) for i in items), Decimal(0))), "items": items[-20:]}

    def reminders_effect(self, days: int = 30) -> dict:
        with_r = [o for o in self._orders(days) if (o.get("reminders_sent") or 0) > 0 and o["status"] in ISSUED]
        paid = [o for o in with_r if o["status"] in PAID]
        return {"days": days, "reminded": len(with_r), "paid_after_reminder": len(paid),
                "recovered": _m(sum((Decimal(o["amount"]) for o in paid), Decimal(0))),
                "rate": round(len(paid) / len(with_r), 3) if with_r else 0}

    def customers(self, days: int = 90, n: int = 5) -> dict:
        ltv: dict[str, Decimal] = defaultdict(Decimal)
        cnt: Counter = Counter()
        for o in self._orders(days):
            if o["status"] in PAID:
                cap, ref = self._money(o)
                ltv[o["customer"]] += cap - ref
                cnt[o["customer"]] += 1
        top = sorted(ltv.items(), key=lambda kv: -kv[1])[:n]
        return {"days": days, "customers": len(ltv), "repeat": sum(1 for c in cnt.values() if c > 1),
                "top": [{"customer": c, "net": _m(v), "orders": cnt[c]} for c, v in top]}

    def subscriptions(self) -> dict:
        if not self.billing:
            return {"mrr": "0.00", "by_status": {}}
        return self.billing.stats()

    def risk(self, days: int = 7) -> dict:
        lv = Counter((o.get("extra") or {}).get("risk", {}).get("level", "none") for o in self._orders(days))
        return {"days": days, "levels": dict(lv)}

    # --- registry -------------------------------------------------------------
    TEMPLATES = {
        "revenue": ("Выручка (валовая, возвраты, чистая) за N дней с группировкой по дням, товарам или каналам",
                    {"days": (int, 1, 365), "group_by": (["day", "sku", "channel"],)}),
        "conversion": ("Воронка: создано → выставлено → оплачено по каналам (чат, MCP, x402, ACP)",
                       {"days": (int, 1, 365)}),
        "top_products": ("Топ товаров по количеству и выручке", {"days": (int, 1, 365), "n": (int, 1, 20)}),
        "avg_check": ("Средний и медианный чек", {"days": (int, 1, 365)}),
        "refunds_summary": ("Возвраты: сколько, на какую сумму, причины", {"days": (int, 1, 365)}),
        "unpaid": ("Неоплаченные счета сейчас", {"days": (int, 1, 90)}),
        "reminders_effect": ("Сколько денег вернули напоминания", {"days": (int, 1, 365)}),
        "customers": ("Клиенты: повторные покупки, топ по LTV", {"days": (int, 1, 365), "n": (int, 1, 20)}),
        "subscriptions": ("Подписки: MRR, статусы, просрочки", {}),
        "risk": ("Распределение заказов по уровню риска", {"days": (int, 1, 365)}),
    }
    KEYWORDS = [("subscriptions", r"подписк|mrr|автоплат"), ("refunds_summary", r"возврат"),
                ("unpaid", r"неоплач|долг|висят|не заплат"), ("reminders_effect", r"напомин|дожим"),
                ("top_products", r"топ|популяр|лучше всего|продава"), ("avg_check", r"средн|чек"),
                ("conversion", r"конверс|воронк"), ("revenue", r"выручк|заработ|продаж|доход|оборот"),
                ("conversion", r"канал"), ("customers", r"клиент|повторн|ltv"), ("risk", r"риск|подозр|фрод")]

    def run(self, name: str, params: dict | None = None) -> dict:
        if name not in self.TEMPLATES:
            raise ValueError(f"unknown query {name!r}")
        schema = self.TEMPLATES[name][1]
        clean = {}
        for k, v in (params or {}).items():
            if k not in schema:
                continue                                    # unknown params are dropped, never interpolated
            spec = schema[k]
            if isinstance(spec[0], list):
                if v in spec[0]:
                    clean[k] = v
            else:
                try:
                    clean[k] = max(spec[1], min(spec[2], int(v)))
                except (TypeError, ValueError):
                    pass
        return getattr(self, name)(**clean)

    def route(self, question: str) -> tuple[str, dict]:
        q = question.lower()
        name = next((n for n, rx in self.KEYWORDS if re.search(rx, q)), "revenue")
        params: dict = {}
        m = re.search(r"(\d+)\s*(дн|день|дня)", q)
        if m:
            params["days"] = int(m.group(1))
        elif "вчера" in q or "сегодня" in q:
            params["days"] = 1
        elif "недел" in q:
            params["days"] = 7
        elif "месяц" in q:
            params["days"] = 30
        if name == "revenue":
            params["group_by"] = "sku" if re.search(r"товар|продукт", q) else \
                "channel" if re.search(r"канал|агент", q) else "day"
        return name, params


ROUTER_SYSTEM = """Ты — аналитик магазина. Выбери ОДИН шаблон запроса из списка и параметры для вопроса владельца.
Писать SQL нельзя, только выбрать шаблон. JSON: {"query": "<name>", "params": {...}}
Шаблоны:
{templates}"""
ANSWER_SYSTEM = """Ты — аналитик магазина. Ответь владельцу кратко (2–4 предложения) по результату запроса.
Используй ТОЛЬКО числа из результата, ничего не досчитывай и не придумывай. JSON: {"answer": "..."}"""


class AnalyticsAgent:
    def __init__(self, analytics: Analytics, llm=None, timeout: float = 15.0):
        self.a = analytics
        self.llm = llm
        self.timeout = timeout

    def _llm(self, system: str, user: str) -> dict:
        from concurrent.futures import ThreadPoolExecutor
        ex = ThreadPoolExecutor(max_workers=1)
        fut = ex.submit(self.llm.json, system, user)
        ex.shutdown(wait=False)
        return fut.result(timeout=self.timeout)

    def ask(self, question: str) -> dict:
        question = question[:500]
        name, params = self.a.route(question)
        by = "rules"
        if self.llm:
            try:
                tpl = "\n".join(f"- {n}: {d[0]}; параметры: {list(d[1])}" for n, d in self.a.TEMPLATES.items())
                r = self._llm(ROUTER_SYSTEM.replace("{templates}", tpl), question)
                if r.get("query") in self.a.TEMPLATES:
                    name, params, by = r["query"], r.get("params") or {}, "llm"
            except Exception:
                pass
        result = self.a.run(name, params)
        answer = self.template_answer(name, result)
        if self.llm:
            try:
                r = self._llm(ANSWER_SYSTEM, json.dumps({"question": question, "query": name, "result": result},
                                                        ensure_ascii=False, default=str)[:6000])
                if r.get("answer") and self._numbers_ok(str(r["answer"]), result):
                    answer = str(r["answer"])[:1200]
            except Exception:
                pass
        self.a.c.store.audit("owner", "analytics.ask", {"query": name, "params": params, "by": by})
        return {"query": name, "params": params, "routed_by": by, "result": result, "answer": answer}

    @staticmethod
    def _numbers_ok(text: str, result: dict) -> bool:
        """Every number in the LLM's answer must appear in the result (guards made-up figures)."""
        blob = json.dumps(result, ensure_ascii=False, default=str).replace(" ", "")
        for num in re.findall(r"\d[\d\s]*(?:[.,]\d+)?", text):
            n = num.replace(" ", "").replace("\u00a0", "").replace(",", ".").rstrip(".")
            if len(n.replace(".", "")) <= 1:
                continue                                    # small counts like "2 заказа" are fine
            base = n.split(".")[0]
            if n not in blob and base not in blob:
                return False
        return True

    @staticmethod
    def template_answer(name: str, r: dict) -> str:
        if name == "revenue":
            return f"За {r['days']} дн.: выручка {r['gross']} ₽, возвраты {r['refunds']} ₽, чистыми {r['net']} ₽."
        if name == "conversion":
            a = next((f for f in r["funnel"] if f["channel"] == "all"), None)
            return (f"За {r['days']} дн. создано {a['created']}, оплачено {a['paid']} "
                    f"({a['paid_rate']:.0%}).") if a else "Заказов за период нет."
        if name == "top_products":
            return "Топ: " + ", ".join(f"{i['title']} — {i['qty']} шт. ({i['revenue']} ₽)" for i in r["items"]) \
                if r["items"] else "Оплаченных товаров за период нет."
        if name == "avg_check":
            return f"Средний чек {r['avg']} ₽, медиана {r['median']} ₽ ({r['orders']} оплат)."
        if name == "refunds_summary":
            return f"Возвратов: {r['orders_refunded']} заказов на {r['refunded']} ₽."
        if name == "unpaid":
            return f"Не оплачено {r['count']} счетов на {r['amount']} ₽."
        if name == "reminders_effect":
            return (f"Напоминания получили {r['reminded']} заказов, оплачено после них {r['paid_after_reminder']} "
                    f"на {r['recovered']} ₽.")
        if name == "customers":
            return f"Клиентов с оплатами: {r['customers']}, повторных: {r['repeat']}."
        if name == "subscriptions":
            return f"MRR {r.get('mrr', '0.00')} ₽, статусы: {r.get('by_status', {})}."
        if name == "risk":
            return f"Уровни риска за {r['days']} дн.: {r['levels']}."
        return json.dumps(r, ensure_ascii=False)


__all__ = ["Analytics", "AnalyticsAgent"]
