"""FastAPI app: customer chat, owner console, metrics. Public demo, no auth for viewing.

Owner actions (approve refund / out-of-mandate order, issue mandate) require
SAFEPAY_OWNER_PIN when it is set.
"""
from __future__ import annotations

import json
import os
import pathlib
import threading

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from .runtime import build_kit
from .llm import provider_config


def _llm_configured() -> bool:
    return provider_config()["configured"]

ROOT = pathlib.Path(__file__).resolve().parents[1]
_ORDER = ["yoga_studio", "online_school"]
MERCHANTS_DIR = pathlib.Path(os.environ.get("SAFEPAY_MERCHANTS_DIR") or ROOT / "merchants")
MERCHANTS = {p.stem: p for p in sorted(MERCHANTS_DIR.glob("*.yaml"),
                                      key=lambda p: (_ORDER.index(p.stem) if p.stem in _ORDER else 99, p.stem))}
_kits: dict = {}
_lock = threading.Lock()

app = FastAPI(title="SafePay Kit", version="0.1.0")
_hits: dict[str, list[float]] = {}
RATE_PER_MIN = int(os.environ.get("SAFEPAY_RATE_PER_MIN", "20"))


def _rate_limit(req: Request) -> None:
    """Public demo protection: N chat turns per minute per client IP."""
    import time
    ip = (req.headers.get("x-forwarded-for") or (req.client.host if req.client else "?")).split(",")[0].strip()
    now = time.time()
    hits = [t for t in _hits.get(ip, []) if now - t < 60]
    if len(hits) >= RATE_PER_MIN:
        raise HTTPException(429, "слишком много запросов, подождите минуту")
    hits.append(now)
    _hits[ip] = hits


_registry = None


def registry():
    """Merchants onboarded through the API (#11), stored durably, no deploy needed."""
    global _registry
    if _registry is None:
        from .onboarding import Registry
        from .store import store_for
        _registry = Registry(store_for("registry"))
    return _registry


def merchant_ids() -> list[str]:
    try:
        extra = sorted(registry().all())
    except Exception:
        extra = []
    return list(MERCHANTS) + [m for m in extra if m not in MERCHANTS]


_ALIASES: dict[str, str] = {}
TEST_SUFFIX = "_e2e"


def _alias(merchant: str) -> str:
    """Links built by the core (consent, wallet) carry cfg.merchant_id; map it to the route slug."""
    if merchant in MERCHANTS or not merchant:
        return merchant
    if merchant.endswith("-e2e"):
        return _alias(merchant[:-4]) + TEST_SUFFIX
    if not _ALIASES:
        import yaml
        for slug, path in MERCHANTS.items():
            try:
                _ALIASES[yaml.safe_load(open(path, encoding="utf-8"))["merchant"]["id"]] = slug
            except Exception:
                pass
    return _ALIASES.get(merchant, merchant)


def _kya():
    """Cross-business agent registry; reputation reads each business's own orders through its kit."""
    from .kya import registry
    r = registry()
    if r.resolver is None:
        r.resolver = lambda mid: kit(mid).c.store
    return r


def kit(merchant: str):
    merchant = _alias(merchant)
    try:
        _kya()
    except Exception:
        pass
    with _lock:
        if merchant in _kits:
            return _kits[merchant]
    if merchant in MERCHANTS:
        k = build_kit(str(MERCHANTS[merchant]))
    elif merchant.endswith(TEST_SUFFIX) and merchant[:-len(TEST_SUFFIX)] in MERCHANTS:
        # test twin for e2e / load: same YAML, its own merchant id and store, 1-hour invoices, hidden from the UI —
        # automated runs never eat the real demo business's daily cap or clutter its journal
        import dataclasses
        from .config import load_config
        base = load_config(str(MERCHANTS[merchant[:-len(TEST_SUFFIX)]]))
        k = build_kit(cfg=dataclasses.replace(base, merchant_id=base.merchant_id + "-e2e", name=base.name + " (тест)",
                                              invoice_ttl_hours=1))
    else:
        rec = registry().get(merchant) if len(merchant) <= 32 else None
        if not rec:
            raise HTTPException(404, "unknown merchant")
        from .config import config_from_dict
        # sandbox merchants never touch the real YooKassa token
        k = build_kit(cfg=config_from_dict(rec["config"]), live=False if rec.get("sandbox") else None)
        k.onboarded = rec
    with _lock:
        return _kits.setdefault(merchant, k)


def _owner(req: Request, body: dict) -> str:
    pin = os.environ.get("SAFEPAY_OWNER_PIN")
    if pin and body.get("pin") != pin and req.headers.get("x-owner-pin") != pin:
        raise HTTPException(403, "owner PIN required")
    return "owner"


@app.get("/")
def index():
    return FileResponse(ROOT / "safepay" / "static" / "index.html")


FAVICON = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" rx="6" '
           'fill="#111"/><text x="16" y="22" font-size="16" text-anchor="middle" fill="#fff" '
           'font-family="sans-serif">S</text></svg>')


@app.get("/favicon.ico")
@app.get("/favicon.svg")
def favicon():
    return Response(FAVICON, media_type="image/svg+xml", headers={"cache-control": "public, max-age=86400"})


@app.get("/api/tools")
def tools():
    """Per-role tool permissions with read-only / destructive annotations."""
    from .agent import tool_manifest
    return tool_manifest()


@app.get("/api/{merchant}/promotions")
def promotions(merchant: str):
    """Published promotions of the business and the source line of its catalog."""
    from . import pricing
    k = kit(merchant)
    return {"source": k.c.cfg.section("merchant").get("source", ""), "rules": pricing.describe(k.c.cfg)}


@app.post("/api/{merchant}/price")
async def price_preview(merchant: str, req: Request):
    """What the cart costs for this customer today (code applies the published promotions). Creates nothing."""
    b = await req.json()
    k = kit(merchant)
    try:
        cart, total = k.c._build_cart(list(b.get("items") or [])[:20], str(b.get("customer") or "")[:64] or None)
    except Exception as e:
        raise HTTPException(400, str(e)[:200]) from None
    return {"cart": cart, "total": f"{total:.2f}"}


@app.get("/api/{merchant}/profiles/{customer}")
def profile_get(merchant: str, customer: str):
    return kit(merchant).c.store.kv_get(f"profile:{customer[:64]}") or {}


@app.post("/api/{merchant}/profiles/{customer}")
async def profile_set(merchant: str, customer: str, req: Request):
    """Owner / CRM sets the facts promotions depend on (birthday MM-DD, pass_until YYYY-MM-DD, visited)."""
    import datetime as _dt
    b = await req.json()
    _owner(req, b)
    prof = {}
    if b.get("birthday"):
        bd = str(b["birthday"])[-5:]
        try:
            _dt.date(2000, int(bd[:2]), int(bd[3:]))
        except Exception:
            raise HTTPException(400, "birthday must be MM-DD") from None
        prof["birthday"] = bd
    if b.get("pass_until"):
        try:
            prof["pass_until"] = _dt.date.fromisoformat(str(b["pass_until"])).isoformat()
        except ValueError:
            raise HTTPException(400, "pass_until must be YYYY-MM-DD") from None
    if b.get("visited") is not None:
        prof["visited"] = bool(b["visited"])
    k = kit(merchant)
    k.c.store.kv_put(f"profile:{customer[:64]}", prof)
    k.c.store.audit("owner", "profile.set", {"customer": customer[:64], **prof})
    return prof


