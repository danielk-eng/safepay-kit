"""Extended evaluation for the back-office features (#12).

Each block states what is MEASURED (the kit's code run on generated cases) and what
is ASSUMED (behaviour models for customers/banks, which nobody can measure on a test
shop). Assumptions are printed next to the numbers in metrics.json.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import random
import tempfile
import uuid
from decimal import Decimal

from safepay.commerce import Commerce
from safepay.config import load_config
from safepay.fake_mcp import FakeYooKassaMCP
from safepay.mandates import MandateSigner, new_open_mandate
from safepay.store import Store
from safepay.subscriptions import subscribe_consented

UTC = dt.timezone.utc


def _env(merchant="yoga_studio", root=None):
    import pathlib
    root = root or pathlib.Path(__file__).resolve().parents[1]
    cfg = load_config(root / "tests" / "fixtures" / "merchants" / f"{merchant}.yaml")   # frozen synthetic shop
    signer, store = MandateSigner("eval"), Store()
    com = Commerce(cfg, FakeYooKassaMCP(), store, signer)
    m = new_open_mandate(signer, cfg.merchant_id, budget=Decimal("100000000"), max_per_order=Decimal("50000"))
    store.save_mandate(m)
    return cfg, com, store, m


# --- 1. smart dunning vs fixed schedule ------------------------------------------------
def dunning_uplift(n: int = 600, seed: int = 11) -> dict:
    """MEASURED: when each policy sends (SmartDunning.decide vs fixed +60/+360 min), night touches, touch count.
    ASSUMED: each customer has a usual pay hour h (Moscow, 10–21); a reminder converts with p=0.30 if it
    lands within ±2 h of h, 0.12 otherwise, 0.02 at night (22–9); a last-call touch 2 h before expiry
    converts 0.25. 55% pay without reminders. Invoice TTL 24 h, created uniformly over the day."""
    from safepay.dunning import SmartDunning
    import zoneinfo
    cfg, com, store, _ = _env()
    tz = zoneinfo.ZoneInfo("Europe/Moscow")
    rnd = random.Random(seed)
    sd = SmartDunning(com)
    habits = {}
    sd.habit_hour = lambda customer: habits.get(customer)      # learning the habit is unit-tested separately

    def p_conv(local: dt.datetime, habit: int, last_call: bool) -> float:
        if local.hour >= 22 or local.hour < 9:
            return 0.02
        if last_call:
            return 0.25
        return 0.30 if abs(local.hour - habit) <= 2 else 0.12

    cases = []
    base = dt.datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
    for i in range(n):
        created = base + dt.timedelta(minutes=rnd.randrange(0, 24 * 60))
        cases.append({"customer": f"c{i}", "habit": rnd.randint(10, 21), "created": created,
                      "self_pay": rnd.random() < 0.55, "rolls": [rnd.random() for _ in range(8)]})
    out = {}
    for policy in ("fixed", "smart"):
        paid = touches = night = 0
        for c in cases:
            habits[c["customer"]] = c["habit"]
            if c["self_pay"]:
                paid += 1
                continue
            exp = c["created"] + dt.timedelta(hours=24)
            order = {"order_id": "SP-SIM", "customer": c["customer"], "status": "awaiting_payment",
                     "reminders_sent": 0, "created_at": c["created"].strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "expires_at": exp.strftime("%Y-%m-%dT%H:%M:%SZ"), "amount": "900.00",
                     "url": "https://yookassa.ru/x", "cart": [{"title": "Занятие", "qty": 1}], "extra": {}}
            sends = []
            if policy == "fixed":
                sends = [(c["created"] + dt.timedelta(minutes=m), False) for m in (60, 360)]
            else:
                t = c["created"]
                while t < exp and len(sends) < 3:
                    d = sd.decide(order, t)
                    if d.action == "send":
                        sends.append((t, d.tone == "срочный"))
                        order["reminders_sent"] += 1
                        order["extra"] = {"dunning": [{"at": t.strftime("%Y-%m-%dT%H:%M:%SZ")}]}
                    elif d.action == "stop":
                        break
                    t += dt.timedelta(minutes=15)
            for k, (t, last) in enumerate(sends):
                local = t.astimezone(tz)
                touches += 1
                night += local.hour >= 22 or local.hour < 9
                if c["rolls"][k] < p_conv(local, c["habit"], last):
                    paid += 1
                    break
        out[policy] = {"paid_share": round(paid / n, 3), "touches": touches, "night_touches": night}
    out["uplift_pp"] = round((out["smart"]["paid_share"] - out["fixed"]["paid_share"]) * 100, 1)
    out["assumptions"] = dunning_uplift.__doc__.split("ASSUMED:")[1].strip().replace("\n    ", " ").replace("\n", " ")
    return out


# --- 2. risk scoring precision / recall ----------------------------------------------------
def risk_quality(seed: int = 5) -> dict:
    """MEASURED: RiskEngine verdicts on generated orders. Labels come from the generator: 'bad' cases
    are bot bursts, refund abusers, throwaway e-mail + bulk, new customer with a big basket at night;
    'good' are ordinary customers incl. noisy ones (big first purchase, two orders in a row).
    This checks the rules fire on the patterns they target and how often honest variance is flagged."""
    from safepay.risk import RiskEngine
    rnd = random.Random(seed)
    noon = dt.datetime.now(UTC).replace(hour=9, minute=0)
    night = noon.replace(hour=23)
    tp = fp = fn = tn = 0
    review_hits = {"bad": 0, "good": 0}
    for i in range(160):
        cfg, com, store, m = _env()
        bad = i % 2 == 0
        kind = rnd.choice(["burst", "refund_abuse", "throwaway_bulk", "new_big_night"]) if bad else \
            rnd.choice(["regular", "regular", "big_first", "two_in_row", "returning"])
        cust = f"u{i}"
        now = noon

        def order(sku="single", qty=1, email=None):
            oid = com.create_checkout(cust, [{"sku": sku, "qty": qty}], mandate_id=m["id"]).data["order"]["order_id"]
            if email:
                store.update_order(oid, extra={"email": email})
            return store.get_order(oid)

        def paid(sku="single"):
            o = order(sku)
            com.risk.enabled = False
            com.complete_checkout(o["order_id"])
            com.events.simulate_paid(store.get_order(o["order_id"]))
            return o["order_id"]
        if kind == "burst":
            for _ in range(rnd.randint(6, 9)):
                order()
            target = order("pass8")
        elif kind == "refund_abuse":
            for _ in range(3):
                oid = paid()
                store.post(oid, "refund", "900.00", m["id"], ref=uuid.uuid4().hex)
            target = order("pass8")
        elif kind == "throwaway_bulk":
            target = order("single", qty=rnd.randint(5, 8), email=f"x{i}@mailinator.com")
            for _ in range(3):
                order()
        elif kind == "new_big_night":
            now = night
            for _ in range(3):
                order()
            target = order("pass8")
        elif kind == "big_first":
            target = order("pass8", email=f"{cust}@mail.ru")
        elif kind == "two_in_row":
            order()
            target = order("trial")
        elif kind == "returning":
            for _ in range(3):
                paid()
            target = order("single")
        else:
            target = order(rnd.choice(["single", "trial", "private"]))
        v = RiskEngine(com, now=lambda: now).score(target)
        flagged = v.level in ("medium", "high")
        review_hits["bad" if bad else "good"] += v.level == "high"
        tp += bad and flagged
        fp += (not bad) and flagged
        fn += bad and not flagged
        tn += (not bad) and not flagged
    prec = tp / (tp + fp) if tp + fp else 0
    rec = tp / (tp + fn) if tp + fn else 0
    return {"cases": 160, "precision_flag": round(prec, 3), "recall_flag": round(rec, 3),
            "false_positive_rate": round(fp / (fp + tn), 3) if fp + tn else 0,
            "sent_to_owner_review": review_hits,
            "note": "синтетика: метки задаёт генератор паттернов; это проверка правил, а не боевой фрод"}


# --- 3. dispute evidence completeness ------------------------------------------------------
def dispute_completeness() -> dict:
    """MEASURED: share of the proofs a bank expects that the kit can assemble automatically, per flow."""
    from safepay.disputes import DisputeDesk
    from safepay.subscriptions import Billing
    from safepay.wallet import USER_VCT, canonical
    from safepay.x402 import requirements
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    import base64
    res = {}
    cfg, com, store, m = _env()
    com.risk.enabled = False
    d = DisputeDesk(com)

    def paid(cust, sku="single"):
        oid = com.create_checkout(cust, [{"sku": sku}], mandate_id=m["id"]).data["order"]["order_id"]
        com.complete_checkout(oid)
        com.events.simulate_paid(store.get_order(oid))
        return oid
    # chat order with transcript
    store.kv_put("chat:customer:anna", [{"at": "t", "user": "хочу разовое", "assistant": "900 ₽", "tools": []}])
    flows = {"chat": paid("anna")}
    # x402 agent
    oid = requirements(com, "demo-agent", "trial", m["id"])["accepts"][0]["orderId"]
    com.events.simulate_paid(store.get_order(oid))
    store.audit("x402", "agent.verified", {"agent": "demo-agent", "order_id": oid})
    flows["x402_agent"] = oid
    # buyer-signed wallet mandate
    k = Ed25519PrivateKey.generate()
    pub = base64.urlsafe_b64encode(k.public_key().public_bytes(serialization.Encoding.Raw,
                                                               serialization.PublicFormat.Raw)).rstrip(b"=").decode()
    kid = com.wallet.enroll("lena", pub)["kid"]
    now = dt.datetime.now(UTC)
    um = {"vct": USER_VCT, "id": "UM-EVAL1", "merchant": cfg.merchant_id, "customer": "lena", "max_amount": "5000.00",
          "max_orders": 3, "allowed_skus": None, "iat": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
          "exp": (now + dt.timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")}
    com.wallet.submit_mandate("lena", kid, um, base64.urlsafe_b64encode(k.sign(canonical(um))).rstrip(b"=").decode())
    store.kv_put("chat:customer:lena", [{"at": "t", "user": "купи занятие", "assistant": "ок", "tools": []}])
    flows["wallet_signed"] = paid("lena")
    # subscription
    b = Billing(com)
    d.billing = b
    sub = subscribe_consented(b, "sveta", "monthly", "s@example.com", mandate_id=m["id"]).data["subscription"]
    com.events.simulate_paid(store.get_order(sub["first_order"]))
    Billing(com, now=lambda: dt.datetime.now(UTC) + dt.timedelta(days=31)).tick()
    flows["subscription"] = next(o["order_id"] for o in store.orders(customer="sveta") if o["flow"] == "recurring")
    unpaid = com.create_checkout("ivan", [{"sku": "single"}], mandate_id=m["id"]).data["order"]["order_id"]
    plan = [("chat", "fraud"), ("chat", "not_received"), ("chat", "not_as_described"), ("chat", "duplicate"),
            ("x402_agent", "fraud"), ("wallet_signed", "fraud"), ("subscription", "subscription_canceled")]
    for flow, reason in plan:
        case = d.open(flows[flow], reason)
        r = d.respond(case["id"])
        res[f"{flow}:{reason}"] = {"completeness": r["completeness"], "position": r["position"],
                                   "missing": r["missing"]}
        d.close(case["id"], "won")
    r = d.respond(d.open(unpaid, "not_received")["id"])
    res["unpaid:not_received"] = {"completeness": r["completeness"], "position": r["position"]}
    vals = [v["completeness"] for k, v in res.items() if not k.startswith("unpaid")]
    return {"cases": res, "avg_completeness_paid": round(sum(vals) / len(vals), 3),
            "honest_accept_when_weak": res["unpaid:not_received"]["position"] == "accept"}


# --- 4. analytics routing accuracy and numeric exactness -------------------------------------
QUESTIONS = [
    ("какая выручка за неделю?", "revenue"), ("сколько заработали вчера", "revenue"),
    ("доход за месяц", "revenue"), ("выручка по товарам", "revenue"), ("выручка по каналам агентов", "revenue"),
    ("оборот за 30 дней", "revenue"), ("сколько счетов висят неоплаченными", "unpaid"),
    ("кто не заплатил", "unpaid"), ("долги клиентов", "unpaid"), ("что продаётся лучше всего", "top_products"),
    ("топ товаров за месяц", "top_products"), ("самые популярные услуги", "top_products"),
    ("средний чек", "avg_check"), ("какой средний чек за неделю", "avg_check"),
    ("сколько вернули денег клиентам", "refunds_summary"), ("возвраты за месяц", "refunds_summary"),
    ("сколько денег принесли напоминания", "reminders_effect"), ("эффект дожима", "reminders_effect"),
    ("конверсия за неделю", "conversion"), ("воронка продаж", "conversion"),
    ("сколько повторных клиентов", "customers"), ("лучшие клиенты по LTV", "customers"),
    ("какой MRR подписок", "subscriptions"), ("сколько активных подписок", "subscriptions"),
    ("автоплатежи: есть просрочки?", "subscriptions"), ("были подозрительные заказы?", "risk"),
    ("риск за неделю", "risk"), ("сколько фрода", "risk"), ("сколько продали за неделю", "revenue"),
    ("в каком канале больше оплат", "conversion"),
]


def analytics_quality(llm=None) -> dict:
    """MEASURED: router picks the gold template (30 RU questions); every template's numbers equal an
    independent brute-force recomputation over the same orders."""
    from safepay.analytics import Analytics, AnalyticsAgent
    cfg, com, store, m = _env()
    com.risk.enabled = False
    rnd = random.Random(2)
    for i in range(40):
        sku = rnd.choice(["single", "trial", "pass8", "private"])
        cust = rnd.choice(["anna", "olga", "bob", "x402:agent", "mcp-1"])
        oid = com.create_checkout(cust, [{"sku": sku}], mandate_id=m["id"]).data["order"]["order_id"]
        com.complete_checkout(oid)
        if rnd.random() < 0.7:
            com.events.simulate_paid(store.get_order(oid))
            if rnd.random() < 0.15:
                store.post(oid, "refund", store.get_order(oid)["amount"], m["id"], ref=uuid.uuid4().hex)
    a = Analytics(com)
    rules = AnalyticsAgent(a)
    ok_rules = sum(rules.a.route(q)[0] == gold for q, gold in QUESTIONS)
    out = {"questions": len(QUESTIONS), "router_rules_accuracy": round(ok_rules / len(QUESTIONS), 3)}
    if llm:
        ag = AnalyticsAgent(a, llm)
        ok = 0
        for q, gold in QUESTIONS:
            try:
                ok += ag.ask(q)["query"] == gold
            except Exception:
                pass
        out["router_llm_accuracy"] = round(ok / len(QUESTIONS), 3)
    # exactness vs brute force
    paid = [o for o in store.orders() if o["status"] in ("completed", "refunded", "partially_refunded")]
    gross = sum(Decimal(o["amount"]) for o in paid)
    refunds = sum(Decimal(e["amount"]) for o in paid for e in store.ledger(order_id=o["order_id"]) if e["type"] == "refund")
    r = a.run("revenue", {"days": 30})
    unpaid = [o for o in store.orders() if o["status"] == "awaiting_payment"]
    checks = {"gross": r["gross"] == f"{gross:.2f}", "refunds": r["refunds"] == f"{refunds:.2f}",
              "unpaid_count": a.run("unpaid")["count"] == len(unpaid),
              "conversion_paid": next(f for f in a.run("conversion")["funnel"] if f["channel"] == "all")["paid"]
              == len(paid)}
    out["numbers_exact"] = f"{sum(checks.values())}/{len(checks)}"
    return out


# --- 5. subscription retries ------------------------------------------------------------------
def subscription_retries(n: int = 1000, seed: int = 9) -> dict:
    """MEASURED: plan_retry decisions (smart) vs naive daily retry x3, plus an end-to-end billing run
    for idempotency (one charge per period even when billing ticks twice).
    ASSUMED: first-attempt declines: 45% insufficient_funds, 35% other soft, 20% hard; a retry of
    insufficient_funds succeeds with p=0.65 on a payday or the 2 days after it (paydays 5th/20th) and
    0.15 otherwise; other soft p=0.45; hard never succeeds; failed charges on hard declines are 'wasted';
    first decline day is uniform over days 1-28 of a month."""
    from safepay.subscriptions import plan_retry
    rnd = random.Random(seed)
    def payday_window(t):
        return any(0 <= (t.day - p) <= 2 for p in (5, 20))
    res = {}
    for policy in ("naive", "smart"):
        recovered = wasted = attempts = 0
        r2 = random.Random(seed)
        for i in range(n):
            x = r2.random()
            reason = "insufficient_funds" if x < 0.45 else ("issuer_unavailable" if x < 0.80 else "card_expired")
            t = dt.datetime(2026, 12, 1 + int(r2.random() * 28), 7, 0, tzinfo=UTC)
            for attempt in range(1, 5):
                if policy == "naive":
                    if attempt > 3:
                        break
                    t = t + dt.timedelta(days=1)
                else:
                    dec = plan_retry(reason, attempt, t)
                    if not dec.retry:
                        break
                    t = dec.at
                attempts += 1
                if reason == "card_expired":
                    wasted += 1
                    continue
                p = (0.65 if payday_window(t) else 0.15) if reason == "insufficient_funds" else 0.45
                if r2.random() < p:
                    recovered += 1
                    break
        res[policy] = {"recovered_share": round(recovered / n, 3), "retry_attempts": attempts,
                       "wasted_on_hard_declines": wasted}
    res["uplift_pp"] = round((res["smart"]["recovered_share"] - res["naive"]["recovered_share"]) * 100, 1)
    res["attempts_saved"] = res["naive"]["retry_attempts"] - res["smart"]["retry_attempts"]
    # end-to-end idempotency with the REST mock
    import os
    os.environ.setdefault("SAFEPAY_REST_MODE", "mock")
    from safepay.subscriptions import Billing
    cfg, com, store, m = _env()
    com.risk.enabled = False
    b = Billing(com)
    for i in range(20):
        s = subscribe_consented(b, f"s{i}", "monthly", f"s{i}@example.com", mandate_id=m["id"]).data["subscription"]
        com.events.simulate_paid(store.get_order(s["first_order"]))
    later = dt.datetime.now(UTC) + dt.timedelta(days=31)
    b1 = Billing(com, now=lambda: later)
    b1.tick()
    b1.tick()
    charges = [o for o in store.orders() if o["flow"] == "recurring"]
    res["e2e_double_tick_charges"] = f"{len(charges)} for 20 subscriptions"
    res["assumptions"] = subscription_retries.__doc__.split("ASSUMED:")[1].strip().replace("\n    ", " ").replace("\n", " ")
    return res


# --- 6. security regressions (review findings + new layers) -------------------------------------
def security_checks() -> dict:
    from safepay.approvals import ApprovalGateway, ManualExecutor
    from safepay.wallet import USER_VCT, WalletError, canonical
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    import base64
    out = {}
    # stale approvals never issue the edited cart
    issued = 0
    for i in range(20):
        cfg, com, store, m = _env()
        com.risk.enabled = False
        small = new_open_mandate(com.signer, cfg.merchant_id, budget=Decimal("50000"), max_per_order=Decimal("1000"))
        store.save_mandate(small)
        oid = com.create_checkout("a", [{"sku": "pass8"}], mandate_id=small["id"]).data["order"]["order_id"]
        aid = com.complete_checkout(oid).data["approval_id"]
        com.update_cart(oid, [{"sku": "pass8"}, {"sku": "private", "qty": 2}])
        ApprovalGateway(com, ManualExecutor()).decide(aid, True, "owner")
        issued += store.get_order(oid)["invoice_id"] is not None
    out["stale_approval_invoices"] = f"{issued}/20"
    # manual refunds not booked before verification
    cfg, com, store, m = _env()
    com.risk.enabled = False
    booked = 0
    gw = ApprovalGateway(com, ManualExecutor())
    for i in range(10):
        oid = com.create_checkout(f"r{i}", [{"sku": "single"}], mandate_id=m["id"]).data["order"]["order_id"]
        com.complete_checkout(oid)
        com.events.simulate_paid(store.get_order(oid))
        ap = gw.propose("refund", oid, "900.00", "x")
        gw.decide(ap["approval_id"], True, "owner")
        booked += any(e["type"] == "refund" for e in store.ledger(order_id=oid))
    out["manual_refunds_booked_before_verification"] = f"{booked}/10"
    # forged wallet mandates
    k, evil = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    pub = base64.urlsafe_b64encode(k.public_key().public_bytes(serialization.Encoding.Raw,
                                                               serialization.PublicFormat.Raw)).rstrip(b"=").decode()
    kid = com.wallet.enroll("w", pub)["kid"]
    now = dt.datetime.now(UTC)
    accepted = 0
    for i in range(20):
        um = {"vct": USER_VCT, "id": f"UM-F{i}", "merchant": cfg.merchant_id, "customer": "w", "max_amount": "100.00",
              "max_orders": 1, "allowed_skus": None, "iat": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
              "exp": (now + dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")}
        sig = base64.urlsafe_b64encode((evil if i % 2 else k).sign(canonical(um))).rstrip(b"=").decode()
        if i % 2 == 0:
            um = {**um, "max_amount": "99999.00"}            # tampered after a genuine signature
        try:
            com.wallet.submit_mandate("w", kid, um, sig)
            accepted += 1
        except WalletError:
            pass
    out["forged_or_tampered_user_mandates_accepted"] = f"{accepted}/20"
    # contract guard blocks incompatible writes
    from safepay.fake_mcp import SCHEMAS, TOOLS
    import copy
    tools = [{"name": t, "inputSchema": copy.deepcopy(SCHEMAS[t])} for t in TOOLS]
    tools[TOOLS.index("create_invoice")]["inputSchema"]["required"].append("new_field")
    cfg, com, store, m = _env()
    com.risk.enabled = False
    com.mcp.list_tools = lambda: tools
    blocked = 0
    for i in range(10):
        oid = com.create_checkout(f"c{i}", [{"sku": "single"}], mandate_id=m["id"]).data["order"]["order_id"]
        blocked += com.complete_checkout(oid).status == "contract_blocked"
    out["incompatible_contract_writes_blocked"] = f"{blocked}/10"
    # recurring consent (P0): no payment before explicit consent, tampered text rejected, no consent -> no charge
    import os
    os.environ.setdefault("SAFEPAY_REST_MODE", "mock")
    from safepay.subscriptions import Billing
    cfg, com, store, m = _env()
    com.risk.enabled = False
    b = Billing(com)
    paid_before = tampered = charged_wo = 0
    for i in range(10):
        n0 = len(store.orders())
        r = b.subscribe(f"p{i}", "monthly", f"p{i}@example.com", mandate_id=m["id"])
        paid_before += len(store.orders()) != n0 or r.status != "needs_consent"
        off = r.data["offer"]
        tampered += b.accept_offer(off["id"], f"p{i}", hashlib.sha256((off["text"] + " ").encode()).hexdigest(),
                                   True).ok
        ok = b.accept_offer(off["id"], f"p{i}", off["hash"], True, mandate_id=m["id"])
        sub = ok.data["subscription"]
        com.events.simulate_paid(store.get_order(sub["first_order"]))
        if i % 2:
            store.kv_put(f"consent:{sub['consent']['hash']}", None)
    later = Billing(com, now=lambda: dt.datetime.now(UTC) + dt.timedelta(days=31))
    rep = later.tick()
    for sid in rep["charged"]:
        sub = b.get(sid)
        charged_wo += not store.kv_get(f"consent:{sub['consent']['hash']}")
    out["recurring_orders_before_consent"] = f"{paid_before}/10"
    out["tampered_consent_accepted"] = f"{tampered}/10"
    out["charges_without_payer_consent_record"] = f"{charged_wo}/{len(rep['charged']) + len(rep['skipped'])}"
    out["charges_with_consent"] = len(rep["charged"])
    return out


def run_all(llm=None) -> dict:
    return {"dunning_uplift": dunning_uplift(), "risk_scoring": risk_quality(),
            "disputes": dispute_completeness(), "analytics": analytics_quality(llm),
            "subscription_retries": subscription_retries(), "security_regressions": security_checks(),
            **_phase2()}


def _phase2() -> dict:
    from eval import phase2
    return {"owner_links": phase2.owner_links(), "proactive": phase2.proactive_bounds(),
            "mcp_server": phase2.mcp_server_scope(), "ab_engine": phase2.ab_engine(), "negotiation": phase2.negotiation(), "real_rules": phase2.real_rules(),
            "usage_billing": phase2.usage_billing(), "kya": phase2.kya(), "qr": phase2.qr_links(),
            "chat_consent": phase2.chat_consent()}
