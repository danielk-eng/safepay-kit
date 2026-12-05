import os
import tempfile

os.environ.pop("YOOKASSA_MCP_TOKEN", None)
os.environ.pop("LLM_API_KEY", None)
os.environ["SAFEPAY_PUBLIC_DEMO"] = "1"
os.environ["SAFEPAY_DB_DIR"] = tempfile.mkdtemp(prefix="safepay-test-")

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
    assert c1["status"] == "awaiting_payment" and c2["replayed"]
    paid = client.post(f"/api/online_school/demo/pay/{oid}").json()
    assert paid["status"] == "completed"


def test_state_and_audit():
    s = client.get("/api/yoga_studio/state").json()
    assert s["audit_ok"] and s["mandates"]


def test_chat_without_llm_is_503():
    r = client.post("/api/yoga_studio/chat", json={"text": "привет"})
    assert r.status_code == 503


def test_sandbox_payment_and_state_survive_runtime_rebuild():
    import safepay.web as web
    body = {"customer": "agent-y", "items": [{"sku": "trial"}], "idempotency_key": "ext-2"}
    oid = client.post("/api/yoga_studio/checkout", json=body).json()["order"]["order_id"]
    assert client.post(f"/api/yoga_studio/checkout/{oid}/complete").json()["status"] == "awaiting_payment"
    r = client.post(f"/api/yoga_studio/sandbox/simulate-paid/{oid}", json={}).json()
    assert r["sandbox"] and r["order"]["status"] == "completed"
    assert client.post(f"/api/yoga_studio/sandbox/simulate-paid/{oid}", json={}).status_code == 409
    web._kits.clear()   # cold start: new runtime, same durable store
    s = client.get("/api/yoga_studio/state").json()
    o = next(o for o in s["orders"] if o["order_id"] == oid)
    assert o["status"] == "completed" and any(e["source"] == "sandbox" for e in s["events"])
    assert {"reserve", "capture"} <= {e["type"] for e in s["ledger"] if e["order_id"] == oid}
    assert s["cart_mandates"] and s["intents"] and s["storage"] == "sqlite"


def test_favicon_and_tools_manifest():
    assert client.get("/favicon.ico").status_code == 200
    m = client.get("/api/tools").json()
    assert m["human_only"] and all(not t.get("destructiveHint") for t in m["owner"])


def test_x402_endpoint_requires_signed_agent():
    import hashlib
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from safepay.x402 import sign_request
    assert client.get("/x402/yoga_studio/trial").status_code == 401
    key = Ed25519PrivateKey.from_private_bytes(hashlib.sha256(b"safepay-demo-agent").digest())
    r = client.get("/x402/yoga_studio/trial", headers=sign_request(key, "demo-agent", "GET", "/x402/yoga_studio/trial"))
    assert r.status_code == 402 and r.json()["accepts"][0]["payer"] == "demo-agent"


def test_webhook_rejects_unknown_source_ip():
    r = client.post("/api/yoga_studio/webhooks/yookassa", json={"event": "payment.succeeded", "object": {"id": "x"}})
    assert r.status_code == 403


def test_subscription_endpoints_sandbox_billing(monkeypatch):
    monkeypatch.setenv("SAFEPAY_REST_MODE", "mock")
    r = _consented_sub("sub-u", "u@example.com")
    oid = r["subscription"]["first_order"]
    client.post(f"/api/yoga_studio/sandbox/simulate-paid/{oid}", json={})
    b = client.post("/api/yoga_studio/sandbox/billing", json={"days": 31}).json()
    assert r["subscription"]["id"] in b["charged"]
    s = client.get("/api/yoga_studio/state").json()
    assert s["billing"]["by_status"]["active"] >= 1 and s["rest_mode"] == "mock"


def test_sandbox_billing_next_is_repeatable(monkeypatch):
    monkeypatch.setenv("SAFEPAY_REST_MODE", "mock")
    r = _consented_sub("sub-n", "n@example.com")
    client.post(f"/api/yoga_studio/sandbox/simulate-paid/{r['subscription']['first_order']}", json={})
    sid = r["subscription"]["id"]
    for _ in range(2):
        b = client.post("/api/yoga_studio/sandbox/billing", json={"days": "next"}).json()
        assert sid in b["charged"] or b["charged"], b


def _consented_sub(customer, email):
    o = client.post("/api/yoga_studio/subscriptions", json={"customer": customer, "plan_id": "monthly",
                                                            "email": email}).json()
    assert o["status"] == "needs_consent" and "subscription" not in o      # nothing charged before consent
    off = client.get(f"/api/yoga_studio/consent/{o['offer']['id']}").json()
    assert off["text"] == o["offer"]["text"] and off["hash"] == o["offer"]["hash"]
    return client.post(f"/api/yoga_studio/consent/{off['id']}", json={"hash": off["hash"], "accepted": True}).json()


def test_consent_page_and_cancel_endpoint(monkeypatch):
    monkeypatch.setenv("SAFEPAY_REST_MODE", "mock")
    assert client.get("/consent").status_code == 200
    r = _consented_sub("sub-c", "c@example.com")
    sid = r["subscription"]["id"]
    assert client.post(f"/api/yoga_studio/subscriptions/{sid}/cancel", json={"customer": "intruder"}).status_code == 403
    c = client.post(f"/api/yoga_studio/subscriptions/{sid}/cancel", json={"customer": "sub-c"}).json()
    assert c["status"] == "canceled"


