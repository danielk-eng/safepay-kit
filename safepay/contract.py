"""MCP contract guard: the kit depends on a third-party tool surface it does not control.

On first use and then every `ttl` seconds the guard reads tools/list and checks that
every tool we call exists and that its input schema still accepts what we send:
  * every field we send is a declared property;
  * every field the server requires is one we send.
If the WRITE tool (create_invoice) is incompatible, invoice creation fails closed
(the order stays ready_for_payment; nothing half-created). Read tools keep working
so status polling and reconciliation continue. Unknown (tools/list unreachable) is
reported, not treated as incompatible. The result is shown in /healthz and the owner console.
"""
from __future__ import annotations

import datetime as dt

# tool -> (fields we send, fields we must be allowed to send at minimum, is_write)
CONTRACT = {
    "create_invoice": ({"amount", "cart", "expires_at", "description", "gateway_id"},
                       {"amount", "cart", "expires_at", "description"}, True),
    "get_invoice": ({"id"}, {"id"}, False),
    "get_payment": ({"id"}, {"id"}, False),
    "get_payments": ({"created_at_gte", "limit"}, {"created_at_gte", "limit"}, False),
    "get_refunds": ({"payment_id", "created_at_gte", "limit"}, {"payment_id", "limit"}, False),
    "get_refund": ({"id"}, {"id"}, False),
}
KV = "mcp:contract"


def check_tools(tools: list[dict]) -> dict:
    by = {t.get("name"): t for t in tools}
    out, write_ok = {}, True
    for name, (we_send, must_accept, is_write) in CONTRACT.items():
        t = by.get(name)
        problems = []
        if not t:
            problems.append("tool missing")
        else:
            schema = t.get("inputSchema") or {}
            props = set((schema.get("properties") or {}).keys())
            required = set(schema.get("required") or [])
            if props:
                missing = sorted(must_accept - props)
                if missing:
                    problems.append(f"fields no longer accepted: {missing}")
            else:
                problems.append("no input schema")
            extra_required = sorted(required - we_send)
            if extra_required:
                problems.append(f"new required fields: {extra_required}")
        ok = not problems
        if is_write and not ok:
            write_ok = False
        out[name] = {"ok": ok, "write": is_write, "problems": problems}
    reads_ok = all(v["ok"] for v in out.values() if not v["write"])
    return {"status": "ok" if write_ok and reads_ok else "degraded" if write_ok else "write_blocked",
            "write_ok": write_ok, "reads_ok": reads_ok, "tools": out,
            "server_tools": sorted(n for n in by if n),
            "checked_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


class ContractGuard:
    def __init__(self, mcp, store, ttl: int = 3600):
        self.mcp, self.store, self.ttl = mcp, store, ttl

    def state(self, refresh: bool = False) -> dict:
        cur = self.store.kv_get(KV)
        fresh = cur and (dt.datetime.now(dt.timezone.utc) -
                         dt.datetime.fromisoformat(cur["checked_at"].replace("Z", "+00:00"))).total_seconds() < self.ttl
        if cur and fresh and not refresh:
            return cur
        try:
            res = check_tools(self.mcp.list_tools())
        except Exception as e:  # unreachable: keep the last known verdict, flag it
            res = dict(cur) if cur else {"status": "unknown", "write_ok": True, "reads_ok": True, "tools": {}}
            res["last_error"] = f"tools/list failed: {type(e).__name__}"
            res["checked_at"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            self.store.kv_put(KV, res)
            return res
        if not cur or cur.get("status") != res["status"]:
            self.store.audit("guard", "mcp.contract", {"status": res["status"],
                                                       "problems": {k: v["problems"] for k, v in res["tools"].items()
                                                                    if v["problems"]}})
        self.store.kv_put(KV, res)
        return res

    def write_allowed(self) -> tuple[bool, dict]:
        st = self.state()
        return bool(st.get("write_ok", True)), st


__all__ = ["ContractGuard", "check_tools", "CONTRACT"]
