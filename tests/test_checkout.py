from decimal import Decimal

import pytest

from safepay.commerce import CheckoutError


def creates(env):
    return [c for c in env.mcp.calls if c[0] == "create_invoice"]


def test_happy_path_issues_one_invoice_with_catalog_prices(env):
    r = env.com.create_checkout("anna", [{"sku": "pass8", "qty": 1}], mandate_id=env.mandate["id"])
    oid = r.data["order"]["order_id"]
    done = env.com.complete_checkout(oid)
    assert done.ok and done.status == "awaiting_payment" and done.data["url"].startswith("https://")
    args = creates(env)[0][1]
    assert args["amount"] == {"value": "5600.00", "currency": "RUB"}
    assert args["cart"][0]["price"]["value"] == "5600.00"
    assert oid in args["description"]


def test_repeat_complete_does_not_duplicate(env):
    oid = env.com.create_checkout("anna", [{"sku": "single"}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    env.com.complete_checkout(oid)
    again = env.com.complete_checkout(oid)
    assert again.data["replayed"] and len(creates(env)) == 1


def test_same_idempotency_key_returns_same_checkout(env):
    a = env.com.create_checkout("anna", [{"sku": "single"}], idempotency_key="msg-42")
    b = env.com.create_checkout("anna", [{"sku": "single"}], idempotency_key="msg-42")
    assert a.data["order"]["order_id"] == b.data["order"]["order_id"] and b.data["replayed"]


def test_timeout_after_create_blocks_blind_retry(env):
    env.mcp.fail_next = ["timeout_after_create"]
    oid = env.com.create_checkout("anna", [{"sku": "single"}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    r = env.com.complete_checkout(oid)
    assert r.status == "unknown"
    r2 = env.com.complete_checkout(oid)
    assert not r2.ok and len(creates(env)) == 1


def test_unknown_sku_and_qty_limits_rejected(env):
    with pytest.raises(CheckoutError):
        env.com.create_checkout("anna", [{"sku": "free-money"}])
    with pytest.raises(CheckoutError):
        env.com.create_checkout("anna", [{"sku": "trial", "qty": 3}])


def test_outside_mandate_goes_to_owner_without_mcp_call(env):
    oid = env.com.create_checkout("anna", [{"sku": "private", "qty": 3}],
                                  mandate_id=env.mandate["id"]).data["order"]["order_id"]  # 7500 > 6000
    r = env.com.complete_checkout(oid)
    assert r.status == "pending_approval" and r.data["approval_id"]
    assert creates(env) == []
    ok = env.com.complete_checkout(oid, owner_approved=True)
    assert ok.status == "awaiting_payment"


def test_budget_reserve_and_release(env):
    mid = env.mandate["id"]
    o1 = env.com.create_checkout("a", [{"sku": "pass8"}], mandate_id=mid).data["order"]["order_id"]
    env.com.complete_checkout(o1)
    assert env.com.budget(mid)["reserved"] == "5600.00"
    o2 = env.com.create_checkout("b", [{"sku": "pass8"}], mandate_id=mid).data["order"]["order_id"]
    assert env.com.complete_checkout(o2).status == "pending_approval"  # 5600 + 5600 > 10000
    env.store.update_order(o1, status="expired")  # expiry releases the reserve
    assert env.com.complete_checkout(o2).status == "awaiting_payment"


def test_tampered_mandate_rejected(env):
    m = dict(env.mandate)
    m["budget"] = "9999999.00"
    env.store.save_mandate(m)
    oid = env.com.create_checkout("anna", [{"sku": "single"}], mandate_id=m["id"]).data["order"]["order_id"]
    r = env.com.complete_checkout(oid)
    assert r.status == "pending_approval" and "подпись" in r.data["reasons"][0]


def test_status_refresh_marks_paid(env):
    oid = env.com.create_checkout("anna", [{"sku": "single"}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    env.com.complete_checkout(oid)
    inv = env.store.get_order(oid)["invoice_id"]
    env.mcp.pay_invoice(inv)
    assert env.com.refresh_status(oid).status == "completed"
    assert env.com.budget(env.mandate["id"])["captured"] == "900.00"


def test_audit_chain_valid_and_no_secrets(env):
    oid = env.com.create_checkout("anna", [{"sku": "single"}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    env.com.complete_checkout(oid)
    assert env.store.verify_audit()
    assert "test-key" not in str(env.store.audit_log())
