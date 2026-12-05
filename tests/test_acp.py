import hashlib
import json
import os
import tempfile
import uuid

os.environ.pop("YOOKASSA_MCP_TOKEN", None)
os.environ.pop("LLM_API_KEY", None)
os.environ["SAFEPAY_PUBLIC_DEMO"] = "1"
os.environ.setdefault("SAFEPAY_DB_DIR", tempfile.mkdtemp(prefix="safepay-test-"))

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from safepay.acp import body_digest, minor  # noqa: E402
from safepay.web import app  # noqa: E402
from safepay.x402 import sign_request  # noqa: E402

client = TestClient(app)
BASE = "/acp/v1/online_school/checkout_sessions"
AGENT = Ed25519PrivateKey.from_private_bytes(hashlib.sha256(b"safepay-demo-agent").digest())


def post(path, body, key=None, signed=False, **hdr):
    raw = json.dumps(body).encode()
    h = {"content-type": "application/json", "Idempotency-Key": key or uuid.uuid4().hex, **hdr}
    if signed:
        d = body_digest(raw)
        h.update(sign_request(AGENT, "demo-agent", "POST", path, payment=d))
        h.pop("X-PAYMENT", None)
        h["Content-Digest"] = d
    return client.post(path, content=raw, headers=h)


def test_full_lifecycle_create_update_complete_and_poll():
    r = post(BASE, {"items": [{"id": "sql-mini", "quantity": 1}], "buyer": {"email": "a@example.com"}},
             **{"Request-Id": "req-1"})
    assert r.status_code == 200 and r.headers["Request-Id"] == "req-1" and r.headers["API-Version"]
    s = r.json()
    assert s["status"] == "ready_for_payment" and s["id"].startswith("cs_")
    assert s["totals"][-1]["amount"] == sum(li["total"] for li in s["line_items"])
    u = post(f"{BASE}/{s['id']}", {"items": [{"id": "sql-mini", "quantity": 1}]}).json()
    assert u["id"] == s["id"]
    c = post(f"{BASE}/{s['id']}/complete", {"payment_data": {"method": "invoice"}}).json()
    assert c["status"] == "awaiting_payment" and c["continue_url"]
    g = client.get(f"{BASE}/{s['id']}").json()
    assert g["status"] == "awaiting_payment"


def test_idempotency_replay_and_conflict():
    body = {"items": [{"id": "sql-mini"}]}
    a = post(BASE, body, key="same-key-1").json()
    b = post(BASE, body, key="same-key-1").json()
    assert a["id"] == b["id"] and b["_replayed"]
    c = post(BASE, {"items": [{"id": "sql-mini", "quantity": 2}]}, key="same-key-1")
    assert c.status_code == 409 and c.json()["messages"][0]["code"] == "idempotency_conflict"
    assert client.post(BASE, json=body).status_code == 400          # Idempotency-Key is required


def test_signed_agent_and_isolation_between_agents():
    s = post(BASE, {"items": [{"id": "sql-mini"}]}, signed=True)
    assert s.status_code == 200, s.text
    sid = s.json()["id"]
    assert client.get(f"{BASE}/{sid}").status_code == 404          # anonymous agent cannot read it
    bad = post(BASE, {"items": [{"id": "sql-mini"}]}, signed=True)
    raw = json.dumps({"items": [{"id": "sql-mini", "quantity": 3}]}).encode()
    h = sign_request(AGENT, "demo-agent", "POST", BASE, payment=body_digest(b"{}"))
    h.pop("X-PAYMENT", None)
    tampered = client.post(BASE, content=raw, headers={**h, "Content-Digest": body_digest(b"{}"),
                                                       "Idempotency-Key": "t1", "content-type": "application/json"})
    assert bad.status_code == 200 and tampered.status_code == 400


def test_bad_token_rejected_and_card_needs_email():
    r = client.post(BASE, json={"items": [{"id": "sql-mini"}]},
                    headers={"Authorization": "Bearer nope", "Idempotency-Key": "x1"})
    assert r.status_code == 401
    s = post(BASE, {"items": [{"id": "sql-mini"}]}).json()
    c = post(f"{BASE}/{s['id']}/complete", {"payment_data": {"method": "card"}})
    assert c.status_code == 400 and c.json()["messages"][0]["code"] == "buyer_email_required"


def test_card_payment_with_receipt_and_cancel_rules():
    s = post(BASE, {"items": [{"id": "sql-mini"}], "buyer": {"email": "b@example.com"}}).json()
    c = post(f"{BASE}/{s['id']}/complete", {"payment_data": {"method": "card"}}).json()
    assert c["status"] == "awaiting_payment", c
    x = post(f"{BASE}/{s['id']}/cancel", {})
    assert x.status_code == 409                                     # issued payments are not canceled by agents
    s2 = post(BASE, {"items": [{"id": "sql-mini"}]}).json()
    assert post(f"{BASE}/{s2['id']}/cancel", {}).json()["status"] == "canceled"


def test_openapi_lists_agentic_checkout():
    paths = client.get("/openapi.json").json()["paths"]
    assert "/acp/v1/{merchant}/checkout_sessions/{session_id}/complete" in paths
    assert minor("1490.00") == 149000
