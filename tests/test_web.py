import os

os.environ.pop("YOOKASSA_MCP_TOKEN", None)
os.environ.pop("LLM_API_KEY", None)
os.environ["SAFEPAY_DB_DIR"] = "/tmp/safepay-test-web"
os.makedirs("/tmp/safepay-test-web", exist_ok=True)

from fastapi.testclient import TestClient  # noqa: E402

from safepay.web import app  # noqa: E402

client = TestClient(app)


def test_feed_and_checkout_api_idempotent():
    feed = client.get("/api/online_school/feed").json()
    assert feed["items"][0]["price"]["currency"] == "RUB"
    body = {"customer": "agent-x", "items": [{"sku": "sql-mini"}], "idempotency_key": "ext-1"}
    a = client.post("/api/online_school/checkout", json=body).json()
    b = client.post("/api/online_school/checkout", json=body).json()
    assert a["order"]["order_id"] == b["order"]["order_id"]
    oid = a["order"]["order_id"]
    c1 = client.post(f"/api/online_school/checkout/{oid}/complete").json()
    c2 = client.post(f"/api/online_school/checkout/{oid}/complete").json()
    assert c1["status"] == "pending" and c2["replayed"]
    paid = client.post(f"/api/online_school/demo/pay/{oid}").json()
    assert paid["status"] == "paid"


def test_state_and_audit():
    s = client.get("/api/yoga_studio/state").json()
    assert s["audit_ok"] and s["mandates"]


def test_chat_without_llm_is_503():
    r = client.post("/api/yoga_studio/chat", json={"text": "привет"})
    assert r.status_code == 503
