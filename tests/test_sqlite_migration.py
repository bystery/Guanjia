# -*- coding: utf-8 -*-
"""Tests for unified SQLite storage (guanjia.db) initialization and schema guarantees."""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_GUANJIA = _REPO_ROOT / "runtime" / "guanjia"
if str(_GUANJIA) not in sys.path:
    sys.path.insert(0, str(_GUANJIA))

from butler_lib import (  # noqa: E402
    accounts,
    db,
    dispatch_queue,
    executor_policy,
    install_paths,
    process_identity,
    queue_store,
    runtime_config,
    session_access,
)


class SqliteStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="guanjia-db-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self._saved = {k: os.environ.get(k) for k in ("GUANJIA_DATA_DIR", "GUANJIA_RUNS_ROOT")}
        os.environ["GUANJIA_DATA_DIR"] = str(self.base)
        os.environ["GUANJIA_RUNS_ROOT"] = str(self.base / "runs")
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_fresh_schema_and_sqlite_stores(self) -> None:
        (self.base / "native-accounts" / "codex" / "prof-1").mkdir(parents=True)
        accounts.save_account(
            "codex", [], "acct-a", {"enabled": True, "nativeProfile": "prof-1", "nickname": "A"}, add=True
        )
        pool = accounts.load_pool("codex")
        self.assertEqual(len(pool), 1)
        self.assertEqual(pool[0]["account"], "acct-a")

        dispatch_queue.set_config({"maxConcurrency": 6, "scaffolds": {"codex": {"maxAccountInFlight": 3}}})
        cfg = dispatch_queue.config_read()
        self.assertEqual(cfg["maxConcurrency"], 6)
        self.assertEqual(cfg["scaffolds"]["codex"]["maxAccountInFlight"], 3)

        executor_policy.update("codex", {"enabled": True, "access": "accept-edits", "defaultModel": "gpt-5"})
        self.assertEqual(executor_policy.read("codex")["access"], "accept-edits")
        session_access.update_allowed(["codex", "zcode"])
        self.assertEqual(session_access.read_allowed(), ["codex", "zcode"])
        runtime_config.save_host_context("sess-1", str(self.base))
        self.assertEqual(runtime_config.host_context("sess-1")["cwd"], str(self.base))
        install_paths.save_detected_paths({"GUANJIA_NODE": "C:/node.exe"})
        self.assertEqual(install_paths.saved_paths(), {"GUANJIA_NODE": "C:/node.exe"})

        with db.read_only() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
            self.assertIsNone(
                conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='notifications'").fetchone()
            )

    def test_deleted_database_reinitializes_in_same_process(self) -> None:
        db.set_kv("before_reset", True)
        db.db_path().unlink()
        db.set_kv("after_reset", True)
        self.assertTrue(db.get_kv("after_reset"))
        self.assertIsNone(db.get_kv("before_reset"))

    def test_runner_create_time_preserves_64bit_int(self) -> None:
        precise_64 = 134405962706971746  # > 2**53 (Win32 FILETIME precision boundary)
        with db.transaction() as conn:
            queue_store.add_slot(conn, "r-int", "codex", "a1", os.getpid(), precise_64, 1.0, 1.0)
            row = queue_store.active_slot(conn, "r-int")
            self.assertEqual(row["runner_create_time"], precise_64)
            self.assertIsInstance(row["runner_create_time"], int)
            queue_store.remove_slot(conn, "r-int")

        ct = process_identity.create_time(os.getpid())
        with db.transaction() as conn:
            queue_store.add_slot(conn, "r-live", "codex", "a1", os.getpid(), ct, 1.0, 1.0)
            row = queue_store.active_slot(conn, "r-live")
            self.assertTrue(process_identity.is_alive(os.getpid(), row["runner_create_time"]))
            queue_store.remove_slot(conn, "r-live")

    def test_upgrades_legacy_pre_reset_schema_6(self) -> None:
        raw = sqlite3.connect(str(db.db_path()))
        try:
            raw.executescript(
                """
                CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE kv_settings (key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at REAL NOT NULL);
                CREATE TABLE account_pools (
                    backend TEXT NOT NULL, account TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                    position INTEGER NOT NULL DEFAULT 0, meta_json TEXT NOT NULL, PRIMARY KEY (backend, account)
                );
                CREATE TABLE account_states (
                    backend TEXT NOT NULL, account TEXT NOT NULL, busy_until REAL NOT NULL DEFAULT 0.0,
                    skipped_until REAL NOT NULL DEFAULT 0.0, skip_reason TEXT NOT NULL DEFAULT '',
                    account_fail_count INTEGER NOT NULL DEFAULT 0, model_fail_count_json TEXT NOT NULL DEFAULT '{}',
                    model_skipped_until_json TEXT NOT NULL DEFAULT '{}', last_launch_at REAL NOT NULL DEFAULT 0.0,
                    last_account_fail_at REAL NOT NULL DEFAULT 0.0, transient_fail_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (backend, account)
                );
                CREATE TABLE executor_policies (backend TEXT PRIMARY KEY, policy_json TEXT NOT NULL, updated_at REAL NOT NULL);
                CREATE TABLE session_account_policies (
                    scope_hash TEXT NOT NULL, backend TEXT NOT NULL, policy_json TEXT NOT NULL,
                    updated_at REAL NOT NULL, PRIMARY KEY (scope_hash, backend)
                );
                CREATE TABLE model_catalogs (cache_key TEXT PRIMARY KEY, payload_json TEXT NOT NULL, saved_at REAL NOT NULL);
                CREATE TABLE host_contexts (owner_session_id TEXT PRIMARY KEY, cwd TEXT, updated_at REAL NOT NULL);
                CREATE TABLE detected_paths (key TEXT PRIMARY KEY, path TEXT NOT NULL, updated_at REAL NOT NULL);
                CREATE TABLE notifications (
                    runs_root TEXT NOT NULL, seq INTEGER NOT NULL, run_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL, created_at REAL NOT NULL, PRIMARY KEY (runs_root, seq)
                );
                CREATE TABLE active_slots (
                    run_id TEXT PRIMARY KEY, backend TEXT NOT NULL, account TEXT NOT NULL,
                    slot_index INTEGER NOT NULL DEFAULT 0, runner_pid INTEGER, runner_create_time INTEGER,
                    acquired_at REAL NOT NULL, planned_launch_at REAL NOT NULL
                );
                CREATE TABLE pending_queue (
                    run_id TEXT PRIMARY KEY, seq INTEGER NOT NULL, pinned_backend TEXT, pinned_account TEXT,
                    runner_pid INTEGER, runner_create_time INTEGER, created_at REAL NOT NULL
                );
                INSERT INTO account_pools VALUES ('qoder_cn', 'acct-1', 1, 0, '{"nickname":"fan"}');
                INSERT INTO schema_meta VALUES ('schema_version', '6');
                PRAGMA user_version = 6;
                """
            )
            raw.commit()
        finally:
            raw.close()

        with db.connect() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
            self.assertEqual(conn.execute("SELECT account FROM account_pools").fetchone()[0], "acct-1")
            self.assertIsNotNone(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'").fetchone())
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='notifications'").fetchone())

    def test_rejects_unexpected_schema_version(self) -> None:
        raw = sqlite3.connect(str(db.db_path()))
        try:
            raw.execute("PRAGMA user_version = 99")
            raw.commit()
        finally:
            raw.close()
        with self.assertRaisesRegex(RuntimeError, "Unsupported guanjia.db schema version 99"):
            with db.connect():
                pass


if __name__ == "__main__":
    unittest.main()
