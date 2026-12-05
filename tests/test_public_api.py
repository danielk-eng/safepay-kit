"""Review finding 3: public checkout API must be signed (or explicitly public-demo), rate limited,
and an agent may only complete its own orders."""
import hashlib
import json
import os
import tempfile
import uuid

os.environ.pop("YOOKASSA_MCP_TOKEN", None)
os.environ.pop("LLM_API_KEY", None)
os.environ.setdefault("SAFEPAY_DB_DIR", tempfile.mkdtemp(prefix="safepay-test-"))

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from safepay.acp import body_digest  # noqa: E402
from safepay.web import app  # noqa: E402
from safepay.x402 import sign_request  # noqa: E402

client = TestClient(app)
AGENT = Ed25519PrivateKey.from_private_bytes(hashlib.sha256(b"safepay-demo-agent").digest())


def signed(path, body):
    raw = json.dumps(body).encode()
    d = body_digest(raw) if raw else ""
    h = sign_request(AGENT, "demo-agent", "POST", path, payment=d)
    h.pop("X-PAYMENT", None)
    h.update({"Content-Digest": d, "content-type": "application/json", "x-forwarded-for": "10.9.9.9"})
    return client.post(path, content=raw, headers=h)


def test_unsigned_rejected_outside_public_demo(monkeypatch):
    monkeypatch.setenv("SAFEPAY_PUBLIC_DEMO", "0")
    r = client.post("/api/online_school/checkout", json={"customer": "x", "items": [{"sku": "sql-mini"}]},
                    headers={"x-forwarded-for": "10.0.0.1"})
    assert r.status_code == 401
    assert client.post("/acp/v1/online_school/checkout_sessions", json={"items": [{"id": "sql-mini"}]},
                       headers={"Idempotency-Key": "z", "x-forwarded-for": "10.0.0.1"}).status_code == 401


def test_signed_agent_creates_and_completes_own_order_only(monkeypatch):
    monkeypatch.setenv("SAFEPAY_PUBLIC_DEMO", "1")
    r = signed("/api/online_school/checkout", {"customer": "bob", "items": [{"sku": "sql-mini"}],
                                               "idempotency_key": uuid.uuid4().hex})
    assert r.status_code == 200 and r.json()["mode"] == "agent"
    oid = r.json()["order"]["order_id"]
    assert r.json()["order"]["customer"].startswith("sig.demo-agent:")
    # an unsigned demo caller cannot complete the signed agent's order
    assert client.post(f"/api/online_school/checkout/{oid}/complete",
                       headers={"x-forwarded-for": "10.0.0.2"}).status_code == 404
    done = signed(f"/api/online_school/checkout/{oid}/complete", {})
    assert done.status_code == 200 and done.json()["status"] == "awaiting_payment"


def test_public_demo_is_labelled_and_rate_limited(monkeypatch):
    monkeypatch.setenv("SAFEPAY_PUBLIC_DEMO", "1")
    monkeypatch.setenv("SAFEPAY_API_RATE_PER_MIN", "3")
    ip = {"x-forwarded-for": "10.7.7." + uuid.uuid4().hex[:2]}
    codes = []
    for _ in range(5):
        r = client.post("/api/online_school/checkout", json={"customer": "d", "items": [{"sku": "sql-mini"}]},
                        headers=ip)
        codes.append(r.status_code)
        if r.status_code == 200:
            assert r.json()["mode"] == "public_demo" and r.json()["order"]["customer"].startswith("demo:")
    assert codes[:3] == [200, 200, 200] and 429 in codes[3:]
