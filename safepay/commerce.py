"""ACP-like agent checkout on top of the YooKassa MCP.

search_catalog -> create_checkout -> update_cart -> complete_checkout -> create_invoice

The YooKassa MCP has no Idempotence-Key and no metadata, so checkout state,
idempotency and the checkout <-> invoice link live here. A checkout creates at
most one invoice, whatever the agent or the network does.
"""
from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from .config import MerchantConfig
from .mandates import (MandateSigner, check_open_mandate, cart_hash, new_checkout_mandate,
                       check_checkout_mandate, budget_state)
from .mcp_client import MCPError, PaymentsBackend
from .store import Store

FINAL = {"pending", "paid", "expired", "refunded", "partially_refunded"}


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
    def __init__(self, cfg: MerchantConfig, mcp: PaymentsBackend, store: Store, signer: MandateSigner):
        self.cfg, self.mcp, self.store, self.signer = cfg, mcp, store, signer

    # --- feed ---------------------------------------------------------
    def product_feed(self) -> list[dict]:
        """Machine-readable catalog (ACP-like product feed)."""
        return [{"sku": i.sku, "title": i.title, "price": {"value": _money(i.price), "currency": self.cfg.currency},
                 "max_qty": i.max_qty, "aliases": list(i.aliases)} for i in self.cfg.catalog]

    def search_catalog(self, query: str = "", max_price: str | None = None) -> list[dict]:
        q = (query or "").lower().strip()
        out = []
        for i in self.cfg.catalog:
            hay = " ".join([i.sku, i.title, *i.aliases]).lower()
            if q and not any(w in hay for w in q.split()):
                continue
            if max_price and i.price > Decimal(max_price):
                continue
            out.append({"sku": i.sku, "title": i.title, "price": _money(i.price)})
        return out or ([] if q else self.search_catalog())

    # --- cart ---------------------------------------------------------
    def _build_cart(self, items: list[dict]) -> tuple[list[dict], Decimal]:
        if not items:
            raise CheckoutError("корзина пуста")
        merged: dict[str, int] = {}
        for it in items:
            sku, qty = str(it.get("sku", "")), int(it.get("qty", 1))
            if qty < 1:
                raise CheckoutError(f"неверное количество для {sku}")
            merged[sku] = merged.get(sku, 0) + qty
        cart, total = [], Decimal(0)
        for sku, qty in merged.items():
            item = self.cfg.item(sku)
            if item is None:
                raise CheckoutError(f"товара {sku!r} нет в каталоге")
            if qty > item.max_qty:
                raise CheckoutError(f"{item.title}: не больше {item.max_qty} шт.")
            # Price always comes from the merchant catalog, never from the model.
            cart.append({"sku": sku, "title": item.title, "price": _money(item.price), "qty": qty})
            total += item.price * qty
        if total > self.cfg.max_order_amount:
            raise CheckoutError(f"сумма {_money(total)} больше лимита магазина {self.cfg.max_order_amount}")
        return cart, total

    def create_checkout(self, customer: str, items: list[dict], idempotency_key: str | None = None,
                        mandate_id: str | None = None) -> Result:
        cart, total = self._build_cart(items)
        key = idempotency_key or f"{customer}:{uuid.uuid4().hex}"
        order, created = self.store.create_order(
            intent_key=key, customer=customer, cart=cart, cart_hash=cart_hash(cart),
            amount=_money(total), currency=self.cfg.currency, mandate_id=mandate_id)
        if created:
            self.store.audit("agent", "checkout.created", {"order_id": order["order_id"], "amount": order["amount"],
                                                           "cart": cart, "customer": customer})
        return Result(True, order["status"], "заказ создан" if created else "заказ уже существует",
                      {"order": self._public(order), "replayed": not created})

    def update_cart(self, order_id: str, items: list[dict]) -> Result:
        order = self._get(order_id)
        if order["status"] not in ("open", "needs_approval"):
            raise CheckoutError(f"заказ {order_id} уже {order['status']}, корзину менять нельзя")
        cart, total = self._build_cart(items)
        import json
        order = self.store.update_order(order_id, cart=json.dumps(cart, ensure_ascii=False, sort_keys=True),
                                        cart_hash=cart_hash(cart), amount=_money(total), status="open")
        self.store.audit("agent", "checkout.cart_updated", {"order_id": order_id, "amount": order["amount"]})
        return Result(True, "open", "корзина обновлена", {"order": self._public(order)})

    # --- complete -----------------------------------------------------
    def complete_checkout(self, order_id: str, mandate_id: str | None = None, *, owner_approved: bool = False) -> Result:
        """Issue exactly one YooKassa invoice for this checkout (via MCP create_invoice)."""
        order = self._get(order_id)
        if order["status"] in FINAL:
            return Result(True, order["status"], "счёт уже выставлен, повторно не создаю",
                          {"order": self._public(order), "replayed": True})
        if order["status"] in ("creating", "uncertain"):
            return Result(False, order["status"], "счёт в процессе создания или требует сверки; повтор заблокирован",
                          {"order": self._public(order)})

        spent = self._spent_today()
        if spent + Decimal(order["amount"]) > self.cfg.daily_cap:
            self.store.audit("policy", "checkout.denied", {"order_id": order_id, "reason": "daily_cap"})
            return Result(False, "denied", f"превышен дневной лимит магазина {self.cfg.daily_cap}")

        mandate_id = mandate_id or order.get("mandate_id")
        mandate = self.store.get_mandate(mandate_id) if mandate_id else None
        cm = None
        if not owner_approved:
            chk = check_open_mandate(self.signer, mandate, order,
                                     self.store.orders_by_mandate(mandate_id) if mandate_id else [])
            if not chk.ok:
                ap = self._ensure_checkout_approval(order, chk.reasons)
                self.store.audit("policy", "checkout.needs_approval", {"order_id": order_id, "reasons": chk.reasons})
                return Result(False, "needs_approval", "вне мандата агента — отправил владельцу на подтверждение",
                              {"reasons": chk.reasons, "approval_id": ap["approval_id"], "order": self._public(order)})
            cm = new_checkout_mandate(self.signer, mandate, order)
            assert check_checkout_mandate(self.signer, cm, order).ok
        order = self.store.update_order(order_id, status="creating", mandate_id=mandate_id)
        expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=self.cfg.invoice_ttl_hours)
        args: dict[str, Any] = {
            "amount": {"value": order["amount"], "currency": order["currency"]},
            "cart": [{"description": i["title"][:128], "price": {"value": i["price"], "currency": order["currency"]},
                      "quantity": i["qty"]} for i in order["cart"]],
            "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            # MCP has no metadata: the checkout id goes into the description for reconciliation.
            "description": f"{self.cfg.name[:90]} · заказ {order_id}",
        }
        if self.cfg.gateway_id:
            args["gateway_id"] = self.cfg.gateway_id
        try:
            inv = self.mcp.call("create_invoice", args)
        except MCPError as e:
            if e.transient:
                # The invoice may or may not exist. Never retry blindly: reconcile first.
                self.store.update_order(order_id, status="uncertain")
                self.store.audit("mcp", "create_invoice.uncertain", {"order_id": order_id, "error": str(e)})
                return Result(False, "uncertain", "ЮKassa не ответила вовремя; повтор заблокирован до сверки",
                              {"order": self._public(self._get(order_id))})
            self.store.update_order(order_id, status="failed")
            self.store.audit("mcp", "create_invoice.failed", {"order_id": order_id, "error": str(e), "code": e.code})
            return Result(False, "failed", f"ЮKassa отклонила счёт: {e}")
        order = self.store.update_order(order_id, status="pending", invoice_id=inv["id"], url=inv.get("url"),
                                        expires_at=inv.get("expires_at", args["expires_at"]))
        self.store.audit("mcp", "create_invoice.ok", {"order_id": order_id, "invoice_id": inv["id"],
                                                      "amount": order["amount"], "mandate_id": mandate_id,
                                                      "checkout_mandate": cm["id"] if cm else None,
                                                      "owner_approved": owner_approved})
        return Result(True, "pending", "счёт выставлен", {"order": self._public(order), "url": order["url"]})

    # --- status -------------------------------------------------------
    def refresh_status(self, order_id: str) -> Result:
        order = self._get(order_id)
        if not order.get("invoice_id"):
            return Result(True, order["status"], "счёт ещё не выставлен", {"order": self._public(order)})
        if order["status"] not in ("pending",):
            return Result(True, order["status"], "статус финальный", {"order": self._public(order)})
        inv = self.mcp.call("get_invoice", {"id": order["invoice_id"]})
        st = inv.get("status")
        if st == "succeeded":
            pd = inv.get("payment_details") or {}
            pid = inv.get("payment_id") or (pd.get("id") if isinstance(pd, dict) else None)
            order = self.store.update_order(order_id, status="paid", payment_id=pid)
            self.store.audit("mcp", "invoice.paid", {"order_id": order_id, "invoice_id": order["invoice_id"],
                                                     "amount": order["amount"]})
        elif st in ("canceled", "expired"):
            order = self.store.update_order(order_id, status="expired")
            self.store.audit("mcp", "invoice.expired", {"order_id": order_id})
        return Result(True, order["status"], f"статус счёта в ЮKassa: {st}", {"order": self._public(order)})

    # --- helpers ------------------------------------------------------
    def budget(self, mandate_id: str) -> dict:
        m = self.store.get_mandate(mandate_id)
        if not m:
            raise CheckoutError("мандат не найден")
        return budget_state(m, self.store.orders_by_mandate(mandate_id)).as_dict()

    def _ensure_checkout_approval(self, order: dict, reasons: list[str]) -> dict:
        for ap in self.store.approvals("pending"):
            if ap["kind"] == "checkout" and ap["order_id"] == order["order_id"]:
                return ap
        self.store.update_order(order["order_id"], status="needs_approval")
        return self.store.add_approval("checkout", order["order_id"], order["amount"],
                                       "; ".join(reasons), "approve", "Заказ вне мандата агента")

    def _spent_today(self) -> Decimal:
        today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        return sum((Decimal(o["amount"]) for o in self.store.orders()
                    if o["created_at"].startswith(today) and o["status"] in ("pending", "paid", "creating", "uncertain")),
                   Decimal(0))

    def _get(self, order_id: str) -> dict:
        order = self.store.get_order(order_id)
        if not order:
            raise CheckoutError(f"заказ {order_id} не найден")
        return order

    @staticmethod
    def _public(order: dict) -> dict:
        keys = ("order_id", "customer", "cart", "amount", "currency", "status", "url", "expires_at", "invoice_id",
                "mandate_id")
        return {k: order.get(k) for k in keys}