@app.post("/api/{merchant}/lms/{order_id}")
async def lms_set(merchant: str, order_id: str, req: Request):
    """The school's LMS reports learning progress for an order (share of lessons passed). In the public demo
    the payment date may be shifted back (paid_days_ago) so the refund policy can be shown; marked demo."""
    import datetime as _dt
    b = await req.json()
    _owner(req, b)
    k = kit(merchant)
    if not k.c.store.get_order(order_id):
        raise HTTPException(404, "order not found")
    try:
        p = float(b["progress_pct"])
        assert 0 <= p <= 100
    except Exception:
        raise HTTPException(400, "progress_pct 0..100 required") from None
    facts = {"progress_pct": p}
    if b.get("paid_days_ago") is not None and os.environ.get("SAFEPAY_PUBLIC_DEMO") == "1":
        d = max(0, min(400, int(b["paid_days_ago"])))
        facts["paid_at"] = (_dt.datetime.now(_dt.UTC) - _dt.timedelta(days=d)).strftime("%Y-%m-%dT%H:%M:%SZ")
        facts["demo_shifted_days"] = d
    k.c.store.kv_put(f"lms:{order_id}", facts)
    k.c.store.audit("lms", "progress.reported", {"order_id": order_id, **facts})
    return facts


@app.get("/api/merchants")
def merchants():
    out = []
    for mid in merchant_ids():
        k = kit(mid)
        out.append({"id": mid, "merchant_id": k.c.cfg.merchant_id, "name": k.c.cfg.name, "owner": k.c.cfg.owner_name,
                    "source": k.c.cfg.section("merchant").get("source", ""),
                    "live": k.live, "llm": {x: provider_config()[x] for x in ("provider", "model", "ru_hosted", "configured")},
                    "catalog": k.c.product_feed(), "refund_rules": k.c.cfg.refunds.rules,
                    "mandate_id": k.mandate_id})
    return out


@app.get("/api/{merchant}/feed")
def feed(merchant: str):
    """ACP-like machine-readable product feed."""
    k = kit(merchant)
    return {"merchant": k.c.cfg.merchant_id, "currency": k.c.cfg.currency, "items": k.c.product_feed()}


def public_demo() -> bool:
    """Unsigned agent calls are allowed only in the explicitly labelled public demo mode."""
    return os.environ.get("SAFEPAY_PUBLIC_DEMO", "0") == "1"


def _durable_rate_limit(req: Request, k, bucket: str, per_min: int) -> None:
    """Rate limit that survives serverless instances (counter in the merchant store)."""
    import time
    ip = (req.headers.get("x-forwarded-for") or (req.client.host if req.client else "?")).split(",")[0].strip()[:45]
    key = f"rl:{bucket}:{ip}:{int(time.time() // 60)}"
    n = int(k.c.store.kv_get(key, 0) or 0) + 1
    k.c.store.kv_put(key, n)
    if n > per_min:
        raise HTTPException(429, "слишком много запросов, подождите минуту")


def _api_agent(req: Request, k, raw: bytes) -> str:
    """Same identity layer as x402/ACP: Ed25519 signature over the body digest, or a bearer token.
    Unsigned -> only in public demo mode, and such orders are tagged demo:."""
    from .acp import AcpError, authenticate
    try:
        who = authenticate(k.c, req.method, req.url.path, req.headers, raw)
    except AcpError as e:
        raise HTTPException(e.status, e.message) from None
    if who == "anon":
        if not public_demo():
            raise HTTPException(401, "agent signature (X-Agent-*) or bearer token required")
        return "demo"
    return who


@app.post("/api/{merchant}/checkout")
async def api_checkout(merchant: str, req: Request):
    """Agent-to-merchant checkout API: {customer, items, idempotency_key} -> order.
    The order is bound to the calling agent: customer = "<agent>:<customer>"."""
    k = kit(merchant)
    _durable_rate_limit(req, k, "checkout", int(os.environ.get("SAFEPAY_API_RATE_PER_MIN", "20")))
    raw = await req.body()
    agent = _api_agent(req, k, raw)
    try:
        b = json.loads(raw or b"{}")
        items = b["items"]
    except (json.JSONDecodeError, KeyError, TypeError):
        raise HTTPException(400, "body must be JSON with items") from None
    cust = f"{agent}:{str(b.get('customer') or 'guest')[:40]}"
    idem = f"{agent}:{b['idempotency_key']}"[:120] if b.get("idempotency_key") else None
    from .commerce import CheckoutError
    try:
        r = k.c.create_checkout(cust, items, idem, k.mandate_id)
    except CheckoutError as e:
        raise HTTPException(400, str(e)) from None
    return {**r.as_dict(), "mode": "public_demo" if agent == "demo" else "agent"}


@app.post("/api/{merchant}/checkout/{order_id}/complete")
async def api_complete(merchant: str, order_id: str, req: Request):
    k = kit(merchant)
    _durable_rate_limit(req, k, "complete", int(os.environ.get("SAFEPAY_API_RATE_PER_MIN", "20")))
    agent = _api_agent(req, k, await req.body())
    o = k.c.store.get_order(order_id)
    if not o or not o["customer"].startswith(agent + ":"):
        raise HTTPException(404, "order not found")          # an agent can only complete its own orders
    return {**k.c.complete_checkout(order_id).as_dict(), "mode": "public_demo" if agent == "demo" else "agent"}


_warm: dict[str, tuple[float, dict]] = {}


@app.post("/api/{merchant}/warmup")
def warmup(merchant: str, req: Request):
    """Wake this instance before the first chat message: kit + DB connection + one tiny LLM call (cached 60 s)."""
    import time as _t
    _rate_limit(req)
    t0 = _t.monotonic()
    k = kit(merchant)
    k.c.store.kv_get("warmup")                       # opens the DB connection
    out = {"ok": True, "kit_ms": int((_t.monotonic() - t0) * 1000), "llm": bool(k.llm)}
    hit = _warm.get(merchant)
    if hit and _t.monotonic() - hit[0] < 60:
        return {**out, **hit[1], "cached": True}
    if k.llm:
        t1 = _t.monotonic()
        try:
            k.llm.chat([{"role": "user", "content": "Ответь одним словом: ок"}], max_tokens=5)
            info = {"llm_ms": int((_t.monotonic() - t1) * 1000), **{x: k.llm.last.get(x) for x in ("model", "fallback")}}
        except Exception as e:
            info = {"llm_ms": int((_t.monotonic() - t1) * 1000), "llm_error": type(e).__name__}
        _warm[merchant] = (_t.monotonic(), info)
        out |= info
    return out


@app.post("/api/{merchant}/chat")
async def chat(merchant: str, req: Request):
    _rate_limit(req)
    b = await req.json()
    k = kit(merchant)
    if not k.llm:
        raise HTTPException(503, "LLM is not configured")
    scope = "owner" if b.get("scope") == "owner" else "customer"
    actor = _owner(req, b) if scope == "owner" else str(b.get("customer") or "guest")[:64]
    turn = k.chat(scope, actor, str(b.get("text", ""))[:2000])
    return {"reply": turn.reply, "tool_calls": turn.tool_calls, "flagged": turn.flagged, "ms": turn.ms, "llm": turn.llm,
            "outbox": k.c.store.outbox(actor)[-5:] if scope == "customer" else []}


AUTOPILOT_EVERY_S = int(os.environ.get("SAFEPAY_AUTOPILOT_EVERY_S", "20"))
TICK_BUDGET_S = float(os.environ.get("SAFEPAY_TICK_BUDGET_S", "6"))    # console polling never waits longer on MCP polls


