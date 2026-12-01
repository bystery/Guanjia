# -*- coding: utf-8 -*-
"""Unified SQLite persistence (WAL mode) with one-time legacy JSON migration.

Replaces scattered JSON + file_lock files in ``data_dir()`` with a single
``guanjia.db`` SQLite database using short-lived, transaction-scoped
connections so Windows temporary directories and multi-process runners never
suffer open-handle locks or read-modify-write races.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .runtime_config import data_dir, runs_root
from .runs_schema import DDL as _RUNS_DDL

DB_FILENAME = "guanjia.db"
SCHEMA_VERSION = 7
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

CREATE TABLE IF NOT EXISTS notifications (
    runs_root    TEXT NOT NULL,
    seq          INTEGER NOT NULL,
    run_id       TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at   REAL NOT NULL,
    PRIMARY KEY (runs_root, seq)
);
"""


def db_path(base_dir: Path | None = None) -> Path:
    root = Path(base_dir) if base_dir is not None else data_dir()
    return root / DB_FILENAME


def scope_hash(scope: str) -> str:
    """Hash a session scope key identically to legacy session-access filenames."""
    return hashlib.sha256(scope.encode("utf-8")).hexdigest()


def _read_legacy_json(path: Path) -> object | None:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None


def _as_float(value) -> float:
    return float(value) if type(value) in (int, float) else 0.0


def _as_int(value) -> int:
    return int(value) if type(value) is int and value >= 0 else 0


def _canon_backend(name: str) -> str:
    return str(name).strip().removesuffix("_cli")


