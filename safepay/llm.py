"""OpenAI-compatible LLM wrapper (any provider: TokenRouter, OpenRouter, local vLLM, GigaChat on Cloud.ru).

LLM_PROVIDER picks a preset; LLM_BASE_URL / LLM_MODEL override it. For 152-FZ deployments use a model
hosted in Russia: `gigachat` (Cloud.ru Evolution Foundation Models, OpenAI-compatible API) or `yandexgpt`
(Yandex AI Studio, OpenAI-compatible API). What the model sees is the dialogue text, the catalog and tool
results (order id, amount, status); card data never reaches the kit at all, and keys, tokens, mandates and
signatures are never put into a prompt. Amounts and payment links are computed and inserted by code."""
from __future__ import annotations

import json
import os
import re
from typing import Any

DEFAULT_BASE = "https://api.tokenrouter.com/v1"
DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash-1017-free"

PROVIDERS = {
    "tokenrouter": {"base": DEFAULT_BASE, "model": DEFAULT_MODEL, "key_env": "LLM_API_KEY", "ru_hosted": False},
    "gigachat": {"base": "https://foundation-models.api.cloud.ru/v1", "model": "GigaChat/GigaChat-4-37B-A3",
                 "key_env": "GIGACHAT_API_KEY", "ru_hosted": True},
    "yandexgpt": {"base": "https://llm.api.cloud.yandex.net/v1", "model": "gpt://{folder}/yandexgpt/latest",
                  "key_env": "YANDEX_API_KEY", "ru_hosted": True},
}


def provider_config(env: dict | None = None) -> dict:
    """Resolved provider settings (never includes the key itself)."""
    env = os.environ if env is None else env
    name = (env.get("LLM_PROVIDER") or "tokenrouter").lower()
    p = PROVIDERS.get(name) or PROVIDERS["tokenrouter"]
    name = name if name in PROVIDERS else "tokenrouter"
    if name == "tokenrouter":      # generic OpenAI-compatible endpoint: LLM_BASE_URL / LLM_MODEL apply
        base, model = env.get("LLM_BASE_URL") or p["base"], env.get("LLM_MODEL") or p["model"]
    else:                          # a named RU provider: its preset wins over leftover generic settings
        base = p["base"]
        model = env.get(f"{name.upper()}_MODEL") or p["model"].replace("{folder}", env.get("YANDEX_FOLDER_ID", "<folder>"))
    key_env = p["key_env"] if env.get(p["key_env"]) else "LLM_API_KEY"
    return {"provider": name, "base_url": base,
            "model": model, "key_env": key_env, "configured": bool(env.get(key_env)), "ru_hosted": p["ru_hosted"]}


class LLM:
    def __init__(self, base_url: str | None = None, api_key: str | None = None, model: str | None = None,
                 timeout: float = 60.0):
        from openai import OpenAI

        pc = provider_config()
        key = api_key or os.environ.get(pc["key_env"], "")
        if not key:
            raise RuntimeError(f"{pc['key_env']} is not set")
        self.provider = pc["provider"]
        self.model = model or pc["model"]
        self._client = OpenAI(base_url=base_url or pc["base_url"], api_key=key, timeout=timeout,
                              max_retries=int(os.environ.get("LLM_MAX_RETRIES", "2")))   # backoff on 429/5xx/timeouts

    def __repr__(self) -> str:
        return f"LLM(provider={self.provider!r}, model={self.model!r})"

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
