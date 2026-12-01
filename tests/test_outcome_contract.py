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

# --- self-bootstrap: make the shipped runtime importable without installation.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime" / "guanjia"))

from butler_lib import backends, executor_contract
from butler_lib.dispatch_contract import COMPLETED

CATEGORY_OK = executor_contract.CATEGORY_OK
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

    def test_all_backends_share_base_classify(self) -> None:
        for key, adapter in backends.REGISTRY.items():
            if adapter.reply_only:
                continue
            with self.subTest(key=key):
                outcome = adapter.classify_outcome({"modelScopedLimit": True})
                self.assertIsInstance(outcome, executor_contract.TurnOutcome)
                self.assertEqual(outcome.category, CATEGORY_MODEL_UNAVAILABLE)

    def test_completed_ok(self) -> None:
        ok_receipts = (
            {"accepted": True, "dispatchState": COMPLETED},
            {"accepted": True},
        )
        for receipt in ok_receipts:
            with self.subTest(receipt=receipt):
                self.assertEqual(self._category(receipt), CATEGORY_OK)


if __name__ == "__main__":
    unittest.main()
