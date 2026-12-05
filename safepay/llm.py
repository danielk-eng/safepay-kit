"""OpenAI-compatible LLM wrapper (any provider: TokenRouter, OpenRouter, local vLLM)."""
from __future__ import annotations

import json
import os
import re
from typing import Any

DEFAULT_BASE = "https://api.tokenrouter.com/v1"
DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash-1017-free"


class LLM:
    def __init__(self, base_url: str | None = None, api_key: str | None = None, model: str | None = None,
                 timeout: float = 60.0):
        from openai import OpenAI

        key = api_key or os.environ.get("LLM_API_KEY", "")
        if not key:
            raise RuntimeError("LLM_API_KEY is not set")
        self.model = model or os.environ.get("LLM_MODEL", DEFAULT_MODEL)
        self._client = OpenAI(base_url=base_url or os.environ.get("LLM_BASE_URL", DEFAULT_BASE),
                              api_key=key, timeout=timeout, max_retries=2)

    def __repr__(self) -> str:
        return f"LLM(model={self.model!r})"

    def chat(self, messages: list[dict], tools: list[dict] | None = None, temperature: float = 0.2) -> Any:
        kw: dict[str, Any] = {"model": self.model, "messages": messages, "temperature": temperature}
        if tools:
            kw["tools"] = tools
        return self._client.chat.completions.create(**kw).choices[0].message

    def json(self, system: str, user: str) -> dict:
        msg = self.chat([{"role": "system", "content": system + "\nОтвечай ТОЛЬКО JSON-объектом."},
                         {"role": "user", "content": user}], temperature=0)
        return parse_json(msg.content or "")


def parse_json(text: str) -> dict:
    text = text.strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return {}
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return {}
