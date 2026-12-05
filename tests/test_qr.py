"""QR for the payment link: only this business's own awaiting invoice, only YooKassa hosts."""
import pytest
from fastapi.testclient import TestClient

from safepay import qr, web


def _order(c, merchant="yoga_studio"):
    from conftest import FIX
    from safepay.config import load_config
    sku = load_config(FIX / "merchants" / f"{merchant}.yaml").catalog[0].sku
    o = c.post(f"/api/{merchant}/checkout", json={"customer": "qr-test", "items": [{"sku": sku, "qty": 1}]}).json()
    r = c.post(f"/api/{merchant}/checkout/{o['order']['order_id']}/complete").json()
    assert r["status"] == "awaiting_payment"
    return r["order"]["order_id"], r["url"]


def test_hosts():
    assert qr.is_payment_url("https://yookassa.ru/my/i/abc/a")
    assert qr.is_payment_url("https://yoomoney.ru/checkout/payments/v2/contract?orderId=1")
    for bad in ("http://yookassa.ru/x", "https://yookassa.ru.evil.com/x", "https://evil.com/yookassa.ru",
                "javascript:alert(1)", "", "https://xn--yookassa-.ru/"):
        assert not qr.is_payment_url(bad), bad


def test_qr_only_for_own_awaiting_order():
    c = TestClient(web.app)
    oid, url = _order(c)
    r = c.get(f"/api/yoga_studio/orders/{oid}/qr.svg")
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg") and "<svg" in r.text
    assert c.get("/api/yoga_studio/qr.svg", params={"url": url}).text == r.text      # chat link -> same QR
    # a link that is not an invoice of this business -> no QR (no phishing through the chat)
    assert c.get("/api/yoga_studio/qr.svg", params={"url": "https://evil.example/pay"}).status_code == 404
    assert c.get("/api/online_school/qr.svg", params={"url": url}).status_code == 404     # other business
    assert c.get("/api/yoga_studio/orders/SP-NOPE/qr.svg").status_code == 404
    page = c.get(f"/pay/yoga_studio/{oid}")
    assert page.status_code == 200 and "<svg" in page.text and url in page.text
    c.post(f"/api/yoga_studio/sandbox/simulate-paid/{oid}", json={})
    assert c.get(f"/api/yoga_studio/orders/{oid}/qr.svg").status_code == 410            # paid -> no stale QR
    assert "<svg" not in c.get(f"/pay/yoga_studio/{oid}").text


def test_qr_encodes_exact_url():
    zx = pytest.importorskip("zxingcpp")
    from io import BytesIO
    from PIL import Image
    url = "https://yookassa.ru/my/i/axQosqFxUMEL/a"
    got = [r.text for r in zx.read_barcodes(Image.open(BytesIO(qr.png(url))))]
    assert got == [url]


def test_foreign_url_on_order_is_refused():
    with pytest.raises(qr.QRRefused) as e:
        qr.payable({"status": "awaiting_payment", "url": "https://evil.example/pay"})
    assert e.value.status == 422
