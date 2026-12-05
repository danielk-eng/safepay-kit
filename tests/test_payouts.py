import datetime as dt
from decimal import Decimal

import pytest

from safepay.approvals import ApprovalGateway
from safepay.commerce import Commerce
from safepay.config import load_config
from safepay.fake_mcp import FakeYooKassaMCP
from safepay.mandates import MandateSigner, new_open_mandate
from safepay.payouts import PayoutDesk
from safepay.store import Store
from tests.conftest import ROOT


@pytest.fixture
def mk(monkeypatch):
    monkeypatch.setenv("SAFEPAY_REST_MODE", "mock")
    cfg = load_config(ROOT / "tests" / "fixtures" / "merchants" / "craft_market.yaml")
    store, signer = Store(), MandateSigner("test-key")
    com = Commerce(cfg, FakeYooKassaMCP(), store, signer)
    com.risk.enabled = False
    m = new_open_mandate(signer, cfg.merchant_id, budget=Decimal("100000"), max_per_order=Decimal("15000"))
    store.save_mandate(m)

    def buy(items, customer="buyer"):
        oid = com.create_checkout(customer, items, mandate_id=m["id"]).data["order"]["order_id"]
        com.complete_checkout(oid)
        com.events.simulate_paid(store.get_order(oid))
        return oid
    return type("M", (), {"com": com, "store": store, "buy": buy, "mandate": m})


def test_split_by_seller_with_individual_commission(mk):
    oid = mk.buy([{"sku": "ceramics", "qty": 2}, {"sku": "candles", "qty": 1}])
    lines = {l["seller"]: l for l in PayoutDesk(mk.com).split(mk.store.get_order(oid))}
    assert lines["gleb"]["gross"] == Decimal("7000.00") and lines["gleb"]["fee"] == Decimal("1050.00")
    assert lines["alisa"]["fee"] == Decimal("264.00")                       # 12% personal commission
    assert lines["gleb"]["net"] + lines["alisa"]["net"] + lines["gleb"]["fee"] + lines["alisa"]["fee"] == \
        Decimal("9200.00")


def test_refund_reduces_seller_balance_pro_rata_and_reserve_held(mk):
    oid = mk.buy([{"sku": "ceramics", "qty": 2}, {"sku": "candles", "qty": 1}])
    mk.store.post(oid, "refund", "2200.00", mk.mandate["id"], ref="r1")
    b = PayoutDesk(mk.com).balances()
    # gleb: 7000*0.85=5950 minus refund share 2200*7000/9200=1673.91 less fee back 251.09 -> 4527.18
    assert b["gleb"]["earned"] == "4527.18"
    assert b["gleb"]["reserve"] == "452.72" and b["gleb"]["available"] == "4074.46"


def test_payout_goes_through_owner_approval_and_rest_with_idempotency(mk):
    mk.buy([{"sku": "leather", "qty": 2}])
    d = PayoutDesk(mk.com)
    avail = Decimal(d.balances()["timur"]["available"])
    p = d.propose("timur")
    assert p["ok"] and Decimal(p["amount"]) == avail
    assert d.propose("timur", "1")["ok"] is False                          # below min or already pending
    assert Decimal(d.balances()["timur"]["available"]) == 0                 # pending is reserved
    r = ApprovalGateway(mk.com).decide(p["approval_id"], True, "owner")
    assert r.ok and r.data["type"] == "sbp" and r.data["mode"] == "mock" and r.data["payout_id"]
    b = d.balances()["timur"]
    assert b["paid_out"] == str(avail) and b["available"] == "0.00"
    assert ApprovalGateway(mk.com).decide(p["approval_id"], True, "owner").ok is False   # no double payout


def test_cannot_overdraw_and_rejection_frees_balance(mk):
    mk.buy([{"sku": "candles", "qty": 1}])
    d = PayoutDesk(mk.com)
    assert d.propose("alisa", "99999")["ok"] is False
    p = d.propose("alisa")
    if not p["ok"]:                                                         # 2200*0.88*0.9 = 1742.40 >= min 1000
        pytest.fail(p)
    ApprovalGateway(mk.com).decide(p["approval_id"], False, "owner")
    assert d.balances()["alisa"]["available"] == p["amount"]


def test_hold_days_delay_payable_money(mk):
    mk.com.cfg.raw["marketplace"]["hold_days"] = 3
    mk.buy([{"sku": "ceramics", "qty": 1}])
    d = PayoutDesk(mk.com)
    assert d.balances()["gleb"]["available"] == "0.00" and d.balances()["gleb"]["held"] == "2975.00"
    later = PayoutDesk(mk.com, now=lambda: dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=4))
    assert later.balances()["gleb"]["available"] != "0.00"


def test_live_without_payout_keys_degrades_to_manual(mk, monkeypatch):
    mk.buy([{"sku": "leather", "qty": 1}])
    p = PayoutDesk(mk.com).propose("timur")
    monkeypatch.setenv("SAFEPAY_REST_MODE", "live")
    monkeypatch.setenv("YOOKASSA_SHOP_ID", "1")
    monkeypatch.setenv("YOOKASSA_SECRET_KEY", "x")
    monkeypatch.delenv("YOOKASSA_PAYOUT_AGENT_ID", raising=False)
    r = ApprovalGateway(mk.com).decide(p["approval_id"], True, "owner")
    assert r.status == "waiting_manual_execution" and r.data["mode"] == "manual"
    b = PayoutDesk(mk.com).balances()["timur"]
    assert b["paid_out"] == "0.00" and b["pending"] == p["amount"]      # reserved, not counted as paid