def _migrate_queue_state(conn: sqlite3.Connection, base: Path, now: float) -> None:
    raw = _read_legacy_json(base / "queue-state.json")
    if not isinstance(raw, dict):
        return
    cfg = raw.get("config")
    if isinstance(cfg, dict):
        scaffolds = {}
        raw_scaffolds = cfg.get("scaffolds")
        if isinstance(raw_scaffolds, dict):
            for backend, row in raw_scaffolds.items():
                if not isinstance(backend, str) or not isinstance(row, dict):
                    continue
                cap = row.get("maxAccountInFlight")
                if type(cap) is int and cap >= 1:
                    scaffolds[_canon_backend(backend)] = {"maxAccountInFlight": cap}
        max_c = cfg.get("maxConcurrency")
        norm_cfg = {
            "maxConcurrency": max_c if type(max_c) is int and max_c >= 1 else 10,
            "scaffolds": scaffolds,
        }
        conn.execute(
            "INSERT OR IGNORE INTO kv_settings (key, value_json, updated_at) VALUES (?, ?, ?)",
            ("queue.config", json.dumps(norm_cfg, ensure_ascii=False), now),
        )
    account_states = raw.get("accountStates")
    if isinstance(account_states, dict):
        for composite_key, row in account_states.items():
            if not isinstance(composite_key, str) or "/" not in composite_key or not isinstance(row, dict):
                continue
            backend_raw, account = composite_key.split("/", 1)
            backend = _canon_backend(backend_raw)
            if not backend or not account:
                continue
            m_fail = row.get("modelFailCount")
            m_skip = row.get("modelSkippedUntil")
            m_fail_clean = ({str(k).strip().casefold(): _as_int(v)
                             for k, v in m_fail.items() if isinstance(k, str) and type(v) in (int, float)}
                            if isinstance(m_fail, dict) else {})
            m_skip_clean = ({str(k).strip().casefold(): _as_float(v)
                             for k, v in m_skip.items() if isinstance(k, str) and type(v) in (int, float)}
                            if isinstance(m_skip, dict) else {})
            conn.execute(
                """INSERT OR IGNORE INTO account_states (
                       backend, account, busy_until, skipped_until, skip_reason,
                       account_fail_count, model_fail_count_json, model_skipped_until_json, last_launch_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    backend, account, _as_float(row.get("busyUntil")),
                    _as_float(row.get("skippedUntil")), str(row.get("skipReason") or ""),
                    _as_int(row.get("accountFailCount")),
                    json.dumps(m_fail_clean, ensure_ascii=False),
                    json.dumps(m_skip_clean, ensure_ascii=False),
                    _as_float(row.get("lastLaunchAt")),
                ),
            )
    for slot in raw.get("activeSlots") or []:
        if not isinstance(slot, dict) or not slot.get("runId"):
            continue
        conn.execute(
            """INSERT OR IGNORE INTO active_slots (
                   run_id, backend, account, slot_index, runner_pid,
                   runner_create_time, acquired_at, planned_launch_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(slot["runId"]), _canon_backend(str(slot.get("backend") or "")),
                str(slot.get("account") or ""), _as_int(slot.get("slotIndex")),
                slot.get("runnerPid") if type(slot.get("runnerPid")) is int else None,
                slot.get("runnerCreateTime") if type(slot.get("runnerCreateTime")) in (int, float) else None,
                _as_float(slot.get("acquiredAt")), _as_float(slot.get("plannedLaunchAt")),
            ),
        )
    for idx, entry in enumerate(raw.get("pendingQueue") or [], start=1):
        if not isinstance(entry, dict) or not entry.get("runId"):
            continue
        pb = entry.get("pinnedBackend")
        conn.execute(
            """INSERT OR IGNORE INTO pending_queue (
                   run_id, seq, pinned_backend, pinned_account,
                   runner_pid, runner_create_time, created_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                str(entry["runId"]), _as_int(entry.get("seq")) or idx,
                _canon_backend(pb) if isinstance(pb, str) and pb.strip() else None,
                str(entry["pinnedAccount"]).strip() if isinstance(entry.get("pinnedAccount"), str) and entry["pinnedAccount"].strip() else None,
                entry.get("runnerPid") if type(entry.get("runnerPid")) is int else None,
                entry.get("runnerCreateTime") if type(entry.get("runnerCreateTime")) in (int, float) else None,
                _as_float(entry.get("createdAt")) or now,
            ),
        )


def _migrate_account_pools(conn: sqlite3.Connection, base: Path) -> None:
    raw = _read_legacy_json(base / "account-pools.json")
    if not isinstance(raw, dict):
        return
    # Canonical product keys win over legacy *_cli keys.
    ordered_keys = sorted(raw.keys(), key=lambda k: (1 if str(k).endswith("_cli") else 0, str(k)))
    seen_backends: set[str] = set()
    for key in ordered_keys:
        if not isinstance(key, str):
            continue
        backend = _canon_backend(key)
        if not backend or backend in seen_backends:
            continue
        items = raw.get(key)
        if not isinstance(items, list):
            continue
        seen_backends.add(backend)
        for pos, item in enumerate(items):
            entry = {"account": item.strip()} if isinstance(item, str) else item
            if not isinstance(entry, dict):
                continue
            account = entry.get("account")
            if not isinstance(account, str) or not account.strip():
                continue
            account = account.strip()
            enabled = 0 if entry.get("enabled") is False else 1
            meta = dict(entry)
            meta["account"] = account
            conn.execute(
                """INSERT OR IGNORE INTO account_pools
                   (backend, account, enabled, position, meta_json) VALUES (?, ?, ?, ?, ?)""",
                (backend, account, enabled, pos, json.dumps(meta, ensure_ascii=False)),
            )


def _migrate_misc_json(conn: sqlite3.Connection, base: Path, now: float) -> None:
    # executor-policy.json
    policies = _read_legacy_json(base / "executor-policy.json")
    if isinstance(policies, dict):
        for backend, row in policies.items():
            if isinstance(backend, str) and isinstance(row, dict):
                conn.execute(
                    "INSERT OR IGNORE INTO executor_policies (backend, policy_json, updated_at) VALUES (?, ?, ?)",
                    (backend, json.dumps(row, ensure_ascii=False), now),
                )

    # session-access/global.json and per-scope files
    sa_dir = base / "session-access"
    global_sa = _read_legacy_json(sa_dir / "global.json")
    if isinstance(global_sa, dict) and isinstance(global_sa.get("allowed"), list):
        allowed = sorted({str(x) for x in global_sa["allowed"] if isinstance(x, str)})
        conn.execute(
            "INSERT OR IGNORE INTO kv_settings (key, value_json, updated_at) VALUES (?, ?, ?)",
            ("session_access.allowed", json.dumps(allowed, ensure_ascii=False), now),
        )
    if sa_dir.is_dir():
        for path in sa_dir.glob("*.json"):
            if path.name == "global.json":
                continue
            data = _read_legacy_json(path)
            if not isinstance(data, dict) or not isinstance(data.get("accounts"), dict):
                continue
            shash = path.stem
            for backend, row in data["accounts"].items():
                if isinstance(backend, str) and isinstance(row, dict):
                    conn.execute(
                        """INSERT OR IGNORE INTO session_account_policies
                           (scope_hash, backend, policy_json, updated_at) VALUES (?, ?, ?, ?)""",
                        (shash, backend, json.dumps(row, ensure_ascii=False), now),
                    )

    # model-selection.json
    sel = _read_legacy_json(base / "model-selection.json")
    if isinstance(sel, dict) and sel.get("backend") and sel.get("model"):
        conn.execute(
            "INSERT OR IGNORE INTO kv_settings (key, value_json, updated_at) VALUES (?, ?, ?)",
            ("catalog.selection", json.dumps(sel, ensure_ascii=False), now),
        )

    # model-catalog/*.json
    cat_dir = base / "model-catalog"
    if cat_dir.is_dir():
        for path in cat_dir.glob("*.json"):
            data = _read_legacy_json(path)
            if isinstance(data, dict) and isinstance(data.get("models"), list):
                conn.execute(
                    "INSERT OR IGNORE INTO model_catalogs (cache_key, payload_json, saved_at) VALUES (?, ?, ?)",
                    (path.stem, json.dumps(data, ensure_ascii=False), _as_float(data.get("savedAt")) or now),
                )

    # host-context.json (v1 or v2)
    hctx = _read_legacy_json(base / "host-context.json")
    if isinstance(hctx, dict):
        sessions = hctx.get("sessions")
        if isinstance(sessions, dict):
            for sid, rec in sessions.items():
                if isinstance(sid, str) and sid and isinstance(rec, dict):
                    cwd = rec.get("cwd") if isinstance(rec.get("cwd"), str) else None
                    conn.execute(
                        "INSERT OR IGNORE INTO host_contexts (owner_session_id, cwd, updated_at) VALUES (?, ?, ?)",
                        (sid, cwd, _as_float(rec.get("updatedAt")) or now),
                    )
        elif isinstance(hctx.get("ownerSessionId"), str) and hctx["ownerSessionId"]:
            cwd = hctx.get("cwd") if isinstance(hctx.get("cwd"), str) else None
            conn.execute(
                "INSERT OR IGNORE INTO host_contexts (owner_session_id, cwd, updated_at) VALUES (?, ?, ?)",
                (hctx["ownerSessionId"], cwd, _as_float(hctx.get("updatedAt")) or now),
            )

    # detected-paths.json
    dpaths = _read_legacy_json(base / "detected-paths.json")
    if isinstance(dpaths, dict):
        for k, v in dpaths.items():
            if isinstance(k, str) and isinstance(v, str) and v:
                conn.execute(
                    "INSERT OR IGNORE INTO detected_paths (key, path, updated_at) VALUES (?, ?, ?)",
                    (k, v, now),
                )

    # onboarding-offered.json
    onboard = _read_legacy_json(base / "onboarding-offered.json")
    if isinstance(onboard, dict) and onboard.get("offered"):
        conn.execute(
            "INSERT OR IGNORE INTO kv_settings (key, value_json, updated_at) VALUES (?, ?, ?)",
            ("onboarding.offered", json.dumps({"offered": True}), now),
        )


def _normalize_cached_backends(conn: sqlite3.Connection) -> None:
    for table, column in (
        ("account_pools", "backend"), ("account_states", "backend"),
        ("active_slots", "backend"), ("pending_queue", "pinned_backend"),
        ("executor_policies", "backend"), ("session_account_policies", "backend"),
        ("model_catalogs", "cache_key"),
    ):
        for row in conn.execute(
            f"SELECT rowid, {column} FROM {table} WHERE substr({column}, -4) = '_cli'"
        ).fetchall():
            backend = _canon_backend(row[column])
            # A canonical row, if present, takes precedence over its old alias.
            updated = conn.execute(
                f"UPDATE OR IGNORE {table} SET {column} = ? WHERE rowid = ?", (backend, row["rowid"])
            )
            if updated.rowcount == 0:
                conn.execute(f"DELETE FROM {table} WHERE rowid = ?", (row["rowid"],))

    allowed = read_kv(conn, "session_access.allowed")
    if allowed is not None:
        normalized = sorted({_canon_backend(name) for name in allowed})
        if normalized != allowed:
            write_kv(conn, "session_access.allowed", normalized)
    selection = read_kv(conn, "catalog.selection")
    if selection and selection["backend"] != _canon_backend(selection["backend"]):
        write_kv(conn, "catalog.selection", {**selection, "backend": _canon_backend(selection["backend"])})
    config = read_kv(conn, "queue.config")
    if config:
        rows = config["scaffolds"]
        normalized = {_canon_backend(name): value for name, value in rows.items() if name.endswith("_cli")}
        normalized.update({name: value for name, value in rows.items() if not name.endswith("_cli")})
        if normalized != rows:
            write_kv(conn, "queue.config", {**config, "scaffolds": normalized})


def _upgrade_runner_create_time_columns(conn: sqlite3.Connection) -> None:
    """Rebuild v1-v3 queue tables whose runner_create_time used REAL (loses 64-bit FILETIME bits)."""
    for table, ddl, cols, index_ddl in (
        (
            "active_slots",
            """CREATE TABLE active_slots_new (
                   run_id              TEXT PRIMARY KEY,
                   backend             TEXT NOT NULL,
                   account             TEXT NOT NULL,
                   slot_index          INTEGER NOT NULL DEFAULT 0,
                   runner_pid          INTEGER,
                   runner_create_time  INTEGER,
                   acquired_at         REAL NOT NULL,
                   planned_launch_at   REAL NOT NULL
               )""",
            ("run_id, backend, account, slot_index, runner_pid, "
             "CAST(runner_create_time AS INTEGER), acquired_at, planned_launch_at"),
            "CREATE INDEX IF NOT EXISTS active_slots_by_account ON active_slots (backend, account)",
        ),
        (
            "pending_queue",
            """CREATE TABLE pending_queue_new (
                   run_id             TEXT PRIMARY KEY,
                   seq                INTEGER NOT NULL,
                   pinned_backend     TEXT,
                   pinned_account     TEXT,
                   runner_pid         INTEGER,
                   runner_create_time INTEGER,
                   created_at         REAL NOT NULL
               )""",
            ("run_id, seq, pinned_backend, pinned_account, runner_pid, "
             "CAST(runner_create_time AS INTEGER), created_at"),
            "CREATE INDEX IF NOT EXISTS pending_queue_by_sequence ON pending_queue (seq, created_at)",
        ),
    ):
        col_types = {
            row["name"]: str(row["type"] or "").upper()
            for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if col_types.get("runner_create_time") == "INTEGER":
            continue
        conn.execute(f"DROP TABLE IF EXISTS {table}_new")
        conn.execute(ddl)
        conn.execute(f"INSERT INTO {table}_new SELECT {cols} FROM {table}")
        conn.execute(f"DROP TABLE {table}")
        conn.execute(f"ALTER TABLE {table}_new RENAME TO {table}")
        conn.execute(index_ddl)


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


def _initialize(conn: sqlite3.Connection, path: Path) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version == SCHEMA_VERSION:
        return
    if version > SCHEMA_VERSION:
        raise RuntimeError(f"Unsupported guanjia.db schema version {version}")
    _enable_wal(conn)
    try:
        conn.executescript("BEGIN IMMEDIATE;\n" + _DDL + _RUNS_DDL)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(f"Unsupported guanjia.db schema version {version}")
        if version < SCHEMA_VERSION:
            migrated = conn.execute(
                "SELECT 1 FROM schema_meta WHERE key = 'migrated_legacy'"
            ).fetchone()
            if migrated is None:
                now = time.time()
                _migrate_account_pools(conn, path.parent)
                _migrate_queue_state(conn, path.parent, now)
                _migrate_misc_json(conn, path.parent, now)
                conn.execute("INSERT INTO schema_meta (key, value) VALUES ('migrated_legacy', '1')")
            if version < 2:
                _normalize_cached_backends(conn)
            if version < 4:
                _upgrade_runner_create_time_columns(conn)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(account_states)")}
            for name, declaration in (
                ("last_account_fail_at", "REAL NOT NULL DEFAULT 0.0"),
                ("transient_fail_count", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if name not in columns:
                    conn.execute(f"ALTER TABLE account_states ADD COLUMN {name} {declaration}")
            for name in ("rate_limit_streak", "last_rate_limit_at"):
                if name in columns:
                    conn.execute(f"ALTER TABLE account_states DROP COLUMN {name}")
            pending_columns = {row["name"] for row in conn.execute("PRAGMA table_info(pending_queue)")}
            if "ready_at" not in pending_columns:
                conn.execute("ALTER TABLE pending_queue ADD COLUMN ready_at REAL NOT NULL DEFAULT 0.0")
            if version < 4:
                conn.execute(
                    """UPDATE executor_policies
                       SET policy_json = json_remove(policy_json, '$.maxAccountInFlight')
                       WHERE json_type(policy_json, '$.maxAccountInFlight') IS NOT NULL"""
                )
                for filename, key in (
                    ("last-gc.json", "gc.runs"),
                    ("session-gc-retry.json", "gc.session_retry"),
                    ("orphan-gc-retry.json", "gc.orphan_retry"),
                ):
                    try:
                        value = json.loads((path.parent / filename).read_text(encoding="utf-8-sig"))
                    except FileNotFoundError:
                        continue
                    if not isinstance(value, dict):
                        raise ValueError(f"{filename} 必须为 JSON 对象")
                    if key != "gc.runs" and not isinstance(value.get("entries"), list):
                        raise ValueError(f"{filename} 的 entries 必须为数组")
                    write_kv(conn, key, value)
            if version < 7:
                from .runs_migration import migrate
                migrate(conn, runs_root() if path.parent == data_dir().resolve() else path.parent / "runs")
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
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
        _initialize(conn, path)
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
