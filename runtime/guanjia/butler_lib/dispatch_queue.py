# -*- coding: utf-8 -*-
"""Unified two-tier dispatch queue facade backed by queue_admission, queue_slot, and queue_state."""
from __future__ import annotations

import time

from . import db
from . import queue_admission as _qa
from . import queue_slot as _qs
from . import queue_state as _qst
from . import queue_store as store
from .accounts import credential_ok as _default_credential_ok

DIRECT_WEB_BACKENDS = _qa.DIRECT_WEB_BACKENDS
ORPHAN_PENDING_S = _qa.ORPHAN_PENDING_S
ADMISSION_REFRESH_S = _qa.ADMISSION_REFRESH_S

DEFAULT_MAX_CONCURRENCY = store.DEFAULT_MAX_CONCURRENCY
DEFAULT_MAX_ACCOUNT_IN_FLIGHT = store.DEFAULT_MAX_ACCOUNT_IN_FLIGHT
ACCOUNT_MAX_FAILS = _qst.ACCOUNT_MAX_FAILS
MODEL_MAX_FAILS = _qst.MODEL_MAX_FAILS
SKIP_12H_S = _qst.SKIP_12H_S
RATE_LIMIT_DEFAULT_S = _qst.RATE_LIMIT_DEFAULT_S
EXECUTOR_COOLDOWN_S = _qst.EXECUTOR_COOLDOWN_S
LAUNCH_GAP_S = _qs.LAUNCH_GAP_S

STATUS_ACTIVE = store.STATUS_ACTIVE
STATUS_BUSY_PAUSE = store.STATUS_BUSY_PAUSE
STATUS_SKIPPED_12H = store.STATUS_SKIPPED_12H
STATUS_DISABLED = store.STATUS_DISABLED
CATEGORIES = _qst.CATEGORIES
CONTINUE_UNAVAILABLE_TEXT = _qs.CONTINUE_UNAVAILABLE_TEXT

AdmissionSnapshot = _qa.AdmissionSnapshot
AdmissionPoll = _qa.AdmissionPoll
rank_key = _qs.rank_key
resume_prepared = _qs.resume_prepared
release_run = _qst.release_run
is_pending = _qst.is_pending
cancel = _qst.cancel
_candidates = _qs.candidates_only


def _cli_backends() -> list:
    return _qa.cli_backends()


def _pool_entries(backend, *, include_disabled: bool = False) -> list:
    return _qa.pool_entries(backend, include_disabled=include_disabled)


def _credential_ok(backend: str, entry: dict) -> bool:
    return _default_credential_ok(backend, entry)


def _admission(backend: str, account_entry: dict, backend_denial: str | None) -> str | None:
    return _qa.check_admission(backend, account_entry, backend_denial, cred_check=_credential_ok)


def capture_admission() -> AdmissionSnapshot:
    return _qa.capture_admission(
        get_backends=_cli_backends,
        get_entries=_pool_entries,
        check_entry=_admission,
        now=time.time(),
    )


def poll_slot(run_id: str, snapshot: AdmissionSnapshot, excluded: set,
              excluded_backends: frozenset[str], *,
              preferred_account: tuple[str, str] | None = None) -> dict | None:
    return _qs.poll_slot(
        run_id, snapshot, excluded, excluded_backends,
        preferred_account=preferred_account, now=time.time(),
    )


def defer_slot(run_id: str, delay: float, *, pinned_backend=None, pinned_account=None,
               excluded_accounts=None, excluded_backends=()) -> None:
    _qs.defer_slot(
        run_id, delay, pinned_backend=pinned_backend, pinned_account=pinned_account,
        excluded_accounts=excluded_accounts, excluded_backends=excluded_backends, now=time.time(),
    )


def repick_slot(
    run_id: str,
    *,
    excluded_accounts=None,
    excluded_backends=(),
    acquire_if_absent: bool = False,
    pinned_backend: str | None = None,
    pinned_account: str | None = None,
    preferred_account: tuple[str, str] | None = None,
    model_override: str | None = None,
    poll: AdmissionPoll | None = None,
    prepared_backends: set[str] | None = None,
) -> dict:
    return _qs.repick_slot(
        run_id,
        excluded_accounts=excluded_accounts,
        excluded_backends=excluded_backends,
        acquire_if_absent=acquire_if_absent,
        pinned_backend=pinned_backend,
        pinned_account=pinned_account,
        preferred_account=preferred_account,
        model_override=model_override,
        poll=poll,
        prepared_backends=prepared_backends,
        capture_fn=capture_admission,
        now_fn=time.time,
        monotonic_fn=time.monotonic,
    )


def set_config(patch: dict) -> dict:
    return _qst.set_config(patch, get_backends=_cli_backends)


def record_outcome(
    backend,
    account,
    *,
    category: str,
    model: str | None = None,
    retry_after_s: float | None = None,
    reset_at: float | None = None,
    reason: str = "",
    model_scoped: bool = False,
    auth_invalid: bool = False,
    backend_wide: bool = False,
) -> dict:
    return _qst.record_outcome(
        backend, account,
        category=category, model=model, retry_after_s=retry_after_s,
        reset_at=reset_at, reason=reason, model_scoped=model_scoped,
        auth_invalid=auth_invalid, backend_wide=backend_wide, now_fn=time.time,
    )


def account_skip_state(backend, account) -> dict:
    return _qst.account_skip_state(backend, account, now_fn=time.time)


def model_cooldowns(backend, account) -> tuple[dict[str, float], dict[str, float]]:
    return _qst.model_cooldowns(backend, account, now_fn=time.time)


def skipped_models(backend, account) -> dict:
    return _qst.skipped_models(backend, account, now_fn=time.time)


def reset_account(backend, account) -> dict:
    return _qst.reset_account(backend, account, now_fn=time.time)


def snapshot() -> dict:
    admission = capture_admission()
    with db.transaction() as conn:
        store.reap_dead(conn, admission.stale_waiters)
        return _qst.build_snapshot(conn, admission, now=time.time(), get_backends=_cli_backends)


def admit_in_transaction(conn, admission: AdmissionSnapshot, run_id: str, *,
                         pinned_backend=None, pinned_account=None, model_override=None) -> dict:
    return _qs.admit_in_transaction(
        conn, admission, run_id,
        pinned_backend=pinned_backend, pinned_account=pinned_account, model_override=model_override,
        now=time.time(), get_backends=_cli_backends,
    )
