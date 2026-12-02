# -*- coding: utf-8 -*-
"""双层调度队列与统一执行器循环的离线单元测试。

全部依赖只用 unittest.mock.patch.object 离线替换；状态与运行目录一律落在
tempfile.TemporaryDirectory()，绝不触碰真实 ~/.qoder-cn/guanjia 运行目录。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parent.parent
_GUANJIA_DIR = _REPO_ROOT / "runtime" / "guanjia"
if str(_GUANJIA_DIR) not in sys.path:
    sys.path.insert(0, str(_GUANJIA_DIR))

from butler_lib import (  # noqa: E402
    dispatch_contract as contract,
    dispatch_queue,
    executor_policy,
    dispatch_runner,
    runs_store,
    session_access,
)

NOW = 1_700_000_000.0
TWELVE_H = 12 * 3600.0


class QueueAndRotationTests(unittest.TestCase):
    """队列双层状态 + 执行器内层流转/外层换号/续聊绑定 + 目录隔离。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

        # 隔离红线：两个环境变量都指向临时目录，先于任何模块调用生效。
        self._saved_env = {
            key: os.environ.get(key)
            for key in ("GUANJIA_DATA_DIR", "GUANJIA_RUNS_ROOT")
        }
        os.environ["GUANJIA_DATA_DIR"] = str(self.tmp)
        os.environ["GUANJIA_RUNS_ROOT"] = str(self.tmp)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # ------------------------------------------------------------------
    # 测试桩：冻结队列时钟 + 固定账号池视图
    # ------------------------------------------------------------------
    def _frozen_clock(self, now=NOW):
        """只冻结 dispatch_queue 模块内的 time，不影响其它模块/全局时钟。"""
        return mock.patch.object(dispatch_queue, "time", mock.Mock(time=lambda: now))

    def _isolated_pool(self, entries_by_backend, *, admission=None):
        """把脚手架清单/账号池/准入/会话授权全部离线化为可控输入。"""
        stack = ExitStack()
        stack.enter_context(mock.patch.object(
            dispatch_queue, "_cli_backends",
            side_effect=lambda: list(entries_by_backend)))

        def _pool_entries(backend, *, include_disabled=False):
            return list(entries_by_backend.get(backend, ()))

        stack.enter_context(mock.patch.object(
            dispatch_queue, "_pool_entries", side_effect=_pool_entries))
        stack.enter_context(mock.patch.object(
            dispatch_queue, "_admission",
            side_effect=admission or (lambda *args, **kwargs: None)))
        stack.enter_context(mock.patch.object(
            session_access, "denial", return_value=None))
        return stack

    def test_idle_accounts_rotate_by_last_launch(self):
        entries = {
            "codex": [{"account": "codex-a", "enabled": True}],
            "qoder": [{"account": "qoder-b", "enabled": True}],
            "zcode": [{"account": "zcode-c", "enabled": True}],
        }
        selected = []
        with self._isolated_pool(entries):
            for i in range(4):
                run_id = f"rotation-{i}"
                with self._frozen_clock(NOW + i * 2):
                    self.assertTrue(dispatch_queue.admit(run_id)["accepted"])
                    decision = dispatch_queue.repick_slot(run_id)
                    self.assertEqual(decision["state"], "launch")
                    selected.append(decision["account"])
                    self.assertTrue(dispatch_queue.release_slot(run_id))
        self.assertEqual(selected, ["codex-a", "qoder-b", "zcode-c", "codex-a"])

    # ------------------------------------------------------------------
    # 用例 2：record_outcome 双层记账
    # ------------------------------------------------------------------
    def test_record_outcome_model_unavailable(self):
        backend, account, model = "codex", "acct-model", "M1"
        mid = contract.normalize_model_id(model)
        with self._frozen_clock():
            first = dispatch_queue.record_outcome(
                backend, account, category="model_unavailable", model=model)
            self.assertEqual(first["modelFailCount"].get(mid), 1)
            self.assertEqual(first["modelSkippedUntil"], {})

            second = dispatch_queue.record_outcome(
                backend, account, category="model_unavailable", model=model)
            self.assertEqual(second["modelFailCount"].get(mid), 2)
            self.assertEqual(second["modelSkippedUntil"], {})

            third = dispatch_queue.record_outcome(
                backend, account, category="model_unavailable", model=model)
            self.assertEqual(third["modelFailCount"].get(mid), 3)
            self.assertLessEqual(NOW + TWELVE_H * 0.75, third["modelSkippedUntil"][mid])
            self.assertLessEqual(third["modelSkippedUntil"][mid], NOW + TWELVE_H * 1.25)
            self.assertEqual(dispatch_queue.skipped_models(backend, account)[mid], third["modelSkippedUntil"][mid])

            reset = NOW + 7200
            observed = dispatch_queue.record_outcome(
                backend, account, category="model_unavailable", model="M2", reset_at=reset)
            self.assertEqual(observed["modelFailCount"]["m2"], 0)
            self.assertLessEqual(reset + 1, observed["modelSkippedUntil"]["m2"])
            self.assertLessEqual(observed["modelSkippedUntil"]["m2"], reset + 15)

    def test_record_outcome_rate_limited(self):
        backend, account = "codex", "acct-rate"
        with self._frozen_clock():
            first = dispatch_queue.record_outcome(
                backend, account, category="rate_limited", retry_after_s=5)
            self.assertEqual(first["status"], dispatch_queue.STATUS_BUSY_PAUSE)
            self.assertLessEqual(NOW + 3.75, first["busyUntil"])
            self.assertLessEqual(first["busyUntil"], NOW + 6.25)

            upper = dispatch_queue.record_outcome(
                "codex", "acct-rate-upper", category="rate_limited",
                retry_after_s=999)
            self.assertLessEqual(NOW + 999 * 0.75, upper["busyUntil"])
            self.assertLessEqual(upper["busyUntil"], NOW + 999 * 1.25)
            for _ in range(2):
                result = dispatch_queue.record_outcome(
                    backend, account, category="rate_limited", retry_after_s=5)
            self.assertEqual(result["status"], dispatch_queue.STATUS_BUSY_PAUSE)
            self.assertEqual(result["skippedUntil"], 0.0)

        from butler_lib import db
        with db.transaction() as conn:
            conn.execute("UPDATE account_states SET failure_times_json = ? WHERE backend = ? AND account = ?",
                         (runs_store.encode({"account": [NOW - 1802, NOW - 1801]}), backend, account))
        with self._frozen_clock():
            dispatch_queue.record_outcome(backend, account, category="rate_limited")
            auth = dispatch_queue.record_outcome(backend, account, category="account_unavailable")
            self.assertEqual(auth["accountFailCount"], 1)
            transient = dispatch_queue.record_outcome(backend, account, category="transient")
            next_transient = dispatch_queue.record_outcome(backend, account, category="transient")
            queued = dispatch_queue.record_outcome(backend, account, category="queued")
            self.assertEqual(queued, next_transient)
            self.assertEqual(transient["transientFailCount"], 1)
            self.assertEqual(next_transient["transientFailCount"], 2)
            self.assertEqual(queued["accountFailCount"], 1)

    def test_record_outcome_task_failed_keeps_counters(self):
        backend, account = "codex", "acct-task"
        with self._frozen_clock():
            rate = dispatch_queue.record_outcome(
                backend, account, category="rate_limited", retry_after_s=5)
            self.assertEqual(rate["accountFailCount"], 0)

            after = dispatch_queue.record_outcome(
                backend, account, category="task_failed", reason="业务失败")
            self.assertEqual(after["accountFailCount"], 0)
            self.assertEqual(after["modelFailCount"], {})
            self.assertEqual(after["busyUntil"], rate["busyUntil"])

    def test_rate_limit_and_account_failures_counted_separately(self):
        """限流连击与账号失败计数互不污染：2 次 429 + 1 次账号不可用不得触发 12h 跳过。"""
        backend, account = "codex", "acct-decoupled"
        with self._frozen_clock():
            for _ in range(2):
                dispatch_queue.record_outcome(
                    backend, account, category="rate_limited", retry_after_s=5)
            mixed = dispatch_queue.record_outcome(
                backend, account, category="account_unavailable")
            self.assertEqual(mixed["accountFailCount"], 1)
            self.assertEqual(mixed["skippedUntil"], 0.0)
            self.assertNotEqual(mixed["status"], dispatch_queue.STATUS_SKIPPED_12H)

            dispatch_queue.record_outcome(backend, account, category="account_unavailable")
            third = dispatch_queue.record_outcome(
                backend, account, category="account_unavailable")
            self.assertEqual(third["status"], dispatch_queue.STATUS_SKIPPED_12H)
            self.assertAlmostEqual(third["skippedUntil"], NOW + TWELVE_H, delta=1.0)

    def test_earlier_waiter_reserves_one_account_slot(self):
        """单号并发 X=2：同账号两个空闲槽应同时放行两个排队者，不能整账号拉黑。"""
        pool = {"zcode": [{"account": "a", "enabled": True, "nativeProfile": "p"}]}
        with self._isolated_pool(pool), self._frozen_clock():
            dispatch_queue.set_config({"maxConcurrency": 4,
                                       "scaffolds": {"zcode": {"maxAccountInFlight": 2}}})
            self.assertTrue(dispatch_queue.admit("run-a").get("accepted"))
            self.assertTrue(dispatch_queue.admit("run-b").get("accepted"))
            # 后入队的 B 先轮询：更早的 A 只预留该账号 1 个槽位，X=2 仍余 1 个。
            decision = dispatch_queue.repick_slot("run-b")
            snap = dispatch_queue.snapshot()
            self.assertEqual(snap["activeSlots"], 1)
            self.assertEqual([row["runId"] for row in snap["pendingQueue"]], ["run-a"])
            self.assertEqual(dispatch_queue.cancel("run-a"), {"removed": True})
        self.assertEqual(decision.get("state"), "launch", decision)
        self.assertEqual(decision.get("account"), "a")

    def test_reset_account_clears_everything(self):
        backend, account, model = "codex", "acct-reset", "M1"
        with self._frozen_clock():
            dispatch_queue.record_outcome(
                backend, account, category="rate_limited", retry_after_s=5)
            dispatch_queue.record_outcome(
                backend, account, category="model_unavailable", model=model)

            cleared = dispatch_queue.reset_account(backend, account)
            self.assertEqual(cleared["status"], dispatch_queue.STATUS_ACTIVE)
            self.assertEqual(cleared["busyUntil"], 0.0)
            self.assertEqual(cleared["skippedUntil"], 0.0)
            self.assertEqual(cleared["accountFailCount"], 0)
            self.assertEqual(cleared["modelFailCount"], {})
            self.assertEqual(cleared["modelSkippedUntil"], {})
            self.assertEqual(dispatch_queue.skipped_models(backend, account), {})

    # ------------------------------------------------------------------
    # 用例 3：orchestrate_order 内层模型流转 M1 → M2
    # ------------------------------------------------------------------
    def test_orchestrate_order_inner_model_flow(self):
        backend, account = "codex", "acct-flow"
        m1, m2 = "M1", "M2"
        policy = {"orderedModels": True, "allowedModels": [m1, m2], "defaultModel": m1}
        receipts = [
            {"accepted": False, "dispatchState": contract.NOT_SENT,
             "error_code": contract.QUOTA_EXHAUSTED, "error": "quota exhausted on M1"},
            {"accepted": True, "dispatchState": contract.COMPLETED,
             "reply": "completed on M2"},
        ]
        run_dir = self.tmp / "run-flow"
        run_dir.mkdir()
        order = {"runId": "run-flow", "backend": backend, "account": account, "cwd": str(self.tmp)}

        with self._isolated_pool({backend: [{"account": account, "enabled": True}]}), \
                mock.patch.object(dispatch_runner, "_pool_entry", return_value={"account": account, "enabled": True}), \
                mock.patch.object(dispatch_queue, "repick_slot", return_value={
                    "state": "launch", "backend": backend, "account": account, "plannedLaunchAt": NOW,
                }) as repick, \
                mock.patch.object(dispatch_runner, "_dispatch_once", side_effect=list(receipts)) as dispatch, \
                mock.patch.object(executor_policy, "read", return_value=policy):
            result = dispatch_runner.orchestrate_order(order, run_dir, "do task")

        self.assertTrue(result["accepted"])
        self.assertEqual(dispatch.call_count, 2)
        self.assertEqual([attempt["model"] for attempt in result["attempts"]], [m1, m2])
        self.assertEqual(repick.call_count, 1)
        self.assertEqual(dispatch_queue.skipped_models(backend, account), {})

    def test_executor_refusal_skips_other_accounts_on_the_same_backend(self):
        from butler_lib import catalog, orders

        entries = {
            "codex": [{"account": "c1"}, {"account": "c2"}],
            "qoder": [{"account": "q1"}],
        }
        run_dir = self.tmp / "executor-refusal"
        run_dir.mkdir()
        order = {"runId": run_dir.name, "backend": "codex", "account": "c1", "cwd": str(self.tmp)}

        def native_receipt(backend, _prompt, _cwd, _run_dir, _order, _entry, _model, _timeout):
            if backend == "codex":
                return contract.not_sent_refusal("E_PROMPT_TRANSPORT_LIMIT")
            return {"accepted": True, "dispatchState": contract.COMPLETED, "reply": "done"}

        with (
            self._isolated_pool(entries),
            mock.patch.object(dispatch_runner, "_pool_entry", side_effect=lambda _, account: {"account": account}),
            mock.patch.object(catalog, "dispatch_models", return_value=["test-model"]),
            mock.patch.object(orders, "validate_options", return_value=None),
            mock.patch.object(dispatch_runner, "_dispatch_once", side_effect=native_receipt) as dispatch,
        ):
            result = dispatch_runner.orchestrate_order(order, run_dir, "do task")

        self.assertTrue(result["accepted"], result)
        self.assertEqual([(call.args[0], call.args[5]["account"]) for call in dispatch.call_args_list],
                         [("codex", "c1"), ("qoder", "q1")])

    def test_continuation_requeues_without_holding_slot_or_excluding_bound_account(self):
        backend, account, model = "qoder", "resume-account", "Auto"
        entry = {"account": account}
        other_account = "another-account"
        run_dir = self.tmp / "run-resume"
        run_dir.mkdir()
        order = {"runId": "run-resume", "backend": backend, "cwd": str(self.tmp), "account": account,
                 "managedSession": True, "nativeSessionId": "native-session",
                 "pinnedAccount": account, "model": model}
        queued = {"accepted": False, "dispatchState": contract.NOT_SENT, "providerCode": 10605}
        completed = {"accepted": True, "dispatchState": contract.COMPLETED, "reply": "done"}
        clock = mock.Mock()
        clock.time.return_value = NOW
        delays = []

        def advance(_run_dir, delay):
            if delay > 0:
                snap = dispatch_queue.snapshot()
                self.assertEqual(snap["activeSlots"], 0)
                self.assertEqual(snap["queuedTasks"], 1)
                self.assertTrue(dispatch_queue.admit(
                    "another-run", pinned_backend=backend, pinned_account=other_account)["accepted"])
                self.assertEqual(dispatch_queue.repick_slot("another-run")["state"], "launch")
                dispatch_queue.release_run("another-run")
                delays.append(delay)
                clock.time.return_value += delay
            return True

        with self._isolated_pool({backend: [entry, {"account": other_account}]}), \
                mock.patch.object(dispatch_queue, "time", clock), \
                mock.patch.object(dispatch_runner, "time", clock), \
                mock.patch.object(dispatch_runner, "_pool_entry", return_value=entry), \
                mock.patch.object(dispatch_runner, "_dispatch_once", side_effect=[queued] * 4 + [completed]), \
                mock.patch.object(dispatch_runner, "_poll_wait", side_effect=advance):
            dispatch_queue.set_config({"maxConcurrency": 1})
            self.assertTrue(dispatch_queue.admit(order["runId"], pinned_backend=backend,
                                                 pinned_account=account)["accepted"])
            self.assertEqual(dispatch_queue.repick_slot(order["runId"])["state"], "launch")
            result = dispatch_runner.orchestrate_order(order, run_dir, "continue")
            self.assertEqual(dispatch_queue.snapshot()["queuedTasks"], 0)
            self.assertEqual(dispatch_queue.snapshot()["activeSlots"], 0)

        self.assertTrue(result["accepted"])
        self.assertEqual(delays, [15.0] * 4)
        self.assertEqual([(row["account"], row["model"]) for row in result["attempts"]],
                         [(account, model)] * 5)
        self.assertEqual(dispatch_queue.account_skip_state(backend, account)["status"], dispatch_queue.STATUS_ACTIVE)

    def test_orchestrate_order_rate_limit_switches_account(self):
        backend = "codex"
        account_a, account_b = "acct-a", "acct-b"
        entries = {backend: [{"account": account_a, "enabled": True}, {"account": account_b, "enabled": True}]}
        receipts = [
            {"accepted": False, "dispatchState": contract.NOT_SENT,
             "error_code": contract.RATE_LIMITED, "error": "429", "retry_after_s": 1},
            {"accepted": True, "dispatchState": contract.COMPLETED, "reply": "done on B"},
        ]
        run_dir = self.tmp / "run-switch"
        run_dir.mkdir()
        order = {"runId": "run-switch", "backend": backend, "cwd": str(self.tmp)}

        with self._isolated_pool(entries), \
                mock.patch.object(dispatch_runner, "_pool_entry", side_effect=lambda _b, a: {"account": a, "enabled": True}), \
                mock.patch.object(dispatch_runner, "_dispatch_once", side_effect=list(receipts)), \
                mock.patch.object(executor_policy, "read", return_value={"allowedModels": ["test-model"]}):
            result = dispatch_runner.orchestrate_order(order, run_dir, "do task")

        self.assertTrue(result["accepted"])
        self.assertEqual(result["attempts"][0]["account"], account_a)
        self.assertEqual(result["attempts"][0]["error_code"], contract.RATE_LIMITED)
        self.assertEqual(result["attempts"][-1]["account"], account_b)
        self.assertEqual(dispatch_queue.account_skip_state(backend, account_a)["status"],
                         dispatch_queue.STATUS_BUSY_PAUSE)
        self.assertEqual(dispatch_queue.account_skip_state(backend, account_b)["status"],
                         dispatch_queue.STATUS_ACTIVE)

    # ------------------------------------------------------------------
    # 用例 5：continueFrom 绑定（BUSY_PAUSE 等待 / SKIPPED_12H 拒绝）
    # ------------------------------------------------------------------
    def test_pinned_continue_issue(self):
        backend, account = "codex", "acct-pinned"
        entries = {backend: [{"account": account, "enabled": True}]}
        with self._isolated_pool(entries), self._frozen_clock():
            dispatch_queue.record_outcome(
                backend, account, category="rate_limited", retry_after_s=5)
            verdict = dispatch_queue.admit(
                "run-busy", pinned_backend=backend, pinned_account=account)
            self.assertTrue(verdict["accepted"])
            self.assertEqual(dispatch_queue.cancel("run-busy"), {"removed": True})

            for _ in range(3):
                dispatch_queue.record_outcome(backend, account, category="account_unavailable")
            verdict = dispatch_queue.admit(
                "run-pinned", pinned_backend=backend, pinned_account=account)
            self.assertFalse(verdict["accepted"])
            self.assertEqual(verdict["error_code"], "E_CONTINUE_ACCOUNT_UNAVAILABLE")
            self.assertEqual(verdict["error"], dispatch_queue.CONTINUE_UNAVAILABLE_TEXT)

    # ------------------------------------------------------------------
    # 用例 6：目录隔离 + snapshot 行字段
    # ------------------------------------------------------------------
    def test_snapshot_rows_expose_status_until_and_model_skips(self):
        backend, account = "codex", "acct-snap"
        entries = {backend: [{"account": account, "enabled": True}]}
        with self._isolated_pool(entries), self._frozen_clock():
            dispatch_queue.record_outcome(
                backend, account, category="rate_limited", retry_after_s=5)
            snap = dispatch_queue.snapshot()

        self.assertIn("scaffolds", snap["config"])
        rows = [row for row in snap["rows"] if row["account"] == account]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["status"], dispatch_queue.STATUS_BUSY_PAUSE)
        self.assertLessEqual(int((NOW + 3.75) * 1000), row["untilMs"])
        self.assertLessEqual(row["untilMs"], int((NOW + 6.25) * 1000))
        self.assertIsInstance(row["modelSkippedUntil"], dict)

    # ------------------------------------------------------------------
    # 用例 7：X=1 + 单账号的真实链路（不 mock rotation.pick）——出槽后首轮不得重选号
    # ------------------------------------------------------------------
    def test_run_queued_x1_real_pick_no_deadlock(self):
        """队列出槽后首轮直接复用账号，真实链路下 rotation.pick 不得被重调。

        X=1 + 单账号时，若 orchestrate_order 再走 rotation.pick，会把当前 run
        自己算成在飞 → E_ACCOUNT_CONCURRENCY 死等（自锁）。把 pick 打桩为抛
        AssertionError，证明首轮不再重选号，整链仍能完成；只打桩最外层外部调用
        （dispatch_runner.run_order / Backend.availability / catalog.account_model_offers）
        与本地环境依赖，其余全部走真实实现。
        """
        import threading
        import uuid

        from butler_lib import db, execution, runs_store
        from butler_lib import accounts, backend_runtime, catalog, executor_policy
        from butler_lib.backends import REGISTRY, get_backend

        run_id = "w-butler-" + uuid.uuid4().hex
        # 优先挑本机已安装的 CLI 脚手架；干净 CI 环境无本机客户端时用可控 CLI 桩兜底。
        cli_names = [name for name in sorted(REGISTRY) if not get_backend(name).reply_only]
        installed = [name for name in cli_names if get_backend(name).installed()]
        scaffold = installed[0] if installed else cli_names[0]
        account, native_profile = "acct-x1", "x1-profile"

        runs_root = Path(os.environ["GUANJIA_RUNS_ROOT"])

        # 最小账号池：1 个真实脚手架 + 1 个账号（native-only 口径必须有 nativeProfile）。
        accounts.native_account_dir(scaffold, native_profile).mkdir(
            parents=True, exist_ok=True)
        accounts.save_account(
            scaffold,
            [],
            account,
            {"enabled": True, "nativeProfile": native_profile},
            add=True,
        )

        executor_policy.update(scaffold, {"allowedModels": ["test-model"]})
        dispatch_queue.set_config({
            "scaffolds": {scaffold: {"maxAccountInFlight": 1}},
        })

        project_dir = self.tmp / "project"
        project_dir.mkdir()
        prompt_file = project_dir / "order-prompt.md"
        prompt_file.write_text("首轮复用出槽账号，不再重选号", encoding="utf-8")

        order = {
            "runId": run_id,
            "turnId": "turn-" + run_id,
            "requestId": "req-" + run_id,
            "round": 1,
            "cwd": str(project_dir),
            "promptFile": str(prompt_file),
            "goal": "证明 X=1 首轮不自锁",
            # 刻意不带 backend：由队列出槽时补齐，再交给 execution.execute。
        }
        run_dir = runs_root / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        with db.transaction() as conn:
            runs_store.insert_run(conn, runs_root, order)

        def _no_repick(*args, **kwargs):
            raise AssertionError("首轮不得调用 dispatch_queue.repick_slot（X=1 自锁回归）")

        chain_box, thread_errors = {}, []

        def _drive():
            try:
                chain_box["chain"] = dispatch_queue.run_queued(
                    order, run_dir, execution.execute)
            except BaseException as exc:  # 子线程异常带回主线程 Fail-Fast
                thread_errors.append(exc)

        try:
            with ExitStack() as stack:
                if not installed:
                    stack.enter_context(mock.patch.object(
                        backend_runtime.Backend, "installed", return_value=True))
                stack.enter_context(mock.patch.object(
                    dispatch_queue, "repick_slot", side_effect=_no_repick))
                dispatch_mock = stack.enter_context(mock.patch.object(
                    dispatch_runner, "run_order",
                    return_value={"accepted": True, "dispatchState": "completed",
                                  "reply": "ok"}))
                stack.enter_context(mock.patch.object(
                    backend_runtime.Backend, "availability", return_value={"available": True}))
                stack.enter_context(mock.patch.object(
                    catalog, "account_model_offers", return_value={}))

                worker = threading.Thread(target=_drive, daemon=True)
                worker.start()
                worker.join(timeout=10)

                self.assertFalse(
                    worker.is_alive(), "run_queued 未在 10s 内结束（自锁）")
                if thread_errors:
                    raise thread_errors[0]

                self.assertGreaterEqual(dispatch_mock.call_count, 1, chain_box["chain"])
                self.assertTrue(chain_box["chain"]["accepted"])
        finally:
            dispatch_queue.cancel(run_id)
            self._restore_env()

    # ------------------------------------------------------------------
    # 用例 8：真实 create_time 下保活不误删 + pinned_backend 不被其它后端拖入死循环
    # ------------------------------------------------------------------
    def test_pinned_backend_repick_stops_when_only_other_backends_idle(self):
        from butler_lib import process_identity

        entries = {
            "zcode": [{"account": "z1", "enabled": True}, {"account": "z2", "enabled": True}],
            "codex": [{"account": "c1", "enabled": True}],
        }
        pid = os.getpid()
        ctime = process_identity.create_time(pid)
        with self._isolated_pool(entries):
            dispatch_queue.set_config({
                "maxConcurrency": 10,
                "scaffolds": {"zcode": {"maxAccountInFlight": 1}, "codex": {"maxAccountInFlight": 1}},
            })
            dispatch_queue.admit("r-hold", pinned_backend="zcode")
            hold = dispatch_queue._poll_once("r-hold", pid, ctime)
            dispatch_queue.admit("r-pin", pinned_backend="zcode")
            pin = dispatch_queue._poll_once("r-pin", pid, ctime)
            self.assertEqual(hold["state"], "launch")
            self.assertEqual(pin["state"], "launch")

            # 真实 process_identity 下不得误删活槽位；peer 满载应先排队重试。
            wait = dispatch_queue.repick_slot(
                "r-pin", excluded_accounts=[("zcode", pin["account"])], pinned_backend="zcode"
            )
            self.assertEqual(wait["state"], "queued")
            self.assertTrue(dispatch_queue.is_pending("r-pin"))

            # 当仅剩的 zcode 账号也被排除而 codex 空闲时，必须停止重试并清理排队行。
            dispatch_queue.release_slot("r-hold")
            stop = dispatch_queue.repick_slot(
                "r-pin",
                excluded_accounts=[("zcode", pin["account"]), ("zcode", hold["account"])],
                pinned_backend="zcode",
            )
            self.assertEqual(stop["state"], "evicted")
            self.assertEqual(stop["error_code"], "E_NO_AVAILABLE_ACCOUNT")
            self.assertFalse(dispatch_queue.is_pending("r-pin"))


if __name__ == "__main__":
    unittest.main()