def _maybe_tick(k) -> None:
    """Serverless has no background threads: the autopilot piggybacks on console polling."""
    import datetime as dt
    last = k.autopilot.last_tick
    if last is None or (dt.datetime.now(dt.UTC) - last).total_seconds() >= AUTOPILOT_EVERY_S:
        try:
            k.autopilot.tick(budget_s=TICK_BUDGET_S)
            k.billing.tick()
            k.briefing.maybe_send()
        except Exception:  # never break the console because of a transient MCP error
            pass
        k.last_tick_ms = k.autopilot.last_report.ms if getattr(k.autopilot, "last_report", None) else {}


@app.get("/api/{merchant}/state")
def state(merchant: str):
    k = kit(merchant)
    _maybe_tick(k)
    s = k.c.store
    mandates = []
    for m in s.mandates("intent"):
        try:
            b = k.c.budget(m["id"])
        except Exception:
            b = {}
        mandates.append({**{x: m.get(x) for x in ("id", "budget", "max_per_order", "exp", "allowed_skus",
                                                    "purpose", "issued_by")}, "revoked": m["_revoked"], "ledger": b})
    return {"tick_ms": getattr(k, "last_tick_ms", {}),
            "orders": [k.c._public(o) | {"reminders_sent": o["reminders_sent"], "created_at": o["created_at"],
                                         "archived": bool((o.get("extra") or {}).get("archived"))}
                       for o in s.orders()][-50:],
            "approvals": s.approvals()[-30:], "outbox": s.outbox()[-30:], "mandates": mandates,
            "cart_mandates": [{x: m.get(x) for x in ("id", "intent_mandate_id", "order_id", "amount", "cart_hash",
                                                     "kid", "iat")} for m in s.mandates("cart")][-20:],
            "intents": [{x: i[x] for x in ("key", "order_id", "op", "state", "yk_object_id", "attempts", "updated_at")
                         if x in i} for i in s.intents()][-20:],
            "events": [{x: e[x] for x in ("received_at", "source", "object_type", "object_id", "status", "order_id")}
                       for e in s.events(30)],
            "ledger": s.ledger()[-30:],
            "subscriptions": k.billing.all()[-20:], "billing": k.billing.stats(),
            "risk": __import__("safepay.agent", fromlist=["risk_state"]).risk_state(k.c),
            "disputes": k.disputes.all()[-10:],
            "mcp_contract": k.c.contract.state(),
            "wallet": {"keys": len(k.c.store.kv_prefix("wallet:key:")),
                       "mandates": [{x: r["mandate"].get(x) for x in ("id", "customer", "max_amount", "exp")}
                                    | {"revoked": r["revoked"]} for r in k.c.wallet.mandates()][-8:]},
            "marketplace": {"sellers": list(k.payouts.balances().values()), "payouts": k.payouts.history()[-10:]}
            if k.payouts.enabled else None,
            "rest_mode": __import__("safepay.approvals", fromlist=["rest_mode"]).rest_mode(),
            "storage": s.db.kind + (" (fallback: postgres unavailable)" if s.db.kind != "postgres" and
                                    os.environ.get("DATABASE_URL") else ""),
            "audit": s.audit_log(40), "audit_ok": s.verify_audit(), "live": k.live,
            "mcp_calls": [{"tool": c.tool, "ok": c.ok, "ms": c.ms} for c in getattr(k.c.mcp, "calls", [])[-20:]
                          if hasattr(c, "tool")]}


@app.post("/api/{merchant}/autopilot")
def autopilot(merchant: str):
    return kit(merchant).autopilot.tick().as_dict()


@app.post("/api/{merchant}/reconcile")
def reconcile(merchant: str):
    return kit(merchant).autopilot.reconcile()


@app.post("/api/{merchant}/approvals/{aid}")
async def decide(merchant: str, aid: str, req: Request):
    b = await req.json()
    owner = _owner(req, b)
    return kit(merchant).refunds.decide(aid, bool(b.get("approve")), owner, b.get("amount")).as_dict()


@app.post("/api/{merchant}/approvals/{aid}/confirm")
async def confirm_manual(merchant: str, aid: str, req: Request):
    """Owner reports a manual refund done in the YooKassa dashboard; booked only after verification."""
    b = await req.json()
    owner = _owner(req, b)
    return kit(merchant).refunds.gateway.confirm_manual(aid, owner, b.get("refund_id")).as_dict()


@app.post("/api/{merchant}/mandates")
async def issue_mandate(merchant: str, req: Request):
    b = await req.json()
    owner = _owner(req, b)
    k = kit(merchant)
    return k.run_tool("owner", owner, "issue_mandate", {x: b[x] for x in
                      ("budget", "max_per_order", "hours", "allowed_skus", "purpose") if x in b})


@app.post("/api/{merchant}/refunds")
async def refund_request(merchant: str, req: Request):
    """Customer asks for a refund (same path as the chat tool request_refund): code checks + policy amount,
    the LLM (if configured) only explains, the owner decides in the approval gateway."""
    _rate_limit(req)
    k = kit(merchant)
    raw = await req.body()
    agent = _api_agent(req, k, raw)            # same binding as /checkout: orders belong to "<agent>:<customer>"
    try:
        b = json.loads(raw or b"{}")
    except json.JSONDecodeError:
        raise HTTPException(400, "body must be JSON") from None
    if not b.get("customer"):
        raise HTTPException(400, "customer required")
    cust = f"{agent}:{str(b['customer'])[:40]}"
    r = k.refunds.request(str(b.get("order_id", ""))[:32], str(b.get("reason", ""))[:1000], b.get("amount"),
                          customer=cust)
    return r.as_dict()


@app.post("/api/{merchant}/sandbox/simulate-paid/{order_id}")
async def sandbox_paid(merchant: str, order_id: str, req: Request):
    """SANDBOX ONLY. Invoices of the YooKassa test shop cannot be paid, so the owner can inject a
    labelled payment.succeeded event. It goes through the same event gateway -> state machine -> ledger
    path as a real get_invoice poll and is marked source="sandbox" in events, ledger and audit."""
    try:
        b = await req.json()
    except Exception:
        b = {}
    owner = _owner(req, b)
    k = kit(merchant)
    o = k.c.store.get_order(order_id)
    if not o:
        raise HTTPException(404, "unknown order")
    if o["status"] != "awaiting_payment":
        raise HTTPException(409, f"order is {o['status']}, expected awaiting_payment")
    k.c.store.audit(owner, "sandbox.simulate_paid", {"order_id": order_id, "invoice_id": o.get("invoice_id")})
    k.c.events.simulate_paid(o)
    k.autopilot.tick(budget_s=TICK_BUDGET_S)
    return {"ok": True, "sandbox": True, "order": k.c._public(k.c.store.get_order(order_id))}


@app.post("/api/{merchant}/webhooks/yookassa")
async def webhook(merchant: str, req: Request):
    """YooKassa HTTP notifications. Source IP must be in YooKassa's published ranges (set
    SAFEPAY_WEBHOOK_ANY_IP=1 only for local testing); the object is re-fetched through MCP."""
    k = kit(merchant)
    ip = (req.headers.get("x-real-ip") or req.headers.get("x-forwarded-for") or
          (req.client.host if req.client else "")).split(",")[0].strip()
    if not (os.environ.get("SAFEPAY_WEBHOOK_ANY_IP") == "1" or k.c.events.ip_allowed(ip)):
        k.c.store.audit("guard", "webhook.rejected_ip", {"ip": ip[:45]})
        raise HTTPException(403, "source not allowed")
    try:
        return k.c.events.handle_webhook(await req.json())
    except Exception as e:  # YooKassa retries on non-2xx; a broken body must not loop forever
        return JSONResponse({"accepted": False, "reason": type(e).__name__}, status_code=200)


