"""QR for the payment link: the same YooKassa invoice/payment URL, scannable from a screen or a poster.

YooKassa's MCP returns a link; at a studio reception or on a laptop the buyer pays from the phone.
Safety rules (code, not the model):
  * a QR is drawn ONLY for the payment URL stored on an order of this business, never for text from the
    chat or a query string (no QR phishing through the agent);
  * only YooKassa hosts (yookassa.ru, yoomoney.ru) are encoded;
  * only while the order awaits payment: a paid, expired or canceled order gets no QR (no stale codes).
Rendering: segno (pure Python, no native deps), SVG, error correction M.
"""
from __future__ import annotations

from urllib.parse import urlparse

ALLOWED_HOSTS = ("yookassa.ru", "yoomoney.ru")
PAYABLE = ("awaiting_payment",)


def is_payment_url(url: str) -> bool:
    try:
        u = urlparse(url or "")
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return u.scheme == "https" and any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS)


class QRRefused(Exception):
    def __init__(self, status: int, why: str):
        super().__init__(why)
        self.status, self.why = status, why


def order_for_url(store, url: str) -> dict | None:
    return next((o for o in store.orders() if o.get("url") and o["url"] == url), None)


def payable(order: dict | None) -> str:
    """The URL to encode for this order, or raise QRRefused."""
    if not order:
        raise QRRefused(404, "нет такого заказа у этого бизнеса — QR рисуется только для его счетов")
    url = order.get("url") or ""
    if not url:
        raise QRRefused(404, "у заказа ещё нет ссылки на оплату")
    if not is_payment_url(url):
        raise QRRefused(422, "ссылка не ведёт в ЮKassa — QR не рисую")
    if order["status"] not in PAYABLE:
        raise QRRefused(410, f"заказ уже {order['status']} — QR не показываю")
    return url


def svg(url: str, scale: int = 4) -> str:
    import segno
    q = segno.make(url, error="m", micro=False)
    import io
    b = io.BytesIO()
    q.save(b, kind="svg", scale=scale, border=2, dark="#111", light="#fff", xmldecl=False,
           svgclass="qr", title="QR: оплата в ЮKassa")
    return b.getvalue().decode()


def png(url: str, scale: int = 4) -> bytes:
    import io
    import segno
    b = io.BytesIO()
    segno.make(url, error="m", micro=False).save(b, kind="png", scale=scale, border=2)
    return b.getvalue()
