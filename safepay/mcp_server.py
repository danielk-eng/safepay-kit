"""SafePay as an MCP server (Streamable HTTP, JSON-RPC 2.0, protocol 2025-03-26).

Any MCP client (Claude Desktop, Cursor, an external shopping agent) can connect to
``POST /mcp/{merchant}`` and get the merchant's tools *with SafePay guarantees in
front of YooKassa MCP*: catalog prices, mandates, intent store, approval gateway.

Roles come from the bearer token, never from the model:
  SAFEPAY_MCP_TOKENS="tokA:owner:olga,tokB:customer:shop-bot"
Without a token a client gets the customer role with an anonymous session id.
Tool annotations follow the MCP spec (readOnlyHint, destructiveHint,
idempotentHint, openWorldHint). Money-out tools are never exposed: they exist
only as human decisions in the approval gateway.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from typing import Any

PROTOCOL = "2025-03-26"
STANDARD_HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")


def parse_tokens(raw: str | None = None) -> dict[str, tuple[str, str]]:
    out = {}
    for part in (raw if raw is not None else os.environ.get("SAFEPAY_MCP_TOKENS", "")).split(","):
        bits = part.strip().split(":")
        if len(bits) == 3 and bits[1] in ("owner", "customer"):
            out[bits[0]] = (bits[1], bits[2][:64])
    return out


def resolve_role(auth_header: str | None, session_hint: str | None = None) -> tuple[str, str] | None:
    """Returns (role, actor). None means the token was presented but is invalid."""
    tokens = parse_tokens()
    if auth_header and auth_header.lower().startswith("bearer "):
        tok = auth_header[7:].strip()
        for known, ra in tokens.items():
            if hmac.compare_digest(known, tok):
                return ra
        return None
    sid = hashlib.sha256((session_hint or "anon").encode()).hexdigest()[:10]
    return ("customer", f"mcp-{sid}")


def tool_list(role: str) -> list[dict]:
    from .agent import ROLE_TOOLS, TOOL_ANNOTATIONS
    tools = []
    for t in ROLE_TOOLS[role]:
        f = t["function"]
        ann = TOOL_ANNOTATIONS.get(f["name"], {})
        if ann.get("destructiveHint") or ann.get("human_only"):
            continue
        desc = f["description"] + (f" [guard: {ann['guard']}]" if ann.get("guard") else "")
        tools.append({"name": f["name"], "description": desc, "inputSchema": f["parameters"],
                      "annotations": {"title": f["name"].replace("_", " "),
                                      **{k: ann[k] for k in STANDARD_HINTS if k in ann}}})
    return tools


def _ok(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _err(mid, code, msg):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": msg}}


def handle(kit, role: str, actor: str, msg: dict) -> dict | None:
    mid, method, params = msg.get("id"), msg.get("method", ""), msg.get("params") or {}
    if method.startswith("notifications/"):
        return None
    if method == "initialize":
        return _ok(mid, {"protocolVersion": PROTOCOL,
                         "capabilities": {"tools": {"listChanged": False}, "resources": {}},
                         "serverInfo": {"name": f"safepay-{kit.c.cfg.merchant_id}", "version": "0.2.0"},
                         "instructions": (f"Платёжный агент «{kit.c.cfg.name}». Роль: {role}. Цены и суммы "
                                          "считает сервер; возвраты и выплаты только предлагаются владельцу.")})
    if method == "ping":
        return _ok(mid, {})
    if method == "tools/list":
        return _ok(mid, {"tools": tool_list(role)})
    if method == "resources/list":
        return _ok(mid, {"resources": [
            {"uri": f"safepay://{kit.c.cfg.merchant_id}/feed", "name": "product feed", "mimeType": "application/json"},
            {"uri": f"safepay://{kit.c.cfg.merchant_id}/policy", "name": "refund policy", "mimeType": "text/plain"}]})
    if method == "resources/read":
        uri = params.get("uri", "")
        if uri.endswith("/feed"):
            text = json.dumps(kit.c.product_feed(), ensure_ascii=False)
            mime = "application/json"
        elif uri.endswith("/policy"):
            text, mime = kit.c.cfg.refunds.rules, "text/plain"
        else:
            return _err(mid, -32602, "unknown resource")
        return _ok(mid, {"contents": [{"uri": uri, "mimeType": mime, "text": text}]})
    if method == "tools/call":
        name = params.get("name", "")
        if name not in {t["name"] for t in tool_list(role)}:
            kit.c.store.audit("mcp", "tool.denied", {"role": role, "tool": name})
            return _ok(mid, {"isError": True, "content": [{"type": "text", "text": f"tool {name} not available"}]})
        out: Any = kit.run_tool(role, actor, name, params.get("arguments") or {})
        kit.c.store.audit("mcp", "tool.call", {"role": role, "actor": actor, "tool": name,
                                               "ok": bool(out.get("ok", True)) if isinstance(out, dict) else True})
        is_err = isinstance(out, dict) and out.get("ok") is False
        return _ok(mid, {"isError": is_err, "structuredContent": out,
                         "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, default=str)[:8000]}]})
    return _err(mid, -32601, f"method {method} not found")
