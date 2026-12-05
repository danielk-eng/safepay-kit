"""Agent-to-agent price negotiation inside the owner's policy, ending in a signed quote.

A buyer's agent (external, over /acp/v1/{merchant}/negotiations, or a customer in chat)
offers a price for a cart. The merchant's agent answers by CODE, from the owner's policy
in the merchant yaml (`negotiation:`):

    tiers: [{min_qty: 2, pct: 5}, {min_qty: 3, pct: 8}]   # volume discount the owner allows
    max_discount_pct: 10                                   # hard ceiling, whatever the tiers say
    exclude: [trial]                                       # never discounted
    max_rounds: 3, quote_ttl_minutes: 15

floor = list_total x (1 - allowed_pct). An offer at/above the floor is accepted at the
offer; below it the agent concedes in steps (half-way, then the floor as best-and-final),
then stops. A model never sets the price.

An accepted deal becomes a QUOTE signed with the merchant agent's Ed25519 key:
{quote_id, merchant_id, buyer, lines(sku, qty, unit price), list_total, total, exp}.
`create_checkout(..., quote=...)` accepts the discounted prices only if the signature is
valid, the buyer and items match, it is not expired or used, and the total is still at or
above the floor under the CURRENT policy (an owner who tightens the policy voids old quotes).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import uuid
from decimal import ROUND_CEILING, Decimal

from .commerce import CheckoutError

UTC = dt.UTC
CENT = Decimal("0.01")


def _m(x: Decimal) -> str:
    return str(x.quantize(CENT))


class Negotiator:
    def __init__(self, commerce, now=None):
        self.c = commerce
        self.now = now or (lambda: dt.datetime.now(UTC))
        sec = commerce.cfg.section("negotiation")
        self.enabled = bool(sec.get("enabled", False))
        self.tiers = sorted(sec.get("tiers", []), key=lambda t: t.get("min_qty", 0))
        self.max_pct = Decimal(str(sec.get("max_discount_pct", 0)))
        self.exclude = set(sec.get("exclude", []))
        self.max_rounds = int(sec.get("max_rounds", 3))
        self.ttl = float(sec.get("quote_ttl_minutes", 15))

    def policy(self) -> dict:
        return {"enabled": self.enabled, "tiers": self.tiers, "max_discount_pct": str(self.max_pct),
                "exclude": sorted(self.exclude), "max_rounds": self.max_rounds, "quote_ttl_minutes": self.ttl}

    def policy_hash(self) -> str:
        return hashlib.sha256(json.dumps(self.policy(), sort_keys=True, default=str).encode()).hexdigest()[:16]

    # --- pricing -------------------------------------------------------------------------------
    def terms(self, items: list[dict]) -> dict:
        cart, list_total = self.c._build_cart(items)
        qty = sum(int(i["qty"]) for i in cart if i["sku"] not in self.exclude)
        pct = Decimal(0)
        for t in self.tiers:
            if qty >= int(t.get("min_qty", 0)):
                pct = Decimal(str(t.get("pct", 0)))
        pct = min(pct, self.max_pct)
        base = sum(Decimal(i["price"]) * i["qty"] for i in cart if i["sku"] not in self.exclude)
        fixed = list_total - base
        floor = (fixed + base * (1 - pct / 100)).quantize(Decimal("1"), rounding=ROUND_CEILING)
        return {"cart": cart, "list_total": list_total, "allowed_pct": pct, "floor": min(floor, list_total),
                "discountable_qty": qty}

    def _lines(self, cart: list[dict], total: Decimal, list_total: Decimal) -> list[dict]:
        """Unit prices for the quote: discount spread over discountable lines, rounded UP to a kopeck."""
        disc_base = sum(Decimal(i["price"]) * i["qty"] for i in cart if i["sku"] not in self.exclude)
        fixed = list_total - disc_base
        ratio = (total - fixed) / disc_base if disc_base else Decimal(1)
        out = []
        for i in cart:
            unit = Decimal(i["price"])
            if i["sku"] not in self.exclude:
                unit = (unit * ratio).quantize(CENT, rounding=ROUND_CEILING)
            out.append({"sku": i["sku"], "title": i["title"], "qty": i["qty"], "price": _m(unit),
                        "list_price": i["price"]})
        return out

    # --- negotiation ---------------------------------------------------------------------------
    def negotiate(self, buyer: str, items: list[dict], offer: str | Decimal | None,
                  negotiation_id: str | None = None) -> dict:
        if not self.enabled:
            return {"status": "rejected", "message": "магазин не торгуется: цены фиксированные"}
        t = self.terms(items)
        st = self.c.store
        nid = negotiation_id or "NG-" + uuid.uuid4().hex[:8].upper()
        sess = st.kv_get(f"neg:{nid}") or {"id": nid, "buyer": buyer, "rounds": [], "status": "open",
                                           "items": [{"sku": i["sku"], "qty": i["qty"]} for i in t["cart"]],
                                           "created_at": self.now().isoformat(timespec="seconds")}
        if sess["buyer"] != buyer:
            raise CheckoutError("переговоры другого покупателя")
        if sess["status"] != "open":
            return {**self._public(sess), "message": "переговоры закрыты"}
        if [{"sku": i["sku"], "qty": i["qty"]} for i in t["cart"]] != sess["items"]:
            sess["items"] = [{"sku": i["sku"], "qty": i["qty"]} for i in t["cart"]]   # new cart = new terms
        try:
            want = Decimal(str(offer)).quantize(CENT) if offer is not None else None
        except Exception:
            raise CheckoutError("предложение должно быть суммой в рублях") from None
        lst, floor, pct = t["list_total"], t["floor"], t["allowed_pct"]
        rnd = len(sess["rounds"]) + 1
        why = [f"по каталогу {_m(lst)} ₽", f"скидочных позиций {t['discountable_qty']} шт. → политика владельца "
               f"разрешает до {pct}% (потолок {self.max_pct}%)", f"нижняя граница {_m(floor)} ₽"]
        if want is not None and want >= lst:
            status, price = "accepted", lst
            why.append("предложение не ниже каталожной цены")
        elif want is not None and want >= floor:
            status, price = "accepted", want
            why.append("предложение в пределах политики")
        elif pct == 0:
            status, price = "rejected", lst
            why.append("для этой корзины скидка политикой не предусмотрена")
        elif rnd >= self.max_rounds:
            status, price = "rejected", floor
            why.append(f"раунд {rnd} из {self.max_rounds}: последнее слово — {_m(floor)} ₽")
        else:
            prev = Decimal(sess["rounds"][-1]["counter"]) if sess["rounds"] and sess["rounds"][-1].get("counter") else lst
            step = floor if rnd >= self.max_rounds - 1 else max(floor, (prev - (prev - floor) / 2).quantize(Decimal("1"),
                                                                                                   rounding=ROUND_CEILING))
            status, price = "counter", step
            why.append("ниже границы — встречное предложение" + (" (лучшее и окончательное)" if step == floor else ""))
        r = {"round": rnd, "offer": _m(want) if want is not None else None, "status": status,
             "counter": _m(price) if status == "counter" else None, "why": why,
             "at": self.now().isoformat(timespec="seconds")}
        sess["rounds"].append(r)
        out = {}
        if status == "accepted":
            q = self.quote(buyer, t, price)
            st.kv_put(f"quote:{q['quote_id']}", q)
            sess["status"], sess["quote_id"] = "accepted", q["quote_id"]
            out["quote"] = q
            self.c.store.audit("agent", "negotiation.accepted", {"negotiation_id": nid, "buyer": buyer,
                                                                 "amount": q["total"], "list": _m(lst),
                                                                 "what": f"скидка {q['discount_pct']}%"})
        elif status == "rejected":
            sess["status"] = "closed"
        st.kv_put(f"neg:{nid}", sess)
        idx = st.kv_get("neg:index") or []
        if nid not in idx:
            st.kv_put("neg:index", (idx + [nid])[-200:])
        msg = {"accepted": f"Договорились: {out.get('quote', {}).get('total', _m(price))} ₽ вместо {_m(lst)} ₽.",
               "counter": f"Могу предложить {_m(price)} ₽ (по каталогу {_m(lst)} ₽).",
               "rejected": f"Ниже {_m(price)} ₽ не могу." if pct else f"Цена фиксированная: {_m(lst)} ₽."}[status]
        return {**self._public(sess), **out, "message": msg, "list_total": _m(lst)}

    def _public(self, sess: dict) -> dict:
        return {"negotiation_id": sess["id"], "status": sess["status"], "rounds": sess["rounds"],
                "items": sess["items"], "policy_hash": self.policy_hash()}

    def quote(self, buyer: str, t: dict, price: Decimal) -> dict:
        lines = self._lines(t["cart"], price, t["list_total"])
        total = sum(Decimal(l["price"]) * l["qty"] for l in lines)
        lst = t["list_total"]
        body = {"vct": "safepay.quote.1", "quote_id": "QT-" + uuid.uuid4().hex[:10].upper(),
                "merchant_id": self.c.cfg.merchant_id, "buyer": buyer, "currency": self.c.cfg.currency,
                "lines": [{"sku": l["sku"], "qty": l["qty"], "price": l["price"]} for l in lines],
                "list_total": _m(lst), "total": _m(total),
                "discount_pct": str(((lst - total) / lst * 100).quantize(Decimal("0.1"))) if lst else "0",
                "policy_hash": self.policy_hash(),
                "exp": (self.now() + dt.timedelta(minutes=self.ttl)).strftime("%Y-%m-%dT%H:%M:%SZ")}
        return self.c.signer.sign(body, role="agent")

    # --- checkout side -------------------------------------------------------------------------
    def verify_quote(self, quote: dict, buyer: str, items: list[dict]) -> tuple[list[dict], Decimal]:
        """Return (cart, total) with the quoted prices, or raise CheckoutError."""
        if not isinstance(quote, dict) or not self.c.signer.verify(quote, role="agent"):
            raise CheckoutError("ценовое предложение не подписано агентом магазина")
        if quote.get("merchant_id") != self.c.cfg.merchant_id or quote.get("vct") != "safepay.quote.1":
            raise CheckoutError("предложение другого магазина")
        if quote.get("buyer") != buyer:
            raise CheckoutError("предложение выдано другому покупателю")
        exp = dt.datetime.strptime(quote["exp"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        if self.now() > exp:
            raise CheckoutError("срок ценового предложения истёк")
        if self.c.store.kv_get(f"quote:used:{quote['quote_id']}"):
            raise CheckoutError("ценовое предложение уже использовано")
        t = self.terms(items)
        if sorted((i["sku"], i["qty"]) for i in t["cart"]) != sorted((l["sku"], int(l["qty"])) for l in quote["lines"]):
            raise CheckoutError("состав корзины не совпадает с предложением")
        total = Decimal(quote["total"])
        if total < t["floor"]:
            raise CheckoutError(f"по текущей политике владельца нижняя граница {_m(t['floor'])} ₽ — предложение недействительно")
        price = {l["sku"]: l["price"] for l in quote["lines"]}
        cart = [{**i, "price": price[i["sku"]], "list_price": i["price"]} for i in t["cart"]]
        if sum(Decimal(i["price"]) * i["qty"] for i in cart) != total:
            raise CheckoutError("сумма предложения не сходится со строками")
        return cart, total

    def sessions(self, limit: int = 30) -> list[dict]:
        st = self.c.store
        return [self._public(s) | {"buyer": s["buyer"], "quote_id": s.get("quote_id"), "created_at": s.get("created_at")}
                for s in (st.kv_get(f"neg:{n}") for n in reversed(st.kv_get("neg:index") or [])) if s][:limit]