def test_dunning_explain_and_mcp_server_card():
    client.post("/api/yoga_studio/checkout", json={"customer": "dx", "items": [{"sku": "single", "qty": 1}]})
    d = client.get("/api/yoga_studio/dunning").json()
    assert "items" in d and d["channels"]
    for it in d["items"]:
        assert it["now"]["action"] in ("send", "wait", "stop") and it["now"]["rules"][0]["rule"] == "статус заказа"
    c = client.get("/api/yoga_studio/mcp-server").json()
    names = {t["name"] for t in c["roles"]["owner"]}
    assert c["endpoint"] == "/mcp/yoga_studio" and "propose_refund" in names
    assert all(not t["annotations"].get("destructiveHint") for r in c["roles"].values() for t in r)
    assert {"approve_refund", "approve_payout"} <= set(c["human_only"])


def test_notification_link_get_never_decides_post_does():
    from urllib.parse import urlparse
    k = client.post("/api/yoga_studio/mandates", json={"budget": "6000", "max_per_order": "3000"})
    assert k.status_code == 200
    body = {"customer": "notif-x", "items": [{"sku": "private", "qty": 2}], "idempotency_key": "notif-1"}
    oid = client.post("/api/yoga_studio/checkout", json=body).json()["order"]["order_id"]
    r = client.post(f"/api/yoga_studio/checkout/{oid}/complete").json()
    assert r["status"] == "pending_approval"
    items = client.get("/api/yoga_studio/notifications").json()["items"]
    card = next(x for x in items if x.get("approval_id") == r["approval_id"])
    u = urlparse(card["links"]["approve"])
    page = client.get(u.path + "?" + u.query)
    assert page.status_code == 200 and "<form" in page.text
    assert client.get(f"/api/yoga_studio/state").json()["approvals"][-1]["status"] == "pending"
    q = dict(x.split("=") for x in u.query.split("&"))
    ok = client.post(u.path, data=q, headers={"accept": "application/json"})
    assert ok.status_code == 200 and ok.json()["status"] == "awaiting_payment"
    assert client.post(u.path, data=q, headers={"accept": "application/json"}).status_code == 403


def test_proactive_endpoint_dry_run_and_bounds():
    r = client.get("/api/yoga_studio/proactive").json()
    assert r["next_pass"]["dry"] is True and "не двигает деньги" in r["never"]
    assert {"cart_after_min", "per_customer_window_min"} <= set(r["bounds"])


def test_dunning_ab_card_on_online_school():
    r = client.get("/api/online_school/dunning").json()
    assert r["ab"]["experiment"] == "smart-vs-fixed-1" and "verdict" in r["ab"]
    assert client.get("/api/yoga_studio/dunning").json()["ab"] is None


def test_acp_negotiation_to_discounted_checkout():
    U = "/acp/v1/yoga_studio"
    items = [{"id": "pass8", "quantity": 2}]
    r1 = client.post(f"{U}/negotiations", json={"items": items, "offer": {"amount": "9000"}},
                     headers={"Idempotency-Key": "ng-1"}).json()
    assert r1["rounds"][-1]["status"] == "counter"
    r2 = client.post(f"{U}/negotiations", json={"items": items, "offer": {"amount": "10700"},
                                                "negotiation_id": r1["negotiation_id"]},
                     headers={"Idempotency-Key": "ng-2"}).json()
    q = r2["quote"]
    assert r2["status"] == "accepted" and q["sig"]
    s = client.post(f"{U}/checkout_sessions", json={"items": items, "quote": q},
                    headers={"Idempotency-Key": "neg-1"}).json()
    assert s["totals"][-1]["amount"] == int(round(float(q["total"]) * 100)) or q["total"] in str(s)
    bad = client.post(f"{U}/checkout_sessions", json={"items": items, "quote": dict(q, total="1.00")},
                      headers={"Idempotency-Key": "neg-2"})
    assert bad.status_code == 400
    assert client.get("/api/yoga_studio/negotiations").json()["sessions"][0]["status"] == "accepted"


def test_refund_request_api_requires_owner_of_order():
    o = client.post("/api/yoga_studio/checkout", json={"customer": "rf-web", "items": [{"sku": "single", "qty": 1}]}).json()
    oid = o["order"]["order_id"]
    client.post(f"/api/yoga_studio/checkout/{oid}/complete")
    client.post(f"/api/yoga_studio/sandbox/simulate-paid/{oid}", json={})
    assert client.post("/api/yoga_studio/refunds", json={"order_id": oid, "reason": "x"}).status_code == 400
    assert client.post("/api/yoga_studio/refunds", json={"order_id": oid, "reason": "x", "customer": "mallory"}).json()["status"] == "denied"
    r = client.post("/api/yoga_studio/refunds", json={"order_id": oid, "reason": "болела", "customer": "rf-web"}).json()
    assert r["status"] == "pending_owner"


def test_profile_and_lms_endpoints_validate():
    assert client.post("/api/yoga_studio/profiles/p1", json={"birthday": "13-40"}).status_code == 400
    assert client.post("/api/yoga_studio/profiles/p1", json={"birthday": "12-05", "visited": True}).json() == {"birthday": "12-05", "visited": True}
    assert client.post("/api/yoga_studio/lms/SP-NOPE", json={"progress_pct": 10}).status_code == 404
    assert client.post("/api/yoga_studio/price", json={"items": [{"sku": "nope"}]}).status_code == 400
