# Open agentic checkout API

Any external shopping agent can buy from a SafePay Kit merchant over plain HTTPS,
without our chat UI and without MCP. Each session runs through the same guarded core as the chat agent:
intent mandate → risk scoring → cart mandate → intent store (one payment object per session) → ledger → events.

This is our own open endpoint. It borrows the session lifecycle and conventions from public agentic-commerce
drafts (minor units, `Idempotency-Key`, `Request-Id`, `messages[]`). It does **not** claim compatibility
with any card network's or AI platform's checkout or token scheme.

| Method | Path | What it does |
|---|---|---|
| POST | `/acp/v1/{merchant}/checkout_sessions` | create a session `{items:[{id, quantity}], buyer:{email}}` |
| GET | `/acp/v1/{merchant}/checkout_sessions/{id}` | read it (polls YooKassa while awaiting payment) |
| POST | `/acp/v1/{merchant}/checkout_sessions/{id}` | update items or buyer |
| POST | `/acp/v1/{merchant}/checkout_sessions/{id}/complete` | issue the payment: `payment_data.method` = `invoice` (MCP create_invoice) or `card` (payment + 54-FZ receipt, needs `buyer.email`) |
| POST | `/acp/v1/{merchant}/checkout_sessions/{id}/cancel` | cancel before a payment object exists |

The schema is in `/openapi.json` under the tag *agentic checkout*.

**Statuses:** `ready_for_payment` → `requires_approval` (outside the mandate or high risk: the owner decides)
→ `awaiting_payment` (`continue_url` = the YooKassa payment page) → `completed` | `canceled` | `expired`.

**Idempotency:** every POST needs `Idempotency-Key`. The same key with the same body replays the stored response
(`_replayed: true`). The same key with a different body returns 409 `idempotency_conflict`.

**Agent identity (strongest first):**
1. Ed25519 signature. Use the headers `X-Agent-Key-Id`, `X-Agent-Created`, `X-Agent-Nonce`, `X-Agent-Signature`
   and `Content-Digest: sha-256=<base64>`. The signature covers `METHOD\npath\ncreated\nnonce\ncontent-digest`.
   Nonces are single-use and the allowed clock skew is 5 minutes. Keys come from the merchant yaml `x402.agents`.
2. `Authorization: Bearer <token>` from `SAFEPAY_MCP_TOKENS`.
3. Anonymous, only if `acp.allow_anonymous` is set (it is on for the demo).

An agent can only see its own sessions. Another agent's session returns 404.

```bash
B=https://<host>/acp/v1/online_school/checkout_sessions
curl -s $B -H 'Idempotency-Key: k1' -H 'content-type: application/json' \
  -d '{"items":[{"id":"course-seo","quantity":1}],"buyer":{"email":"buyer@example.com"}}'
curl -s $B/cs_SP-XXXXXX/complete -H 'Idempotency-Key: k2' -H 'content-type: application/json' \
  -d '{"payment_data":{"method":"invoice"}}'
```
