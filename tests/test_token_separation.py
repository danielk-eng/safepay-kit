"""MCP token (mcp.yookassa.ru, OAuth) and the REST shop secret key are different credentials; REST never
accepts the MCP token, and the MCP token alone never turns REST live."""
import pytest

from safepay.approvals import executor_from_env, rest_mode
from safepay.rest import RestError, YooKassaREST


def test_mcp_token_alone_does_not_enable_rest(monkeypatch):
    monkeypatch.delenv("YOOKASSA_SHOP_ID", raising=False)
    monkeypatch.delenv("YOOKASSA_SECRET_KEY", raising=False)
    monkeypatch.delenv("SAFEPAY_REST_MODE", raising=False)
    monkeypatch.setenv("YOOKASSA_MCP_TOKEN", "y0_mcp_oauth_token")
    assert rest_mode() == "mock"


def test_mcp_token_put_into_secret_slot_is_refused(monkeypatch):
    monkeypatch.setenv("YOOKASSA_MCP_TOKEN", "y0_mcp_oauth_token")
    monkeypatch.setenv("YOOKASSA_SHOP_ID", "123")
    monkeypatch.setenv("YOOKASSA_SECRET_KEY", "y0_mcp_oauth_token")
    monkeypatch.setenv("SAFEPAY_REST_MODE", "live")
    assert rest_mode() == "manual"                        # live requested, no valid REST key -> human executes
    assert executor_from_env().name == "manual"
    with pytest.raises(RestError):
        YooKassaREST("123", "y0_mcp_oauth_token")


def test_rest_requires_shop_secret_format(monkeypatch):
    monkeypatch.delenv("YOOKASSA_MCP_TOKEN", raising=False)
    with pytest.raises(RestError):
        YooKassaREST("123", "random-token")
    assert repr(YooKassaREST("123", "test_abc")) == "YooKassaREST(***)"
