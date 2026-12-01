# -*- coding: utf-8 -*-
"""Tests for unified SQLite storage (guanjia.db) and legacy JSON auto-migration."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_GUANJIA = _REPO_ROOT / "runtime" / "guanjia"
if str(_GUANJIA) not in sys.path:
    sys.path.insert(0, str(_GUANJIA))

from butler_lib import (  # noqa: E402
    accounts,
    catalog,
    db,
    dispatch_queue,
    executor_policy,
    install_paths,
    runtime_config,
    session_access,
)


class SqliteMigrationTests(unittest.TestCase):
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

    def test_migrates_legacy_json_files_losslessly(self) -> None:
        (self.base / "native-accounts" / "codex" / "prof-1").mkdir(parents=True)
        (self.base / "account-pools.json").write_text(
            json.dumps({
                "codex_cli": [
                    {"account": "acct-a", "enabled": True, "nativeProfile": "prof-1", "nickname": "A"}
                ]
            }),
            encoding="utf-8",
        )
        (self.base / "queue-state.json").write_text(
            json.dumps({
                "schema": "guanjia-queue/2",
                "config": {"maxConcurrency": 6, "scaffolds": {"codex_cli": {"maxAccountInFlight": 3}}},
                "accountStates": {
                    "codex_cli/acct-a": {
                        "busyUntil": time.time() + 120,
                        "skippedUntil": 0.0,
                        "skipReason": "429",
                        "accountFailCount": 1,
                        "rateLimitStreak": 2,
                        "modelFailCount": {"gpt-5": 1},
                        "modelSkippedUntil": {},
                        "lastLaunchAt": 42.0,
                    }
                },
                "activeSlots": [{
                    "runId": "active", "backend": "codex_cli", "account": "acct-a",
                    "acquiredAt": 10.0, "plannedLaunchAt": 11.0,
                }],
                "pendingQueue": [{
                    "runId": "pending", "seq": 7, "pinnedBackend": "codex_cli",
                    "pinnedAccount": "acct-a", "createdAt": time.time(),
                }],
            }),
            encoding="utf-8",
        )
        (self.base / "executor-policy.json").write_text(
            json.dumps({"codex_cli": {"enabled": True, "access": "accept-edits",
                                      "defaultModel": "gpt-5", "maxAccountInFlight": 0}}),
            encoding="utf-8",
        )
        sa = self.base / "session-access"
        sa.mkdir()
        (sa / "global.json").write_text(json.dumps({"allowed": ["codex_cli", "zcode"]}), encoding="utf-8")
        (sa / f"{db.scope_hash('owner:s1')}.json").write_text(
            json.dumps({"accounts": {"codex_cli": {"preferredAccount": "acct-a", "autoRotate": False}}}),
            encoding="utf-8",
        )
        (self.base / "model-selection.json").write_text(
            json.dumps({"backend": "codex_cli", "model": "gpt-5"}),
            encoding="utf-8",
        )
        (self.base / "host-context.json").write_text(
            json.dumps({
                "schema": "butler-host-context/2",
                "sessions": {"sess-1": {"cwd": str(self.base), "updatedAt": time.time()}},
            }),
            encoding="utf-8",
        )
        (self.base / "detected-paths.json").write_text(
            json.dumps({"GUANJIA_NODE": "C:/node.exe"}),
            encoding="utf-8",
        )

        # Trigger migration via public APIs
        pool = accounts.load_pool("codex")
        self.assertEqual(len(pool), 1)
        self.assertEqual(pool[0]["account"], "acct-a")

        cfg = dispatch_queue.config_read()
        self.assertEqual(cfg["maxConcurrency"], 6)
        self.assertEqual(cfg["scaffolds"]["codex"]["maxAccountInFlight"], 3)
        self.assertEqual(dispatch_queue.account_skip_state("codex", "acct-a")["status"], "BUSY_PAUSE")
        queue = dispatch_queue.snapshot()
        self.assertEqual(queue["activeSlots"], 1)
        self.assertEqual(queue["pendingQueue"][0]["pinnedBackend"], "codex")
        self.assertEqual(queue["pendingQueue"][0]["seq"], 7)
        self.assertEqual(dispatch_queue.cancel("pending"), {"removed": True})
        self.assertTrue(dispatch_queue.release_slot("active"))

        self.assertEqual(executor_policy.read("codex")["access"], "accept-edits")
        self.assertNotIn("maxAccountInFlight", executor_policy.read("codex"))
        self.assertEqual(session_access.read_allowed(), ["codex", "zcode"])
        self.assertEqual(
            session_access.account_policy("owner:s1", "codex"),
            {"preferredAccount": "acct-a", "autoRotate": False},
        )
        self.assertEqual(catalog.read_selection(), {"backend": "codex", "model": "gpt-5"})
        self.assertEqual(runtime_config.host_context("sess-1")["cwd"], str(self.base))
        self.assertEqual(install_paths.saved_paths(), {"GUANJIA_NODE": "C:/node.exe"})
        self.assertTrue((self.base / db.DB_FILENAME).is_file())

    def test_deleted_database_reinitializes_in_same_process(self) -> None:
        db.set_kv("before_reset", True)
        db.db_path().unlink()
        db.set_kv("after_reset", True)
        self.assertTrue(db.get_kv("after_reset"))
        self.assertIsNone(db.get_kv("before_reset"))

    def test_runner_create_time_preserves_64bit_int_and_upgrades_v3_real_columns(self) -> None:
        import sqlite3
        from butler_lib import process_identity, queue_store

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

        # Upgrade an existing schema_version=3 database with legacy REAL columns.
        v3_path = self.base / "legacy-v3.db"
        raw_conn = sqlite3.connect(str(v3_path))
        try:
            raw_conn.executescript(
                """
                PRAGMA user_version = 3;
                CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE kv_settings (key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at REAL NOT NULL);
                CREATE TABLE account_pools (backend TEXT NOT NULL, account TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, position INTEGER NOT NULL DEFAULT 0, meta_json TEXT NOT NULL, PRIMARY KEY (backend, account));
                CREATE TABLE account_states (backend TEXT NOT NULL, account TEXT NOT NULL, busy_until REAL NOT NULL DEFAULT 0.0, skipped_until REAL NOT NULL DEFAULT 0.0, skip_reason TEXT NOT NULL DEFAULT '', account_fail_count INTEGER NOT NULL DEFAULT 0, rate_limit_streak INTEGER NOT NULL DEFAULT 0, model_fail_count_json TEXT NOT NULL DEFAULT '{}', model_skipped_until_json TEXT NOT NULL DEFAULT '{}', last_launch_at REAL NOT NULL DEFAULT 0.0, PRIMARY KEY (backend, account));
                CREATE TABLE active_slots (run_id TEXT PRIMARY KEY, backend TEXT NOT NULL, account TEXT NOT NULL, slot_index INTEGER NOT NULL DEFAULT 0, runner_pid INTEGER, runner_create_time REAL, acquired_at REAL NOT NULL, planned_launch_at REAL NOT NULL);
                CREATE TABLE pending_queue (run_id TEXT PRIMARY KEY, seq INTEGER NOT NULL, pinned_backend TEXT, pinned_account TEXT, runner_pid INTEGER, runner_create_time REAL, created_at REAL NOT NULL);
                CREATE TABLE executor_policies (backend TEXT PRIMARY KEY, policy_json TEXT NOT NULL, updated_at REAL NOT NULL);
                CREATE TABLE session_account_policies (scope_hash TEXT NOT NULL, backend TEXT NOT NULL, policy_json TEXT NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY (scope_hash, backend));
                CREATE TABLE model_catalogs (cache_key TEXT PRIMARY KEY, payload_json TEXT NOT NULL, saved_at REAL NOT NULL);
                CREATE TABLE host_contexts (owner_session_id TEXT PRIMARY KEY, cwd TEXT, updated_at REAL NOT NULL);
                CREATE TABLE detected_paths (key TEXT PRIMARY KEY, path TEXT NOT NULL, updated_at REAL NOT NULL);
                CREATE TABLE notifications (runs_root TEXT NOT NULL, seq INTEGER NOT NULL, run_id TEXT NOT NULL, payload_json TEXT NOT NULL, created_at REAL NOT NULL, PRIMARY KEY (runs_root, seq));
                INSERT INTO schema_meta (key, value) VALUES ('migrated_legacy', '1');
                INSERT INTO pending_queue (run_id, seq, runner_pid, runner_create_time, created_at) VALUES ('p-old', 1, NULL, NULL, 10.0);
                """
            )
            raw_conn.commit()
        finally:
            raw_conn.close()

        db.db_path().unlink()
        v3_path.replace(db.db_path())
        with db.transaction() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
            for table in ("active_slots", "pending_queue"):
                cols = {r["name"]: r["type"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                self.assertEqual(cols["runner_create_time"].upper(), "INTEGER")
            queue_store.add_slot(conn, "r-after", "codex", "a1", os.getpid(), precise_64, 1.0, 1.0)
            self.assertEqual(queue_store.active_slot(conn, "r-after")["runner_create_time"], precise_64)
            self.assertIsNotNone(queue_store.pending_entry(conn, "p-old"))

    def test_migrates_v6_notifications_and_external_runs_root(self) -> None:
        import sqlite3
        from butler_lib import runs_store

        ext_runs = self.base / "external-runs"
        rid = "w-butler-" + "1" * 32
        sid = "w-butler-" + "2" * 32
        run_dir = ext_runs / rid
        run_dir.mkdir(parents=True)
        (ext_runs / "managed-sessions").mkdir()

        order = {
            "runId": rid, "turnId": "turn-" + rid, "requestId": "req-" + rid,
            "round": 1, "cwd": str(self.base), "backend": "codex",
            "account": "acct-a", "managedAccount": "acct-a",
            "managedSession": True, "managedSessionId": sid,
        }
        (run_dir / "order.json").write_text(json.dumps(order), encoding="utf-8")
        (run_dir / "chain-result.json").write_text(
            json.dumps({"runId": rid, "requestId": order["requestId"], "order": order,
                        "accepted": False, "needs_review": True, "error": "E_TIMEOUT"}),
            encoding="utf-8",
        )
        (run_dir / "chain-result.json.normal").write_text(
            json.dumps({"runId": rid, "requestId": order["requestId"], "order": order,
                        "accepted": True, "reply": "late ok",
                        "receipt": {"dispatchState": "completed", "accepted": True,
                                    "native_session_id": "nat-1", "backend": "codex", "account": "acct-a"}}),
            encoding="utf-8",
        )
        (run_dir / "steer-journal.jsonl").write_text(
            json.dumps({"at": "2026-01-01T00:00:00+00:00", "seq": 1, "phase": "submitted"}) + "\n",
            encoding="utf-8",
        )
        (ext_runs / "managed-sessions" / f"{sid}.json").write_text(
            json.dumps({"lastRunId": rid}), encoding="utf-8"
        )

        v6_path = self.base / "legacy-v6.db"
        raw = sqlite3.connect(str(v6_path))
        try:
            raw.executescript(
                f"""
                PRAGMA user_version = 6;
                CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE kv_settings (key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at REAL NOT NULL);
                CREATE TABLE account_pools (backend TEXT NOT NULL, account TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, position INTEGER NOT NULL DEFAULT 0, meta_json TEXT NOT NULL, PRIMARY KEY (backend, account));
                CREATE TABLE account_states (backend TEXT NOT NULL, account TEXT NOT NULL, busy_until REAL NOT NULL DEFAULT 0.0, skipped_until REAL NOT NULL DEFAULT 0.0, skip_reason TEXT NOT NULL DEFAULT '', account_fail_count INTEGER NOT NULL DEFAULT 0, last_account_fail_at REAL NOT NULL DEFAULT 0.0, transient_fail_count INTEGER NOT NULL DEFAULT 0, model_fail_count_json TEXT NOT NULL DEFAULT '{{}}', model_skipped_until_json TEXT NOT NULL DEFAULT '{{}}', last_launch_at REAL NOT NULL DEFAULT 0.0, PRIMARY KEY (backend, account));
                CREATE TABLE active_slots (run_id TEXT PRIMARY KEY, backend TEXT NOT NULL, account TEXT NOT NULL, slot_index INTEGER NOT NULL DEFAULT 0, runner_pid INTEGER, runner_create_time INTEGER, acquired_at REAL NOT NULL, planned_launch_at REAL NOT NULL);
                CREATE TABLE pending_queue (run_id TEXT PRIMARY KEY, seq INTEGER NOT NULL, pinned_backend TEXT, pinned_account TEXT, runner_pid INTEGER, runner_create_time INTEGER, created_at REAL NOT NULL, ready_at REAL NOT NULL DEFAULT 0.0);
                CREATE TABLE executor_policies (backend TEXT PRIMARY KEY, policy_json TEXT NOT NULL, updated_at REAL NOT NULL);
                CREATE TABLE session_account_policies (scope_hash TEXT NOT NULL, backend TEXT NOT NULL, policy_json TEXT NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY (scope_hash, backend));
                CREATE TABLE model_catalogs (cache_key TEXT PRIMARY KEY, payload_json TEXT NOT NULL, saved_at REAL NOT NULL);
                CREATE TABLE host_contexts (owner_session_id TEXT PRIMARY KEY, cwd TEXT, updated_at REAL NOT NULL);
                CREATE TABLE detected_paths (key TEXT PRIMARY KEY, path TEXT NOT NULL, updated_at REAL NOT NULL);
                CREATE TABLE notifications (runs_root TEXT NOT NULL, seq INTEGER NOT NULL, run_id TEXT NOT NULL, payload_json TEXT NOT NULL, created_at REAL NOT NULL, PRIMARY KEY (runs_root, seq));
                INSERT INTO schema_meta (key, value) VALUES ('migrated_legacy', '1');
                INSERT INTO kv_settings (key, value_json, updated_at) VALUES ('notifications.seq:old', '1', 1.0);
                """
            )
            raw.execute(
                "INSERT INTO notifications (runs_root, seq, run_id, payload_json, created_at) VALUES (?, 1, ?, ?, 100.0)",
                (str(ext_runs), rid, json.dumps({"notificationId": f"notif-1-{rid}", "eventId": "ev-1", "type": "turn_completed"})),
            )
            raw.commit()
        finally:
            raw.close()

        v6_path.replace(db.db_path())
        with db.connect() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
            self.assertIsNone(
                conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='notifications'").fetchone()
            )
            self.assertIsNone(
                conn.execute("SELECT 1 FROM kv_settings WHERE key LIKE 'notifications.seq:%'").fetchone()
            )
            row = runs_store.get(rid, conn=conn)
            self.assertIsNotNone(row)
            self.assertEqual(row["state"], "completed")
            self.assertEqual(row["accepted"], 1)
            self.assertEqual(row["reply"], "late ok")
            sess = runs_store.session(conn, sid)
            self.assertIsNotNone(sess)
            self.assertEqual(sess["native_session_id"], "nat-1")
            ev_kinds = {r["kind"] for r in runs_store.events(rid)}
            self.assertEqual(ev_kinds, {"turn_completed", "steer"})


if __name__ == "__main__":
    unittest.main()
