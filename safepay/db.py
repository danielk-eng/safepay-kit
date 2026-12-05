"""Tiny DB layer: SQLite locally and in tests, Postgres (Neon via Vercel) in production.

One schema per merchant in Postgres, one file per merchant in SQLite, so the
SQL in store.py stays identical. Placeholders are written as '?' and
translated for psycopg.
"""
from __future__ import annotations

import re
import sqlite3
import threading
from typing import Any
from collections.abc import Iterable


DDL_LOCK = 7_402_026


class DB:
    def __init__(self, url: str, namespace: str):
        self.url = url
        self.pg = url.startswith(("postgres://", "postgresql://"))
        self._lock = threading.RLock()
        if self.pg:
            self.schema = "m_" + re.sub(r"[^a-z0-9_]", "_", namespace.lower())
            self._connect()
        else:
            self._conn = sqlite3.connect(url, check_same_thread=False, isolation_level=None)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL") if url != ":memory:" else None

    def _connect(self) -> None:
        import psycopg
        from psycopg.rows import dict_row
        self._conn = psycopg.connect(self.url, autocommit=True, row_factory=dict_row, connect_timeout=25)
        with self._conn.transaction():  # concurrent cold starts race on CREATE SCHEMA: serialize DDL
            self._conn.execute("SELECT pg_advisory_xact_lock(%s)", (DDL_LOCK,))
            self._conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
        self._conn.execute(f'SET search_path TO "{self.schema}"')

    @property
    def kind(self) -> str:
        return "postgres" if self.pg else ("memory" if self.url == ":memory:" else "sqlite")

    def __repr__(self) -> str:
        return f"DB({self.kind})"

    def _run(self, sql: str, args: tuple):
        """Execute with one reconnect: serverless Postgres drops idle connections."""
        try:
            return self._conn.execute(sql, args)
        except Exception as e:
            if not self.pg or not (self._conn.closed or type(e).__name__ in ("OperationalError", "InterfaceError")):
                raise
            self._connect()
            return self._conn.execute(sql, args)

    def _sql(self, sql: str) -> str:
        if not self.pg:
            return sql
        sql = sql.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
        if "INSERT OR IGNORE" in sql:
            sql = sql.replace("INSERT OR IGNORE", "INSERT") + " ON CONFLICT DO NOTHING"
        return sql.replace("?", "%s")

    def script(self, ddl: str) -> None:
        stmts = [s.strip() for s in ddl.split(";") if s.strip()]
        with self._lock:
            if self.pg:
                with self._conn.transaction():
                    self._conn.execute("SELECT pg_advisory_xact_lock(%s)", (DDL_LOCK,))
                    for stmt in stmts:
                        self._conn.execute(self._sql(stmt))
                return
            for stmt in stmts:
                self._run(self._sql(stmt), ())

    def execute(self, sql: str, args: Iterable[Any] = ()) -> int:
        with self._lock:
            return self._run(self._sql(sql), tuple(args)).rowcount

    def all(self, sql: str, args: Iterable[Any] = ()) -> list[dict]:
        with self._lock:
            rows = self._run(self._sql(sql), tuple(args)).fetchall()
        return [dict(r) for r in rows]

    def one(self, sql: str, args: Iterable[Any] = ()) -> dict | None:
        rows = self.all(sql, args)
        return rows[0] if rows else None

    def add_column(self, table: str, column: str, decl: str) -> None:
        """Idempotent schema migration for tables created by older versions."""
        if self.pg:
            self.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {decl}")
            return
        cols = {r["name"] for r in self.all(f"PRAGMA table_info({table})")}
        if column not in cols:
            self.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")

    def atomic(self, lock_id: int = 1):
        """Critical section across processes: pg advisory xact lock, or the local lock for SQLite."""
        from contextlib import contextmanager

        @contextmanager
        def ctx():
            with self._lock:
                if self.pg:
                    if self._conn.closed:
                        self._connect()
                    with self._conn.transaction():
                        self._conn.execute("SELECT pg_advisory_xact_lock(%s)", (lock_id,))
                        yield
                else:
                    self._conn.execute("BEGIN IMMEDIATE")
                    try:
                        yield
                        self._conn.execute("COMMIT")
                    except BaseException:
                        self._conn.execute("ROLLBACK")
                        raise
        return ctx()
