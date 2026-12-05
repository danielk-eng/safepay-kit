"""Merchant onboarding without a deploy (#11★).

A business connects itself by sending its merchant config (the same schema as
merchants/*.yaml) to the API. The config is validated, normalised and stored in a
registry; the runtime builds the merchant on the next request. No code, no deploy.

Safety:
  * strict validation (slug, catalog size, prices, SKUs, limits, refund window);
  * only an admin/owner bearer token may onboard a LIVE merchant (real MCP token,
    gateway_id, x402 agent keys). In the labelled public demo mode anyone may create
    a SANDBOX merchant (fake MCP, demo agent key only), capped in number;
  * `draft` turns a plain-language description into a config with the LLM; the
    result is only a proposal that goes through the same validation.
"""
from __future__ import annotations

import copy
import datetime as dt
import re
from decimal import Decimal, InvalidOperation

import yaml

from .config import config_from_dict

SLUG = re.compile(r"^[a-z][a-z0-9_]{2,31}$")
DEMO_AGENT_KEY = "dqFRwN8ghJRL01QEccaIKZg3ehzkloJFdwSFnediQ8M"
MAX_DEMO_MERCHANTS = 12

DRAFT_SYSTEM = """Ты помогаешь малому бизнесу подключить ИИ-кассира. По описанию бизнеса составь конфиг магазина.
Верни JSON: {"name": "...", "owner_name": "...", "tone": "...",
 "catalog": [{"sku": "латиница-через-дефис", "title": "...", "price": "1234.00", "aliases": ["..."], "max_qty": 1}],
 "refund_rules": "- правило 1\\n- правило 2", "refund_window_days": 14, "max_order_amount": "50000.00"}
Цены — только если они есть в описании или очевидны; не больше 12 позиций. Без пояснений."""


class OnboardingError(ValueError):
    pass


