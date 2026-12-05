"""Subscriptions and recurring charges under a recurring mandate, with smart retries.

MCP has no recurring payments by design, so recurring runs through REST
(mock until the secret key is set):

1. ``subscribe`` — the first charge is a normal checkout paid by card through
   REST with ``save_payment_method`` and a 54-FZ receipt. Paying it is the
   customer's consent.
2. On ``payment.succeeded`` with a saved method the owner key signs a
   *recurring mandate*: customer, plan, max amount, period, payment method,
   consent reference, expiry.
3. ``tick`` charges due subscriptions with ``payment_method_id``. Every charge is
   checked against the mandate (signature, amount, period, revocation, expiry),
   goes through the intent store (one charge per period and attempt, the same
   Idempotence-Key on retries), the ledger and the event gateway.
4. Declines are retried *smartly* by reason: soft declines move to the next
   likely payday, hard declines stop at once and ask the customer to update
   the card. After the last retry the subscription is past_due -> canceled.
"""
from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Callable

from .commerce import Commerce, Result
from .mandates import cart_hash, check_recurring_mandate, new_recurring_mandate
from .mcp_client import MCPError

SOFT = {"insufficient_funds", "issuer_unavailable", "general_decline", "payment_method_limit_exceeded",
        "internal_timeout"}
HARD = {"card_expired", "permission_revoked", "invalid_card_number", "invalid_csc", "fraud_suspected",
        "country_forbidden", "payment_method_restricted", "3d_secure_failed"}


def _iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(s: str) -> dt.datetime:
    return dt.datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)


@dataclass
class RetryDecision:
    retry: bool
    at: dt.datetime | None
    why: str


def plan_retry(reason: str, attempt: int, now: dt.datetime, paydays: tuple[int, ...] = (5, 20),
               max_attempts: int = 4) -> RetryDecision:
    """Smart retry: hard declines never retry; soft ones go to the next payday within a week,
    otherwise back off 1/3/5 days; attempt counts from 1."""
    if reason in HARD:
        return RetryDecision(False, None, f"жёсткий отказ ({reason}): нужна новая карта")
    if attempt >= max_attempts:
        return RetryDecision(False, None, f"исчерпаны {max_attempts} попытки")
    backoff = [1, 3, 5][min(attempt - 1, 2)]
    if reason == "insufficient_funds":
        for add in range(1, 8):
            d = now + dt.timedelta(days=add)
            if d.day in paydays:
                at = d.replace(hour=7, minute=0, second=0, microsecond=0)   # 10:00 МСК
                return RetryDecision(True, at, f"нет средств: повтор в день зарплаты {at:%d.%m}")
    at = now + dt.timedelta(days=backoff)
    return RetryDecision(True, at, f"мягкий отказ ({reason}): повтор через {backoff} дн.")


