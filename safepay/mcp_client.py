"""Minimal client for the YooKassa MCP server (Streamable HTTP, JSON-RPC 2.0).

Real tool names (tools/list, checked 05.12.2026): create_payment, get_payment,
get_payments, create_invoice, get_invoice, get_refunds, get_refund.
The token is read from the environment and never logged or returned.
"""
from __future__ import annotations

import itertools
import json
import os
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

DEFAULT_URL = "https://mcp.yookassa.ru"
PROTOCOL_VERSION = "2025-03-26"


class MCPError(RuntimeError):
    """Tool returned isError=true or the transport failed."""

    def __init__(self, message: str, code: str | None = None, transient: bool = False):
        super().__init__(message)
        self.code = code
        self.transient = transient


class PaymentsBackend(Protocol):
    def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]: ...
    def list_tools(self) -> list[dict[str, Any]]: ...


@dataclass
class ToolCallRecord:
    tool: str
    arguments: dict[str, Any]
    ok: bool
    ms: int


class YooKassaMCP:
    """Talks to the hosted MCP server. One instance per merchant token."""

    def __init__(self, token: str | None = None, url: str | None = None, timeout: float = 20.0):
        self._token = token or os.environ.get("YOOKASSA_MCP_TOKEN", "")
        if not self._token:
            raise MCPError("YOOKASSA_MCP_TOKEN is not set")
        self.url = url or os.environ.get("YOOKASSA_MCP_URL", DEFAULT_URL)
        self._http = httpx.Client(timeout=timeout)
        self._ids = itertools.count(1)
        self._session: str | None = None
        self._initialized = False
        self.calls: list[ToolCallRecord] = []

    def __repr__(self) -> str:  # never leak the token
        return f"YooKassaMCP(url={self.url!r})"

    def _headers(self) -> dict[str, str]:
        h = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session:
            h["Mcp-Session-Id"] = self._session
        return h

    def _rpc(self, method: str, params: dict | None = None, notify: bool = False) -> dict:
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notify:
            body["id"] = next(self._ids)
        try:
            r = self._http.post(self.url, headers=self._headers(), json=body)
        except httpx.TransportError as e:
            raise MCPError(f"transport error: {type(e).__name__}", transient=True) from None
        if r.status_code >= 500:
            raise MCPError(f"MCP server HTTP {r.status_code}", transient=True)
        if r.status_code >= 400:
            raise MCPError(f"MCP server HTTP {r.status_code}")
        if sid := r.headers.get("mcp-session-id"):
            self._session = sid
        if notify or not r.text.strip():
            return {}
        data = _parse_body(r.text, r.headers.get("content-type", ""))
        if "error" in data:
            raise MCPError(str(data["error"].get("message", "rpc error")))
        return data.get("result", {})

    def _ensure_init(self) -> None:
        if self._initialized:
            return
        self._rpc("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "safepay-kit", "version": "0.1.0"},
        })
        self._rpc("notifications/initialized", notify=True)
        self._initialized = True

    def list_tools(self) -> list[dict[str, Any]]:
        self._ensure_init()
        return self._rpc("tools/list").get("tools", [])

    def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        import time

        self._ensure_init()
        t0 = time.monotonic()
        ok = False
        try:
            res = self._rpc("tools/call", {"name": tool, "arguments": arguments})
            out = unwrap_tool_result(res)
            ok = True
            return out
        finally:
            self.calls.append(ToolCallRecord(tool, arguments, ok, int((time.monotonic() - t0) * 1000)))


def _parse_body(text: str, content_type: str) -> dict:
    if "text/event-stream" in content_type:
        for line in text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[5:])
        return {}
    return json.loads(text)


def unwrap_tool_result(res: dict) -> dict[str, Any]:
    """Turn an MCP CallToolResult into a dict or raise MCPError."""
    texts = [c.get("text", "") for c in res.get("content", []) if c.get("type") == "text"]
    if res.get("isError"):
        code = texts[0] if texts else "error"
        msg = "; ".join(texts[1:]) or code
        raise MCPError(msg, code=code)
    if isinstance(res.get("structuredContent"), dict):
        return res["structuredContent"]
    for t in texts:
        try:
            return json.loads(t)
        except json.JSONDecodeError:
            continue
    return {"text": "\n".join(texts)}
