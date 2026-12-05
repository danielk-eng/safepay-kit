"""Marketplace split and seller payouts (#9).

One buyer payment per order (MCP invoice or REST payment), then the split is
pure bookkeeping until the owner approves a payout:

  seller share   = item total x (1 - commission)       per captured order line
  minus          refunds on that order, pro rata by line
  minus          refund reserve (refund_reserve_pct of earned) while orders are inside the refund window
  minus          payouts already made or pending
  = available    payable only after hold_days, and only >= min_payout

`propose(seller)` creates a "payout" card in the same approval gateway as refunds.
Approving it sends REST POST /payouts with an Idempotence-Key derived from the
approval id (mock in the sandbox; in production YooKassa payouts need a separate
payout-agent agreement and keys; without them the executor degrades to manual
and says so). The model can only propose; money leaves only on a human click.
"""
from __future__ import annotations

import datetime as dt
import uuid
from collections import defaultdict
from decimal import Decimal

PAID = {"completed", "refunded", "partially_refunded"}
Q = Decimal("0.01")


def _ts(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


class PayoutDesk:
    def __init__(self, commerce, now=None):
        self.c = commerce
        self.conf = commerce.cfg.section("marketplace")
        self.now = now or (lambda: dt.datetime.now(dt.timezone.utc))

    @property
    def enabled(self) -> bool:
        return bool(self.conf.get("sellers"))

    def sellers(self) -> dict:
        return self.conf.get("sellers") or {}

    def seller_of(self, sku: str) -> str | None:
        for sid, s in self.sellers().items():
            if sku in (s.get("skus") or []):
                return sid
        return None

    def _commission(self, sid: str) -> Decimal:
        s = self.sellers().get(sid, {})
        return Decimal(str(s.get("commission_pct", self.conf.get("commission_pct", 15)))) / 100

    # --- split -------------------------------------------------------------------
    def split(self, order: dict) -> list[dict]:
        """Per-seller lines of one order with refunds allocated pro rata."""
        total = Decimal(order["amount"])
        refunded = sum((Decimal(e["amount"]) for e in self.c.store.ledger(order_id=order["order_id"])
                        if e["type"] == "refund"), Decimal(0))
        by: dict[str, Decimal] = defaultdict(Decimal)
        for i in order["cart"]:
            by[self.seller_of(i["sku"]) or "_platform"] += Decimal(i["price"]) * i["qty"]
        out = []
        for sid, gross in by.items():
            ref = (refunded * gross / total).quantize(Q) if total else Decimal(0)
            fee = Decimal(0) if sid == "_platform" else (gross * self._commission(sid)).quantize(Q)
            fee_back = Decimal(0) if sid == "_platform" else (ref * self._commission(sid)).quantize(Q)
            out.append({"seller": sid, "gross": gross, "fee": fee - fee_back, "refunded": ref,
                        "net": gross - fee - (ref - fee_back)})
        return out

    def balances(self) -> dict[str, dict]:
        hold = dt.timedelta(days=int(self.conf.get("hold_days", 0)))
        window = dt.timedelta(days=int(self.c.cfg.section("refunds").get("window_days", 14)))
        reserve_pct = Decimal(str(self.conf.get("refund_reserve_pct", 10))) / 100
        now = self.now()
        bal = {sid: {"seller": sid, "name": s.get("name", sid), "earned": Decimal(0), "held": Decimal(0),
                     "fees": Decimal(0), "refunded": Decimal(0), "in_window": Decimal(0),
                     "paid_out": Decimal(0), "pending": Decimal(0), "orders": 0}
               for sid, s in self.sellers().items()}
        for o in self.c.store.orders():
            if o["status"] not in PAID:
                continue
            cap = [e for e in self.c.store.ledger(order_id=o["order_id"]) if e["type"] == "capture"]
            at = _ts(cap[0]["ts"]) if cap else _ts(o["updated_at"])
            for line in self.split(o):
                b = bal.get(line["seller"])
                if not b:
                    continue
                b["orders"] += 1
                b["fees"] += line["fee"]
                b["refunded"] += line["refunded"]
                if now - at < hold:
                    b["held"] += line["net"]
                else:
                    b["earned"] += line["net"]
                if now - at < window:
                    b["in_window"] += line["net"]
        for p in self.history():
            b = bal.get(p["seller"])
            if b and p["status"] in ("succeeded", "executed"):
                b["paid_out"] += Decimal(p["amount"])
            elif b and p["status"] in ("pending", "waiting_manual_execution"):   # reserved, not yet paid
                b["pending"] += Decimal(p["amount"])
        for ap in self.c.store.approvals("pending"):
            if ap["kind"] == "payout":
                sid = ap["order_id"].split(":", 1)[1]
                if sid in bal:
                    bal[sid]["pending"] += Decimal(ap["amount"])
        for b in bal.values():
            b["reserve"] = (b["in_window"] * reserve_pct).quantize(Q)
            b["available"] = max(Decimal(0), b["earned"] - b["reserve"] - b["paid_out"] - b["pending"])
            for k in ("earned", "held", "fees", "refunded", "in_window", "paid_out", "pending", "reserve",
                      "available"):
                b[k] = str(Decimal(b[k]).quantize(Q))
        return bal

    # --- payouts ------------------------------------------------------------------
    def history(self) -> list[dict]:
        return sorted(self.c.store.kv_prefix("payout:").values(), key=lambda p: p["created_at"])

    def propose(self, seller: str, amount: str | None = None, requested_by: str = "agent") -> dict:
        from .approvals import ApprovalGateway
        b = self.balances().get(seller)
        if not b:
            return {"ok": False, "error": "продавец не найден"}
        avail = Decimal(b["available"])
        amt = Decimal(amount) if amount else avail
        minimum = Decimal(str(self.conf.get("min_payout", "0")))
        if amt <= 0 or amt > avail:
            return {"ok": False, "error": f"доступно к выплате {avail} ₽", "balance": b}
        if amt < minimum:
            return {"ok": False, "error": f"минимальная выплата {minimum} ₽, доступно {avail} ₽", "balance": b}
        dest = self.sellers()[seller].get("payout", {})
        ap = ApprovalGateway(self.c).propose(
            "payout", f"seller:{seller}", str(amt.quantize(Q)),
            f"Выплата продавцу {b['name']}: {amt.quantize(Q)} ₽ на {dest.get('type', '?')}",
            "approve", f"заработано {b['earned']}, резерв {b['reserve']}, выплачено {b['paid_out']}",
            requested_by)
        return {"ok": True, "approval_id": ap["approval_id"], "amount": ap["amount"], "balance": b}

    def execute(self, ap: dict, owner: str) -> dict:
        """Called by the approval gateway after the owner approved. Re-validates the balance first."""
        from .approvals import rest_api
        sid = ap["order_id"].split(":", 1)[1]
        seller = self.sellers().get(sid)
        amt = Decimal(ap["amount"])
        b = self.balances().get(sid)
        # the approval itself is no longer pending, so `available` already excludes it
        if not seller or not b or amt > Decimal(b["available"]):
            return {"status": "failed", "error": f"доступно {b['available'] if b else 0} ₽"}
        dest = dict(seller.get("payout") or {})
        kind = dest.get("type", "bank_card")
        data = {"type": kind}
        if kind == "bank_card":
            data["card"] = {"number": dest.get("card_token") or "5555555555554477"}   # sandbox test card
        elif kind == "yoo_money":
            data["account_number"] = dest.get("account_token") or "41001614575714"     # sandbox wallet
        else:
            data.update(phone=dest.get("phone_token") or "79000000000", bank_id=dest.get("bank_id", "100000000111"))
        key = f"payout-{ap['approval_id']}-{uuid.uuid5(uuid.NAMESPACE_OID, ap['approval_id']).hex[:12]}"
        mode, api = rest_api(self.c.store)
        if mode == "live":
            # payouts use a separate payout-agent agreement and keys, never the shop secret
            import os
            from .rest import YooKassaREST
            agent, secret = os.environ.get("YOOKASSA_PAYOUT_AGENT_ID"), os.environ.get("YOOKASSA_PAYOUT_SECRET")
            mode, api = ("live", YooKassaREST(agent, secret)) if agent and secret else ("manual", None)
        rec = {"id": "PO-" + uuid.uuid4().hex[:8].upper(), "seller": sid, "amount": str(amt), "type": kind,
               "approval_id": ap["approval_id"], "mode": mode,
               "created_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        if api is None:
            rec["status"] = "waiting_manual_execution"
        else:
            try:
                r = api.payout({"value": str(amt), "currency": self.c.cfg.currency}, data,
                               f"Выплата {seller.get('name', sid)}"[:128], key, metadata={"seller": sid})
                rec.update(status=r.get("status", "pending"), payout_id=r.get("id"))
            except Exception as e:
                rec.update(status="failed", error=str(e)[:200])
        if rec["status"] != "failed":
            self.c.store.kv_put(f"payout:{rec['id']}", rec)
        self.c.store.audit("gateway", "payout.executed", {k: rec.get(k) for k in ("id", "seller", "amount", "status",
                                                                                  "mode", "payout_id")})
        return rec


__all__ = ["PayoutDesk"]
