import datetime as dt
from decimal import Decimal

import pytest

from safepay.commerce import CheckoutError
from safepay.negotiation import Negotiator

UTC = dt.timezone.utc
TWO = [{"sku": "pass8", "qty": 2}]          # 11200 by catalog, 5% tier -> floor 10640


def test_policy_floor_and_concession_rounds(env):
    n = Negotiator(env.com)
    t = n.terms(TWO)
    assert t["list_total"] == Decimal("11200.00") and t["allowed_pct"] == 5 and t["floor"] == Decimal("10640")
    r1 = n.negotiate("bot-a", TWO, "9000")
    assert r1["status"] == "open" and r1["rounds"][-1]["status"] == "counter"
    c1 = Decimal(r1["rounds"][-1]["counter"])
    assert Decimal("10640") < c1 < Decimal("11200")
    r2 = n.negotiate("bot-a", TWO, "9500", r1["negotiation_id"])
    assert Decimal(r2["rounds"][-1]["counter"]) == Decimal("10640.00")       # best and final
    r3 = n.negotiate("bot-a", TWO, "9600", r1["negotiation_id"])
    assert r3["status"] == "closed" and "quote" not in r3                     # walked away, no deal


def test_offer_within_policy_gets_signed_quote_and_checkout_uses_it(env):
    n = Negotiator(env.com)
    r = n.negotiate("anna", TWO, "10700")
    q = r["quote"]
    assert r["status"] == "accepted" and Decimal(q["total"]) >= Decimal("10700") and env.signer.verify(q, role="agent")
    o = env.com.create_checkout("anna", TWO, idempotency_key="k1", mandate_id=env.mandate["id"], quote=q)
    assert o.data["order"]["amount"] == q["total"]
    again = env.com.create_checkout("anna", TWO, idempotency_key="k1", mandate_id=env.mandate["id"], quote=q)
    assert again.data["replayed"] and again.data["order"]["order_id"] == o.data["order"]["order_id"]
    with pytest.raises(CheckoutError, match="уже использовано"):
        env.com.create_checkout("anna", TWO, idempotency_key="k2", quote=q)


def test_quote_attacks_rejected(env):
    n = Negotiator(env.com)
    q = n.negotiate("anna", TWO, "10640")["quote"]
    forged = dict(q, total="100.00")
    for bad, why in [(forged, "не подписано"), (q, "другому покупателю")]:
        with pytest.raises(CheckoutError, match=why):
            env.com.create_checkout("boris" if bad is q else "anna", TWO, quote=bad)
    with pytest.raises(CheckoutError, match="состав"):
        env.com.create_checkout("anna", [{"sku": "pass8", "qty": 1}], quote=q)
    late = Negotiator(env.com, now=lambda: dt.datetime.now(UTC) + dt.timedelta(hours=1))
    with pytest.raises(CheckoutError, match="истёк"):
        late.verify_quote(q, "anna", TWO)
    env.cfg.raw.setdefault("negotiation", {})["tiers"] = [{"min_qty": 2, "pct": 1}]   # owner tightened policy
    with pytest.raises(CheckoutError, match="текущей политике"):
        Negotiator(env.com).verify_quote(q, "anna", TWO)


def test_no_discount_for_excluded_or_single_items(env):
    n = Negotiator(env.com)
    r = n.negotiate("x", [{"sku": "single"}], "500")
    assert r["status"] == "closed" and "фиксированная" in r["message"]
    assert Negotiator(env.com).terms([{"sku": "trial"}, {"sku": "single"}])["allowed_pct"] == 0
