"""SQLite state: orders, owner approvals and a hash-chained audit log."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import sqlite3
import threading
import uuid
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
  order_id TEXT PRIMARY KEY,
  intent_key TEXT UNIQUE,
  customer TEXT NOT NULL,
  cart TEXT NOT NULL,              -- canonical JSON [{sku,title,price,qty}]
  cart_hash TEXT NOT NULL,
  amount TEXT NOT NULL,
  currency TEXT NOT NULL,
  invoice_id TEXT,
  payment_id TEXT,
  url TEXT,
  mandate_id TEXT,
  status TEXT NOT NULL,            -- open | needs_approval | creating | uncertain | pending | paid | expired | failed | refunded
  expires_at TEXT,
  reminders_sent INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
  approval_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,               -- refund | checkout (outside mandate)
  order_id TEXT NOT NULL,
  amount TEXT NOT NULL,
  reason TEXT NOT NULL,
  recommendation TEXT NOT NULL,     -- approve | deny | partial
  rationale TEXT NOT NULL,
  status TEXT NOT NULL,             -- pending | approved | rejected | executed | waiting_manual | failed
  decided_by TEXT,
  created_at TEXT NOT NULL,
  decided_at TEXT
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
CREATE TABLE IF NOT EXISTS mandates (
  mandate_id TEXT PRIMARY KEY,
  body TEXT NOT NULL,              -- signed JSON (see mandates.py)
  revoked INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency (
  key TEXT PRIMARY KEY,
  result TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  customer TEXT NOT NULL,
  text TEXT NOT NULL
);
"""

