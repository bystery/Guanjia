# -*- coding: utf-8 -*-
"""全链路回归：真实工具组单 → 队列 → 执行器循环；分层 GC；会话 GC；浏览器档案品牌。

所有读写只在 tempfile.TemporaryDirectory() 内；外部 CLI 派发只打桩最外层
dispatch_runner.run_order（真实 orchestrator/队列/验收全部走生产实现），不联网、
不触碰用户运行目录与安装副本。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parents[1]
_RUNTIME = _REPO_ROOT / "runtime"
for _entry in (str(_RUNTIME / "guanjia"), str(_REPO_ROOT)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

# 宿主进程注入的运行时根可能指向其他安装副本：导入期先摘掉，保证各层解析到
# 本工作副本（各用例的临时数据根仍在 setUp 内设置）。
for _env_key in ("GUANJIA_RUNTIME_ROOT", "ZCODE_PLUGIN_ROOT"):
    os.environ.pop(_env_key, None)

from runtime.mcp import mcp_server  # noqa: E402
from runtime.mcp import mcp_tools_dispatch  # noqa: E402
from butler_lib import (browser_profile, dispatch_contract as contract,  # noqa: E402
                        dispatch_queue, executor_contract, dispatch_runner,
                        executor_policy, runs_gc, session_gc)
from butler_lib.backends import REGISTRY, get_backend  # noqa: E402

_ENV_KEYS = ("GUANJIA_DATA_DIR", "GUANJIA_RUNS_ROOT", "GUANJIA_RUNTIME_ROOT",
             "ZCODE_PLUGIN_ROOT", "GUANJIA_QODER_DATA_DIR")


class _Harness(unittest.TestCase):
    """每个用例独立的临时数据根 + 两个真实已安装脚手架的最小账号池。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="guanjia-e2e-")
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self._saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
        for key in ("GUANJIA_RUNTIME_ROOT", "ZCODE_PLUGIN_ROOT", "GUANJIA_QODER_DATA_DIR"):
            os.environ.pop(key, None)
        os.environ["GUANJIA_DATA_DIR"] = str(self.tmp / "data")
        os.environ["GUANJIA_RUNS_ROOT"] = str(self.tmp / "runs")
        (self.tmp / "data").mkdir()
        (self.tmp / "runs").mkdir()
        self.addCleanup(self._restore_env)
        self.project = self.tmp / "project"
        self.project.mkdir()

    def _restore_env(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _installed_scaffolds(self, minimum=2):
        cli_scaffolds = [name for name in sorted(REGISTRY)
                         if not get_backend(name).reply_only]
        installed = [name for name in cli_scaffolds if get_backend(name).installed()]
        if len(installed) >= minimum:
            self._need_installed_stub = False
            return installed
        self._need_installed_stub = True
        self.assertGreaterEqual(len(cli_scaffolds), minimum)
        return cli_scaffolds[:minimum]

    def _pool(self, entries_by_backend):
        from butler_lib import accounts

        data = Path(os.environ["GUANJIA_DATA_DIR"])
        for backend, names in entries_by_backend.items():
            for name in names:
                profile = "profile-" + name
                (data / "native-accounts" / backend / profile).mkdir(parents=True, exist_ok=True)
                accounts.save_account(
                    backend,
                    [],
                    name,
                    {"enabled": True, "nativeProfile": profile},
                    add=True,
                )
            executor_policy.update(backend, {"allowedModels": ["test-model"]})
        dispatch_queue.set_config({
            "maxConcurrency": 4,
            "scaffolds": {backend: {"maxAccountInFlight": 1} for backend in entries_by_backend},
        })

    def _fake_spawn(self, calls):
        """把分离 runner 改为进程内真实 runner.main（组单/队列/执行/落账全真实）。"""
        def spawn(cmd, log_path, **kwargs):
            calls.append(list(cmd))
            from butler_lib import dispatch_worker as runner
            runner.main([str(cmd[-2]), str(cmd[-1])])
            return (None, True)
        return spawn

    def _patch_external(self, stack, dispatch_impl):
        from butler_lib import backend_runtime, catalog, session_access
        if getattr(self, "_need_installed_stub", False):
            stack.enter_context(mock.patch.object(
                backend_runtime.Backend, "installed", return_value=True))
        stack.enter_context(mock.patch.object(backend_runtime.Backend, "availability",
                                              return_value={"available": True, "reason": ""}))
        stack.enter_context(mock.patch.object(catalog, "account_model_offers", return_value={}))
        stack.enter_context(mock.patch.object(session_access, "denial", return_value=None))
        return stack.enter_context(mock.patch.object(dispatch_runner, "run_order",
                                                     side_effect=dispatch_impl))

    def _chain(self, run_id):
        path = Path(os.environ["GUANJIA_RUNS_ROOT"]) / run_id / "chain-result.json"
        return json.loads(path.read_text(encoding="utf-8"))


class WebDispatchTests(_Harness):
    def test_reply_only_backend_dispatches_through_worker(self):
        from butler_lib.web_browser import transport

        calls = []
        goal = "Reply with smoke-ok."
        owner = "web-test"
        with (
            mock.patch.object(mcp_server._context, "spawn_runner_detached", self._fake_spawn(calls)),
            mock.patch.object(transport, "_http", return_value=b'{"Protocol-Version":"1.3"}'),
            mock.patch.object(dispatch_runner, "run_order", return_value={
                "accepted": True, "dispatchState": contract.COMPLETED, "reply": "smoke-ok",
            }) as send,
        ):
            self.addCleanup(transport.clear_ready_cache)
            for backend in ("deepseek_web", "gemini_web"):
                with self.subTest(backend=backend):
                    transport.clear_ready_cache()
                    result = mcp_server._TOOL_HANDLERS["guanjia_dispatch"]({
                        "backend": backend, "cwd": str(self.project), "goal": goal,
                        "ownerSessionId": owner, "acceptance": [{"type": "reply_non_empty"}],
                    })
                    self.assertEqual(result["status"], "submitted", result)
                    chain = self._chain(result["runId"])
                    self.assertTrue(chain["accepted"], chain)
                    self.assertEqual(chain["receipt"]["backend"], backend)
                    self.assertEqual(send.call_args.args[:2], (backend, goal))
            self.assertEqual(len(calls), 2)
            self.assertEqual(send.call_count, 2)

    def test_result_reconciles_unknown_from_terminal_web_journal(self):
        from butler_lib import orders
        from butler_lib.storage import write_json
        from butler_lib.web_browser.identity import sha256_text
        from butler_lib.web_browser.journal import SendJournal

        backend = "deepseek_web"
        goal = "Reply with smoke-ok."
        order = orders.build_order(backend, goal, self.project)
        run_dir = Path(os.environ["GUANJIA_RUNS_ROOT"]) / order["runId"]
        write_json(run_dir / "order.json", order)
        write_json(run_dir / "receipt.json", {
            "backend": backend, "accepted": False, "dispatchState": contract.UNKNOWN,
        })
        journal = SendJournal.create(
            run_dir / "browser" / "journal.json", request_id=order["requestId"],
            turn_id=order["turnId"], site="deepseek", prompt_sha256=sha256_text(goal),
            prompt_length=len(goal),
        )
        journal.transition("submitting")
        journal.transition("failed", lastError="E_SITE_FAILED")
        result = mcp_server._TOOL_HANDLERS["guanjia_result"]({"runId": order["runId"]})
        self.assertEqual(result["status"], "failed", result)
        chain = self._chain(order["runId"])
        self.assertTrue(chain["recovered"])
        self.assertEqual(chain["receipt"]["error_code"], "E_SITE_FAILED")
        self.assertEqual(SendJournal.load(journal.path).state, "failed")


class FailoverChainTests(_Harness):
    def test_plain_queue_order_fails_over_across_scaffolds(self):
        """普通队列订单（managedSession=True）模型 1/2 全不可用后必须跨脚手架转派到 B。

        回归锁定：managedSession 曾被误判成续聊钉死，账号 A 失败即
        E_CONTINUE_ACCOUNT_UNAVAILABLE，跨账号/跨脚手架转派事实上死掉。
        """
        from contextlib import ExitStack
        scaffolds = self._installed_scaffolds(2)
        scaffold_a, scaffold_b = scaffolds[0], scaffolds[1]
        account_a, account_b = "a-acct", "b-acct"
        self._pool({scaffold_a: [account_a], scaffold_b: [account_b]})

        def dispatch_impl(route, prompt, cwd, run_dir, profile, timeout_s, **kwargs):
            account = profile["account"]
            if account == account_a:
                return {"accepted": False, "dispatchState": contract.NOT_SENT,
                        "error_code": contract.QUOTA_EXHAUSTED,
                        "error": "quota exhausted"}
            return {"accepted": True, "dispatchState": contract.COMPLETED, "reply": "ok from B",
                    "account": account, "projectPath": str(cwd),
                    "native_session_id": "native-" + account}

        executor_policy.update(scaffold_a, {"allowedModels": ["model-1", "model-2"]})

        calls = []
        with ExitStack() as stack:
            self._patch_external(stack, dispatch_impl)
            stack.enter_context(mock.patch.object(mcp_server._context, "spawn_runner_detached",
                                                  side_effect=self._fake_spawn(calls)))
            out = mcp_tools_dispatch._tool_dispatch(mcp_server._context,
                {"goal": "跨账号转派", "cwd": str(self.project), "ownerSessionId": "test-owner"})
        self.assertNotIn("error", out, out)
        chain = self._chain(out["runId"])
        self.assertTrue(chain["accepted"], chain.get("error"))
        attempts = chain["receipt"]["attempts"]
        self.assertEqual([row["account"] for row in attempts],
                         [account_a, account_a, account_b])
        self.assertEqual([row["error_code"] for row in attempts[:2]],
                         [contract.QUOTA_EXHAUSTED, contract.QUOTA_EXHAUSTED])
        self.assertNotEqual(attempts[0]["backend"], attempts[2]["backend"])
        order = json.loads((Path(os.environ["GUANJIA_RUNS_ROOT"]) / out["runId"]
                            / "order.json").read_text(encoding="utf-8"))
        self.assertEqual(order["backend"], scaffold_b)
        self.assertEqual(order["account"], account_b)

    def test_continue_from_waits_busy_pause_and_rejects_skipped(self):
        """continueFrom 强绑定：A 短喘息时耐心等待；A 被打成 12h 跳过即拒绝，绝不跨号。"""
        from contextlib import ExitStack
        scaffolds = self._installed_scaffolds(2)
        scaffold_a, scaffold_b = scaffolds[0], scaffolds[1]
        account_a, account_b = "a-acct", "b-acct"
        self._pool({scaffold_a: [account_a], scaffold_b: [account_b]})

        def dispatch_impl(route, prompt, cwd, run_dir, profile, timeout_s, **kwargs):
            account = profile["account"]
            return {"accepted": True, "dispatchState": contract.COMPLETED, "reply": "ok",
                    "account": account, "projectPath": str(cwd),
                    "native_session_id": "native-" + account}

        calls = []
        with ExitStack() as stack:
            self._patch_external(stack, dispatch_impl)
            stack.enter_context(mock.patch.object(mcp_server._context, "spawn_runner_detached",
                                                  side_effect=self._fake_spawn(calls)))
            first = mcp_tools_dispatch._tool_dispatch(mcp_server._context,
                {"goal": "第一轮", "cwd": str(self.project), "ownerSessionId": "test-owner"})
            self.assertTrue(self._chain(first["runId"])["accepted"])
            first_order = json.loads((Path(os.environ["GUANJIA_RUNS_ROOT"]) / first["runId"]
                                      / "order.json").read_text(encoding="utf-8"))
            self.assertEqual(first_order["backend"], scaffold_a)
            self.assertEqual(first_order["account"], account_a)

            # 用过去的时钟记录 30 秒短喘息，剩 1.1 秒供真实轮询等待。
            with mock.patch.object(dispatch_queue, "time", mock.Mock(time=lambda: time.time() - 28.9)):
                dispatch_queue.record_outcome(scaffold_a, account_a, category="rate_limited", retry_after_s=30)
            started = time.time()
            second = mcp_tools_dispatch._tool_dispatch(mcp_server._context,
                {"goal": "续聊等待", "continueFrom": first["runId"],
                 "ownerSessionId": "test-owner"})
            elapsed = time.time() - started
            self.assertNotIn("error", second, second)
            self.assertGreaterEqual(elapsed, 1.0, "BUSY_PAUSE 期间必须等待原账号")
            second_chain = self._chain(second["runId"])
            self.assertTrue(second_chain["accepted"])
            self.assertEqual([row["account"] for row in second_chain["receipt"]["attempts"]],
                             [account_a])
            self.assertEqual(json.loads((Path(os.environ["GUANJIA_RUNS_ROOT"]) / second["runId"]
                                         / "order.json").read_text(encoding="utf-8"))["account"],
                             account_a)

            # A 被打成 12h 跳过：B 完全可用也必须拒绝，绝不跨号。
            for _ in range(3):
                dispatch_queue.record_outcome(scaffold_a, account_a,
                                              category=executor_contract.CATEGORY_RATE_LIMITED,
                                              retry_after_s=5)
            self.assertEqual(dispatch_queue.account_skip_state(scaffold_a, account_a)["status"],
                             dispatch_queue.STATUS_SKIPPED_12H)
            runs_before = {p.name for p in Path(os.environ["GUANJIA_RUNS_ROOT"]).iterdir()
                           if p.is_dir()}
            spawn_calls_before = len(calls)
            third = mcp_tools_dispatch._tool_dispatch(mcp_server._context,
                {"goal": "续聊被拒", "continueFrom": second["runId"],
                 "ownerSessionId": "test-owner"})
        self.assertFalse(third.get("accepted"))
        self.assertEqual(third.get("error"), "E_CONTINUE_ACCOUNT_UNAVAILABLE")
        self.assertNotIn("runId", third)
        self.assertEqual(len(calls), spawn_calls_before, "被拒的续聊不得启动 runner")
        self.assertEqual({p.name for p in Path(os.environ["GUANJIA_RUNS_ROOT"]).iterdir()
                          if p.is_dir()}, runs_before, "被拒的续聊不得创建 run 目录")

    def test_rate_limited_account_stays_reusable_after_brief_pause(self):
        """短 429 的账号只暂缓不永久拉黑：A 限流 → B 账号不可用 → A 恢复后必须能复用。"""
        from contextlib import ExitStack
        scaffolds = self._installed_scaffolds(2)
        scaffold_a, scaffold_b = scaffolds[0], scaffolds[1]
        account_a, account_b = "a-acct", "b-acct"
        self._pool({scaffold_a: [account_a], scaffold_b: [account_b]})
        calls = {"a": 0}

        def dispatch_impl(route, prompt, cwd, run_dir, profile, timeout_s, **kwargs):
            account = profile["account"]
            if account == account_b:
                # 重置 A 的短喘息，验证下一轮可以复用该账号。
                dispatch_queue.reset_account(scaffold_a, account_a)
                return {"accepted": False, "dispatchState": contract.NOT_SENT,
                        "error_code": "E_ACCOUNT_AUTH_REQUIRED", "error": "auth required"}
            calls["a"] += 1
            if calls["a"] == 1:
                return {"accepted": False, "dispatchState": contract.NOT_SENT,
                        "error_code": contract.RATE_LIMITED,
                        "error": "429 too many requests"}
            return {"accepted": True, "dispatchState": contract.COMPLETED, "reply": "ok from A",
                    "account": account, "projectPath": str(cwd),
                    "native_session_id": "native-" + account}

        spawn_calls = []
        with ExitStack() as stack:
            self._patch_external(stack, dispatch_impl)
            stack.enter_context(mock.patch.object(mcp_server._context, "spawn_runner_detached",
                                                  side_effect=self._fake_spawn(spawn_calls)))
            out = mcp_tools_dispatch._tool_dispatch(mcp_server._context,
                {"goal": "短喘息后复用", "cwd": str(self.project),
                 "ownerSessionId": "test-owner"})
        self.assertNotIn("error", out, out)
        chain = self._chain(out["runId"])
        self.assertTrue(chain["accepted"], chain.get("error"))
        attempts = chain["receipt"]["attempts"]
        self.assertEqual([row["account"] for row in attempts],
                         [account_a, account_b, account_a])
        self.assertEqual([row["error_code"] for row in attempts[:2]],
                         [contract.RATE_LIMITED, "E_ACCOUNT_AUTH_REQUIRED"])
        order = json.loads((Path(os.environ["GUANJIA_RUNS_ROOT"]) / out["runId"]
                            / "order.json").read_text(encoding="utf-8"))
        self.assertEqual((order["backend"], order["account"]), (scaffold_a, account_a))


class RunsGcTieredTests(_Harness):
    @staticmethod
    def _age(path: Path, seconds: float) -> None:
        stamp = time.time() - seconds
        for child in [path, *path.rglob("*")]:
            try:
                os.utime(child, (stamp, stamp))
            except OSError:
                pass

    def test_two_hour_temp_and_24h_skeleton_layers(self):
        runs = Path(os.environ["GUANJIA_RUNS_ROOT"])
        run_id, session_id = "w-butler-" + "a" * 32, "w-butler-" + "s" * 32
        run_dir = runs / run_id
        run_dir.mkdir(parents=True)
        (run_dir / "order.json").write_text(json.dumps({"runId": run_id, "cwd": str(self.tmp)}),
                                            encoding="utf-8")
        (run_dir / "receipt.json").write_text(json.dumps({
            "runId": run_id, "accepted": True, "dispatchState": contract.COMPLETED}),
            encoding="utf-8")
        attempt = run_dir / "wb-attempt-test"
        attempt.mkdir()
        (attempt / "config.json").write_text("{}", encoding="utf-8")
        (run_dir / "workbuddy-cli.stdout.log").write_text("log", encoding="utf-8")
        (run_dir / "native-io.log").write_text("evidence", encoding="utf-8")
        sessions = runs / "managed-sessions"
        (sessions / session_id / "home").mkdir(parents=True)
        (sessions / session_id / "home" / "state.txt").write_text("s", encoding="utf-8")
        (sessions / (session_id + ".json")).write_text(
            json.dumps({"lastRunId": run_id}), encoding="utf-8")
        self._age(run_dir, 2.5 * 3600)
        self._age(sessions / session_id, 2.5 * 3600)
        self._age(sessions / (session_id + ".json"), 2.5 * 3600)

        first = runs_gc.collect_garbage(runs, older_than_days=1, dry_run=False)
        self.assertEqual(first["workdirs"]["removed"], 2, first["workdirs"])
        self.assertFalse(attempt.exists(), "2 小时窗外的 wb-attempt-* 必须立即清理")
        self.assertFalse((run_dir / "workbuddy-cli.stdout.log").exists())
        self.assertTrue((run_dir / "native-io.log").is_file(), "证据骨架必须保留到 24 小时")
        self.assertTrue((run_dir / "receipt.json").is_file())
        self.assertTrue((sessions / session_id / "home").is_dir(), "会话骨架必须保留")

        self._age(run_dir, 25 * 3600)
        self._age(sessions / session_id, 25 * 3600)
        self._age(sessions / (session_id + ".json"), 25 * 3600)
        second = runs_gc.collect_garbage(runs, older_than_days=1, dry_run=False)
        self.assertGreaterEqual(second["removed"], 1)
        self.assertFalse(run_dir.exists(), "定态 run 满 24 小时必须整体回收")
        self.assertFalse((sessions / session_id).exists())
        self.assertFalse((sessions / (session_id + ".json")).exists())

    def test_unknown_orphan_is_reclaimed_after_timeout(self):
        runs = Path(os.environ["GUANJIA_RUNS_ROOT"])
        run_id = "w-butler-" + "z" * 32
        run_dir = runs / run_id
        run_dir.mkdir(parents=True)
        (run_dir / "order.json").write_text(json.dumps({"runId": run_id, "cwd": str(self.tmp)}),
                                            encoding="utf-8")
        self._age(run_dir, 25 * 3600)
        result = runs_gc.collect_garbage(runs, older_than_days=1, dry_run=False)
        self.assertGreaterEqual(result["removed"], 1, result)
        evidence = [row.get("evidence") for row in result["examples"]
                    if row.get("runId") == run_id]
        self.assertIn("orphan-timeout", evidence)
        self.assertFalse(run_dir.exists(), "超过 24 小时且无活进程的 unknown 僵尸必须回收")


class SessionGcCoverageTests(_Harness):
    def test_qoder_and_codex_backends_are_covered(self):

        data = Path(os.environ["GUANJIA_DATA_DIR"])
        for backend, folder in (("qoder", "logs"), ("qoder", ".cache"), ("codex", "logs")):
            profile = data / "native-accounts" / backend / "profile-x"
            (profile / folder).mkdir(parents=True, exist_ok=True)
            (profile / folder / "old.log").write_text("x", encoding="utf-8")
            os.utime(profile / folder / "old.log", (1, 1))
        (data / "native-accounts" / "qoder" / "profile-x" / "auth.json").write_text(
            "{}", encoding="utf-8")
        os.utime(data / "native-accounts" / "qoder" / "profile-x" / "auth.json", (1, 1))

        report = session_gc.collect_session_residue(
            data, Path(os.environ["GUANJIA_RUNS_ROOT"]), older_than_days=1,
            dry_run=False, now=time.time(), pid_source=lambda: [])
        self.assertGreaterEqual(report["removed"], 3, report)
        self.assertFalse((data / "native-accounts" / "qoder" / "profile-x" / "logs" / "old.log").exists())
        self.assertFalse((data / "native-accounts" / "qoder" / "profile-x" / ".cache" / "old.log").exists())
        self.assertFalse((data / "native-accounts" / "codex" / "profile-x" / "logs" / "old.log").exists())
        self.assertTrue((data / "native-accounts" / "qoder" / "profile-x" / "auth.json").is_file(),
                        "凭据文件绝不在会话 GC 删除范围内")


class BrowserProfileBrandTests(_Harness):
    def test_brand_conflict_is_explicit_and_marker_persists(self):
        profile = self.tmp / "browser-profile"
        profile.mkdir()
        chrome = self.tmp / "chrome.exe"
        edge = self.tmp / "msedge.exe"
        browser_profile.claim(profile, chrome)
        self.assertIsNone(browser_profile.conflict(chrome, profile))
        message = browser_profile.conflict(edge, profile)
        self.assertIn("E_BROWSER_PROFILE_BRAND_MISMATCH", message)
        self.assertIn("Chrome", message)
        self.assertIn("Edge", message)

    def test_last_browser_evidence_blocks_reverse_mix(self):
        profile = self.tmp / "browser-profile-2"
        profile.mkdir()
        (profile / "Last Browser").write_bytes(
            "C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe".encode("utf-16"))
        message = browser_profile.conflict(self.tmp / "chrome.exe", profile)
        self.assertIn("E_BROWSER_PROFILE_BRAND_MISMATCH", message)
        self.assertIsNone(browser_profile.conflict(self.tmp / "msedge.exe", profile))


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

    def test_deepseek_retry_gate_accepts_asst_count_baseline(self):
        from butler_lib.web_browser.lifecycle_gates import send_retry_gate_round
        ref = {
            "asstCount": 1,
            "userCount": 1,
            "chatUrl": "https://chat.deepseek.com/a/chat/s/abc",
            "chatId": "abc",
        }
        snap = {
            "href": "https://chat.deepseek.com/a/chat/s/abc",
            "editorEmpty": False,
            "asstCount": 1,
            "items": [{"assistant": False, "text": "hi"}, {"assistant": True, "text": "prev"}],
            "stopVisible": 0,
        }
        verdict = send_retry_gate_round(snap, ref, lambda u: "abc" if "/a/chat/s/abc" in u else None)
        self.assertTrue(verdict["allowed"], verdict)

    def test_panel_failover_takes_over_when_reused_proxy_present(self):
        from butler_lib import picker_http
        proxy = picker_http._ReusedPicker("http://127.0.0.1:18765/")
        with mock.patch.dict(mcp_server._context.local_pickers,
                             {mcp_server._context.connection_scope: proxy}, clear=True), \
                mock.patch.object(mcp_server, "_last_panel_check_at", 0.0), \
                mock.patch.object(mcp_server, "_start_fixed_panel",
                                  return_value="http://127.0.0.1:18765/") as start_mock:
            mcp_server._ensure_fixed_panel()
        self.assertEqual(start_mock.call_count, 1)

    def test_embedded_picker_reuses_same_process_panel_key(self):
        from runtime.mcp import mcp_tools_account

        class _Panel:
            key = "panel-key-1"
            url = "http://127.0.0.1:18765/"

        with mock.patch.dict(mcp_server._context.local_pickers,
                             {mcp_server._context.connection_scope: _Panel()}, clear=True), \
                mock.patch.object(mcp_tools_account, "_picker_state", lambda scope, backend=None: {}), \
                mock.patch.object(mcp_tools_account.LocalPicker, "attach_or_create",
                                  side_effect=AssertionError("同进程面板存在时不应重新探测端口")):
            out = mcp_tools_account._tool_picker(mcp_server._context, {"ownerSessionId": "another-session"})
        self.assertEqual(out["panelUrl"], "http://127.0.0.1:18765/")
        self.assertEqual(out["panelKey"], "panel-key-1")


if __name__ == "__main__":
    unittest.main()
