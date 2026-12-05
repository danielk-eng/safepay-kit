"""Risk scoring for agent-made orders (G-risk).

Card networks score agentic transactions on their side; a Russian merchant
calling YooKassa through MCP gets no such signal for an *agent's* behaviour.
So the kit scores every checkout before the payment object is created:

  * explainable signals with fixed points (velocity, amount spikes, refund
    abuse, unpaid streaks, mandate pressure, odd hours, bulk quantities,
    throwaway e-mail, bursts from one agent channel);
  * score >= review_at  -> the order is parked as a checkout approval
    (same owner queue as out-of-mandate orders), nothing is sent to YooKassa;
  * score >= warn_at    -> proceeds, flagged in the order and the audit log;
  * the LLM only *explains* a verdict to the owner; it never sets the score.
"""
from __future__ import annotations

import datetime as dt
import statistics
from dataclasses import dataclass, field
from decimal import Decimal
from zoneinfo import ZoneInfo

DISPOSABLE = {"mailinator.com", "10minutemail.com", "tempmail.com", "guerrillamail.com", "yopmail.com",
              "trashmail.com", "temp-mail.org", "sharklasers.com", "dropmail.me", "getnada.com"}
PAID = {"completed", "refunded", "partially_refunded"}
UNPAID_END = {"expired", "canceled"}

EXPLAIN_SYSTEM = """Ты — риск-аналитик интернет-магазина. Тебе дают оценку риска заказа и сработавшие сигналы.
Объясни владельцу простым языком (2–3 предложения), почему заказ подозрителен или нет, и что проверить.
Не меняй оценку и не придумывай фактов сверх сигналов. JSON: {"explanation": "...", "check": "..."}"""


