"""Tests for the gap-closing layers: intent store, cart mandates, event gateway, ledger,
state machine, approval gateway, tool permissions, x402 agent signatures, durability."""
import hashlib
import json
import time
from decimal import Decimal

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from safepay.agent import TOOL_ANNOTATIONS, Kit, tool_manifest
from safepay.approvals import ApprovalGateway, ManualExecutor, RemoteExecutor
from safepay.autopilot import Autopilot
from safepay.commerce import CheckoutError, Commerce
from safepay.fake_mcp import FakeYooKassaMCP
from safepay.intents import intent_key
from safepay.mandates import MandateSigner, new_open_mandate
from safepay.refunds import RefundDesk
from safepay.store import Store
from safepay.x402 import requirements, settle, sign_request, verify_agent


def issued(env, sku="single", qty=1):
    oid = env.com.create_checkout("anna", [{"sku": sku, "qty": qty}],
                                  mandate_id=env.mandate["id"]).data["order"]["order_id"]
    env.com.complete_checkout(oid)
    return oid


# --- (a) intent store -------------------------------------------------------
def test_intent_key_is_computed_by_code_and_bound_to_invoice(env):
    oid = issued(env)
    o = env.store.get_order(oid)
    rows = env.store.intents(oid)
    assert len(rows) == 1 and rows[0]["key"] == intent_key(env.cfg.merchant_id, o, "create_invoice")
    assert rows[0]["state"] == "done" and rows[0]["yk_object_id"] == o["invoice_id"]
    assert env.store.order_by_invoice(o["invoice_id"])["order_id"] == oid   # binding without MCP metadata