class Billing:
    def __init__(self, commerce: Commerce, now: Callable[[], dt.datetime] | None = None):
        self.c = commerce
        self.now = now or (lambda: dt.datetime.now(dt.timezone.utc))
        commerce.events.handlers.append(self._on_event)

    @property
    def store(self):
        return self.c.store

    # --- plans & state ---------------------------------------------------------
    def plans(self) -> dict[str, dict]:
        out = {}
        for p in self.c.cfg.section("subscriptions").get("plans", []):
            item = self.c.cfg.item(p["sku"])
            if item:
                out[p["id"]] = {"id": p["id"], "title": p.get("title", item.title), "sku": p["sku"],
                                "price": str(item.price), "period_days": int(p.get("period_days", 30))}
        return out

    def _policy(self) -> dict:
        sec = self.c.cfg.section("subscriptions")
        return {"paydays": tuple(sec.get("paydays", [5, 20])), "max_attempts": int(sec.get("max_attempts", 4))}

    def get(self, sub_id: str) -> dict | None:
        return self.store.kv_get(f"sub:{sub_id}")

    def _save(self, sub: dict) -> dict:
        self.store.kv_put(f"sub:{sub['id']}", sub)
        return sub

    def all(self, customer: str | None = None) -> list[dict]:
        subs = list(self.store.kv_prefix("sub:").values())
        return [s for s in subs if not customer or s["customer"] == customer]

    # --- subscribe ---------------------------------------------------------------
    def subscribe(self, customer: str, plan_id: str, email: str | None, mandate_id: str | None = None) -> Result:
        plan = self.plans().get(plan_id)
        if not plan:
            return Result(False, "denied", f"нет тарифа {plan_id}; доступны: {', '.join(self.plans())}")
        for s in self.all(customer):
            if s["plan_id"] == plan_id and s["status"] in ("pending_first_payment", "active", "past_due"):
                return Result(True, s["status"], "подписка уже оформлена", {"subscription": s})
        if not email:
            return Result(False, "needs_input", "для подписки нужен email для чеков 54-ФЗ")
        sub_id = "SUB-" + uuid.uuid4().hex[:6].upper()
        r = self.c.create_checkout(customer, [{"sku": plan["sku"], "qty": 1}], idempotency_key=f"sub-first:{sub_id}",
                                   mandate_id=mandate_id)
        oid = r.data["order"]["order_id"]
        self.store.update_order(oid, extra={"save_method": True, "subscription": sub_id, "email": email})
        sub = self._save({"id": sub_id, "customer": customer, "plan_id": plan_id, "amount": plan["price"],
                          "period_days": plan["period_days"], "email": email, "status": "pending_first_payment",
                          "first_order": oid, "mandate_id": None, "payment_method_id": None, "period": 0,
                          "attempt": 0, "last_charge_at": None, "next_charge_at": None, "history": [],
                          "created_at": _iso(self.now())})
        done = self.c.complete_checkout(oid, flow="rest_payment", customer_email=email)
        self.store.audit("billing", "subscription.created", {"subscription": sub_id, "plan": plan_id,
                                                             "order_id": oid, "status": done.status})
        return Result(done.ok, done.status, "первый платёж подписки создан" if done.ok else done.message,
                      {"subscription": sub, "url": done.data.get("url"), "order": done.data.get("order")})

    def _on_event(self, ev: dict) -> None:
        if not ev["type"].startswith("payment.") or ev["type"] != "payment.succeeded" or not ev.get("order_id"):
            return
        order = self.store.get_order(ev["order_id"])
        sub_id = (order.get("extra") or {}).get("subscription") if order else None
        sub = self.get(sub_id) if sub_id else None
        if not sub or sub["status"] != "pending_first_payment" or sub["first_order"] != order["order_id"]:
            return
        pm = (ev.get("data") or {}).get("payment_method_id") or (order.get("extra") or {}).get("payment_method_id")
        if not pm:
            sub["status"] = "needs_card"
            self._save(sub)
            return
        plan = self.plans()[sub["plan_id"]]
        m = new_recurring_mandate(self.c.signer, self.c.cfg.merchant_id, customer=sub["customer"],
                                  plan_id=plan["id"], sku=plan["sku"], max_amount=Decimal(plan["price"]),
                                  period_days=plan["period_days"], payment_method_id=pm,
                                  consent_payment_id=ev["object_id"],
                                  consent_text=f"Согласие на списание {plan['price']} ₽ раз в {plan['period_days']} дн. "
                                               f"за «{plan['title']}» до отмены")
        self.store.save_mandate(m)
        now = self.now()
        sub.update(status="active", mandate_id=m["id"], payment_method_id=pm, period=1, last_charge_at=_iso(now),
                   next_charge_at=_iso(now + dt.timedelta(days=plan["period_days"])))
        sub["history"].append({"at": _iso(now), "event": "activated", "order_id": order["order_id"]})
        self._save(sub)
        self.store.audit("billing", "subscription.activated", {"subscription": sub["id"], "mandate": m["id"]})
        self.store.send(sub["customer"], f"Подписка «{plan['title']}» оформлена. Следующее списание "
                                         f"{plan['price']} ₽ — {sub['next_charge_at'][:10]}. Отменить можно в любой момент.")

    # --- recurring charges ---------------------------------------------------------
    def tick(self, now: dt.datetime | None = None) -> dict:
        now = now or self.now()
        rep = {"charged": [], "declined": [], "retry_scheduled": [], "canceled": [], "skipped": []}
        for sub in self.all():
            if sub["status"] in ("active", "past_due") and sub.get("next_charge_at") and _parse(sub["next_charge_at"]) <= now:
                self._charge(sub, now, rep)
        if any(rep.values()):
            self.store.audit("billing", "tick", {k: len(v) for k, v in rep.items()})
        return rep

    def _charge(self, sub: dict, now: dt.datetime, rep: dict) -> None:
        from .approvals import rest_api
        mode, api = rest_api(self.store)
        if api is None:
            rep["skipped"].append(f"{sub['id']}: REST недоступен")
            return
        m = self.store.get_mandate(sub["mandate_id"])
        chk = check_recurring_mandate(self.c.signer, m, amount=Decimal(sub["amount"]),
                                      last_charge_at=sub["last_charge_at"] if sub["attempt"] == 0 else None, now=now)
        if not chk.ok:
            rep["skipped"].append(f"{sub['id']}: {'; '.join(chk.reasons)}")
            self.store.audit("policy", "recurring.denied", {"subscription": sub["id"], "reasons": chk.reasons})
            return
        plan = self.plans()[sub["plan_id"]]
        item = self.c.cfg.item(plan["sku"])
        cart = [{"sku": item.sku, "title": item.title, "price": str(item.price), "qty": 1}]
        key = f"sub:{sub['id']}:{sub['period']}:{sub['attempt']}"
        order, _ = self.store.create_order(key, sub["customer"], cart, cart_hash(cart), sub["amount"],
                                           self.c.cfg.currency, mandate_id=m["id"])
        if order["status"] != "ready_for_payment":
            return
        order = self.c._move(order, "complete_in_progress", flow="recurring",
                             extra={"subscription": sub["id"], "period": sub["period"], "attempt": sub["attempt"]})
        from .rest import build_receipt

        def call(op, args):
            try:
                return api.charge_saved(m["payment_method_id"], {"value": sub["amount"], "currency": order["currency"]},
                                        f"Подписка {plan['title']} · {order['order_id']}", key,
                                        receipt=build_receipt(order, customer_email=sub["email"]),
                                        metadata={"order_id": order["order_id"], "subscription": sub["id"]})
            except Exception as e:
                raise MCPError(str(e), transient="timeout" in str(e).lower()) from e

        out = self.c.intents.run(order, "rest.charge_saved", {"pm": m["payment_method_id"], "amount": sub["amount"]},
                                 call, attempt=0)
        if out.state not in ("done", "replayed"):
            self.c._move(order, "unknown" if out.state == "unknown" else "canceled")
            rep["skipped"].append(f"{sub['id']}: {out.error}")
            return
        p = out.result or {}
        order = self.c._move(order, "awaiting_payment", invoice_id=p["id"], payment_id=p["id"])
        self.store.post(order["order_id"], "reserve", order["amount"], m["id"], ref=p["id"])
        self.c.events.emit("rest", "payment", p["id"], p["status"], order["order_id"],
                           {"payment_id": p["id"], "recurring": True, "reason":
                            (p.get("cancellation_details") or {}).get("reason")})
        if p["status"] == "succeeded":
            sub.update(status="active", attempt=0, period=sub["period"] + 1, last_charge_at=_iso(now),
                       next_charge_at=_iso(_parse(sub["next_charge_at"]) + dt.timedelta(days=sub["period_days"])
                                           if sub["attempt"] == 0 else now + dt.timedelta(days=sub["period_days"])))
            sub["history"].append({"at": _iso(now), "event": "charged", "order_id": order["order_id"]})
            rep["charged"].append(sub["id"])
            self.store.send(sub["customer"], f"Списали {sub['amount']} ₽ за «{plan['title']}», чек отправлен на "
                                             f"{sub['email']}. Следующее списание {sub['next_charge_at'][:10]}.")
        else:
            reason = (p.get("cancellation_details") or {}).get("reason", "general_decline")
            attempt = sub["attempt"] + 1
            d = plan_retry(reason, attempt, now, **self._policy())
            sub["history"].append({"at": _iso(now), "event": "declined", "reason": reason, "decision": d.why})
            rep["declined"].append(sub["id"])
            if d.retry:
                sub.update(status="past_due", attempt=attempt, next_charge_at=_iso(d.at))
                rep["retry_scheduled"].append(f"{sub['id']} → {d.at:%d.%m %H:%M}")
                self.store.send(sub["customer"], f"Не получилось списать {sub['amount']} ₽ за «{plan['title']}» "
                                                 f"({reason}). Попробуем ещё раз {d.at:%d.%m}; доступ пока сохраняем.")
            else:
                sub.update(status="canceled" if reason not in HARD else "needs_card", attempt=attempt,
                           next_charge_at=None)
                rep["canceled"].append(sub["id"])
                self.store.send(sub["customer"], f"Списание за «{plan['title']}» не прошло ({reason}). {d.why}. "
                                                 "Напишите, и я пришлю ссылку, чтобы обновить карту.")
            self.store.audit("billing", "recurring.declined", {"subscription": sub["id"], "reason": reason,
                                                               "decision": d.why})
        self._save(sub)

    def cancel(self, sub_id: str, actor: str) -> Result:
        sub = self.get(sub_id)
        if not sub:
            return Result(False, "denied", "подписка не найдена")
        if sub.get("mandate_id"):
            self.store.revoke_mandate(sub["mandate_id"])
        sub.update(status="canceled", next_charge_at=None)
        sub["history"].append({"at": _iso(self.now()), "event": "canceled", "by": actor})
        self._save(sub)
        self.store.audit(actor, "subscription.canceled", {"subscription": sub_id})
        return Result(True, "canceled", "подписка отменена, списаний больше не будет", {"subscription": sub})

    def stats(self) -> dict:
        subs = self.all()
        by = {}
        for s in subs:
            by[s["status"]] = by.get(s["status"], 0) + 1
        mrr = sum((Decimal(s["amount"]) * Decimal(30) / Decimal(s["period_days"]) for s in subs
                   if s["status"] in ("active", "past_due")), Decimal(0))
        return {"subscriptions": len(subs), "by_status": by, "mrr": str(mrr.quantize(Decimal("0.01")))}
