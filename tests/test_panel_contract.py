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

from butler_lib import dispatch_queue, panel_assets  # noqa: E402
from butler_lib.picker_http import LocalPicker  # noqa: E402

BACKEND = "workbuddy"
ACCOUNTS = ("a1", "a2", "a3", "a4")
STATUSES = {"ACTIVE", "BUSY_PAUSE", "SKIPPED_12H", "DISABLED"}
PROBE_KEYS = {"connected", "account_info", "quota_summary", "models", "reason"}


def _settings_stub(_values: dict) -> dict:
    return {
        "accounts": [
            {
                "account": "a1",
                "nickname": "n1",
                "loginStatus": "observed",
                "quota": {"status": "observed", "remainingCredits": 1},
            }
        ],
        "settings": {"allowedModels": ["m1"]},
    }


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

        pool = {
            BACKEND: [
                {"account": name, "enabled": name != "a4", "nativeProfile": name}
                for name in ACCOUNTS
            ]
        }
        (data / "account-pools.json").write_text(json.dumps(pool, ensure_ascii=False), encoding="utf-8")
        for name in ACCOUNTS:
            (data / "native-accounts" / BACKEND / name).mkdir(parents=True)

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
        picker = LocalPicker(None, {"settings": _settings_stub}, port=0)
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

        self._post(picker, "queue-reset-account", {"backend": BACKEND, "account": "a3"})
        snap = self._post(picker, "queue-snapshot", {})
        rows = {row["account"]: row for row in snap["rows"]}
        self.assertEqual(rows["a3"]["status"], "ACTIVE")

        probe = self._post(picker, "queue-test", {"backend": BACKEND, "account": "a1"})
        self.assertEqual(set(probe), PROBE_KEYS)
        self.assertIs(probe["connected"], True)
        self.assertEqual(probe["models"], ["m1"])

    def test_mcp_picker_action_contract(self) -> None:
        from runtime.mcp import mcp_server
        from runtime.mcp import mcp_tools_account

        picker = self._start_picker()
        saved = dict(mcp_server._context.local_pickers)
        self.addCleanup(lambda: (mcp_server._context.local_pickers.clear(), mcp_server._context.local_pickers.update(saved)))
        mcp_server._context.local_pickers["panel-contract"] = picker

        def action(name: str) -> dict:
            return mcp_tools_account._tool_picker_action(mcp_server._context,
                {"key": picker.key, "action": name, "args": {}}
                if name == "queue-snapshot"
                else {"key": picker.key, "action": name, "args": {"backend": BACKEND, "account": "a1"}}
            )

        snap = self._post(picker, "queue-snapshot", {})
        via_mcp = action("queue-snapshot")
        self.assertEqual(set(via_mcp), set(snap))
        self.assertEqual({row["status"] for row in via_mcp["rows"]}, {row["status"] for row in snap["rows"]})

        probe = self._post(picker, "queue-test", {"backend": BACKEND, "account": "a1"})
        probe_mcp = action("queue-test")
        self.assertEqual(set(probe_mcp), PROBE_KEYS)
        self.assertEqual(probe_mcp["connected"], probe["connected"])
        self.assertEqual(probe_mcp["models"], probe["models"])

    def test_modular_panel_assets_and_js_syntax(self) -> None:
        rendered = panel_assets.render_panel_html(version="1.1.0-test", key="test-key")
        self.assertIn("test-key", rendered)
        self.assertIn("1.1.0-test", rendered)
        self.assertNotIn("/* __GUANJIA_PANEL_CSS__ */", rendered)
        self.assertNotIn("/* __GUANJIA_PANEL_JS__ */", rendered)

        js_file = ROOT / "runtime" / "mcp" / "panel" / "panel.js"
        bundled = ROOT / "runtime" / "node" / "node.exe"
        node = str(bundled) if bundled.is_file() else "node"
        proc = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, f"node --check 失败:\n{proc.stdout}\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()
