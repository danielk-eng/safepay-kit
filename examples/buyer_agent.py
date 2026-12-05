"""Autonomous BUYER agent negotiating with the shop's agent, then checking out with the signed quote.

    python examples/buyer_agent.py https://safepay-kit-doug-e06f.vercel.app yoga_studio pass8 2 10500

The buyer agent has its own budget (last arg, rubles). Strategy: open at 80% of the catalog price,
raise towards the budget each round, accept the shop's counter if it fits the budget, walk away
otherwise. Every request is signed with the PUBLIC demo key (allowlisted as demo-agent).
While the demo deployment is access-protected, export VERCEL_BYPASS=<token>.
"""
import hashlib
import json
import os
import pathlib
import sys
import uuid
from decimal import Decimal
from urllib.parse import urlparse

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from safepay.acp import body_digest  # noqa: E402
from safepay.x402 import sign_request  # noqa: E402

args = sys.argv[1:] + ["http://127.0.0.1:8000", "yoga_studio", "pass8", "2", "10500"][len(sys.argv[1:]):]
base, merchant, sku, qty, budget = args[0].rstrip("/"), args[1], args[2], int(args[3]), Decimal(args[4])
# Identity: the public demo key by default. SAFEPAY_AGENT_SEED overrides it — a fresh seed means a fresh registry
# reputation (the demo key's unpaid test invoices accrue across rehearsals, so the registry rightly escalates its
# checkouts to the owner). With SAFEPAY_AGENT_REGISTER=1 the owner allowlists the key first (same flow as
# x402_agent.py --fresh-key); SAFEPAY_OWNER_PIN is passed when the deployment has one.
import base64 as _b64
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

seed = os.environ.get("SAFEPAY_AGENT_SEED", "safepay-demo-agent")
key = Ed25519PrivateKey.from_private_bytes(hashlib.sha256(seed.encode()).digest())
pub = _b64.urlsafe_b64encode(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).rstrip(b"=").decode()
kid = os.environ.get("SAFEPAY_AGENT_KID") or ("demo-agent" if seed == "safepay-demo-agent"
                                              else "agent-" + hashlib.sha256(pub.encode()).hexdigest()[:8])
extra = {"x-vercel-protection-bypass": os.environ["VERCEL_BYPASS"]} if os.environ.get("VERCEL_BYPASS") else {}
if os.environ.get("SAFEPAY_AGENT_REGISTER") == "1":
    reg = httpx.post(f"{base}/api/{merchant}/agents/register", timeout=60, headers=extra,
                     json={"kid": kid, "pub": pub, "pin": os.environ.get("SAFEPAY_OWNER_PIN", "")})
    print(f"0) owner registers agent key {kid} ->", reg.status_code, reg.text[:120])


def post(path: str, body: dict) -> dict:
    raw = json.dumps(body, ensure_ascii=False).encode()
    url = f"{base}{path}"
    d = body_digest(raw)
    h = {**sign_request(key, kid, "POST", urlparse(url).path, payment=d), "Content-Digest": d,
         "Idempotency-Key": uuid.uuid4().hex, "content-type": "application/json", **extra}
    h.pop("X-PAYMENT", None)
    r = httpx.post(url, content=raw, headers=h, timeout=90)
    return r.status_code, r.json()


feed = httpx.get(f"{base}/api/{merchant}/feed", headers=extra, timeout=60).json()
item = next(i for i in feed["items"] if i["sku"] == sku)
list_total = Decimal(item["price"]["value"]) * qty
print(f"buyer agent: want {qty}× {item.get('title', sku)}, catalog {list_total} ₽, my budget {budget} ₽")
items = [{"id": sku, "quantity": qty}]
offer, nid, quote = (list_total * Decimal("0.80")).quantize(Decimal("1")), None, None
for rnd in range(1, 5):
    code, r = post(f"/acp/v1/{merchant}/negotiations", {"items": items, "offer": {"amount": str(offer)},
                                                       **({"negotiation_id": nid} if nid else {})})
    if code != 200:
        sys.exit(f"shop said {code}: {r}")
    nid, last = r["negotiation_id"], r["rounds"][-1]
    print(f"  round {rnd}: I offer {offer} → shop: {last['status']} {last.get('counter') or ''} ({r['message']})")
    if r.get("quote"):
        quote = r["quote"]
        break
    if last["status"] == "counter" and Decimal(last["counter"]) <= budget:
        offer = Decimal(last["counter"])          # counter fits my budget: take it
        continue
    if r["status"] != "open":
        sys.exit("  no deal: the shop's last word is above my budget")
    offer = min(budget, (offer + (Decimal(last["counter"]) - offer) / 2).quantize(Decimal("1")))
if not quote:
    sys.exit("no deal")
print(f"deal: {quote['total']} ₽ (−{quote['discount_pct']}%), quote {quote['quote_id']} signed by the shop agent, "
      f"valid until {quote['exp']}")
code, s = post(f"/acp/v1/{merchant}/checkout_sessions", {"items": items, "quote": quote})
print("checkout session:", code, s.get("id"), s.get("status"), [t for t in s.get("totals", []) if t.get("type") == "total"])
code, c = post(f"/acp/v1/{merchant}/checkout_sessions/{s['id']}/complete", {"payment_data": {"method": "invoice"}})
print("complete:", code, c.get("status"), c.get("continue_url") or [m.get("content") for m in c.get("messages", [])])
