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
from fastapi.responses import FileResponse, JSONResponse

from .runtime import build_kit

ROOT = pathlib.Path(__file__).resolve().parents[1]
_ORDER = ["yoga_studio", "online_school"]
MERCHANTS = {p.stem: p for p in sorted((ROOT / "merchants").glob("*.yaml"),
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


def kit(merchant: str):
    if merchant not in MERCHANTS:
        raise HTTPException(404, "unknown merchant")
    with _lock:
        if merchant not in _kits:
            _kits[merchant] = build_kit(str(MERCHANTS[merchant]))
        return _kits[merchant]


def _owner(req: Request, body: dict) -> str:
    pin = os.environ.get("SAFEPAY_OWNER_PIN")
    if pin and body.get("pin") != pin and req.headers.get("x-owner-pin") != pin:
        raise HTTPException(403, "owner PIN required")
    return "owner"


@app.get("/")
def index():
    return FileResponse(ROOT / "safepay" / "static" / "index.html")


@app.get("/api/merchants")
def merchants():
    out = []
    for mid in MERCHANTS:
        k = kit(mid)
        out.append({"id": mid, "name": k.c.cfg.name, "owner": k.c.cfg.owner_name, "live": k.live,
                    "catalog": k.c.product_feed(), "refund_rules": k.c.cfg.refunds.rules,
                    "mandate_id": k.mandate_id})
    return out


@app.get("/api/{merchant}/feed")
def feed(merchant: str):
    """ACP-like machine-readable product feed."""
    k = kit(merchant)
    return {"merchant": k.c.cfg.merchant_id, "currency": k.c.cfg.currency, "items": k.c.product_feed()}


@app.post("/api/{merchant}/checkout")
async def api_checkout(merchant: str, req: Request):
    """Agent-to-merchant checkout API: {customer, items, idempotency_key} -> order."""
    b = await req.json()
    k = kit(merchant)
    r = k.c.create_checkout(str(b["customer"])[:64], b["items"], b.get("idempotency_key"), k.mandate_id)
    return r.as_dict()


@app.post("/api/{merchant}/checkout/{order_id}/complete")
def api_complete(merchant: str, order_id: str):
    return kit(merchant).c.complete_checkout(order_id).as_dict()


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
    return {"reply": turn.reply, "tool_calls": turn.tool_calls, "flagged": turn.flagged, "ms": turn.ms,
            "outbox": k.c.store.outbox(actor)[-5:] if scope == "customer" else []}


AUTOPILOT_EVERY_S = int(os.environ.get("SAFEPAY_AUTOPILOT_EVERY_S", "20"))


def _maybe_tick(k) -> None:
    """Serverless has no background threads: the autopilot piggybacks on console polling."""
    import datetime as dt
    last = k.autopilot.last_tick
    if last is None or (dt.datetime.now(dt.timezone.utc) - last).total_seconds() >= AUTOPILOT_EVERY_S:
        try:
            k.autopilot.tick()
        except Exception:  # never break the console because of a transient MCP error
            pass


@app.get("/api/{merchant}/state")
def state(merchant: str):
    k = kit(merchant)
    _maybe_tick(k)
    s = k.c.store
    mandates = []
    for m in s.mandates():
        try:
            b = k.c.budget(m["id"])
        except Exception:
            b = {}
        mandates.append({**{x: m.get(x) for x in ("id", "budget", "max_per_order", "exp", "allowed_skus",
                                                    "purpose", "issued_by")}, "revoked": m["_revoked"], "ledger": b})
    return {"orders": [k.c._public(o) | {"reminders_sent": o["reminders_sent"], "created_at": o["created_at"]}
                       for o in s.orders()][-50:],
            "approvals": s.approvals()[-30:], "outbox": s.outbox()[-30:], "mandates": mandates,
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


@app.post("/api/{merchant}/mandates")
async def issue_mandate(merchant: str, req: Request):
    b = await req.json()
    owner = _owner(req, b)
    k = kit(merchant)
    return k.run_tool("owner", owner, "issue_mandate", {x: b[x] for x in
                      ("budget", "max_per_order", "hours", "allowed_skus", "purpose") if x in b})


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
    """Pay-per-request resource: HTTP 402 with a YooKassa invoice until paid."""
    from .x402 import requirements, settle
    k = kit(merchant)
    item = k.c.cfg.item(sku)
    if not item:
        raise HTTPException(404, "unknown sku")
    client = (req.headers.get("x-client-id") or req.client.host if req.client else "anon")[:64]
    pay = req.headers.get("x-payment")
    if pay:
        ok, body = settle(k.c, client, sku, pay)
        if ok:
            return JSONResponse({"resource": {"sku": sku, "title": item.title,
                                              "access": f"Доступ к «{item.title}» открыт"}},
                                headers={"X-PAYMENT-RESPONSE": json.dumps(body)})
        return JSONResponse(body, status_code=402)
    return JSONResponse(requirements(k.c, client, sku, k.mandate_id), status_code=402)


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
    return {"ok": True}
