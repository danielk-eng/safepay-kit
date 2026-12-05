"""Usage billing: meters -> one invoice per period via MCP create_invoice (yoga studio corporate visits)."""
import datetime as dt
from decimal import Decimal

import pytest

from conftest import ROOT
from safepay.commerce import CheckoutError, Commerce
from safepay.config import load_config
from safepay.fake_mcp import FakeYooKassaMCP
from safepay.mandates import MandateSigner, new_open_mandate
from safepay.metering import Metering
from safepay.store import Store

CFG = load_config(ROOT / "merchants" / "yoga_studio.yaml")


class Clock:
    def __init__(self):
        self.t = dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.timezone.utc)

    def __call__(self):
        return self.t


@pytest.fixture
def m():
    mcp, store, signer = FakeYooKassaMCP(), Store(), MandateSigner("t")
    com = Commerce(CFG, mcp, store, signer)
    a = CFG.agent_mandate
    md = new_open_mandate(signer, CFG.merchant_id, budget=Decimal(a["budget"]), max_per_order=Decimal(a["max_per_order"]),
                          allowed_skus=a["allowed_skus"])
    store.save_mandate(md)
    clock = Clock()
    me = Metering(com, now=clock)
    me.mid, me.clock, me.mcp = md["id"], clock, mcp
    return me


def visits(m, n, cust="corp-nevsky", start=0):
    for i in range(n):
        m.record(cust, "corp-visits", 1, f"chk-{cust}-{start + i}")


def test_metered_sku_not_sold_in_chat(m):
    assert "corp-visit" not in {i["sku"] for i in m.c.search_catalog("")}
    assert "corp-visit" not in {i["sku"] for i in m.c.product_feed()}
    with pytest.raises(CheckoutError):
        m.c.create_checkout("maria", [{"sku": "corp-visit", "qty": 3}])


def test_replay_of_event_is_not_counted(m):
    visits(m, 3)
    r = m.record("corp-nevsky", "corp-visits", 1, "chk-corp-nevsky-0")
    assert r["status"] == "duplicate" and r["used"] == 3


def test_close_period_issues_one_invoice_via_mcp(m):
    visits(m, 23)
    pv = m.preview("corp-nevsky", "corp-visits")
    assert pv["billable"] == 23 and pv["amount"] == "26450.00"
    r = m.close("corp-nevsky", "corp-visits", m.mid)
    assert r.status == "awaiting_payment", r.message
    assert r.data["order"]["amount"] == "26450.00"
    assert [c[0] for c in m.mcp.calls].count("create_invoice") == 1
    # retry of the same close: same order, no second invoice
    r2 = m.close("corp-nevsky", "corp-visits", m.mid)
    assert r2.status == "nothing_due"
    # a crash between invoice and period roll: the retry reuses the same checkout (idempotency key)
    again = m.c.create_checkout("corp-nevsky", [{"sku": "corp-visit", "qty": 23}], usage=True,
                                idempotency_key="usage:corp-visits:corp-nevsky:1")
    assert again.data["replayed"] and again.data["order"]["order_id"] == r.data["order"]["order_id"]
    assert [c[0] for c in m.mcp.calls].count("create_invoice") == 1
    assert m.preview("corp-nevsky", "corp-visits")["used"] == 0          # new period started


def test_cap_refuses_and_tells_owner(m):
    visits(m, 40)
    r = m.record("corp-nevsky", "corp-visits", 1, "chk-extra")
    assert r["status"] == "cap_reached" and r["used"] == 40
    assert any("Лимит метра" in x["text"] for x in m.store.outbox("owner"))


def test_over_mandate_goes_to_owner(m):
    visits(m, 30)               # 30 x 1150 = 34500 > max_per_order 30000
    r = m.close("corp-nevsky", "corp-visits", m.mid)
    assert r.status == "pending_approval"
    assert [c[0] for c in m.mcp.calls].count("create_invoice") == 0


def test_autopilot_closes_due_periods(m):
    visits(m, 5)
    assert m.tick(m.mid) == []
    m.clock.t += dt.timedelta(days=31)
    out = m.tick(m.mid)
    assert out and out[0]["amount"] == "5750.00" and out[0]["status"] == "awaiting_payment"
    assert m.overview()["billed_total"] == "5750.00"


def test_usage_api(monkeypatch):
    from fastapi.testclient import TestClient
    from safepay import web
    monkeypatch.setitem(web.MERCHANTS, "yoga_real", ROOT / "merchants" / "yoga_studio.yaml")
    web._kits.pop("yoga_real", None)
    c = TestClient(web.app)
    cust = f"corp-t{dt.datetime.now().timestamp():.0f}"
    for i in range(3):
        assert c.post("/api/yoga_real/usage", json={"customer": cust, "meter": "corp-visits", "units": 1,
                                                   "event_id": f"{cust}-{i}"}).json()["used"] == i + 1
    assert c.post("/api/yoga_real/usage", json={"customer": cust, "meter": "corp-visits", "units": 1,
                                               "event_id": f"{cust}-0"}).json()["status"] == "duplicate"
    o = c.get("/api/yoga_real/usage").json()
    assert any(u["customer"] == cust and u["amount"] == "3450.00" for u in o["open"])
    r = c.post(f"/api/yoga_real/usage/{cust}/close", json={"meter": "corp-visits"}).json()
    assert r["status"] == "awaiting_payment" and r["order"]["amount"] == "3450.00"
    assert "corp-visit" not in c.get("/api/yoga_real/feed").text
