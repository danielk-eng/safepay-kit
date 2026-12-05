import json

import httpx
import pytest

from safepay.rest import YooKassaREST, build_receipt


def order():
    return {"order_id": "SP-ABC123", "amount": "6100.00", "currency": "RUB",
            "cart": [{"sku": "pass8", "title": "Абонемент", "price": "5600.00", "qty": 1},
                     {"sku": "trial", "title": "Пробное", "price": "500.00", "qty": 1}]}


def test_receipt_from_cart():
    r = build_receipt(order(), customer_email="a@example.com")
    assert len(r["items"]) == 2 and r["items"][0]["quantity"] == "1.00"
    with pytest.raises(ValueError):
        build_receipt(order())


def test_hold_capture_with_idempotence_keys():
    seen = []

    def handler(req: httpx.Request):
        seen.append((req.url.path, req.headers.get("Idempotence-Key"), json.loads(req.content or b"{}")))
        if req.url.path.endswith("/payments"):
            return httpx.Response(200, json={"id": "p1", "status": "pending"})
        return httpx.Response(200, json={"id": "p1", "status": "succeeded"})

    api = YooKassaREST("1", "s", transport=httpx.MockTransport(handler))
    p = api.create_payment(order(), receipt=build_receipt(order(), customer_email="a@b.c"), capture=False)
    assert p["status"] == "pending"
    assert api.capture("p1")["status"] == "succeeded"
    path, key, body = seen[0]
    assert key == "pay-SP-ABC123-0" and body["capture"] is False and body["metadata"]["order_id"] == "SP-ABC123"
    assert seen[1][1] == "cap-p1"


def test_errors_surface_without_secrets():
    api = YooKassaREST("1", "very-secret", transport=httpx.MockTransport(
        lambda r: httpx.Response(400, json={"code": "invalid_request", "description": "bad"})))
    with pytest.raises(Exception) as e:
        api.cancel("p1")
    assert "very-secret" not in str(e.value) and "very-secret" not in repr(api)
