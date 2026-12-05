import datetime as dt
from decimal import Decimal

from safepay.approvals import ApprovalGateway, ManualExecutor
from safepay.risk import RiskEngine

NOON = dt.datetime(2026, 12, 7, 9, 0, tzinfo=dt.timezone.utc)      # 12:00 Moscow, no "night" signal


def _day(env):
    env.com.risk.now = lambda: dt.datetime.now(dt.timezone.utc).replace(hour=9)


def _order(env, customer="anna", sku="single", qty=1):
    return env.com.create_checkout(customer, [{"sku": sku, "qty": qty}],
                                   mandate_id=env.mandate["id"]).data["order"]["order_id"]


def test_normal_order_is_low_risk_and_goes_through(env):
    _day(env)
    r = env.com.complete_checkout(_order(env))
    assert r.ok and r.status == "awaiting_payment"
    risk = env.store.get_order(r.data["order"]["order_id"])["extra"]["risk"]
    assert risk["level"] == "low" and risk["score"] < 30


def test_bot_like_burst_is_parked_for_owner_and_no_invoice_created(env):
    _day(env)
    for _ in range(6):
        _order(env, "bot-7")
    oid = _order(env, "bot-7", sku="pass8")
    calls_before = len(env.mcp.calls) if hasattr(env.mcp, "calls") else 0
    r = env.com.complete_checkout(oid)
    assert not r.ok and r.status == "pending_approval"
    codes = {s["code"] for s in r.data["risk"]["signals"]}
    assert {"velocity", "new_customer_big"} <= codes and r.data["risk"]["level"] == "high"
    assert env.store.get_order(oid)["invoice_id"] is None
    assert (len(env.mcp.calls) if hasattr(env.mcp, "calls") else 0) == calls_before
    ap = env.store.get_approval(r.data["approval_id"])
    assert ap["kind"] == "checkout" and "риск" in ap["reason"]
    # owner looks and approves -> invoice issued exactly once
    out = ApprovalGateway(env.com, ManualExecutor()).decide(ap["approval_id"], True, "owner")
    assert out.ok and out.status == "awaiting_payment"


def test_owner_reject_cancels_risky_order(env):
    _day(env)
    for _ in range(6):
        _order(env, "bot-8")
    oid = _order(env, "bot-8", sku="pass8")
    r = env.com.complete_checkout(oid)
    ApprovalGateway(env.com, ManualExecutor()).decide(r.data["approval_id"], False, "owner")
    assert env.store.get_order(oid)["status"] == "canceled"


def test_amount_spike_and_refund_abuse_flagged(env):
    _day(env)
    for _ in range(2):
        o = env.com.complete_checkout(_order(env, "olga")).data["order"]["order_id"]
        env.com.events.simulate_paid(env.store.get_order(o))
        env.store.post(o, "refund", "900.00", env.mandate["id"], ref="r")
    v = RiskEngine(env.com, now=lambda: NOON).score(env.store.get_order(_order(env, "olga", sku="pass8")))
    codes = {s.code for s in v.signals}
    assert {"amount_spike", "refund_ratio"} <= codes and v.level in ("medium", "high")


def test_disposable_email_and_bulk_quantity(env):
    oid = _order(env, "kate", sku="single", qty=6)
    env.store.update_order(oid, extra={"email": "x@mailinator.com"})
    v = RiskEngine(env.com, now=lambda: NOON).score(env.store.get_order(oid))
    assert {"disposable_email", "bulk_qty"} <= {s.code for s in v.signals}


def test_x402_channel_burst_counts_across_agent_identities(env):
    eng = RiskEngine(env.com, now=lambda: dt.datetime.now(dt.timezone.utc))
    for i in range(10):
        env.com.create_checkout("x402:agent-a", [{"sku": "trial"}], idempotency_key=f"k{i}")
    v = eng.score(env.store.get_order(_order(env, "x402:agent-a", sku="trial")))
    assert "channel_burst" in {s.code for s in v.signals}
    ch = {c["channel"]: c for c in eng.channels()}
    assert ch["x402:agent-a"]["orders"] == 11


def test_llm_explains_but_never_changes_score(env):
    class FakeLLM:
        def json(self, system, user):
            return {"explanation": "Похоже на бота: много заказов подряд.", "check": "позвонить", "score": 0}
    _day(env)
    for _ in range(6):
        _order(env, "bot-9")
    oid = _order(env, "bot-9", sku="pass8")
    env.com.complete_checkout(oid)
    env.com.risk.llm = FakeLLM()
    e = env.com.risk.explain(oid)
    assert e["by"] == "llm" and e["score"] >= 60 and "бота" in e["explanation"]
    env.com.risk.llm = None
    assert env.com.risk.explain(oid)["by"] == "rules"


def test_risk_can_be_disabled_per_merchant(env):
    env.com.risk.enabled = False
    for _ in range(6):
        _order(env, "bot-10")
    assert env.com.complete_checkout(_order(env, "bot-10", sku="pass8")).ok
