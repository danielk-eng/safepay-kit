import datetime as dt

import pytest

from safepay.approvals import rest_api
from safepay.subscriptions import Billing, plan_retry

T0 = dt.datetime(2026, 12, 5, 12, 0, tzinfo=dt.timezone.utc)


@pytest.fixture(autouse=True)
def mock_mode(monkeypatch):
    monkeypatch.setenv("SAFEPAY_REST_MODE", "mock")
    monkeypatch.delenv("YOOKASSA_SECRET_KEY", raising=False)


@pytest.fixture
def billing(env):
    clock = {"now": T0}
    b = Billing(env.com, now=lambda: clock["now"])
    b.clock = clock
    return b


def activate(env, billing):
    r = billing.subscribe("anna", "monthly", "anna@example.com", mandate_id=env.mandate["id"])
    assert r.status == "awaiting_payment" and r.data["url"]
    env.com.events.simulate_paid(env.store.get_order(r.data["subscription"]["first_order"]))
    return billing.get(r.data["subscription"]["id"])


def test_first_payment_creates_signed_recurring_mandate(env, billing):
    sub = activate(env, billing)
    assert sub["status"] == "active" and sub["payment_method_id"]
    m = env.store.get_mandate(sub["mandate_id"])
    assert m["vct"] == "safepay.mandate.recurring.1" and env.signer.verify(m, "owner")
    assert m["max_amount"] == "5600.00" and m["consent"]["payment_id"]
    assert env.store.mandates("recurring")


def test_due_charge_once_per_period(env, billing):
    sub = activate(env, billing)
    assert billing.tick(T0 + dt.timedelta(days=10))["charged"] == []          # not due
    now = T0 + dt.timedelta(days=30, hours=1)
    assert billing.tick(now)["charged"] == [sub["id"]]
    assert billing.tick(now)["charged"] == []                                 # no double charge
    s = billing.get(sub["id"])
    assert s["period"] == 2 and s["next_charge_at"].startswith("2027-02-03")
    charged = [o for o in env.store.orders() if o["flow"] == "recurring"]
    assert len(charged) == 1 and charged[0]["status"] == "completed"
    assert {e["type"] for e in env.store.ledger(order_id=charged[0]["order_id"])} == {"reserve", "capture"}


def test_smart_retry_on_payday_then_success(env, billing):
    sub = activate(env, billing)
    _, api = rest_api(env.store)
    api.mock_transport.decline(sub["payment_method_id"], 1, "insufficient_funds")
    now = T0 + dt.timedelta(days=30, hours=1)      # 04.01.2027
    rep = billing.tick(now)
    assert rep["declined"] == [sub["id"]] and "05.01" in rep["retry_scheduled"][0]
    s = billing.get(sub["id"])
    assert s["status"] == "past_due"
    rep2 = billing.tick(dt.datetime(2027, 1, 5, 8, tzinfo=dt.timezone.utc))
    assert rep2["charged"] == [sub["id"]] and billing.get(sub["id"])["status"] == "active"
    canceled = [o for o in env.store.orders() if o["flow"] == "recurring" and o["status"] == "canceled"]
    assert len(canceled) == 1 and "release" in {e["type"] for e in env.store.ledger(order_id=canceled[0]["order_id"])}


def test_hard_decline_stops_immediately(env, billing):
    sub = activate(env, billing)
    _, api = rest_api(env.store)
    api.mock_transport.decline(sub["payment_method_id"], 5, "card_expired")
    rep = billing.tick(T0 + dt.timedelta(days=31))
    assert rep["canceled"] == [sub["id"]] and billing.get(sub["id"])["status"] == "needs_card"


def test_cancel_revokes_mandate_and_stops_charges(env, billing):
    sub = activate(env, billing)
    billing.cancel(sub["id"], "anna")
    assert env.store.get_mandate(sub["mandate_id"])["_revoked"]
    assert billing.tick(T0 + dt.timedelta(days=40))["charged"] == []


def test_tampered_recurring_mandate_blocks_charge(env, billing):
    sub = activate(env, billing)
    m = env.store.get_mandate(sub["mandate_id"])
    m["max_amount"] = "999999.00"
    env.store.save_mandate(m)
    rep = billing.tick(T0 + dt.timedelta(days=31))
    assert rep["charged"] == [] and "подпись" in rep["skipped"][0]


def test_retry_policy():
    now = dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc)
    assert plan_retry("insufficient_funds", 1, now).at.day == 5
    assert plan_retry("issuer_unavailable", 2, now).at == now + dt.timedelta(days=3)
    assert not plan_retry("fraud_suspected", 1, now).retry
    assert not plan_retry("general_decline", 4, now).retry
