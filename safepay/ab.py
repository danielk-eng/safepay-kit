"""Live A/B of dunning: smart agent vs the fixed schedule, on the shop's own invoices.

Assignment is deterministic (sha256(experiment|order_id)) and intent-to-treat (every invoiced
order is in its arm, including ones paid before any reminder), recorded on the order the
first time the autopilot sees it, so a restart or a second serverless instance never
flips an order between arms. The report compares arms on paid share with a Wilson
interval per arm and a Newcombe interval for the difference, and says plainly when the
sample is too small to conclude (power for a +10 p.p. effect at the observed base rate).
"""
from __future__ import annotations

import hashlib
import math
import statistics
from datetime import datetime, timezone

Z = 1.959963984540054


def config(cfg) -> dict:
    ab = (cfg.section("dunning").get("ab") or {})
    return {"enabled": bool(ab.get("enabled", False)), "experiment": str(ab.get("experiment", "dunning-ab-1")),
            "control_share": float(ab.get("control_share", 0.5))}


def arm_for(order_id: str, experiment: str, control_share: float = 0.5) -> str:
    h = int(hashlib.sha256(f"{experiment}|{order_id}".encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    return "fixed" if h < control_share else "smart"


def assign(store, order: dict, cfg) -> str | None:
    """Arm of this order (sticky). None when the experiment is off."""
    c = config(cfg)
    if not c["enabled"]:
        return None
    extra = dict(order.get("extra") or {})
    got = extra.get("ab")
    if got and got.get("experiment") == c["experiment"]:
        return got["arm"]
    arm = arm_for(order["order_id"], c["experiment"], c["control_share"])
    extra["ab"] = {"experiment": c["experiment"], "arm": arm}
    store.update_order(order["order_id"], extra=extra)
    return arm


def wilson(k: int, n: int) -> tuple[float, float]:
    if n == 0:
        return 0.0, 1.0
    p = k / n
    d = 1 + Z * Z / n
    c = (p + Z * Z / (2 * n)) / d
    h = Z * math.sqrt(p * (1 - p) / n + Z * Z / (4 * n * n)) / d
    return max(0.0, c - h), min(1.0, c + h)


def newcombe(k1: int, n1: int, k2: int, n2: int) -> tuple[float, float]:
    """95% CI for p1 - p2 (Newcombe hybrid score)."""
    p1, p2 = (k1 / n1 if n1 else 0), (k2 / n2 if n2 else 0)
    l1, u1 = wilson(k1, n1)
    l2, u2 = wilson(k2, n2)
    d = p1 - p2
    return d - math.sqrt((p1 - l1) ** 2 + (u2 - p2) ** 2), d + math.sqrt((u1 - p1) ** 2 + (p2 - l2) ** 2)


def n_needed(p: float, lift: float = 0.10) -> int:
    """Per-arm sample for 80% power, two-sided 5%, to detect +lift over base p."""
    p = min(max(p, 0.05), 0.85)
    q = p + lift
    zb = 0.8416
    return math.ceil(((Z * math.sqrt(2 * ((p + q) / 2) * (1 - (p + q) / 2)) + zb * math.sqrt(p * (1 - p) + q * (1 - q)))
                      ** 2) / lift ** 2)


def _ts(s: str) -> datetime:
    return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def report(store, cfg, orders: list[dict] | None = None) -> dict:
    c = config(cfg)
    arms = {a: {"invoices": 0, "paid": 0, "touches": 0, "hours_to_pay": []} for a in ("smart", "fixed")}
    for o in orders if orders is not None else store.orders():
        if not o.get("invoice_id"):
            continue            # never invoiced: not in the experiment
        ab = (o.get("extra") or {}).get("ab") or {}
        # intent-to-treat: the arm is a pure function of the order id, so invoices paid before the
        # first reminder count in their arm too (otherwise the fast payers would vanish from both arms)
        arm = ab["arm"] if ab.get("experiment") == c["experiment"] else arm_for(o["order_id"], c["experiment"],
                                                                                  c["control_share"])
        a = arms[arm]
        if o["status"] in ("awaiting_payment",):
            continue        # outcome not known yet
        a["invoices"] += 1
        a["touches"] += int(o.get("reminders_sent") or 0)
        if o["status"] == "completed":
            a["paid"] += 1
            if o.get("updated_at") and o.get("created_at"):
                a["hours_to_pay"].append((_ts(o["updated_at"]) - _ts(o["created_at"])).total_seconds() / 3600)
    out = {"experiment": c["experiment"], "enabled": c["enabled"], "control_share": c["control_share"], "arms": {}}
    for name, a in arms.items():
        n, k = a["invoices"], a["paid"]
        lo, hi = wilson(k, n)
        out["arms"][name] = {"invoices": n, "paid": k, "paid_share": round(k / n, 3) if n else None,
                             "ci95": [round(lo, 3), round(hi, 3)],
                             "touches_per_invoice": round(a["touches"] / n, 2) if n else None,
                             "median_hours_to_pay": round(statistics.median(a["hours_to_pay"]), 2)
                             if a["hours_to_pay"] else None}
    s, f = arms["smart"], arms["fixed"]
    lo, hi = newcombe(s["paid"], s["invoices"], f["paid"], f["invoices"])
    base = (f["paid"] / f["invoices"]) if f["invoices"] else 0.5
    need = n_needed(base)
    out["diff_pp"] = round(((s["paid"] / s["invoices"]) - base) * 100, 1) if s["invoices"] and f["invoices"] else None
    out["diff_ci95_pp"] = [round(lo * 100, 1), round(hi * 100, 1)]
    out["needed_per_arm_for_10pp"] = need
    if min(s["invoices"], f["invoices"]) < 10:
        out["verdict"] = (f"мало данных: закрыто {s['invoices']} + {f['invoices']} счетов, для эффекта +10 п.п. "
                          f"нужно ~{need} на ветку")
    elif lo > 0:
        out["verdict"] = f"умный дожим лучше: +{out['diff_pp']} п.п. (95% ДИ {out['diff_ci95_pp'][0]}…{out['diff_ci95_pp'][1]})"
    elif hi < 0:
        out["verdict"] = f"умный дожим хуже: {out['diff_pp']} п.п. — стоит вернуть расписание"
    else:
        out["verdict"] = f"разница не доказана: {out['diff_pp']} п.п., 95% ДИ {out['diff_ci95_pp'][0]}…{out['diff_ci95_pp'][1]}"
    return out
