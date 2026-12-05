"""Daily owner briefing (#14★): what happened with the money, what needs a decision today.

Collected by code from the same vetted analytics templates plus the decision
queues (approvals, manual refunds waiting for verification, disputes with
deadlines, payouts, subscriptions due, MCP contract). The LLM may turn the facts
into a short human paragraph; it is rejected if it contains numbers not present
in the facts (same guard as the analytics agent). Delivered once a day after
`briefing.hour` (shop time) into the owner's inbox and stored per date.
"""
from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
from zoneinfo import ZoneInfo

from .analytics import AnalyticsAgent

SYSTEM = """Ты — помощник владельца малого бизнеса. По фактам составь утреннюю сводку: 3–6 коротких строк,
сначала деньги, потом что требует решения сегодня. Используй только числа из фактов. JSON: {"text": "..."}"""


def _n(n: int, one: str, few: str, many: str) -> str:
    n = int(n)
    w = one if n % 10 == 1 and n % 100 != 11 else few if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else many
    return f"{n} {w}"


class Briefing:
    def __init__(self, kit, now=None):
        self.k = kit
        self.c = kit.c
        self.now = now or (lambda: dt.datetime.now(dt.timezone.utc))
        conf = self.c.cfg.section("briefing")
        self.hour = int(conf.get("hour", 9))
        self.tz = ZoneInfo(self.c.cfg.section("dunning").get("timezone", "Europe/Moscow"))

    def facts(self) -> dict:
        a = self.k.analytics
        st = self.c.store
        rev = a.run("revenue", {"days": 1})
        conv = next((f for f in a.run("conversion", {"days": 1})["funnel"] if f["channel"] == "all"),
                    {"created": 0, "paid": 0, "paid_rate": 0})
        unpaid = a.run("unpaid", {"days": 7})
        rem = a.run("reminders_effect", {"days": 7})
        pending = st.approvals("pending")
        manual = [x for x in st.approvals() if x["status"] in ("waiting_manual_execution", "verification_pending",
                                                               "manual_review")]
        now = self.now()
        disputes = [d for d in self.k.disputes.all() if d["status"] in ("open", "evidence_ready")]
        subs = self.k.billing.stats() if self.k.billing else {}
        due = [s for s in (self.k.billing.all() if self.k.billing else [])
               if s.get("next_charge_at") and s["status"] in ("active", "past_due")
               and dt.datetime.fromisoformat(s["next_charge_at"].replace("Z", "+00:00")) <= now + dt.timedelta(days=1)]
        payouts = []
        if self.k.payouts.enabled:
            payouts = [{"seller": b["name"], "available": b["available"]} for b in self.k.payouts.balances().values()
                       if Decimal(b["available"]) > 0]
        risk = a.run("risk", {"days": 1})["levels"]
        contract = self.c.contract.state()
        return {
            "date": now.astimezone(self.tz).strftime("%d.%m.%Y"),
            "yesterday": {"gross": rev["gross"], "refunds": rev["refunds"], "net": rev["net"],
                          "orders": conv["created"], "paid": conv["paid"]},
            "unpaid": {"count": unpaid["count"], "amount": unpaid["amount"],
                       "top": sorted(unpaid["items"], key=lambda i: -Decimal(i["amount"]))[:3]},
            "reminders_week": {"recovered": rem["recovered"], "paid_after": rem["paid_after_reminder"]},
            "decisions": {
                "approvals": [{"id": x["approval_id"], "kind": x["kind"], "order": x["order_id"],
                               "amount": x["amount"]} for x in pending][:10],
                "manual_refunds": [{"id": x["approval_id"], "status": x["status"], "amount": x["amount"]}
                                   for x in manual][:10],
                "disputes": [{"id": d["id"], "order": d["order_id"], "respond_by": d["respond_by"][:10],
                              "status": d["status"]} for d in disputes],
                "payouts_ready": payouts,
            },
            "subscriptions": {"mrr": subs.get("mrr", "0.00"), "by_status": subs.get("by_status", {}),
                              "charges_next_24h": len(due)},
            "risk_yesterday": {k: v for k, v in risk.items() if k in ("medium", "high")},
            "mcp_contract": contract.get("status"),
        }

    def template(self, f: dict) -> str:
        y, d = f["yesterday"], f["decisions"]
        lines = [f"Сводка за {f['date']}",
                 f"За сутки: выручка {y['gross']} ₽, возвраты {y['refunds']} ₽, чистыми {y['net']} ₽; "
                 f"заказов {y['orders']}, оплачено {y['paid']}."]
        if f["unpaid"]["count"]:
            lines.append(f"Не оплачено: {_n(f['unpaid']['count'], 'счёт', 'счёта', 'счетов')} на {f['unpaid']['amount']} ₽ "
                         f"(напоминания за неделю вернули {f['reminders_week']['recovered']} ₽).")
        todo = []
        if d["approvals"]:
            todo.append(f"{len(d['approvals'])} заявок ждут решения")
        if d["manual_refunds"]:
            todo.append(f"{len(d['manual_refunds'])} ручных возвратов ждут подтверждения")
        if d["disputes"]:
            todo.append("диспуты: " + ", ".join(f"{x['id']} до {x['respond_by']}" for x in d["disputes"]))
        if d["payouts_ready"]:
            todo.append(f"выплаты продавцам готовы: {len(d['payouts_ready'])}")
        if f["subscriptions"]["charges_next_24h"]:
            todo.append(f"списаний по подпискам в ближайшие сутки: {f['subscriptions']['charges_next_24h']}")
        if f["risk_yesterday"].get("high"):
            todo.append(f"подозрительных заказов: {f['risk_yesterday']['high']}")
        if f["mcp_contract"] not in ("ok", None):
            todo.append(f"контракт MCP: {f['mcp_contract']}")
        lines.append("Сегодня: " + ("; ".join(todo) if todo else "срочных решений нет") + ".")
        if f["subscriptions"]["mrr"] != "0.00":
            lines.append(f"MRR подписок: {f['subscriptions']['mrr']} ₽.")
        return "\n".join(lines)

    def build(self, use_llm: bool = True) -> dict:
        f = self.facts()
        text, by = self.template(f), "template"
        llm = self.k.llm if use_llm else None
        if llm:
            try:
                from concurrent.futures import ThreadPoolExecutor
                ex = ThreadPoolExecutor(max_workers=1)
                fut = ex.submit(llm.json, SYSTEM, json.dumps(f, ensure_ascii=False, default=str))
                ex.shutdown(wait=False)
                r = fut.result(timeout=20)
                cand = str(r.get("text", ""))[:1500]
                if cand and AnalyticsAgent._numbers_ok(cand, f):
                    text, by = cand, "llm"
            except Exception:
                pass
        return {"date": f["date"], "text": text, "by": by, "facts": f}

    def maybe_send(self) -> dict | None:
        """Once per shop-local day, after the briefing hour. Returns the briefing if sent now."""
        local = self.now().astimezone(self.tz)
        key = f"briefing:{local.strftime('%Y-%m-%d')}"
        if local.hour < self.hour or self.c.store.kv_get(key):
            return None
        b = self.build(use_llm=False)          # serverless tick: no LLM latency here
        self.c.store.kv_put(key, b)
        self.c.store.send("owner", b["text"])
        self.c.store.audit("briefing", "briefing.sent", {"date": b["date"]})
        return b

    def latest(self) -> dict | None:
        items = self.c.store.kv_prefix("briefing:")
        return items[max(items)] if items else None


__all__ = ["Briefing"]
