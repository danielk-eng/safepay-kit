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
                         "capabilities": {"tools": {"listChanged": False}, "resources": {"listChanged": False},
                                          "prompts": {"listChanged": False}},
                         "serverInfo": {"name": f"safepay-{kit.c.cfg.merchant_id}", "version": "0.3.0"},
                         "instructions": (f"Платёжный агент «{kit.c.cfg.name}». Роль: {role}. Цены и суммы "
                                          "считает сервер; возвраты и выплаты только предлагаются владельцу.")})
    if method == "ping":
        return _ok(mid, {})
    if method == "tools/list":
        return _ok(mid, {"tools": tool_list(role)})
    if method == "resources/list":
        return _ok(mid, {"resources": resource_list(kit, role)})
    if method == "resources/templates/list":
        return _ok(mid, {"resourceTemplates": [
            {"uriTemplate": f"safepay://{kit.c.cfg.merchant_id}/orders/{{order_id}}", "name": "order",
             "description": "заказ: свой для customer, любой для owner", "mimeType": "application/json"}]})
    if method == "resources/read":
        got = read_resource(kit, role, actor, params.get("uri", ""))
        if got is None:
            return _err(mid, -32602, "unknown or forbidden resource")
        text, mime = got
        return _ok(mid, {"contents": [{"uri": params.get("uri", ""), "mimeType": mime, "text": text}]})
    if method == "prompts/list":
        return _ok(mid, {"prompts": [{k: p[k] for k in ("name", "description", "arguments")}
                                     for p in PROMPTS.values() if role in p["roles"]]})
    if method == "prompts/get":
        p = PROMPTS.get(params.get("name", ""))
        if not p or role not in p["roles"]:
            return _err(mid, -32602, "unknown prompt")
        args = params.get("arguments") or {}
        missing = [a["name"] for a in p["arguments"] if a.get("required") and not args.get(a["name"])]
        if missing:
            return _err(mid, -32602, f"missing arguments: {', '.join(missing)}")
        return _ok(mid, {"description": p["description"], "messages": p["build"](kit, actor, args)})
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


# --- resources: live, role-scoped views of runtime state (numbers from code, never from a model) ---------
def resource_list(kit, role: str) -> list[dict]:
    m = kit.c.cfg.merchant_id
    out = [{"uri": f"safepay://{m}/feed", "name": "product feed", "mimeType": "application/json"},
           {"uri": f"safepay://{m}/policy", "name": "refund policy", "mimeType": "text/plain"},
           {"uri": f"safepay://{m}/my-orders", "name": "my orders", "mimeType": "application/json"}]
    if role == "owner":
        out += [{"uri": f"safepay://{m}/mandate", "name": "standing mandate and budget left", "mimeType": "application/json"},
                {"uri": f"safepay://{m}/unpaid", "name": "unpaid invoices", "mimeType": "application/json"},
                {"uri": f"safepay://{m}/approvals", "name": "pending owner decisions", "mimeType": "application/json"},
                {"uri": f"safepay://{m}/briefing", "name": "daily briefing", "mimeType": "text/plain"}]
    return out


def _dump(x) -> str:
    return json.dumps(x, ensure_ascii=False, default=str)


def read_resource(kit, role: str, actor: str, uri: str):
    c, st = kit.c, kit.c.store
    base = f"safepay://{c.cfg.merchant_id}/"
    if not uri.startswith(base):
        return None
    path = uri[len(base):]
    if path == "feed":
        return _dump(c.product_feed()), "application/json"
    if path == "policy":
        return c.cfg.refunds.rules, "text/plain"
    if path == "my-orders":
        return _dump([c._public(o) for o in st.orders(customer=actor)]), "application/json"
    if path.startswith("orders/"):
        o = st.get_order(path[7:])
        if not o or (role != "owner" and o["customer"] != actor):
            return None
        return _dump(c._public(o) | {"reminders_sent": o["reminders_sent"]}), "application/json"
    if role != "owner":
        return None
    if path == "mandate":
        mid = kit.mandate_id
        m = st.get_mandate(mid) if mid else None
        return _dump({"id": mid, "budget": m and m.get("budget"), "max_per_order": m and m.get("max_per_order"),
                      "exp": m and m.get("exp"), "ledger": c.budget(mid) if mid else None}), "application/json"
    if path == "unpaid":
        return _dump([c._public(o) | {"reminders_sent": o["reminders_sent"]} for o in st.orders()
                      if o["status"] == "awaiting_payment"]), "application/json"
    if path == "approvals":
        return _dump([a for a in st.approvals() if a["status"] in ("pending", "waiting_manual_execution")]), \
            "application/json"
    if path == "briefing":
        b = kit.briefing.latest() or kit.briefing.build(use_llm=False)
        return b.get("text", ""), "text/plain"
    return None


# --- prompts: ready-made owner/customer workflows; facts are embedded by code --------------------------
def _msg(text: str) -> list[dict]:
    return [{"role": "user", "content": {"type": "text", "text": text}}]


def _p_morning(kit, actor, args):
    b = kit.briefing.build(use_llm=False)
    return _msg("Ты помощник владельца. Вот сводка, посчитанная кодом SafePay (числа не меняй):\n"
                f"{b.get('text', '')}\n\nРазбери по пунктам: что требует моего решения сегодня и в каком порядке. "
                "Для решений используй инструменты propose_* — исполняет только approval gateway после моего клика.")


def _p_refund(kit, actor, args):
    o = kit.c.store.get_order(args["order_id"])
    if not o:
        return _msg(f"Заказ {args['order_id']} не найден.")
    return _msg(f"Разбери запрос на возврат по заказу {o['order_id']}: состав {_dump(o['cart'])}, сумма {o['amount']} ₽, "
                f"статус {o['status']}.\nПолитика магазина:\n{kit.c.cfg.refunds.rules}\n"
                f"Причина клиента: {args.get('reason') or 'не указана'}.\n"
                "Предложи решение и сумму инструментом propose_refund; деньги не двигай.")


def _p_dispute(kit, actor, args):
    return _msg(f"Подготовь ответ банку по спору о заказе {args['order_id']} (причина: {args.get('reason') or 'fraud'}). "
                "Сначала open_dispute, затем prepare_dispute_response; опирайся только на пакет доказательств из ответа "
                "инструмента и честно скажи, если доказательств мало.")


def _p_buy(kit, actor, args):
    return _msg(f"Помоги купить в «{kit.c.cfg.name}»: {args.get('need') or 'подбери вариант'}. "
                "Цены бери только из search_catalog; перед complete_checkout покажи состав и сумму. "
                "Для подписки сначала покажи условия (needs_consent) и дождись согласия клиента.")


PROMPTS = {
    "morning_review": {"name": "morning_review", "description": "Утренний разбор бизнеса по сводке SafePay",
                       "arguments": [], "roles": ("owner",), "build": _p_morning},
    "refund_review": {"name": "refund_review", "description": "Разбор запроса на возврат по политике магазина",
                      "arguments": [{"name": "order_id", "required": True}, {"name": "reason", "required": False}],
                      "roles": ("owner",), "build": _p_refund},
    "dispute_prep": {"name": "dispute_prep", "description": "Подготовка ответа на спор с пакетом доказательств",
                     "arguments": [{"name": "order_id", "required": True}, {"name": "reason", "required": False}],
                     "roles": ("owner",), "build": _p_dispute},
    "buy_assistant": {"name": "buy_assistant", "description": "Сценарий покупки для агента покупателя",
                      "arguments": [{"name": "need", "required": False}], "roles": ("customer", "owner"),
                      "build": _p_buy},
}
