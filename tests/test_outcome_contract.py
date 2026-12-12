"""Offline regression tests for the unified TurnOutcome contract.

Target behaviour:
  * success requires no error_code, no 429 marker and ``accepted is not False``;
  * E_ACCOUNT_IDENTITY_UNVERIFIED / E_MANAGED_ACCOUNT_CHANGED are
    account_unavailable;
  * every registered CLI backend routes classify_outcome through the Backend
    base class, so modelScopedLimit=True is model_unavailable;
  * a completed turn with ``accepted is False`` plus a failure signal is never ok.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# --- self-bootstrap: make the shipped runtime importable without installation.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime" / "guanjia"))

from butler_lib import backends, executor_contract
from butler_lib.dispatch_contract import COMPLETED

CATEGORY_MODEL_UNAVAILABLE = executor_contract.CATEGORY_MODEL_UNAVAILABLE
CATEGORY_RATE_LIMITED = executor_contract.CATEGORY_RATE_LIMITED
CATEGORY_ACCOUNT_UNAVAILABLE = executor_contract.CATEGORY_ACCOUNT_UNAVAILABLE
CATEGORY_TASK_FAILED = executor_contract.CATEGORY_TASK_FAILED
CATEGORY_TRANSIENT = executor_contract.CATEGORY_TRANSIENT


class OutcomeContractTests(unittest.TestCase):
    """Exercise the real classifier/backends against the merged contract."""

    def _category(self, receipt: dict) -> str:
        """Classify through the real public function; fail fast on bad return."""
        outcome = executor_contract.outcome_from_receipt(receipt)
        self.assertIsInstance(outcome, executor_contract.TurnOutcome)
        return outcome.category

    def test_quota_reset_epoch_and_non_quota_failures(self) -> None:
        now = 1700000000
        base = {"accepted": False, "dispatchState": "not_sent", "error_code": "E_QUOTA_EXHAUSTED"}
        with patch.object(executor_contract.time, "time", return_value=now):
            for fields in ({"retryAt": "2023-11-14T23:13:20Z"},
                           {"nextResetAt": (now + 3600) * 1000},
                           {"resetsAt": now + 3600}, {"retryAfterSeconds": 3600}):
                outcome = executor_contract.outcome_from_receipt({**base, **fields})
                self.assertEqual(outcome.reset_at, now + 3600)
            invalid = {"resetsAt": now + 367 * 86400, "retryAt": now, "retryAfterSeconds": float("inf")}
            self.assertIsNone(executor_contract.outcome_from_receipt({**base, **invalid}).reset_at)
            queued = executor_contract.outcome_from_receipt({**base, "providerCode": 10605, "waitTime": 75})
            self.assertEqual((queued.category, queued.retry_after_s), ("queued", 75))
            false_queue = {**base, "isQueued": True, "serviceAvailable": False, "queueCount": 0}
            self.assertEqual(self._category(false_queue), "transient")
            concurrent = {**base, "httpStatus": 429, "error": "Concurrency limit exceeded"}
            self.assertEqual(self._category(concurrent), "rate_limited")
            self.assertEqual(self._category({**concurrent, "quotaKind": "exhausted"}), "model_unavailable")
            self.assertEqual(self._category({"accepted": False, "httpStatus": 503}), "transient")

    def test_completed_with_failure_signals_not_ok(self) -> None:
        base = {"accepted": False, "dispatchState": COMPLETED}
        cases = (
            ({**base, "error_code": "E_QUOTA_EXHAUSTED"}, CATEGORY_MODEL_UNAVAILABLE),
            ({**base, "httpStatus": 429}, CATEGORY_RATE_LIMITED),
            ({**base, "error_code": "E_TASK_FAILED"}, CATEGORY_TASK_FAILED),
        )
        for receipt, expected in cases:
            with self.subTest(receipt=receipt):
                self.assertEqual(self._category(receipt), expected)

    def test_error_code_none_but_429_is_rate_limited(self) -> None:
        cases = (
            {"accepted": False, "error_code": None, "httpStatus": 429},
            {"accepted": False, "statusCode": "429"},
        )
        for receipt in cases:
            with self.subTest(receipt=receipt):
                self.assertEqual(self._category(receipt), CATEGORY_RATE_LIMITED)

    def test_account_unavailable_codes(self) -> None:
        codes = ("E_ACCOUNT_IDENTITY_UNVERIFIED", "E_MANAGED_ACCOUNT_CHANGED")
        for code in codes:
            with self.subTest(code=code):
                receipt = {"accepted": False, "error_code": code}
                self.assertEqual(self._category(receipt), CATEGORY_ACCOUNT_UNAVAILABLE)

    def test_structured_401_is_auth_invalid_but_local_state_errors_count(self) -> None:
        outcome = backends.get_backend("workbuddy").classify_outcome(
            {"accepted": False, "dispatchState": "failed", "httpStatus": 401,
             "error_code": "E_NATIVE_RESULT_UNVERIFIED"})
        self.assertEqual((outcome.category, outcome.auth_invalid), (CATEGORY_ACCOUNT_UNAVAILABLE, True))
        local = backends.get_backend("zcode").classify_outcome(
            {"accepted": False, "dispatchState": "not_sent", "error_code": "E_ZCODE_GUARD_IO"})
        self.assertEqual((local.category, local.auth_invalid), (CATEGORY_TRANSIENT, False))

    def test_workbuddy_session_expired_is_transient_and_401_is_structured(self) -> None:
        from butler_lib import workbuddy_session

        detail = "401 Authentication required. Please use /login command to sign in"
        result = {"subtype": "error_during_execution", "is_error": True, "errors_info": [
            {"status": 401, "code": 401, "category": "auth", "details": detail}]}
        self.assertEqual(workbuddy_session.auth_failure_status(result), 401)
        self.assertIsNone(workbuddy_session.auth_failure_status({"errors_info": [
            {"status": 403, "code": 403, "category": "auth", "details": "forbidden"}]}))

        expired = workbuddy_session.terminal_business_fields(
            {"code": 12153, "message": "session expired"}, work_started=False)
        outcome = executor_contract.outcome_from_receipt(
            {**expired, "accepted": False, "dispatchState": "not_sent"})
        self.assertEqual((outcome.category, outcome.auth_invalid), (executor_contract.CATEGORY_TRANSIENT, False))

    def test_all_backends_share_base_classify(self) -> None:
        for key, adapter in backends.REGISTRY.items():
            if adapter.reply_only:
                continue
            with self.subTest(key=key):
                outcome = adapter.classify_outcome({"modelScopedLimit": True})
                self.assertIsInstance(outcome, executor_contract.TurnOutcome)
                self.assertEqual(outcome.category, CATEGORY_MODEL_UNAVAILABLE)

    def test_workbuddy_interrupted_cancel_and_401_refusal_contracts(self) -> None:
        from butler_lib import dispatch_runner, run_outcome, workbuddy_session

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "proj"
            project.mkdir()
            data_dir = root / "data"
            data_dir.mkdir()
            cfg = root / "acc.json"
            cfg.write_text(json.dumps({"authentication": {"attributes": {"token": "tok-test"}}}), encoding="utf-8")

            # 1) 中途被 interrupt 且 CLI 回 success result 时，必须结算为 cancelled
            run_cancel = root / "run-cancel"
            run_cancel.mkdir()
            cancel_cli = root / "wb_cancel.py"
            cancel_cli.write_text(
                "\n".join([
                    "import json, sys",
                    f"cwd = {str(project)!r}",
                    "sid = '01a26607-8db1-7f94-9415-6027ee16a1c0'",
                    "sys.stdin.readline()",
                    "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': sid, 'cwd': cwd, 'model': 'hy4flash', 'permissionMode': 'bypassPermissions'}), flush=True)",
                    "print(json.dumps({'type': 'assistant', 'session_id': sid, 'message': {'id': 'm1', 'model': 'hy4flash', 'content': [{'type': 'text', 'text': 'partial audit'}]}}), flush=True)",
                    "req = json.loads(sys.stdin.readline())",
                    "print(json.dumps({'type': 'control_response', 'response': {'subtype': 'success', 'request_id': req['request_id'], 'response': {'session_id': sid, 'interrupted': True}}}), flush=True)",
                    "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'session_id': sid, 'result': 'Interrupted by user'}), flush=True)",
                ]),
                encoding="utf-8",
            )
            profile = {"account": "a1", "accountEntry": {"account": "a1", "configSrc": str(cfg)},
                       "model": "hy4flash", "effort": "product_default", "access": "full"}
            cancel_checks = 0

            def fake_cancel(self) -> bool:
                nonlocal cancel_checks
                cancel_checks += 1
                # 第 1 次在发送前预检，第 2 次在收到 init/assistant 前；之后触发中断
                return (run_cancel / "native-reply.txt").is_file()

            with patch.dict(os.environ, {"GUANJIA_DATA_DIR": str(data_dir)}), \
                 patch.object(workbuddy_session.NativeTurnFiles, "cancel_requested", fake_cancel):
                res_cancel = workbuddy_session.run([sys.executable, str(cancel_cli)], dict(os.environ), "audit", project, run_cancel, profile, 15)
            self.assertFalse(res_cancel["accepted"])
            self.assertEqual(res_cancel["dispatchState"], "cancelled")
            self.assertEqual(res_cancel["error_code"], "E_CANCELLED")
            self.assertFalse(res_cancel["replyComplete"])
            settled = run_outcome.RunOutcome.settle(res_cancel, {"acceptance": {"verified": True}, "accepted": True})
            self.assertEqual((settled.state, settled.accepted), ("cancelled", False))

            # 2) 401 鉴权拒发必须落为 not_sent + E_ACCOUNT_AUTH_REQUIRED，且无副作用可 failover
            run_401 = root / "run-401"
            run_401.mkdir()
            cli_401 = root / "wb_401.py"
            cli_401.write_text(
                "\n".join([
                    "import json, sys",
                    f"cwd = {str(project)!r}",
                    "sid = '01a26495-cca1-7f92-a215-08d21cb6836a'",
                    "sys.stdin.readline()",
                    "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': sid, 'cwd': cwd, 'model': 'hy4flash', 'permissionMode': 'bypassPermissions'}), flush=True)",
                    "print(json.dumps({'type': 'assistant', 'session_id': sid, 'message': {'id': 'm1', 'model': 'hy4flash', 'content': [{'type': 'text', 'text': '401 Unauthorized'}]}}), flush=True)",
                    "print(json.dumps({'type': 'result', 'subtype': 'error_during_execution', 'is_error': True, 'session_id': sid, 'errors_info': [{'status': 401, 'code': 401, 'category': 'auth', 'details': '401 Authentication required'}]}), flush=True)",
                ]),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"GUANJIA_DATA_DIR": str(data_dir)}):
                res_401 = workbuddy_session.run([sys.executable, str(cli_401)], dict(os.environ), "audit", project, run_401, profile, 15)
            self.assertFalse(res_401["accepted"])
            self.assertEqual(res_401["dispatchState"], "not_sent")
            self.assertEqual(res_401["error_code"], "E_ACCOUNT_AUTH_REQUIRED")
            self.assertEqual(res_401["httpStatus"], 401)
            self.assertEqual(res_401["reply"], "")
            self.assertFalse(dispatch_runner._has_side_effect(res_401))
            outcome_401 = backends.get_backend("workbuddy").classify_outcome(res_401, has_side_effect=False)
            self.assertEqual((outcome_401.category, outcome_401.auth_invalid), (CATEGORY_ACCOUNT_UNAVAILABLE, True))

    def test_antigravity_verification_required_reply_is_auth_refusal(self) -> None:
        from butler_lib import antigravity_acp, dispatch_runner

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "proj"
            project.mkdir()
            data_dir = root / "data"
            data_dir.mkdir()
            fake_acp = root / "fake_acp.py"
            fake_acp.write_text(
                "\n".join([
                    "import json, sys",
                    "sid = '6c3947c9-ba49-421a-87f8-79a05ba300cf'",
                    "for line in sys.stdin:",
                    "    msg = json.loads(line)",
                    "    m = msg.get('method')",
                    "    mid = msg.get('id')",
                    "    if m == 'initialize':",
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'protocolVersion': 1, 'agentCapabilities': {'sessionCapabilities': {'resume': {}}}}}), flush=True)",
                    "    elif m == 'session/new':",
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': sid, 'models': {'availableModels': [{'modelId': 'gemini-4-hydrogen-medium'}], 'currentModelId': 'gemini-4-hydrogen-medium'}, 'modes': {'currentModeId': 'default'}}}), flush=True)",
                    "    elif m == 'session/prompt':",
                    "        text = sys.argv[1]",
                    "        if sys.argv[2] == 'tool':",
                    "            print(json.dumps({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'tool_call'}}}), flush=True)",
                    "        print(json.dumps({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': text}}}}), flush=True)",
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'end_turn'}}), flush=True)",
                    "    elif m == 'session/list':",
                    f"        print(json.dumps({{'jsonrpc': '2.0', 'id': mid, 'result': {{'sessions': [{{'sessionId': sid, 'cwd': {str(project)!r}}}]}}}}), flush=True)",
                    "    elif m == 'session/resume':",
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': sid, 'models': {'currentModelId': 'gemini-4-hydrogen-medium'}, 'modes': {'currentModeId': 'default'}}}), flush=True)",
                ]),
                encoding="utf-8",
            )
            profile = {"account": "a1", "model": "gemini-4-hydrogen", "effort": "product_default", "access": "full"}
            with patch.dict(os.environ, {"GUANJIA_DATA_DIR": str(data_dir)}):
                res_block = antigravity_acp.run(
                    [sys.executable, str(fake_acp), "\n⚠ Verification Required\n", "none"],
                    dict(os.environ), "do task", project, root / "run-block", profile, 15,
                )
                self.assertFalse(res_block["accepted"])
                self.assertEqual(res_block["dispatchState"], "not_sent")
                self.assertEqual(res_block["error_code"], "E_ACCOUNT_AUTH_REQUIRED")
                self.assertEqual(res_block["credentialStatus"], "validation_required")
                self.assertEqual(res_block["reply"], "")
                self.assertFalse(dispatch_runner._has_side_effect(res_block))
                outcome = backends.get_backend("antigravity").classify_outcome(res_block, has_side_effect=False)
                self.assertEqual((outcome.category, outcome.auth_invalid), (CATEGORY_ACCOUNT_UNAVAILABLE, True))

                # 有真实 tool_call 的正常报告即使出现该词也不会误杀
                res_ok = antigravity_acp.run(
                    [sys.executable, str(fake_acp), "Verification Required", "tool"],
                    dict(os.environ), "do task", project, root / "run-ok", profile, 15,
                )
                self.assertTrue(res_ok["accepted"])
                self.assertEqual(res_ok["dispatchState"], COMPLETED)

if __name__ == "__main__":
    unittest.main()
