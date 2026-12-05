import base64
import datetime as dt
import json

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from safepay.disputes import DisputeDesk
from safepay.wallet import USER_VCT, WalletError, canonical


def b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class Browser:
    """What wallet.html does with WebCrypto, done with the same Ed25519 math."""
    def __init__(self):
        self.k = Ed25519PrivateKey.generate()
        self.pub = b64(self.k.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))

    def sign(self, obj):
        return b64(self.k.sign(canonical(obj)))


def mandate(env, customer, max_amount="2000.00", days=7, **kw):
    now = dt.datetime.now(dt.timezone.utc)
    return {"vct": USER_VCT, "id": "UM-" + kw.pop("suffix", "A1"), "merchant": env.cfg.merchant_id,
            "customer": customer, "max_amount": max_amount, "max_orders": kw.pop("max_orders", 5),
            "allowed_skus": kw.pop("allowed_skus", None), "iat": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "exp": (now + dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ"), **kw}


def order(env, customer, sku="single"):
    env.com.risk.now = lambda: dt.datetime.now(dt.timezone.utc).replace(hour=9)
    return env.com.create_checkout(customer, [{"sku": sku}], mandate_id=env.mandate["id"]).data["order"]["order_id"]


def test_not_enrolled_customer_is_unaffected(env):
    assert env.com.complete_checkout(order(env, "anna")).ok


def test_enrolled_customer_needs_signed_mandate_then_limits_hold(env):
    br, w = Browser(), env.com.wallet
    kid = w.enroll("lena", br.pub, "ноутбук")["kid"]
    r = env.com.complete_checkout(order(env, "lena"))
    assert r.status == "needs_user_confirmation" and not r.ok
    m = mandate(env, "lena", max_amount="1500.00")
    w.submit_mandate("lena", kid, m, br.sign(m))
    a = env.com.complete_checkout(order(env, "lena"))
    assert a.ok, a.message
    assert env.store.get_order(a.data["order"]["order_id"])["extra"]["user_mandate"] == "UM-A1"
    b = env.com.complete_checkout(order(env, "lena"))                 # 900 + 900 > 1500
    assert b.status == "needs_user_confirmation" and "лимит" in b.data["reasons"][0]


def test_step_up_confirmation_for_one_order(env):
    br, w = Browser(), env.com.wallet
    kid = w.enroll("lena", br.pub)["kid"]
    oid = order(env, "lena", "pass8")
    o = env.store.get_order(oid)
    sig = br.sign({"action": "confirm_order", "order_id": oid, "cart_hash": o["cart_hash"], "amount": o["amount"]})
    w.confirm_order("lena", kid, oid, sig)
    assert env.com.complete_checkout(oid).ok


def test_forged_or_tampered_mandates_rejected(env):
    br, evil, w = Browser(), Browser(), env.com.wallet
    kid = w.enroll("lena", br.pub)["kid"]
    m = mandate(env, "lena")
    with pytest.raises(WalletError):
        w.submit_mandate("lena", kid, m, evil.sign(m))                 # signed by someone else
    good = br.sign(m)
    with pytest.raises(WalletError):
        w.submit_mandate("lena", kid, {**m, "max_amount": "999999.00"}, good)   # amount changed after signing
    with pytest.raises(WalletError):
        w.submit_mandate("lena", kid, mandate(env, "lena", days=90), br.sign(mandate(env, "lena", days=90)))
    with pytest.raises(WalletError):                                   # second key without co-signature
        w.enroll("lena", evil.pub)


def test_second_key_with_cosign_and_revocation(env):
    br, phone, w = Browser(), Browser(), env.com.wallet
    kid = w.enroll("lena", br.pub)["kid"]
    k2 = w.enroll("lena", phone.pub, cosign={"kid": kid, "sig": br.sign(
        {"action": "add_key", "customer": "lena", "public_key": phone.pub})})["kid"]
    m = mandate(env, "lena")
    w.submit_mandate("lena", k2, m, phone.sign(m))
    assert env.com.complete_checkout(order(env, "lena")).ok
    w.revoke("lena", kid, k2, br.sign({"action": "revoke", "customer": "lena", "target": k2}))   # phone lost
    r = env.com.complete_checkout(order(env, "lena"))
    assert r.status == "needs_user_confirmation" and "ключ отозван" in r.data["reasons"][0]


def test_user_signature_lands_in_dispute_pack(env):
    br, w = Browser(), env.com.wallet
    kid = w.enroll("lena", br.pub)["kid"]
    m = mandate(env, "lena")
    w.submit_mandate("lena", kid, m, br.sign(m))
    oid = env.com.complete_checkout(order(env, "lena")).data["order"]["order_id"]
    env.com.events.simulate_paid(env.store.get_order(oid))
    d = DisputeDesk(env.com)
    pack = d.evidence(d.open(oid, "fraud")["id"])
    assert pack["evidence"]["user_signature"]["id"] == "UM-A1"
    assert any(c["item"] == "user_signature" and c["present"] for c in pack["checklist"])


def test_canonical_matches_browser_json():
    # wallet.html: stable stringify with sorted keys, no spaces, UTF-8
    assert canonical({"b": "ы", "a": [1, {"d": 1, "c": None}]}) == \
        json.dumps({"a": [1, {"c": None, "d": 1}], "b": "ы"}, ensure_ascii=False, separators=(",", ":")).encode()


def test_webcrypto_signature_verifies():
    import pathlib
    import shutil
    import subprocess
    if not shutil.which("node"):
        pytest.skip("node not installed")
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from safepay.wallet import _b64d
    js = pathlib.Path(__file__).parent / "js" / "webcrypto_wallet_check.mjs"
    out = subprocess.run(["node", str(js)], capture_output=True, text=True, timeout=30)
    if out.returncode:
        pytest.skip("node without WebCrypto Ed25519")
    d = json.loads(out.stdout)
    Ed25519PublicKey.from_public_bytes(_b64d(d["pub"])).verify(_b64d(d["sig"]), canonical(d["m"]))
