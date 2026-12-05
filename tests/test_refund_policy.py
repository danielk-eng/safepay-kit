"""Online school refund policy (offer §6, ЗОЗПП art. 32) computed by code from LMS facts."""
import datetime as dt

from conftest import ROOT
from safepay.commerce import Commerce
from safepay.config import load_config
from safepay.fake_mcp import FakeYooKassaMCP
from safepay.mandates import MandateSigner, new_open_mandate
from safepay.refund_policy import compute
from safepay.refunds import RefundDesk
from safepay.store import Store
from decimal import Decimal

CFG = load_config(ROOT / "merchants" / "online_school.yaml")
NOW = dt.datetime(2026, 12, 5, 12, tzinfo=dt.timezone.utc)


def order(sku, price, days):
    return {"cart": [{"sku": sku, "title": sku, "price": price, "qty": 1}],
            "created_at": (NOW - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")}


def test_day10_20pct_full():
    r = compute(CFG, order("course-seo", "9800.00", 10), {"progress_pct": 20}, NOW)
    assert r["decision"] == "full" and r["amount"] == "9800.00"


def test_day20_50pct_course_partial_by_lessons():
    r = compute(CFG, order("course-seo", "9800.00", 20), {"progress_pct": 50}, NOW)
    assert r["decision"] == "partial" and r["amount"] == "4900.00"


def test_day5_but_40pct_partial():
    r = compute(CFG, order("course-web", "9800.00", 5), {"progress_pct": 40}, NOW)
    assert r["amount"] == "5880.00"


def test_subscription_pro_rata_period():
    r = compute(CFG, order("all-3m", "6750.00", 30), {"progress_pct": 50}, NOW)
    assert r["amount"] == "4500.00"                    # 60 of 90 days unused
    r = compute(CFG, order("all-1m", "2500.00", 40), {"progress_pct": 10}, NOW)
    assert r["decision"] == "deny" and r["amount"] == "0.00"


def test_boundaries_14_days_30_pct():
    assert compute(CFG, order("course-seo", "9800.00", 14), {"progress_pct": 30}, NOW)["decision"] == "full"
    assert compute(CFG, order("course-seo", "9800.00", 15), {"progress_pct": 0}, NOW)["decision"] == "partial"


def test_no_lms_facts_goes_to_owner():
    assert compute(CFG, order("course-seo", "9800.00", 3), None, NOW)["decision"] == "need_facts"


def test_desk_uses_code_amount_even_if_llm_says_otherwise():
    st, signer = Store(":memory:", CFG.merchant_id), MandateSigner("k")
    com = Commerce(CFG, FakeYooKassaMCP(), st, signer)
    m = new_open_mandate(signer, CFG.merchant_id, budget=Decimal("100000"), max_per_order=Decimal("20000"))
    st.save_mandate(m)
    oid = com.create_checkout("ivan", [{"sku": "course-seo", "qty": 1}], mandate_id=m["id"]).data["order"]["order_id"]
    com.complete_checkout(oid, m["id"])
    com.events.simulate_paid(st.get_order(oid))
    st.kv_put(f"lms:{oid}", {"progress_pct": 50, "paid_at": (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=20))
              .strftime("%Y-%m-%dT%H:%M:%SZ")})
    greedy = lambda o, reason, req, rules: {"decision": "approve", "amount": "9800", "rationale": "x", "reply": "ok"}  # noqa
    r = RefundDesk(com, greedy).request(oid, "не подошло", customer="ivan")
    assert r.data["recommendation"] == "partial" and r.data["amount"] == "4900.00"
    assert "РАСЧЁТ" not in r.data["rationale"] and "частичный" in r.data["rationale"]