def _money(v, field: str, lo: str = "1", hi: str = "1000000") -> str:
    try:
        d = Decimal(str(v)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        raise OnboardingError(f"{field}: не число") from None
    if not Decimal(lo) <= d <= Decimal(hi):
        raise OnboardingError(f"{field}: вне диапазона {lo}…{hi}")
    return str(d)


def normalise(d: dict, *, sandbox: bool) -> dict:
    """Validate and fill defaults. Raises OnboardingError with a human-readable message."""
    if not isinstance(d, dict):
        raise OnboardingError("конфиг должен быть объектом")
    d = copy.deepcopy(d)
    m = d.get("merchant") or {}
    if not m.get("id") or not re.match(r"^[a-z0-9][a-z0-9-]{2,40}$", str(m["id"])):
        raise OnboardingError("merchant.id: латиница, цифры, дефис, 3–40 символов")
    if not str(m.get("name", "")).strip():
        raise OnboardingError("merchant.name обязателен")
    m["name"] = str(m["name"])[:80]
    m["currency"] = "RUB"
    m["tone"] = str(m.get("tone") or "вежливо и коротко")[:120]
    m["owner_name"] = str(m.get("owner_name") or "Владелец")[:40]
    if sandbox:
        m.pop("gateway_id", None)
    cat = d.get("catalog") or []
    if not isinstance(cat, list) or not 1 <= len(cat) <= 50:
        raise OnboardingError("catalog: от 1 до 50 позиций")
    seen = set()
    for i, c in enumerate(cat):
        sku = str(c.get("sku", ""))
        if not re.match(r"^[a-z0-9][a-z0-9-]{1,40}$", sku) or sku in seen:
            raise OnboardingError(f"catalog[{i}].sku некорректен или повторяется")
        seen.add(sku)
        c["sku"] = sku
        c["title"] = str(c.get("title") or sku)[:120]
        c["price"] = _money(c.get("price"), f"catalog[{i}].price")
        c["max_qty"] = max(1, min(20, int(c.get("max_qty", 5))))
        c["aliases"] = [str(a)[:40] for a in (c.get("aliases") or [])][:8]
    pay = d.setdefault("payments", {})
    top = max(Decimal(c["price"]) * c["max_qty"] for c in cat)
    pay["max_order_amount"] = _money(pay.get("max_order_amount", top), "payments.max_order_amount")
    pay["daily_cap"] = _money(pay.get("daily_cap", Decimal(pay["max_order_amount"]) * 20), "payments.daily_cap",
                              hi="10000000")
    pay["invoice_ttl_hours"] = max(1, min(168, int(pay.get("invoice_ttl_hours", 24))))
    ref = d.setdefault("refunds", {})
    ref["window_days"] = max(0, min(365, int(ref.get("window_days", 14))))
    ref["hard_limit"] = _money(ref.get("hard_limit", pay["max_order_amount"]), "refunds.hard_limit")
    ref["rules"] = str(ref.get("rules") or "- Полный возврат в течение 14 дней, если услуга не оказана.")[:2000]
    am = d.setdefault("agent_mandate", {})
    am["max_per_order"] = _money(am.get("max_per_order", pay["max_order_amount"]), "agent_mandate.max_per_order")
    am["budget"] = _money(am.get("budget", Decimal(am["max_per_order"]) * 10), "agent_mandate.budget", hi="10000000")
    am["hours"] = max(1, min(720, int(am.get("hours", 168))))
    am["allowed_skus"] = [s for s in (am.get("allowed_skus") or [c["sku"] for c in cat]) if s in seen]
    am.setdefault("purpose", f"Продажи {m['name']}"[:120])
    if sandbox:
        d["x402"] = {"require_signature": True, "max_skew_seconds": 300, "agents": {"demo-agent": DEMO_AGENT_KEY}}
    d.setdefault("receipts", {"enabled": True, "vat_code": 1, "payment_subject": "service"})
    d.setdefault("risk", {"enabled": True})
    d.setdefault("dunning", {"smart": True, "timezone": "Europe/Moscow", "quiet_hours": [22, 9]})
    try:
        config_from_dict(d)          # the same loader the runtime uses
    except Exception as e:
        raise OnboardingError(f"конфиг не загружается: {e}") from None
    return d


class Registry:
    def __init__(self, store):
        self.store = store

    def all(self) -> dict[str, dict]:
        return {k.split(":", 1)[1]: v for k, v in self.store.kv_prefix("merchant:").items()}

    def get(self, slug: str) -> dict | None:
        return self.store.kv_get(f"merchant:{slug}")

    def add(self, slug: str, config: dict, *, sandbox: bool, by: str, taken: set[str]) -> dict:
        if not SLUG.match(slug or ""):
            raise OnboardingError("slug: латиница/цифры/_ , 3–32 символа, с буквы")
        if slug in taken:
            raise OnboardingError("такой магазин уже есть")
        if sandbox and sum(1 for v in self.all().values() if v.get("sandbox")) >= MAX_DEMO_MERCHANTS:
            raise OnboardingError("лимит демо-магазинов исчерпан")
        cfg = normalise(config, sandbox=sandbox)
        rec = {"slug": slug, "config": cfg, "sandbox": sandbox, "created_by": by,
               "created_at": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
        self.store.kv_put(f"merchant:{slug}", rec)
        self.store.audit(by, "merchant.onboarded", {"slug": slug, "merchant_id": cfg["merchant"]["id"],
                                                    "sandbox": sandbox, "skus": len(cfg["catalog"])})
        return rec


def parse_config(body: dict) -> dict:
    if isinstance(body.get("config"), dict):
        return body["config"]
    if isinstance(body.get("yaml"), str):
        try:
            d = yaml.safe_load(body["yaml"][:50000])
        except yaml.YAMLError as e:
            raise OnboardingError(f"YAML не читается: {str(e)[:120]}") from None
        if not isinstance(d, dict):
            raise OnboardingError("YAML должен описывать объект")
        return d
    raise OnboardingError("нужно поле config (объект) или yaml (строка)")


_TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                     ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s",
                      "t", "u", "f", "h", "ts", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya"], strict=True))


def _slug(text: str) -> str:
    t = "".join(_TRANSLIT.get(ch, ch) for ch in text.lower())
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", t)).strip("-")[:30]


def _rule_draft(text: str) -> dict | None:
    """No-LLM fallback: 'стрижка 1500, борода 800' -> catalog items; first clause before ':' is the name."""
    head, _, rest = text.partition(":")
    items = re.findall(r"([А-Яа-яЁёA-Za-z][^,;:\d]{1,60}?)\s*[—–-]?\s*(\d[\d ]{1,8})\s*(?:₽|руб\w*|р\.)?", rest or text)
    cat = []
    for title, price in items[:12]:
        title = title.strip(" .")
        sku = _slug(title) or f"item-{len(cat)}"
        if sku in {c["sku"] for c in cat}:
            continue
        cat.append({"sku": sku, "title": title[:1].upper() + title[1:], "price": f"{int(price.replace(' ', ''))}.00",
                    "aliases": [title.lower()], "max_qty": 1})
    if not cat:
        return None
    name = head.strip()[:60] if rest else "Мой бизнес"
    rules = re.findall(r"(возврат[^.;]*)", text, re.I)
    return {"merchant": {"id": _slug(name) if len(_slug(name)) >= 3 else "my-business", "name": name,
                         "owner_name": "Владелец", "tone": "вежливо и коротко"},
            "catalog": cat, **({"refunds": {"rules": "\n".join(f"- {r.strip()}" for r in rules), "window_days": 14}}
                               if rules else {})}


def draft_from_description(description: str, llm=None, timeout: float = 40.0) -> dict:
    """Plain-language description -> config proposal (LLM; without it a minimal template)."""
    text = description.strip()[:3000]
    base = {"merchant": {"id": "my-business", "name": "Мой бизнес", "owner_name": "Владелец",
                         "tone": "вежливо и коротко"},
            "catalog": [{"sku": "service", "title": "Услуга", "price": "1000.00", "max_qty": 1}]}
    by = "template"
    rule = _rule_draft(text) if text else None
    if rule:
        base, by = rule, "rules"
    if llm and text:
        try:
            from concurrent.futures import ThreadPoolExecutor
            ex = ThreadPoolExecutor(max_workers=1)
            fut = ex.submit(llm.json, DRAFT_SYSTEM, text)
            ex.shutdown(wait=False)
            r = fut.result(timeout=timeout)
            if r.get("catalog"):
                slug = _slug(str(r.get("name") or "")) or "my-business"
                base = {"merchant": {"id": slug if len(slug) >= 3 else "my-business",
                                     "name": str(r.get("name") or "Мой бизнес"),
                                     "owner_name": str(r.get("owner_name") or "Владелец"),
                                     "tone": str(r.get("tone") or "вежливо и коротко")},
                        "catalog": [{"sku": re.sub(r"[^a-z0-9-]", "", str(c.get("sku", "")).lower())[:40] or f"item-{i}",
                                     "title": c.get("title"), "price": c.get("price"),
                                     "aliases": c.get("aliases") or [], "max_qty": c.get("max_qty", 1)}
                                    for i, c in enumerate(r["catalog"][:12])],
                        "refunds": {"rules": r.get("refund_rules"), "window_days": r.get("refund_window_days", 14)},
                        "payments": {"max_order_amount": r.get("max_order_amount")} if r.get("max_order_amount")
                        else {}}
                by = "llm"
        except Exception:
            pass
    try:
        cfg = normalise(base, sandbox=True)
        problems = []
    except OnboardingError as e:
        cfg, problems = base, [str(e)]
    return {"config": cfg, "yaml": yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), "by": by,
            "problems": problems}


__all__ = ["Registry", "normalise", "parse_config", "draft_from_description", "OnboardingError"]
