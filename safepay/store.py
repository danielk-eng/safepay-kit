"""Durable state: checkouts, intents, events, ledger, mandates, approvals, audit.

SQLite (local, tests) or Postgres (production) through safepay.db.DB.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import uuid
from decimal import Decimal
from typing import Any

from .db import DB

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
  order_id TEXT PRIMARY KEY,
  intent_key TEXT UNIQUE,
  customer TEXT NOT NULL,
  cart TEXT NOT NULL,
  cart_hash TEXT NOT NULL,
  amount TEXT NOT NULL,
  currency TEXT NOT NULL,
  invoice_id TEXT,
  payment_id TEXT,
  url TEXT,
  mandate_id TEXT,
  status TEXT NOT NULL,
  expires_at TEXT,
  reminders_sent INTEGER NOT NULL DEFAULT 0,
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS intents (
  key TEXT PRIMARY KEY,
  order_id TEXT NOT NULL,
  op TEXT NOT NULL,
  request_hash TEXT NOT NULL,
  state TEXT NOT NULL,
  yk_object_id TEXT,
  response TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source TEXT NOT NULL,
  object_type TEXT NOT NULL,
  object_id TEXT NOT NULL,
  status TEXT NOT NULL,
  order_id TEXT,
  payload TEXT NOT NULL,
  sig TEXT NOT NULL,
  received_at TEXT NOT NULL,
  UNIQUE (object_id, status)
);
CREATE TABLE IF NOT EXISTS ledger (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_id TEXT NOT NULL,
  mandate_id TEXT,
  type TEXT NOT NULL,
  amount TEXT NOT NULL,
  ref TEXT,
  ts TEXT NOT NULL,
  UNIQUE (order_id, type, ref)
);
CREATE TABLE IF NOT EXISTS approvals (
  approval_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  order_id TEXT NOT NULL,
  amount TEXT NOT NULL,
  reason TEXT NOT NULL,
  recommendation TEXT NOT NULL,
  rationale TEXT NOT NULL,
  status TEXT NOT NULL,
  requested_by TEXT,
  decided_by TEXT,
  created_at TEXT NOT NULL,
  decided_at TEXT
);
CREATE TABLE IF NOT EXISTS mandates (
  mandate_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  parent_id TEXT,
  body TEXT NOT NULL,
  revoked INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency (
  key TEXT PRIMARY KEY,
  result TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS nonces (
  key TEXT PRIMARY KEY,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  data TEXT NOT NULL,
  prev_hash TEXT NOT NULL,
  hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  customer TEXT NOT NULL,
  text TEXT NOT NULL
)
"""

