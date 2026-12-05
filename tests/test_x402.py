from safepay.x402 import requirements, settle


def test_402_then_paid_access(env):
    req1 = requirements(env.com, "bot-1", "single", env.mandate["id"])
    req2 = requirements(env.com, "bot-1", "single", env.mandate["id"])
    a1, a2 = req1["accepts"][0], req2["accepts"][0]
    assert a1["orderId"] == a2["orderId"] and a1["maxAmountRequired"] == "900.00"
    assert len([c for c in env.mcp.calls if c[0] == "create_invoice"]) == 1
    ok, body = settle(env.com, "bot-1", "single", a1["orderId"])
    assert not ok and body["status"] == "awaiting_payment"
    env.mcp.pay_invoice(env.store.get_order(a1["orderId"])["invoice_id"])
    ok, body = settle(env.com, "bot-1", "single", a1["orderId"])
    assert ok and body["amount"] == "900.00"


def test_payment_reference_bound_to_client_and_sku(env):
    a = requirements(env.com, "bot-1", "single", env.mandate["id"])["accepts"][0]
    assert not settle(env.com, "bot-2", "single", a["orderId"])[0]
    assert not settle(env.com, "bot-1", "pass8", a["orderId"])[0]
