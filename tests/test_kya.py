"""Know Your Agent: one agent key = one identity across all businesses of the runtime."""
import base64
import time
from decimal import Decimal

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from conftest import FIX
from safepay import kya
from safepay.commerce import Commerce
from safepay.config import load_config
from safepay.fake_mcp import FakeYooKassaMCP
from safepay.mandates import MandateSigner, new_open_mandate
from safepay.store import Store
from safepay.x402 import requirements, sign_request, verify_agent


def _pub(k):
    return base64.urlsafe_b64encode(k.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode().rstrip("=")


def _runtime(agents: dict[str, dict[str, str]]):
    """agents: merchant file stem -> {kid: pub}. Returns {merchant_id: Commerce} with standing mandates."""
    out = {}
    for stem, keys in agents.items():
        cfg = load_config(FIX / "merchants" / f"{stem}.yaml")
        object.__setattr__(cfg, "x402", {"require_signature": True, "max_skew_seconds": 300, "agents": keys})
        object.__setattr__(cfg, "daily_cap", Decimal("1000000000"))
        signer = MandateSigner("t")
        com = Commerce(cfg, FakeYooKassaMCP(), Store(), signer)
        m = new_open_mandate(signer, cfg.merchant_id, budget=Decimal("100000000"), max_per_order=Decimal("100000"),
                             max_invoices=10000)
        com.store.save_mandate(m)
        com.mid = m["id"]
        out[cfg.merchant_id] = com
    return out


def _call(com, key, kid, sku):
    path = f"/x402/{com.cfg.merchant_id}/{sku}"
    chk = verify_agent(com, "GET", path, {k.lower(): v for k, v in sign_request(key, kid, "GET", path).items()})
    if not chk.ok:
        return chk.error
    return requirements(com, chk.agent, sku, com.mid)["accepts"][0]


def _expire_all(com, status="expired"):
    for o in com.store.orders(status="awaiting_payment"):
        com.store.update_order(o["order_id"], status=status)


@pytest.fixture
def two():
    k = Ed25519PrivateKey.generate()
    rt = _runtime({"yoga_studio": {"bot-a": _pub(k)}, "online_school": {"robo": _pub(k)}})
    return k, rt


def test_same_key_is_one_agent_whatever_its_name(two):
    k, rt = two
    yoga, school = rt.values()
    assert kya.agent_of(yoga, "x402:bot-a") == kya.agent_of(school, "x402:robo") == kya.fingerprint(_pub(k))


def _order(com, kid, end_status=None):
    sku = com.cfg.catalog[0].sku
    r = com.create_checkout(f"x402:{kid}", [{"sku": sku, "qty": 1}], mandate_id=com.mid)
    res = com.complete_checkout(r.data["order"]["order_id"], com.mid)
    if end_status:
        com.store.update_order(r.data["order"]["order_id"], status=end_status)
    return res


@pytest.mark.parametrize("ending,expect,level", [("expired", "pending_approval", "risky"),
                                                 ("completed", "awaiting_payment", "trusted")])
def test_history_at_two_businesses_decides_at_the_third(ending, expect, level):
    k = Ed25519PrivateKey.generate()
    rt = _runtime({"yoga_studio": {"bot-a": _pub(k)}, "online_school": {"robo": _pub(k)},
                   "craft_market": {"newcomer": _pub(k)}})
    yoga, school, craft = rt.values()
    # 2 invoices at the yoga studio, 1 at the school (x402 calls register the key at each business)
    assert _call(yoga, k, "bot-a", yoga.cfg.catalog[0].sku)["status"] == "awaiting_payment"
    _expire_all(yoga, ending)
    assert _order(yoga, "bot-a", ending).status == "awaiting_payment"
    assert _call(school, k, "robo", school.cfg.catalog[0].sku)["status"] == "awaiting_payment"
    _expire_all(school, ending)
    assert isinstance(_call(craft, k, "newcomer", craft.cfg.catalog[0].sku), dict)
    for o in craft.store.orders():
        craft.store.update_order(o["order_id"], status="canceled" if ending == "expired" else "completed")
    rep = kya.registry().reputation(kya.fingerprint(_pub(k)))
    assert rep["level"] == level and rep["businesses"] == 3
    r = _order(craft, "newcomer")
    assert r.status == expect
    if level == "risky":
        assert any(s["code"] == "agent_unpaid_across" and s["points"] == 60 for s in r.data["risk"]["signals"])


def test_block_and_quarantine(two):
    k, rt = two
    yoga, school = rt.values()
    fp = kya.fingerprint(_pub(k))
    reg = kya.registry()
    reg.block(yoga.cfg.merchant_id, fp)
    assert "blocked by the owner" in _call(yoga, k, "bot-a", yoga.cfg.catalog[0].sku)
    assert isinstance(_call(school, k, "robo", school.cfg.catalog[0].sku), dict)       # other business: still fine
    reg.block(school.cfg.merchant_id, fp)
    rt2 = _runtime({"craft_market": {"x": _pub(k)}})
    (craft,) = rt2.values()
    assert "quarantined" in _call(craft, k, "x", craft.cfg.catalog[0].sku)             # third business never blocked it


def test_velocity_across_businesses(two):
    k, rt = two
    yoga, school = rt.values()
    kya.registry().velocity = 5
    res = [_call(c, k, kid, c.cfg.catalog[0].sku) for _ in range(3) for c, kid in ((yoga, "bot-a"), (school, "robo"))]
    assert sum(isinstance(r, str) and "velocity" in r for r in res) == 1                # 6th request in a minute


def test_bad_signatures_counted():
    k, other = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    (com,) = _runtime({"yoga_studio": {"bot": _pub(k)}}).values()
    for _ in range(3):
        assert _call(com, other, "bot", com.cfg.catalog[0].sku) == "bad signature"
    rep = kya.registry().reputation(kya.fingerprint(_pub(k)))
    assert rep["totals"]["sig_failures"] == 3 and rep["signals"][0]["code"] == "agent_sig_failures"


def test_chat_customers_untouched(two):
    k, rt = two
    yoga, _ = rt.values()
    assert kya.agent_of(yoga, "maria") is None and kya.agent_of(yoga, "acp:tok.x:abc") is None
    assert kya.agent_kid("acp:sig.bot-a:1234") == "bot-a"


def test_agents_api_block_refuses_signed_calls():
    import hashlib
    from fastapi.testclient import TestClient
    from safepay import web
    c = TestClient(web.app)
    key = Ed25519PrivateKey.from_private_bytes(hashlib.sha256(b"safepay-demo-agent").digest())
    sku = load_config(FIX / "merchants" / "yoga_studio.yaml").catalog[0].sku
    path = f"/x402/yoga_studio/{sku}"
    assert c.get(path, headers=sign_request(key, "demo-agent", "GET", path)).status_code == 402
    path_s = f"/x402/online_school/{load_config(FIX / 'merchants' / 'online_school.yaml').catalog[0].sku}"
    assert c.get(path_s, headers=sign_request(key, "demo-agent", "GET", path_s)).status_code == 402
    ag = c.get("/api/yoga_studio/agents").json()["agents"]
    me = next(a for a in ag if a["kid_here"] == "demo-agent")
    assert me["businesses"] == 2 and me["totals"]["verified"] == 2        # same key at both businesses
    r = c.post(f"/api/yoga_studio/agents/{me['fp']}/block", json={}).json()
    assert r["blocked_by"]
    resp = c.get(path, headers=sign_request(key, "demo-agent", "GET", path))
    assert resp.status_code == 401 and "blocked" in resp.json()["error"]
    assert c.get(path_s, headers=sign_request(key, "demo-agent", "GET", path_s)).status_code == 402
    c.post(f"/api/yoga_studio/agents/{me['fp']}/block", json={"blocked": False})


def test_owner_registers_fresh_agent_key():
    from fastapi.testclient import TestClient
    from safepay import web
    c = TestClient(web.app)
    k = Ed25519PrivateKey.generate()
    pub = _pub(k)
    sku = load_config(FIX / "merchants" / "yoga_studio.yaml").catalog[0].sku
    path = f"/x402/yoga_studio/{sku}"
    assert c.get(path, headers=sign_request(k, "fresh-1", "GET", path)).status_code == 401      # unknown key
    r = c.post("/api/yoga_studio/agents/register", json={"kid": "fresh-1", "pub": pub})
    assert r.status_code == 200 and r.json()["fp"] == kya.fingerprint(pub)
    assert c.get(path, headers=sign_request(k, "fresh-1", "GET", path)).status_code == 402
    # the id cannot be hijacked by another key; garbage keys refused
    assert c.post("/api/yoga_studio/agents/register", json={"kid": "fresh-1", "pub": _pub(Ed25519PrivateKey.generate())}).status_code == 400
    assert c.post("/api/yoga_studio/agents/register", json={"kid": "demo-agent", "pub": pub}).status_code == 400
    assert c.post("/api/yoga_studio/agents/register", json={"kid": "x", "pub": "abc"}).status_code == 400
    ag = c.get("/api/yoga_studio/agents").json()["agents"]
    assert any(a["kid_here"] == "fresh-1" and a["businesses"] == 1 for a in ag)


def test_owner_pin_guards_registration(monkeypatch):
    from fastapi.testclient import TestClient
    from safepay import web
    monkeypatch.setenv("SAFEPAY_OWNER_PIN", "4242")
    c = TestClient(web.app)
    pub = _pub(Ed25519PrivateKey.generate())
    assert c.post("/api/yoga_studio/agents/register", json={"kid": "p1", "pub": pub}).status_code == 403
    assert c.post("/api/yoga_studio/agents/register", json={"kid": "p1", "pub": pub, "pin": "4242"}).status_code == 200
