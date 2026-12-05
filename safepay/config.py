"""Per-client configuration. One YAML file = one merchant; no code changes needed."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

import yaml


@dataclass(frozen=True)
class CatalogItem:
    sku: str
    title: str
    price: Decimal
    aliases: tuple[str, ...] = ()
    max_qty: int = 10


@dataclass(frozen=True)
class RefundPolicy:
    window_days: int = 14
    hard_limit: Decimal = Decimal("100000")
    # Natural-language rules the LLM uses to triage a request; the hard checks
    # (window, remaining amount, hard limit) are enforced in code.
    rules: str = ""


@dataclass(frozen=True)
class MerchantConfig:
    merchant_id: str
    name: str
    currency: str
    tone: str
    catalog: tuple[CatalogItem, ...]
    invoice_ttl_hours: int = 24
    max_order_amount: Decimal = Decimal("50000")
    daily_cap: Decimal = Decimal("300000")
    reminder_after_minutes: tuple[int, ...] = (60, 360)
    reissue_expired: bool = True
    refunds: RefundPolicy = field(default_factory=RefundPolicy)
    owner_name: str = "Владелец"
    gateway_id: str | None = None
    agent_mandate: dict | None = None
    x402: dict | None = None
    payment_flow: str = "invoice"           # invoice (MCP create_invoice) | rest_payment (REST + 54-FZ receipt)
    raw: dict | None = None                 # full merchant YAML for feature sections

    def section(self, name: str) -> dict:
        return dict((self.raw or {}).get(name) or {})

    def item(self, sku: str) -> CatalogItem | None:
        return next((i for i in self.catalog if i.sku == sku), None)

    def catalog_text(self) -> str:
        return "\n".join(
            f"- {i.sku}: {i.title} — {i.price} {self.currency}"
            + (f" (синонимы: {', '.join(i.aliases)})" if i.aliases else "")
            for i in self.catalog
        )


def _dec(v, default: str) -> Decimal:
    return Decimal(str(v if v is not None else default))


def load_config(path: str | os.PathLike | None = None) -> MerchantConfig:
    path = Path(path or os.environ.get("SAFEPAY_MERCHANT", "merchants/yoga_studio.yaml"))
    return config_from_dict(yaml.safe_load(path.read_text(encoding="utf-8")))


def config_from_dict(d: dict) -> MerchantConfig:
    m, pay, rem, ref = d["merchant"], d.get("payments", {}), d.get("reminders", {}), d.get("refunds", {})
    catalog = tuple(
        CatalogItem(
            sku=c["sku"], title=c["title"], price=_dec(c["price"], "0"),
            aliases=tuple(c.get("aliases", [])), max_qty=int(c.get("max_qty", 10)),
        )
        for c in d["catalog"]
    )
    if not catalog:
        raise ValueError("catalog is empty")
    skus = [c.sku for c in catalog]
    if len(skus) != len(set(skus)):
        raise ValueError("duplicate sku in catalog")
    return MerchantConfig(
        merchant_id=m["id"],
        name=m["name"],
        currency=m.get("currency", "RUB"),
        tone=m.get("tone", "вежливо и коротко"),
        owner_name=m.get("owner_name", "Владелец"),
        gateway_id=m.get("gateway_id"),
        catalog=catalog,
        invoice_ttl_hours=int(pay.get("invoice_ttl_hours", 24)),
        max_order_amount=_dec(pay.get("max_order_amount"), "50000"),
        daily_cap=_dec(pay.get("daily_cap"), "300000"),
        reminder_after_minutes=tuple(rem.get("after_minutes", [60, 360])),
        reissue_expired=bool(rem.get("reissue_expired", True)),
        agent_mandate=d.get("agent_mandate"),
        x402=d.get("x402"),
        payment_flow=str(pay.get("flow", "invoice")),
        raw=d,
        refunds=RefundPolicy(
            window_days=int(ref.get("window_days", 14)),
            hard_limit=_dec(ref.get("hard_limit"), "100000"),
            rules=ref.get("rules", "").strip(),
        ),
    )
