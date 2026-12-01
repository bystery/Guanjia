# -*- coding: utf-8 -*-
"""Unified SQLite persistence (WAL mode) for Guanjia runtime state."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .runtime_config import data_dir
from .runs_schema import DDL as _RUNS_DDL

DB_FILENAME = "guanjia.db"
SCHEMA_VERSION = 1
_BUSY_TIMEOUT_MS = 10_000

_DDL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kv_settings (
    key        TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS account_pools (
    backend   TEXT NOT NULL,
    account   TEXT NOT NULL,
    enabled   INTEGER NOT NULL DEFAULT 1,
    position  INTEGER NOT NULL DEFAULT 0,
    meta_json TEXT NOT NULL,
    PRIMARY KEY (backend, account)
);

CREATE TABLE IF NOT EXISTS account_states (
    backend                  TEXT NOT NULL,
    account                  TEXT NOT NULL,
    busy_until               REAL NOT NULL DEFAULT 0.0,
    skipped_until            REAL NOT NULL DEFAULT 0.0,
    skip_reason              TEXT NOT NULL DEFAULT '',
    account_fail_count       INTEGER NOT NULL DEFAULT 0,
    last_account_fail_at     REAL NOT NULL DEFAULT 0.0,
    transient_fail_count     INTEGER NOT NULL DEFAULT 0,
    model_fail_count_json    TEXT NOT NULL DEFAULT '{}',
    model_skipped_until_json TEXT NOT NULL DEFAULT '{}',
    last_launch_at           REAL NOT NULL DEFAULT 0.0,
    PRIMARY KEY (backend, account)
);

CREATE TABLE IF NOT EXISTS active_slots (
    run_id              TEXT PRIMARY KEY,
    backend             TEXT NOT NULL,
    account             TEXT NOT NULL,
    slot_index          INTEGER NOT NULL DEFAULT 0,
    runner_pid          INTEGER,
    runner_create_time  INTEGER,
    acquired_at         REAL NOT NULL,
    planned_launch_at   REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_queue (
    run_id             TEXT PRIMARY KEY,
    seq                INTEGER NOT NULL,
    pinned_backend     TEXT,
    pinned_account     TEXT,
    runner_pid         INTEGER,
    runner_create_time INTEGER,
    created_at         REAL NOT NULL,
    ready_at           REAL NOT NULL DEFAULT 0.0
);

CREATE INDEX IF NOT EXISTS active_slots_by_account ON active_slots (backend, account);
CREATE INDEX IF NOT EXISTS pending_queue_by_sequence ON pending_queue (seq, created_at);

CREATE TABLE IF NOT EXISTS executor_policies (
    backend     TEXT PRIMARY KEY,
    policy_json TEXT NOT NULL,
    updated_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS session_account_policies (
    scope_hash  TEXT NOT NULL,
    backend     TEXT NOT NULL,
    policy_json TEXT NOT NULL,
    updated_at  REAL NOT NULL,
    PRIMARY KEY (scope_hash, backend)
);

CREATE TABLE IF NOT EXISTS model_catalogs (
    cache_key    TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    saved_at     REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS host_contexts (
    owner_session_id TEXT PRIMARY KEY,
    cwd              TEXT,
    updated_at       REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS detected_paths (
    key        TEXT PRIMARY KEY,
    path       TEXT NOT NULL,
    updated_at REAL NOT NULL
);
"""


def db_path(base_dir: Path | None = None) -> Path:
    root = Path(base_dir) if base_dir is not None else data_dir()
    return root / DB_FILENAME


def scope_hash(scope: str) -> str:
    """Hash a session scope key for SQLite storage."""
    return hashlib.sha256(scope.encode("utf-8")).hexdigest()


def _enable_wal(conn: sqlite3.Connection) -> None:
    # Switching journal modes needs an exclusive lock. SQLite can return BUSY
    # immediately on that lock promotion, even with its busy timeout set.
    deadline = time.monotonic() + _BUSY_TIMEOUT_MS / 1000.0
    while True:
        try:
            mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if mode != "wal":
                raise RuntimeError(f"Unable to enable WAL for guanjia.db (journal mode: {mode})")
            return
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                raise
            time.sleep(0.025)


def _initialize(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version == SCHEMA_VERSION:
        return
    if version != 0:
        raise RuntimeError(f"Unsupported guanjia.db schema version {version}")
    _enable_wal(conn)
    try:
        conn.executescript("BEGIN IMMEDIATE;\n" + _DDL + _RUNS_DDL)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        elif version != SCHEMA_VERSION:
            raise RuntimeError(f"Unsupported guanjia.db schema version {version}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


@contextmanager
def connect(base_dir: Path | None = None, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    """Open a short-lived WAL SQLite connection; optionally wrap in BEGIN IMMEDIATE."""
    path = db_path(base_dir).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=_BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        _initialize(conn)
        if write:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.commit()
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
        else:
            yield conn
    finally:
        conn.close()


@contextmanager
def read_only(base_dir: Path | None = None) -> Iterator[sqlite3.Connection]:
    """Open an already initialized database without running any upgrade."""
    path = db_path(base_dir).resolve()
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True,
                           timeout=_BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA_VERSION:
            raise RuntimeError(f"Expected schema {SCHEMA_VERSION}, found {version}: {path}")
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(base_dir: Path | None = None) -> Iterator[sqlite3.Connection]:
    """Immediate write transaction on ``guanjia.db``."""
    with connect(base_dir, write=True) as conn:
        yield conn


def read_kv(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value_json FROM kv_settings WHERE key = ?", (key,)).fetchone()
    return default if row is None else json.loads(row["value_json"])


def write_kv(conn: sqlite3.Connection, key: str, value) -> None:
    conn.execute(
        """INSERT INTO kv_settings (key, value_json, updated_at) VALUES (?, ?, ?)
           ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json,
                                          updated_at = excluded.updated_at""",
        (key, json.dumps(value, ensure_ascii=False), time.time()),
    )


def get_kv(key: str, default=None, *, base_dir: Path | None = None):
    with connect(base_dir) as conn:
        return read_kv(conn, key, default)


def set_kv(key: str, value, *, base_dir: Path | None = None) -> None:
    with transaction(base_dir) as conn:
        write_kv(conn, key, value)
