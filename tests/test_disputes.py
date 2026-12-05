from safepay.subscriptions import subscribe_consented
import datetime as dt
import hashlib

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from safepay.disputes import DisputeDesk
from safepay.subscriptions import Billing
from safepay.x402 import requirements, sign_request, verify_agent
from tests.test_agent import make_kit


def _paid(env, customer="anna"):
    env.com.risk.now = lambda: dt.datetime.now(dt.timezone.utc).replace(hour=9)
    oid = env.com.create_checkout(customer, [{"sku": "single"}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    env.com.complete_checkout(oid)
    env.com.events.simulate_paid(env.store.get_order(oid))
    return oid


def test_fraud_claim_answered_with_signed_mandates_and_audit_chain(env):
    d = DisputeDesk(env.com)
    oid = _paid(env)
    case = d.open(oid, "fraud", source="bank")
    assert d.open(oid, "fraud")["id"] == case["id"]                   # one open case per order
    pack = d.evidence(case["id"])
    ev = pack["evidence"]
    assert ev["intent_mandate"]["signature_valid"] and ev["cart_mandate"]["signature_valid"]
    assert ev["cart_mandate"]["matches_order"] and ev["audit_chain"]["verified"]
    assert ev["payment_event"] and ev["ledger"]
    assert "переписка с клиентом" in pack["missing"]                    # honest: no chat for a direct API order
    r = d.respond(case["id"])
    assert r["position"] == "contest" and r["completeness"] >= 0.6 and oid in r["header"]
    md = d.export_markdown(case["id"])
    assert "Чек-лист" in md and "[x]" in md and case["id"] in md


def test_transcript_from_chat_becomes_evidence(env):
    kit = make_kit(env, [[("search_catalog", {"query": "разовое"})], "Есть разовое занятие за 900 ₽"])
    kit.chat("customer", "anna", "хочу разовое занятие")
    oid = _paid(env, "anna")
    case = kit.disputes.open(oid, "not_received")
    ev = kit.disputes.evidence(case["id"])["evidence"]
    assert ev["transcript"][0]["user"] == "хочу разовое занятие"
    assert ev["fulfillment"]


def test_x402_agent_identity_is_in_the_pack(env):
    key = Ed25519PrivateKey.from_private_bytes(hashlib.sha256(b"safepay-demo-agent").digest())
    h = {k.lower(): v for k, v in sign_request(key, "demo-agent", "GET", "/x402/yoga_studio/trial").items()}
    agent = verify_agent(env.com, "GET", "/x402/yoga_studio/trial", h).agent
    oid = requirements(env.com, agent, "trial", env.mandate["id"])["accepts"][0]["orderId"]
    env.com.events.simulate_paid(env.store.get_order(oid))
    d = DisputeDesk(env.com)
    ev = d.evidence(d.open(oid, "fraud")["id"])["evidence"]
    assert ev["agent_identity"]["customer"].startswith("x402:")


def test_unpaid_order_has_weak_case_and_accepts(env):
    oid = env.com.create_checkout("ivan", [{"sku": "single"}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    d = DisputeDesk(env.com)
    r = d.respond(d.open(oid, "not_received")["id"])
    assert r["position"] == "accept" and r["completeness"] < 0.6


def test_llm_writes_letter_but_header_facts_come_from_code(env):
    class FakeLLM:
        def json(self, system, user):
            return {"letter": "Уважаемый банк, клиент подтвердил покупку подписанным мандатом.", "position": "contest"}
    oid = _paid(env)
    d = DisputeDesk(env.com, FakeLLM())
    r = d.respond(d.open(oid, "fraud")["id"])
    assert r["by"] == "llm" and "900.00" in r["header"] and d.get(r["case"]["id"])["status"] == "evidence_ready"
    assert d.close(r["case"]["id"], "won")["status"] == "won"


def test_subscription_dispute_uses_recurring_mandate_and_consent(env):
    b = Billing(env.com)
    sub = subscribe_consented(b, "sveta", "monthly", "s@example.com", mandate_id=env.mandate["id"]).data["subscription"]
    env.com.events.simulate_paid(env.store.get_order(sub["first_order"]))
    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=31)
    res = Billing(env.com, now=lambda: later).tick()
    oid = env.store.get_order(next(o["order_id"] for o in env.store.orders(customer="sveta")
                                   if o["flow"] == "recurring"))["order_id"]
    assert res["charged"]
    d = DisputeDesk(env.com, billing=b)
    pack = d.evidence(d.open(oid, "subscription_canceled")["id"])
    assert pack["evidence"]["recurring_mandate"]["signature_valid"] and pack["evidence"]["consent"]
