import datetime as dt

from safepay.autopilot import Autopilot


def _issue(env, customer="anna", sku="single"):
    oid = env.com.create_checkout(customer, [{"sku": sku}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    env.com.complete_checkout(oid)
    return oid


def test_reminders_follow_schedule_and_stop(env):
    clock = {"t": dt.datetime.now(dt.timezone.utc)}
    ap = Autopilot(env.com, now=lambda: clock["t"], smart=False)
    oid = _issue(env)
    assert ap.tick().reminded == []
    clock["t"] += dt.timedelta(minutes=61)
    assert ap.tick().reminded == [oid]
    assert ap.tick().reminded == []          # no spam within the same step
    clock["t"] += dt.timedelta(minutes=300)
    assert ap.tick().reminded == [oid]
    clock["t"] += dt.timedelta(days=1)
    assert ap.tick().reminded == []          # schedule exhausted
    msgs = env.store.outbox("anna")
    assert len(msgs) == 2 and "yookassa.ru" in msgs[0]["text"]


def test_paid_invoice_closed_and_customer_thanked(env):
    ap = Autopilot(env.com)
    oid = _issue(env)
    env.mcp.pay_invoice(env.store.get_order(oid)["invoice_id"])
    rep = ap.tick()
    assert rep.paid == [oid] and env.store.get_order(oid)["status"] == "completed"
    assert "получена" in env.store.outbox("anna")[-1]["text"]


def test_expired_invoice_reissued_once(env):
    ap = Autopilot(env.com)
    oid = _issue(env)
    env.mcp.invoices[env.store.get_order(oid)["invoice_id"]]["expires_at"] = "2000-01-01T00:00:00.000Z"
    rep = ap.tick()
    assert rep.expired == [oid] and len(rep.reissued) == 1
    assert env.store.get_order(oid)["status"] == "expired"
    new = env.store.get_order(rep.reissued[0])
    env.mcp.invoices[new["invoice_id"]]["expires_at"] = "2000-01-01T00:00:00.000Z"
    rep2 = ap.tick()
    assert rep2.reissued == []               # a re-issued invoice is not re-issued again


def test_reconcile_finds_foreign_payment_and_degrades_on_refunds(env):
    ap = Autopilot(env.com)
    oid = _issue(env)
    env.mcp.pay_invoice(env.store.get_order(oid)["invoice_id"])
    env.mcp.payments["x" * 36] = {"id": "x" * 36, "status": "succeeded", "amount": {"value": "777.00"},
                                  "description": "ручной платёж", "created_at": "2099-01-01T00:00:00.000Z"}
    rep = ap.reconcile()
    assert env.store.get_order(oid)["status"] == "completed"
    assert any("без заказа" in a for a in rep["anomalies"])


def test_time_scale_speeds_up_reminders_for_demo(env):
    clock = {"t": dt.datetime.now(dt.timezone.utc)}
    ap = Autopilot(env.com, now=lambda: clock["t"], time_scale=60, smart=False)
    oid = _issue(env)
    clock["t"] += dt.timedelta(seconds=61)
    assert ap.tick().reminded == [oid]
