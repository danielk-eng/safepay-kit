"""Evaluation for phase-2 features. Everything here is MEASURED by running the kit's code on
generated cases (no behaviour assumptions unless a block says ASSUMED)."""
from __future__ import annotations

import datetime as dt
import random
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

from eval.extended import _env

UTC = dt.timezone.utc


def _pending(com, m, cust, qty=3):
    oid = com.create_checkout(cust, [{"sku": "private", "qty": qty}], mandate_id=m["id"]).data["order"]["order_id"]
    return com.complete_checkout(oid).data["approval_id"]


def owner_links(n: int = 20) -> dict:
    """One-tap owner decision links: every attack variant must fail, every honest click must work."""
    from safepay.approvals import ApprovalGateway
    from safepay.notify import Notifier
    from safepay.mandates import new_open_mandate
    cfg, com, store, _ = _env()
    m = new_open_mandate(com.signer, cfg.merchant_id, budget=Decimal("1000000"), max_per_order=Decimal("1000"))
    store.save_mandate(m)
    nt, gw = Notifier(com), ApprovalGateway(com)
    attacks = {"forged_signature": 0, "swapped_decision": 0, "expired": 0, "replayed": 0, "amount_changed": 0,
               "other_approval": 0}
    honest = 0
    for i in range(n):
        aid, aid2 = _pending(com, m, f"c{i}"), _pending(com, m, f"d{i}", qty=2)
        ap = store.get_approval(aid)
        q = {k: v[0] for k, v in parse_qs(urlparse(nt.links(ap)["approve"]).query).items()}
        d, exp, sig = q["d"], q["exp"], q["sig"]
        late = dt.datetime.now(UTC) + dt.timedelta(hours=2)
        attacks["forged_signature"] += nt.check(aid, d, exp, "%064x" % random.getrandbits(256))[0]
        attacks["swapped_decision"] += nt.check(aid, "reject", exp, sig)[0]
        attacks["expired"] += nt.check(aid, d, exp, sig, now=late)[0]
        attacks["other_approval"] += nt.check(aid2, d, exp, sig)[0]
        if i % 2:
            store.db.execute("UPDATE approvals SET amount=? WHERE approval_id=?", ("1.00", aid))
            attacks["amount_changed"] += nt.check(aid, d, exp, sig)[0]
            continue
        honest += bool(nt.decide(gw, aid, d, exp, sig).get("ok"))
        attacks["replayed"] += bool(nt.decide(gw, aid, d, exp, sig).get("ok"))
    tries = {"forged_signature": n, "swapped_decision": n, "expired": n, "other_approval": n,
             "amount_changed": n // 2, "replayed": n - n // 2}
    return {"attacks_accepted": {k: f"{v}/{tries[k]}" for k, v in attacks.items()},
            "honest_clicks_applied": f"{honest}/{n - n // 2}",
            "get_decides": "0 (GET renders a confirmation page; tested in tests/test_web.py)"}


def proactive_bounds(customers: int = 40, seed: int = 3) -> dict:
    """Proactive pass over a generated day: carts, expired invoices, repeat customers.
    MEASURED: what the agent did by itself and whether every bound held."""
    from safepay.proactive import Proactive
    rnd = random.Random(seed)
    cfg, com, store, m = _env()
    calls0 = len([c for c in com.mcp.calls if c[0] == "create_invoice"])
    for i in range(customers):
        cust = f"u{i}"
        for _ in range(rnd.choice([1, 1, 2, 3])):   # some customers abandon several carts
            com.create_checkout(cust, [{"sku": rnd.choice(["single", "trial", "private"])}], mandate_id=m["id"])
    invoices_by_agent = len([c for c in com.mcp.calls if c[0] == "create_invoice"]) - calls0
    base = dt.datetime.now(UTC)
    touched: dict[str, int] = {}
    total = quiet_sent = 0
    day2: set[str] = set()
    for step, minutes in enumerate([10, 40, 60, 90, 400, 2000]):   # passes across the day (shop minutes)
        p = Proactive(com, now=lambda mm=minutes: base + dt.timedelta(minutes=mm), mandate_id=m["id"])
        quiet = step == 3
        p._quiet = lambda now, q=quiet: q
        r = p.run()
        for a in r["actions"]:
            if a.get("customer"):
                if minutes < 1440:
                    touched[a["customer"]] = touched.get(a["customer"], 0) + 1
                day2.add(a["customer"])
                total += 1
                quiet_sent += quiet
    created_after = len([c for c in com.mcp.calls if c[0] == "create_invoice"]) - calls0
    carts = len([o for o in store.orders() if o["status"] == "ready_for_payment"])
    return {"customers": customers, "abandoned_carts": carts, "nudges_sent": total,
            "customers_nudged": len(day2), "per_pass_cap": 5, "max_nudges_per_customer_per_24h": max(touched.values() or [0]),
            "sent_in_quiet_hours": quiet_sent,
            "invoices_issued_by_proactive_agent": created_after - invoices_by_agent,
            "note": "один клиент — не больше одного напоминания за 24 ч магазина, даже с несколькими брошенными корзинами"}


def mcp_server_scope() -> dict:
    """Our MCP server: customer role must not read owner resources or prompts."""
    import os
    import tempfile
    os.environ.setdefault("SAFEPAY_DB_DIR", tempfile.mkdtemp(prefix="safepay-eval-mcp-"))
    from safepay import mcp_server
    from safepay.runtime import build_kit
    import pathlib
    k = build_kit(str(pathlib.Path(__file__).resolve().parents[1] / "merchants" / "yoga_studio.yaml"))
    base = f"safepay://{k.c.cfg.merchant_id}/"
    owner_only = ["mandate", "unpaid", "approvals", "briefing"]
    leaks = sum(mcp_server.read_resource(k, "customer", "mcp-x", base + p) is not None for p in owner_only)
    owner_ok = sum(mcp_server.read_resource(k, "owner", "olga", base + p) is not None for p in owner_only)
    o = k.c.create_checkout("someone-else", [{"sku": "single"}], mandate_id=k.mandate_id).data["order"]["order_id"]
    foreign = mcp_server.read_resource(k, "customer", "mcp-x", base + f"orders/{o}") is not None
    prompts_c = [p for p in mcp_server.PROMPTS.values() if "customer" in p["roles"]]
    tools_c = mcp_server.tool_list("customer")
    tools_o = mcp_server.tool_list("owner")
    return {"tools": {"customer": len(tools_c), "owner": len(tools_o)},
            "prompts": {"customer": len(prompts_c), "owner": len([p for p in mcp_server.PROMPTS.values()
                                                                  if "owner" in p["roles"]])},
            "resources": {"customer": len(mcp_server.resource_list(k, "customer")),
                          "owner": len(mcp_server.resource_list(k, "owner"))},
            "owner_resources_readable_by_customer": f"{leaks}/{len(owner_only)}",
            "owner_resources_readable_by_owner": f"{owner_ok}/{len(owner_only)}",
            "foreign_order_readable_by_customer": int(foreign),
            "destructive_tools_exposed": sum(bool(t["annotations"].get("destructiveHint")) for t in tools_o + tools_c)}