SECRET_KEYS = {"authorization", "token", "secret", "password", "api_key", "sig", "private_key"}


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _scrub(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: ("***" if k.lower() in SECRET_KEYS else _scrub(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub(v) for v in obj]
    return obj


def _j(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)


class Store:
    def __init__(self, path: str = ":memory:", namespace: str = "default"):
        self.db = DB(path, namespace)
        self.db.script(SCHEMA)
        for col, decl in (("flow", "TEXT"), ("extra", "TEXT")):
            self.db.add_column("orders", col, decl)
        for col in ("currency", "cart_hash", "detail"):
            self.db.add_column("approvals", col, "TEXT")

    # --- checkouts ------------------------------------------------------
    def create_order(self, intent_key: str, customer: str, cart: list[dict], cart_hash: str,
                     amount: str, currency: str, mandate_id: str | None = None,
                     status: str = "ready_for_payment") -> tuple[dict, bool]:
        """Insert a checkout or return the existing one for this intent key. (order, created?)"""
        oid = "SP-" + uuid.uuid4().hex[:6].upper()
        ts = now_iso()
        n = self.db.execute(
            "INSERT OR IGNORE INTO orders(order_id,intent_key,customer,cart,cart_hash,amount,currency,mandate_id,"
            "status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (oid, intent_key, customer, _j(cart), cart_hash, amount, currency, mandate_id, status, ts, ts))
        if n == 1:
            return self.get_order(oid), True
        row = self.db.one("SELECT * FROM orders WHERE intent_key=?", (intent_key,))
        return self._order(row), False

    @staticmethod
    def _order(row) -> dict:
        d = dict(row)
        d["cart"] = json.loads(d["cart"])
        d["extra"] = json.loads(d["extra"]) if d.get("extra") else {}
        d["flow"] = d.get("flow") or "invoice"
        return d

    def update_order(self, order_id: str, **fields) -> dict:
        if isinstance(fields.get("extra"), dict):
            fields["extra"] = _j(fields["extra"])
        fields["updated_at"] = now_iso()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE orders SET {cols}, version=version+1 WHERE order_id=?", (*fields.values(), order_id))
        return self.get_order(order_id)

    def cas_status(self, order_id: str, expected: str, new: str, **fields) -> bool:
        """Compare-and-set status transition; False if another worker moved it first."""
        if isinstance(fields.get("extra"), dict):
            fields["extra"] = _j(fields["extra"])
        fields["status"] = new
        fields["updated_at"] = now_iso()
        cols = ", ".join(f"{k}=?" for k in fields)
        n = self.db.execute(f"UPDATE orders SET {cols}, version=version+1 WHERE order_id=? AND status=?",
                            (*fields.values(), order_id, expected))
        return n == 1

    def get_order(self, order_id: str) -> dict | None:
        row = self.db.one("SELECT * FROM orders WHERE order_id=?", (order_id,))
        return self._order(row) if row else None

    def order_by_invoice(self, invoice_id: str) -> dict | None:
        row = self.db.one("SELECT * FROM orders WHERE invoice_id=?", (invoice_id,))
        return self._order(row) if row else None

    def orders(self, status: str | None = None, customer: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM orders WHERE 1=1", []
        if status:
            q += " AND status=?"
            args.append(status)
        if customer:
            q += " AND customer=?"
            args.append(customer)
        return [self._order(r) for r in self.db.all(q + " ORDER BY created_at", args)]

    def orders_by_mandate(self, mandate_id: str) -> list[dict]:
        return [self._order(r) for r in self.db.all("SELECT * FROM orders WHERE mandate_id=?", (mandate_id,))]

    # --- intents (G3) ---------------------------------------------------
    def claim_intent(self, key: str, order_id: str, op: str, request_hash: str) -> tuple[dict, bool]:
        ts = now_iso()
        n = self.db.execute("INSERT OR IGNORE INTO intents(key,order_id,op,request_hash,state,created_at,updated_at)"
                            " VALUES(?,?,?,?,?,?,?)", (key, order_id, op, request_hash, "started", ts, ts))
        return self.get_intent(key), n == 1

    def finish_intent(self, key: str, state: str, yk_object_id: str | None = None, response: dict | None = None):
        self.db.execute("UPDATE intents SET state=?, yk_object_id=COALESCE(?,yk_object_id), response=?, updated_at=?"
                        " WHERE key=?", (state, yk_object_id, _j(response) if response is not None else None,
                                         now_iso(), key))

    def get_intent(self, key: str) -> dict | None:
        return self.db.one("SELECT * FROM intents WHERE key=?", (key,))

    def intents(self, order_id: str | None = None) -> list[dict]:
        if order_id:
            return self.db.all("SELECT * FROM intents WHERE order_id=? ORDER BY created_at", (order_id,))
        return self.db.all("SELECT * FROM intents ORDER BY created_at")

    # --- events (G5) ----------------------------------------------------
    def add_event(self, source: str, object_type: str, object_id: str, status: str, order_id: str | None,
                  payload: dict, sig: str) -> bool:
        n = self.db.execute("INSERT OR IGNORE INTO events(source,object_type,object_id,status,order_id,payload,sig,"
                            "received_at) VALUES(?,?,?,?,?,?,?,?)",
                            (source, object_type, object_id, status, order_id, _j(payload), sig, now_iso()))
        return n == 1

    def events(self, limit: int = 100) -> list[dict]:
        return self.db.all("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))

    # --- ledger (G2/G8) ---------------------------------------------------
    def post(self, order_id: str, type_: str, amount: str, mandate_id: str | None = None, ref: str = "") -> bool:
        n = self.db.execute("INSERT OR IGNORE INTO ledger(order_id,mandate_id,type,amount,ref,ts) VALUES(?,?,?,?,?,?)",
                            (order_id, mandate_id, type_, amount, ref, now_iso()))
        return n == 1

    def ledger(self, mandate_id: str | None = None, order_id: str | None = None) -> list[dict]:
        q, a = "SELECT * FROM ledger WHERE 1=1", []
        if mandate_id:
            q += " AND mandate_id=?"
            a.append(mandate_id)
        if order_id:
            q += " AND order_id=?"
            a.append(order_id)
        return self.db.all(q + " ORDER BY id", a)

    def balances(self, mandate_id: str) -> dict[str, Decimal]:
        s: dict[str, Decimal] = {}
        for e in self.ledger(mandate_id=mandate_id):
            s[e["type"]] = s.get(e["type"], Decimal(0)) + Decimal(e["amount"])
        return s

    # --- approvals (G6) ---------------------------------------------------
    def add_approval(self, kind: str, order_id: str, amount: str, reason: str, recommendation: str,
                     rationale: str, requested_by: str = "agent", currency: str | None = None,
                     cart_hash: str | None = None) -> dict:
        """An approval binds the exact effect: amount, currency and (for checkouts) the cart hash."""
        aid = "AP-" + uuid.uuid4().hex[:6].upper()
        self.db.execute("INSERT INTO approvals(approval_id,kind,order_id,amount,reason,recommendation,rationale,status,"
                        "requested_by,created_at,currency,cart_hash) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (aid, kind, order_id, amount, reason, recommendation, rationale, "pending", requested_by,
                         now_iso(), currency, cart_hash))
        return self.get_approval(aid)

    def set_approval_detail(self, aid: str, detail: dict) -> None:
        self.db.execute("UPDATE approvals SET detail=? WHERE approval_id=?", (_j(detail), aid))

    def get_approval(self, aid: str) -> dict | None:
        return self.db.one("SELECT * FROM approvals WHERE approval_id=?", (aid,))

    def approvals(self, status: str | None = None) -> list[dict]:
        if status:
            return self.db.all("SELECT * FROM approvals WHERE status=? ORDER BY created_at", (status,))
        return self.db.all("SELECT * FROM approvals ORDER BY created_at")

    def set_approval(self, aid: str, status: str, decided_by: str | None = None) -> dict:
        self.db.execute("UPDATE approvals SET status=?, decided_by=COALESCE(?,decided_by), decided_at=? "
                        "WHERE approval_id=?", (status, decided_by, now_iso(), aid))
        return self.get_approval(aid)

    def cas_approval(self, aid: str, expected: str, new: str, decided_by: str) -> bool:
        n = self.db.execute("UPDATE approvals SET status=?, decided_by=?, decided_at=? WHERE approval_id=? AND status=?",
                            (new, decided_by, now_iso(), aid, expected))
        return n == 1

    # --- mandates (G1) ----------------------------------------------------
    def save_mandate(self, mandate: dict) -> None:
        body = {k: v for k, v in mandate.items() if not k.startswith("_")}
        vct = mandate.get("vct", "")
        kind = ("cart" if "cart" in vct or "checkout" in vct else "recurring" if "recurring" in vct else "intent")
        if self.db.one("SELECT mandate_id FROM mandates WHERE mandate_id=?", (mandate["id"],)):
            self.db.execute("UPDATE mandates SET body=? WHERE mandate_id=?", (_j(body), mandate["id"]))
        else:
            self.db.execute("INSERT INTO mandates(mandate_id,kind,parent_id,body,revoked,created_at) VALUES(?,?,?,?,0,?)",
                            (mandate["id"], kind, mandate.get("intent_mandate_id"), _j(body), now_iso()))

    def _m(self, row) -> dict:
        m = json.loads(row["body"])
        m["_revoked"] = bool(row["revoked"])
        return m

    def get_mandate(self, mandate_id: str) -> dict | None:
        row = self.db.one("SELECT * FROM mandates WHERE mandate_id=?", (mandate_id,))
        return self._m(row) if row else None

    def mandates(self, kind: str = "intent") -> list[dict]:
        return [self._m(r) for r in self.db.all("SELECT * FROM mandates WHERE kind=? ORDER BY created_at", (kind,))]

    def revoke_mandate(self, mandate_id: str) -> None:
        self.db.execute("UPDATE mandates SET revoked=1 WHERE mandate_id=?", (mandate_id,))

    # --- idempotency / nonces --------------------------------------------
    def idem_get(self, key: str) -> dict | None:
        row = self.db.one("SELECT result FROM idempotency WHERE key=?", (key,))
        return json.loads(row["result"]) if row else None

    def idem_put(self, key: str, result: dict) -> None:
        self.db.execute("INSERT OR IGNORE INTO idempotency(key,result,created_at) VALUES(?,?,?)",
                        (key, _j(result), now_iso()))

    def use_nonce(self, key: str) -> bool:
        return self.db.execute("INSERT OR IGNORE INTO nonces(key,created_at) VALUES(?,?)", (key, now_iso())) == 1

    # --- key/value (REST mock state, subscriptions, settings) ---------------
    def kv_get(self, key: str, default=None):
        row = self.db.one("SELECT value FROM kv WHERE key=?", (key,))
        return json.loads(row["value"]) if row else default

    def kv_put(self, key: str, value) -> None:
        if self.db.execute("UPDATE kv SET value=?, updated_at=? WHERE key=?", (_j(value), now_iso(), key)) == 0:
            self.db.execute("INSERT OR IGNORE INTO kv(key,value,updated_at) VALUES(?,?,?)", (key, _j(value), now_iso()))

    def kv_prefix(self, prefix: str) -> dict:
        return {r["key"]: json.loads(r["value"]) for r in
                self.db.all("SELECT key, value FROM kv WHERE key LIKE ? ORDER BY key", (prefix + "%",))}

    # --- outbox -----------------------------------------------------------
    def send(self, customer: str, text: str) -> None:
        self.db.execute("INSERT INTO outbox(ts,customer,text) VALUES(?,?,?)", (now_iso(), customer, text))

    def outbox(self, customer: str | None = None) -> list[dict]:
        if customer:
            return self.db.all("SELECT * FROM outbox WHERE customer=? ORDER BY id", (customer,))
        return self.db.all("SELECT * FROM outbox ORDER BY id")

    # --- audit ------------------------------------------------------------
    def audit(self, actor: str, action: str, data: dict | None = None) -> str:
        payload = _j(_scrub(data or {}))
        with self.db.atomic(lock_id=42):
            last = self.db.one("SELECT hash FROM audit ORDER BY seq DESC LIMIT 1")
            prev = last["hash"] if last else "0" * 64
            ts = now_iso()
            h = hashlib.sha256(f"{prev}|{ts}|{actor}|{action}|{payload}".encode()).hexdigest()
            self.db.execute("INSERT INTO audit(ts,actor,action,data,prev_hash,hash) VALUES(?,?,?,?,?,?)",
                            (ts, actor, action, payload, prev, h))
        return h

    def audit_get(self, event_hash: str) -> dict | None:
        return self.db.one("SELECT * FROM audit WHERE hash=?", (event_hash,))

    def audit_log(self, limit: int = 200) -> list[dict]:
        return self.db.all("SELECT * FROM audit ORDER BY seq DESC LIMIT ?", (limit,))

    def verify_audit(self) -> bool:
        prev = "0" * 64
        for r in self.db.all("SELECT * FROM audit ORDER BY seq"):
            h = hashlib.sha256(f"{prev}|{r['ts']}|{r['actor']}|{r['action']}|{r['data']}".encode()).hexdigest()
            if r["prev_hash"] != prev or r["hash"] != h:
                return False
            prev = h
        return True


def store_for(merchant_id: str) -> Store:
    """Postgres when DATABASE_URL(_UNPOOLED) is set (Vercel + Neon), else a local SQLite file."""
    url = os.environ.get("DATABASE_URL_UNPOOLED") or os.environ.get("DATABASE_URL")
    if url and url.startswith(("postgres://", "postgresql://")):
        import sys
        import time
        for attempt in range(3):
            try:
                return Store(url, namespace=merchant_id)
            except Exception as e:  # keep the demo alive; the state endpoint shows the fallback
                print(f"safepay: postgres attempt {attempt + 1} failed ({type(e).__name__})", file=sys.stderr)
                time.sleep(0.5 * (attempt + 1))
        print("safepay: postgres unavailable, falling back to sqlite", file=sys.stderr)
    db_dir = os.environ.get("SAFEPAY_DB_DIR", "/tmp")
    return Store(os.path.join(db_dir, f"safepay-{merchant_id}.db"), namespace=merchant_id)
