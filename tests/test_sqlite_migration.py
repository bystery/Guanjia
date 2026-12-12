# -*- coding: utf-8 -*-
"""Tests for unified SQLite storage (guanjia.db) initialization and schema guarantees."""
from __future__ import annotations

import json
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
        cfg = dispatch_queue.snapshot()["config"]
        self.assertEqual(cfg["maxConcurrency"], 6)
        self.assertEqual(cfg["scaffolds"]["codex"]["maxAccountInFlight"], 3)

        executor_policy.update("codex", {"enabled": True, "access": "accept-edits", "defaultModel": "gpt-5"})
        self.assertEqual(executor_policy.read("codex")["access"], "accept-edits")
        session_access.update_allowed(["codex", "zcode"])
        self.assertEqual(session_access.read_allowed(), ["codex", "zcode"])
        install_paths.save_detected_paths({"GUANJIA_NODE": "C:/node.exe"})
        self.assertEqual(install_paths.saved_paths(), {"GUANJIA_NODE": "C:/node.exe"})

        with db.read_only() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
            for legacy_table in ("notifications", "host_contexts"):
                self.assertIsNone(
                    conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (legacy_table,),
                    ).fetchone()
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

    def test_v6_migrates_miaoshou_identity_digest_to_uid(self) -> None:
        import hashlib
        import json

        with db.connect():
            pass
        raw = sqlite3.connect(str(db.db_path()))
        try:
            raw.execute(
                "INSERT INTO account_pools (backend, account, enabled, position, meta_json) VALUES (?, ?, 1, 0, ?)",
                ("miaoshou", "acct-ms", json.dumps({"uid": "1001", "identityDigest": "legacy_token_hash"})),
            )
            raw.execute("PRAGMA user_version = 6")
            raw.commit()
        finally:
            raw.close()

        pool = accounts.load_pool("miaoshou")
        expected = hashlib.sha256(b"miaoshou-uid:1001").hexdigest()
        self.assertEqual(pool[0]["identityDigest"], expected)

    def test_v6_migration_rejects_corrupt_meta_without_advancing_schema(self) -> None:
        for payload in ("[]", "null", "{"):
            with self.subTest(payload=payload):
                db.db_path().unlink(missing_ok=True)
                with db.connect():
                    pass
                raw = sqlite3.connect(str(db.db_path()))
                try:
                    raw.execute(
                        "INSERT INTO account_pools (backend, account, enabled, position, meta_json) VALUES (?, ?, 1, 0, ?)",
                        ("miaoshou", "acct-ms", payload),
                    )
                    raw.execute("UPDATE schema_meta SET value = '6' WHERE key = 'schema_version'")
                    raw.execute("PRAGMA user_version = 6")
                    raw.commit()
                finally:
                    raw.close()

                with self.assertRaises(ValueError):
                    with db.connect():
                        pass

                raw = sqlite3.connect(str(db.db_path()))
                try:
                    self.assertEqual(raw.execute("PRAGMA user_version").fetchone()[0], 6)
                    self.assertEqual(
                        raw.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()[0],
                        "6",
                    )
                    self.assertEqual(
                        raw.execute("SELECT meta_json FROM account_pools WHERE account = 'acct-ms'").fetchone()[0],
                        payload,
                    )
                finally:
                    raw.close()

    def test_kv_decoding_rejects_null_and_wrong_shapes(self) -> None:
        with db.transaction() as conn:
            self.assertEqual(db.read_kv_object(conn, "missing.object"), {})
            self.assertEqual(db.read_kv_list(conn, "missing.list"), [])

            db.write_kv(conn, "null.object", None)
            with self.assertRaisesRegex(ValueError, "null.object"):
                db.read_kv_object(conn, "null.object")

            db.write_kv(conn, "wrong.object", [])
            with self.assertRaisesRegex(ValueError, "wrong.object"):
                db.read_kv_object(conn, "wrong.object")

            db.write_kv(conn, "wrong.list", {})
            with self.assertRaisesRegex(ValueError, "wrong.list"):
                db.read_kv_list(conn, "wrong.list")

            conn.execute("INSERT INTO kv_settings (key, value_json, updated_at) VALUES ('bad.json', '{', 1)")
        with self.assertRaisesRegex(ValueError, "bad.json"):
            db.get_kv_object("bad.json")

    def test_queue_decoders_reject_invalid_values(self) -> None:
        with self.assertRaises(ValueError):
            queue_store.as_float("tomorrow")
        with self.assertRaises(ValueError):
            queue_store.decode_exclusions(json.dumps({"accounts": "codex:a"}))
        with self.assertRaises(ValueError):
            queue_store.decode_exclusions(json.dumps({"accounts": [["codex"]], "backends": []}))
        with self.assertRaises(ValueError):
            queue_store.decode_exclusions(json.dumps({"accounts": [], "backends": "qoder"}))

    def test_session_carry_over_propagates_copy_failure(self) -> None:
        old_dir = self.base / "old-profile"
        new_dir = self.base / "new-profile"
        (old_dir / "sessions").mkdir(parents=True)
        (old_dir / "sessions" / "history.json").write_text("{}", encoding="utf-8")
        new_dir.write_text("not a directory", encoding="utf-8")
        with self.assertRaises(OSError):
            accounts._carry_over_sessions("codex", old_dir, new_dir)

    def test_rejects_unexpected_schema_version(self) -> None:
        for version in (8, 99):
            with self.subTest(version=version):
                raw = sqlite3.connect(str(db.db_path()))
                try:
                    raw.execute(f"PRAGMA user_version = {version}")
                    raw.commit()
                finally:
                    raw.close()
                with self.assertRaisesRegex(RuntimeError, f"Unsupported guanjia.db schema version {version}"):
                    with db.connect():
                        pass


if __name__ == "__main__":
    unittest.main()
