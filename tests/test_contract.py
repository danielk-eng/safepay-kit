import copy

from safepay.contract import check_tools
from safepay.fake_mcp import SCHEMAS, TOOLS


def real_tools():
    return [{"name": n, "inputSchema": copy.deepcopy(SCHEMAS[n])} for n in TOOLS]


def test_current_real_schema_is_compatible():
    r = check_tools(real_tools())
    assert r["status"] == "ok" and r["write_ok"] and r["reads_ok"]


def test_new_required_field_on_create_invoice_blocks_writes_only(env):
    tools = real_tools()
    tools[TOOLS.index("create_invoice")]["inputSchema"]["required"].append("customer_inn")
    assert check_tools(tools)["status"] == "write_blocked"
    env.mcp.list_tools = lambda: tools
    oid = env.com.create_checkout("anna", [{"sku": "single"}], mandate_id=env.mandate["id"]).data["order"]["order_id"]
    r = env.com.complete_checkout(oid)
    assert r.status == "contract_blocked" and env.store.get_order(oid)["status"] == "ready_for_payment"
    assert not env.mcp.invoices                                    # nothing was sent
    assert env.com.refresh_status(oid) is not None                 # reads still work


def test_missing_read_tool_degrades_but_writes_continue():
    tools = [t for t in real_tools() if t["name"] != "get_refunds"]
    r = check_tools(tools)
    assert r["status"] == "degraded" and r["write_ok"] and r["tools"]["get_refunds"]["problems"] == ["tool missing"]


def test_removed_field_we_send_blocks_writes():
    tools = real_tools()
    del tools[TOOLS.index("create_invoice")]["inputSchema"]["properties"]["cart"]
    assert check_tools(tools)["tools"]["create_invoice"]["problems"]


def test_unreachable_tools_list_is_unknown_not_blocking(env):
    def boom():
        raise RuntimeError("network")
    env.mcp.list_tools = boom
    st = env.com.contract.state(refresh=True)
    assert st["status"] == "unknown" and st["write_ok"]
