# -*- coding: utf-8 -*-
"""MCP 工具面与工作流隔离的离线回归测试。

全部读写限制在 tempfile.TemporaryDirectory()：不真实派工、不联网、不触碰
安装副本或用户运行目录。sys.path 自举本工作副本的 runtime/guanjia 与
runtime/mcp，并显式摘掉宿主注入的运行时根/数据根环境变量后再导入模块。
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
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
        tools = mcp_server._tools_for_host()
        self.assertEqual(len(tools), 8)
        self.assertEqual({tool["name"] for tool in tools}, _VISIBLE_TOOLS)

    def test_status_brief_minimal(self):
        payload = mcp_server._tool_status_visible({"detail": "brief"})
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

    def _git(self, cwd, *args):
        env = os.environ.copy()
        env.pop("GIT_CONFIG_COUNT", None)
        env.pop("GIT_CONFIG_PARAMETERS", None)
        return subprocess.run(
            ["git", "-C", str(cwd), "-c", "user.name=Test", "-c", "user.email=test@localhost", *args],
            text=True, encoding="utf-8", capture_output=True, check=True, timeout=15, env=env,
        ).stdout.strip()

    def _repo(self, name):
        repo = self._base / name
        repo.mkdir()
        self._git(repo, "init", "-b", "original")
        (repo / "shared.txt").write_text("first\n" + "middle\n" * 20 + "last\n", encoding="utf-8")
        (repo / "dirty.txt").write_text("original\n", encoding="utf-8")
        (repo / "staged.txt").write_text("original\n", encoding="utf-8")
        (repo / "old.bin").write_bytes(b"\x00\x80old")
        (repo / "delete.txt").write_text("delete me\n", encoding="utf-8")
        (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-m", "baseline")
        return repo

    def _local_executor(self, handler):
        from contextlib import ExitStack
        from butler_lib import accounts, backend_runtime, catalog, dispatch_runner

        config = dispatch_queue.snapshot()["config"]
        self.addCleanup(dispatch_queue.set_config, config)
        dispatch_queue.set_config({"maxConcurrency": 5, "scaffolds": {"zcode": {"maxAccountInFlight": 5}}})
        for i in range(3):
            account = f"{self._testMethodName}-{i}"
            (self._base / "native-accounts" / "zcode" / account).mkdir(parents=True, exist_ok=True)
            accounts.save_account("zcode", [], account, {"nativeProfile": account}, add=True)

        def execute(backend, prompt, cwd, run_dir, order, entry, model, timeout):
            handler(order, cwd, prompt)
            return {"accepted": True, "dispatchState": "completed", "reply": order["goal"],
                    "backend": order["backend"], "account": order.get("account"), "projectPath": order["cwd"],
                    "nativeSessionId": order.get("nativeSessionId") or "native-" + order["runId"]}

        stack = ExitStack()
        stack.enter_context(patch.object(backend_runtime.Backend, "installed", return_value=True))
        stack.enter_context(patch.object(backend_runtime.Backend, "availability", return_value={"available": True}))
        stack.enter_context(patch.object(catalog, "prepare_dispatch", return_value=None))
        stack.enter_context(patch.object(catalog, "account_model_offers", return_value={}))
        stack.enter_context(patch.object(catalog, "dispatch_models", return_value=["test-model"]))
        stack.enter_context(patch.object(dispatch_runner, "_dispatch_once", side_effect=execute))
        return stack

    def test_isolated_writers_preserve_conflict_and_deliver_to_original(self):
        from butler_lib import dispatch_worker, runs_store

        repo = self._repo("dispatch-repo")
        (repo / "dirty.txt").write_text("working\n", encoding="utf-8")
        (repo / "staged.txt").write_text("staged\n", encoding="utf-8")
        self._git(repo, "add", "staged.txt")
        (repo / "staged.txt").write_text("working-after-stage\n", encoding="utf-8")
        (repo / "private-work.txt").write_text("untracked\n", encoding="utf-8")
        (repo / "ignored.txt").write_text("stage despite ignore\n", encoding="utf-8")
        self._git(repo, "add", "-f", "ignored.txt")
        head = self._git(repo, "rev-parse", "HEAD")
        index = (repo / ".git" / "index").read_bytes()
        remotes = self._git(repo, "remote", "-v")
        barrier = threading.Barrier(3)
        collision = threading.Barrier(3)
        conflict_recorded = threading.Event()
        paths = {}

        def modify(order, cwd, prompt):
            goal = order["goal"]
            paths[goal] = cwd
            if goal in ("read", "review", "deepseek_web", "gemini_web"):
                self.assertTrue(cwd.samefile(repo))
                self.assertFalse(any((self._base / "workcopies").glob("w-butler-*")))
                if goal == "review":
                    self.assertEqual((cwd / "independent.txt").read_text(encoding="utf-8"), "separate file\n")
                return
            self.assertFalse(cwd.samefile(repo))
            if goal == "continuation":
                self.assertEqual(order["nativeSessionId"], "native-" + first["runId"])
                self.assertEqual(cwd, paths["file"])
                self.assertEqual((cwd / "late.txt").read_text(encoding="utf-8"), "user edit\n")
                self.assertIn("注意：工作区已重置/同步最新基线（上轮未合回改动见 task.diff）。", prompt)
                return
            self.assertIn(f"当前目录为 {repo} 的隔离副本", prompt)
            if goal == "single":
                (cwd / "single.txt").write_text("single\n", encoding="utf-8")
                self.assertFalse((repo / "single.txt").exists())
                return
            if goal in ("conflict-later", "post-conflict"):
                if goal == "conflict-later":
                    collision.wait(30)
                    self.assertTrue(conflict_recorded.wait(30))
                (cwd / f"{goal}.txt").write_text(goal, encoding="utf-8")
                return
            if goal == "draft":
                (cwd / "draft.txt").write_text("unfinished", encoding="utf-8")
                (cwd / "draft.bin").write_bytes(b"\x00\xff\x00")
                (cwd / "dirty.txt").unlink()
                return
            target = cwd / ("independent.txt" if goal == "file" else "shared.txt")
            if goal == "file":
                self.assertEqual(order["allowedPaths"], [str(target)])
                target.write_text("separate file\n", encoding="utf-8")
                (cwd / "old.bin").write_bytes(b"\x00\xffnew")
                (cwd / "delete.txt").unlink()
            else:
                current = target.read_text(encoding="utf-8")
                old = "last" if goal == "bottom" else ("middle" if goal.startswith("conflict") else "first")
                target.write_text(current.replace(old, goal, 1), encoding="utf-8")
            if goal.startswith("conflict"):
                collision.wait(30)
            else:
                barrier.wait(20)

        with self._local_executor(modify), concurrent.futures.ThreadPoolExecutor(5) as pool:
            jobs = {}
            def spawn(cmd, _log):
                rid = cmd[-1]
                jobs[rid] = pool.submit(dispatch_worker.run, rid)
                return None, True

            def submit(goal, **extra):
                receipt = mcp_tools_dispatch._tool_dispatch(mcp_server._context, {
                    "goal": goal, "cwd": str(repo), "ownerSessionId": "git-owner",
                    **({} if "continueFrom" in extra else {"backend": "zcode"}), **extra,
                })
                self.assertEqual(receipt["status"], "submitted", receipt)
                return receipt

            def result(receipt):
                chain = jobs[receipt["runId"]].result(timeout=30)
                self.assertFalse(Path(chain.get("executionCwd") or repo / "unused").is_dir())
                return mcp_tools_query._tool_result(mcp_server._context, {"runId": receipt["runId"]})

            with patch.object(mcp_server._context, "spawn_runner_detached", side_effect=spawn), \
                    patch.object(mcp_tools_dispatch, "_availability_precheck", return_value=None):
                read_receipt = submit("read", readOnly=True)
                readonly = result(read_receipt)
                order = runs_store.order_of(runs_store.get(read_receipt["runId"]))
                monitor = mcp_tools_dispatch._completion_monitor(order)
                watched = subprocess.run([sys.executable, *monitor["args"]], encoding="utf-8",
                                         capture_output=True, check=True, timeout=10)
                self.assertEqual(json.loads(watched.stdout)["outcome"], "succeeded")
                print(watched.stdout.strip())
                self.assertNotIn("workspace", readonly)
                for backend in ("deepseek_web", "gemini_web"):
                    web = result(submit(backend, backend=backend))
                    self.assertEqual(web["status"], "ok", web)
                    self.assertNotIn("workspace", web)
                self.assertEqual(self._git(repo, "worktree", "list", "--porcelain").count("worktree "), 1)
                single = result(submit("single"))
                self.assertEqual(single["workspace"]["state"], "merged")
                self.assertEqual((repo / "single.txt").read_text(encoding="utf-8"), "single\n")
                first = submit("file", allowedPaths=[str(repo / "independent.txt")],
                               expectedArtifacts=[{"path": str(repo / "independent.txt"), "contains": "separate file"}])
                runs = [first, submit("top"), submit("bottom")]
                results = [result(receipt) for receipt in runs]
                self.assertEqual({item["workspace"]["state"] for item in results}, {"merged"}, results)
                self.assertEqual(len({paths[g] for g in ("file", "top", "bottom")}), 3)
                self.assertEqual((repo / "shared.txt").read_text(encoding="utf-8").splitlines()[::21], ["top", "bottom"])
                self.assertEqual((repo / "old.bin").read_bytes(), b"\x00\xffnew")
                self.assertFalse((repo / "delete.txt").exists())
                self.assertTrue(Path(results[0]["artifacts"][0]).is_file())
                self.assertEqual(set(results[0]["workspace"]["changedFiles"]), {"independent.txt", "old.bin", "delete.txt"})
                task_diff = Path(results[0]["workspace"]["taskDiffFile"]).read_text(encoding="utf-8")
                self.assertIn("GIT binary patch", task_diff)
                self.assertIn("deleted file mode", task_diff)
                self.assertEqual(result(submit("review", readOnly=True))["status"], "ok")
                (repo / "late.txt").write_text("user edit\n", encoding="utf-8")
                self.assertEqual(result(submit("continuation", continueFrom=first["runId"]))["status"], "ok")

                receipts = [submit(f"conflict-{suffix}") for suffix in ("one", "two", "later")]
                conflicts = [result(receipt) for receipt in receipts[:2]]
                by_state = {item["workspace"]["state"]: item for item in conflicts}
                self.assertEqual(set(by_state), {"merged", "conflict"}, conflicts)
                item = by_state["conflict"]
                self.assertEqual(item["errorCode"], "E_WORKCOPY_CONFLICT")
                self.assertEqual(item["workspace"]["conflictFiles"], ["shared.txt"])
                for key in ("taskDiffFile", "integrationSideDiffFile", "conflictDiffFile"):
                    self.assertIn("conflict-", Path(item["workspace"][key]).read_text(encoding="utf-8"))
                winner = by_state["merged"]["reply"]
                lines = (repo / "shared.txt").read_text(encoding="utf-8").splitlines()
                self.assertEqual(lines, ["top", winner, *["middle"] * 19, "bottom"])
                conflict_recorded.set()
                self.assertEqual(result(receipts[2])["workspace"]["state"], "merged")
                self.assertEqual(result(submit("post-conflict"))["workspace"]["state"], "merged")

                expected = [{"path": "draft.txt", "contains": "verified"}]
                attempt = submit("draft", expectedArtifacts=expected)
                failure = result(attempt)
                self.assertEqual(failure["workspace"]["state"], "rejected")
                self.assertEqual(failure["errorCode"], "E_ACCEPTANCE_FAILED")
                self.assertFalse((repo / "draft.txt").exists())
                self.assertFalse((repo / "draft.bin").exists())
                self.assertEqual((repo / "dirty.txt").read_text(encoding="utf-8"), "working\n")
                self.assertEqual((repo / "staged.txt").read_text(encoding="utf-8"), "working-after-stage\n")
                self.assertEqual((repo / "private-work.txt").read_text(encoding="utf-8"), "untracked\n")
                self.assertEqual((repo / "late.txt").read_text(encoding="utf-8"), "user edit\n")
                self.assertEqual(self._git(repo, "rev-parse", "HEAD"), head)
                self.assertEqual((repo / ".git" / "index").read_bytes(), index)
                self.assertEqual(self._git(repo, "show", ":staged.txt"), "staged")
                self.assertEqual(self._git(repo, "branch", "--list"), "* original")
                self.assertEqual(self._git(repo, "remote", "-v"), remotes)
                self.assertTrue(Path(failure["workspace"]["taskDiffFile"]).is_file())
                self.assertEqual(self._git(repo, "worktree", "list", "--porcelain").count("worktree "), 1)
                self.assertFalse(any((self._base / "workcopies").iterdir()))
                self.assertEqual(runs_store.get(first["runId"])["cwd"], str(repo.resolve()))
                print(f"dispatch: single and three parallel writes merged; stable HEAD={head}, staged=staged; "
                      f"worktrees=1; conflict={item['errorCode']}, accepted third={receipts[2]['runId']}")

    def test_workflow_releases_slot_and_notifies_before_slow_peer(self):
        from butler_lib import dispatch_worker, runs_store
        from runtime.mcp import mcp_tools_workflow

        repo = self._repo("workflow-repo")
        slow = threading.Event()
        dependent = threading.Event()
        notified = threading.Event()
        timings = {}

        def execute(order, cwd, _prompt):
            tid = order["taskId"]
            timings[tid] = time.monotonic()
            self.assertEqual(cwd.samefile(repo), tid == "C")
            if tid == "A":
                slow.set()
                self.assertTrue(dependent.wait(15))
                self.assertTrue(notified.wait(15))
            elif tid == "B":
                self.assertTrue(slow.wait(15))
            elif tid == "C":
                self.assertTrue((cwd / "B.txt").is_file())
                self.assertFalse((cwd / "A.txt").exists())
                dependent.set()
                return
            elif tid == "D":
                self.assertTrue(all((cwd / f"{upstream}.txt").is_file() for upstream in ("A", "B")))
            (cwd / f"{tid}.txt").write_text(tid, encoding="utf-8")

        plan = {"maxParallel": 2, "tasks": [
            {"id": tid, "goal": tid, "deps": deps, "stage": 1, "backend": "zcode", "readOnly": tid == "C"}
            for tid, deps in (("A", []), ("B", []), ("C", ["B"]), ("D", ["A", "B", "C"]),
                              ("X", ["D"]), ("Z", ["X"]))
        ] + [{"id": "Y", "goal": "Y", "deps": [], "stage": 2, "backend": "zcode"}]}
        payload = {"cwd": str(repo), "plan": plan, "ownerSessionId": "workflow-owner"}
        with patch.object(mcp_server._context, "spawn_runner_detached", return_value=(None, True)):
            receipt = mcp_tools_workflow._tool_workflow(mcp_server._context, payload)
        by_id = {row["taskId"]: row for row in receipt["taskCompletionMonitors"]}
        self.assertIsNone(runs_store.get(by_id["B"]["runId"]))
        queued = mcp_tools_query._tool_result(mcp_server._context, {"runId": by_id["B"]["runId"]})
        self.assertEqual((queued["status"], queued["terminal"]), ("queued", False))
        waited = mcp_tools_query._tool_wait(mcp_server._context, {"runId": by_id["B"]["runId"], "waitSeconds": 0})
        self.assertEqual(waited, queued)
        state_dir = Path(receipt["stateDir"])
        ack = mcp_tools_dispatch._tool_stop(mcp_server._context, {"runId": by_id["X"]["runId"]})
        self.assertEqual(ack["status"], "cancelled")
        self.assertIsNone(runs_store.get(by_id["X"]["runId"]))
        stopped = mcp_tools_query._tool_result(mcp_server._context, {"runId": by_id["X"]["runId"]})
        self.assertEqual((stopped["status"], stopped["terminal"]), ("cancelled", True))

        def worker(run_id, _root):
            returned = dispatch_worker.run(run_id)
            timings[f"{runs_store.order_of(runs_store.get(run_id))['taskId']}-done"] = time.monotonic()
            return returned

        def watch(task_id):
            monitor = by_id[task_id]["completionMonitor"]
            # Use console Python so stdout is captured under Windows.
            return subprocess.Popen([sys.executable, *monitor["args"]], stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, encoding="utf-8")

        with self._local_executor(execute), patch.object(workflow_runner, "_run_worker_subprocess", side_effect=worker), \
                concurrent.futures.ThreadPoolExecutor(1) as pool, watch("B") as watcher, \
                watch("X") as cancelled, watch("Z") as blocked:
            job = pool.submit(workflow_runner.run_workflow, json.loads(Path(receipt["planFile"]).read_text(encoding="utf-8")),
                              state_dir, receipt["summaryFile"])
            for watcher_proc, wanted in ((watcher, "verified"), (cancelled, "cancelled"), (blocked, "blocked")):
                stdout, stderr = watcher_proc.communicate(timeout=18)
                self.assertEqual(watcher_proc.returncode, 0, (stdout, stderr))
                self.assertEqual(json.loads(stdout)["status"], wanted)
                if watcher_proc is watcher:
                    self.assertNotIn("A-done", timings)
                    notified.set()
                print(stdout.strip())
            result = job.result(timeout=25)
        completed = subprocess.run([sys.executable, *receipt["completionMonitor"]["args"]],
                                   encoding="utf-8", capture_output=True, check=True, timeout=10)
        self.assertEqual(json.loads(completed.stdout)["type"], "guanjia.workflow.completed")
        print(completed.stdout.strip())
        self.assertEqual(result["verified"], ["A", "B", "C", "D", "Y"])
        self.assertEqual(result["cancelled"], ["X"])
        self.assertEqual(result["blocked"], ["Z"])
        self.assertLess(timings["C"], timings["A-done"])
        self.assertEqual(set(result["final_delivery"]), {"A", "B", "D", "Y"})
        for tid, expected in (("X", "cancelled"), ("Z", "blocked")):
            rid = by_id[tid]["runId"]
            self.assertIsNone(runs_store.get(rid))
            self.assertIsNone(runs_store.latest_attempt(rid))
            task = mcp_tools_query._tool_result(mcp_server._context, {"runId": rid})
            self.assertEqual((task["status"], task["terminal"]), (expected, True))
            self.assertEqual(mcp_tools_query._tool_wait(mcp_server._context, {"runId": rid}), task)
            print(f"guanjia_result by runId only: {tid} {task['status']}")
        self.assertEqual({p.name for p in repo.glob("?.txt")}, {"A.txt", "B.txt", "D.txt", "Y.txt"})
        from butler_lib import orders, runs_gc, workcopy

        residual = workcopy.Workspace(orders.build_order("zcode", "orphan", repo))
        residual.prepare()
        old = time.time() - 3 * 86400
        os.utime(residual.directory, (old, old))
        dry = runs_gc.collect_garbage(self._base / "runs", dry_run=True)
        self.assertEqual(dry["workspaces"]["wouldRemove"], 1)
        self.assertEqual(dry["workspaces"]["removed"], 0)
        self.assertTrue(residual.task.is_dir())
        self.assertEqual(runs_gc.collect_garbage(self._base / "runs")["workspaces"],
                         {"removed": 1, "wouldRemove": 0, "errors": []})
        self.assertFalse(residual.directory.exists())
        for delivery in result["final_delivery"].values():
            self.assertTrue(Path(delivery["taskDiffFile"]).is_file())
        self.assertEqual(self._git(repo, "worktree", "list", "--porcelain").count("worktree "), 1)
        print("workspace GC: dry run retained orphan; real GC removed checkout and kept run diffs")
        print(f"DAG: C started {timings['A-done'] - timings['C']:.2f}s before A settled; "
              "C read B's changes, Z was blocked, and the independent later stage ran")

    def test_workflow_watchers_detect_early_resume_exit_and_read_without_lock(self):
        from butler_lib.orchestrator import Orchestrator
        from butler_lib.storage import file_lock, write_json

        directory = self._base / "watch-resume"
        directory.mkdir()
        orch = Orchestrator({"tasks": [{"id": "A", "goal": "probe", "stage": 1}]}, directory)
        state = orch.initialize()
        summary = directory / "workflow-summary.json"
        write_json(directory / "runner.pid", {"pid": os.getpid()})
        write_json(summary, {"status": "previous"})
        previous = str(summary.stat().st_mtime_ns)
        rid = state["tasks"]["A"]["run_id"]
        with subprocess.Popen([sys.executable, "-c", "raise SystemExit(4)"]) as runner:
            self.assertEqual(runner.wait(timeout=10), 4)
            for name, args in (
                ("watch_workflow.py", [str(directory), previous]),
                ("watch_hidden.py", ["--workflow", str(directory), "A", previous, rid]),
            ):
                proc = subprocess.run(
                    [sys.executable, "-X", "utf8", str(_RUNTIME / "mcp" / name), *args, str(runner.pid), "0"],
                    encoding="utf-8", capture_output=True, timeout=8,
                )
                self.assertEqual(proc.returncode, 1, (proc.stdout, proc.stderr))
                self.assertEqual(json.loads(proc.stdout)["error"], "E_WORKFLOW_RUNNER_EXITED")
                print(proc.stdout.strip())
        state["tasks"]["A"].update(status="blocked", error="upstream failed")
        write_json(orch.state_path, state)
        with file_lock(orch.state_path.with_suffix(".queue-wait.lock")):
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", str(_RUNTIME / "mcp" / "watch_hidden.py"),
                 "--workflow", str(directory), "A"], encoding="utf-8", capture_output=True,
                check=True, timeout=8,
            )
        self.assertEqual(json.loads(proc.stdout)["status"], "blocked")

        orch.state_path.write_text('{"tasks":', encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", str(_RUNTIME / "mcp" / "watch_hidden.py"),
             "--workflow", str(directory), "A"], encoding="utf-8", capture_output=True, timeout=8,
        )
        self.assertEqual(proc.returncode, 1, (proc.stdout, proc.stderr))
        event = json.loads(proc.stdout)
        self.assertEqual(event["error"], "E_WORKFLOW_SNAPSHOT_UNREADABLE")
        self.assertIn(orch.state_path.name, event["detail"])
        print(proc.stdout.strip())

    def test_resume_notifies_same_run_before_summary_after_transient_state_read(self):
        from butler_lib import db, orders, process_identity, runs_store, workflow_index
        from butler_lib.orchestrator import Orchestrator
        from butler_lib.storage import write_json
        from runtime.mcp import mcp_tools_workflow, watch_workflow

        cwd = self._base / "same-run-resume"
        directory = cwd / ".butler-workflow-resume"
        plan = {"cwd": str(cwd), "ownerSessionId": "resume-owner", "sessionScope": "owner:resume-owner",
                "tasks": [{"id": tid, "goal": tid, "stage": 1} for tid in ("A", "B", "C", "Done")]}
        slow_started = threading.Event()
        release_slow = threading.Event()

        def execute(task, _ctx):
            self.assertEqual(task["id"], "B")
            slow_started.set()
            self.assertTrue(release_slow.wait(10))
            return {"submitted": True, "verified": True}

        orch = Orchestrator(plan, directory, executor=execute, runs_root=self._base / "runs")
        state = orch.initialize()
        for tid, accepted in (("A", True), ("C", False)):
            rid = state["tasks"][tid]["run_id"]
            state["tasks"][tid]["status"] = "dispatched"
            order = orders.build_order("zcode", tid, cwd, run_id=rid)
            order["taskId"] = tid
            with db.transaction() as conn:
                runs_store.insert_run(conn, self._base / "runs", order)
                runs_store.finish(conn, rid, {"accepted": accepted,
                    "receipt": {"dispatchState": "completed", "accepted": accepted},
                    "error": None if accepted else "E_ACCEPTANCE_FAILED"})
        state["tasks"]["Done"]["status"] = "verified"
        write_json(orch.state_path, state)
        summary = directory / "workflow-summary.json"
        write_json(summary, {"status": "previous"})
        workflow_index.add(cwd, {"workflowId": directory.name, "stateDir": str(directory)}, state["tasks"])

        with patch.object(mcp_server._context, "spawn_runner_detached", return_value=(None, True)):
            receipt = mcp_tools_workflow._tool_workflow_resume(mcp_server._context, {
                "cwd": str(cwd), "workflowId": directory.name, "ownerSessionId": "resume-owner",
            })
        monitors = {row["taskId"]: row for row in receipt["taskCompletionMonitors"]}
        self.assertEqual(set(monitors), {"A", "B", "C"})
        self.assertEqual(monitors["A"]["completionMonitor"]["args"][-1], "dispatched")

        orch.state_path.write_text('{"tasks":', encoding="utf-8")
        with patch.object(watch_workflow, "time", wraps=time) as clock:
            clock.sleep.side_effect = lambda _: write_json(orch.state_path, state)
            self.assertEqual(watch_workflow.read_snapshot(orch.state_path), state)
            clock.sleep.assert_called_once()

        with concurrent.futures.ThreadPoolExecutor(1) as pool, \
                subprocess.Popen([sys.executable, *monitors["A"]["completionMonitor"]["args"]],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8") as watcher:
            try:
                job = pool.submit(orch.resume)
                self.assertTrue(slow_started.wait(5))
                stdout, stderr = watcher.communicate(timeout=5)
                self.assertEqual(watcher.returncode, 0, (stdout, stderr))
                self.assertEqual(json.loads(stdout)["runId"], monitors["A"]["runId"])
                self.assertEqual(json.loads(stdout)["status"], "verified")
                failed = subprocess.run([sys.executable, *monitors["C"]["completionMonitor"]["args"]],
                                        capture_output=True, encoding="utf-8", check=True, timeout=5)
                self.assertEqual(json.loads(failed.stdout)["runId"], monitors["C"]["runId"])
                self.assertEqual(json.loads(failed.stdout)["status"], "failed")
                self.assertFalse(job.done())
                self.assertEqual(json.loads(summary.read_text(encoding="utf-8")), {"status": "previous"})
                print(stdout.strip(), failed.stdout.strip())
            finally:
                release_slow.set()
                if watcher.poll() is None:
                    watcher.terminate()
            self.assertEqual(job.result(timeout=5)["verified"], ["A", "B", "Done"])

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

    def test_plain_directory_copy_and_pending_session_scope(self):
        from butler_lib import db, managed_cli, orders, runs_store, workcopy

        root = self._base / "runs"
        cwd = self._base / "plain"
        cwd.mkdir()
        (cwd / "input.txt").write_text("baseline", encoding="utf-8")
        orders_by_owner = {}
        for owner in ("window-a", "window-b"):
            order = orders.build_order("zcode", "probe", cwd)
            order.update(ownerSessionId=owner, readOnly=True, managedSession=True)
            with db.transaction() as conn:
                managed_cli.reserve(conn, root, order)
                runs_store.insert_run(conn, root, order)
                runs_store.finish(conn, order["runId"], {"accepted": True, "receipt": {"dispatchState": "completed"}})
            orders_by_owner[owner] = order["runId"]

        with patch.object(mcp_server._context, "runs_root", return_value=root.resolve()):
            for owner, peer in (("window-a", "window-b"), ("window-b", "window-a")):
                status = mcp_tools_query._tool_status(
                    mcp_server._context, {"detail": "full", "cwd": str(cwd.resolve()), "ownerSessionId": owner},
                )
                ids = [row["runId"] for row in status["recent_dispatch_journal"]]
                self.assertIn(orders_by_owner[owner], ids)
                self.assertNotIn(orders_by_owner[peer], ids)

        (cwd / ".env").write_text("ordinary directory filter", encoding="utf-8")
        (cwd / "input.txt").write_text("first\n" + "middle\n" * 20 + "last\n", encoding="utf-8")
        barrier = threading.Barrier(2)

        def write(changed):
            order = orders.build_order("zcode", changed, cwd)
            workspace = workcopy.Workspace(order)
            run_dir = root / order["runId"]
            run_dir.mkdir()
            copied, base = workspace.prepare()
            target = Path(copied["cwd"])
            try:
                self.assertFalse((target / ".git").exists())
                self.assertFalse((target / ".env").exists())
                file = target / "input.txt"
                file.write_text(file.read_text(encoding="utf-8").replace(changed, changed.upper()), encoding="utf-8")
                (target / f"{changed}.bin").write_bytes(b"\x00\xff")
                barrier.wait(15)
                return workspace.settle(base, run_dir, accepted=True)
            finally:
                workspace.release()

        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            deliveries = list(pool.map(write, ("first", "last")))
        self.assertEqual([delivery["state"] for delivery in deliveries], ["merged", "merged"], deliveries)
        self.assertEqual((cwd / "input.txt").read_text(encoding="utf-8").splitlines()[::21], ["FIRST", "LAST"])
        self.assertEqual((cwd / "first.bin").read_bytes(), b"\x00\xff")
        self.assertEqual((cwd / "last.bin").read_bytes(), b"\x00\xff")
        self.assertEqual((cwd / ".env").read_text(encoding="utf-8"), "ordinary directory filter")
        self.assertFalse(any((self._base / "workcopies").iterdir()))
        print("plain directory: two concurrent copies merged line edits and binary additions")

    def test_serial_workflow_isolates_writes_and_blocks_failed_handoff(self):
        from butler_lib import dispatch_worker

        repo = self._repo("serial-workflow")

        def execute(order, cwd, _prompt):
            tid = order["taskId"]
            self.assertNotEqual(cwd, repo)
            if tid == "second":
                self.assertEqual((repo / "first.txt").read_text(encoding="utf-8"), "first")
                self.assertEqual((cwd / "first.txt").read_text(encoding="utf-8"), "first")
            self.assertNotEqual(tid, "blocked")
            (cwd / f"{tid}.txt").write_text(tid, encoding="utf-8")
            self.assertFalse((repo / f"{tid}.txt").exists())

        def worker(run_id, _root):
            return dispatch_worker.run(run_id)

        plan = {"cwd": str(repo), "maxParallel": 1, "tasks": [
            {"id": "first", "goal": "first", "stage": 1, "backend": "zcode"},
            {"id": "second", "goal": "second", "stage": 1, "backend": "zcode", "deps": ["first"],
             "expectedArtifacts": [{"path": "second.txt", "contains": "required"}]},
            {"id": "blocked", "goal": "blocked", "stage": 1, "backend": "zcode", "deps": ["second"]},
        ]}
        with self._local_executor(execute), patch.object(workflow_runner, "_run_worker_subprocess", side_effect=worker):
            summary = workflow_runner.run_workflow(plan, self._base / "serial-state")
        self.assertEqual(summary["verified"], ["first"], summary)
        self.assertEqual(summary["failed"], ["second"], summary)
        self.assertEqual(summary["blocked"], ["blocked"], summary)
        self.assertEqual(summary["final_delivery"]["second"]["state"], "rejected")
        self.assertFalse((repo / "second.txt").exists())
        self.assertEqual(self._git(repo, "worktree", "list", "--porcelain").count("worktree "), 1)
        print("serial DAG: first merged, second rejected after reading first, downstream blocked")

    def test_launch_mcp_probe_and_mcp_guides_protocol(self):
        from runtime.mcp import guides

        env = {**os.environ, "GUANJIA_DATA_DIR": str(self._base / "probe-data"), "GUANJIA_RUNS_ROOT": str(self._base / "probe-runs")}
        env.pop("GUANJIA_HOOK_ROLE", None)
        probe = subprocess.run(
            [sys.executable, "-X", "utf8", str(_REPO_ROOT / "bin" / "launch_mcp.py"), "--probe"],
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=15,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        payload = json.loads(probe.stdout)
        self.assertTrue(payload["found"])
        self.assertEqual(payload["source"], "mcp_service")
        self.assertFalse(payload["guides"]["workerRole"])
        self.assertTrue(payload["guides"]["instructionsEnabled"])
        self.assertEqual(set(payload["guides"]["tools"]), _VISIBLE_TOOLS)
        self.assertEqual(payload["guides"]["resources"], [guides.STRATEGY_URI, guides.TOOLS_URI])
        self.assertEqual(payload["guides"]["prompts"], ["guanjia_delegate", "guanjia_investigate", "guanjia_review"])

        worker_probe = subprocess.run(
            [sys.executable, "-X", "utf8", str(_REPO_ROOT / "bin" / "launch_mcp.py"), "--probe"],
            capture_output=True, text=True, encoding="utf-8", env={**env, "GUANJIA_HOOK_ROLE": "worker"}, timeout=15,
        )
        self.assertEqual(worker_probe.returncode, 0, worker_probe.stderr)
        worker_payload = json.loads(worker_probe.stdout)
        self.assertTrue(worker_payload["guides"]["workerRole"])
        self.assertFalse(worker_payload["guides"]["instructionsEnabled"])
        self.assertEqual(worker_payload["guides"]["tools"], [])
        self.assertEqual(worker_payload["guides"]["resources"], [])
        self.assertEqual(worker_payload["guides"]["prompts"], [])

        with patch.dict(os.environ, {"GUANJIA_HOOK_ROLE": ""}):
            init_resp = mcp_server._handle({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "codex-cli"}}})
            self.assertIn("instructions", init_resp["result"])
            self.assertIn("prompts", init_resp["result"]["capabilities"])
            res_list = mcp_server._handle({"id": 2, "method": "resources/list", "params": {}})
            uris = [item["uri"] for item in res_list["result"]["resources"]]
            self.assertIn(mcp_server.PICKER_URI, uris)
            self.assertIn(guides.STRATEGY_URI, uris)
            self.assertIn(guides.TOOLS_URI, uris)

            self.assertIn("git diff", init_resp["result"]["instructions"])
            strat = mcp_server._handle({"id": 3, "method": "resources/read", "params": {"uri": guides.STRATEGY_URI}})
            strat_text = strat["result"]["contents"][0]["text"]
            self.assertIn("guanjia_investigate", strat_text)
            self.assertNotIn(guides._CORE_DISPATCH_RULES[0], strat_text)
            tools_doc = mcp_server._handle({"id": 4, "method": "resources/read", "params": {"uri": guides.TOOLS_URI}})
            tools_text = tools_doc["result"]["contents"][0]["text"]
            self.assertNotIn("调用顺序与关键边界", tools_text)
            for tool_name in _VISIBLE_TOOLS:
                self.assertIn(f"`{tool_name}`", tools_text)

            prompts_list = mcp_server._handle({"id": 5, "method": "prompts/list", "params": {}})
            self.assertEqual(
                [item["name"] for item in prompts_list["result"]["prompts"]],
                ["guanjia_delegate", "guanjia_investigate", "guanjia_review"],
            )
            prompt_ok = mcp_server._handle({
                "id": 6,
                "method": "prompts/get",
                "params": {"name": "guanjia_delegate", "arguments": {"goal": "重构调度层", "cwd": str(self._base)}},
            })
            delegate_text = prompt_ok["result"]["messages"][0]["content"]["text"]
            self.assertIn("重构调度层", delegate_text)
            self.assertNotIn(guides._CORE_DISPATCH_RULES[0], delegate_text)
            inv_ok = mcp_server._handle({
                "id": 17,
                "method": "prompts/get",
                "params": {"name": "guanjia_investigate", "arguments": {"goal": "定位超时根因"}},
            })
            self.assertIn("定位超时根因", inv_ok["result"]["messages"][0]["content"]["text"])
            self.assertIn("文件:行号", inv_ok["result"]["messages"][0]["content"]["text"])
            rev_ok = mcp_server._handle({
                "id": 18,
                "method": "prompts/get",
                "params": {"name": "guanjia_review", "arguments": {"goal": "核查登录鉴权"}},
            })
            rev_text = rev_ok["result"]["messages"][0]["content"]["text"]
            self.assertIn("VERDICT: PASS", rev_text)
            self.assertIn("VERDICT: FIX_REQUIRED", rev_text)
            self.assertIn("核查登录鉴权", rev_text)
            prompt_bad = mcp_server._handle({"id": 7, "method": "prompts/get", "params": {"name": "guanjia_delegate", "arguments": {}}})
            self.assertEqual(prompt_bad["error"]["code"], -32602)

            diag = mcp_server._tool_status_visible({"detail": "diag"})
            self.assertEqual(set(diag["guides"]["tools"]), _VISIBLE_TOOLS)

        with patch.dict(os.environ, {"GUANJIA_HOOK_ROLE": "worker"}):
            w_init = mcp_server._handle({"id": 10, "method": "initialize", "params": {}})
            self.assertNotIn("instructions", w_init["result"])
            self.assertEqual(mcp_server._handle({"id": 11, "method": "tools/list"})["result"]["tools"], [])
            self.assertEqual(mcp_server._handle({"id": 12, "method": "resources/list"})["result"]["resources"], [])
            self.assertEqual(mcp_server._handle({"id": 13, "method": "prompts/list"})["result"]["prompts"], [])
            w_call = mcp_server._handle({"id": 14, "method": "tools/call", "params": {"name": "guanjia_status", "arguments": {}}})
            self.assertTrue(w_call["result"]["isError"])
            self.assertIn("E_WORKER_RECURSION_BLOCKED", w_call["result"]["content"][0]["text"])
            self.assertEqual(
                mcp_server._handle({"id": 15, "method": "resources/read", "params": {"uri": guides.STRATEGY_URI}})["error"]["code"],
                -32602,
            )
            self.assertEqual(
                mcp_server._handle({"id": 16, "method": "prompts/get", "params": {"name": "guanjia_delegate", "arguments": {"goal": "x"}}})["error"]["code"],
                -32602,
            )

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

    def test_workflow_summary_status_and_watchers_forward_real_fields(self):
        from butler_lib import db, orders, process_identity, runs_store, workflow_index
        from butler_lib.orchestrator import Orchestrator
        from butler_lib.storage import write_json
        from butler_lib.tool_errors import ToolError
        from runtime.mcp import mcp_tools_workflow

        # 1) workflow_runner summary status: completed / failed / in_flight / needs_attention
        cwd = self._base / "summary-contract"
        cwd.mkdir()

        def run_case(name: str, tasks: list, prep_fn):
            state_dir = cwd / f".butler-workflow-{name}"
            plan = {"cwd": str(cwd), "tasks": tasks}
            orch = Orchestrator(plan, state_dir, runs_root=self._base / "runs")
            state = orch.initialize()
            prep_fn(orch, state)
            summary_path = state_dir / "workflow-summary.json"
            with patch.object(mcp_server._context, "allowed_roots", return_value=([str(self._base)], "test")):
                summary = workflow_runner.run_resume(state_dir, summary_path)
            written = json.loads(summary_path.read_text(encoding="utf-8"))
            self.assertEqual(summary["status"], written["status"])
            return state_dir, summary, written

        # 1a) in_flight + downstream not_started
        def prep_in_flight(orch, state):
            rid_a = state["tasks"]["A"]["run_id"]
            state["tasks"]["A"]["status"] = "dispatched"
            order = orders.build_order("zcode", "A", cwd, run_id=rid_a)
            order["taskId"] = "A"
            with db.transaction() as conn:
                runs_store.insert_run(conn, self._base / "runs", order)
            self.assertTrue(runs_store.claim(rid_a, os.getpid(), process_identity.create_time(os.getpid())))
            write_json(orch.state_path, state)

        in_flight_dir, _, in_flight_summary = run_case(
            "inflight",
            [{"id": "A", "goal": "A", "stage": 1}, {"id": "B", "goal": "B", "stage": 2, "deps": ["A"]}],
            prep_in_flight,
        )
        self.assertEqual(in_flight_summary["status"], "in_flight")
        self.assertEqual(in_flight_summary["in_flight"], ["A"])
        self.assertEqual(in_flight_summary["not_started"], ["B"])
        self.assertEqual(in_flight_summary["incomplete"], ["B"])

        # watch_workflow.py emits guanjia.workflow.in_flight and forwards real summary keys
        watched = subprocess.run(
            [sys.executable, "-X", "utf8", str(_RUNTIME / "mcp" / "watch_workflow.py"), str(in_flight_dir)],
            encoding="utf-8", capture_output=True, check=True, timeout=8,
        )
        wf_event = json.loads(watched.stdout)
        self.assertEqual(wf_event["type"], "guanjia.workflow.in_flight")
        self.assertEqual(wf_event["status"], "in_flight")
        self.assertEqual(wf_event["in_flight"], ["A"])
        self.assertEqual(wf_event["not_started"], ["B"])
        self.assertEqual(wf_event["incomplete"], ["B"])
        self.assertEqual(wf_event["verified"], [])

        # watch_hidden.py emits task.in_flight (exit 0) for A, and task.incomplete (exit 1) for B
        watch_a = subprocess.run(
            [sys.executable, "-X", "utf8", str(_RUNTIME / "mcp" / "watch_hidden.py"),
             "--workflow", str(in_flight_dir), "A", "0", "", "0", "0", "dispatched"],
            encoding="utf-8", capture_output=True, timeout=8,
        )
        self.assertEqual(watch_a.returncode, 0, (watch_a.stdout, watch_a.stderr))
        ev_a = json.loads(watch_a.stdout)
        self.assertEqual(ev_a["type"], "guanjia.workflow.task.in_flight")
        self.assertEqual(ev_a["summaryStatus"], "in_flight")

        watch_b = subprocess.run(
            [sys.executable, "-X", "utf8", str(_RUNTIME / "mcp" / "watch_hidden.py"),
             "--workflow", str(in_flight_dir), "B", "0", "", "0", "0", "pending"],
            encoding="utf-8", capture_output=True, timeout=8,
        )
        self.assertEqual(watch_b.returncode, 1, (watch_b.stdout, watch_b.stderr))
        ev_b = json.loads(watch_b.stdout)
        self.assertEqual(ev_b["type"], "guanjia.workflow.task.incomplete")
        self.assertEqual(ev_b["summaryStatus"], "in_flight")

        # 1b) needs_attention (needs_escalation when dispatched run is missing in SQLite)
        def prep_escalation(orch, state):
            state["tasks"]["A"]["status"] = "dispatched"
            write_json(orch.state_path, state)

        esc_dir, _, esc_summary = run_case("esc", [{"id": "A", "goal": "A", "stage": 1}], prep_escalation)
        self.assertEqual(esc_summary["status"], "needs_attention")
        self.assertEqual(esc_summary["needs_escalation"], ["A"])
        watched_esc = subprocess.run(
            [sys.executable, "-X", "utf8", str(_RUNTIME / "mcp" / "watch_workflow.py"), str(esc_dir)],
            encoding="utf-8", capture_output=True, check=True, timeout=8,
        )
        esc_event = json.loads(watched_esc.stdout)
        self.assertEqual(esc_event["type"], "guanjia.workflow.completed")
        self.assertEqual(esc_event["status"], "needs_attention")
        self.assertEqual(esc_event["needs_escalation"], ["A"])

        # 1c) completed / failed
        completed_dir = cwd / ".butler-workflow-completed"
        write_json(completed_dir / "workflow-summary.json", {
            "status": "completed", "verified": ["A"], "failed": [], "blocked": [],
            "cancelled": [], "not_started": [],
        })
        watched_done = subprocess.run(
            [sys.executable, "-X", "utf8", str(_RUNTIME / "mcp" / "watch_workflow.py"), str(completed_dir)],
            encoding="utf-8", capture_output=True, check=True, timeout=8,
        )
        done_event = json.loads(watched_done.stdout)
        self.assertEqual(done_event["type"], "guanjia.workflow.completed")
        self.assertEqual(done_event["status"], "completed")
        self.assertEqual(done_event["verified"], ["A"])

        # 2) _workflow_task validates state cleanly with _ToolError("E_BAD_STATE", ...)
        bad_dir = cwd / ".butler-workflow-bad-state"
        bad_dir.mkdir()
        rid_bad = orders.new_run_id()
        workflow_index.add(cwd, {"workflowId": bad_dir.name, "stateDir": str(bad_dir)},
                           {"T1": {"run_id": rid_bad}})
        for corrupt in ('{"tasks":', json.dumps({"tasks": {}}), json.dumps({"plan": {}, "tasks": []})):
            (bad_dir / Orchestrator.STATE_FILENAME).write_text(corrupt, encoding="utf-8")
            with self.assertRaises(ToolError) as exc_info:
                mcp_tools_workflow._workflow_task(mcp_server._context, {}, rid_bad)
            self.assertEqual(exc_info.exception.code, "E_BAD_STATE")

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
            with patch.dict(os.environ, {"QODER_PLUGIN_ROOT": r"C:\Users\abyss\.qoder-cn\plugins\cache\guanjia\1.2.0"}):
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

        with patch(
            "butler_lib.install_paths.windows_file_version",
            side_effect=lambda p: {"test-a": "0.174.0", "test-b": "0.167.0", "test-c": "0.174.1"}.get(p),
        ):
            v174 = install_paths._file_version_key("test-a")
            v167 = install_paths._file_version_key("test-b")
            v174_1 = install_paths._file_version_key("test-c")
        self.assertGreater(v174, v167)
        self.assertGreater(v174_1, v174)

    def test_prompt_templates_workflow_handoff_and_tail_errors(self):
        from butler_lib import (
            acceptance,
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
        self.assertIn("按照 AGENTS.md 中的规则完成目标", p1)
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
        self.assertIn("按照 AGENTS.md 中的规则完成目标", p4b)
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
        (repo / "fail.py").write_text(f"import sys\nsys.stderr.write({long_err!r})\nsys.exit(1)\n", encoding="utf-8")
        acc_run_dir = self._base / "acc-run"
        acc_run_dir.mkdir(parents=True, exist_ok=True)
        acc = acceptance.accept_order(
            {"cwd": str(repo), "acceptance": [{"type": "script", "cmd": "python fail.py"}]},
            acc_run_dir,
            {},
            receipt={"dispatchState": "completed", "accepted": True},
        )
        self.assertFalse(acc["pass"])
        self.assertIn(tail_marker, acc["checks"][0]["detail"])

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


if __name__ == "__main__":
    unittest.main()
