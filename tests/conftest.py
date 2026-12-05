import pathlib
import sys
from decimal import Decimal

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from safepay.commerce import Commerce  # noqa: E402
from safepay.config import load_config  # noqa: E402
from safepay.fake_mcp import FakeYooKassaMCP  # noqa: E402
from safepay.mandates import MandateSigner, new_open_mandate  # noqa: E402
from safepay.store import Store  # noqa: E402


@pytest.fixture
def cfg():
    return load_config(ROOT / "merchants" / "yoga_studio.yaml")


@pytest.fixture
def env(cfg):
    mcp, store, signer = FakeYooKassaMCP(), Store(), MandateSigner("test-key")
    com = Commerce(cfg, mcp, store, signer)
    mandate = new_open_mandate(signer, cfg.merchant_id, budget=Decimal("10000"), max_per_order=Decimal("6000"))
    store.save_mandate(mandate)
    return type("Env", (), {"cfg": cfg, "mcp": mcp, "store": store, "signer": signer, "com": com,
                            "mandate": mandate})


@pytest.fixture(autouse=True)
def _reset_ip_rate_limit():
    """Every test starts with an empty in-memory per-IP limiter (tests share one TestClient IP)."""
    try:
        from safepay import web
        web._hits.clear()
    except Exception:
        pass
    yield