def test_changed_cart_gives_a_different_intent_key(env):
    oid = env.com.create_checkout("anna", [{"sku": "single"}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    k1 = intent_key(env.cfg.merchant_id, env.store.get_order(oid), "create_invoice")
    env.com.update_cart(oid, [{"sku": "single", "qty": 2}])
    k2 = intent_key(env.cfg.merchant_id, env.store.get_order(oid), "create_invoice")
    assert k1 != k2


def test_unknown_is_resolved_by_owner_with_invoice_id(env):
    env.mcp.fail_next = ["timeout_after_create"]
    oid = env.com.create_checkout("anna", [{"sku": "single"}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    assert env.com.complete_checkout(oid).status == "unknown"
    inv = next(iter(env.mcp.invoices))
    r = env.com.resolve_unknown(oid, inv)
    assert r.ok and env.store.get_order(oid)["status"] == "awaiting_payment"
    assert len([c for c in env.mcp.calls if c[0] == "create_invoice"]) == 1


# --- (b) checkout state machine + cart mandate --------------------------------
def test_cart_mandate_signed_by_agent_and_chained_to_intent(env):
    oid = issued(env)
    cms = env.store.mandates("cart")
    assert len(cms) == 1
    cm = cms[0]
    assert cm["intent_mandate_id"] == env.mandate["id"] and cm["kid"] == "agent"
    assert env.signer.verify(cm, "agent") and not env.signer.verify(cm, "owner")
    assert cm["cart_hash"] == env.store.get_order(oid)["cart_hash"]


def test_illegal_transition_rejected(env):
    oid = issued(env)
    with pytest.raises(CheckoutError):
        env.com._move(env.store.get_order(oid), "ready_for_payment")
    with pytest.raises(CheckoutError):
        env.com.update_cart(oid, [{"sku": "pass8"}])   # cart frozen after invoice


# --- (c) event gateway + ledger + reconciliation --------------------------------
def test_poll_emits_signed_event_once_and_posts_capture(env):
    oid = issued(env)
    env.mcp.pay_invoice(env.store.get_order(oid)["invoice_id"])
    Autopilot(env.com).tick()
    Autopilot(env.com).tick()
    evs = [e for e in env.store.events() if e["order_id"] == oid and e["status"] == "succeeded"]
    assert len(evs) == 1 and env.com.events.verify(evs[0])
    types = [e["type"] for e in env.store.ledger(order_id=oid)]
    assert types.count("reserve") == 1 and types.count("capture") == 1


def test_forged_event_fails_verification(env):
    oid = issued(env)
    env.mcp.pay_invoice(env.store.get_order(oid)["invoice_id"])
    env.com.refresh_status(oid)
    ev = dict(env.store.events()[0])
    p = json.loads(ev["payload"])
    p["status"] = "refunded"
    ev["payload"] = json.dumps(p)
    assert not env.com.events.verify(ev)


def test_sandbox_payment_goes_through_gateway_and_ledger(env):
    oid = issued(env)
    assert env.com.events.simulate_paid(env.store.get_order(oid))
    assert env.store.get_order(oid)["status"] == "completed"
    ev = [e for e in env.store.events() if e["order_id"] == oid and e["status"] == "succeeded"][0]
    assert ev["source"] == "sandbox"
    assert env.com.budget(env.mandate["id"])["captured"] == "900.00"


def test_reconcile_reports_ledger_and_sandbox(env):
    oid = issued(env)
    env.com.events.simulate_paid(env.store.get_order(oid))
    rep = Autopilot(env.com).reconcile()
    assert rep["by_status"]["completed"] == 1 and rep["paid_sum"] == "900.00" and rep["sandbox_events"] == 1
    assert not [a for a in rep["anomalies"] if "проводк" in a]


# --- (d) approval gateway + scoped tools ----------------------------------------
def test_agent_tools_are_never_destructive_and_money_out_is_human_only():
    m = tool_manifest()
    for role in ("customer", "owner"):
        assert all(not t.get("destructiveHint") for t in m[role])
    assert {t["name"] for t in m["human_only"]} == {"approve_refund", "approve_cancel", "approve_capture", "approve_payout"}
    assert all(name in TOOL_ANNOTATIONS for role in ("customer", "owner") for name in [t["name"] for t in m[role]])


def test_owner_agent_can_only_propose_refund(env):
    oid = issued(env)
    env.com.events.simulate_paid(env.store.get_order(oid))
    kit = Kit(env.com, None, RefundDesk(env.com, None, ManualExecutor()), Autopilot(env.com))
    r = kit.run_tool("owner", "owner", "propose_refund", {"order_id": oid, "reason": "болезнь"})
    assert r["status"] == "pending_owner"
    assert not [e for e in env.store.ledger(order_id=oid) if e["type"] == "refund"]   # nothing moved
    assert kit.run_tool("owner", "owner", "approve_refund", {})["ok"] is False
    assert kit.run_tool("customer", "anna", "propose_refund", {})["ok"] is False


def test_gateway_refund_posts_ledger_and_blocks_over_refund(env):
    oid = issued(env, "pass8")
    env.com.events.simulate_paid(env.store.get_order(oid))
    gw = ApprovalGateway(env.com, ManualExecutor())
    ap = gw.propose("refund", oid, "5600.00", "всё")
    assert gw.decide(ap["approval_id"], True, "owner").status == "waiting_manual_execution"
    assert env.store.get_order(oid)["status"] == "completed"           # nothing booked before execution
    assert not [e for e in env.store.ledger(order_id=oid) if e["type"] == "refund"]
    ap2 = gw.propose("refund", oid, "100.00", "ещё")
    assert gw.decide(ap2["approval_id"], True, "owner").status == "failed"   # in-flight refund reserves it
    assert gw.confirm_manual(ap["approval_id"], "owner").status == "verification_pending"
    r = gw.confirm_manual(ap["approval_id"], "owner", refund_id="rf-from-dashboard")
    assert r.status == "verified" and r.data["verified_by"] == "owner_confirmation"
    assert env.store.get_order(oid)["status"] == "refunded"


def test_remote_executor_signs_requests(monkeypatch):
    import httpx
    seen = {}

    def fake_post(url, content, timeout, headers):
        seen.update(url=url, body=content, sig=headers["x-signature"])
        return httpx.Response(200, json={"status": "waiting_manual"})
    monkeypatch.setattr(httpx, "post", fake_post)
    ex = RemoteExecutor("http://approvals:8090", "tok")
    assert ex.refund({"order_id": "o"}, "1.00", "k")["status"] == "waiting_manual"
    import hmac
    assert seen["sig"] == hmac.new(b"tok", seen["body"].encode(), hashlib.sha256).hexdigest()
    assert "tok" not in repr(ex)


def test_approval_service_rejects_unsigned(monkeypatch):
    monkeypatch.setenv("SAFEPAY_APPROVAL_TOKEN", "tok")
    from fastapi.testclient import TestClient
    from safepay.approval_service import app
    c = TestClient(app)
    assert c.post("/execute", json={"action": "refund"}).status_code == 401


# --- (e) x402 agent signatures ---------------------------------------------------
AGENT = Ed25519PrivateKey.from_private_bytes(hashlib.sha256(b"safepay-demo-agent").digest())
PATH = "/x402/yoga_studio/trial"


def _h(**kw):
    return {k.lower(): v for k, v in sign_request(AGENT, "demo-agent", "GET", PATH, **kw).items()}


def test_x402_signed_agent_accepted_and_replay_rejected(env):
    h = _h()
    assert verify_agent(env.com, "GET", PATH, h).agent == "demo-agent"
    assert verify_agent(env.com, "GET", PATH, h).error == "nonce already used"


def test_x402_rejects_unsigned_bad_expired_unknown(env):
    assert not verify_agent(env.com, "GET", PATH, {}).ok
    h = _h()
    h["x-agent-signature"] = h["x-agent-signature"][::-1]
    assert verify_agent(env.com, "GET", PATH, h).error == "bad signature"
    assert verify_agent(env.com, "GET", PATH, _h(created=int(time.time()) - 3600)).error == "signature expired"
    h = _h()
    h["x-agent-key-id"] = "mallory"
    assert verify_agent(env.com, "GET", PATH, h).error == "unknown agent key id"
    assert verify_agent(env.com, "GET", "/x402/yoga_studio/pass8", _h()).error == "bad signature"  # path bound


def test_x402_payer_is_the_verified_agent(env):
    req = requirements(env.com, "demo-agent", "trial", env.mandate["id"])
    oid = req["accepts"][0]["orderId"]
    env.com.events.simulate_paid(env.store.get_order(oid))
    assert settle(env.com, "demo-agent", "trial", oid)[0]
    assert not settle(env.com, "other-agent", "trial", oid)[0]


# --- durability -------------------------------------------------------------------
def test_state_survives_restart(tmp_path, cfg):
    db = str(tmp_path / "m.db")
    signer = MandateSigner("k")
    s1 = Store(db, cfg.merchant_id)
    c1 = Commerce(cfg, FakeYooKassaMCP(), s1, signer)
    m = new_open_mandate(signer, cfg.merchant_id, budget=Decimal("5000"), max_per_order=Decimal("3000"))
    s1.save_mandate(m)
    oid = c1.create_checkout("anna", [{"sku": "single"}], mandate_id=m["id"]).data["order"]["order_id"]
    c1.complete_checkout(oid)
    c1.events.simulate_paid(s1.get_order(oid))
    s2 = Store(db, cfg.merchant_id)   # new process / cold start
    assert s2.get_order(oid)["status"] == "completed"
    assert s2.get_mandate(m["id"]) and len(s2.ledger(order_id=oid)) == 2 and s2.verify_audit()


def test_webhook_is_reverified_through_mcp(env):
    oid = issued(env)
    pay = env.mcp.pay_invoice(env.store.get_order(oid)["invoice_id"])
    # forged body claims another status/amount: ignored, the re-GET decides
    r = env.com.events.handle_webhook({"event": "payment.succeeded",
                                       "object": {"id": pay["id"], "amount": {"value": "1.00"}}})
    assert r["accepted"] and r["order_id"] == oid
    assert env.store.get_order(oid)["status"] == "completed"
    assert env.com.events.handle_webhook({"event": "payment.succeeded", "object": {"id": pay["id"]}})["new"] is False
    assert env.com.events.ip_allowed("185.71.76.5") and not env.com.events.ip_allowed("8.8.8.8")
