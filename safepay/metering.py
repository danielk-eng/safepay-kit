"""Usage-based billing: meters -> one invoice per period through MCP `create_invoice`.

YooKassa has invoices, not meters. A business that bills by the fact (corporate visits, consultations,
API calls) records usage events here; at period close the agent turns the billable units into ONE
checkout and issues it through the same path as any order (mandate, risk, owner approval, intent store).

Merchant YAML:
  usage:
    meters:
      - {id: corp-visits, sku: corp-visit, title: ..., unit: посещение, free_units: 0, cap_units: 40,
         period_days: 30}
Rules (all in code, the model never counts):
  * an event is idempotent by `event_id` (a replay is a no-op, never a double charge);
  * units beyond `cap_units` in a period are refused and the owner is told (spending cap, like a mandate);
  * price per unit is the catalog price of `sku`; billable = max(0, used - free_units);
  * close is idempotent per (customer, meter, period): a retry returns the same order.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

from .commerce import CheckoutError, Result


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class Metering:
    def __init__(self, commerce, now=None):
        self.c = commerce
        self.now = now or _now

    @property
    def store(self):
        return self.c.store

    # --- config -----------------------------------------------------------
    def meters(self) -> dict[str, dict]:
        out = {}
        for m in (self.c.cfg.section("usage").get("meters") or []):
            item = self.c.cfg.item(m["sku"])
            if item is None:
                continue
            out[m["id"]] = {**m, "unit_price": str(item.price), "free_units": int(m.get("free_units", 0)),
                            "cap_units": int(m.get("cap_units", 0)) or None,
                            "period_days": int(m.get("period_days", 30)), "unit": m.get("unit", "ед.")}
        return out

    def usage_skus(self) -> set[str]:
        return {m["sku"] for m in self.meters().values()}

    def _meter(self, meter: str) -> dict:
        m = self.meters().get(meter)
        if not m:
            raise CheckoutError(f"нет такого метра: {meter}")
        return m

    # --- period state -------------------------------------------------------
    def _pkey(self, customer: str, meter: str) -> str:
        return f"usage:period:{meter}:{customer}"

    def period(self, customer: str, meter: str) -> dict:
        p = self.store.kv_get(self._pkey(customer, meter))
        if not p:
            p = {"n": 1, "start": _iso(self.now()), "units": 0, "events": []}
            self.store.kv_put(self._pkey(customer, meter), p)
        return p

    # --- record -------------------------------------------------------------
    def record(self, customer: str, meter: str, units: int, event_id: str, note: str = "",
               actor: str = "owner") -> dict:
        m = self._meter(meter)
        units = int(units)
        if units < 1:
            raise CheckoutError("units должно быть ≥ 1")
        if not event_id:
            raise CheckoutError("нужен event_id (идемпотентность)")
        seen = self.store.kv_get(f"usage:event:{meter}:{event_id}")
        if seen:
            return {"ok": True, "status": "duplicate", "message": "событие уже учтено, повтор не считаю",
                    **self.preview(customer, meter)}
        p = self.period(customer, meter)
        cap = m["cap_units"]
        if cap and p["units"] + units > cap:
            self.store.audit("guard", "usage.cap_refused", {"customer": customer, "meter": meter, "units": units,
                                                            "used": p["units"], "cap": cap, "event_id": event_id})
            self.store.send("owner", f"Лимит метра «{m['title']}» для {customer}: {p['units']}/{cap} "
                            f"{m['unit']} — событие {event_id} (+{units}) не учтено, нужен ваш пересмотр лимита.")
            return {"ok": False, "status": "cap_reached",
                    "message": f"превышен лимит периода {cap} {m['unit']}: учтено {p['units']}, событие не принято",
                    **self.preview(customer, meter)}
        p["units"] += units
        p["events"].append({"id": event_id, "units": units, "ts": _iso(self.now()), "note": note[:80]})
        self.store.kv_put(self._pkey(customer, meter), p)
        self.store.kv_put(f"usage:event:{meter}:{event_id}", {"customer": customer, "period": p["n"]})
        self.store.audit(actor, "usage.recorded", {"customer": customer, "meter": meter, "units": units,
                                                   "event_id": event_id, "period": p["n"]})
        return {"ok": True, "status": "recorded", **self.preview(customer, meter)}

    # --- preview ------------------------------------------------------------
    def preview(self, customer: str, meter: str) -> dict:
        m = self._meter(meter)
        p = self.period(customer, meter)
        billable = max(0, p["units"] - m["free_units"])
        amount = (Decimal(m["unit_price"]) * billable).quantize(Decimal("0.01"))
        ends = dt.datetime.fromisoformat(p["start"].replace("Z", "+00:00")) + dt.timedelta(days=m["period_days"])
        return {"customer": customer, "meter": meter, "title": m["title"], "unit": m["unit"],
                "period": p["n"], "period_start": p["start"], "period_end": _iso(ends),
                "used": p["units"], "free_units": m["free_units"], "cap_units": m["cap_units"],
                "billable": billable, "unit_price": str(Decimal(m["unit_price"]).quantize(Decimal("0.01"))),
                "amount": str(amount), "events": len(p["events"])}

    def due(self) -> list[dict]:
        """Periods whose end has passed (the autopilot closes them)."""
        out = []
        for key in self.store.kv_prefix("usage:period:"):
            _, _, meter, customer = key.split(":", 3)
            if meter not in self.meters():
                continue
            pv = self.preview(customer, meter)
            if pv["period_end"] <= _iso(self.now()) and pv["used"] > 0:
                out.append(pv)
        return out

    # --- close --------------------------------------------------------------
    def close(self, customer: str, meter: str, mandate_id: str | None = None, actor: str = "agent") -> Result:
        """Billable units of the current period -> one checkout -> MCP create_invoice (or owner approval)."""
        m = self._meter(meter)
        pv = self.preview(customer, meter)
        n = pv["period"]
        done = self.store.kv_get(f"usage:closed:{meter}:{customer}:{n}")
        if done:
            o = self.store.get_order(done["order_id"])
            return Result(True, o["status"], "период уже закрыт, счёт тот же",
                          {"order": self.c._public(o), "usage": done["usage"], "replayed": True, "url": o.get("url")})
        if pv["used"] == 0:
            return Result(True, "nothing_due", "в этом периоде нет событий", {"usage": pv})
        if pv["billable"] == 0:
            self._roll(customer, meter, n, None, pv)
            return Result(True, "nothing_due", "за период нечего выставлять (в пределах бесплатных единиц)",
                          {"usage": pv})
        r = self.c.create_checkout(customer, [{"sku": m["sku"], "qty": pv["billable"]}],
                                   idempotency_key=f"usage:{meter}:{customer}:{n}", mandate_id=mandate_id,
                                   usage=True)
        oid = r.data["order"]["order_id"]
        if Decimal(r.data["order"]["amount"]) != Decimal(pv["amount"]):   # catalog changed mid-period: fail closed
            self.c.cancel(oid, actor="guard")
            raise CheckoutError("сумма счёта не совпала с метром — счёт не выставлен")
        res = self.c.complete_checkout(oid, mandate_id)
        self._roll(customer, meter, n, oid, pv)
        self.store.audit(actor, "usage.period_closed", {"customer": customer, "meter": meter, "period": n,
                                                        "units": pv["used"], "billable": pv["billable"],
                                                        "amount": pv["amount"], "order_id": oid,
                                                        "status": res.status})
        if res.status == "awaiting_payment":
            self.store.send(customer, f"Счёт за период {pv['period_start'][:10]}–{pv['period_end'][:10]}: "
                            f"{m['title']} — {pv['billable']} × {pv['unit_price']} ₽ = {pv['amount']} ₽. "
                            f"Оплата: {res.data.get('url')}")
        res.data = {**(res.data or {}), "usage": pv}
        return res

    def _roll(self, customer: str, meter: str, n: int, order_id: str | None, pv: dict) -> None:
        self.store.kv_put(f"usage:closed:{meter}:{customer}:{n}", {"order_id": order_id, "usage": pv})
        self.store.kv_put(self._pkey(customer, meter), {"n": n + 1, "start": _iso(self.now()), "units": 0, "events": []})

    def tick(self, mandate_id: str | None = None) -> list[dict]:
        out = []
        for pv in self.due():
            try:
                r = self.close(pv["customer"], pv["meter"], mandate_id, actor="autopilot")
                out.append({"customer": pv["customer"], "meter": pv["meter"], "status": r.status,
                            "amount": pv["amount"], "order_id": (r.data.get("order") or {}).get("order_id")})
            except CheckoutError as e:
                out.append({"customer": pv["customer"], "meter": pv["meter"], "status": "error", "error": str(e)})
        return out

    def history(self) -> list[dict]:
        out = []
        for key, v in self.store.kv_prefix("usage:closed:").items():
            o = self.store.get_order(v["order_id"]) if v.get("order_id") else None
            out.append({**v["usage"], "order_id": v.get("order_id"), "status": o["status"] if o else "nothing_due"})
        return out

    def overview(self) -> dict:
        cur = []
        for key in self.store.kv_prefix("usage:period:"):
            _, _, meter, customer = key.split(":", 3)
            if meter in self.meters():
                pv = self.preview(customer, meter)
                if pv["used"]:
                    cur.append(pv)
        hist = self.history()
        billed = sum((Decimal(h["amount"]) for h in hist if h.get("order_id")), Decimal(0))
        return {"meters": list(self.meters().values()), "open": cur, "closed": hist,
                "billed_total": str(billed.quantize(Decimal("0.01")))}
