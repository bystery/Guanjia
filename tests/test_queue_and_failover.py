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
    db,
    dispatch_contract as contract,
    dispatch_queue,
    executor_policy,
    dispatch_runner,
    queue_store,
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

    def _frozen_clock(self, now=NOW):
        """只冻结 dispatch_queue 模块内的 time，不影响其它模块/全局时钟。"""
        return mock.patch.object(dispatch_queue, "time", mock.Mock(time=lambda: now))

    def _admit(self, run_id: str, *, pinned_backend=None, pinned_account=None) -> dict:
        admission = dispatch_queue.capture_admission()
        with db.transaction() as conn:
            return dispatch_queue.admit_in_transaction(
                conn, admission, run_id, pinned_backend=pinned_backend, pinned_account=pinned_account,
            )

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
                    self.assertTrue(self._admit(run_id)["accepted"])
                    decision = dispatch_queue.repick_slot(run_id)
                    self.assertEqual(decision["state"], "launch")
                    selected.append(decision["account"])
                    dispatch_queue.release_run(run_id)
                    with db.connect() as conn:
                        self.assertIsNone(queue_store.active_slot(conn, run_id))
                    self.assertEqual(dispatch_queue.snapshot()["activeSlots"], 0)
        self.assertEqual(selected, ["codex-a", "qoder-b", "zcode-c", "codex-a"])

    def _load_order(self, make_unavailable):
        """codex = 1 个在途可用账号 + 1 个不可用账号；qoder = 2 个在途可用账号。

        codex 的可用账号 lastLaunchAt 晚于 qoder 的第一个账号，因此负载比一旦相等，
        qoder 应排在前面。maxAccountInFlight 固定为 2，便于直接推算分母。
        """
        backend_a, backend_b = "codex", "qoder"
        a1, a2 = "codex-a1", "codex-a2"
        b1, b2 = "qoder-b1", "qoder-b2"
        admission = dispatch_queue.AdmissionSnapshot(
            accounts={
                backend_a: {a1: (True, None), a2: (True, None)},
                backend_b: {b1: (True, None), b2: (True, None)},
            },
            models={backend_a: ("m1",), backend_b: ("m1",)},
            disabled_backends=frozenset(),
            stale_waiters=(),
        )

        def base(last_launch_at):
            state = queue_store.fresh_account_row()
            state["lastLaunchAt"] = last_launch_at
            return state

        with db.transaction() as conn:
            queue_store.save_config(conn, {
                "maxConcurrency": 10,
                "scaffolds": {b: {"maxAccountInFlight": 2} for b in (backend_a, backend_b)},
            })
            queue_store.save_account_state(conn, backend_a, a1, base(NOW - 100))
            queue_store.save_account_state(conn, backend_a, a2, make_unavailable(base(NOW - 90)))
            queue_store.save_account_state(conn, backend_b, b1, base(NOW - 200))
            queue_store.save_account_state(conn, backend_b, b2, base(NOW - 50))
            conn.execute("DELETE FROM active_slots")
            for run_id, backend, account in (
                ("slot-a1", backend_a, a1),
                ("slot-b1", backend_b, b1),
                ("slot-b2", backend_b, b2),
            ):
                queue_store.add_slot(conn, run_id, backend, account, os.getpid(), NOW, NOW, NOW)
            return dispatch_queue._candidates(conn, admission, NOW, queue_store.slot_counts(conn), set())

    def test_unavailable_accounts_shrink_load_ratio_denominator(self):
        """12h skip / 模型 skip / 短喘息的账号都不应稀释负载比分母。"""
        cases = {
            "12h skip": lambda s: s.update(skippedUntil=NOW + TWELVE_H) or s,
            "model skip": lambda s: s.update(modelSkippedUntil={"m1": NOW + TWELVE_H}) or s,
            "short cooldown": lambda s: s.update(busyUntil=NOW + 30) or s,
        }
        for label, make_unavailable in cases.items():
            with self.subTest(label=label):
                candidates, wait_until, _ = self._load_order(make_unavailable)
                # 不可用账号不计入负载分母：codex 1/2 与 qoder 2/4 负载比持平，按 lastLaunchAt 由 qoder 胜出。
                self.assertEqual(candidates[0][0], ("qoder", "qoder-b1"))
                # a1 有 1 个在途但仍未达上限，须计入分母且留在候选，否则 rank 会除零或漏选。
                self.assertIn(("codex", "codex-a1"), [c[0] for c in candidates])
                if label == "short cooldown":
                    # 短喘息账号不计入分母，但保留 busyEarliest/waitUntil 语义。
                    self.assertEqual(wait_until, NOW + 30)
                else:
                    self.assertIsNone(wait_until)

    def test_all_accounts_unavailable_keeps_wait_until_without_fallback(self):
        """全部账号短喘息时 capacity=0：不回退、不崩溃，仍按最早 busyUntil 排队。"""
        backend = "codex"
        a1, a2 = "codex-a1", "codex-a2"
        admission = dispatch_queue.AdmissionSnapshot(
            accounts={backend: {a1: (True, None), a2: (True, None)}},
            models={backend: ("m1",)},
            disabled_backends=frozenset(),
            stale_waiters=(),
        )
        with db.transaction() as conn:
            queue_store.save_config(conn, {
                "maxConcurrency": 10,
                "scaffolds": {backend: {"maxAccountInFlight": 2}},
            })
            for account, until in ((a1, NOW + 20), (a2, NOW + 40)):
                state = queue_store.fresh_account_row()
                state["busyUntil"] = until
                queue_store.save_account_state(conn, backend, account, state)
            candidates, wait_until, blocked = dispatch_queue._candidates(
                conn, admission, NOW, {}, set())

        self.assertEqual(candidates, [])
        self.assertFalse(blocked)
        self.assertEqual(wait_until, NOW + 20)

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
            self.assertLessEqual(NOW + TWELVE_H * 0.75, second["modelSkippedUntil"][mid])
            self.assertLessEqual(second["modelSkippedUntil"][mid], NOW + TWELVE_H * 1.25)
            self.assertEqual(dispatch_queue.skipped_models(backend, account)[mid], second["modelSkippedUntil"][mid])

            first_other = dispatch_queue.record_outcome(
                backend, account, category="model_unavailable", model="M3")
            self.assertEqual(first_other["modelFailCount"].get("m3"), 1)
            self.assertNotIn("m3", first_other["modelSkippedUntil"])

            during_skip = dispatch_queue.record_outcome(
                backend, account, category="model_unavailable", model=model)
            self.assertEqual(during_skip["modelFailCount"].get(mid), 2)
            self.assertEqual(during_skip["modelSkippedUntil"][mid], second["modelSkippedUntil"][mid])

            reset = NOW + 7200
            observed = dispatch_queue.record_outcome(
                backend, account, category="model_unavailable", model="M2", reset_at=reset)
            self.assertEqual(observed["modelFailCount"]["m2"], 0)
            self.assertLessEqual(reset + 1, observed["modelSkippedUntil"]["m2"])
            self.assertLessEqual(observed["modelSkippedUntil"]["m2"], reset + 15)

    def test_record_outcome_auth_invalid_skips_immediately(self):
        backend, account = "codex", "acct-auth-invalid"
        with self._frozen_clock():
            first = dispatch_queue.record_outcome(
                backend, account, category="account_unavailable", auth_invalid=True)
            self.assertEqual(first["status"], dispatch_queue.STATUS_SKIPPED_12H)
            self.assertAlmostEqual(first["skippedUntil"], NOW + TWELVE_H, delta=1.0)

    def test_record_outcome_rate_limited(self):
        backend, account = "codex", "acct-rate"
        with self._frozen_clock():
            first = dispatch_queue.record_outcome(
                backend, account, category="rate_limited", retry_after_s=5)
            self.assertEqual(first["status"], dispatch_queue.STATUS_BUSY_PAUSE)
            self.assertLessEqual(NOW + 3.75, first["busyUntil"])
            self.assertLessEqual(first["busyUntil"], NOW + 6.25)

            # 上游要求等 2 小时时照办，不再封顶 30 分钟。
            upper = dispatch_queue.record_outcome(
                "codex", "acct-rate-upper", category="rate_limited",
                retry_after_s=7200)
            self.assertLessEqual(NOW + 7200 * 0.75, upper["busyUntil"])
            self.assertLessEqual(upper["busyUntil"], NOW + 7200 * 1.25)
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

            second = dispatch_queue.record_outcome(
                backend, account, category="account_unavailable")
            self.assertEqual(second["accountFailCount"], 2)
            self.assertEqual(second["status"], dispatch_queue.STATUS_SKIPPED_12H)
            self.assertAlmostEqual(second["skippedUntil"], NOW + TWELVE_H, delta=1.0)

    def test_earlier_waiter_reserves_one_account_slot(self):
        """单号并发 X=2：同账号两个空闲槽应同时放行两个排队者，不能整账号拉黑。"""
        pool = {"zcode": [{"account": "a", "enabled": True, "nativeProfile": "p"}]}
        with self._isolated_pool(pool), self._frozen_clock():
            dispatch_queue.set_config({"maxConcurrency": 4,
                                       "scaffolds": {"zcode": {"maxAccountInFlight": 2}}})
            self.assertTrue(self._admit("run-a").get("accepted"))
            self.assertTrue(self._admit("run-b").get("accepted"))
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
        self.assertEqual(repick.call_count, 2)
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
        clock.monotonic.side_effect = lambda: clock.time.return_value
        delays = []

        def advance(_run_dir, delay):
            if delay > 0:
                snap = dispatch_queue.snapshot()
                self.assertEqual(snap["activeSlots"], 0)
                self.assertEqual(snap["queuedTasks"], 1)
                self.assertTrue(self._admit(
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
            self.assertTrue(self._admit(order["runId"], pinned_backend=backend,
                                        pinned_account=account)["accepted"])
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
        pending = iter(receipts)
        limited_state = {}
        record_outcome = dispatch_queue.record_outcome

        def record(*args, **kwargs):
            state = record_outcome(*args, **kwargs)
            if kwargs.get("category") == "rate_limited":
                limited_state.update(state)
            return state

        with self._isolated_pool(entries), \
                mock.patch.object(dispatch_runner, "_pool_entry", side_effect=lambda _b, a: {"account": a, "enabled": True}), \
                mock.patch.object(dispatch_runner, "_dispatch_once", side_effect=list(receipts)), \
                mock.patch.object(dispatch_queue, "record_outcome", side_effect=record), \
                mock.patch.object(executor_policy, "read", return_value={"allowedModels": ["test-model"]}):
            result = dispatch_runner.orchestrate_order(order, run_dir, "do task")

        self.assertTrue(result["accepted"])
        self.assertEqual(result["attempts"][0]["account"], account_a)
        self.assertEqual(result["attempts"][0]["error_code"], contract.RATE_LIMITED)
        self.assertEqual(result["attempts"][-1]["account"], account_b)
        self.assertEqual(limited_state["status"], dispatch_queue.STATUS_BUSY_PAUSE)
        self.assertEqual(dispatch_queue.account_skip_state(backend, account_b)["status"],
                         dispatch_queue.STATUS_ACTIVE)

    def test_orchestrate_order_session_lost_hands_off_with_full_prompt(self):
        backend, account = "codex", "acct-a"
        entries = {backend: [{"account": account, "enabled": True}]}
        run_dir = self.tmp / "run-handoff"
        run_dir.mkdir()
        order = {
            "runId": "run-handoff", "backend": backend, "account": account, "cwd": str(self.tmp),
            "promptFile": str(run_dir / "order-prompt.md"),
            "goal": "继续验证", "originalGoal": "原始需求目标",
            "continueFrom": "r1", "nativeSessionId": "s1",
        }
        sent = []

        def fake_dispatch(_backend, prompt, *args):
            sent.append(prompt)
            if len(sent) == 1:
                return {"accepted": False, "dispatchState": contract.NOT_SENT,
                        "error_code": "E_NATIVE_SESSION_NOT_FOUND", "error": "gone"}
            return {"accepted": True, "dispatchState": contract.COMPLETED, "reply": "ok"}

        with self._isolated_pool(entries), \
                mock.patch.object(dispatch_runner, "_pool_entry", side_effect=lambda _b, a: {"account": a, "enabled": True}), \
                mock.patch.object(dispatch_runner, "_dispatch_once", side_effect=fake_dispatch), \
                mock.patch.object(executor_policy, "read", return_value={"allowedModels": ["test-model"]}):
            result = dispatch_runner.orchestrate_order(order, run_dir, "case-A-prompt")

        self.assertTrue(result["accepted"])
        self.assertEqual(sent[0], "case-A-prompt")
        self.assertIn("按任务目标推进", sent[1])
        self.assertIn("原始需求目标", sent[1])
        self.assertIn("原会话异常/失效", sent[1])
        self.assertEqual(sent[1], (run_dir / "order-prompt.md").read_text(encoding="utf-8"))
        self.assertNotIn("nativeSessionId", order)

    def test_pinned_continue_issue(self):
        backend, account = "codex", "acct-pinned"
        entries = {backend: [{"account": account, "enabled": True}]}
        with self._isolated_pool(entries), self._frozen_clock():
            dispatch_queue.record_outcome(
                backend, account, category="rate_limited", retry_after_s=5)
            verdict = self._admit(
                "run-busy", pinned_backend=backend, pinned_account=account)
            self.assertTrue(verdict["accepted"])
            self.assertEqual(dispatch_queue.cancel("run-busy"), {"removed": True})

            for _ in range(3):
                dispatch_queue.record_outcome(backend, account, category="account_unavailable")
            verdict = self._admit(
                "run-pinned", pinned_backend=backend, pinned_account=account)
            self.assertFalse(verdict["accepted"])
            self.assertEqual(verdict["error_code"], "E_CONTINUE_ACCOUNT_UNAVAILABLE")
            self.assertEqual(verdict["error"], dispatch_queue.CONTINUE_UNAVAILABLE_TEXT)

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

    def test_worker_x1_real_pick_no_deadlock(self):
        """The production worker acquires and releases its only SQLite slot."""
        import threading
        import uuid

        from butler_lib import db, dispatch_worker, runs_store
        from butler_lib import accounts, backend_core, catalog, executor_policy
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

        chain_box, thread_errors = {}, []

        def _drive():
            try:
                chain_box["chain"] = dispatch_worker.run(run_id)
            except BaseException as exc:  # 子线程异常带回主线程 Fail-Fast
                thread_errors.append(exc)

        try:
            with ExitStack() as stack:
                if not installed:
                    stack.enter_context(mock.patch.object(
                        backend_core.Backend, "installed", return_value=True))
                dispatch_mock = stack.enter_context(mock.patch.object(
                    dispatch_runner, "run_order",
                    return_value={"accepted": True, "dispatchState": "completed",
                                  "reply": "ok"}))
                stack.enter_context(mock.patch.object(
                    backend_core.Backend, "availability", return_value={"available": True}))
                stack.enter_context(mock.patch.object(
                    catalog, "account_model_offers", return_value={}))

                worker = threading.Thread(target=_drive, daemon=True)
                worker.start()
                worker.join(timeout=10)

                self.assertFalse(
                    worker.is_alive(), "dispatch_worker 未在 10s 内结束（自锁）")
                if thread_errors:
                    raise thread_errors[0]

                self.assertGreaterEqual(dispatch_mock.call_count, 1, chain_box["chain"])
                self.assertTrue(chain_box["chain"]["accepted"])
        finally:
            dispatch_queue.cancel(run_id)
            self._restore_env()

    def test_pinned_backend_repick_stops_when_only_other_backends_idle(self):
        entries = {
            "zcode": [{"account": "z1", "enabled": True}, {"account": "z2", "enabled": True}],
            "codex": [{"account": "c1", "enabled": True}],
        }
        with self._isolated_pool(entries):
            dispatch_queue.set_config({
                "maxConcurrency": 10,
                "scaffolds": {"zcode": {"maxAccountInFlight": 1}, "codex": {"maxAccountInFlight": 1}},
            })
            self._admit("r-hold", pinned_backend="zcode")
            hold = dispatch_queue.repick_slot("r-hold")
            self._admit("r-pin", pinned_backend="zcode")
            pin = dispatch_queue.repick_slot("r-pin")
            self.assertEqual(hold["state"], "launch")
            self.assertEqual(pin["state"], "launch")

            # 真实 process_identity 下不得误删活槽位；peer 满载应先排队重试。
            wait = dispatch_queue.repick_slot(
                "r-pin", excluded_accounts=[("zcode", pin["account"])], pinned_backend="zcode"
            )
            self.assertEqual(wait["state"], "queued")
            self.assertTrue(dispatch_queue.is_pending("r-pin"))

            # 当仅剩的 zcode 账号也被排除而 codex 空闲时，必须停止重试并清理排队行。
            dispatch_queue.release_run("r-hold")
            with db.connect() as conn:
                self.assertIsNone(queue_store.active_slot(conn, "r-hold"))
            stop = dispatch_queue.repick_slot(
                "r-pin",
                excluded_accounts=[("zcode", pin["account"]), ("zcode", hold["account"])],
                pinned_backend="zcode",
            )
            self.assertEqual(stop["state"], "evicted")
            self.assertEqual(stop["error_code"], "E_NO_AVAILABLE_ACCOUNT")
            self.assertFalse(dispatch_queue.is_pending("r-pin"))

    def test_unpinned_next_model_prefers_same_account_and_fails_over_if_skipped(self):
        from butler_lib import catalog

        entries = {
            "codex": [{"account": "acct-a", "enabled": True}],
            "qoder": [{"account": "acct-b", "enabled": True}],
        }
        policy = {"orderedModels": True, "allowedModels": ["M1", "M2"], "defaultModel": "M1"}
        run_dir = self.tmp / "run-next-model"
        run_dir.mkdir()

        def run_case(run_id: str, *, skip_after_m1: bool):
            seen = []
            clock = mock.Mock()
            clock.time.return_value = NOW
            clock.monotonic.side_effect = lambda: clock.time.return_value

            def dispatch_impl(backend, _prompt, _cwd, _run_dir, _order, entry, model, _timeout):
                account = entry["account"]
                seen.append((backend, account, model))
                if backend == "codex" and model == "M1":
                    if skip_after_m1:
                        for _ in range(3):
                            dispatch_queue.record_outcome("codex", account, category="account_unavailable")
                    return {"accepted": False, "dispatchState": contract.NOT_SENT,
                            "error_code": contract.QUOTA_EXHAUSTED, "error": "quota exhausted on M1"}
                return {"accepted": True, "dispatchState": contract.COMPLETED, "reply": f"ok on {model}"}

            with (
                self._isolated_pool(entries),
                mock.patch.object(dispatch_queue, "time", clock),
                mock.patch.object(dispatch_runner, "time", clock),
                mock.patch.object(dispatch_runner, "_pool_entry", side_effect=lambda _, a: {"account": a, "enabled": True}),
                mock.patch.object(catalog, "prepare_dispatch", return_value=None),
                mock.patch.object(catalog, "dispatch_models", return_value=["M1", "M2"]),
                mock.patch.object(executor_policy, "read", return_value=policy),
                mock.patch.object(dispatch_runner, "_dispatch_once", side_effect=dispatch_impl),
            ):
                result = dispatch_runner.orchestrate_order({"runId": run_id, "cwd": str(self.tmp)}, run_dir, "do task")
            return result, seen

        same_acct, same_seen = run_case("run-same-acct", skip_after_m1=False)
        self.assertTrue(same_acct["accepted"], same_acct)
        self.assertEqual(same_seen, [("codex", "acct-a", "M1"), ("codex", "acct-a", "M2")])

        dispatch_queue.reset_account("codex", "acct-a")
        failover, failover_seen = run_case("run-skip-failover", skip_after_m1=True)
        self.assertTrue(failover["accepted"], failover)
        self.assertNotEqual(failover.get("error_code"), "E_CONTINUE_ACCOUNT_UNAVAILABLE")
        self.assertEqual(failover_seen, [("codex", "acct-a", "M1"), ("qoder", "acct-b", "M1")])

    def test_prepared_backends_survives_queued_polling_ticks(self):
        from butler_lib import catalog

        entries = {"codex": [{"account": "acct-1", "enabled": True}]}
        policy = {"orderedModels": True, "allowedModels": ["M1"], "defaultModel": "M1"}
        run_dir = self.tmp / "run-prep-queued"
        run_dir.mkdir()
        clock = mock.Mock()
        clock.time.return_value = NOW
        clock.monotonic.side_effect = lambda: clock.time.return_value
        waited = []

        def prepare_once(backend, **_kwargs):
            self.assertEqual(backend, "codex")
            self.assertTrue(self._admit("run-hold")["accepted"])
            self.assertEqual(dispatch_queue.repick_slot("run-hold")["state"], "launch")
            return None

        def poll_wait(_run_dir, delay):
            waited.append(delay)
            dispatch_queue.release_run("run-hold")
            clock.time.return_value += max(delay, 0.0) + 0.1
            return True

        with (
            self._isolated_pool(entries),
            mock.patch.object(dispatch_queue, "time", clock),
            mock.patch.object(dispatch_runner, "time", clock),
            mock.patch.object(dispatch_runner, "_pool_entry", return_value={"account": "acct-1", "enabled": True}),
            mock.patch.object(catalog, "prepare_dispatch", side_effect=prepare_once) as prep,
            mock.patch.object(catalog, "dispatch_models", return_value=["M1"]),
            mock.patch.object(executor_policy, "read", return_value=policy),
            mock.patch.object(dispatch_runner, "_poll_wait", side_effect=poll_wait),
            mock.patch.object(dispatch_runner, "_dispatch_once", return_value={
                "accepted": True, "dispatchState": contract.COMPLETED, "reply": "done",
            }),
        ):
            dispatch_queue.set_config({"maxConcurrency": 1, "scaffolds": {"codex": {"maxAccountInFlight": 1}}})
            result = dispatch_runner.orchestrate_order(
                {"runId": "run-prep-queued", "cwd": str(self.tmp)}, run_dir, "do task",
            )
        self.assertTrue(result["accepted"], result)
        self.assertEqual(len(waited), 1)
        self.assertEqual(prep.call_count, 1)

    def test_auto_discovered_model_cooldown_reflected_in_snapshot_and_admission(self):
        """allowedModels/defaultModel 未配置时，capture_admission 应回落到缓存目录模型校验冷却。"""
        from butler_lib import accounts, backend_core, catalog

        backend, account = "codex", "acct-autodiscover"
        (self.tmp / "native-accounts" / backend / account).mkdir(parents=True, exist_ok=True)
        accounts.save_account(backend, [], account, {"nativeProfile": account}, add=True)

        adapter = catalog.get_backend(backend)
        pool = catalog.account_pool(backend)
        fp = catalog._catalog_fingerprint(adapter, pool)
        catalog._cache_write(
            catalog._cache_key(backend),
            {
                "backend": backend,
                "models": [
                    {"id": "Discovered-M1", "selectable": True},
                    {"id": "Discovered-M2", "selectable": True},
                ],
                "savedAt": NOW,
                "lastProbeAt": NOW,
                "checkedFingerprint": fp,
                "verifiedFingerprint": fp,
            },
            NOW,
        )

        with (
            self._frozen_clock(),
            mock.patch.object(session_access, "denial", return_value=None),
            mock.patch.object(backend_core.Backend, "availability", return_value={"available": True}),
            mock.patch.object(dispatch_queue, "_credential_ok", return_value=True),
        ):
            # 确认处于自动发现模式（allowedModels 和 defaultModel 均未设置）
            self.assertEqual(executor_policy.configured_models(executor_policy.read(backend)), ())

            # 仅冷却第一个自动发现模型：仍有一个可用模型，snapshot/admit 放行
            dispatch_queue.record_outcome(
                backend, account, category="model_unavailable", model="Discovered-M1", reset_at=NOW + 3600,
            )
            snap_partial = dispatch_queue.snapshot()
            self.assertTrue(snap_partial["available"])
            row_partial = next(r for r in snap_partial["rows"] if r["account"] == account)
            self.assertTrue(row_partial["admissible"])
            verdict_ok = self._admit("run-autodiscover-ok")
            self.assertTrue(verdict_ok["accepted"], verdict_ok)
            self.assertEqual(dispatch_queue.cancel("run-autodiscover-ok"), {"removed": True})

            # 两个自动发现模型均冷却后：snapshot 应标记不可用，admit 应拒绝
            dispatch_queue.record_outcome(
                backend, account, category="model_unavailable", model="Discovered-M2", reset_at=NOW + 3600,
            )
            snap_all = dispatch_queue.snapshot()
            self.assertFalse(snap_all["available"])
            self.assertIn("全部已配模型仍在冷却", snap_all["reason"] or "")
            row_all = next(r for r in snap_all["rows"] if r["account"] == account)
            self.assertFalse(row_all["admissible"])
            self.assertEqual(row_all["queueCount"], 0)
            self.assertEqual(row_all["reason"], "全部已配模型仍在冷却")

            verdict_refused = self._admit("run-autodiscover-cooled")
            self.assertFalse(verdict_refused["accepted"])
            self.assertEqual(verdict_refused["error_code"], "E_QUEUE_ZERO_ACCOUNTS")

    def test_rate_limited_single_account_transfers_immediately_even_with_rejected_model(self):
        """非续聊单号在有已拒模型且其余模型全限流时，应立刻转移他号而非原地 defer 干等。"""
        from butler_lib import catalog

        entries = {
            "codex": [{"account": "acct-a", "enabled": True}, {"account": "acct-b", "enabled": True}],
        }
        policy = {"orderedModels": True, "allowedModels": ["M1", "M2"], "defaultModel": "M1"}
        run_dir = self.tmp / "run-rate-transfer"
        run_dir.mkdir()
        clock = mock.Mock()
        clock.time.return_value = NOW
        clock.monotonic.side_effect = lambda: clock.time.return_value
        seen = []

        def dispatch_impl(backend, _prompt, _cwd, _run_dir, _order, entry, model, _timeout):
            account = entry["account"]
            seen.append((backend, account, model))
            if account == "acct-a":
                if model == "M1":
                    return {
                        "accepted": False,
                        "dispatchState": contract.NOT_SENT,
                        "error_code": "E_ACCOUNT_MODEL_UNAVAILABLE",
                        "localModelRefusal": True,
                        "error": "M1 unavailable on acct-a",
                    }
                return {
                    "accepted": False,
                    "dispatchState": contract.NOT_SENT,
                    "error_code": contract.RATE_LIMITED,
                    "modelScopedLimit": True,
                    "retryAfterSeconds": 45,
                    "error": "M2 rate limited on acct-a",
                }
            return {"accepted": True, "dispatchState": contract.COMPLETED, "reply": "ok on acct-b"}

        with (
            self._isolated_pool(entries),
            mock.patch.object(dispatch_queue, "time", clock),
            mock.patch.object(dispatch_runner, "time", clock),
            mock.patch.object(dispatch_runner, "_pool_entry", side_effect=lambda _, a: {"account": a, "enabled": True}),
            mock.patch.object(catalog, "prepare_dispatch", return_value=None),
            mock.patch.object(catalog, "dispatch_models", return_value=["M1", "M2"]),
            mock.patch.object(executor_policy, "read", return_value=policy),
            mock.patch.object(dispatch_runner, "_poll_wait", side_effect=AssertionError("should not defer/wait")),
            mock.patch.object(dispatch_runner, "_dispatch_once", side_effect=dispatch_impl),
        ):
            # 预先将 acct-a 的 M2 打进 soft_busy，同时 M1 触发一次 model_unavailable，确保再次轮到 acct-a 时走 _run_model 的 not available 分支
            dispatch_queue.record_outcome(
                "codex", "acct-a", category="rate_limited", model="M2", retry_after_s=45, model_scoped=True,
            )
            result = dispatch_runner.orchestrate_order({"runId": "run-rate-transfer", "cwd": str(self.tmp)}, run_dir, "do task")

        self.assertTrue(result["accepted"], result)
        self.assertEqual(seen, [("codex", "acct-a", "M1"), ("codex", "acct-b", "M1")])

    def test_miaoshou_agent_error_is_not_backend_wide(self):
        self.assertNotIn("E_MIAOSHOU_AGENT_ERROR", dispatch_runner._BACKEND_WIDE_REFUSAL_CODES)

    def test_executor_unavailable_cools_down_backend_across_dispatches(self):
        """执行者级不可用应写入跨请求冷却，后续新派工不再先抽中坏后端，成功后自动清冷却。"""
        from butler_lib import catalog

        entries = {
            "miaoshou": [{"account": "ms-1", "enabled": True}],
            "codex": [{"account": "cx-1", "enabled": True}],
        }
        policy = {"orderedModels": True, "allowedModels": ["M1"], "defaultModel": "M1"}
        clock = mock.Mock()
        clock.time.return_value = NOW
        clock.monotonic.side_effect = lambda: clock.time.return_value
        seen = []

        def dispatch_impl(backend, _prompt, _cwd, _run_dir, _order, entry, model, _timeout):
            seen.append((backend, entry["account"], model))
            if backend == "miaoshou":
                return {
                    "accepted": False,
                    "dispatchState": contract.NOT_SENT,
                    "error_code": "E_BACKEND_UNAVAILABLE",
                    "error": "Source invalid",
                }
            return {"accepted": True, "dispatchState": contract.COMPLETED, "reply": f"ok on {backend}"}

        def advance(_run_dir, delay):
            # 冻结时钟下同账号 LAUNCH_GAP_S 启动间隔永远等不到期，需由等待推进模拟时钟
            clock.time.return_value += delay
            return True

        with (
            self._isolated_pool(entries),
            mock.patch.object(dispatch_queue, "time", clock),
            mock.patch.object(dispatch_runner, "time", clock),
            mock.patch.object(dispatch_runner, "_pool_entry", side_effect=lambda _, a: {"account": a, "enabled": True}),
            mock.patch.object(catalog, "prepare_dispatch", return_value=None),
            mock.patch.object(catalog, "dispatch_models", return_value=["M1"]),
            mock.patch.object(executor_policy, "read", return_value=policy),
            mock.patch.object(dispatch_runner, "_dispatch_once", side_effect=dispatch_impl),
            mock.patch.object(dispatch_runner, "_poll_wait", side_effect=advance),
        ):
            r1_dir = self.tmp / "run-exec-1"
            r1_dir.mkdir()
            # 优先触发 miaoshou（如通过 lastLaunchAt 或 pinned 之前的自动轮转）：先让 codex 有更晚的 lastLaunchAt
            with db.transaction() as conn:
                queue_store.reserve_launch(conn, "codex", "cx-1", NOW - 10)
            res1 = dispatch_runner.orchestrate_order({"runId": "run-exec-1", "cwd": str(self.tmp)}, r1_dir, "task 1")
            self.assertTrue(res1["accepted"], res1)
            self.assertEqual(seen, [("miaoshou", "ms-1", "M1"), ("codex", "cx-1", "M1")])

            # 即使 miaoshou 的 lastLaunchAt 更早，在冷却窗内的新派工也必须直接跳过 miaoshou
            seen.clear()
            r2_dir = self.tmp / "run-exec-2"
            r2_dir.mkdir()
            res2 = dispatch_runner.orchestrate_order({"runId": "run-exec-2", "cwd": str(self.tmp)}, r2_dir, "task 2")
            self.assertTrue(res2["accepted"], res2)
            self.assertEqual(seen, [("codex", "cx-1", "M1")])

            snap = dispatch_queue.snapshot()
            ms_row = next(r for r in snap["rows"] if r["backend"] == "miaoshou")
            self.assertEqual(ms_row["status"], dispatch_queue.STATUS_BUSY_PAUSE)
            self.assertGreater(ms_row["busyRemainingS"], 0)

            # 一旦 miaoshou 成功一次，执行者冷却应立即清除
            dispatch_queue.record_outcome("miaoshou", "ms-1", category="ok", model="M1")
            snap_ok = dispatch_queue.snapshot()
            ms_row_ok = next(r for r in snap_ok["rows"] if r["backend"] == "miaoshou")
            self.assertEqual(ms_row_ok["status"], dispatch_queue.STATUS_ACTIVE)

    def test_backpressure_does_not_hit_defer_limit_and_zero_side_effect_failed_fails_over(self):
        from butler_lib import catalog, executor_policy

        run_dir = self.tmp / "run-bp"
        run_dir.mkdir()
        policy = {"enabled": True, "access": "accept-edits", "allowedModels": ["M1"], "defaultModel": "M1"}
        queued = {"accepted": False, "dispatchState": contract.NOT_SENT, "error_code": "E_BACKEND_QUEUED",
                  "isQueued": True, "retryAfterSeconds": 2}
        failed_429 = {"accepted": False, "dispatchState": contract.FAILED, "error_code": contract.RATE_LIMITED,
                      "httpStatus": 429, "hasSideEffect": False, "error": "rate limited"}
        completed = {"accepted": True, "dispatchState": contract.COMPLETED, "reply": "ok"}
        clock = mock.Mock()
        clock.time.return_value = NOW
        clock.monotonic.side_effect = lambda: clock.time.return_value
        seen = []

        def dispatch_impl(backend, prompt, cwd, rdir, order, entry, model, timeout_s):
            seen.append((backend, entry["account"]))
            if len(seen) <= 22:
                return queued
            if len(seen) == 23:
                return failed_429
            return completed

        def advance(_run_dir, delay):
            clock.time.return_value += delay
            return True

        pool = {"codex": [{"account": "c1", "enabled": True}, {"account": "c2", "enabled": True}]}
        with self._isolated_pool(pool), \
                mock.patch.object(dispatch_queue, "time", clock), \
                mock.patch.object(dispatch_runner, "time", clock), \
                mock.patch.object(catalog, "prepare_dispatch", return_value=None), \
                mock.patch.object(catalog, "dispatch_models", return_value=["M1"]), \
                mock.patch.object(executor_policy, "read", return_value=policy), \
                mock.patch.object(dispatch_runner, "_pool_entry", side_effect=lambda _, a: {"account": a, "enabled": True}), \
                mock.patch.object(dispatch_runner, "_dispatch_once", side_effect=dispatch_impl), \
                mock.patch.object(dispatch_runner, "_poll_wait", side_effect=advance):
            self.assertTrue(self._admit("run-bp")["accepted"])
            res = dispatch_runner.orchestrate_order({"runId": "run-bp", "cwd": str(self.tmp)}, run_dir, "do task")
        self.assertTrue(res["accepted"], res)
        self.assertGreaterEqual(len(seen), 24)
        self.assertEqual(seen[22][1], "c1")
        self.assertEqual(seen[23][1], "c2")


if __name__ == "__main__":
    unittest.main()
