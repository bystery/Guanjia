# -*- coding: utf-8 -*-
"""Panel HTTP + MCP picker_action + modular panel asset & JS syntax checks."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
for _entry in (ROOT / "runtime" / "guanjia", ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from butler_lib import accounts, db, dispatch_queue, panel_assets, queue_store, workbuddy_session  # noqa: E402
from butler_lib.picker_http import LocalPicker  # noqa: E402

BACKEND = "workbuddy"
ACCOUNTS = ("a1", "a2", "a3", "a4")
STATUSES = {"ACTIVE", "BUSY_PAUSE", "SKIPPED_12H", "DISABLED"}


class PanelContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        data, runs = base / "data", base / "runs"
        data.mkdir()
        runs.mkdir()
        self._saved_env = {}
        for key, value in (("GUANJIA_DATA_DIR", str(data)), ("GUANJIA_RUNS_ROOT", str(runs))):
            self._saved_env[key] = os.environ.get(key)
            os.environ[key] = value
        self.addCleanup(self._restore_env)

        for name in ACCOUNTS:
            (data / "native-accounts" / BACKEND / name).mkdir(parents=True)
            accounts.save_account(
                BACKEND, [], name, {"enabled": name != "a4", "nativeProfile": name}, add=True
            )

        dispatch_queue.set_config({"scaffolds": {BACKEND: {"maxAccountInFlight": 1}}})
        dispatch_queue.record_outcome(BACKEND, "a2", category="rate_limited")
        dispatch_queue.record_outcome(BACKEND, "a2", category="rate_limited")
        for _ in range(3):
            dispatch_queue.record_outcome(BACKEND, "a3", category="account_unavailable")
            dispatch_queue.record_outcome(BACKEND, "a1", category="model_unavailable", model="m1")

    def _restore_env(self) -> None:
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _start_picker(self) -> LocalPicker:
        from runtime.mcp import mcp_server
        from runtime.mcp.mcp_tools_account import picker_actions

        ctx = mcp_server._context
        picker = LocalPicker(None, picker_actions(ctx), port=0)
        self.addCleanup(picker.close)
        return picker

    def _post(self, picker: LocalPicker, action: str, args: dict) -> dict:
        port = urlsplit(picker.url).port
        self.assertIsInstance(port, int)
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/api",
            data=json.dumps({"action": action, "args": args}).encode("utf-8"),
            method="POST",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": f"http://127.0.0.1:{port}",
                "X-Guanjia-Key": picker.key,
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 200)
            return json.loads(response.read().decode("utf-8"))

    def test_http_panel_contract(self) -> None:
        picker = self._start_picker()
        snap = self._post(picker, "queue-snapshot", {})
        self.assertEqual(snap["config"]["scaffolds"][BACKEND]["maxAccountInFlight"], 1)
        rows = {row["account"]: row for row in snap["rows"]}
        self.assertEqual({row["status"] for row in rows.values()}, STATUSES)
        self.assertEqual(rows["a1"]["status"], "ACTIVE")
        self.assertEqual(rows["a2"]["status"], "BUSY_PAUSE")
        self.assertEqual(rows["a3"]["status"], "SKIPPED_12H")
        self.assertEqual(rows["a4"]["status"], "DISABLED")
        self.assertIn("m1", rows["a1"]["modelSkippedUntil"])

        set_result = self._post(
            picker,
            "queue-set-config",
            {"patch": {"scaffolds": {BACKEND: {"maxAccountInFlight": 2}}}},
        )
        config = set_result.get("config") or set_result
        self.assertEqual(config["scaffolds"][BACKEND]["maxAccountInFlight"], 2)

        expired = {"error_code": "E_WORKBUDDY_SESSION_EXPIRED"}
        for backend in (BACKEND, "workbuddy_ai"):
            for _ in range(3):
                refusal = workbuddy_session.confirm_session_status(expired, backend, "a3")
            self.assertEqual(refusal["sessionExpiryStreak"], 3)

        self._post(picker, "queue-reset-account", {"backend": BACKEND, "account": "a3"})
        self.assertIsNone(db.get_kv(queue_store.workbuddy_session_failure_key(BACKEND, "a3")))
        next_refusal = workbuddy_session.confirm_session_status(expired, BACKEND, "a3")
        self.assertEqual(next_refusal["sessionExpiryStreak"], 1)
        self.assertEqual(next_refusal["error_code"], "E_BACKEND_TRANSIENT")
        ai_refusal = workbuddy_session.confirm_session_status(expired, "workbuddy_ai", "a3")
        self.assertEqual(ai_refusal["sessionExpiryStreak"], 4)
        snap = self._post(picker, "queue-snapshot", {})
        rows = {row["account"]: row for row in snap["rows"]}
        self.assertEqual(rows["a3"]["status"], "ACTIVE")

    def test_mcp_picker_action_contract(self) -> None:
        from runtime.mcp import mcp_server
        from runtime.mcp import mcp_tools_account

        picker = self._start_picker()
        saved_picker = mcp_server._context.local_picker
        self.addCleanup(setattr, mcp_server._context, "local_picker", saved_picker)
        mcp_server._context.local_picker = picker

        def action(name: str, values: dict) -> dict:
            return mcp_tools_account._tool_picker_action(mcp_server._context,
                {"key": picker.key, "action": name, "args": values},
            )

        backend = {"backend": BACKEND}
        init = self._post(picker, "init", backend)
        self.assertEqual([row["id"] for row in init["executors"]], [BACKEND])
        self.assertNotIn("sessionScope", init)
        self.assertNotIn("sessionScope", action("init", backend))

        saved = self._post(picker, "account", {**backend, "account": "a1", "nickname": "changed"})
        self.assertIs(saved["saved"], True)
        settings = action("settings", {**backend, "access": "accept-edits"})
        rows = {row["account"]: row for row in settings["accounts"]}
        self.assertEqual(rows["a1"]["nickname"], "changed")
        self.assertEqual(self._post(picker, "settings", backend)["globalSettings"]["access"], "accept-edits")

        qtest = self._post(picker, "quota-test", {**backend, "account": "a1"})
        self.assertEqual(qtest["account"], "a1")
        self.assertIn("quota", qtest)
        qall = self._post(picker, "quota-refresh-all", backend)
        self.assertEqual(qall["backend"], BACKEND)
        self.assertEqual(qall["refreshed"], 3)

        # Re-login with matching identityDigest updates existing account in place rather than failing as duplicate.
        accounts.save_account(BACKEND, [], "a1", {"identityDigest": "digest-a1", "uid": "uid-a1", "enabled": False})
        acct_id, reconnected = accounts.upsert_login_account(
            BACKEND, [], "newprof1" * 4,
            {"nativeProfile": "newprof1" * 4, "identityDigest": "digest-a1", "uid": "uid-a1", "nickname": "fresh"},
        )
        self.assertEqual(acct_id, "a1")
        self.assertTrue(reconnected)
        refreshed_a1 = next(row for row in accounts.load_pool(BACKEND, [], include_disabled=True) if row["account"] == "a1")
        self.assertTrue(refreshed_a1["enabled"])
        self.assertEqual(refreshed_a1["nativeProfile"], "newprof1" * 4)
        self.assertEqual(refreshed_a1["nickname"], "changed")

        scope = action("session-access", {"allowed": [BACKEND]})
        self.assertEqual(scope["sessionAllowed"], [BACKEND])
        self.assertEqual(self._post(picker, "init", backend)["sessionAllowed"], [BACKEND])
        self.assertEqual(self._post(picker, "login", {"operation": "active"}), {"job": None})
        self.assertEqual(action("login", {"operation": "active"}), {"job": None})

    def test_modular_panel_assets_and_js_syntax(self) -> None:
        rendered = panel_assets.render_panel_html(version="1.2.0-test", key="test-key")
        self.assertIn("test-key", rendered)
        self.assertIn("1.2.0-test", rendered)
        self.assertNotIn("/* __GUANJIA_PANEL_CSS__ */", rendered)
        self.assertNotIn("/* __GUANJIA_PANEL_JS__ */", rendered)
        self.assertNotIn("需要限制时，为当前执行者选择「允许编辑」", rendered)
        self.assertIn('id="refresh-models"', rendered)
        self.assertIn("closeAccountMenus", rendered)
        self.assertIn("model-add-empty", rendered)

        for js_file in panel_assets.panel_js_paths(ROOT / "runtime" / "mcp" / "panel" / "index.html"):
            proc = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, f"{js_file.name} node --check 失败:\n{proc.stdout}\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()
