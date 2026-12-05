"""External agent buying a resource through the SafePay x402 adapter.

    python examples/x402_agent.py https://safepay-kit-doug-e06f.vercel.app yoga_studio trial

Uses the PUBLIC demo key (seed "safepay-demo-agent", allowlisted as demo-agent in merchants/*.yaml).
"""
import hashlib
import json
import pathlib
import sys
from urllib.parse import urlparse

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from safepay.x402 import sign_request  # noqa: E402

base, merchant, sku = (sys.argv[1:4] + ["http://127.0.0.1:8000", "yoga_studio", "trial"][len(sys.argv[1:4]):])
key = Ed25519PrivateKey.from_private_bytes(hashlib.sha256(b"safepay-demo-agent").digest())
url = f"{base.rstrip('/')}/x402/{merchant}/{sku}"
path = urlparse(url).path

r = httpx.get(url, headers=sign_request(key, "demo-agent", "GET", path), timeout=60)
print(r.status_code, json.dumps(r.json(), ensure_ascii=False, indent=1))
if r.status_code == 402:
    oid = r.json()["accepts"][0]["orderId"]
    r2 = httpx.get(url, headers=sign_request(key, "demo-agent", "GET", path, payment=oid), timeout=60)
    print(r2.status_code, json.dumps(r2.json(), ensure_ascii=False, indent=1))
