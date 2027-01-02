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
import threading
import time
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
    "guanjia_status", "guanjia_panel", "guanjia_dispatch", "guanjia_result", "guanjia_wait",
    "guanjia_stop", "guanjia_workflow", "guanjia_workflow_resume",
}
_STATUS_MINIMAL_FIELDS = {
    "available", "maxConcurrency", "idleSlots", "queuedTasks",
    "dispatchableBackends", "blockedBackends", "dataDir", "panelUrl", "detail",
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
        with patch.dict(os.environ, {"GUANJIA_HOOK_ROLE": ""}):
            tools = mcp_server._tools_for_host()
        self.assertEqual(len(tools), 8)
        self.assertEqual({tool["name"] for tool in tools}, _VISIBLE_TOOLS)

    def test_status_brief_minimal(self):
        payload = mcp_server._TOOL_HANDLERS["guanjia_status"]({"detail": "brief"})
        self.assertIsInstance(payload["available"], bool)
        self.assertTrue(_STATUS_MINIMAL_FIELDS <= set(payload), payload)
        self.assertTrue(set(payload) <= _STATUS_MINIMAL_FIELDS | {"reason"}, payload)
        self.assertIn("panelUrl", payload)

    def test_dispatch_accepts_explicit_cli_backend_and_rejects_unknown(self):
        bad = mcp_tools_dispatch._tool_dispatch(mcp_server._context,
            {"goal": "x", "cwd": str(self._base), "backend": "not_a_backend"})
        self.assertIs(bad.get("accepted"), False)
        self.assertEqual(bad.get("error"), "E_BAD_BACKEND")
        self.assertNotIn("runId", bad)

        from butler_lib import backend_core
        with patch.object(backend_core.Backend, "availability", return_value={"available": True, "reason": "test"}), \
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

    def test_dispatch_and_workflow_model_override_contract(self):
        from runtime.mcp import mcp_tools_workflow

        for field in ("model", "effort"):
            # Omitting backend must reject model/effort overrides.
            result = mcp_tools_dispatch._tool_dispatch(
                mcp_server._context, {"goal": "x", "cwd": str(self._base), field: "high"})
            self.assertEqual(result["error"], "E_MODEL_OVERRIDE_REQUIRES_BACKEND")
            self.assertNotIn("runId", result)

            # Empty value must reject cleanly.
            for selection in ({}, {"backend": "codex"}, {"backend": "deepseek_web"}):
                result = mcp_tools_dispatch._tool_dispatch(
                    mcp_server._context, {"goal": "x", "cwd": str(self._base), field: "", **selection})
                self.assertEqual(result["error"], f"E_BAD_{field.upper()}")
                self.assertNotIn("runId", result)

            # Web executor must reject model/effort overrides.
            result = mcp_tools_dispatch._tool_dispatch(
                mcp_server._context, {"goal": "x", "cwd": str(self._base), "backend": "deepseek_web", field: "high"})
            self.assertEqual(result["error"], "E_WEB_DEFAULT_ONLY")

            # Workflow without backend must reject.
            task = {"id": "test", "goal": "x", field: "high"}
            prep = mcp_tools_workflow._prepare_workflow_plan(
                {"tasks": [task]}, str(self._base), [self._base])
            self.assertEqual(prep["error"], "E_MODEL_OVERRIDE_REQUIRES_BACKEND")
            with self.assertRaisesRegex(ValueError, "E_MODEL_OVERRIDE_REQUIRES_BACKEND"):
                workflow_runner.build_task_order(task, {"cwd": str(self._base)})

        # Explicit CLI backend + valid model/effort is allowed in dispatch and workflow.
        bad_effort = mcp_tools_dispatch._tool_dispatch(
            mcp_server._context,
            {"goal": "x", "cwd": str(self._base), "backend": "codex", "effort": "bogus-level"},
        )
        self.assertEqual(bad_effort["error"], "E_EFFORT_UNSUPPORTED")

        from butler_lib import accounts, backend_core
        acc_dir = Path(os.environ["GUANJIA_DATA_DIR"]) / "native-accounts" / "codex" / "c1"
        acc_dir.mkdir(parents=True, exist_ok=True)
        (acc_dir / "auth.json").write_text('{"tokens":{"access_token":"t"}}', encoding="utf-8")
        accounts.save_account("codex", [], "c1", {"enabled": True, "nativeProfile": "c1"}, add=True)
        with patch.object(backend_core.Backend, "availability", return_value={"available": True, "reason": "test"}), \
                patch.object(mcp_server._context, "spawn_runner_detached", return_value=(None, True)):
            good = mcp_tools_dispatch._tool_dispatch(
                mcp_server._context,
                {"goal": "x", "cwd": str(self._base), "backend": "codex", "model": "gpt-6-test", "effort": "high"},
            )
        self.assertEqual(good.get("status"), "submitted", good)
        run_id = good["runId"]
        try:
            from butler_lib import runs_store
            order = runs_store.order_of(runs_store.get(run_id))
            self.assertEqual(order.get("pinnedBackend"), "codex")
            self.assertEqual(order.get("model"), "gpt-6-test")
            self.assertEqual(order.get("effort"), "high")
        finally:
            dispatch_queue.cancel(run_id)

        wf_task = {"id": "t1", "goal": "x", "backend": "codex", "model": "gpt-6-test", "effort": "high"}
        wf_prep = mcp_tools_workflow._prepare_workflow_plan(
            {"tasks": [wf_task]}, str(self._base), [self._base])
        self.assertTrue(wf_prep["ok"], wf_prep)
        wf_order = workflow_runner.build_task_order(wf_prep["plan"]["tasks"][0], {"cwd": str(self._base)})
        self.assertEqual(wf_order.get("model"), "gpt-6-test")
        self.assertEqual(wf_order.get("effort"), "high")

    def test_node_test_script_argv_allowed_and_escaped_rejected(self):
        from butler_lib import orders

        argv, err = orders.script_argv(["node", "--test"], cwd=self._base)
        self.assertEqual(err, "")
        self.assertEqual(argv[1:], ["--test"])
        argv, err = orders.script_argv(["node", "--test", "tests/sample.test.mjs"], cwd=self._base)
        self.assertEqual(err, "")
        self.assertEqual(argv[1:], ["--test", "tests/sample.test.mjs"])
        argv, err = orders.script_argv(["node", "--test", "../escape.mjs"], cwd=self._base)
        self.assertIsNone(argv)
        self.assertTrue(err)
        argv, err = orders.script_argv(["node", "--test", "--watch"], cwd=self._base)
        self.assertIsNone(argv)
        self.assertTrue(err)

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
        from butler_lib import backend_core
        with patch.object(backend_core.Backend, "availability", return_value={"available": True, "reason": "test"}), \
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

    def test_session_gc_retry_scope_follows_backend_cleanup_rules(self):
        from butler_lib import session_gc

        runs = self._base / "runs"
        runs.mkdir(exist_ok=True)
        ctx = session_gc._Context(
            self._base, runs, older_than_days=1, dry_run=False,
            now=time.time(), pid_source=lambda: [],
        )
        profile = self._base / "native-accounts" / "codex" / "profile-1"
        log = profile / "logs" / "run.log"
        log.parent.mkdir(parents=True)
        log.write_text("log", encoding="utf-8")
        self.assertTrue(ctx._retry_allowed(
            {"backend": "codex", "kind": "log", "profile": str(profile)}, log
        ))
        old = ctx.now - 10 * 86400
        os.utime(log, (old, old))
        ctx.ledger = [{"path": str(log), "backend": "codex", "kind": "log", "profile": str(profile)}]
        ctx.retry_ledger()
        self.assertFalse(log.exists())
        self.assertEqual(ctx.report["retried"], 1)

        credential = profile / "credentials.json"
        credential.write_text("secret", encoding="utf-8")
        self.assertFalse(ctx._retry_allowed(
            {"backend": "codex", "kind": "log", "profile": str(profile)}, credential
        ))

        home = runs / "managed-sessions" / "session-1" / "home"
        plugin_cache = home / "plugins" / "cache"
        plugin_cache.mkdir(parents=True)
        self.assertTrue(ctx._retry_allowed(
            {"backend": "workbuddy", "kind": "plugin-cache", "profile": str(home)}, plugin_cache
        ))

    def test_workflow_locator_backfills_caps_recents_and_updates_retry_history(self):
        from butler_lib import db, orders, runs_gc, runs_store, workflow_index
        from butler_lib.orchestrator import Orchestrator
        from butler_lib.storage import write_json
        from butler_lib.tool_errors import ToolError

        cwd = self._base / "indexed-project"
        storage = self._base / "indexed-db"
        runs = storage / "runs"
        plan = {"cwd": str(cwd), "sessionScope": "owner:index-owner", "ownerSessionId": "index-owner",
                "tasks": [{"id": "A", "goal": "index probe", "stage": 1}]}

        def initialize(number):
            directory = cwd / f".butler-workflow-index-{number}"
            orch = Orchestrator(plan, directory)
            state = orch.initialize()
            return orch, state, {"workflowId": directory.name, "stateDir": str(directory)}

        with patch.dict(os.environ, {"GUANJIA_DATA_DIR": str(storage), "GUANJIA_RUNS_ROOT": str(runs)}):
            old, old_state, first = initialize(0)
            rid = old_state["tasks"]["A"]["run_id"]
            _, _, unrelated = initialize(1)
            with db.transaction() as conn:
                db.write_kv(conn, workflow_index._key(cwd), [unrelated, first])
                conn.execute("DROP TABLE workflow_task_locations")
                conn.execute("UPDATE schema_meta SET value='2' WHERE key='schema_version'")
                conn.execute("PRAGMA user_version=2")
            args = {"runId": rid, "waitSeconds": 0}
            ctx = mcp_server._context
            self.assertIsNone(runs_store.get(rid))
            self.assertEqual(mcp_tools_query._tool_wait(ctx, args)["status"], "queued")
            for number in range(2, workflow_index.MAX_ENTRIES + 2):
                _, state, entry = initialize(number)
                workflow_index.add(cwd, entry, state["tasks"])
            listing = workflow_index.read(cwd)
            self.assertEqual(len(listing), workflow_index.MAX_ENTRIES)
            self.assertNotIn(first, listing)
            self.assertEqual(workflow_index.find(cwd, first["workflowId"]),
                             {**first, "stateDir": str(Path(first["stateDir"]).resolve())})
            wrong_state = Path(unrelated["stateDir"]) / old.STATE_FILENAME
            wrong_state.write_text("{", encoding="utf-8")
            self.assertEqual(mcp_tools_query._tool_result(ctx, args)["status"], "queued")
            self.assertEqual(mcp_tools_query._tool_wait(ctx, {**args, "runId": orders.new_run_id()})["error"], "E_RUN_NOT_FOUND")
            with self.assertRaises(ToolError) as forbidden:
                mcp_tools_query._tool_wait(ctx, {**args, "ownerSessionId": "other-owner"})
            self.assertEqual(forbidden.exception.code, "E_SESSION_SCOPE_MISMATCH")
            self.assertEqual(mcp_tools_dispatch._tool_stop(ctx, args)["status"], "cancelled")

            old_state["tasks"]["A"].update(status="failed", error="old failure")
            write_json(old.state_path, old_state)
            old.executor = lambda task, ctx: {"verified": True, "submitted": True}
            self.assertEqual(old.resume()["verified"], ["A"])
            new_rid = json.loads(old.state_path.read_text(encoding="utf-8"))["tasks"]["A"]["run_id"]
            self.assertNotEqual(new_rid, rid)
            self.assertIsNone(runs_store.get(new_rid))
            self.assertEqual(mcp_tools_query._tool_wait(ctx, {**args, "runId": new_rid})["status"], "verified")
            self.assertEqual(mcp_tools_query._tool_result(ctx, args)["status"], "cancelled")
            with db.connect() as conn:
                steps = conn.execute("EXPLAIN QUERY PLAN SELECT task_id FROM workflow_task_locations WHERE run_id=?",
                                     (new_rid,)).fetchall()
            self.assertIn("USING INDEX", steps[0]["detail"])
            print(f"workflow index: {len(listing)} recents, evicted run queryable, {steps[0]['detail']}")

            write_json(old.state_dir / "workflow-summary.json", {"verified": ["A"], "finished_at": "2000-01-01T00:00:00"})
            runner = old.state_dir / "runner.pid"
            write_json(runner, {"pid": os.getpid()})
            active = runs_gc.collect_garbage(runs)
            self.assertEqual(active["workflowIndexes"]["removed"], 0)
            self.assertIsNotNone(workflow_index.locate(new_rid))
            runner.unlink()
            report = runs_gc.collect_garbage(runs)
            self.assertEqual(report["workflowIndexes"]["removed"], 1)
            self.assertIsNone(workflow_index.locate(rid))
            self.assertIsNone(workflow_index.locate(new_rid))
            self.assertTrue(old.state_path.is_file())

    def test_runs_gc_survives_corrupt_workflow_state_and_cleans_other_runs(self):
        from butler_lib import db, orders, runs_gc, runs_store, workflow_index

        runs_root = self._base / "runs"
        project = self._base / "gc-corrupt-wf"
        project.mkdir()
        wf_dir = project / ".butler-workflow-corrupt"
        wf_dir.mkdir()
        (wf_dir / "orchestrator-state.json").write_text('{"tasks":', encoding="utf-8")

        cancelled_order = orders.build_order("zcode", "cancelled task", project)
        cancelled_order["taskId"] = "t1"
        cancelled_rid = cancelled_order["runId"]
        expired_order = orders.build_order("zcode", "expired task", project)
        expired_rid = expired_order["runId"]
        (runs_root / expired_rid).mkdir(parents=True)
        old = time.time() - 2 * 86400
        os.utime(runs_root / expired_rid, (old, old))
        with db.transaction() as conn:
            runs_store.insert_run(conn, runs_root, cancelled_order, at=old)
            runs_store.finish(
                conn, cancelled_rid,
                {"order": cancelled_order, "accepted": False,
                 "receipt": {"accepted": False, "dispatchState": "cancelled"}},
                at=old,
            )
            runs_store.insert_run(conn, runs_root, expired_order, at=old)
            runs_store.finish(
                conn, expired_rid,
                {"order": expired_order, "accepted": True,
                 "receipt": {"accepted": True, "dispatchState": "completed"}},
                at=old,
            )
        workflow_index.add(project, {"workflowId": wf_dir.name, "stateDir": str(wf_dir)},
                           {"t1": {"run_id": cancelled_rid}})

        report = runs_gc.collect_garbage(runs_root, older_than_days=1, dry_run=False)
        self.assertEqual(report["errors"], 1, report)
        self.assertIsNotNone(runs_store.get(cancelled_rid))
        self.assertIsNone(runs_store.get(expired_rid))
        self.assertFalse((runs_root / expired_rid).exists())

    def test_windows_case_insensitive_cwd_lookup_in_status_and_pending(self):
        from butler_lib import db, managed_cli, orders, runs_store

        runs_root = self._base / "runs"
        repo = self._base / "MixedCaseRepo"
        repo.mkdir()
        owner = "case-owner"
        order = orders.build_order("zcode", "case probe", repo)
        order.update(ownerSessionId=owner, readOnly=True, managedSession=True)
        rid = order["runId"]
        with db.transaction() as conn:
            managed_cli.reserve(conn, runs_root, order)
            runs_store.insert_run(conn, runs_root, order)
            runs_store.finish(conn, rid, {"accepted": True, "receipt": {"dispatchState": "completed"}})
            if os.name == "nt":
                conn.execute("UPDATE runs SET cwd=? WHERE run_id=?", (str(repo).lower(), rid))

        query_cwd = str(repo).upper() if os.name == "nt" else str(repo)
        status = mcp_tools_query._tool_status(
            mcp_server._context, {"detail": "full", "cwd": query_cwd, "ownerSessionId": owner},
        )
        self.assertIn(rid, [row["runId"] for row in status["recent_dispatch_journal"]])

    def test_host_identity_empty_pool_catalog_and_cli_version_sort(self):
        from butler_lib import catalog, install_paths, runtime_config

        cleared = {
            k: ""
            for k in (
                "QODER_PRODUCT_ID", "QODER_BUSINESS_PRODUCT", "QODER_PLUGIN_ROOT",
                "QODER_PLUGIN_DATA", "CLAUDE_PLUGIN_ROOT", "CLAUDE_PLUGIN_DATA",
                "ZCODE_PLUGIN_ROOT",
            )
        }
        with patch.object(runtime_config, "_reported_host", None), patch.dict(
            os.environ, {**cleared, "GUANJIA_HOST": "auto"}
        ):
            self.assertEqual(runtime_config.host_identity(), {"host": "standalone", "hostSource": "unknown"})
            with patch.dict(os.environ, {"QODER_PLUGIN_ROOT": r"C:\Users\demo\.qoder-cn\plugins\cache\guanjia\1.2.0"}):
                self.assertEqual(runtime_config.host_identity(), {"host": "qoder_cn", "hostSource": "launcher_env"})
            runtime_config.observe_client({"name": "qodercli-sdk-bridge"})
            self.assertEqual(runtime_config.host_identity(), {"host": "qoder_cn", "hostSource": "mcp_client"})
            runtime_config.observe_client({"name": "codex-cli"})
            self.assertEqual(runtime_config.host_identity(), {"host": "codex", "hostSource": "mcp_client"})
            runtime_config.observe_client({"name": "claude-code"})
            self.assertEqual(runtime_config.host_identity(), {"host": "claude", "hostSource": "mcp_client"})

        snap = catalog.snapshot("miaoshou", refresh=False)
        self.assertTrue(snap["noAccounts"])
        self.assertEqual(snap["modelCompatibility"], "no_accounts")
        self.assertIsNone(snap.get("refreshFailed"))

    def test_prompt_templates_workflow_handoff_and_tail_errors(self):
        from butler_lib import (
            backend_browser,
            dag,
            dispatch_runner,
            dispatch_template,
            workflow_runner,
        )
        from runtime.mcp import result_presenter

        repo = self._base / "tpl-repo"
        repo.mkdir()
        (repo / "AGENTS.md").write_text("SECRET_RULE_SHOULD_NOT_INJECT", encoding="utf-8")

        p1 = dispatch_template.render_dispatch_prompt(
            {
                "goal": "实现功能 A",
                "cwd": str(self._base / "wc"),
                "originalCwd": str(repo),
                "workcopy": True,
                "acceptance": [{"type": "reply_non_empty"}, {"type": "script", "cmd": "pytest -q"}],
            }
        )
        self.assertIn("按任务目标推进", p1)
        self.assertIn(f"当前目录为 {repo} 的隔离副本", p1)
        self.assertIn("实现功能 A", p1)
        self.assertIn("pytest -q", p1)
        self.assertNotIn("SECRET_RULE_SHOULD_NOT_INJECT", p1)
        self.assertNotIn("围绕下方目标推进", p1)
        self.assertNotIn("reply_non_empty", p1)

        p2 = dispatch_template.render_dispatch_prompt({"goal": "只读检查", "cwd": str(repo), "readOnly": True})
        self.assertEqual(p2, "只读任务，严禁修改任何文件或遗留临时产物。\n\n只读检查")

        p3a = dispatch_template.render_dispatch_prompt(
            {"goal": "继续修复", "cwd": str(repo), "continueFrom": "r1", "nativeSessionId": "s1"}
        )
        self.assertEqual(p3a, "继续修复")

        p3a_wc = dispatch_template.render_dispatch_prompt(
            {
                "goal": "继续修复",
                "cwd": str(self._base / "wc"),
                "originalCwd": str(repo),
                "workcopy": True,
                "workcopyBaselineChanged": True,
                "continueFrom": "r1",
                "nativeSessionId": "s1",
            }
        )
        self.assertEqual(p3a_wc, "注意：工作区已重置/同步最新基线（上轮未合回改动见 task.diff）。\n继续修复")

        p3a_web = dispatch_template.render_dispatch_prompt(
            {"goal": "追问结果", "projectContext": "repo", "conversationId": "c1"},
            reply_only=True,
        )
        self.assertEqual(p3a_web, "追问结果")
        p1_web = dispatch_template.render_dispatch_prompt(
            {"goal": "首问方案", "projectContext": "repo"},
            reply_only=True,
        )
        self.assertEqual(p1_web, "首问方案\n\n【项目上下文】\nrepo")

        p4b = dispatch_template.render_dispatch_prompt(
            {
                "goal": "继续验证",
                "originalGoal": "原始需求目标",
                "cwd": str(repo),
                "continueFrom": "r1",
                "sessionHandoff": True,
            }
        )
        self.assertIn("按任务目标推进", p4b)
        self.assertIn("原始需求目标", p4b)
        self.assertIn("原会话异常/失效，由你新开会话接力", p4b)
        self.assertTrue(p4b.endswith("继续验证"))

        plan = {
            "cwd": str(repo),
            "original_request": "端到端原始需求",
            "tasks": [
                {"id": "impl", "goal": "编写代码", "stage": 1, "expectedArtifacts": ["out.txt"]},
                {"id": "rev", "deps": ["impl"], "stage": 1, "readOnly": True},
            ],
        }
        self.assertEqual(dag.Dag(plan).errors(), [])
        payload = workflow_runner._chain_result_payload(
            {
                "reply": "开发方长篇自述不应透传",
                "acceptance": {"artifacts": [{"path": "out.txt"}]},
                "workspace": {"changedFiles": ["a.py", "b.py"], "taskDiffFile": str(self._base / "task.diff")},
            },
            "r-impl",
        )
        handoff = workflow_runner._handoff_text(
            plan["tasks"][1], {"verified_tasks": {}}, {"results": {"impl": payload}, "lock": threading.Lock()}
        )
        rev_order = workflow_runner.build_task_order(plan["tasks"][1], plan, extra_context=handoff)
        self.assertIn("端到端原始需求", rev_order["goal"])
        self.assertIn("a.py、b.py", rev_order["goal"])
        self.assertIn("task.diff", rev_order["goal"])
        self.assertIn("out.txt", rev_order["goal"])
        self.assertNotIn("开发方长篇自述不应透传", rev_order["goal"])

        ro_payload = workflow_runner._chain_result_payload(
            {"reply": "FINDINGS: bug in x.py:12", "acceptance": {"artifacts": []}}, "r-ro"
        )
        ro_handoff = workflow_runner._handoff_text(
            {"deps": ["ro"]}, {"verified_tasks": {}}, {"results": {"ro": ro_payload}, "lock": threading.Lock()}
        )
        self.assertIn("FINDINGS: bug in x.py:12", ro_handoff)

        tail_marker = "ROOT_CAUSE_AT_TAIL"
        long_err = ("HEAD_NOISE_" * 60) + tail_marker
        reason = dispatch_runner._outcome_reason(None, {"error": long_err})
        self.assertIn(tail_marker, reason)
        self.assertLessEqual(len(reason), 300)

        view_reason, _ = result_presenter._failure_view(
            "E_TEST", f"Traceback (most recent call last):\n  File \"x.py\", line 1\nValueError: {long_err}"
        )
        self.assertIn(tail_marker, view_reason)
        self.assertLessEqual(len(view_reason), 120)

        browser_err = backend_browser._safe_error("send", RuntimeError(long_err))
        self.assertIn(tail_marker, browser_err)

    def test_validation_and_full_result_and_resume_retry_contracts(self):
        from butler_lib import dag, driver_exec, orchestrator
        from runtime.mcp import result_presenter

        with self.assertRaises(ValueError):
            dag.normalize_plan({"tasks": ["not-a-dict"]})

        nul_err = driver_exec.cmdline_transport_error(["node", "bad\x00arg"])
        self.assertEqual(nul_err["dispatchState"], "not_sent")
        self.assertEqual(nul_err["error_code"], "E_PROMPT_TRANSPORT_LIMIT")

        full_view = result_presenter.slim_result(
            {"status": "unknown", "diagnostics": {"stage": "wait"}, "browserEvidenceDir": "C:/ev"},
            full=True,
        )
        self.assertEqual(full_view["diagnostics"], {"stage": "wait"})
        self.assertEqual(full_view["browserEvidenceDir"], "C:/ev")

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "wf"
            state_dir.mkdir()
            plan = dag.normalize_plan({"tasks": [{"id": "t1", "goal": "run", "readOnly": True}]})
            runner = orchestrator.Orchestrator(plan, state_dir, runs_root=state_dir)
            state = runner.initialize()
            state["tasks"]["t1"].update(status="dispatched", run_id="w-butler-retry1")
            runner._save(state)
            with patch.object(
                runner, "_dispatched_disposition",
                return_value={"action": "settle_failed", "run_id": "w-butler-retry1",
                              "status": "not_sent", "error": "runner exited", "safe_to_retry": True},
            ):
                reconciled = runner._reset_dispatched_zombies(state)
            self.assertEqual(reconciled["reset"], 1)
            self.assertEqual(reconciled["settled_failed"], [])
            self.assertEqual(state["tasks"]["t1"]["status"], "pending")
            self.assertNotIn("run_id", state["tasks"]["t1"])


if __name__ == "__main__":
    unittest.main()