# --- merchant onboarding (#11) ------------------------------------------------------
def _admin(req: Request) -> bool:
    from .mcp_server import parse_tokens
    import hmac
    auth = req.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return False
    tok = auth[7:].strip()
    return any(hmac.compare_digest(k, tok) and role == "owner" for k, (role, _s) in parse_tokens().items())


@app.post("/api/onboarding/draft")
async def onboarding_draft(req: Request):
    """Plain-language description of the business -> config proposal (nothing is created)."""
    _rate_limit(req)
    from .onboarding import draft_from_description
    b = await req.json()
    llm = next((k.llm for k in _kits.values() if getattr(k, "llm", None)), None)
    if llm is None and _llm_configured():
        from .llm import LLM
        llm = LLM()
    return draft_from_description(str(b.get("description", "")), llm)


@app.post("/api/onboarding/validate")
async def onboarding_validate(req: Request):
    from .onboarding import OnboardingError, normalise, parse_config
    b = await req.json()
    try:
        cfg = normalise(parse_config(b), sandbox=not _admin(req))
    except OnboardingError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    return {"ok": True, "config": cfg}


@app.post("/api/onboarding/merchants")
async def onboarding_create(req: Request):
    """Connect a business: {slug, config | yaml}. Admin token -> live merchant; public demo -> sandbox."""
    _rate_limit(req)
    from .onboarding import OnboardingError, parse_config
    b = await req.json()
    admin = _admin(req)
    if not admin and not public_demo():
        raise HTTPException(401, "owner token required")
    try:
        rec = registry().add(str(b.get("slug", "")), parse_config(b), sandbox=not admin,
                             by="admin" if admin else "public_demo", taken=set(merchant_ids()))
    except OnboardingError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    k = kit(rec["slug"])
    return {"ok": True, "slug": rec["slug"], "sandbox": rec["sandbox"], "name": k.c.cfg.name,
            "mandate_id": k.mandate_id, "console": f"/?m={rec['slug']}",
            "mcp": f"/mcp/{rec['slug']}", "acp": f"/acp/v1/{rec['slug']}/checkout_sessions"}


@app.get("/api/onboarding/merchants")
def onboarding_list():
    return {"items": [{k: v[k] for k in ("slug", "sandbox", "created_at")} | {"name": v["config"]["merchant"]["name"]}
                      for v in registry().all().values()]}


# --- open agentic checkout API (#6) ------------------------------------------------
def _acp_response(req: Request, code: int, body: dict) -> JSONResponse:
    from .acp import API_VERSION
    h = {"API-Version": API_VERSION}
    if req.headers.get("request-id"):
        h["Request-Id"] = req.headers["request-id"][:128]
    return JSONResponse(body, status_code=code, headers=h)


async def _acp(req: Request, merchant: str, action, mutate: bool = True):
    from .acp import AcpError, AcpService, authenticate, idempotent
    k = kit(merchant)
    raw = await req.body() if mutate else b""
    try:
        agent = authenticate(k.c, req.method, req.url.path, req.headers, raw)
        body = json.loads(raw or b"{}") if mutate else {}
        if not isinstance(body, dict):
            raise AcpError(400, "invalid_body", "JSON object expected")
        svc = AcpService(k.c, k.mandate_id)
        if not mutate:
            return _acp_response(req, 200, action(svc, agent, body))
        code, out = idempotent(k.c.store, merchant, agent, req.headers.get("idempotency-key"), raw,
                               lambda: action(svc, agent, body))
        return _acp_response(req, code, out)
    except AcpError as e:
        return _acp_response(req, e.status, {"messages": [e.as_dict()]})
    except json.JSONDecodeError:
        return _acp_response(req, 400, {"messages": [{"type": "error", "code": "invalid_json",
                                                      "message": "body is not JSON"}]})


@app.post("/acp/v1/{merchant}/checkout_sessions", tags=["agentic checkout"])
async def acp_create(merchant: str, req: Request):
    """Create a checkout session: {"items": [{"id": "sku", "quantity": 1}], "buyer": {"email": ...}}"""
    return await _acp(req, merchant, lambda s, a, b: s.create(a, b, req.headers.get("idempotency-key", "")))


@app.get("/acp/v1/{merchant}/checkout_sessions/{session_id}", tags=["agentic checkout"])
async def acp_get(merchant: str, session_id: str, req: Request):
    return await _acp(req, merchant, lambda s, a, b: s.get(a, session_id), mutate=False)


@app.post("/acp/v1/{merchant}/checkout_sessions/{session_id}", tags=["agentic checkout"])
async def acp_update(merchant: str, session_id: str, req: Request):
    return await _acp(req, merchant, lambda s, a, b: s.update(a, session_id, b))


@app.post("/acp/v1/{merchant}/checkout_sessions/{session_id}/complete", tags=["agentic checkout"])
async def acp_complete(merchant: str, session_id: str, req: Request):
    """Issue the payment object: {"payment_data": {"method": "invoice"|"card"}, "buyer": {"email": ...}}"""
    return await _acp(req, merchant, lambda s, a, b: s.complete(a, session_id, b))


@app.post("/acp/v1/{merchant}/checkout_sessions/{session_id}/cancel", tags=["agentic checkout"])
async def acp_cancel(merchant: str, session_id: str, req: Request):
    return await _acp(req, merchant, lambda s, a, b: s.cancel(a, session_id))


# --- analytics (#8) -------------------------------------------------------------
@app.get("/api/{merchant}/analytics")
def analytics_catalog(merchant: str):
    from .analytics import Analytics
    return {"templates": {n: {"description": d[0], "params": list(d[1])} for n, d in Analytics.TEMPLATES.items()}}


@app.get("/api/{merchant}/analytics/{name}")
def analytics_run(merchant: str, name: str, req: Request):
    try:
        return kit(merchant).analytics.run(name, dict(req.query_params))
    except ValueError as e:
        raise HTTPException(404, str(e)) from None


@app.post("/api/{merchant}/analytics/ask")
async def analytics_ask(merchant: str, req: Request):
    _rate_limit(req)
    b = await req.json()
    _owner(req, b)
    return kit(merchant).analyst.ask(str(b.get("question", "")))


# --- customer mandate wallet (#10) --------------------------------------------------
@app.get("/wallet")
def wallet_page():
    return FileResponse(ROOT / "safepay" / "static" / "wallet.html")


def _wallet_call(fn):
    from .wallet import WalletError
    try:
        return fn()
    except WalletError as e:
        raise HTTPException(400, str(e)) from None
    except (KeyError, TypeError) as e:
        raise HTTPException(400, f"missing field: {e}") from None


@app.get("/api/{merchant}/orders/{order_id}")
def order_public(merchant: str, order_id: str):
    k = kit(merchant)
    o = k.c.store.get_order(order_id)
    if not o:
        raise HTTPException(404, "order not found")
    return {**k.c._public(o), "cart_hash": o["cart_hash"], "merchant_id": k.c.cfg.merchant_id}


@app.get("/api/{merchant}/wallet/{customer}")
def wallet_state(merchant: str, customer: str):
    w = kit(merchant).c.wallet
    return {"merchant_id": kit(merchant).c.cfg.merchant_id, "enrolled": w.enrolled(customer),
            "keys": w.keys(customer, active_only=False), "mandates": w.mandates(customer)}


