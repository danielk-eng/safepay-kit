from decimal import Decimal

from safepay.refunds import ManualExecutor, RefundDesk


def _paid(env, sku="pass8"):
    oid = env.com.create_checkout("anna", [{"sku": sku}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    env.com.complete_checkout(oid)
    inv = env.store.get_order(oid)["invoice_id"]
    pay = env.mcp.pay_invoice(inv)
    env.com.refresh_status(oid)
    env.store.update_order(oid, payment_id=pay["id"])
    return oid


def fake_triage(order, reason, requested, rules):
    if "заболела" in reason:
        return {"decision": "partial", "amount": "4900.00", "rationale": "7 из 8 занятий не использованы",
                "reply": "Передала владельцу"}
    return {"decision": "deny", "amount": "0", "rationale": "нет оснований", "reply": "Увы"}


def test_refund_never_executes_without_owner(env):
    desk = RefundDesk(env.com, fake_triage, ManualExecutor())
    oid = _paid(env)
    r = desk.request(oid, "я заболела, была на одном занятии")
    assert r.status == "pending_owner" and r.data["recommendation"] == "partial" and r.data["amount"] == "4900.00"
    assert env.store.get_order(oid)["status"] == "completed"
    d = desk.decide(r.data["approval_id"], True, "owner")
    assert d.status == "waiting_manual_execution" and env.store.get_order(oid)["status"] == "completed"
    # owner refunded in the dashboard; get_refunds sees it -> verified and booked by refund id
    rf = env.mcp.add_refund(env.store.get_order(oid)["payment_id"], "4900.00")
    v = desk.gateway.confirm_manual(r.data["approval_id"], "owner")
    assert v.status == "verified" and v.data == {"refund_id": rf["id"], "verified_by": "get_refunds"}
    assert env.store.get_order(oid)["status"] == "partially_refunded"
    assert desk.gateway.refunded_so_far(env.store.get_order(oid)) == Decimal("4900.00")   # not double-counted


def test_refund_over_remaining_denied_in_code(env):
    desk = RefundDesk(env.com, fake_triage, ManualExecutor())
    oid = _paid(env)
    env.mcp.add_refund(env.store.get_order(oid)["payment_id"], "5000.00")
    r = desk.request(oid, "верните всё", amount="1000.00")
    assert r.status == "denied" and "600" in r.message


def test_unpaid_order_cannot_be_refunded(env):
    desk = RefundDesk(env.com, fake_triage, ManualExecutor())
    oid = env.com.create_checkout("anna", [{"sku": "single"}]).data["order"]["order_id"]
    assert desk.request(oid, "верните").status == "denied"


def test_other_customer_cannot_refund(env):
    desk = RefundDesk(env.com, fake_triage, ManualExecutor())
    oid = _paid(env)
    assert desk.request(oid, "верните", customer="mallory").status == "denied"


def test_owner_approval_for_out_of_mandate_checkout(env):
    desk = RefundDesk(env.com, None, ManualExecutor())
    oid = env.com.create_checkout("anna", [{"sku": "private", "qty": 4}],
                                  mandate_id=env.mandate["id"]).data["order"]["order_id"]
    ap = env.com.complete_checkout(oid).data["approval_id"]
    r = desk.decide(ap, True, "owner")
    assert r.status == "awaiting_payment" and env.store.get_order(oid)["invoice_id"]


def test_llm_failure_falls_back_to_owner(env):
    def boom(*a):
        raise TimeoutError
    desk = RefundDesk(env.com, boom, ManualExecutor())
    oid = _paid(env)
    r = desk.request(oid, "верните")
    assert r.status == "pending_owner" and "LLM" in r.data["rationale"]


def test_parse_amount_variants():
    from decimal import Decimal
    from safepay.refunds import parse_amount
    assert parse_amount("2 500,00 ₽") == Decimal("2500.00")
    assert parse_amount("2500.00 ₽") == Decimal("2500.00")
    assert parse_amount("1.234,50") == Decimal("1234.50")
    assert parse_amount("нет") is None


def test_rest_executor_uses_idempotence_key(env):
    import httpx
    from safepay.refunds import RestExecutor
    from safepay.rest import YooKassaREST
    keys = []

    def handler(req):
        keys.append(req.headers.get("Idempotence-Key"))
        return httpx.Response(200, json={"id": "r1", "status": "succeeded"})

    desk = RefundDesk(env.com, fake_triage, RestExecutor(YooKassaREST("1", "s", transport=httpx.MockTransport(handler))))
    oid = _paid(env)
    ap = desk.request(oid, "я заболела").data["approval_id"]
    r = desk.decide(ap, True, "owner")
    assert r.status == "executed" and keys[0].startswith("refund-")
    assert desk.decide(ap, True, "owner").status == "invalid"   # no double execution


def test_mixed_local_and_remote_refunds_never_use_max(env):
    gw = RefundDesk(env.com, fake_triage, ManualExecutor()).gateway
    oid = _paid(env)
    pid = env.store.get_order(oid)["payment_id"]
    a = env.mcp.add_refund(pid, "1000.00")
    env.store.post(oid, "refund", "1000.00", env.mandate["id"], ref=a["id"])      # same refund, both sides
    env.mcp.add_refund(pid, "500.00")                                              # dashboard-only refund
    total, ok, _ = gw.refund_position(env.store.get_order(oid))
    assert ok and total == Decimal("1500.00")                                      # deduped, not max()/sum
    env.store.post(oid, "refund", "700.00", env.mandate["id"], ref="AP-LEGACY")    # can't be matched
    total, ok, d = gw.refund_position(env.store.get_order(oid))
    assert not ok and d["unmatched_local"] == ["AP-LEGACY"]
    desk = RefundDesk(env.com, fake_triage, ManualExecutor())
    assert desk.request(oid, "ещё", amount="100.00").status == "manual_review"
