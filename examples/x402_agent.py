"""External agent buying a resource through the SafePay x402 adapter.

    python examples/x402_agent.py https://safepay-kit-doug-e06f.vercel.app yoga_studio trial --fresh-key

--fresh-key  a new Ed25519 key for this run: the owner registers it (POST /api/{m}/agents/register,
             SAFEPAY_OWNER_PIN if the deployment has one), so each demo run is a new agent with a clean
             history in «Агенты покупателей». Pass the same --key-seed to reuse one agent across runs/businesses.
default      the PUBLIC demo key (seed "safepay-demo-agent", allowlisted as demo-agent in merchants/*.yaml);
             its unpaid demo invoices accumulate, so after a few runs the registry rightly sends it to the owner.
While the demo deployment is access-protected, export VERCEL_BYPASS=<token> to add the bypass header.
"""
import argparse
import base64
import hashlib
import json
import os
import pathlib
import sys
from urllib.parse import urlparse

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from safepay.x402 import sign_request  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("base", nargs="?", default="http://127.0.0.1:8000")
ap.add_argument("merchant", nargs="?", default="yoga_studio")
ap.add_argument("sku", nargs="?", default="trial")
ap.add_argument("--fresh-key", action="store_true", help="new key per run, registered by the owner")
ap.add_argument("--key-seed", help="deterministic key from this seed (registered by the owner)")
a = ap.parse_args()

extra = {"x-vercel-protection-bypass": os.environ["VERCEL_BYPASS"]} if os.environ.get("VERCEL_BYPASS") else {}
base = a.base.rstrip("/")
if a.fresh_key or a.key_seed:
    seed = a.key_seed.encode() if a.key_seed else os.urandom(32)
    key = Ed25519PrivateKey.from_private_bytes(hashlib.sha256(seed).digest())
    pub = base64.urlsafe_b64encode(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode().rstrip("=")
    kid = "agent-" + hashlib.sha256(pub.encode()).hexdigest()[:8]
    reg = httpx.post(f"{base}/api/{a.merchant}/agents/register", timeout=60, headers=extra,
                     json={"kid": kid, "pub": pub, "pin": os.environ.get("SAFEPAY_OWNER_PIN", "")})
    print("0) owner registers agent key ->", reg.status_code, reg.text[:200])
else:
    key = Ed25519PrivateKey.from_private_bytes(hashlib.sha256(b"safepay-demo-agent").digest())
    kid = "demo-agent"

url = f"{base}/x402/{a.merchant}/{a.sku}"
path = urlparse(url).path
print("1) unsigned GET ->", httpx.get(url, headers=extra, timeout=60).status_code, "(signature required)")
r = httpx.get(url, headers={**sign_request(key, kid, "GET", path), **extra}, timeout=60)
print(r.status_code, json.dumps(r.json(), ensure_ascii=False, indent=1))
if r.status_code == 402:
    oid = r.json()["accepts"][0]["orderId"]
    r2 = httpx.get(url, headers={**sign_request(key, kid, "GET", path, payment=oid), **extra}, timeout=60)
    print(r2.status_code, json.dumps(r2.json(), ensure_ascii=False, indent=1))
