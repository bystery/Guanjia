# -*- coding: utf-8 -*-
"""Panel HTTP + MCP picker_action + modular panel asset checks."""
from __future__ import annotations

import json
import os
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

from butler_lib import accounts, dispatch_queue, panel_assets  # noqa: E402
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

        self._post(picker, "queue-reset-account", {"backend": BACKEND, "account": "a3"})
        snap = self._post(picker, "queue-snapshot", {})
        rows = {row["account"]: row for row in snap["rows"]}
        self.assertEqual(rows["a3"]["status"], "ACTIVE")

    def test_picker_http_actions_contract(self) -> None:
        picker = self._start_picker()
        backend = {"backend": BACKEND}
        init = self._post(picker, "init", backend)
        self.assertEqual([row["id"] for row in init["executors"]], [BACKEND])
        self.assertNotIn("sessionScope", init)

        saved = self._post(picker, "account", {**backend, "account": "a1", "nickname": "changed"})
        self.assertIs(saved["saved"], True)
        settings = self._post(picker, "settings", {**backend, "access": "accept-edits"})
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

        scope = self._post(picker, "session-access", {"allowed": [BACKEND]})
        self.assertEqual(scope["sessionAllowed"], [BACKEND])
        self.assertEqual(self._post(picker, "init", backend)["sessionAllowed"], [BACKEND])
        self.assertEqual(self._post(picker, "login", {"operation": "active"}), {"job": None})

    def test_modular_panel_assets_and_js_syntax(self) -> None:
        import subprocess

        rendered = panel_assets.render_panel_html(version="1.2.0-test", key="test-key")
        self.assertIn("test-key", rendered)
        self.assertIn("1.2.0-test", rendered)
        self.assertNotIn("/* __GUANJIA_PANEL_CSS__ */", rendered)
        self.assertNotIn("/* __GUANJIA_PANEL_JS__ */", rendered)
        self.assertNotIn("需要限制时，为当前执行者选择「允许编辑」", rendered)
        self.assertIn('id="refresh-models"', rendered)
        self.assertIn('id="conn-dot"', rendered)
        self.assertIn('href="/helm.ico"', rendered)
        self.assertIn('id="view-live"', rendered)
        self.assertIn('id="view-hosts"', rendered)
        self.assertIn("closeAccountMenus", rendered)
        self.assertIn("model-add-empty", rendered)
        ico = panel_assets.default_panel_entry().with_name("helm.ico")
        self.assertTrue(ico.is_file() and ico.stat().st_size > 1000)
        for js_path in panel_assets.panel_js_paths(panel_assets.default_panel_entry()):
            proc = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"{js_path.name}: {proc.stderr}")

        # Verify LocalPicker serves /favicon.ico with image/x-icon and allows img-src in CSP.
        picker = LocalPicker(panel_assets.default_panel_entry(), {}, port=0)
        self.addCleanup(picker.close)
        port = urlsplit(picker.url).port
        req = urllib.request.Request(f"http://127.0.0.1:{port}/favicon.ico", headers={"Host": f"127.0.0.1:{port}"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Content-Type"), "image/x-icon")
            self.assertIn("img-src 'self' data:", resp.headers.get("Content-Security-Policy", ""))
            self.assertGreater(len(resp.read()), 1000)

    def test_host_links_toggle_and_soft_gate(self) -> None:
        import tomllib
        from unittest import mock
        from butler_lib import host_links, runtime_config
        from runtime.mcp import mcp_server

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            appdata = Path(tmp) / "appdata"
            (home / ".qoder-cn").mkdir(parents=True)
            (home / ".qoder-cn" / "settings.json").write_text(
                json.dumps({"enabledPlugins": {"x": True}, "mcpServers": {"guanjia": {"command": "old"}, "other": {"command": "keep"}}}),
                encoding="utf-8",
            )
            (home / ".codex").mkdir(parents=True)
            codex_cfg = home / ".codex" / "config.toml"
            codex_cfg.write_text(
                'model = "gpt-6.2-sol"\n\n[mcp_servers.node_repl]\ncommand = "node_repl.exe"\n\n'
                '[mcp_servers.guanjia]\ncommand = "old"\n\n[mcp_servers.guanjia.env]\nGUANJIA_HOST = "codex"\n\n'
                '[[skills.config]]\npath = "C:\\\\s\\\\SKILL.md"\nenabled = false\n\n'
                '[projects."D:\\\\repo"]\ntrust_level = "trusted"\n',
                encoding="utf-8",
            )
            (home / ".zcode" / "cli").mkdir(parents=True)
            (home / ".zcode" / "cli" / "config.json").write_text(
                json.dumps({"mcp": {"servers": {"rea": {"command": "node"}}}, "plugins": {}}),
                encoding="utf-8",
            )
            (home / ".gemini" / "config").mkdir(parents=True)
            (home / ".gemini" / "config" / "mcp_config.json").write_text("", encoding="utf-8")

            # Codex TOML ON -> OFF -> lossless preservation of other tables + backup created.
            res_on = host_links.set_host_enabled("codex", True, home_dir=home, appdata_dir=appdata)
            self.assertTrue(res_on["host"]["enabled"])
            parsed_on = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
            self.assertIn("guanjia", parsed_on["mcp_servers"])
            self.assertIn("node_repl", parsed_on["mcp_servers"])
            self.assertEqual(parsed_on["model"], "gpt-6.2-sol")
            res_off = host_links.set_host_enabled("codex", False, home_dir=home, appdata_dir=appdata)
            self.assertFalse(res_off["host"]["enabled"])
            parsed_off = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
            self.assertNotIn("guanjia", parsed_off["mcp_servers"])
            self.assertIn("node_repl", parsed_off["mcp_servers"])
            self.assertEqual(parsed_off["skills"]["config"], [{"path": "C:\\s\\SKILL.md", "enabled": False}])
            self.assertTrue(host_links.is_disabled("codex"))
            # WorkBuddy AI alias shares the workbuddy toggle.
            host_links.set_host_enabled("workbuddy", False, home_dir=home, appdata_dir=appdata)
            self.assertTrue(host_links.is_disabled("workbuddy_ai"))
            self.assertEqual(runtime_config._match_client_name("cursor"), "cursor")
            self.assertEqual(runtime_config._match_client_name("visual studio code"), "vscode")
            self.assertEqual(runtime_config._match_client_name("trae cn"), "trae_cn")

            # Qoder CN OFF -> ON removes then restores BOTH mcp.json and settings.json mirror.
            qoff = host_links.set_host_enabled("qoder_cn", False, home_dir=home, appdata_dir=appdata)
            self.assertFalse(qoff["host"]["enabled"])
            qsettings = json.loads((home / ".qoder-cn" / "settings.json").read_text(encoding="utf-8"))
            self.assertNotIn("guanjia", qsettings["mcpServers"])
            self.assertIn("other", qsettings["mcpServers"])
            qon = host_links.set_host_enabled("qoder_cn", True, home_dir=home, appdata_dir=appdata)
            self.assertTrue(qon["host"]["enabled"])
            qsettings_on = json.loads((home / ".qoder-cn" / "settings.json").read_text(encoding="utf-8"))
            self.assertIn("guanjia", qsettings_on["mcpServers"])
            self.assertIn("guanjia", json.loads((home / ".qoder-cn" / "mcp.json").read_text(encoding="utf-8"))["mcpServers"])

            # ZCode nested mcp.servers toggle preserves existing servers.
            host_links.set_host_enabled("zcode", True, home_dir=home, appdata_dir=appdata)
            zdoc = json.loads((home / ".zcode" / "cli" / "config.json").read_text(encoding="utf-8"))
            self.assertIn("guanjia", zdoc["mcp"]["servers"])
            self.assertIn("rea", zdoc["mcp"]["servers"])

            # Antigravity 0-byte JSON handled cleanly.
            host_links.set_host_enabled("antigravity", True, home_dir=home, appdata_dir=appdata)
            adoc = json.loads((home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertIn("guanjia", adoc["mcpServers"])

            # VS Code JSONC (comments + trailing comma): detected accurately without pretending disconnected,
            # and refuses destructive overwrite so user comments are preserved.
            vsc_cfg = appdata / "Code" / "User" / "mcp.json"
            vsc_cfg.parent.mkdir(parents=True, exist_ok=True)
            vsc_cfg.write_text(
                '{\n  // user comment\n  "servers": {\n    "guanjia": {"command": "guanjia-mcp",},\n  },\n}\n',
                encoding="utf-8",
            )
            vsc_row = next(r for r in host_links.list_hosts(home_dir=home, appdata_dir=appdata) if r["id"] == "vscode")
            self.assertTrue(vsc_row["configured"])
            self.assertTrue(vsc_row["enabled"])
            with self.assertRaisesRegex(ValueError, "JSONC"):
                host_links.set_host_enabled("vscode", False, home_dir=home, appdata_dir=appdata)
            self.assertFalse(host_links.is_disabled("vscode"))

            # Backups created.
            backups = list((runtime_config.data_dir() / "host-config-backups").glob("*.bak"))
            self.assertGreaterEqual(len(backups), 3)

            # Soft-disconnect gate blocks tools immediately without restarting server.
            with mock.patch.dict(os.environ, {"GUANJIA_HOST": "codex", "GUANJIA_HOOK_ROLE": ""}):
                self.assertEqual(mcp_server._tools_for_host(), [])
                call_out = mcp_server._tools_call({"name": "guanjia_status", "arguments": {}})
                self.assertTrue(call_out["isError"])
                self.assertIn("E_HOST_DISCONNECTED", call_out["content"][0]["text"])

    def test_runs_live_and_detail_actions(self) -> None:
        from butler_lib import db, runs_store, workcopy

        # 1) Live run with non-Git workcopy verifies baseline diff accuracy & on-demand includeDiff.
        src = Path(self._tmp.name) / "nongit_src"
        src.mkdir()
        (src / "keep.txt").write_text("unchanged\n", encoding="utf-8")
        (src / "edit.txt").write_text("before\n", encoding="utf-8")
        order = {
            "runId": "w-butler-" + "a" * 32,
            "requestId": "req-live-1",
            "cwd": str(src),
            "backend": "codex",
            "account": "a1",
            "model": "gpt-6-test",
            "goal": "check live inspector",
        }
        ws = workcopy.Workspace(order)
        ws.prepare()
        self.addCleanup(ws.release_after_run)
        base_idx = ws.directory / "base.index"
        idx_before = base_idx.read_bytes()
        (ws.task / "edit.txt").write_text("after\n", encoding="utf-8")
        (ws.task / "added.txt").write_text("new file\n", encoding="utf-8")

        with db.transaction() as conn:
            runs_store.insert_run(conn, runtime_root := Path(os.environ["GUANJIA_RUNS_ROOT"]), order)
        run_dir = runtime_root / order["runId"]
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "native-reply.txt").write_text("streaming chunk 1\nstreaming chunk 2", encoding="utf-8")

        picker = self._start_picker()
        live = self._post(picker, "runs-live", {})
        self.assertEqual(live["liveCount"], 1)
        self.assertEqual(live["items"][0]["runId"], order["runId"])

        # Output tab skips full diff computation when includeDiff=False, while still returning file count.
        lite = self._post(picker, "run-detail", {"runId": order["runId"], "includeDiff": False})
        self.assertTrue(lite["isLive"])
        self.assertFalse(lite["diffLoaded"])
        self.assertIn("streaming chunk 2", lite["reply"])
        self.assertEqual(lite["liveGit"]["changedCount"], 2)
        self.assertEqual(lite["liveGit"]["diff"], "")
        self.assertNotIn("keep.txt", lite["liveGit"]["status"])

        # Diff tab returns real baseline diff (no false 'D keep.txt') and leaves base.index untouched.
        detail = self._post(picker, "run-detail", {"runId": order["runId"], "includeDiff": True})
        self.assertTrue(detail["diffLoaded"])
        self.assertIn("M edit.txt", detail["liveGit"]["status"])
        self.assertIn("A added.txt", detail["liveGit"]["status"])
        self.assertNotIn("keep.txt", detail["liveGit"]["status"])
        self.assertIn("+after", detail["liveGit"]["diff"])
        self.assertEqual(base_idx.read_bytes(), idx_before)

    def test_create_shortcut_cscript_fallback(self) -> None:
        from unittest import mock
        from runtime.mcp import mcp_server

        if os.name != "nt":
            self.skipTest("Windows only")
        real_which = __import__("shutil").which
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("shutil.which", side_effect=lambda name: None if name == "pwsh" else real_which(name)):
                res = mcp_server.create_desktop_shortcut(desktop_dir=Path(tmp))
            self.assertTrue(res["created"])
            self.assertTrue(Path(res["path"]).is_file())

    def test_panel_stop_refuses_embedded_mcp_endpoint(self) -> None:
        from unittest import mock
        from butler_lib import picker_http, process_identity, runtime_config
        from runtime.mcp import mcp_server

        ep = picker_http._panel_endpoint_path(runtime_config.panel_port())
        ep.write_text(
            json.dumps({"pid": os.getpid(), "created": process_identity.create_time(os.getpid()), "port": runtime_config.panel_port(), "probe": "p", "standalone": False}),
            encoding="utf-8",
        )
        with mock.patch.object(mcp_server.subprocess, "run", side_effect=AssertionError("must not kill embedded MCP")):
            rc = mcp_server.panel_stop()
        self.assertEqual(rc, 1)
        self.assertTrue(ep.is_file())

    def test_auto_refresh_switches_and_targeted_refresh_contract(self) -> None:
        picker = self._start_picker()
        # Global per-tool autoRefreshToken switch defaults to True and persists.
        initial = self._post(picker, "settings", {"backend": BACKEND})
        self.assertIs(initial["settings"]["autoRefreshToken"], True)
        rows = {row["account"]: row for row in initial["accounts"]}
        self.assertIs(rows["a1"]["autoRefresh"], True)
        self.assertIs(rows["a1"]["effectiveAutoRefresh"], True)

        off = self._post(picker, "settings", {"backend": BACKEND, "autoRefreshToken": False})
        self.assertIs(off["settings"]["autoRefreshToken"], False)
        rows_off = {row["account"]: row for row in off["accounts"]}
        self.assertIs(rows_off["a1"]["effectiveAutoRefresh"], False)

        # Re-enable global switch and disable single-account autoRefresh.
        self._post(picker, "settings", {"backend": BACKEND, "autoRefreshToken": True})
        self._post(picker, "account", {"backend": BACKEND, "account": "a1", "autoRefresh": False})
        after = self._post(picker, "settings", {"backend": BACKEND})
        rows_after = {row["account"]: row for row in after["accounts"]}
        self.assertIs(rows_after["a1"]["autoRefresh"], False)
        self.assertIs(rows_after["a1"]["effectiveAutoRefresh"], False)
        self.assertIs(rows_after["a2"]["effectiveAutoRefresh"], True)

        # External read-only synced account rejects enabling local HTTP autoRefresh.
        accounts.save_account(BACKEND, [], "a2", {"externalRefreshOnly": True, "autoRefresh": False})
        port = urlsplit(picker.url).port
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api",
            data=json.dumps({"action": "account", "args": {"backend": BACKEND, "account": "a2", "autoRefresh": True}}).encode("utf-8"),
            method="POST",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": f"http://127.0.0.1:{port}",
                "X-Guanjia-Key": picker.key,
                "Content-Type": "application/json",
            },
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 400)

        # Targeted refresh endpoint returns structured status + persisted observation on failure.
        refresh_res = self._post(picker, "account-refresh-token", {"backend": BACKEND, "account": "a1"})
        self.assertEqual(refresh_res["account"], "a1")
        self.assertEqual(refresh_res["mode"], "http_refresh")
        self.assertIs(refresh_res["refreshed"], False)
        self.assertIn("quota", refresh_res)
        self.assertIn("loginStatus", refresh_res)

        # Auto-refresh disabled probe must NOT penalize the account with SKIPPED_12H.
        from unittest import mock
        from butler_lib import executor_settings

        fake_adapter = mock.MagicMock(
            quota=lambda _entry: {"status": "authentication_required", "reason": "auto_refresh_disabled"},
            reply_only=False,
            default_model=None,
        )
        with mock.patch.object(executor_settings, "get_backend", return_value=fake_adapter):
            executor_settings.quota_test(BACKEND, "a1")
        snap_after = self._post(picker, "queue-snapshot", {})
        row_a1 = next(r for r in snap_after["rows"] if r["account"] == "a1")
        self.assertNotEqual(row_a1["status"], "SKIPPED_12H")

        # Targeted refresh success automatically clears an existing SKIPPED_12H penalty on a3.
        with mock.patch("butler_lib.workbuddy_credentials.ensure", return_value={"status": "ready", "refreshed": True}), \
             mock.patch.object(executor_settings, "quota_test", return_value={
                 "backend": BACKEND, "account": "a3",
                 "quota": {"status": "observed", "remainingCredits": 100.0},
                 "loginStatus": "observed",
             }):
            ok_refresh = self._post(picker, "account-refresh-token", {"backend": BACKEND, "account": "a3"})
        self.assertIs(ok_refresh["refreshed"], True)
        snap_cleared = self._post(picker, "queue-snapshot", {})
        row_a3 = next(r for r in snap_cleared["rows"] if r["account"] == "a3")
        self.assertEqual(row_a3["status"], "ACTIVE")

        # Reply-only web backend rejects autoRefreshToken.
        web_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api",
            data=json.dumps({"action": "settings", "args": {"backend": "deepseek_web", "autoRefreshToken": False}}).encode("utf-8"),
            method="POST",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": f"http://127.0.0.1:{port}",
                "X-Guanjia-Key": picker.key,
                "Content-Type": "application/json",
            },
        )
        with self.assertRaises(urllib.error.HTTPError) as web_ctx:
            urllib.request.urlopen(web_req, timeout=5)
        self.assertEqual(web_ctx.exception.code, 400)

        # Panel HTML includes the minimal auto-refresh toggle and targeted menu actions.
        rendered = panel_assets.render_panel_html(version="1.2.1", key="k")
        self.assertIn('id="auto-refresh-toggle"', rendered)
        self.assertIn('data-action="refresh-token"', rendered)
        self.assertIn('data-action="toggle-auto-refresh"', rendered)


if __name__ == "__main__":
    unittest.main()
