"""Promotions of the demo yoga studio (public data of YOGI ROOM) computed by code, deterministically."""
import datetime as dt
from decimal import Decimal

import pytest

from conftest import ROOT
from safepay import pricing
from safepay.commerce import CheckoutError, Commerce
from safepay.config import load_config
from safepay.fake_mcp import FakeYooKassaMCP
from safepay.mandates import MandateSigner
from safepay.store import Store

CFG = load_config(ROOT / "merchants" / "yoga_studio.yaml")
D = dt.date(2026, 12, 5)


def line(sku, qty=1, **opt):
    it = CFG.item(sku)
    ln = {"sku": sku, "title": it.title, "price": f"{it.price:.2f}", "qty": qty}
    if opt:
        ln["options"] = opt
    return ln


def total(lines):
    return sum(Decimal(x["price"]) * x["qty"] for x in lines)


def test_published_prices():
    assert [(i.sku, str(i.price)) for i in CFG.catalog if i.sku != "corp-visit"] == [
        ("trial", "800.00"), ("pass3", "4300.00"), ("pass5", "6500.00"), ("pass10", "11500.00"),
        ("pass20", "20100.00"), ("pass30", "27900.00")]


def test_no_facts_no_discount():
    out = pricing.apply(CFG, [line("pass10")], {}, D)
    assert out[0]["price"] == "11500.00" and "discount" not in out[0]


def test_morning_pass_minus_10():
    out = pricing.apply(CFG, [line("pass3", morning=True)], {}, D)
    assert out[0]["price"] == "3870.00"          # = 'Утренний абонемент 3870 ₽' on the studio's public card
    assert out[0]["discount"]["rule"] == "morning" and out[0]["list_price"] == "4300.00"


@pytest.mark.parametrize("bday,ok", [("12-05", True), ("11-28", True), ("12-12", True), ("11-27", False),
                                     ("12-13", False), ("01-01", False)])
def test_birthday_window_plus_minus_week(bday, ok):
    out = pricing.apply(CFG, [line("pass10")], {"birthday": bday}, D)
    assert (out[0]["price"] == "9775.00") is ok


def test_birthday_across_new_year():
    out = pricing.apply(CFG, [line("pass5")], {"birthday": "01-03"}, dt.date(2026, 12, 30))
    assert out[0]["price"] == "5525.00"


def test_renewal_without_gap_only():
    assert pricing.apply(CFG, [line("pass10")], {"pass_until": "2026-12-05"}, D)[0]["price"] == "10350.00"
    assert pricing.apply(CFG, [line("pass10")], {"pass_until": "2026-12-04"}, D)[0]["price"] == "11500.00"


def test_best_only_no_stacking():
    out = pricing.apply(CFG, [line("pass10", morning=True)], {"birthday": "12-05", "pass_until": "2027-01-01"}, D)
    assert out[0]["price"] == "9775.00" and out[0]["discount"]["rule"] == "birthday"     # 15% beats 10%


def test_trial_free_with_pass_on_first_visit():
    out = pricing.apply(CFG, [line("trial"), line("pass5")], {}, D)
    assert out[0]["price"] == "0.00" and total(out) == Decimal("6500.00")
    out = pricing.apply(CFG, [line("trial"), line("pass5")], {"visited": True}, D)    # not the first visit
    assert out[0]["price"] == "800.00"
    assert pricing.apply(CFG, [line("trial")], {}, D)[0]["price"] == "800.00"            # no pass, no gift


def test_trial_is_not_a_group_pass_option():
    out = pricing.apply(CFG, [line("trial", morning=True)], {"birthday": "12-05"}, D)
    assert out[0]["price"] == "800.00"


def test_checkout_uses_profile_from_store_not_chat():
    st = Store(":memory:", CFG.merchant_id)
    com = Commerce(CFG, FakeYooKassaMCP(), st, MandateSigner("k"))
    r = com.create_checkout("olga", [{"sku": "pass10", "qty": 1, "birthday": "12-05"}])   # the chat can't claim it
    assert r.data["order"]["amount"] == "11500.00"
    st.kv_put("profile:olga", {"birthday": pricing.today_for(CFG).strftime("%m-%d")})
    r = com.create_checkout("olga", [{"sku": "pass10", "qty": 1}])
    assert r.data["order"]["amount"] == "9775.00"
    r = com.create_checkout("anna", [{"sku": "pass3", "qty": 1, "morning": True}, {"sku": "trial", "qty": 1}])
    assert r.data["order"]["amount"] == "3870.00"
    with pytest.raises(CheckoutError):
        com.create_checkout("x", [{"sku": "pass30", "qty": 3}])


def test_school_catalog_from_offer():
    s = load_config(ROOT / "merchants" / "online_school.yaml")
    prices = {i.sku: str(i.price) for i in s.catalog}
    assert prices["all-1m"] == "2500.00" and prices["all-3m"] == "6750.00" and prices["all-6m"] == "12750.00"
    assert {v for k, v in prices.items() if k.startswith("course-")} == {"9800.00"}
    assert s.section("refunds")["policy"]["full_days"] == 14


def test_paid_customer_is_no_longer_first_visit():
    st = Store(":memory:", CFG.merchant_id)
    com = Commerce(CFG, FakeYooKassaMCP(), st, MandateSigner("k"))
    oid = com.create_checkout("lena", [{"sku": "trial", "qty": 1}]).data["order"]["order_id"]
    st.update_order(oid, status="completed")
    r = com.create_checkout("lena", [{"sku": "pass5", "qty": 1}, {"sku": "trial", "qty": 1}])
    assert r.data["order"]["amount"] == "7300.00"
