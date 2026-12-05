"""Know Your Agent: one registry of buyer agents across every business on this runtime.

YooKassa sees payments, not agents. An agent here is identified by its Ed25519 public key (the key a
business lists under `x402.agents`), not by the name it claims: the same key at two businesses is the
same agent, whatever key id each business gave it. For each agent the registry keeps (shared store `kya`):
  * where it is known (merchant -> key id), verified requests and signature failures per business;
  * owner blocks; blocked by >= `quarantine_after` businesses -> quarantined at EVERY business;
  * a runtime-wide velocity window (verified requests per minute across all businesses).
Reputation (orders / paid / unpaid / refunds) is read from each business's own orders, never stored twice.
It feeds the risk engine: an agent that leaves invoices unpaid at two businesses is sent to the owner
before the third business issues a payment object.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import time
from collections.abc import Callable

PAID = {"completed", "refunded", "partially_refunded"}
UNPAID_END = {"expired", "canceled"}


def fingerprint(pub_b64: str) -> str:
    raw = base64.urlsafe_b64decode(pub_b64 + "=" * (-len(pub_b64) % 4))
    return hashlib.sha256(raw).hexdigest()[:16]


def agent_kid(customer: str) -> str | None:
    """Key id of the signed agent behind an order: x402:<kid> or acp:sig.<kid>:<buyer>."""
    if customer.startswith("x402:"):
        return customer.split(":", 1)[1] or None
    if customer.startswith("acp:sig."):
        return customer.split(":")[1][4:] or None
    if customer.startswith("sig."):
        return customer[4:].split(":")[0] or None
    return None


def agent_of(com, customer: str) -> str | None:
    """Fingerprint of the agent behind an order of this business, or None (chat / anonymous)."""
    from .x402 import agent_keys
    kid = agent_kid(customer)
    pub = agent_keys(com).get(kid) if kid else None
    return fingerprint(pub) if pub else None


class Registry:
    def __init__(self, store, resolver: Callable | None = None, now: Callable[[], float] | None = None,
                 velocity_per_min: int = 30, quarantine_after: int = 2):
        self.store = store
        self.resolver = resolver
        self.now = now or time.time
        self.velocity = velocity_per_min
        self.quarantine_after = quarantine_after
        self._stores: dict[str, object] = {}

    # --- records -----------------------------------------------------------
    def _get(self, fp: str) -> dict:
        return self.store.kv_get(f"kya:agent:{fp}") or {"fp": fp, "first_seen": self.now(), "businesses": {},
                                                        "verified": {}, "sig_failures": {}, "blocked_by": [],
                                                        "recent": []}

    def _put(self, rec: dict) -> None:
        self.store.kv_put(f"kya:agent:{rec['fp']}", rec)

    def _learn(self, com, kid: str, fp: str, rec: dict) -> None:
        mid = com.cfg.merchant_id
        self._stores[mid] = com.store
        rec["businesses"][mid] = kid

    def admit(self, com, kid: str, pub: str) -> tuple[bool, str]:
        """Called after a valid signature. Refuses blocked/quarantined agents and runtime-wide bursts."""
        fp = fingerprint(pub)
        rec = self._get(fp)
        self._learn(com, kid, fp, rec)
        mid = com.cfg.merchant_id
        if len(rec["blocked_by"]) >= self.quarantine_after:
            self._put(rec)
            return False, f"agent quarantined: blocked by {len(rec['blocked_by'])} businesses"
        if mid in rec["blocked_by"]:
            self._put(rec)
            return False, "agent blocked by the owner of this business"
        now = self.now()
        rec["recent"] = [t for t in rec["recent"] if now - t < 60] + [now]
        if len(rec["recent"]) > self.velocity:
            self._put(rec)
            return False, f"agent velocity: {len(rec['recent'])} requests/min across businesses > {self.velocity}"
        rec["verified"][mid] = rec["verified"].get(mid, 0) + 1
        self._put(rec)
        return True, ""

    def failed(self, com, kid: str, pub: str, why: str) -> None:
        fp = fingerprint(pub)
        rec = self._get(fp)
        self._learn(com, kid, fp, rec)
        mid = com.cfg.merchant_id
        rec["sig_failures"][mid] = rec["sig_failures"].get(mid, 0) + 1
        self._put(rec)

    def block(self, merchant_id: str, fp: str, blocked: bool = True) -> dict:
        rec = self._get(fp)
        if blocked and merchant_id not in rec["blocked_by"]:
            rec["blocked_by"].append(merchant_id)
        if not blocked and merchant_id in rec["blocked_by"]:
            rec["blocked_by"].remove(merchant_id)
        self._put(rec)
        return self.reputation(fp)

    # --- reputation --------------------------------------------------------
    def _store_of(self, mid: str):
        if mid in self._stores:
            return self._stores[mid]
        if self.resolver:
            try:
                return self.resolver(mid)
            except Exception:
                return None
        return None

    def stats(self, fp: str, exclude_order: str | None = None) -> dict:
        rec = self._get(fp)
        per = {}
        for mid, kid in rec["businesses"].items():
            st = self._store_of(mid)
            if st is None:
                continue
            orders = [o for o in st.orders() if agent_kid(o["customer"]) == kid and o["order_id"] != exclude_order]
            paid = sum(o["status"] in PAID for o in orders)
            unpaid = sum(o["status"] in UNPAID_END for o in orders)
            refunds = sum(o["status"] in ("refunded", "partially_refunded") for o in orders)
            per[mid] = {"kid": kid, "orders": len(orders), "paid": paid, "unpaid": unpaid, "refunds": refunds,
                        "verified": rec["verified"].get(mid, 0), "sig_failures": rec["sig_failures"].get(mid, 0)}
        return per

    def reputation(self, fp: str, exclude_order: str | None = None) -> dict:
        rec = self._get(fp)
        per = self.stats(fp, exclude_order)
        tot = {k: sum(p[k] for p in per.values()) for k in ("orders", "paid", "unpaid", "refunds", "verified",
                                                             "sig_failures")}
        unpaid_biz = sum(1 for p in per.values() if p["unpaid"] > 0)
        ended = tot["paid"] + tot["unpaid"]
        ratio = tot["unpaid"] / ended if ended else 0.0
        signals = []
        if tot["unpaid"] >= 3 and ratio >= 0.5:
            signals.append({"code": "agent_unpaid_across", "points": 60 if unpaid_biz >= 2 else 30,
                            "why": f"агент не оплатил {tot['unpaid']} из {ended} счетов в {unpaid_biz} бизнесах"})
        if tot["sig_failures"] >= 3:
            signals.append({"code": "agent_sig_failures", "points": 15,
                            "why": f"{tot['sig_failures']} неверных подписей от этого ключа"})
        if len(rec["blocked_by"]) >= self.quarantine_after:
            level = "quarantined"
        elif rec["blocked_by"]:
            level = "blocked_somewhere"
        elif signals and signals[0]["code"] == "agent_unpaid_across":
            level = "risky"
        elif tot["paid"] >= 3 and ratio < 0.2:
            level = "trusted"
        else:
            level = "new"
        return {"fp": fp, "level": level, "businesses": len(rec["businesses"]), "per_business": per,
                "totals": tot, "unpaid_ratio": round(ratio, 3), "blocked_by": rec["blocked_by"],
                "signals": signals, "first_seen": dt.datetime.fromtimestamp(rec["first_seen"], dt.UTC)
                .strftime("%Y-%m-%dT%H:%M:%SZ")}

    def overview(self, com=None) -> list[dict]:
        out = []
        mid = com.cfg.merchant_id if com else None
        from .x402 import agent_keys
        known = {fingerprint(p): k for k, p in agent_keys(com).items()} if com else {}
        for key in self.store.kv_prefix("kya:agent:"):
            fp = key.split(":")[-1]
            r = self.reputation(fp)
            if mid and fp not in known and mid not in self._get(fp)["businesses"]:
                continue
            r["kid_here"] = known.get(fp)
            r["blocked_here"] = mid in r["blocked_by"] if mid else False
            out.append(r)
        for fp, kid in known.items():          # listed by this business but never seen yet
            if not any(o["fp"] == fp for o in out):
                out.append({"fp": fp, "level": "new", "businesses": 0, "kid_here": kid, "totals": {},
                            "per_business": {}, "signals": [], "blocked_by": [], "blocked_here": False})
        return out


_REG: Registry | None = None


def registry() -> Registry:
    global _REG
    if _REG is None:
        from .store import store_for
        _REG = Registry(store_for("kya"))
    return _REG


def set_registry(reg: Registry | None) -> None:
    global _REG
    _REG = reg
