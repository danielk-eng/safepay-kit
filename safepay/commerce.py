"""ACP-like agent checkout over the YooKassa MCP, with an explicit state machine.

  ready_for_payment ──complete──► complete_in_progress ──MCP ok──► awaiting_payment ──event──► completed
        │   ▲                            │                                │                       │
        │   └── update_cart              ├─timeout──► unknown ──resolve──┘                       ├─► refunded
        ├──outside mandate──► pending_approval ──owner ok──► complete_in_progress                 └─► partially_refunded
        └──cancel──► canceled            └─MCP rejected──► canceled        awaiting_payment ──event──► expired

The YooKassa MCP has no Idempotence-Key and no metadata, so checkout state,
idempotency (safepay.intents) and the checkout <-> invoice link live here.
"""
from __future__ import annotations

import datetime as dt
import json
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from .config import MerchantConfig
from .events import DEAD, PAID, EventGateway
from .intents import IntentStore
from .mandates import (MandateSigner, budget_from_ledger, budget_state, cart_hash, check_cart_mandate,
                       check_intent_mandate, new_cart_mandate)
from .mcp_client import MCPError, PaymentsBackend
from .store import Store

TRANSITIONS: dict[str, set[str]] = {
    "ready_for_payment": {"ready_for_payment", "pending_approval", "complete_in_progress", "canceled"},
    "pending_approval": {"ready_for_payment", "complete_in_progress", "canceled"},
    "complete_in_progress": {"awaiting_payment", "unknown", "canceled"},
    "unknown": {"awaiting_payment", "ready_for_payment", "canceled"},
    "awaiting_payment": {"completed", "expired", "canceled", "authorized"},
    "authorized": {"completed", "canceled"},
    "completed": {"refunded", "partially_refunded"},
    "partially_refunded": {"refunded", "partially_refunded"},
    "expired": set(),
    "canceled": set(),
    "refunded": set(),
}
ISSUED = {"awaiting_payment", "authorized", "completed", "expired", "refunded", "partially_refunded"}


class CheckoutError(ValueError):
    pass


@dataclass
class Result:
    ok: bool
    status: str
    message: str
    data: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"ok": self.ok, "status": self.status, "message": self.message, **self.data}


def _money(d: Decimal) -> str:
    return str(d.quantize(Decimal("0.01")))


