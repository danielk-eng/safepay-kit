import os
import tempfile

os.environ.pop("YOOKASSA_MCP_TOKEN", None)
os.environ.pop("LLM_API_KEY", None)
os.environ.setdefault("SAFEPAY_DB_DIR", tempfile.mkdtemp(prefix="safepay-mcp-"))
os.environ["SAFEPAY_MCP_TOKENS"] = "owner-tok:owner:olga,bot-tok:customer:shop-bot"

from fastapi.testclient import TestClient  # noqa: E402

from safepay.web import app  # noqa: E402

c = TestClient(app)


def rpc(method, params=None, tok=None, mid=1):
    h = {"authorization": f"Bearer {tok}"} if tok else {}
    return c.post("/mcp/yoga_studio", json={"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}},
                  headers=h)


def test_initialize_and_annotated_tools():
    r = rpc("initialize", {"protocolVersion": "2025-03-26"}).json()["result"]
    assert r["protocolVersion"] == "2025-03-26" and r["capabilities"]["tools"] is not None
    tools = rpc("tools/list").json()["result"]["tools"]
    names = {t["name"] for t in tools}
    assert "create_checkout" in names and "propose_refund" not in names       # customer role
    assert all(not t["annotations"].get("destructiveHint") for t in tools)
    assert next(t for t in tools if t["name"] == "search_catalog")["annotations"]["readOnlyHint"] is True


def test_owner_token_gets_owner_tools_and_bad_token_rejected():
    names = {t["name"] for t in rpc("tools/list", tok="owner-tok").json()["result"]["tools"]}
    assert {"propose_refund", "daily_report"} <= names and "approve_refund" not in names
    assert rpc("tools/list", tok="nope").status_code == 401


def test_customer_checkout_over_mcp_is_guarded():
    r = rpc("tools/call", {"name": "create_checkout", "arguments": {"items": [{"sku": "single"}]}}, tok="bot-tok")
    out = r.json()["result"]["structuredContent"]
    oid = out["order"]["order_id"]
    assert out["order"]["amount"] == "900.00" and out["order"]["customer"] == "shop-bot"
    done = rpc("tools/call", {"name": "complete_checkout", "arguments": {"order_id": oid}}, tok="bot-tok").json()
    assert done["result"]["structuredContent"]["status"] == "awaiting_payment"
    denied = rpc("tools/call", {"name": "propose_refund", "arguments": {}}, tok="bot-tok").json()["result"]
    assert denied["isError"]


def test_resources_and_notifications():
    assert c.post("/mcp/yoga_studio", json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
    res = rpc("resources/read", {"uri": "safepay://lotus-yoga/policy"}).json()["result"]
    assert "Абонемент" in res["contents"][0]["text"]


def test_prompts_and_role_scoped_resources():
    init = rpc("initialize", {}).json()["result"]
    assert "prompts" in init["capabilities"]
    cust = {p["name"] for p in rpc("prompts/list").json()["result"]["prompts"]}
    own = {p["name"] for p in rpc("prompts/list", tok="owner-tok").json()["result"]["prompts"]}
    assert cust == {"buy_assistant"} and {"morning_review", "refund_review", "dispute_prep"} <= own
    assert "error" in rpc("prompts/get", {"name": "morning_review"}).json()              # customer can't
    m = rpc("prompts/get", {"name": "morning_review"}, tok="owner-tok").json()["result"]["messages"]
    assert "За сутки" in m[0]["content"]["text"]
    assert "error" in rpc("prompts/get", {"name": "refund_review"}, tok="owner-tok").json()  # missing order_id
    cu = {r["uri"].split("/")[-1] for r in rpc("resources/list").json()["result"]["resources"]}
    ow = {r["uri"].split("/")[-1] for r in rpc("resources/list", tok="owner-tok").json()["result"]["resources"]}
    assert "unpaid" not in cu and {"mandate", "unpaid", "approvals", "briefing"} <= ow
    base = "safepay://lotus-yoga/"
    assert "error" in rpc("resources/read", {"uri": base + "unpaid"}).json()
    r = rpc("resources/read", {"uri": base + "mandate"}, tok="owner-tok").json()["result"]["contents"][0]
    assert '"budget"' in r["text"]
    t = rpc("resources/templates/list").json()["result"]["resourceTemplates"]
    assert t[0]["uriTemplate"].endswith("/orders/{order_id}")


def test_subscription_annotations_say_consent_before_payment():
    from safepay.agent import TOOL_ANNOTATIONS
    assert TOOL_ANNOTATIONS["subscribe"]["guard"] == "explicit payer consent before any payment; store rule per charge"
    assert "consent" in TOOL_ANNOTATIONS["run_billing"]["guard"]
    owner = {t["name"]: t for t in rpc("tools/list", tok="owner-tok").json()["result"]["tools"]}
    cust = {t["name"]: t for t in rpc("tools/list").json()["result"]["tools"]}
    blob = str(owner) + str(cust)
    assert "first payment = consent" not in blob
    assert "explicit payer consent before any payment" in str(cust["subscribe"])
