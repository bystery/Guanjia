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


if __name__ == "__main__":
    unittest.main()