@app.post("/api/{merchant}/wallet/enroll")
async def wallet_enroll(merchant: str, req: Request):
    _rate_limit(req)
    b = await req.json()
    w = kit(merchant).c.wallet
    return _wallet_call(lambda: w.enroll(str(b["customer"])[:64], str(b["public_key"]), str(b.get("label", "")),
                                         b.get("cosign")))


@app.post("/api/{merchant}/wallet/mandates")
async def wallet_mandate(merchant: str, req: Request):
    b = await req.json()
    w = kit(merchant).c.wallet
    return _wallet_call(lambda: w.submit_mandate(str(b["customer"])[:64], str(b["kid"]), dict(b["mandate"]),
                                                 str(b["sig"])))


@app.post("/api/{merchant}/wallet/confirm")
async def wallet_confirm(merchant: str, req: Request):
    b = await req.json()
    k = kit(merchant)
    out = _wallet_call(lambda: k.c.wallet.confirm_order(str(b["customer"])[:64], str(b["kid"]),
                                                        str(b["order_id"]), str(b["sig"])))
    return {**out, "checkout": k.c.complete_checkout(str(b["order_id"])).as_dict()}


@app.post("/api/{merchant}/wallet/revoke")
async def wallet_revoke(merchant: str, req: Request):
    b = await req.json()
    w = kit(merchant).c.wallet
    return _wallet_call(lambda: w.revoke(str(b["customer"])[:64], str(b["kid"]), str(b["target"]), str(b["sig"])))


# --- daily owner briefing (#14) ------------------------------------------------------
@app.get("/api/{merchant}/briefing")
def briefing(merchant: str, refresh: int = 0, llm: int = 0):
    k = kit(merchant)
    if refresh or not k.briefing.latest():
        return k.briefing.build(use_llm=bool(llm))
    return k.briefing.latest()


# --- marketplace payouts (#9) ------------------------------------------------------
@app.get("/api/{merchant}/payouts")
def payouts_state(merchant: str):
    k = kit(merchant)
    if not k.payouts.enabled:
        raise HTTPException(404, "not a marketplace")
    return {"sellers": list(k.payouts.balances().values()), "payouts": k.payouts.history()}


@app.post("/api/{merchant}/payouts")
async def payouts_propose(merchant: str, req: Request):
    b = await req.json()
    owner = _owner(req, b)
    k = kit(merchant)
    if not k.payouts.enabled:
        raise HTTPException(404, "not a marketplace")
    return k.payouts.propose(str(b.get("seller", "")), b.get("amount"), requested_by=owner)


# --- disputes (#7) ---------------------------------------------------------------
@app.get("/api/{merchant}/disputes")
def disputes_list(merchant: str):
    return {"items": kit(merchant).disputes.all()}


@app.post("/api/{merchant}/disputes")
async def disputes_open(merchant: str, req: Request):
    b = await req.json()
    owner = _owner(req, b)
    try:
        return kit(merchant).disputes.open(str(b.get("order_id", "")), str(b.get("reason", "other")),
                                           source=owner, note=str(b.get("note", "")))
    except ValueError as e:
        raise HTTPException(404, str(e)) from None


@app.post("/api/{merchant}/sandbox/dispute")
async def sandbox_dispute(merchant: str, req: Request):
    """SANDBOX ONLY: a bank opens a chargeback on an order (no such MCP event exists in the test shop)."""
    b = await req.json()
    try:
        return kit(merchant).disputes.open(str(b.get("order_id", "")), str(b.get("reason", "fraud")),
                                           source="bank", note="sandbox chargeback event")
    except ValueError as e:
        raise HTTPException(404, str(e)) from None


@app.post("/api/{merchant}/disputes/{case_id}/respond")
async def disputes_respond(merchant: str, case_id: str, req: Request):
    try:
        b = await req.json()
    except Exception:
        b = {}
    _owner(req, b)
    try:
        return kit(merchant).disputes.respond(case_id)
    except ValueError as e:
        raise HTTPException(404, str(e)) from None


