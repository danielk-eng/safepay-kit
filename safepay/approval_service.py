"""Optional separate approval-executor process: the only place with the REST secret.

    YOOKASSA_SHOP_ID=… YOOKASSA_SECRET_KEY=… SAFEPAY_APPROVAL_TOKEN=… uvicorn safepay.approval_service:app --port 8090

The agent app talks to it with SAFEPAY_APPROVAL_URL / SAFEPAY_APPROVAL_TOKEN and
never sees the secret. Requests are HMAC-signed with the shared token.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os

from fastapi import FastAPI, HTTPException, Request

from .approvals import executor_from_env

app = FastAPI(title="SafePay approval executor")
_executor = executor_from_env()


@app.post("/execute")
async def execute(req: Request):
    token = os.environ.get("SAFEPAY_APPROVAL_TOKEN", "")
    raw = await req.body()
    good = hmac.new(token.encode(), raw, hashlib.sha256).hexdigest()
    if not token or not hmac.compare_digest(good, req.headers.get("x-signature", "")):
        raise HTTPException(401, "bad signature")
    b = json.loads(raw)
    action, order = b["action"], b["order"]
    if action == "refund":
        return _executor.refund(order, b["amount"], b["key"])
    if action == "capture":
        return _executor.capture(order, b["amount"], b["key"])
    if action == "cancel":
        return _executor.cancel(order, b["key"])
    raise HTTPException(400, "unknown action")