def _ts(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def channel_of(customer: str) -> str:
    """Which agent surface placed the order: x402 agent key, MCP client, or the chat agent."""
    if customer.startswith("x402:"):
        return customer
    if customer.startswith("acp:"):
        return ":".join(customer.split(":")[:2])        # acp:<agent>
    if customer.startswith(("sig.", "tok.", "demo:")):
        return "api:" + customer.split(":", 1)[0]       # public checkout API, per calling agent
    if customer.startswith("mcp-"):
        return "mcp"
    return "chat"


@dataclass
class Signal:
    code: str
    points: int
    detail: str


@dataclass
class RiskVerdict:
    order_id: str
    score: int
    level: str                       # low | medium | high
    signals: list[Signal] = field(default_factory=list)
    explanation: str = ""

    def as_dict(self) -> dict:
        return {"order_id": self.order_id, "score": self.score, "level": self.level,
                "signals": [s.__dict__ for s in self.signals], "explanation": self.explanation}

    def summary(self) -> str:
        top = sorted(self.signals, key=lambda s: -s.points)[:3]
        return f"риск {self.score}/100: " + ("; ".join(s.detail for s in top) or "сигналов нет")


class RiskEngine:
    def __init__(self, commerce, llm=None, now=None):
        self.c = commerce
        self.llm = llm
        self.now = now or (lambda: dt.datetime.now(dt.timezone.utc))
        cfg = commerce.cfg.section("risk")
        self.enabled = cfg.get("enabled", True)
        self.review_at = int(cfg.get("review_at", 60))
        self.warn_at = int(cfg.get("warn_at", 30))
        self.window = dt.timedelta(minutes=int(cfg.get("velocity_minutes", 10)))
        self.velocity = int(cfg.get("velocity_orders", 3))
        self.new_limit = Decimal(str(cfg.get("new_customer_limit", "5000")))
        self.channel_burst = int(cfg.get("channel_burst", 10))
        self.bulk = int(cfg.get("bulk_qty", 5))
        tz = commerce.cfg.section("dunning").get("timezone", "Europe/Moscow")
        self.tz = ZoneInfo(tz)
        self.quiet = commerce.cfg.section("dunning").get("quiet_hours", [1, 6])

    # --- scoring -------------------------------------------------------------
    def score(self, order: dict) -> RiskVerdict:
        now = self.now()
        st = self.c.store
        amount = Decimal(order["amount"])
        mine = [o for o in st.orders(customer=order["customer"]) if o["order_id"] != order["order_id"]]
        paid = [o for o in mine if o["status"] in PAID]
        sig: list[Signal] = []

        recent = [o for o in mine if now - _ts(o["created_at"]) <= self.window]
        if len(recent) >= self.velocity * 2:
            sig.append(Signal("velocity", 40, f"{len(recent) + 1} заказов за {self.window.seconds // 60} мин"))
        elif len(recent) >= self.velocity:
            sig.append(Signal("velocity", 25, f"{len(recent) + 1} заказов за {self.window.seconds // 60} мин"))

        if not paid and amount > self.new_limit:
            sig.append(Signal("new_customer_big", 20, f"новый клиент, сумма {amount} > {self.new_limit}"))
        if paid:
            med = Decimal(str(statistics.median(Decimal(o["amount"]) for o in paid)))
            if med > 0 and amount > med * 3:
                sig.append(Signal("amount_spike", 25, f"сумма в {amount / med:.1f} раза выше обычной ({med})"))

        tail = [o for o in mine if o["status"] in PAID | UNPAID_END][-3:]
        if len(tail) == 3 and all(o["status"] in UNPAID_END for o in tail):
            sig.append(Signal("unpaid_streak", 15, "три последних счёта не оплачены"))

        captured = refunded = Decimal(0)
        for o in paid:
            for e in st.ledger(order_id=o["order_id"]):
                if e["type"] == "capture":
                    captured += Decimal(e["amount"])
                elif e["type"] == "refund":
                    refunded += Decimal(e["amount"])
        if len(paid) >= 2 and captured > 0 and refunded / captured > Decimal("0.3"):
            sig.append(Signal("refund_ratio", 20, f"возвраты {refunded / captured:.0%} от оплат"))

        if order.get("mandate_id"):
            m = st.get_mandate(order["mandate_id"])
            if m and m.get("kind", "intent") == "intent":
                try:
                    b = self.c.budget(order["mandate_id"])
                    limit = Decimal(b["budget"])
                    used = limit - Decimal(b["remaining"])
                    if limit > 0 and (used + amount) / limit > Decimal("0.8"):
                        sig.append(Signal("mandate_pressure", 10, f"после заказа мандат исчерпан на "
                                                                   f"{(used + amount) / limit:.0%}"))
                except Exception:
                    pass

        email = str((order.get("extra") or {}).get("email") or "")
        if "@" in email and email.rsplit("@", 1)[1].lower() in DISPOSABLE:
            sig.append(Signal("disposable_email", 15, f"одноразовая почта {email.rsplit('@', 1)[1]}"))

        h = now.astimezone(self.tz).hour
        q0, q1 = self.quiet
        if (q0 <= h or h < q1) if q0 > q1 else (q0 <= h < q1):
            sig.append(Signal("night", 5, f"заказ в {h:02d}:xx по времени магазина"))

        bulk = [i for i in order["cart"] if int(i.get("qty", 1)) >= self.bulk]
        if bulk:
            sig.append(Signal("bulk_qty", 10, f"{bulk[0]['qty']} шт. «{bulk[0].get('title', bulk[0].get('sku'))}»"))

        ch = channel_of(order["customer"])
        if ch != "chat":
            burst = [o for o in st.orders() if channel_of(o["customer"]) == ch
                     and now - _ts(o["created_at"]) <= self.window]
            if len(burst) >= self.channel_burst:
                sig.append(Signal("channel_burst", 20, f"{len(burst)} заказов через канал {ch} за "
                                                       f"{self.window.seconds // 60} мин"))

        try:                                   # Know Your Agent: the same key across every business
            from .kya import agent_of, registry
            fp = agent_of(self.c, order["customer"])
            if fp:
                for x in registry().reputation(fp, exclude_order=order["order_id"])["signals"]:
                    sig.append(Signal(x["code"], x["points"], x["why"]))
        except Exception:
            pass

        score = min(100, sum(s.points for s in sig))
        level = "high" if score >= self.review_at else "medium" if score >= self.warn_at else "low"
        return RiskVerdict(order["order_id"], score, level, sig)

    def assess(self, order: dict) -> RiskVerdict:
        """Score and persist the verdict on the order + audit (called by checkout)."""
        v = self.score(order)
        extra = dict(order.get("extra") or {})
        extra["risk"] = v.as_dict()
        self.c.store.update_order(order["order_id"], extra=extra)
        if v.level != "low":
            self.c.store.audit("risk", f"risk.{v.level}", {"order_id": order["order_id"], "score": v.score,
                                                           "signals": [s.code for s in v.signals]})
        return v

    def explain(self, order_id: str, timeout: float = 15.0) -> dict:
        order = self.c.store.get_order(order_id)
        v = (order.get("extra") or {}).get("risk") or self.score(order).as_dict()
        text = "; ".join(s["detail"] for s in v["signals"]) or "сигналов риска нет"
        out = {"explanation": f"Оценка {v['score']}/100 ({v['level']}): {text}.", "check": "", "by": "rules"}
        if self.llm and v["signals"]:
            try:
                from concurrent.futures import ThreadPoolExecutor
                ex = ThreadPoolExecutor(max_workers=1)
                fut = ex.submit(self.llm.json, EXPLAIN_SYSTEM,
                                str({"score": v["score"], "level": v["level"], "signals": v["signals"],
                                     "amount": order["amount"], "cart": order["cart"]}))
                ex.shutdown(wait=False)
                r = fut.result(timeout=timeout)
                if r.get("explanation"):
                    out = {"explanation": str(r["explanation"])[:600], "check": str(r.get("check", ""))[:300],
                           "by": "llm"}
            except Exception:
                pass
        out.update(score=v["score"], level=v["level"], signals=v["signals"])
        return out

    # --- agent view ------------------------------------------------------------
    def channels(self) -> list[dict]:
        """Per agent channel: orders, paid share, avg risk — to spot a misbehaving agent."""
        agg: dict[str, dict] = {}
        for o in self.c.store.orders():
            a = agg.setdefault(channel_of(o["customer"]), {"orders": 0, "paid": 0, "risk_sum": 0, "high": 0})
            a["orders"] += 1
            a["paid"] += o["status"] in PAID
            r = (o.get("extra") or {}).get("risk") or {}
            a["risk_sum"] += r.get("score", 0)
            a["high"] += r.get("level") == "high"
        return [{"channel": k, "orders": a["orders"], "paid_share": round(a["paid"] / a["orders"], 2),
                 "avg_risk": round(a["risk_sum"] / a["orders"], 1), "high": a["high"]}
                for k, a in sorted(agg.items())]


__all__ = ["RiskEngine", "RiskVerdict", "Signal", "channel_of"]
