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

import sys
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
        self.assertEqual((local.category, local.auth_invalid), (CATEGORY_ACCOUNT_UNAVAILABLE, False))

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

if __name__ == "__main__":
    unittest.main()
