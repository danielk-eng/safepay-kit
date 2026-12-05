"""Intent store: idempotency for an MCP that has none.

The YooKassa MCP accepts no Idempotence-Key and no metadata. Every money-moving
MCP call goes through here:

* the key is computed by code from the checkout, never by the model:
  sha256(merchant | checkout_id | op | mandate_id | amount | cart_hash | attempt);
* the intent row is written *before* the MCP call (state=started);
* a repeat with the same key returns the stored result and makes no call;
* a call that timed out is ``unknown`` and blocks retries until reconciled;
* the YooKassa object id is bound to the checkout here, since MCP has no metadata
  (the checkout id is also put into the invoice description as a fallback marker).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any
from collections.abc import Callable

from .mcp_client import MCPError
from .store import Store


def intent_key(merchant_id: str, order: dict, op: str, attempt: int = 0) -> str:
    raw = "|".join([merchant_id, order["order_id"], op, order.get("mandate_id") or "-", order["amount"],
                    order["cart_hash"], str(attempt)])
    return "ik_" + hashlib.sha256(raw.encode()).hexdigest()[:40]


def request_hash(args: dict) -> str:
    return hashlib.sha256(json.dumps(args, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


@dataclass
class IntentOutcome:
    state: str            # done | replayed | in_flight | unknown | failed
    result: dict | None = None
    error: str | None = None


class IntentStore:
    def __init__(self, store: Store, merchant_id: str):
        self.store, self.merchant_id = store, merchant_id

    def run(self, order: dict, op: str, args: dict, call: Callable[[str, dict], dict], attempt: int = 0) -> IntentOutcome:
        key = intent_key(self.merchant_id, order, op, attempt)
        row, fresh = self.store.claim_intent(key, order["order_id"], op, request_hash(args))
        if not fresh:
            if row["state"] == "done":
                return IntentOutcome("replayed", json.loads(row["response"] or "{}"))
            if row["state"] == "failed":
                return IntentOutcome("failed", None, "предыдущая попытка отклонена ЮKassa")
            return IntentOutcome("in_flight" if row["state"] == "started" else "unknown", None,
                                 "операция уже выполняется или требует сверки")
        try:
            res: dict[str, Any] = call(op, args)
        except MCPError as e:
            self.store.finish_intent(key, "unknown" if e.transient else "failed", response={"error": str(e)})
            return IntentOutcome("unknown" if e.transient else "failed", None, str(e))
        self.store.finish_intent(key, "done", yk_object_id=res.get("id"), response=res)
        return IntentOutcome("done", res)

    def key_for(self, order: dict, op: str, attempt: int = 0) -> str:
        return intent_key(self.merchant_id, order, op, attempt)
