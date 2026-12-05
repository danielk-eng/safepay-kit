import os
import tempfile
import uuid

os.environ.pop("YOOKASSA_MCP_TOKEN", None)
os.environ.pop("LLM_API_KEY", None)
os.environ.setdefault("SAFEPAY_DB_DIR", tempfile.mkdtemp(prefix="safepay-test-"))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from safepay.onboarding import OnboardingError, draft_from_description, normalise  # noqa: E402
from safepay.web import app  # noqa: E402

client = TestClient(app)
CFG = {"merchant": {"id": "nail-bar", "name": "Маникюрная «Ноготок»", "owner_name": "Ира"},
       "catalog": [{"sku": "manicure", "title": "Маникюр с покрытием", "price": "2200", "aliases": ["ногти"]},
                   {"sku": "pedicure", "title": "Педикюр", "price": "2800.5"}],
       "gateway_id": "should-not-matter"}


def test_normalise_fills_safe_defaults_and_sandbox_strips_live_bits():
    d = normalise({**CFG, "merchant": {**CFG["merchant"], "gateway_id": "gw-1"}}, sandbox=True)
    assert "gateway_id" not in d["merchant"] and d["catalog"][1]["price"] == "2800.50"
    assert d["agent_mandate"]["allowed_skus"] == ["manicure", "pedicure"]
    assert list(d["x402"]["agents"]) == ["demo-agent"]


@pytest.mark.parametrize("bad", [
    {"merchant": {"id": "x", "name": "a"}, "catalog": [{"sku": "a1", "price": "1"}]},
    {"merchant": {"id": "okay", "name": "a"}, "catalog": []},
    {"merchant": {"id": "okay", "name": "a"}, "catalog": [{"sku": "a1", "price": "-5"}]},
    {"merchant": {"id": "okay", "name": "a"}, "catalog": [{"sku": "a1", "price": "1"}, {"sku": "a1", "price": "2"}]},
])
def test_invalid_configs_rejected(bad):
    with pytest.raises(OnboardingError):
        normalise(bad, sandbox=True)


def test_onboard_sandbox_merchant_via_api_and_sell_immediately(monkeypatch):
    monkeypatch.setenv("SAFEPAY_PUBLIC_DEMO", "1")
    slug = "nails_" + uuid.uuid4().hex[:4]
    r = client.post("/api/onboarding/merchants", json={"slug": slug, "config": CFG})
    assert r.status_code == 200 and r.json()["sandbox"] is True, r.text
    assert slug in [m["id"] for m in client.get("/api/merchants").json()]
    o = client.post(f"/api/{slug}/checkout", json={"customer": "k", "items": [{"sku": "manicure"}]},
                    headers={"x-forwarded-for": "10.3.3.3"}).json()
    done = client.post(f"/api/{slug}/checkout/{o['order']['order_id']}/complete",
                       headers={"x-forwarded-for": "10.3.3.3"}).json()
    assert done["status"] == "awaiting_payment"
    assert client.get(f"/api/{slug}/state").json()["live"] is False        # never the real YooKassa token
    dup = client.post("/api/onboarding/merchants", json={"slug": slug, "config": CFG})
    assert dup.status_code == 400
    assert client.post("/api/onboarding/merchants", json={"slug": "yoga_studio", "config": CFG}).status_code == 400


def test_onboarding_closed_outside_demo_without_owner_token(monkeypatch):
    monkeypatch.setenv("SAFEPAY_PUBLIC_DEMO", "0")
    r = client.post("/api/onboarding/merchants", json={"slug": "closed_shop", "config": CFG})
    assert r.status_code == 401
    monkeypatch.setenv("SAFEPAY_MCP_TOKENS", "owner-tok:owner:olga")
    r = client.post("/api/onboarding/merchants", json={"slug": "owner_shop_" + uuid.uuid4().hex[:3], "yaml":
                    "merchant: {id: owner-shop, name: Пекарня}\ncatalog:\n  - {sku: bread, title: Хлеб, price: '120'}\n"},
                    headers={"Authorization": "Bearer owner-tok"})
    assert r.status_code == 200 and r.json()["sandbox"] is False


def test_draft_from_description_with_llm_goes_through_validation():
    class FakeLLM:
        def json(self, system, user):
            return {"name": "Барбершоп Борода", "catalog": [{"sku": "Стрижка!", "title": "Стрижка", "price": "1500"},
                                                            {"sku": "beard", "title": "Борода", "price": "900"}],
                    "refund_rules": "- Отмена за 3 часа — полный возврат"}
    d = draft_from_description("барбершоп, стрижка 1500, борода 900", FakeLLM())
    assert d["by"] == "llm" and not d["problems"] and d["config"]["catalog"][1]["price"] == "900.00"
    assert d["config"]["catalog"][0]["sku"]                                  # sanitised to latin
    assert draft_from_description("кофейня")["by"] == "template"


def test_rule_draft_without_llm_parses_prices():
    from safepay.onboarding import draft_from_description
    r = draft_from_description("Барбершоп в Казани: стрижка 1500, борода 800, комплекс 2100; возврат если мастер не пришёл")
    assert r["by"] == "rules" and not r["problems"]
    assert [(c["sku"], c["price"]) for c in r["config"]["catalog"]] == [
        ("strizhka", "1500.00"), ("boroda", "800.00"), ("kompleks", "2100.00")]
    assert r["config"]["merchant"]["id"] == "barbershop-v-kazani"
