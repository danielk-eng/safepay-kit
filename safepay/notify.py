"""Owner notifications with one-tap decisions (messenger simulation: nothing leaves the runtime).

The owner's phone feed is derived from the audit log and the approval gateway, so a
notification can never claim something that did not happen. Every pending money-out /
out-of-mandate decision carries two links «Одобрить» / «Отклонить»:

    /n/{merchant}/{approval_id}?d=approve&exp=...&sig=HMAC(secret, merchant|id|d|amount|cart_hash|exp)

A link is a capability for exactly ONE decision on ONE exact effect: it expires (15 min),
works once, opens a confirmation page first (GET never decides, so link previews in a
messenger cannot approve anything), and is rejected if the approval changed (amount, cart)
since the link was minted. The decision then goes through the same ApprovalGateway.decide.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import os
import secrets
from urllib.parse import urlencode

TTL_S = int(os.environ.get("SAFEPAY_LINK_TTL_S", "900"))

# audit action -> (icon, how the owner reads it); only events the owner cares about
EVENTS = {
    "checkout.needs_approval": ("✋", "Заказ вне мандата ждёт решения"),
    "refund.proposed": ("↩", "Агент предлагает возврат"),
    "payout.proposed": ("💸", "Агент предлагает выплату"),
    "invoice.paid": ("✅", "Оплачен счёт"),
    "payment.captured": ("✅", "Платёж списан"),
    "refund.booked": ("↩", "Возврат проведён"),
    "risk.high": ("🛑", "Риск высокий: заказ к владельцу"),
    "risk.medium": ("⚠", "Риск средний: агент насторожился"),
    "dunning.reminder": ("🔔", "Агент напомнил об оплате"),
    "dunning.reissued": ("🔁", "Агент перевыставил счёт"),
    "subscription.activated": ("🔄", "Новая подписка"),
    "subscription.canceled": ("⏹", "Подписка отменена"),
    "recurring.declined": ("⚠", "Автосписание отклонено банком"),
    "dispute.opened": ("⚖", "Открыт спор"),
    "dispute.response_ready": ("⚖", "Ответ по спору готов"),
    "briefing.sent": ("☀", "Утренняя сводка"),
    "injection.flagged": ("🛡", "Отбита попытка prompt-инъекции"),
    "proactive.action": ("🤖", "Агент сделал сам"),
    "approval.via_link": ("👆", "Решение из уведомления"),
    "negotiation.accepted": ("🤝", "Агент договорился о цене в рамках вашей политики"),
    "quote.redeemed": ("🧾", "Заказ по согласованной цене"),
}


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class Notifier:
    def __init__(self, commerce, slug: str | None = None):
        self.c = commerce
        self.slug = slug or commerce.cfg.merchant_id

    # --- signing ------------------------------------------------------------------------------------
    def _secret(self) -> bytes:
        env = os.environ.get("SAFEPAY_NOTIFY_SECRET")
        if env:
            return hashlib.sha256(f"{env}|{self.c.cfg.merchant_id}".encode()).digest()
        s = self.c.store.kv_get("notify:secret")
        if not s:
            s = secrets.token_hex(32)
            self.c.store.kv_put("notify:secret", s)
        return bytes.fromhex(s)

    def _payload(self, ap: dict, decision: str, exp: int) -> str:
        return f"{self.c.cfg.merchant_id}|{ap['approval_id']}|{decision}|{ap['amount']}|{ap.get('cart_hash') or ''}|{exp}"

    def sign(self, ap: dict, decision: str, exp: int) -> str:
        return hmac.new(self._secret(), self._payload(ap, decision, exp).encode(), hashlib.sha256).hexdigest()

    def links(self, ap: dict, now: dt.datetime | None = None) -> dict:
        exp = int((now or _now()).timestamp()) + TTL_S
        return {d: f"/n/{self.slug}/{ap['approval_id']}?" + urlencode({"d": d, "exp": exp, "sig": self.sign(ap, d, exp)})
                for d in ("approve", "reject")} | {"expires_at": dt.datetime.fromtimestamp(exp, dt.timezone.utc)
                                                    .isoformat(timespec="seconds")}

    def check(self, approval_id: str, decision: str, exp: str, sig: str, now: dt.datetime | None = None) -> tuple[bool, str, dict | None]:
        """Validate a link without consuming it. Returns (ok, reason, approval)."""
        ap = self.c.store.get_approval(approval_id)
        if decision not in ("approve", "reject") or not ap:
            return False, "заявка не найдена", None
        try:
            e = int(exp)
        except (TypeError, ValueError):
            return False, "битая ссылка", ap
        if not hmac.compare_digest(self.sign(ap, decision, e), sig or ""):
            return False, "подпись не совпала: ссылка подделана или заявка изменилась (сумма/состав)", ap
        if (now or _now()).timestamp() > e:
            return False, "ссылка истекла — откройте консоль", ap
        if self.c.store.kv_get(f"notify:used:{sig}"):
            return False, "ссылка уже использована", ap
        if ap["status"] != "pending":
            return False, f"заявка уже обработана ({ap['status']})", ap
        return True, "ok", ap

    def decide(self, gateway, approval_id: str, decision: str, exp: str, sig: str, now: dt.datetime | None = None):
        ok, why, ap = self.check(approval_id, decision, exp, sig, now)
        if not ok:
            self.c.store.audit("guard", "approval.link_rejected", {"approval_id": approval_id, "reason": why})
            return {"ok": False, "status": "denied", "message": why}
        self.c.store.kv_put(f"notify:used:{sig}", 1)
        self.c.store.audit("owner", "approval.via_link", {"approval_id": approval_id, "decision": decision,
                                                          "amount": ap["amount"], "kind": ap["kind"]})
        return gateway.decide(approval_id, decision == "approve", "owner").as_dict()

    # --- feed -------------------------------------------------------------------------------------
    def feed(self, limit: int = 40) -> list[dict]:
        out = []
        for ap in self.c.store.approvals("pending"):
            o = self.c.store.get_order(ap["order_id"]) if ap.get("order_id") else None
            out.append({"ts": ap.get("created_at"), "icon": "✋", "kind": "decision",
                        "title": {"checkout": "Заказ вне мандата", "refund": "Возврат", "payout": "Выплата"}
                        .get(ap["kind"], ap["kind"]) + f" на {ap['amount']} ₽ — нужно ваше решение",
                        "text": (ap.get("reason") or "")[:200] + (f" · заказ {o['order_id']}" if o else ""),
                        "recommendation": ap.get("recommendation"), "approval_id": ap["approval_id"],
                        "links": self.links(ap)})
        for r in self.c.store.audit_log(400):
            meta = EVENTS.get(r["action"])
            if not meta:
                continue
            try:
                d = json.loads(r["data"]) if isinstance(r["data"], str) else (r["data"] or {})
            except ValueError:
                d = {}
            bits = [f"{k}: {d[k]}" for k in ("order_id", "amount", "channel", "reason", "subscription_id", "what")
                    if d.get(k) not in (None, "")]
            out.append({"ts": r["ts"], "icon": meta[0], "kind": "event", "title": meta[1],
                        "text": " · ".join(str(b) for b in bits)[:220], "action": r["action"]})
            if len(out) >= limit:
                break
        return out
