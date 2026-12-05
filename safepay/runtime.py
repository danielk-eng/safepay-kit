"""Build a merchant runtime from environment + merchant YAML."""
from __future__ import annotations

import os  # noqa: F401
from decimal import Decimal

from .agent import Kit
from .autopilot import Autopilot
from .commerce import Commerce
from .config import MerchantConfig, load_config
from .fake_mcp import FakeYooKassaMCP
from .llm import LLM, provider_config


def _llm_configured() -> bool:
    return provider_config()["configured"]
from .approvals import ApprovalGateway, default_executor
from .events import EventGateway
from .mandates import MandateSigner, budget_state, check_open_mandate, new_open_mandate
from .mcp_client import YooKassaMCP
from .refunds import RefundDesk, llm_triage
from .store import Store, store_for


def ensure_agent_mandate(cfg: MerchantConfig, store: Store, signer: MandateSigner) -> str | None:
    """Return a valid standing mandate id, issuing one from the merchant config if needed."""
    import datetime as dt
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for m in reversed(store.mandates()):
        if (m.get("merchant_id") == cfg.merchant_id and not m["_revoked"] and m["exp"] > now
                and signer.verify(m) and m.get("issued_by") == "config"):
            return m["id"]
    if not cfg.agent_mandate:
        return None
    a = cfg.agent_mandate
    m = new_open_mandate(signer, cfg.merchant_id, budget=Decimal(str(a["budget"])),
                         max_per_order=Decimal(str(a["max_per_order"])), currency=cfg.currency,
                         allowed_skus=a.get("allowed_skus"), hours=int(a.get("hours", 168)),
                         purpose=a.get("purpose", ""), issued_by="config")
    store.save_mandate(m)
    store.audit("owner", "mandate.issued", {k: m[k] for k in ("id", "budget", "max_per_order", "exp")})
    return m["id"]


def build_kit(merchant_path: str | None = None, db_path: str | None = None, live: bool | None = None,
              llm=None, cfg: MerchantConfig | None = None) -> Kit:
    cfg = cfg or load_config(merchant_path)
    # Durable per-merchant state: Postgres (DATABASE_URL, schema per merchant) or SQLite file.
    store = store_for(cfg.merchant_id) if db_path is None else Store(db_path, cfg.merchant_id)
    if live is None:
        live = bool(os.environ.get("YOOKASSA_MCP_TOKEN"))
    mcp = YooKassaMCP() if live else FakeYooKassaMCP()
    signer = MandateSigner()
    events = EventGateway(store, mcp)
    commerce = Commerce(cfg, mcp, store, signer, events)
    if llm is None and _llm_configured():
        llm = LLM()
    gateway = ApprovalGateway(commerce, default_executor(store))
    refunds = RefundDesk(commerce, llm_triage(llm) if llm else None, gateway=gateway)
    mid = ensure_agent_mandate(cfg, store, signer)

    def current_mandate() -> str | None:
        """Newest valid standing mandate: a fresh one issued by the owner in the console replaces the config one."""
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for m in reversed(store.mandates("intent")):
            if (m.get("merchant_id") == cfg.merchant_id and not m["_revoked"] and m["exp"] > now
                    and m.get("issued_by") in ("config", "owner") and signer.verify(m)):
                return m["id"]
        return mid

    kit = Kit(commerce, llm, refunds, Autopilot(commerce, llm=llm), default_mandate_id=current_mandate)
    kit.live = live
    return kit


__all__ = ["build_kit", "ensure_agent_mandate", "budget_state", "check_open_mandate"]