class Commerce:
    def __init__(self, cfg: MerchantConfig, mcp: PaymentsBackend, store: Store, signer: MandateSigner,
                 events: EventGateway | None = None):
        self.cfg, self.mcp, self.store, self.signer = cfg, mcp, store, signer
        self.intents = IntentStore(store, cfg.merchant_id)
        self.events = events or EventGateway(store, mcp)
        self.events.handlers.append(self._on_event)
        from .risk import RiskEngine
        from .contract import ContractGuard
        from .wallet import Wallet
        self.contract = ContractGuard(mcp, store)
        self.risk = RiskEngine(self)
        self.wallet = Wallet(self)

    # --- state machine --------------------------------------------------
    def _move(self, order: dict, new: str, **fields) -> dict:
        cur = order["status"]
        if new not in TRANSITIONS.get(cur, set()):
            raise CheckoutError(f"переход {cur} → {new} запрещён")
        if not self.store.cas_status(order["order_id"], cur, new, **fields):
            raise CheckoutError("заказ изменён параллельно, повторите")
        self.store.audit("checkout", "status", {"order_id": order["order_id"], "from": cur, "to": new})
        return self.store.get_order(order["order_id"])

    # --- feed -----------------------------------------------------------
    def product_feed(self) -> list[dict]:
        """Machine-readable catalog (ACP-like product feed)."""
        hidden = self._usage_skus()
        return [{"sku": i.sku, "title": i.title, "price": {"value": _money(i.price), "currency": self.cfg.currency},
                 "max_qty": i.max_qty, "aliases": list(i.aliases)} for i in self.cfg.catalog if i.sku not in hidden]

    def _usage_skus(self) -> set[str]:
        """Metered SKUs are billed at period close only, never sold in the chat."""
        return {m.get("sku") for m in (self.cfg.section("usage").get("meters") or [])}

    def search_catalog(self, query: str = "", max_price: str | None = None) -> list[dict]:
        q = (query or "").lower().strip()
        out, hidden = [], self._usage_skus()
        for i in self.cfg.catalog:
            if i.sku in hidden:
                continue
            hay = " ".join([i.sku, i.title, *i.aliases]).lower()
            if q and not any(w in hay for w in q.split()):
                continue
            if max_price and i.price > Decimal(max_price):
                continue
            out.append({"sku": i.sku, "title": i.title, "price": _money(i.price)})
        return out or ([] if q else self.search_catalog())

    # --- cart -----------------------------------------------------------
    def _build_cart(self, items: list[dict], customer: str | None = None,
                    usage: bool = False) -> tuple[list[dict], Decimal]:
        if not items:
            raise CheckoutError("корзина пуста")
        from . import pricing
        known_opts = {r["option"] for r in (self.cfg.section("promotions").get("rules") or [])
                      if r.get("kind") == "option"}
        merged: dict[tuple, int] = {}
        for it in items:
            sku, qty = str(it.get("sku", "")), int(it.get("qty", 1))
            if qty < 1:
                raise CheckoutError(f"неверное количество для {sku}")
            opts = tuple(sorted(o for o in known_opts if it.get(o) or (it.get("options") or {}).get(o)))
            merged[(sku, opts)] = merged.get((sku, opts), 0) + qty
        cart = []
        for (sku, opts), qty in merged.items():
            item = self.cfg.item(sku)
            if item is None or (sku in self._usage_skus() and not usage):
                raise CheckoutError(f"товара {sku!r} нет в каталоге")
            if qty > item.max_qty:
                raise CheckoutError(f"{item.title}: не больше {item.max_qty} шт.")
            # Price always comes from the merchant catalog, never from the model.
            line = {"sku": sku, "title": item.title, "price": _money(item.price), "qty": qty}
            if opts:
                line["options"] = {o: True for o in opts}
            cart.append(line)
        # Published promotions: computed by code from the business's records, never from the chat.
        profile = dict(self.store.kv_get(f"profile:{customer}") or {}) if customer else None
        if customer and not profile.get("visited") and any(
                o["status"] in ("completed", "partially_refunded", "refunded") for o in self.store.orders(customer=customer)):
            profile["visited"] = True        # a paying customer is not on a first visit any more
        cart = pricing.apply(self.cfg, cart, profile)
        for ln in cart:
            if ln.get("options") and not ln.get("discount"):
                ln.pop("options")      # an option that earns nothing is not part of the deal
            elif ln.get("discount", {}).get("rule") and ln.get("options"):
                ln["title"] += " — " + ", ".join(r.get("title", r["option"]) for r in
                                                 self.cfg.section("promotions")["rules"]
                                                 if r.get("kind") == "option" and r["option"] in ln["options"])
        total = sum((Decimal(ln["price"]) * ln["qty"] for ln in cart), Decimal(0))
        if total > self.cfg.max_order_amount:
            raise CheckoutError(f"сумма {_money(total)} больше лимита магазина {self.cfg.max_order_amount}")
        return cart, total

    def create_checkout(self, customer: str, items: list[dict], idempotency_key: str | None = None,
                        mandate_id: str | None = None, quote: dict | None = None,
                        quote_buyer: str | None = None, usage: bool = False) -> Result:
        """quote: a signed price quote from safepay.negotiation (agent-to-agent deal). Without it the
        price is always the catalog price."""
        key = idempotency_key or f"{customer}:{uuid.uuid4().hex}"
        if quote is not None:
            used = self.store.kv_get(f"quote:used:{quote.get('quote_id', '')}") if isinstance(quote, dict) else None
            if used:
                prev = self.store.get_order(used)
                if prev and prev["intent_key"] == key:      # idempotent replay of the same checkout
                    return Result(True, prev["status"], "заказ уже существует",
                                  {"order": self._public(prev), "replayed": True})
            from .negotiation import Negotiator
            cart, total = Negotiator(self).verify_quote(quote, quote_buyer or customer, items)
        else:
            cart, total = self._build_cart(items, customer, usage=usage)
        order, created = self.store.create_order(
            intent_key=key, customer=customer, cart=cart, cart_hash=cart_hash(cart),
            amount=_money(total), currency=self.cfg.currency, mandate_id=mandate_id)
        if created and quote is not None:
            self.store.kv_put(f"quote:used:{quote['quote_id']}", order["order_id"])
            self.store.audit("agent", "quote.redeemed", {"order_id": order["order_id"], "quote_id": quote["quote_id"],
                                                         "amount": order["amount"], "list_total": quote["list_total"]})
        if created:
            self.store.audit("agent", "checkout.created", {"order_id": order["order_id"], "amount": order["amount"],
                                                           "cart": cart, "customer": customer})
        return Result(True, order["status"], "заказ создан" if created else "заказ уже существует",
                      {"order": self._public(order), "replayed": not created})

    def update_cart(self, order_id: str, items: list[dict]) -> Result:
        order = self._get(order_id)
        if order["status"] not in ("ready_for_payment", "pending_approval"):
            raise CheckoutError(f"заказ {order_id} уже {order['status']}, корзину менять нельзя")
        cart, total = self._build_cart(items, order["customer"])
        if order["status"] == "pending_approval":
            # the owner approved (or will approve) an exact cart; a changed cart voids every pending approval
            for ap in self.store.approvals("pending"):
                if ap["kind"] == "checkout" and ap["order_id"] == order_id:
                    self.store.set_approval(ap["approval_id"], "stale", "system")
                    self.store.audit("guard", "checkout.approval_stale", {"approval_id": ap["approval_id"],
                                                                         "order_id": order_id})
        order = self._move(order, "ready_for_payment", cart=json.dumps(cart, ensure_ascii=False, sort_keys=True),
                           cart_hash=cart_hash(cart), amount=_money(total))
        self.store.audit("agent", "checkout.cart_updated", {"order_id": order_id, "amount": order["amount"]})
        return Result(True, order["status"], "корзина обновлена", {"order": self._public(order)})

    def cancel(self, order_id: str, actor: str = "agent") -> Result:
        order = self._get(order_id)
        order = self._move(order, "canceled")
        self._release(order, "canceled")
        return Result(True, "canceled", "заказ отменён", {"order": self._public(order)})

    # --- complete -------------------------------------------------------
    def complete_checkout(self, order_id: str, mandate_id: str | None = None, *, owner_approved: bool = False,
                          attempt: int = 0, flow: str | None = None, customer_email: str | None = None,
                          capture: bool = True, expect: dict | None = None) -> Result:
        """Issue exactly one YooKassa payment object for this checkout.

        flow="invoice": MCP create_invoice (default, works in the test shop).
        flow="rest_payment": REST create_payment with a 54-FZ receipt built from the cart
        (hold when capture=False). Same mandate checks, intent store, ledger and events."""
        order = self._get(order_id)
        if order["status"] in ISSUED:
            return Result(True, order["status"], "счёт уже выставлен, повторно не создаю",
                          {"order": self._public(order), "url": order.get("url"), "replayed": True})
        if order["status"] in ("complete_in_progress", "unknown"):
            return Result(False, order["status"], "счёт в процессе создания или требует сверки; повтор заблокирован",
                          {"order": self._public(order)})
        if order["status"] == "canceled":
            return Result(False, "canceled", "заказ отменён")
        if expect is not None and (expect.get("cart_hash") != order["cart_hash"] or
                                   expect.get("amount") != order["amount"] or
                                   (expect.get("currency") or order["currency"]) != order["currency"]):
            # owner approval is for an exact effect: fail closed if the cart changed after approval
            self.store.audit("guard", "checkout.approval_mismatch", {"order_id": order_id, "expected": expect,
                                                                     "actual": {"cart_hash": order["cart_hash"],
                                                                                "amount": order["amount"]}})
            return Result(False, "stale", "корзина изменилась после одобрения — нужно новое решение владельца",
                          {"order": self._public(order)})

        if self._spent_today() + Decimal(order["amount"]) > self.cfg.daily_cap:
            self.store.audit("policy", "checkout.denied", {"order_id": order_id, "reason": "daily_cap"})
            return Result(False, "denied", f"превышен дневной лимит магазина {self.cfg.daily_cap}")

        if customer_email and not (order.get("extra") or {}).get("email"):
            order = self.store.update_order(order_id, extra={**(order.get("extra") or {}), "email": customer_email})
        if self.wallet.enrolled(order["customer"]):
            # the buyer protects purchases with their own key: a human signature must cover this order
            proof, why = self.wallet.covering(order)
            if not proof:
                self.store.audit("wallet", "checkout.needs_user_signature", {"order_id": order_id, "why": why[:3]})
                return Result(False, "needs_user_confirmation",
                              "покупатель защищает покупки своим ключом: подтвердите заказ в кошельке",
                              {"reasons": why[:3], "confirm": {"order_id": order_id, "cart_hash": order["cart_hash"],
                                                               "amount": order["amount"]},
                               "confirm_url": f"/wallet?mid={self.cfg.merchant_id}&customer={order['customer']}"
                                              f"&order={order_id}",
                               "order": self._public(order)})
            order = self.store.update_order(order_id, extra={**(order.get("extra") or {}),
                                                             "user_mandate": proof.get("id") or "confirmation",
                                                             "user_proof": proof})
        if not owner_approved and self.risk.enabled:
            verdict = self.risk.assess(order)
            order = self._get(order_id)
            if verdict.level == "high":
                ap = self._ensure_checkout_approval(order, [verdict.summary()], title="Подозрительный заказ")
                return Result(False, "pending_approval",
                              "заказ похож на рискованный — отправил владельцу на проверку, счёт не выставлен",
                              {"risk": verdict.as_dict(), "approval_id": ap["approval_id"],
                               "order": self._public(self._get(order_id))})

        mandate_id = mandate_id or order.get("mandate_id")
        if mandate_id and mandate_id != order.get("mandate_id"):
            order = self.store.update_order(order_id, mandate_id=mandate_id)
        mandate = self.store.get_mandate(mandate_id) if mandate_id else None
        cm = None
        if not owner_approved:
            chk = check_intent_mandate(self.signer, mandate, order,
                                       self.store.orders_by_mandate(mandate_id) if mandate_id else [])
            if not chk.ok:
                ap = self._ensure_checkout_approval(order, chk.reasons)
                self.store.audit("policy", "checkout.needs_approval", {"order_id": order_id, "reasons": chk.reasons})
                return Result(False, "pending_approval", "вне мандата агента — отправил владельцу на подтверждение",
                              {"reasons": chk.reasons, "approval_id": ap["approval_id"],
                               "order": self._public(self._get(order_id))})
            cm = new_cart_mandate(self.signer, mandate, order)
            if not check_cart_mandate(self.signer, cm, order).ok:
                raise CheckoutError("cart-мандат не прошёл проверку")
            self.store.save_mandate(cm)
        if flow is None and customer_email and self.cfg.section("receipts").get("enabled"):
            flow = "rest_payment"   # the buyer gave an email for a 54-FZ receipt: pay by card with a receipt
        flow = flow or order.get("flow") or self.cfg.payment_flow
        if flow == "rest_payment":
            return self._issue_rest_payment(order, mandate_id, cm, owner_approved, attempt, customer_email, capture)
        allowed, contract = self.contract.write_allowed()
        if not allowed:
            # the MCP write schema changed under us: never send a half-understood create_invoice
            self.store.audit("guard", "create_invoice.blocked_by_contract",
                             {"order_id": order_id, "problems": contract["tools"].get("create_invoice", {})})
            return Result(False, "contract_blocked", "инструмент create_invoice в MCP ЮKassa изменился — выставление "
                          "счетов приостановлено до проверки; статусы и сверка работают",
                          {"order": self._public(order), "contract": contract.get("tools", {}).get("create_invoice")})
        order = self._move(order, "complete_in_progress")
        expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=self.cfg.invoice_ttl_hours)
        args: dict[str, Any] = {
            "amount": {"value": order["amount"], "currency": order["currency"]},
            "cart": [{"description": i["title"][:128], "price": {"value": i["price"], "currency": order["currency"]},
                      "quantity": i["qty"]} for i in order["cart"] if Decimal(i["price"]) > 0],   # gifts: no 0 ₽ lines
            "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            # MCP has no metadata: the checkout id goes into the description as a reconciliation marker.
            "description": f"{self.cfg.name[:90]} · заказ {order_id}",
        }
        if self.cfg.gateway_id:
            args["gateway_id"] = self.cfg.gateway_id
        out = self.intents.run(order, "create_invoice", args, self.mcp.call, attempt=attempt)
        if out.state == "unknown":
            self._move(order, "unknown")
            self.store.audit("mcp", "create_invoice.unknown", {"order_id": order_id, "error": out.error})
            return Result(False, "unknown", "ЮKassa не ответила вовремя; повтор заблокирован до сверки",
                          {"order": self._public(self._get(order_id))})
        if out.state in ("failed", "in_flight"):
            if out.state == "failed":
                self._move(order, "canceled")
            self.store.audit("mcp", f"create_invoice.{out.state}", {"order_id": order_id, "error": out.error})
            return Result(False, "canceled" if out.state == "failed" else order["status"],
                          f"ЮKassa отклонила счёт: {out.error}")
        inv = out.result or {}
        order = self._move(order, "awaiting_payment", invoice_id=inv["id"], url=inv.get("url"),
                           expires_at=inv.get("expires_at", args["expires_at"]))
        self.store.post(order_id, "reserve", order["amount"], mandate_id, ref=inv["id"])
        self.store.audit("mcp", "create_invoice.ok", {
            "order_id": order_id, "invoice_id": inv["id"], "amount": order["amount"], "mandate_id": mandate_id,
            "cart_mandate": cm["id"] if cm else None, "owner_approved": owner_approved,
            "intent_key": self.intents.key_for(order, "create_invoice", attempt)})
        self.events.emit("local", "invoice", inv["id"], "pending", order_id, {"url": order["url"]})
        msk = _msk(order.get("expires_at") or "")
        return Result(True, "awaiting_payment", f"счёт выставлен; ссылка действует до {msk}" if msk else "счёт выставлен",
                      {"order": self._public(order), "url": order["url"], "expires_msk": msk})

    def _issue_rest_payment(self, order: dict, mandate_id, cm, owner_approved: bool, attempt: int,
                            email: str | None, capture: bool) -> Result:
        from .approvals import rest_api
        from .rest import RestError, build_receipt, validate_receipt
        order_id = order["order_id"]
        mode, api = rest_api(self.store)
        if api is None:
            return Result(False, "denied", "REST API ЮKassa не настроен (нужен секретный ключ или SAFEPAY_REST_MODE=mock)")
        rc = self.cfg.section("receipts")
        email = email or (order.get("extra") or {}).get("email") or rc.get("default_email")
        try:
            receipt = build_receipt(order, customer_email=email, vat_code=int(rc.get("vat_code", 1)),
                                    payment_subject=rc.get("payment_subject", "service"))
        except ValueError as e:
            return Result(False, "needs_input", str(e), {"order": self._public(order)})
        errs = validate_receipt(receipt, order["amount"])
        if errs:
            return Result(False, "denied", "чек 54-ФЗ не прошёл проверку: " + "; ".join(errs))
        order = self._move(order, "complete_in_progress", flow="rest_payment")

        def call(op, args):
            try:
                return api.create_payment(order, receipt=receipt, capture=capture,
                                          save_method=bool(args.get("save_method")))
            except RestError as e:
                raise MCPError(str(e), transient=False) from e
            except Exception as e:  # network timeout: outcome unknown
                raise MCPError(str(e), transient=True) from e

        args = {"amount": order["amount"], "capture": capture, "receipt_items": len(receipt["items"]),
                "save_method": bool((order.get("extra") or {}).get("save_method"))}
        out = self.intents.run(order, "rest.create_payment", args, call, attempt=attempt)
        if out.state == "unknown":
            self._move(order, "unknown")
            return Result(False, "unknown", "REST не ответил вовремя; повтор заблокирован до сверки")
        if out.state != "done" and out.state != "replayed":
            self._move(order, "canceled")
            self.store.audit("rest", "create_payment.failed", {"order_id": order_id, "error": out.error})
            return Result(False, "canceled", f"ЮKassa отклонила платёж: {out.error}")
        p = out.result or {}
        url = (p.get("confirmation") or {}).get("confirmation_url")
        order = self._move(order, "awaiting_payment", invoice_id=p["id"], payment_id=p["id"], url=url)
        self.store.post(order_id, "reserve", order["amount"], mandate_id, ref=p["id"])
        self.store.audit("rest", "create_payment.ok", {"order_id": order_id, "payment_id": p["id"], "mode": mode,
                                                       "receipt": True, "capture": capture,
                                                       "cart_mandate": cm["id"] if cm else None,
                                                       "owner_approved": owner_approved})
        self.events.emit("local", "payment", p["id"], "pending", order_id, {"url": url, "rest_mode": mode})
        return Result(True, "awaiting_payment", f"платёж с чеком 54-ФЗ создан (REST {mode})",
                      {"order": self._public(order), "url": url, "rest_mode": mode})

    def resolve_unknown(self, order_id: str, invoice_id: str | None, actor: str = "owner") -> Result:
        """Owner checked the YooKassa dashboard after a timeout: bind the found invoice or retry once."""
        order = self._get(order_id)
        if order["status"] != "unknown":
            return Result(False, order["status"], "заказ не в статусе unknown")
        if invoice_id:
            inv = self.mcp.call("get_invoice", {"id": invoice_id})
            if inv.get("amount", {}).get("value") != order["amount"]:
                return Result(False, "unknown", "сумма найденного счёта не совпадает с заказом")
            order = self._move(order, "awaiting_payment", invoice_id=inv["id"], url=inv.get("url"),
                               expires_at=inv.get("expires_at"))
            self.store.post(order_id, "reserve", order["amount"], order.get("mandate_id"), ref=inv["id"])
            self.store.audit(actor, "unknown.resolved", {"order_id": order_id, "invoice_id": invoice_id})
            return Result(True, "awaiting_payment", "счёт привязан", {"order": self._public(order)})
        attempts = len(self.store.intents(order_id))
        self._move(order, "ready_for_payment")
        self.store.audit(actor, "unknown.retry", {"order_id": order_id, "attempt": attempts})
        return self.complete_checkout(order_id, owner_approved=True, attempt=attempts)

    # --- status via event gateway -----------------------------------------
    def refresh_status(self, order_id: str) -> Result:
        order = self._get(order_id)
        if order["status"] in ("awaiting_payment", "authorized"):
            self.events.poll_invoice(order)
            order = self._get(order_id)
        return Result(True, order["status"], f"статус: {order['status']}", {"order": self._public(order)})

    def _on_event(self, ev: dict) -> None:
        order_id = ev.get("order_id")
        kind, _, status = ev["type"].partition(".")
        if not order_id or kind not in ("invoice", "payment"):
            return
        order = self.store.get_order(order_id)
        if not order:
            return
        rest = order.get("flow") in ("rest_payment", "recurring")
        if kind == "payment" and status not in PAID and not rest:
            return  # a canceled payment attempt does not close the invoice: the customer may retry
        if rest and kind == "payment":
            data = ev.get("data") or {}
            if data.get("payment_method_id"):
                extra = dict(order.get("extra") or {})
                extra["payment_method_id"] = data["payment_method_id"]
                order = self.store.update_order(order_id, extra=extra)
            if status == "waiting_for_capture" and order["status"] == "awaiting_payment":
                self._move(order, "authorized")
                self.store.audit("events", "payment.authorized", {"order_id": order_id})
                return
            if status == "canceled" and order["status"] in ("awaiting_payment", "authorized"):
                order = self._move(order, "canceled")
                self._release(order, "payment.canceled")
                return
            if status in PAID and order["status"] == "authorized":
                order = self._move(order, "completed")
                self.store.post(order_id, "capture", order["amount"], order.get("mandate_id"), ref=order["invoice_id"])
                self.store.audit("events", "payment.captured", {"order_id": order_id})
                return
        if order["status"] != "awaiting_payment":
            return
        if status in PAID:
            pid = (ev.get("data") or {}).get("payment_id") or (ev["object_id"] if kind == "payment" else None)
            order = self._move(order, "completed", payment_id=pid)
            self.store.post(order_id, "capture", order["amount"], order.get("mandate_id"), ref=order["invoice_id"])
            self.store.audit("events", "invoice.paid", {"order_id": order_id, "source": ev["source"],
                                                        "amount": order["amount"]})
        elif status in DEAD:
            order = self._move(order, "expired")
            self._release(order, status)

    def _release(self, order: dict, why: str) -> None:
        if any(e["type"] == "reserve" for e in self.store.ledger(order_id=order["order_id"])):
            self.store.post(order["order_id"], "release", order["amount"], order.get("mandate_id"),
                            ref=order.get("invoice_id") or why)
            self.store.audit("ledger", "release", {"order_id": order["order_id"], "why": why})

    # --- helpers ------------------------------------------------------------
    def budget(self, mandate_id: str) -> dict:
        m = self.store.get_mandate(mandate_id)
        if not m:
            raise CheckoutError("мандат не найден")
        issued = sum(1 for o in self.store.orders_by_mandate(mandate_id) if o["status"] in ISSUED)
        return budget_from_ledger(m, self.store.balances(mandate_id), issued).as_dict()

    def _ensure_checkout_approval(self, order: dict, reasons: list[str], title: str = "Заказ вне мандата агента") -> dict:
        for ap in self.store.approvals("pending"):
            if ap["kind"] == "checkout" and ap["order_id"] == order["order_id"]:
                if ap.get("cart_hash") == order["cart_hash"] and ap["amount"] == order["amount"]:
                    return ap
                self.store.set_approval(ap["approval_id"], "stale", "system")
        if order["status"] == "ready_for_payment":
            self._move(order, "pending_approval")
        return self.store.add_approval("checkout", order["order_id"], order["amount"],
                                       "; ".join(reasons), "review" if title != "Заказ вне мандата агента" else "approve",
                                       title, currency=order["currency"], cart_hash=order["cart_hash"])

    def _spent_today(self) -> Decimal:
        """Today's exposure: paid + still payable invoices. An unpaid invoice stops counting once it can no longer be
        paid (its expires_at passed) or the owner released it in demo mode (see web: /demo/release-unpaid)."""
        now = dt.datetime.now(dt.timezone.utc)
        today = now.strftime("%Y-%m-%d")
        total = Decimal(0)
        for o in self.store.orders():
            if not o["created_at"].startswith(today) or o["status"] not in (
                    "awaiting_payment", "authorized", "completed", "complete_in_progress", "unknown"):
                continue
            if o["status"] == "awaiting_payment":
                if (o.get("extra") or {}).get("cap_released"):
                    continue
                try:
                    exp = dt.datetime.fromisoformat(str(o.get("expires_at") or "").replace("Z", "+00:00"))
                    if exp.tzinfo is None:
                        exp = exp.replace(tzinfo=dt.timezone.utc)
                    if exp < now:
                        continue
                except ValueError:
                    pass
            total += Decimal(o["amount"])
        return total

    def limits(self) -> dict:
        spent = self._spent_today()
        return {"daily_cap": str(self.cfg.daily_cap), "spent_today": str(spent),
                "remaining": str(max(self.cfg.daily_cap - spent, Decimal(0)))}

    def _get(self, order_id: str) -> dict:
        order = self.store.get_order(order_id)
        if not order:
            raise CheckoutError(f"заказ {order_id} не найден")
        return order

    @staticmethod
    def _public(order: dict) -> dict:
        keys = ("order_id", "customer", "cart", "amount", "currency", "status", "url", "expires_at", "invoice_id",
                "mandate_id")
        out = {k: order.get(k) for k in keys}
        if out.get("expires_at"):         # what the buyer sees: Moscow time, not raw UTC
            out["expires_msk"] = _msk(out["expires_at"])
        extra = order.get("extra") or {}
        if extra.get("terms"):            # first subscription payment: the exact terms the payer accepted
            out["terms"] = extra["terms"] | {"consent_event_id": extra.get("consent_event_id")}
        return out


__all__ = ["Commerce", "CheckoutError", "Result", "TRANSITIONS", "budget_state"]


_MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
           "ноября", "декабря")


def _msk(iso: str) -> str | None:
    """'2026-12-06T15:44:00.000Z' -> '6 декабря 18:44 МСК' (Moscow is UTC+3 all year)."""
    import datetime as _dt
    try:
        t = _dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=_dt.timezone.utc)
    t = t.astimezone(_dt.timezone(_dt.timedelta(hours=3)))
    return f"{t.day} {_MONTHS[t.month - 1]} {t:%H:%M} МСК"
