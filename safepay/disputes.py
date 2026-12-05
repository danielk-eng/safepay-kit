"""Dispute / chargeback evidence desk (#7).

When a bank opens a dispute (or the customer complains), the owner has days to
answer and usually no idea what the agent did. SafePay Kit already holds signed
proof of every step, so the desk assembles it:

  case intake      owner tool / API, or a bank event (sandbox: mock event)
  evidence pack    order + cart, signed intent and cart mandates (re-verified now),
                   store rule + the payer's consent record (exact text, hash, shown/accepted), agent signatures (x402/ACP),
                   chat transcript, 54-FZ receipt, YooKassa events, intent store,
                   ledger, refunds, dunning touches, risk verdict, audit-chain check
  completeness     per dispute reason: which proofs the bank expects, which we have
  response letter  LLM drafts it from the pack only (timeout -> template);
                   amounts, dates and ids are inserted by code
  export           JSON (machine) and Markdown (for the bank portal / e-mail)

Nothing here moves money. A lost case is recorded; refunds still go through the
owner's approval gateway.
"""
from __future__ import annotations

import datetime as dt
import json
import uuid

REASONS = {
    "fraud": "Клиент не совершал платёж",
    "not_received": "Услуга/товар не получены",
    "not_as_described": "Не соответствует описанию",
    "duplicate": "Двойное списание",
    "subscription_canceled": "Списание после отмены подписки",
    "other": "Другое",
}
# which proofs a bank expects for each reason
REQUIRED = {
    "fraud": ["intent_mandate", "cart_mandate", "agent_identity", "payment_event", "transcript", "audit_chain",
              "user_signature"],
    "not_received": ["cart", "receipt", "payment_event", "fulfillment", "transcript"],
    "not_as_described": ["cart", "receipt", "transcript", "terms"],
    "duplicate": ["intent_store", "ledger", "payment_event"],
    "subscription_canceled": ["recurring_mandate", "consent", "subscription_history", "ledger"],
    "other": ["cart", "payment_event", "audit_chain"],
}
LABELS = {
    "intent_mandate": "подписанный мандат агента (лимиты владельца)",
    "cart_mandate": "подписанный мандат корзины (ровно эта сумма и состав)",
    "agent_identity": "подпись/личность агента, совершившего покупку",
    "payment_event": "событие оплаты от ЮKassa",
    "transcript": "переписка с клиентом",
    "audit_chain": "неизменяемый журнал (hash-цепочка проверена)",
    "cart": "состав заказа и цены",
    "receipt": "чек 54-ФЗ",
    "fulfillment": "подтверждение оказания услуги",
    "terms": "условия оферты",
    "intent_store": "ключ идемпотентности: один платёжный объект на заказ",
    "ledger": "проводки (резерв, списание, возвраты)",
    "recurring_mandate": "правило магазина для списаний (подпись владельца)",
    "consent": "согласие плательщика: точный текст, хеш, время показа и подтверждения",
    "subscription_history": "история подписки и отмены",
    "user_signature": "подпись покупателя (мандат из его кошелька)",
}

