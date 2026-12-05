"""Daily cap counts paid + still payable invoices; e2e runs on a test twin; demo release is owner-only."""
import datetime as dt
import os
import tempfile
from decimal import Decimal

os.environ.pop("YOOKASSA_MCP_TOKEN", None)
os.environ.setdefault("SAFEPAY_DB_DIR", tempfile.mkdtemp(prefix="safepay-test-"))

from fastapi.testclient import TestClient

from safepay.web import app, kit

client = TestClient(app)


def test_expired_and_released_unpaid_invoices_leave_the_cap(env):
    o1 = env.com.create_checkout("a", [{"sku": "single"}]).data["order"]["order_id"]
    o2 = env.com.create_checkout("b", [{"sku": "single"}]).data["order"]["order_id"]
    env.com.complete_checkout(o1, mandate_id=env.mandate["id"]); env.com.complete_checkout(o2, mandate_id=env.mandate["id"])
    assert env.com._spent_today() > 0
    full = env.com._spent_today()
    past = (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    env.store.update_order(o1, expires_at=past)
    assert env.com._spent_today() == full - Decimal(env.store.get_order(o1)["amount"])
    env.store.update_order(o2, extra={"cap_released": True})
    assert env.com._spent_today() == 0


def test_test_twin_has_own_store_and_short_invoices():
    t, real = kit("yoga_studio_e2e"), kit("yoga_studio")
    assert t.c.cfg.merchant_id == real.c.cfg.merchant_id + "-e2e" and t.c.cfg.invoice_ttl_hours == 1
    assert t.c.store is not real.c.store
    assert client.get("/api/yoga_studio_e2e/limits").json()["daily_cap"] == str(real.c.cfg.daily_cap)
    assert "yoga_studio_e2e" not in [m["id"] for m in client.get("/api/merchants").json()] \
        if client.get("/api/merchants").status_code == 200 else True


def test_demo_release_only_in_public_demo(monkeypatch):
    monkeypatch.delenv("SAFEPAY_PUBLIC_DEMO", raising=False)
    assert client.post("/api/yoga_studio/demo/release-unpaid", json={}).status_code == 403
    monkeypatch.setenv("SAFEPAY_PUBLIC_DEMO", "1")
    monkeypatch.setenv("SAFEPAY_OWNER_PIN", "4321")
    assert client.post("/api/yoga_studio/demo/release-unpaid", json={}).status_code in (401, 403)
    r = client.post("/api/yoga_studio/demo/release-unpaid", json={"pin": "4321"}).json()
    assert r["ok"] and Decimal(r["spent_today"]) >= 0


def test_demo_archive_test_traffic(monkeypatch):
    monkeypatch.delenv("SAFEPAY_OWNER_PIN", raising=False)
    monkeypatch.delenv("SAFEPAY_PUBLIC_DEMO", raising=False)
    assert client.post("/api/yoga_studio/demo/archive-test-traffic", json={}).status_code == 403
    monkeypatch.setenv("SAFEPAY_PUBLIC_DEMO", "1")
    k = kit("yoga_studio")
    testy = k.c.create_checkout("maria999999", [{"sku": "single"}]).data["order"]["order_id"]
    demo = k.c.create_checkout("demo:reset-check-1", [{"sku": "single"}]).data["order"]["order_id"]
    agent = k.c.create_checkout("acp:anon:ff00", [{"sku": "single"}]).data["order"]["order_id"]
    real = k.c.create_checkout("maria", [{"sku": "single"}]).data["order"]["order_id"]
    r = client.post("/api/yoga_studio/demo/archive-test-traffic", json={}).json()
    assert r["archived"] >= 3
    orders = {o["order_id"]: o for o in client.get("/api/yoga_studio/state").json()["orders"]}
    assert orders[testy]["archived"] and orders[demo]["archived"] and orders[agent]["archived"]
    assert not orders[real]["archived"]                  # the live demo narrative never matches
    again = client.post("/api/yoga_studio/demo/archive-test-traffic", json={}).json()
    assert again["archived"] == 0                        # idempotent
    back = client.post("/api/yoga_studio/demo/archive-test-traffic", json={"unarchive": True}).json()
    assert back["unarchived"] >= 3                       # reversible, nothing is deleted
    assert (k.c.store.get_order(testy).get("extra") or {}).get("archived") is False


def test_tick_budget_polls_least_recently_polled_first_and_skips_released(env):
    from safepay.autopilot import Autopilot
    ap = Autopilot(env.com)
    polled = []
    env.com.events.poll_invoice = lambda o: polled.append(o["order_id"]) or "pending"
    ids = []
    for i in range(4):
        o = env.com.create_checkout(f"u{i}", [{"sku": "single", "qty": 1}], mandate_id=env.mandate["id"])
        ids.append(o.data["order"]["order_id"] if hasattr(o, "data") else o.as_dict()["order"]["order_id"])
        env.com.complete_checkout(ids[-1])
    ap.tick(budget_s=0)                     # no time: nothing polled
    assert polled == []
    env.store.update_order(ids[0], extra={"cap_released": True})
    ap.tick(budget_s=60)                    # released test invoice is skipped, the rest polled
    assert ids[0] not in polled and set(polled) == set(ids[1:])
    polled.clear()
    ap.tick()                               # a full pass (tests, owner button) still polls everything
    assert set(polled) == set(ids)