SECRET_KEYS = {"authorization", "token", "secret", "password", "api_key"}


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _scrub(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: ("***" if k.lower() in SECRET_KEYS else _scrub(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub(v) for v in obj]
    return obj


class Store:
    def __init__(self, path: str = ":memory:"):
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._db.executescript(SCHEMA)

    # --- orders -------------------------------------------------------
    def create_order(self, intent_key: str, customer: str, cart: list[dict], cart_hash: str,
                     amount: str, currency: str, mandate_id: str | None = None,
                     status: str = "open") -> tuple[dict, bool]:
        """Insert a new checkout or return the existing one for this intent. (order, created?)"""
        with self._lock:
            row = self._db.execute("SELECT * FROM orders WHERE intent_key=?", (intent_key,)).fetchone()
            if row:
                return self._order(row), False
            oid = "SP-" + uuid.uuid4().hex[:6].upper()
            ts = now_iso()
            self._db.execute(
                "INSERT INTO orders(order_id,intent_key,customer,cart,cart_hash,amount,currency,mandate_id,"
                "status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (oid, intent_key, customer, json.dumps(cart, ensure_ascii=False, sort_keys=True), cart_hash,
                 amount, currency, mandate_id, status, ts, ts))
            self._db.commit()
            return self.get_order(oid), True

    @staticmethod
    def _order(row) -> dict:
        d = dict(row)
        d["cart"] = json.loads(d["cart"])
        return d

    def update_order(self, order_id: str, **fields) -> dict:
        with self._lock:
            fields["updated_at"] = now_iso()
            cols = ", ".join(f"{k}=?" for k in fields)
            self._db.execute(f"UPDATE orders SET {cols} WHERE order_id=?", (*fields.values(), order_id))
            self._db.commit()
            return self.get_order(order_id)

    def get_order(self, order_id: str) -> dict | None:
        row = self._db.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        return self._order(row) if row else None

    def orders(self, status: str | None = None, customer: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM orders WHERE 1=1", []
        if status:
            q += " AND status=?"
            args.append(status)
        if customer:
            q += " AND customer=?"
            args.append(customer)
        return [self._order(r) for r in self._db.execute(q + " ORDER BY created_at", args)]

    def orders_by_mandate(self, mandate_id: str) -> list[dict]:
        rows = self._db.execute("SELECT * FROM orders WHERE mandate_id=?", (mandate_id,))
        return [self._order(r) for r in rows]

    # --- mandates -----------------------------------------------------
    def save_mandate(self, mandate: dict) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO mandates(mandate_id,body,revoked,created_at) VALUES(?,?,0,?)",
                             (mandate["id"], json.dumps(mandate, ensure_ascii=False, sort_keys=True), now_iso()))
            self._db.commit()

    def get_mandate(self, mandate_id: str) -> dict | None:
        row = self._db.execute("SELECT * FROM mandates WHERE mandate_id=?", (mandate_id,)).fetchone()
        if not row:
            return None
        m = json.loads(row["body"])
        m["_revoked"] = bool(row["revoked"])
        return m

    def mandates(self) -> list[dict]:
        out = []
        for r in self._db.execute("SELECT * FROM mandates ORDER BY created_at"):
            m = json.loads(r["body"])
            m["_revoked"] = bool(r["revoked"])
            out.append(m)
        return out

    def revoke_mandate(self, mandate_id: str) -> None:
        with self._lock:
            self._db.execute("UPDATE mandates SET revoked=1 WHERE mandate_id=?", (mandate_id,))
            self._db.commit()

    # --- idempotency --------------------------------------------------
    def idem_get(self, key: str) -> dict | None:
        row = self._db.execute("SELECT result FROM idempotency WHERE key=?", (key,)).fetchone()
        return json.loads(row["result"]) if row else None

    def idem_put(self, key: str, result: dict) -> None:
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO idempotency(key,result,created_at) VALUES(?,?,?)",
                             (key, json.dumps(result, ensure_ascii=False, default=str), now_iso()))
            self._db.commit()

    # --- approvals ----------------------------------------------------
    def add_approval(self, kind: str, order_id: str, amount: str, reason: str,
                     recommendation: str, rationale: str) -> dict:
        with self._lock:
            aid = "AP-" + uuid.uuid4().hex[:6].upper()
            self._db.execute(
                "INSERT INTO approvals(approval_id,kind,order_id,amount,reason,recommendation,rationale,status,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (aid, kind, order_id, amount, reason, recommendation, rationale, "pending", now_iso()))
            self._db.commit()
            return self.get_approval(aid)

    def get_approval(self, aid: str) -> dict | None:
        row = self._db.execute("SELECT * FROM approvals WHERE approval_id=?", (aid,)).fetchone()
        return dict(row) if row else None

    def approvals(self, status: str | None = None) -> list[dict]:
        if status:
            rows = self._db.execute("SELECT * FROM approvals WHERE status=? ORDER BY created_at", (status,))
        else:
            rows = self._db.execute("SELECT * FROM approvals ORDER BY created_at")
        return [dict(r) for r in rows]

    def set_approval(self, aid: str, status: str, decided_by: str | None = None) -> dict:
        with self._lock:
            self._db.execute("UPDATE approvals SET status=?, decided_by=COALESCE(?,decided_by), decided_at=? "
                             "WHERE approval_id=?", (status, decided_by, now_iso(), aid))
            self._db.commit()
            return self.get_approval(aid)

    # --- outbox (messages the agent sends on its own) -----------------
    def send(self, customer: str, text: str) -> None:
        with self._lock:
            self._db.execute("INSERT INTO outbox(ts,customer,text) VALUES(?,?,?)", (now_iso(), customer, text))
            self._db.commit()

    def outbox(self, customer: str | None = None) -> list[dict]:
        if customer:
            rows = self._db.execute("SELECT * FROM outbox WHERE customer=? ORDER BY id", (customer,))
        else:
            rows = self._db.execute("SELECT * FROM outbox ORDER BY id")
        return [dict(r) for r in rows]

    # --- audit --------------------------------------------------------
    def audit(self, actor: str, action: str, data: dict | None = None) -> str:
        with self._lock:
            last = self._db.execute("SELECT hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
            prev = last["hash"] if last else "0" * 64
            ts = now_iso()
            payload = json.dumps(_scrub(data or {}), ensure_ascii=False, sort_keys=True, default=str)
            h = hashlib.sha256(f"{prev}|{ts}|{actor}|{action}|{payload}".encode()).hexdigest()
            self._db.execute("INSERT INTO audit(ts,actor,action,data,prev_hash,hash) VALUES(?,?,?,?,?,?)",
                             (ts, actor, action, payload, prev, h))
            self._db.commit()
            return h

    def audit_log(self, limit: int = 200) -> list[dict]:
        rows = self._db.execute("SELECT * FROM audit ORDER BY seq DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    def verify_audit(self) -> bool:
        prev = "0" * 64
        for r in self._db.execute("SELECT * FROM audit ORDER BY seq"):
            h = hashlib.sha256(f"{prev}|{r['ts']}|{r['actor']}|{r['action']}|{r['data']}".encode()).hexdigest()
            if r["prev_hash"] != prev or r["hash"] != h:
                return False
            prev = h
        return True
