import datetime as dt
from urllib.parse import parse_qs, urlparse

from safepay.approvals import ApprovalGateway
from safepay.notify import Notifier


def _pending(env):
    oid = env.com.create_checkout("anna", [{"sku": "private", "qty": 3}],
                                  mandate_id=env.mandate["id"]).data["order"]["order_id"]
    r = env.com.complete_checkout(oid)
    assert r.status == "pending_approval"
    return oid, r.data["approval_id"]


def _q(url):
    q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    return q["d"], q["exp"], q["sig"]


def test_feed_has_decision_with_links_and_events(env):
    oid, aid = _pending(env)
    feed = Notifier(env.com).feed()
    card = next(x for x in feed if x.get("approval_id") == aid)
    assert "7500" in card["title"] and card["links"]["approve"].startswith(f"/n/{env.cfg.merchant_id}/{aid}?")
    assert any(x.get("action") == "checkout.created" or x["kind"] == "event" for x in feed)


def test_one_tap_link_is_exact_one_time_and_expiring(env):
    oid, aid = _pending(env)
    n, gw = Notifier(env.com), ApprovalGateway(env.com)
    ap = env.store.get_approval(aid)
    d, exp, sig = _q(n.links(ap)["approve"])
    # tampered: approve-signature reused for reject, or a forged signature
    assert not n.check(aid, "reject", exp, sig)[0]
    assert not n.check(aid, "approve", exp, "0" * 64)[0]
    # expired
    late = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)
    assert "истекла" in n.check(aid, d, exp, sig, now=late)[1]
    out = n.decide(gw, aid, d, exp, sig)
    assert out["ok"] and out["status"] == "awaiting_payment"
    again = n.decide(gw, aid, d, exp, sig)
    assert not again["ok"] and "использована" in again["message"]
    acts = [r["action"] for r in env.store.audit_log(50)]
    assert "approval.via_link" in acts and "approval.link_rejected" in acts


def test_link_dies_if_effect_changes(env):
    oid, aid = _pending(env)
    n = Notifier(env.com)
    d, exp, sig = _q(n.links(env.store.get_approval(aid))["approve"])
    env.store.db.execute("UPDATE approvals SET amount=? WHERE approval_id=?", ("9999.00", aid))
    ok, why, _ = n.check(aid, d, exp, sig)
    assert not ok and "подпись" in why