@app.get("/api/{merchant}/disputes/{case_id}/export")
def disputes_export(merchant: str, case_id: str, format: str = "md"):
    d = kit(merchant).disputes
    if not d.get(case_id):
        raise HTTPException(404, "dispute not found")
    if format == "json":
        return d.evidence(case_id)
    return Response(d.export_markdown(case_id), media_type="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{case_id}.md"'})


@app.get("/api/{merchant}/dunning")
def dunning_explain(merchant: str):
    """Why each unpaid order gets (or does not get) a reminder right now: rules checked, decision, past touches."""
    import datetime as dt
    from .ab import arm_for, config as ab_config, report as ab_report
    from .dunning import SmartDunning
    k = kit(merchant)
    sd = SmartDunning(k.c)
    abc = ab_config(k.c.cfg)
    now = dt.datetime.now(dt.UTC)
    items = []
    for o in k.c.store.orders():
        if o["status"] != "awaiting_payment":
            continue
        arm = None
        if abc["enabled"]:
            got = (o.get("extra") or {}).get("ab") or {}
            arm = got.get("arm") or arm_for(o["order_id"], abc["experiment"], abc["control_share"])
        if arm == "fixed":
            sched = k.c.cfg.reminder_after_minutes
            n = int(o["reminders_sent"])
            nowd = {"action": "wait" if n < len(sched) else "stop", "channel": "chat", "channel_why": "",
                    "why": [f"контрольная ветка A/B: фиксированное расписание +{' / +'.join(str(x) for x in sched)} мин, "
                            "без тихих часов и привычек клиента"], "rules": [], "next_check": None}
        else:
            nowd = sd.decide(o, now, k.autopilot.time_scale, dry=True).as_dict()
        items.append({"order_id": o["order_id"], "customer": o["customer"], "amount": o["amount"],
                      "reminders_sent": o["reminders_sent"], "now": nowd, "arm": arm,
                      "history": (o.get("extra") or {}).get("dunning", [])})
    return {"time_scale": k.autopilot.time_scale, "quiet_hours": list(sd.quiet), "channels": sd.channels,
            "items": items[-15:], "ab": ab_report(k.c.store, k.c.cfg) if abc["enabled"] else None}


@app.get("/api/{merchant}/mcp-server")
def mcp_server_card(merchant: str):
    """What any MCP client sees at /mcp/{merchant}: tools per role with annotations (read-only view)."""
    from .agent import TOOL_ANNOTATIONS
    from .mcp_server import PROMPTS, resource_list, tool_list
    k = kit(merchant)
    hidden = sorted(k for k, v in TOOL_ANNOTATIONS.items() if v.get("human_only") or v.get("destructiveHint"))
    return {"endpoint": f"/mcp/{merchant}", "transport": "Streamable HTTP, JSON-RPC 2.0",
            "auth": {"customer": "без токена (анонимная сессия)", "owner": "Authorization: Bearer <токен из SAFEPAY_MCP_TOKENS>"},
            "roles": {r: [{"name": t["name"], "annotations": t["annotations"], "description": t["description"][:120]}
                          for t in tool_list(r)] for r in ("customer", "owner")},
            "human_only": hidden,   # exist only as owner clicks in the approval gateway, never as tools
            "prompts": {r: [{"name": p["name"], "description": p["description"],
                             "arguments": [a["name"] for a in p["arguments"]]}
                            for p in PROMPTS.values() if r in p["roles"]] for r in ("customer", "owner")},
            "resources": {r: [x["uri"] for x in resource_list(k, r)] for r in ("customer", "owner")},
            "upstream": "MCP ЮKassa (mcp.yookassa.ru) — вызывается только кодом runtime, не напрямую клиентом"}


@app.get("/api/{merchant}/risk")
def risk_overview(merchant: str):
    from .agent import risk_state
    return risk_state(kit(merchant).c)


@app.get("/api/{merchant}/risk/{order_id}")
def risk_explain(merchant: str, order_id: str, explain: int = 0):
    k = kit(merchant)
    if not k.c.store.get_order(order_id):
        raise HTTPException(404, "order not found")
    if explain:
        return k.c.risk.explain(order_id)
    o = k.c.store.get_order(order_id)
    return (o.get("extra") or {}).get("risk") or k.c.risk.score(o).as_dict()


@app.post("/api/{merchant}/subscriptions")
async def subscribe(merchant: str, req: Request):
    b = await req.json()
    k = kit(merchant)
    # without recorded consent this only returns the exact terms (needs_consent); nothing is charged
    return k.billing.subscribe(str(b.get("customer") or "guest")[:64], b.get("plan_id", ""), b.get("email"),
                               mandate_id=k.mandate_id).as_dict()


@app.get("/consent")
def consent_page():
    return FileResponse(ROOT / "safepay" / "static" / "consent.html")


@app.get("/api/{merchant}/consent/{offer_id}")
def consent_get(merchant: str, offer_id: str):
    """The exact text frozen when the terms were offered (never re-rendered)."""
    off = kit(merchant).billing.get_offer(offer_id)
    if not off:
        raise HTTPException(404, "offer not found")
    return {x: off[x] for x in ("id", "customer", "plan_id", "terms", "text", "hash", "shown_at", "expires_at",
                                "status")} | {"subscription": off.get("subscription"), "prototype": True}


@app.post("/api/{merchant}/consent/{offer_id}")
async def consent_accept(merchant: str, offer_id: str, req: Request):
    _rate_limit(req)
    b = await req.json()
    k = kit(merchant)
    off = k.billing.get_offer(offer_id)
    if not off:
        raise HTTPException(404, "offer not found")
    r = k.billing.accept_offer(offer_id, off["customer"], str(b.get("hash", "")), b.get("accepted") is True,
                               channel="consent_page", mandate_id=k.mandate_id)
    return r.as_dict()


@app.post("/api/{merchant}/subscriptions/{sub_id}/cancel")
async def subscription_cancel(merchant: str, sub_id: str, req: Request):
    """Customer cancels their own subscription (or the owner does); the store rule is revoked."""
    try:
        b = await req.json()
    except Exception:
        b = {}
    k = kit(merchant)
    sub = k.billing.get(sub_id)
    if not sub:
        raise HTTPException(404, "subscription not found")
    if b.get("by") == "owner":
        actor = _owner(req, b)
    else:
        actor = str(b.get("customer") or "")
        if actor != sub["customer"]:
            raise HTTPException(403, "only the subscriber or the owner can cancel")
    return k.billing.cancel(sub_id, actor).as_dict()


@app.post("/api/{merchant}/sandbox/billing")
async def sandbox_billing(merchant: str, req: Request):
    """SANDBOX ONLY: run recurring billing as if `days` had passed; optionally make the next
    charge of every active subscription decline with a given reason (smart-retry demo)."""
    import datetime as dt
    try:
        b = await req.json()
    except Exception:
        b = {}
    owner = _owner(req, b)
    k = kit(merchant)
    from .approvals import rest_api
    mode, api = rest_api(k.c.store)
    if b.get("decline") and mode == "mock":
        for sub in k.billing.all():
            if sub.get("payment_method_id") and sub["status"] in ("active", "past_due"):
                api.mock_transport.decline(sub["payment_method_id"], 1, str(b["decline"])[:40])
    real = dt.datetime.now(dt.UTC)
    if str(b.get("days", "next")) == "next":      # jump to the earliest due charge (repeatable demo clicks)
        due = [dt.datetime.fromisoformat(s["next_charge_at"].replace("Z", "+00:00")) for s in k.billing.all()
               if s["status"] in ("active", "past_due") and s.get("next_charge_at")]
        now = max(real, min(due) + dt.timedelta(minutes=1)) if due else real + dt.timedelta(days=31)
        days = round((now - real).total_seconds() / 86400, 1)
    else:
        days = max(0, min(int(b.get("days", 0)), 400))
        now = real + dt.timedelta(days=days)
    k.c.store.audit(owner, "sandbox.billing", {"days": days, "decline": b.get("decline")})
    return {"sandbox": True, "as_of": now.isoformat()[:19], **k.billing.tick(now), **k.billing.stats()}


@app.post("/api/{merchant}/orders/{order_id}/resolve")
async def resolve(merchant: str, order_id: str, req: Request):
    """Owner resolves an order stuck in `unknown`: attach the invoice id seen in the dashboard, or retry."""
    b = await req.json()
    owner = _owner(req, b)
    return kit(merchant).c.resolve_unknown(order_id, b.get("invoice_id") or None, owner).as_dict()


@app.post("/api/{merchant}/demo/pay/{order_id}")
def demo_pay(merchant: str, order_id: str):
    """Offline mode only: simulate the customer paying the invoice."""
    k = kit(merchant)
    if k.live:
        raise HTTPException(400, "live mode: pay on the YooKassa page with a test card")
    o = k.c.store.get_order(order_id)
    if not o or not o.get("invoice_id"):
        raise HTTPException(404, "no invoice")
    k.c.mcp.pay_invoice(o["invoice_id"])
    return k.c.refresh_status(order_id).as_dict()


@app.get("/x402/{merchant}/{sku}")
def x402_resource(merchant: str, sku: str, req: Request):
    """Pay-per-request resource: Ed25519-signed agent -> HTTP 402 with a YooKassa invoice until paid."""
    from .x402 import requirements, settle, verify_agent
    k = kit(merchant)
    item = k.c.cfg.item(sku)
    if not item:
        raise HTTPException(404, "unknown sku")
    chk = verify_agent(k.c, "GET", req.url.path, req.headers)
    if not chk.ok:
        return JSONResponse({"error": chk.error}, status_code=401)
    client = chk.agent or "anon"
    pay = req.headers.get("x-payment")
    if pay:
        ok, body = settle(k.c, client, sku, pay)
        if ok:
            return JSONResponse({"resource": {"sku": sku, "title": item.title,
                                              "access": f"Доступ к «{item.title}» открыт"}},
                                headers={"X-PAYMENT-RESPONSE": json.dumps(body, ensure_ascii=True)})
        return JSONResponse(body, status_code=402)
    return JSONResponse(requirements(k.c, client, sku, k.mandate_id), status_code=402)


@app.post("/mcp/{merchant}")
async def mcp_endpoint(merchant: str, req: Request):
    """SafePay MCP server (Streamable HTTP, JSON responses). Role comes from the bearer token."""
    from .mcp_server import handle, resolve_role
    _rate_limit(req)
    k = kit(merchant)
    ra = resolve_role(req.headers.get("authorization"), req.headers.get("mcp-session-id") or
                      (req.client.host if req.client else None))
    if ra is None:
        raise HTTPException(401, "invalid token")
    role, actor = ra
    body = await req.json()
    msgs = body if isinstance(body, list) else [body]
    out = [r for r in (handle(k, role, actor, m) for m in msgs) if r is not None]
    if not out:
        return Response(status_code=202)
    import uuid
    headers = {"mcp-session-id": req.headers.get("mcp-session-id") or uuid.uuid4().hex}
    return JSONResponse(out if isinstance(body, list) else out[0], headers=headers)


@app.get("/mcp/{merchant}")
def mcp_get(merchant: str):
    """No server-initiated stream: this server answers with JSON only."""
    return Response(status_code=405, headers={"allow": "POST"})


@app.get("/api/mcp/tools")
def mcp_tools():
    k = kit(next(iter(MERCHANTS)))
    return [{"name": t["name"], "description": t.get("description", "")} for t in k.c.mcp.list_tools()]


@app.get("/api/metrics")
def metrics():
    p = ROOT / "eval" / "metrics.json"
    return JSONResponse(json.loads(p.read_text()) if p.exists() else {})


@app.get("/healthz")
def health():
    """Liveness + MCP contract verdict per merchant (cached, re-checked hourly)."""
    out = {}
    for mid in MERCHANTS:   # file-configured merchants; onboarded sandboxes use the fake MCP
        try:
            st = kit(mid).c.contract.state()
            out[mid] = {"status": st.get("status"), "checked_at": st.get("checked_at"),
                        "problems": {k: v["problems"] for k, v in (st.get("tools") or {}).items() if v["problems"]}}
        except Exception as e:
            out[mid] = {"status": "error", "error": type(e).__name__}
    return {"ok": True, "mcp_contract": out, "public_demo": public_demo()}


# --- owner notifications (messenger simulation) with one-tap signed decisions ---------------------------
def _notifier(merchant: str):
    from .notify import Notifier
    return Notifier(kit(merchant).c)


@app.get("/api/{merchant}/notifications")
def notifications(merchant: str):
    from .notify import TTL_S
    return {"channel": "симуляция мессенджера владельца: наружу ничего не отправляется",
            "link_ttl_s": TTL_S, "items": _notifier(merchant).feed()}


_LINK_PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Решение владельца</title><style>body{{font:15px system-ui;max-width:420px;margin:30px auto;padding:0 14px}}
.card{{border:1px solid #ddd;border-radius:10px;padding:14px}}button{{font:inherit;padding:10px 16px;border-radius:8px;
border:0;background:{color};color:#fff;width:100%;margin-top:10px}}.mute{{color:#777;font-size:12px}}</style>
<div class="card"><b>{title}</b><p>{body}</p>{form}<p class="mute">{note}</p></div></html>"""


def _esc(x) -> str:
    import html
    return html.escape(str(x if x is not None else ""))


@app.get("/n/{merchant}/{aid}")
def link_page(merchant: str, aid: str, d: str = "", exp: str = "", sig: str = ""):
    """GET never decides (messenger link previews must not approve). It shows the exact effect and a button."""
    from fastapi.responses import HTMLResponse
    n = _notifier(merchant)
    ok, why, ap = n.check(aid, d, exp, sig)
    verb = "Одобрить" if d == "approve" else "Отклонить"
    if not ok:
        return HTMLResponse(_LINK_PAGE.format(color="#999", title="Ссылка не сработала", body=_esc(why), form="",
                                              note="Решение не принято. Откройте консоль владельца."), status_code=403)
    body = (f"{verb} <b>{_esc(ap['kind'])}</b> на <b>{_esc(ap['amount'])} ₽</b> по заказу {_esc(ap['order_id'])}.<br>"
            f"Причина: {_esc(ap.get('reason'))}<br>Рекомендация агента: {_esc(ap.get('recommendation'))}")
    form = (f'<form method="post"><input type="hidden" name="d" value="{_esc(d)}"><input type="hidden" name="exp" '
            f'value="{_esc(exp)}"><input type="hidden" name="sig" value="{_esc(sig)}"><button>{verb} — {_esc(ap["amount"])} ₽'
            '</button></form>')
    return HTMLResponse(_LINK_PAGE.format(color="#1a7f37" if d == "approve" else "#b42318", title="Решение владельца",
                                          body=body, form=form, note="Ссылка одноразовая, действует 15 минут и только "
                                          "на эту сумму и состав. Деньги двигает approval gateway."))


@app.post("/n/{merchant}/{aid}")
async def link_decide(merchant: str, aid: str, req: Request):
    from fastapi.responses import HTMLResponse
    from urllib.parse import parse_qs
    raw = (await req.body()).decode()
    f = {k: v[0] for k, v in parse_qs(raw).items()} if "=" in raw and not raw.startswith("{") else json.loads(raw or "{}")
    k = kit(merchant)
    out = _notifier(merchant).decide(k.refunds, aid, f.get("d", ""), f.get("exp", ""), f.get("sig", ""))
    if "application/json" in (req.headers.get("accept") or ""):
        return JSONResponse(out, status_code=200 if out.get("ok") else 403)
    good = bool(out.get("ok"))
    return HTMLResponse(_LINK_PAGE.format(color="#1a7f37", title="Готово" if good else "Не применено",
                                          body=_esc(out.get("message") or out.get("status")), form="",
                                          note=f"статус: {_esc(out.get('status'))}"), status_code=200 if good else 403)


@app.get("/api/{merchant}/proactive")
def proactive(merchant: str):
    """What the agent did on its own (journal) and what it would do on the next pass (dry run, nothing sent)."""
    from .proactive import Proactive
    k = kit(merchant)
    p = Proactive(k.c, now=k.autopilot.now, time_scale=k.autopilot.time_scale, mandate_id=k.mandate_id)
    journal = []
    for r in k.c.store.audit_log(400):
        if r["action"] == "proactive.action":
            d = json.loads(r["data"]) if isinstance(r["data"], str) else r["data"]
            journal.append({"ts": r["ts"], **d})
    return {"bounds": {"cart_after_min": p.cart_after, "winback_after_min": p.winback_after,
                       "per_customer_window_min": p.cap_window, "max_actions_per_pass": p.max_per_pass,
                       "time_scale": p.scale, "mandate_low_share": str(p.budget_low)},
            "never": ["не выставляет счёт без слова клиента", "не даёт скидок", "не двигает деньги",
                      "не выдаёт мандаты — только предлагает владельцу"],
            "next_pass": p.run(dry=True), "journal": journal[:30]}



@app.post("/acp/v1/{merchant}/negotiations", tags=["agentic checkout"])
async def acp_negotiate(merchant: str, req: Request):
    """Agent-to-agent price negotiation within the owner's policy. Accepted -> signed quote; pass it as
    "quote" to POST /checkout_sessions."""
    from .acp import negotiate
    return await _acp(req, merchant, lambda s, a, b: negotiate(s.c, a, b))


@app.get("/api/{merchant}/negotiations")
def negotiations(merchant: str):
    from .negotiation import Negotiator
    n = Negotiator(kit(merchant).c)
    return {"policy": n.policy(), "policy_hash": n.policy_hash(), "sessions": n.sessions()}


@app.get("/api/{merchant}/usage")
def usage(merchant: str):
    """Usage billing: meters, open periods (used / billable / amount) and closed periods with their invoice."""
    from .metering import Metering
    return Metering(kit(merchant).c).overview()


@app.post("/api/{merchant}/usage")
async def usage_record(merchant: str, req: Request):
    """A usage event from the business's own system (check-in, LMS), idempotent by event_id. Owner only."""
    from .commerce import CheckoutError
    from .metering import Metering
    body = await req.json()
    _owner(req, body)
    try:
        return Metering(kit(merchant).c).record(str(body.get("customer", "")), str(body.get("meter", "")),
                                                int(body.get("units", 1)), str(body.get("event_id", "")),
                                                str(body.get("note", "")))
    except (CheckoutError, ValueError) as e:
        raise HTTPException(400, str(e)) from None


@app.post("/api/{merchant}/usage/{customer}/close")
async def usage_close(merchant: str, customer: str, req: Request):
    """Close the current period: billable units -> one invoice via MCP create_invoice (or owner approval)."""
    from .commerce import CheckoutError
    from .metering import Metering
    body = await req.json() if (await req.body()) else {}
    _owner(req, body)
    k = kit(merchant)
    try:
        return Metering(k.c).close(customer, str(body.get("meter", "")), k.mandate_id, actor="owner").as_dict()
    except CheckoutError as e:
        raise HTTPException(400, str(e)) from None


@app.get("/api/{merchant}/agents")
def agents(merchant: str):
    """Know Your Agent: buyer agents this business knows, with reputation across every business on the runtime."""
    k = kit(merchant)
    r = _kya()
    return {"agents": r.overview(k.c), "velocity_per_min": r.velocity, "quarantine_after": r.quarantine_after,
            "businesses_on_runtime": merchant_ids()[:20]}


@app.post("/api/{merchant}/agents/register")
async def agent_register(merchant: str, req: Request):
    """Owner allowlists a buyer agent's Ed25519 public key: {"kid": "...", "pub": "<base64url>"}. Owner only."""
    from .x402 import register_agent
    body = await req.json()
    _owner(req, body)
    try:
        return register_agent(kit(merchant).c, str(body.get("kid", "")), str(body.get("pub", "")))
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@app.post("/api/{merchant}/agents/{fp}/block")
async def agent_block(merchant: str, fp: str, req: Request):
    """Owner blocks (or unblocks: {"blocked": false}) an agent key at this business. Owner only."""
    body = await req.json() if (await req.body()) else {}
    _owner(req, body)
    k = kit(merchant)
    rep = _kya().block(k.c.cfg.merchant_id, fp[:16], bool(body.get("blocked", True)))
    k.c.store.audit("owner", "kya.block" if body.get("blocked", True) else "kya.unblock", {"fp": fp[:16]})
    return rep


def _qr_response(order):
    from .qr import QRRefused, payable, svg
    try:
        url = payable(order)
    except QRRefused as e:
        raise HTTPException(e.status, e.why) from None
    return Response(svg(url), media_type="image/svg+xml", headers={"cache-control": "no-store"})


@app.get("/api/{merchant}/orders/{order_id}/qr.svg")
def order_qr(merchant: str, order_id: str):
    """QR of this order's YooKassa payment link (only while it awaits payment)."""
    return _qr_response(kit(merchant).c.store.get_order(order_id))


@app.get("/api/{merchant}/qr.svg")
def link_qr(merchant: str, url: str = ""):
    """QR for a payment link shown in the chat: drawn only if the URL is the link of an order of this business."""
    from .qr import order_for_url
    return _qr_response(order_for_url(kit(merchant).c.store, url))


@app.get("/pay/{merchant}/{order_id}")
def pay_page(merchant: str, order_id: str):
    """Printable / reception-screen page: what is being paid, amount, QR and the same link as a button."""
    from fastapi.responses import HTMLResponse
    from .commerce import _msk
    from .qr import QRRefused, payable, svg
    k = kit(merchant)
    o = k.c.store.get_order(order_id)
    try:
        url = payable(o)
        body = (f"<div>{svg(url, 6)}</div><p><a href='{_esc(url)}'><button>Оплатить {_esc(o['amount'])} ₽ в ЮKassa"
                f"</button></a></p><p class='m'>Наведите камеру телефона. Ссылка действует до "
                f"{_esc(_msk(o.get('expires_at') or '') or '—')}. QR ведёт только в ЮKassa.</p>")
    except QRRefused as e:
        body = f"<p><b>{_esc(e.why)}</b></p>"
    items = "".join(f"<li>{_esc(i['title'])} × {i['qty']} — {_esc(i['price'])} ₽</li>" for i in (o or {}).get("cart") or [])
    html = (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'><title>Оплата</title>"
            f"<style>body{{font-family:system-ui;max-width:420px;margin:24px auto;text-align:center}}"
            f"ul{{text-align:left}}.m{{color:#666;font-size:13px}}button{{font-size:16px;padding:10px 18px;"
            f"border:0;border-radius:8px;background:#111;color:#fff}}svg{{width:260px;height:260px}}</style>"
            f"<h2>{_esc(k.c.cfg.name)}</h2><p class='m'>заказ {_esc(order_id)}</p><ul>{items}</ul>"
            f"<h3>{_esc((o or {}).get('amount', ''))} ₽</h3>{body}")
    return HTMLResponse(html, status_code=200 if o else 404)


@app.get("/api/{merchant}/limits")
def limits(merchant: str):
    """Daily cap and today's exposure (paid + still payable invoices)."""
    return kit(merchant).c.limits()


@app.post("/api/{merchant}/demo/release-unpaid")
async def demo_release_unpaid(merchant: str, req: Request):
    """Demo only (SAFEPAY_PUBLIC_DEMO=1, owner action): test-shop invoices can never be paid, so rehearsals pile up
    'awaiting' invoices against the daily cap. The owner releases them from the cap; status, ledger and audit are kept,
    and a late payment event is still processed normally. Not available outside the public demo."""
    if not public_demo():
        raise HTTPException(403, "only in the public demo (test shop)")
    body = await req.json() if (await req.body()) else {}
    _owner(req, body)
    k = kit(merchant)
    n, amount = 0, 0.0
    for o in k.c.store.orders(status="awaiting_payment"):
        ex = o.get("extra") or {}
        if ex.get("cap_released"):
            continue
        k.c.store.update_order(o["order_id"], extra={**ex, "cap_released": True})
        n += 1
        amount += float(o["amount"])
    k.c.store.audit("owner", "demo.cap_released", {"orders": n, "amount": f"{amount:.2f}"})
    return {"ok": True, "released": n, "amount": f"{amount:.2f}", **k.c.limits()}


# Customer names the automation generates: rehearsals (maria<ts>, cart<ts>, stud<ts>, liar<ts>, sub<ts>,
# corp-reh<ts>), e2e runs (e2e-*, demo:e2e-*, corp-e2e*), agent traffic (acp:*, x402:*), demo plumbing (demo:*).
# The live demo narrative uses plain names (maria, test) — they never match.
TEST_TRAFFIC_RE = r"^(demo:|e2e|acp:|x402:|probe|(cart|corp-reh|corp-e2e|liar|stud|sub|maria)\d)"


@app.post("/api/{merchant}/demo/archive-test-traffic")
async def demo_archive_test_traffic(merchant: str, req: Request):
    """Demo only (SAFEPAY_PUBLIC_DEMO=1, owner action): hide rehearsal/eval orders from the console so it tells
    the demo story instead of test traffic. Non-destructive and reversible: orders stay in the store and feed
    ledger, analytics and audit as before — the console simply doesn't list rows flagged extra.archived unless
    asked. Not available outside the public demo."""
    import re
    if not public_demo():
        raise HTTPException(403, "only in the public demo")
    body = await req.json() if (await req.body()) else {}
    _owner(req, body)
    rx = re.compile(str(body.get("pattern") or TEST_TRAFFIC_RE))
    unarchive = bool(body.get("unarchive"))
    k = kit(merchant)
    n = 0
    for o in k.c.store.orders():
        if not rx.search(o.get("customer") or ""):
            continue
        ex = o.get("extra") or {}
        if bool(ex.get("archived")) == (not unarchive):
            continue
        k.c.store.update_order(o["order_id"], extra={**ex, "archived": not unarchive})
        n += 1
    k.c.store.audit("owner", "demo.test_traffic_unarchived" if unarchive else "demo.test_traffic_archived",
                    {"orders": n, "pattern": rx.pattern})
    return {"ok": True, "unarchived" if unarchive else "archived": n}