LETTER_SYSTEM = """Ты — специалист по спорным платежам интернет-магазина. Напиши ответ в банк по диспуту на русском:
вежливо, по фактам, 5–9 предложений, ссылаясь на доказательства из списка (по их названиям).
Не придумывай фактов, которых нет в данных. Не указывай суммы и даты сам — их вставит система.
JSON: {"letter": "...", "position": "contest" | "accept"}  (accept — если доказательств мало и честнее вернуть деньги)."""


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class DisputeDesk:
    def __init__(self, commerce, llm=None, billing=None):
        self.c = commerce
        self.llm = llm
        self.billing = billing

    # --- cases ------------------------------------------------------------------
    def open(self, order_id: str, reason: str, amount: str | None = None, source: str = "owner",
             note: str = "", respond_days: int = 7) -> dict:
        order = self.c.store.get_order(order_id)
        if not order:
            raise ValueError("заказ не найден")
        reason = reason if reason in REASONS else "other"
        for case in self.all():
            if case["order_id"] == order_id and case["status"] in ("open", "evidence_ready"):
                return case                                  # one open case per order
        now = dt.datetime.now(dt.timezone.utc)
        case = {"id": "DSP-" + uuid.uuid4().hex[:6].upper(), "order_id": order_id, "reason": reason,
                "reason_text": REASONS[reason], "amount": amount or order["amount"], "currency": order["currency"],
                "source": source, "note": note[:500], "status": "open", "opened_at": _now(),
                "respond_by": (now + dt.timedelta(days=respond_days)).strftime("%Y-%m-%dT%H:%M:%SZ")}
        self.c.store.kv_put(f"dispute:{case['id']}", case)
        self.c.store.audit(source, "dispute.opened", {"id": case["id"], "order_id": order_id, "reason": reason})
        return case

    def get(self, case_id: str) -> dict | None:
        return self.c.store.kv_get(f"dispute:{case_id}")

    def all(self) -> list[dict]:
        return sorted(self.c.store.kv_prefix("dispute:").values(), key=lambda c: c["opened_at"])

    def _save(self, case: dict) -> dict:
        self.c.store.kv_put(f"dispute:{case['id']}", case)
        return case

    def close(self, case_id: str, outcome: str, actor: str = "owner") -> dict:
        case = self.get(case_id)
        if not case:
            raise ValueError("диспут не найден")
        case["status"] = outcome if outcome in ("won", "lost", "accepted") else "closed"
        case["closed_at"] = _now()
        self.c.store.audit(actor, f"dispute.{case['status']}", {"id": case_id, "order_id": case["order_id"]})
        return self._save(case)

    # --- evidence ---------------------------------------------------------------
    def evidence(self, case_id: str) -> dict:
        case = self.get(case_id)
        if not case:
            raise ValueError("диспут не найден")
        st, signer = self.c.store, self.c.signer
        o = st.get_order(case["order_id"])
        oid = o["order_id"]
        extra = o.get("extra") or {}
        have: dict[str, object] = {}

        have["cart"] = {"items": o["cart"], "amount": o["amount"], "currency": o["currency"],
                        "created_at": o["created_at"], "status": o["status"]}
        if o.get("mandate_id"):
            m = st.get_mandate(o["mandate_id"])
            if m:
                have["intent_mandate"] = {"id": m["id"], "kind": m.get("vct"), "budget": m.get("budget"),
                                          "max_per_order": m.get("max_per_order"), "exp": m.get("exp"),
                                          "issued_by": m.get("issued_by"), "signature_valid": signer.verify(m)}
                if "recurring" in str(m.get("vct", "")):
                    have["recurring_mandate"] = have.pop("intent_mandate")
        carts = [m for m in st.mandates("cart") if m.get("checkout_id") == oid]
        if carts:
            cm = carts[-1]
            have["cart_mandate"] = {"id": cm["id"], "amount": cm.get("amount"), "cart_hash": cm.get("cart_hash"),
                                    "signature_valid": signer.verify(cm),
                                    "matches_order": cm.get("cart_hash") == o.get("cart_hash")}
        audit = [dict(a) for a in st.audit_log(2000) if oid in (a.get("data") or "")]
        audit.reverse()
        agent_proof = [a for a in audit if a["actor"] in ("x402", "acp")]
        cust = o["customer"]
        if cust.startswith(("x402:", "acp:")) or agent_proof:
            have["agent_identity"] = {"customer": cust, "entries": [
                {"ts": a["ts"], "action": a["action"], "data": json.loads(a["data"])} for a in agent_proof][:10]}
        elif not cust.startswith("mcp-"):
            have["agent_identity"] = {"customer": cust, "channel": "chat (сессия покупателя на сайте магазина)"}
        evs = [e for e in st.events(500) if e.get("order_id") == oid]
        paid = [e for e in evs if e["status"] in ("succeeded", "paid", "waiting_for_capture")]
        if paid:
            have["payment_event"] = [{x: e[x] for x in ("received_at", "source", "object_type", "object_id",
                                                        "status")} for e in paid]
        if o.get("flow") in ("rest_payment", "recurring") and o.get("invoice_id"):
            p = st.kv_get(f"restmock:payment:{o['invoice_id']}") or {}
            if p.get("receipt"):
                have["receipt"] = p["receipt"]
        elif self.c.cfg.section("receipts").get("enabled") and o["status"] in ("completed", "refunded",
                                                                                "partially_refunded"):
            have["receipt"] = {"note": "чек формирует ЮKassa по корзине счёта (54-ФЗ)",
                               "items": [{"description": i["title"], "quantity": i["qty"], "price": i["price"]}
                                         for i in o["cart"]]}
        chat = st.kv_get(f"chat:customer:{cust}", []) or []
        if chat:
            have["transcript"] = chat[-15:]
        intents = st.intents(oid)
        if intents:
            have["intent_store"] = [{x: i.get(x) for x in ("key", "op", "state", "yk_object_id", "attempts")}
                                    for i in intents]
        led = st.ledger(order_id=oid)
        if led:
            have["ledger"] = led
        if o["status"] == "completed" and any(e["type"] == "capture" for e in led):
            have["fulfillment"] = {"note": "услуга активирована после оплаты (запись в журнале)",
                                   "entries": [a["action"] for a in audit if a["action"].startswith(
                                       ("autopilot", "invoice.paid", "order.completed", "payment"))][:5] or
                                   ["capture в ledger"]}
        terms = self.c.cfg.raw.get("terms_url")
        if terms:
            have["terms"] = {"url": terms}
        if self.billing and extra.get("subscription"):
            sub = self.billing.get(extra["subscription"])
            if sub:
                rule = st.get_mandate(sub["mandate_id"]) if sub.get("mandate_id") else None
                if rule:
                    have["recurring_mandate"] = {"id": rule["id"], "signs": rule.get("signs"),
                                                 "max_amount": rule.get("max_amount"),
                                                 "period_days": rule.get("period_days"), "exp": rule.get("exp"),
                                                 "signature_valid": signer.verify(rule, role="owner"),
                                                 "consent_event_id": (rule.get("consent") or {}).get("consent_event_id")}
                chain = self._consent_chain(sub, rule)
                if chain:
                    have["consent"] = chain
                have["subscription_history"] = {k: sub.get(k) for k in ("id", "status", "plan_id", "history",
                                                                        "created_at", "canceled_at")}
        if extra.get("user_proof"):
            have["user_signature"] = {**extra["user_proof"], "note": "покупатель подписал мандат своим ключом "
                                      "(WebCrypto Ed25519, ключ хранится только у него)"}
            have.setdefault("agent_identity", {"customer": cust})
        have["audit_chain"] = {"verified": st.verify_audit(), "entries_for_order": len(audit),
                               "first": audit[0]["hash"] if audit else None}
        if extra.get("risk"):
            have["risk"] = extra["risk"]
        if extra.get("dunning"):
            have["dunning"] = extra["dunning"]

        need = REQUIRED[case["reason"]]
        ok = [n for n in need if n in have and (n != "audit_chain" or have["audit_chain"]["verified"])]
        missing = [n for n in need if n not in ok]
        return {"case": case, "order_id": oid, "evidence": have,
                "checklist": [{"item": n, "label": LABELS[n], "present": n in ok} for n in need],
                "completeness": round(len(ok) / len(need), 2), "missing": [LABELS[n] for n in missing]}

    # --- response ---------------------------------------------------------------
    def respond(self, case_id: str, timeout: float = 20.0) -> dict:
        pack = self.evidence(case_id)
        case = pack["case"]
        present = [c["label"] for c in pack["checklist"] if c["present"]]
        position = "contest" if pack["completeness"] >= 0.6 else "accept"
        body = (f"По заказу {case['order_id']} мы располагаем следующими доказательствами: " +
                "; ".join(present) + ". " +
                ("Считаем списание правомерным и просим отклонить претензию." if position == "contest" else
                 "Доказательств недостаточно; магазин готов вернуть средства."))
        by = "template"
        if self.llm:
            try:
                from concurrent.futures import ThreadPoolExecutor
                facts = {"reason": case["reason_text"], "present": present, "missing": pack["missing"],
                         "cart": [i["title"] for i in pack["evidence"]["cart"]["items"]],
                         "signatures_valid": all(v.get("signature_valid", True) for v in pack["evidence"].values()
                                                 if isinstance(v, dict))}
                ex = ThreadPoolExecutor(max_workers=1)
                fut = ex.submit(self.llm.json, LETTER_SYSTEM, json.dumps(facts, ensure_ascii=False))
                ex.shutdown(wait=False)
                r = fut.result(timeout=timeout)
                if r.get("letter"):
                    body, by = str(r["letter"])[:3000], "llm"
                    if r.get("position") in ("contest", "accept"):
                        position = r["position"]
            except Exception:
                pass
        header = (f"Диспут {case['id']} · заказ {case['order_id']} · сумма {case['amount']} {case['currency']} · "
                  f"причина: {case['reason_text']} · открыт {case['opened_at'][:10]} · ответить до "
                  f"{case['respond_by'][:10]}")
        case.update(status="evidence_ready", position=position, letter=body, letter_by=by,
                    completeness=pack["completeness"], prepared_at=_now())
        self._save(case)
        self.c.store.audit("disputes", "dispute.response_ready", {"id": case_id, "order_id": case["order_id"],
                                                                  "completeness": pack["completeness"],
                                                                  "position": position})
        return {"case": case, "header": header, "letter": body, "position": position, "by": by,
                "completeness": pack["completeness"], "missing": pack["missing"]}

    def _consent_chain(self, sub: dict, rule: dict | None) -> dict | None:
        """store rule -> consent_event_id -> audit entry (exact terms text + hash) -> payer's consent record."""
        c = sub.get("consent") or {}
        if not c.get("hash"):
            return None
        st = self.c.store
        rec = st.kv_get(f"consent:{c['hash']}")
        ev = st.audit_get(c.get("consent_event_id") or "")
        if not rec or not ev or rec.get("consent_event_id") != c.get("consent_event_id") or c["hash"] not in ev["data"]:
            return None
        if rule and (rule.get("consent") or {}).get("consent_event_id") != c["consent_event_id"]:
            return None
        return {k: rec.get(k) for k in ("text", "hash", "shown_at", "accepted_at", "channel", "evidence", "offer_id",
                                        "consent_event_id")} | {"audit_event_at": ev["ts"],
                                                                "audit_chain_ok": st.verify_audit(),
                                                                "store_rule": rule["id"] if rule else None}

    def export_markdown(self, case_id: str) -> str:
        pack = self.evidence(case_id)
        case = self.get(case_id)
        lines = [f"# Диспут {case['id']}", "",
                 f"- Заказ: {case['order_id']}", f"- Сумма: {case['amount']} {case['currency']}",
                 f"- Причина: {case['reason_text']}", f"- Открыт: {case['opened_at']}",
                 f"- Ответить до: {case['respond_by']}", f"- Полнота доказательств: {pack['completeness']:.0%}", ""]
        if case.get("letter"):
            lines += ["## Ответ банку", "", case["letter"], ""]
        lines += ["## Чек-лист", ""] + [f"- [{'x' if c['present'] else ' '}] {c['label']}" for c in pack["checklist"]]
        lines += ["", "## Доказательства", ""]
        for k, v in pack["evidence"].items():
            lines += [f"### {LABELS.get(k, k)}", "", "```json",
                      json.dumps(v, ensure_ascii=False, indent=1, default=str)[:4000], "```", ""]
        return "\n".join(lines)


__all__ = ["DisputeDesk", "REASONS", "REQUIRED"]
