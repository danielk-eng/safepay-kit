import datetime as dt

from safepay.proactive import Proactive

UTC = dt.UTC


def _pro(env, minutes, quiet=False, **kw):
    p = Proactive(env.com, now=lambda: dt.datetime.now(UTC) + dt.timedelta(minutes=minutes), mandate_id=env.mandate["id"], **kw)
    p._quiet = lambda now: quiet
    return p


def creates(env):
    return [c for c in env.mcp.calls if c[0] == "create_invoice"]


def test_cart_recovery_nudges_once_and_never_issues_invoice(env):
    oid = env.com.create_checkout("anna", [{"sku": "single"}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    assert _pro(env, 5).run()["actions"] == []                       # too early
    r = _pro(env, 40).run()
    a = r["actions"][0]
    assert a["what"] == "cart_recovery" and a["order_id"] == oid and "не выставляю" in " ".join(a["why"])
    assert "900.00" in env.store.outbox("anna")[-1]["text"]
    assert creates(env) == [] and env.store.get_order(oid)["status"] == "ready_for_payment"
    assert _pro(env, 80).run()["actions"] == []                      # same cart is not nudged twice
    assert any(x["action"] == "proactive.action" for x in env.store.audit_log(20))


def test_archived_orders_are_not_worked(env):
    """Demo archive hides test traffic in the console; archived carts must not be nudged either."""
    oid = env.com.create_checkout("maria999999", [{"sku": "single"}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    assert _pro(env, 40).run()["actions"]                            # control: would be nudged
    o2 = env.com.create_checkout("cart999999", [{"sku": "single"}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    ex = env.store.get_order(o2).get("extra") or {}
    env.store.update_order(o2, extra={**ex, "archived": True})
    r = _pro(env, 80).run()
    assert all(a["order_id"] != o2 for a in r["actions"])
    assert env.store.outbox("cart999999") == []


def test_per_customer_cap_quiet_hours_and_dry_run(env):
    for sku in ("single", "trial"):
        env.com.create_checkout("boris", [{"sku": sku}], mandate_id=env.mandate["id"])
    r = _pro(env, 40).run()
    assert len(r["actions"]) == 1 and "не чаще" in r["skipped"][0]["why"]
    env.com.create_checkout("vera", [{"sku": "single"}], mandate_id=env.mandate["id"])
    q = _pro(env, 40, quiet=True).run()
    assert q["actions"] == [] and any(s["why"] == "тихие часы магазина" for s in q["skipped"])
    n = len(env.store.outbox("vera"))
    d = _pro(env, 40).run(dry=True)
    assert d["actions"] and len(env.store.outbox("vera")) == n         # dry run sends nothing


def test_win_back_only_without_later_purchase(env):
    oid = env.com.create_checkout("gleb", [{"sku": "single"}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    env.com.complete_checkout(oid)
    past = (dt.datetime.now(UTC) - dt.timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    env.store.update_order(oid, status="expired", expires_at=past)
    acts = [a for a in _pro(env, 0).run()["actions"] if a["what"] == "win_back"]
    assert acts and acts[0]["order_id"] == oid and "без скидки" in " ".join(acts[0]["why"])


def test_mandate_health_proposes_to_owner_once(env):
    for items in ([{"sku": "pass8"}], [{"sku": "single", "qty": 4}]):   # 5600 + 3600 = 92% of the 10000 budget
        o = env.com.create_checkout("dina", items, mandate_id=env.mandate["id"]).data["order"]["order_id"]
        assert env.com.complete_checkout(o).status == "awaiting_payment"
    r = _pro(env, 0).run()
    mh = [a for a in r["actions"] if a["what"] == "mandate_health"]
    assert mh, r
    assert "владелец" in mh[0]["note"] and int(mh[0]["suggest_budget"].split(".")[0]) >= 10000
    assert not [a for a in _pro(env, 0).run()["actions"] if a["what"] == "mandate_health"]
