# -*- coding: utf-8 -*-
"""MCP 工具面与工作流隔离的离线回归测试。

全部读写限制在 tempfile.TemporaryDirectory()：不真实派工、不联网、不触碰
安装副本或用户运行目录。sys.path 自举本工作副本的 runtime/guanjia 与
runtime/mcp，并显式摘掉宿主注入的运行时根/数据根环境变量后再导入模块。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_REPO_ROOT = Path(__file__).resolve().parents[1]
_RUNTIME = _REPO_ROOT / "runtime"
for _entry in (str(_RUNTIME / "guanjia"), str(_REPO_ROOT)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

_ENV_KEYS = ("GUANJIA_DATA_DIR", "GUANJIA_RUNS_ROOT", "GUANJIA_RUNTIME_ROOT")

_VISIBLE_TOOLS = {
    "guanjia_status", "guanjia_dispatch", "guanjia_result", "guanjia_wait",
    "guanjia_stop", "guanjia_workflow", "guanjia_workflow_resume",
}
_STATUS_MINIMAL_FIELDS = {
    "available", "maxConcurrency", "idleSlots", "queuedTasks",
    "directWebBackends", "reason",
}


class McpAndWorkflowTests(unittest.TestCase):
    """每个类只建一个临时数据根；全部用例离线，runner 启动一律打桩。"""

    @classmethod
    def setUpClass(cls):
        cls._saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
        # 宿主注入的运行时根可能指向安装副本；离线测试必须先摘掉，让 mcp_server
        # 从本工作副本的 __file__ 上溯自举（repo_fallback）。
        os.environ.pop("GUANJIA_RUNTIME_ROOT", None)
        cls._tmp = tempfile.TemporaryDirectory(prefix="guanjia-mcp-test-")
        cls._base = Path(cls._tmp.name)
        os.environ["GUANJIA_DATA_DIR"] = str(cls._base)
        os.environ["GUANJIA_RUNS_ROOT"] = str(cls._base / "runs")

        global mcp_server, mcp_tools_dispatch, mcp_tools_query
        global workflow_runner, dispatch_queue
        from butler_lib import accounts, dispatch_queue, workflow_runner
        from runtime.mcp import mcp_server
        from runtime.mcp import mcp_tools_dispatch
        from runtime.mcp import mcp_tools_query

        # 队列 admit 在无可用账号时拒绝（E_QUEUE_ZERO_ACCOUNTS）。临时数据根内
        # 造一个最小 native 账号，仅用于跑通回执形状，不读取任何真实凭据。
        (cls._base / "native-accounts" / "zcode" / "offline").mkdir(parents=True, exist_ok=True)
        accounts.save_account("zcode", [], "offline", {"nativeProfile": "offline"}, add=True)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()
        for key, value in cls._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_tools_list_visible_set(self):
        tools = mcp_server._tools_for_host()
        self.assertEqual(len(tools), 7)
        self.assertEqual({tool["name"] for tool in tools}, _VISIBLE_TOOLS)

    def test_status_brief_minimal(self):
        payload = mcp_server._tool_status_visible({"detail": "brief"})
        self.assertIsInstance(payload["available"], bool)
        if payload["available"]:
            self.assertEqual(set(payload), _STATUS_MINIMAL_FIELDS)
        else:
            self.assertEqual(set(payload), _STATUS_MINIMAL_FIELDS | {"panelUrl"})

    def test_dispatch_accepts_explicit_cli_backend_and_rejects_unknown(self):
        bad = mcp_tools_dispatch._tool_dispatch(mcp_server._context,
            {"goal": "x", "cwd": str(self._base), "backend": "not_a_backend"})
        self.assertIs(bad.get("accepted"), False)
        self.assertEqual(bad.get("error"), "E_BAD_BACKEND")
        self.assertNotIn("runId", bad)

        from butler_lib import backend_runtime
        with patch.object(backend_runtime.Backend, "availability", return_value={"available": True, "reason": "test"}), \
                patch.object(mcp_server._context, "spawn_runner_detached", return_value=(None, True)):
            good = mcp_tools_dispatch._tool_dispatch(
                mcp_server._context,
                {"goal": "x", "cwd": str(self._base), "backend": "zcode"},
            )
        run_id = good.get("runId")
        self.assertEqual(good.get("status"), "submitted")
        try:
            from butler_lib import runs_store
            order = runs_store.order_of(runs_store.get(run_id))
            self.assertEqual(order.get("pinnedBackend"), "zcode")
            self.assertIsNone(order.get("pinnedAccount"))
        finally:
            if run_id:
                dispatch_queue.cancel(run_id)

    def test_dispatch_and_workflow_reject_model_settings_before_launch(self):
        from runtime.mcp import mcp_tools_workflow

        for field in ("model", "effort"):
            for selection in ({}, {"backend": "codex"}, {"backend": "deepseek_web"},
                              {"continueFrom": "missing-run"}):
                result = mcp_tools_dispatch._tool_dispatch(
                    mcp_server._context, {"goal": "x", "cwd": str(self._base), field: "", **selection})
                self.assertEqual(result["error"], "E_QUEUE_MODEL_EFFORT_FORBIDDEN")
                self.assertNotIn("runId", result)
            for selection in ({}, {"backend": "codex"}, {"backend": "deepseek_web"},
                              {"pinnedBackend": "codex"}):
                task = {"id": "test", "goal": "x", field: "product_default", **selection}
                result = mcp_tools_workflow._prepare_workflow_plan(
                    {"tasks": [task]}, str(self._base), [self._base])
                self.assertEqual(result["error"], "E_QUEUE_MODEL_EFFORT_FORBIDDEN")
                with self.assertRaisesRegex(ValueError, "E_QUEUE_MODEL_EFFORT_FORBIDDEN"):
                    workflow_runner.build_task_order(task, {"cwd": str(self._base)})

    def test_workflow_allows_reply_only_cli_task_and_pinned_backend(self):
        from runtime.mcp import mcp_tools_workflow

        with patch.object(mcp_server._context, "spawn_runner_detached", return_value=(None, True)):
            out = mcp_tools_workflow._tool_workflow(
                mcp_server._context,
                {
                    "cwd": str(self._base),
                    "plan": {
                        "original_request": "analyze only",
                        "plan_revision": 1,
                        "tasks": [
                            {"id": "analyze", "backend": "zcode", "goal": "summarize repo", "deps": [], "stage": 1}
                        ],
                    },
                },
            )
        self.assertEqual(out.get("status"), "workflow_submitted_async", out)
        plan = json.loads(Path(out["planFile"]).read_text(encoding="utf-8"))
        self.assertEqual(plan["tasks"][0].get("pinnedBackend"), "zcode")
        self.assertNotIn("backend", plan["tasks"][0])

    def test_dispatch_receipt_shape(self):
        from butler_lib import backend_runtime
        with patch.object(backend_runtime.Backend, "availability", return_value={"available": True, "reason": "test"}), \
                patch.object(mcp_server._context, "spawn_runner_detached", return_value=(None, True)):
            out = mcp_tools_dispatch._tool_dispatch(mcp_server._context, {"goal": "x", "cwd": str(self._base)})
        run_id = out.get("runId")
        self.assertIsInstance(run_id, str)
        try:
            allowed = {"runId", "status", "queued", "completionMonitor"}
            self.assertLessEqual(set(out), allowed)
            if os.name == "nt":
                self.assertEqual(set(out), allowed)
            text = json.dumps(out, ensure_ascii=False)
            for leaked in ("attempts", '"receipt"', "Traceback"):
                self.assertNotIn(leaked, text)
        finally:
            if run_id:
                dispatch_queue.cancel(run_id)

    def test_result_does_not_leak_internals(self):
        from butler_lib import db, runs_store

        rid = "w-butler-" + "b" * 32
        runs_root = self._base / "runs"
        run_dir = runs_root / rid
        run_dir.mkdir(parents=True, exist_ok=True)
        order = {
            "runId": rid, "turnId": "turn-" + rid, "requestId": "req-" + rid,
            "cwd": str(self._base), "backend": "codex", "round": 1,
        }
        receipt = {
            "runId": rid, "accepted": True, "dispatchState": "completed",
            "ok": True, "reply": "offline reply", "elapsed_ms": 1,
        }
        chain = {
            "runId": rid, "run_id": rid, "order": order, "accepted": True,
            "dispatchState": "completed", "reply": "offline reply",
            "receipt": receipt,
            "acceptance": {"pass": True, "verified": True, "artifacts": [{"path": "out.txt"}]},
        }
        with db.transaction() as conn:
            runs_store.insert_run(conn, runs_root, order)
            runs_store.finish(conn, rid, chain)
        # 辅助文件带内部字段/堆栈样本：结果投影既不能读取它，也不能回显它。
        (run_dir / "attempts.json").write_text(json.dumps({
            "attempts": [{"n": 1, "error": "Traceback (most recent call last): boom"}],
            "receipt": {"internal": True},
        }, ensure_ascii=False), encoding="utf-8")

        # 查询结果只有固定投影，detail 不会暴露内部字段。
        out = mcp_tools_query._tool_result(mcp_server._context, {"runId": rid, "detail": "summary"})
        self.assertEqual(out.get("status"), "ok")
        self.assertEqual(out.get("reply"), "offline reply")
        text = json.dumps(out, ensure_ascii=False)
        self.assertNotIn("attempts", text)
        self.assertNotIn('"receipt"', text)
        self.assertNotIn("Traceback", text)

    def test_isolation_groups_and_wc_ignore(self):
        serial_plan = {"cwd": str(self._base), "tasks": [
            {"id": "t1", "backend": None, "goal": "g1"},
            {"id": "t2", "backend": None, "goal": "g2"},
        ]}
        self.assertEqual(workflow_runner._isolation_groups(serial_plan), {})

        plan = {**serial_plan, "maxParallel": 2}
        groups = workflow_runner._isolation_groups(plan)
        self.assertIn(str(self._base.resolve()), groups)
        self.assertEqual({task["id"] for task in groups[str(self._base.resolve())]},
                         {"t1", "t2"})

        ignored = workflow_runner._wc_ignore(str(self._base),
                                                 ["runs", "workcopies", "a.py"])
        self.assertIn("runs", ignored)
        self.assertIn("workcopies", ignored)
        self.assertNotIn("a.py", ignored)

    def test_launch_mcp_probe_and_first_run_hook(self):
        import subprocess
        env = {**os.environ, "GUANJIA_DATA_DIR": str(self._base / "probe-data"), "GUANJIA_RUNS_ROOT": str(self._base / "probe-runs")}
        probe = subprocess.run(
            [sys.executable, str(_REPO_ROOT / "bin" / "launch_mcp.py"), "--probe"],
            capture_output=True, text=True, env=env, timeout=15,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        payload = json.loads(probe.stdout)
        self.assertTrue(payload["found"])

        hook = subprocess.run(
            [sys.executable, str(_REPO_ROOT / "bin" / "first_run.py")],
            input=json.dumps({"session_id": "test-sess-1", "cwd": str(self._base)}),
            capture_output=True, text=True, env=env, timeout=15,
        )
        self.assertEqual(hook.returncode, 0, hook.stderr)
        hook_out = json.loads(hook.stdout)
        ctx = hook_out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("test-sess-1", ctx)
        self.assertIn("尚未完成执行账号配置", ctx)

        hook_repeat = subprocess.run(
            [sys.executable, str(_REPO_ROOT / "bin" / "first_run.py")],
            input=json.dumps({"session_id": "test-sess-1", "cwd": str(self._base)}),
            capture_output=True, text=True, env=env, timeout=15,
        )
        self.assertEqual(hook_repeat.returncode, 0, hook_repeat.stderr)
        ctx_repeat = json.loads(hook_repeat.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("尚未完成执行账号配置", ctx_repeat)

        # 只要账号池已有启用账号（无需设置全局 catalog.selection），首次 hook 不应误报未配置。
        configured_env = {**os.environ, "GUANJIA_DATA_DIR": str(self._base), "GUANJIA_RUNS_ROOT": str(self._base / "runs")}
        hook_ready = subprocess.run(
            [sys.executable, str(_REPO_ROOT / "bin" / "first_run.py")],
            input=json.dumps({"session_id": "test-sess-ready", "cwd": str(self._base)}),
            capture_output=True, text=True, env=configured_env, timeout=15,
        )
        self.assertEqual(hook_ready.returncode, 0, hook_ready.stderr)
        ctx_ready = json.loads(hook_ready.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("test-sess-ready", ctx_ready)
        self.assertNotIn("尚未完成执行账号配置", ctx_ready)


if __name__ == "__main__":
    unittest.main()
