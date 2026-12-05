"""REST adapter in mock mode: 54-FZ receipts, hold/capture, refunds through the approval gateway."""
import pytest

from safepay.approvals import ApprovalGateway, executor_from_env, rest_api, rest_mode
from safepay.rest import build_receipt, validate_receipt


@pytest.fixture(autouse=True)
def mock_mode(monkeypatch):
    monkeypatch.setenv("SAFEPAY_REST_MODE", "mock")
    monkeypatch.delenv("YOOKASSA_SECRET_KEY", raising=False)


def rest_order(env, sku="pass8", **kw):
    oid = env.com.create_checkout("anna", [{"sku": sku}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    return oid, env.com.complete_checkout(oid, flow="rest_payment", customer_email="anna@example.com", **kw)


def test_mode_switch(monkeypatch):
    assert rest_mode() == "mock"
    monkeypatch.setenv("SAFEPAY_REST_MODE", "live")
    assert rest_mode() == "manual"           # live without keys never pretends
    monkeypatch.setenv("YOOKASSA_SHOP_ID", "1")
    monkeypatch.setenv("YOOKASSA_SECRET_KEY", "test_zz-secret-zz")
    assert rest_mode() == "live" and "test_zz-secret-zz" not in repr(rest_api()[1])


def test_receipt_validation_rules():
    o = {"order_id": "X", "currency": "RUB", "amount": "1000.00",
         "cart": [{"title": "A", "price": "500.00", "qty": 1}]}
    r = build_receipt(o, customer_email="a@b.c")
    assert any("не равна" in e for e in validate_receipt(r, "1000.00"))
    r["items"][0]["vat_code"] = 99
    assert any("vat_code" in e for e in validate_receipt(r, "500.00"))


def test_rest_payment_with_receipt_then_sandbox_confirm(env):
    oid, r = rest_order(env)
    assert r.status == "awaiting_payment" and r.data["rest_mode"] == "mock" and "yoomoney.ru" in r.data["url"]
    o = env.store.get_order(oid)
    assert o["flow"] == "rest_payment" and o["payment_id"].startswith("mock-")
    assert env.com.complete_checkout(oid, flow="rest_payment").data["replayed"]     # intent store
    env.com.events.simulate_paid(o)
    assert env.store.get_order(oid)["status"] == "completed"
    assert {e["type"] for e in env.store.ledger(order_id=oid)} == {"reserve", "capture"}


def test_missing_email_asks_for_input(env):
    oid = env.com.create_checkout("anna", [{"sku": "single"}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    assert env.com.complete_checkout(oid, flow="rest_payment").status == "needs_input"


def test_hold_then_capture_through_gateway(env):
    oid, r = rest_order(env, capture=False)
    env.com.events.simulate_paid(env.store.get_order(oid))
    assert env.store.get_order(oid)["status"] == "authorized"
    gw = ApprovalGateway(env.com, executor_from_env(env.store))
    ap = gw.propose("capture", oid, "5600.00", "услуга оказана")
    assert gw.decide(ap["approval_id"], True, "owner").status == "executed"
    assert env.store.get_order(oid)["status"] == "completed"


def test_refund_via_rest_mock_for_mcp_invoice_order(env):
    oid = env.com.create_checkout("anna", [{"sku": "pass8"}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    env.com.complete_checkout(oid)
    env.com.events.simulate_paid(env.store.get_order(oid))
    gw = ApprovalGateway(env.com, executor_from_env(env.store))
    assert gw.executor.name == "rest-mock"
    ap = gw.propose("refund", oid, "2800.00", "половина")
    d = gw.decide(ap["approval_id"], True, "owner")
    assert d.status == "executed" and d.data["yookassa_id"].startswith("mock-rf-")
    assert env.store.get_order(oid)["status"] == "partially_refunded"
    ap2 = gw.propose("refund", oid, "2800.00", "остаток")
    assert gw.decide(ap2["approval_id"], True, "owner").status == "executed"
    ap3 = gw.propose("refund", oid, "1.00", "ещё")
    assert gw.decide(ap3["approval_id"], True, "owner").status == "failed"


def test_mock_requires_receipt_and_idempotence():
    import httpx
    from safepay.rest_mock import FakeYooKassaREST
    from safepay.store import Store
    t = FakeYooKassaREST(Store())
    c = httpx.Client(transport=t, base_url="https://api.yookassa.ru/v3")
    body = {"amount": {"value": "10.00", "currency": "RUB"}}
    assert c.post("/payments", json=body).status_code == 400                           # no key
    r = c.post("/payments", json=body, headers={"Idempotence-Key": "k"})
    assert "Receipt is missing" in r.json()["description"]
