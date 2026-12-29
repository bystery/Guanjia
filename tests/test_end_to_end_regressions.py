# -*- coding: utf-8 -*-
"""轻量结果投影与面板复用契约。"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _entry in (str(_REPO_ROOT / "runtime" / "guanjia"), str(_REPO_ROOT)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

os.environ.pop("GUANJIA_RUNTIME_ROOT", None)

from runtime.mcp import mcp_server  # noqa: E402


class ResultAndPanelContractTests(unittest.TestCase):
    def test_failed_slim_result_keeps_status(self):
        from runtime.mcp import mcp_tools_query
        slim = mcp_tools_query._slim_result({"status": "failed", "headline": "执行失败"})
        self.assertEqual(slim, {"status": "failed", "error": "执行失败"})

    def test_slim_result_preserves_children_summary_when_present(self):
        from runtime.mcp import mcp_tools_query
        children = {"total": 2, "completed": 2, "childrenIncomplete": False}
        slim = mcp_tools_query._slim_result({
            "status": "ok", "reply": "done", "artifacts": [],
            "summary": {"accepted": True}, "childrenSummary": children,
        })
        self.assertEqual(slim.get("childrenSummary"), children)

    def test_slim_result_preserves_delivery_uncertain_and_reply_file(self):
        from runtime.mcp import mcp_tools_query
        with mock.patch.dict(os.environ, {"GUANJIA_REPLY_PREVIEW_CHARS": "200"}):
            slim = mcp_tools_query._slim_result({
                "status": "ok",
                "reply": "a" * 300,
                "replyFile": "C:/tmp/reply-full.txt",
                "artifacts": [],
                "summary": {"accepted": True},
                "deliveryUncertain": True,
                "headline": "疑似配额假完成",
                "warnings": ["quota prompt detected"],
            })
        self.assertTrue(slim["deliveryUncertain"])
        self.assertEqual(slim["headline"], "疑似配额假完成")
        self.assertEqual(slim["warnings"], ["quota prompt detected"])
        self.assertTrue(slim["replyTruncated"])
        self.assertEqual(slim["replyFile"], "C:/tmp/reply-full.txt")

    def test_panel_failover_takes_over_when_reused_proxy_present(self):
        from butler_lib import picker_http
        proxy = picker_http._ReusedPicker("http://127.0.0.1:18765/")
        with mock.patch.object(mcp_server._context, "local_picker", proxy), \
                mock.patch.object(mcp_server, "_last_panel_check_at", 0.0), \
                mock.patch.object(mcp_server, "_start_fixed_panel",
                                  return_value="http://127.0.0.1:18765/") as start_mock:
            mcp_server._ensure_fixed_panel()
        self.assertEqual(start_mock.call_count, 1)

    def test_panel_tool_reuses_same_process_local_picker(self):
        from runtime.mcp import mcp_tools_account

        class _Panel:
            key = "panel-key-1"
            url = "http://127.0.0.1:18765/"

        with mock.patch.object(mcp_server._context, "local_picker", _Panel()), \
                mock.patch.object(mcp_tools_account.LocalPicker, "attach_or_create",
                                  side_effect=AssertionError("同进程面板存在时不应重新探测端口")):
            out = mcp_tools_account._tool_panel(mcp_server._context, {"openBrowser": False})
        self.assertEqual(out["panelUrl"], "http://127.0.0.1:18765/")
        self.assertFalse(out["opened"])

    def test_workcopy_git_excludes_pycache_and_serializes_concurrent_prepare(self):
        import concurrent.futures
        import subprocess
        import tempfile
        from butler_lib import workcopy

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            repo = Path(tmp) / "repo"
            runs = Path(tmp) / "runs"
            data.mkdir()
            repo.mkdir()
            runs.mkdir()
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
            # Create untracked __pycache__/*.pyc on both sides (no .gitignore in repo).
            (repo / "__pycache__").mkdir()
            (repo / "__pycache__" / "app.cpython-312.pyc").write_bytes(b"old-pyc")

            def prepare_one(idx: int):
                order = {"runId": f"w-butler-{idx:032x}", "cwd": str(repo), "goal": "g"}
                ws = workcopy.Workspace(order)
                local, base = ws.prepare()
                return ws, local, base

            with mock.patch.dict(os.environ, {"GUANJIA_DATA_DIR": str(data), "GUANJIA_RUNS_ROOT": str(runs)}):
                with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                    prepared = list(pool.map(prepare_one, [1, 2, 3]))
                ws0, local0, base0 = prepared[0]
                try:
                    task_dir = Path(local0["cwd"])
                    (task_dir / "app.py").write_text("x = 2\n", encoding="utf-8")
                    (task_dir / "__pycache__").mkdir(exist_ok=True)
                    (task_dir / "__pycache__" / "app.cpython-312.pyc").write_bytes(b"worker-pyc")
                    (repo / "__pycache__" / "app.cpython-312.pyc").write_bytes(b"main-pyc")
                    rdir = runs / f"w-butler-{1:032x}"
                    rdir.mkdir()
                    delivery = ws0.settle(base0, rdir, accepted=True)
                    self.assertEqual(delivery["state"], "merged", delivery)
                    self.assertEqual(delivery["changedFiles"], ["app.py"])
                finally:
                    for ws, _, _ in prepared:
                        ws.release()

    def test_dispatch_once_applies_explicit_model_and_effort(self):
        import tempfile
        from butler_lib import accounts, catalog, dispatch_runner, executor_policy, runs_store

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            runs = Path(tmp) / "runs"
            data.mkdir()
            runs.mkdir()
            with mock.patch.dict(os.environ, {"GUANJIA_DATA_DIR": str(data), "GUANJIA_RUNS_ROOT": str(runs)}):
                executor_policy.update("codex", {"allowedModels": ["panel-default"]})
                (data / "native-accounts" / "codex" / "acc1").mkdir(parents=True)
                accounts.save_account("codex", [], "acc1", {"enabled": True, "nativeProfile": "acc1"}, add=True)
                rid = "w-butler-" + "b" * 32
                order = {
                    "runId": rid, "requestId": "req-exp-1", "cwd": tmp,
                    "backend": "codex", "account": "acc1",
                    "model": "explicit-codex-model", "effort": "high",
                    "explicitModel": True, "explicitEffort": True, "goal": "test",
                }
                from butler_lib import db
                with db.transaction() as conn:
                    runs_store.insert_run(conn, runs, order)
                rdir = runs / rid
                rdir.mkdir()
                captured = {}

                def fake_run_order(backend, prompt, cwd, run_dir, profile, timeout_s):
                    captured.update(profile)
                    return {"accepted": True, "dispatchState": "completed", "reply": "ok"}

                from butler_lib import backend_core
                with mock.patch.object(dispatch_runner, "run_order", side_effect=fake_run_order), \
                        mock.patch.object(backend_core.Backend, "availability", return_value={"available": True}), \
                        mock.patch.object(accounts, "native_pool_gate", return_value=False), \
                        mock.patch.object(catalog, "account_model_offers", return_value={}):
                    receipt = dispatch_runner._dispatch_once(
                        "codex", "hello", Path(tmp), rdir, order, {"account": "acc1"}, "explicit-codex-model", 30
                    )
                self.assertTrue(receipt["accepted"], receipt)
                self.assertEqual(captured.get("model"), "explicit-codex-model")
                self.assertEqual(captured.get("effort"), "high")
                self.assertEqual(receipt.get("requestedEffort"), "high")

    def test_queue_admission_uses_explicit_model_override_cooldown(self):
        import tempfile
        import time
        from butler_lib import db, queue_admission, queue_store

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            with mock.patch.dict(os.environ, {"GUANJIA_DATA_DIR": str(data)}):
                now = time.time()
                admission = queue_admission.AdmissionSnapshot(
                    accounts={"codex": {"acc1": (True, None)}},
                    models={"codex": ("model-a",)},
                    disabled_backends=frozenset(),
                    stale_waiters=(),
                )
                with db.transaction() as conn:
                    queue_store.save_account_state(conn, "codex", "acc1", {
                        **queue_store.fresh_account_row(),
                        "modelSkippedUntil": {"model-a": now + 3600},
                    })
                    blocked = queue_admission.pool_availability(conn, admission, now=now, backend_filter="codex")
                    allowed = queue_admission.pool_availability(
                        conn, admission, now=now, backend_filter="codex", model_override="model-b"
                    )
                self.assertEqual(blocked["serviceable"], 0)
                self.assertEqual(allowed["serviceable"], 1)

    def test_workcopy_git_excludes_staged_pyc(self):
        import subprocess
        import tempfile
        from butler_lib import workcopy

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            repo = Path(tmp) / "repo"
            runs = Path(tmp) / "runs"
            data.mkdir()
            repo.mkdir()
            runs.mkdir()
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "__pycache__").mkdir()
            (repo / "__pycache__" / "app.cpython-312.pyc").write_bytes(b"v1")
            subprocess.run(["git", "-C", str(repo), "add", "app.py", "__pycache__/app.cpython-312.pyc"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

            with mock.patch.dict(os.environ, {"GUANJIA_DATA_DIR": str(data), "GUANJIA_RUNS_ROOT": str(runs)}):
                ws = workcopy.Workspace({"runId": f"w-butler-{9:032x}", "cwd": str(repo), "goal": "g"})
                local, base = ws.prepare()
                try:
                    task_dir = Path(local["cwd"])
                    (task_dir / "app.py").write_text("x = 2\n", encoding="utf-8")
                    (task_dir / "__pycache__").mkdir(exist_ok=True)
                    (task_dir / "__pycache__" / "app.cpython-312.pyc").write_bytes(b"worker-v2")
                    subprocess.run(["git", "-C", str(task_dir), "add", "-f", "__pycache__/app.cpython-312.pyc"], check=True)
                    (repo / "__pycache__" / "app.cpython-312.pyc").write_bytes(b"main-v2")
                    rdir = runs / f"w-butler-{9:032x}"
                    rdir.mkdir()
                    delivery = ws.settle(base, rdir, accepted=True)
                    self.assertEqual(delivery["state"], "merged", delivery)
                    self.assertEqual(delivery["changedFiles"], ["app.py"])
                finally:
                    ws.release()


if __name__ == "__main__":
    unittest.main()
