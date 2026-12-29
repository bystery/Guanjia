# -*- coding: utf-8 -*-
"""Candidate ranking, pending reservation simulation, and slot claim transactions."""
from __future__ import annotations

import math
import os
import time

from . import db
from . import queue_admission as admission_mod
from . import queue_store as store
from .process_identity import create_time, is_alive
from .runtime_config import panel_url

LAUNCH_GAP_S = 1.5
CONTINUE_UNAVAILABLE_TEXT = "原续聊账号当前不可用（冷却/跳过中），请新开非续聊任务由队列重新分配"


def rank_key(candidate, counts: dict, in_flight: dict, capacity: dict) -> tuple:
    """Shared fairness ranking key for both live dispatch and simulated reservations."""
    (backend, account), state, _ = candidate
    return (
        in_flight[backend] / capacity[backend],
        counts.get((backend, account), 0),
        state["lastLaunchAt"],
        backend,
        account,
    )


def collect_candidates(conn, admission: admission_mod.AdmissionSnapshot, now: float, counts: dict, excluded: set, *,
                       backend_filter: str | None = None,
                       account_filter: str | None = None,
                       excluded_backends: frozenset[str] = frozenset(),
                       preferred_account: tuple[str, str] | None = None,
                       model_override: str | None = None):
    cfg = store.read_config(conn)
    global_full = sum(counts.values()) >= store.max_concurrency(cfg)
    norm_override = admission_mod.contract.normalize_model_id(model_override) if model_override else None

    candidates = []
    in_flight = {}
    capacity = {}
    busy_untils = []
    capacity_blocked = False
    exec_cooldowns = admission_mod.executor_cooldowns(conn, now)
    backends = (backend_filter,) if backend_filter else admission.accounts
    for backend in backends:
        if backend in excluded_backends or backend in admission.disabled_backends:
            continue
        exec_until = store.as_float((exec_cooldowns.get(backend) or {}).get("until"))
        limit = store.scaffold_row(cfg, backend)["maxAccountInFlight"]
        capacity[backend] = 0
        in_flight[backend] = 0
        for account, (enabled, denial) in admission.accounts[backend].items():
            if account_filter is not None and account != account_filter:
                continue
            key = (backend, account)
            if key in excluded:
                continue
            state = store.normalize_state(store.account_state(conn, backend, account), now)
            acct_models = (norm_override,) if norm_override else admission_mod.models_for_account(admission, backend, account)
            if not enabled or denial or admission_mod.cooldown_refusal(state, acct_models, now):
                continue
            busy_until = max(admission_mod.effective_busy_until(state, acct_models, now), exec_until)
            if busy_until <= now:
                capacity[backend] += limit
                in_flight[backend] += counts.get(key, 0)
            gap_ready = 0.0 if key == preferred_account else (
                state["lastLaunchAt"] + LAUNCH_GAP_S if state["lastLaunchAt"] else 0
            )
            ready = max(busy_until, gap_ready)
            if ready > now:
                busy_untils.append(ready)
                continue
            free = limit - counts.get(key, 0)
            if global_full or free <= 0:
                capacity_blocked = True
                continue
            candidates.append((key, state, free))

    candidates.sort(key=lambda candidate: rank_key(candidate, counts, in_flight, capacity))
    return candidates, min(busy_untils, default=None), capacity_blocked, in_flight, capacity


def candidates_only(conn, admission: admission_mod.AdmissionSnapshot, now: float, counts: dict, excluded: set, *,
                    backend_filter: str | None = None,
                    account_filter: str | None = None,
                    excluded_backends: frozenset[str] = frozenset(),
                    preferred_account: tuple[str, str] | None = None,
                    model_override: str | None = None) -> tuple[list, float | None, bool]:
    candidates, wait_until, capacity_blocked, _, _ = collect_candidates(
        conn, admission, now, counts, excluded,
        backend_filter=backend_filter,
        account_filter=account_filter,
        excluded_backends=excluded_backends,
        preferred_account=preferred_account,
        model_override=model_override,
    )
    return candidates, wait_until, capacity_blocked


def pick_candidate(entry, candidates, reserved, *, preferred_account: tuple[str, str] | None = None):
    backend, account = entry["pinned_backend"], entry["pinned_account"]
    eligible = [
        candidate for candidate in candidates
        if (backend is None or candidate[0][0] == backend)
        and (account is None or candidate[0][1] == account)
        and candidate[2] > reserved.get(candidate[0], 0)
    ]
    if preferred_account is not None and account is None:
        for candidate in eligible:
            if candidate[0] == preferred_account:
                return candidate
    return eligible[0] if eligible else None


def pick_dynamic(entry, candidates, reserved, sim_counts, sim_in_flight, capacity):
    backend, account = entry["pinned_backend"], entry["pinned_account"]
    excl_accounts, excl_backends = store.decode_exclusions(entry["excluded_json"])
    eligible = [
        candidate for candidate in candidates
        if (backend is None or candidate[0][0] == backend)
        and (account is None or candidate[0][1] == account)
        and candidate[0] not in excl_accounts
        and candidate[0][0] not in excl_backends
        and candidate[2] > reserved.get(candidate[0], 0)
    ]
    if not eligible:
        return None
    return min(eligible, key=lambda candidate: rank_key(candidate, sim_counts, sim_in_flight, capacity))


def pinned_continue_issue(conn, admission: admission_mod.AdmissionSnapshot, backend, account, now: float) -> str | None:
    astate = store.normalize_state(store.account_state(conn, backend, account), now)
    if store.status_of(astate, now) == store.STATUS_SKIPPED_12H:
        return CONTINUE_UNAVAILABLE_TEXT
    entry = admission.accounts[backend].get(account)
    if entry is None or not entry[0] or backend in admission.disabled_backends:
        return CONTINUE_UNAVAILABLE_TEXT
    return entry[1] or admission_mod.cooldown_refusal(astate, admission_mod.models_for_account(admission, backend, account), now)


def launch_decision(backend, account, planned) -> dict:
    return {"state": "launch", "backend": backend, "account": account, "plannedLaunchAt": planned}


def repick_evicted(diagnostics: list[dict] | None = None) -> dict:
    summary = ""
    if diagnostics:
        parts = [
            f"{d['backend']}/{d['account']}:{d['reason']}" if "account" in d else f"{d['backend']}:{d['reason']}"
            for d in diagnostics[:5]
        ]
        summary = "（" + "；".join(parts) + ("…" if len(diagnostics) > 5 else "") + "）"
    return {
        "state": "evicted",
        "error_code": "E_NO_AVAILABLE_ACCOUNT",
        "error": f"没有可承接的账号（候选均被排除或不可用）{summary}",
        **({"diagnostics": diagnostics} if diagnostics else {}),
    }


def rejection_diagnostics(
    conn,
    admission: admission_mod.AdmissionSnapshot,
    now: float,
    excluded: set,
    excluded_backends: frozenset[str],
    *,
    backend_filter: str | None = None,
    account_filter: str | None = None,
) -> list[dict]:
    diagnostics = []
    backends = (backend_filter,) if backend_filter else sorted(admission.accounts)
    for backend in backends:
        if backend not in admission.accounts:
            continue
        if backend in excluded_backends:
            diagnostics.append({"backend": backend, "reason": "本轮执行者已拒绝"})
            continue
        if backend in admission.disabled_backends:
            diagnostics.append({"backend": backend, "reason": "执行者已在面板全局关闭"})
            continue
        entries = admission.accounts[backend]
        if not entries:
            diagnostics.append({"backend": backend, "reason": "无已配置账号"})
            continue
        for account, (enabled, denial) in entries.items():
            if account_filter is not None and account != account_filter:
                continue
            if not enabled:
                reason = "账号已停用"
            elif (backend, account) in excluded:
                reason = "本轮尝试中已排除"
            elif denial:
                reason = denial
            else:
                astate = store.normalize_state(store.account_state(conn, backend, account), now)
                reason = (admission_mod.cooldown_refusal(astate, admission_mod.models_for_account(admission, backend, account), now)
                          or "当前无可用配额/容量")
            diagnostics.append({"backend": backend, "account": account, "reason": reason})
    return diagnostics[:20]


def check_pinned_eviction(conn, admission: admission_mod.AdmissionSnapshot, entry, now: float) -> dict | None:
    backend, account = entry["pinned_backend"], entry["pinned_account"]
    if backend and account:
        issue = pinned_continue_issue(conn, admission, backend, account, now)
        if issue is not None:
            return {"state": "evicted", "error_code": "E_CONTINUE_ACCOUNT_UNAVAILABLE", "error": issue}
    return None


def simulate_reservations(earlier: list, earlier_candidates: list, counts: dict,
                          sim_in_flight: dict, sim_capacity: dict, global_free: int) -> tuple[dict, int]:
    """Pure simulation of slot reservations claimed by waiters ahead of this entry."""
    reserved: dict = {}
    sim_counts = dict(counts)
    in_flight = dict(sim_in_flight)
    reserved_total = 0
    for waiter in earlier:
        if reserved_total >= global_free:
            break
        hit = pick_dynamic(waiter, earlier_candidates, reserved, sim_counts, in_flight, sim_capacity)
        if hit is not None:
            key = hit[0]
            reserved[key] = reserved.get(key, 0) + 1
            sim_counts[key] = sim_counts.get(key, 0) + 1
            in_flight[key[0]] = in_flight.get(key[0], 0) + 1
            reserved_total += 1
    return reserved, reserved_total


def compute_wait_decision(candidates: list, wait_until: float | None, capacity_blocked: bool,
                          ready_at: float, now: float, position: int) -> dict | None:
    """Pure wait-time calculation when no slot can be claimed immediately."""
    if not (candidates or wait_until is not None or capacity_blocked):
        return None
    if candidates or capacity_blocked:
        effective_wait = ready_at if ready_at > now else None
    else:
        effective_wait = max(ready_at, wait_until) if ready_at > now else wait_until
    return {"state": "queued", "position": position, "waitUntil": effective_wait}


def pending_decision(conn, admission: admission_mod.AdmissionSnapshot, entry, now: float, excluded: set,
                     excluded_backends: frozenset[str], *,
                     preferred_account: tuple[str, str] | None = None,
                     model_override: str | None = None) -> dict:
    if evicted := check_pinned_eviction(conn, admission, entry, now):
        return evicted
    backend, account = entry["pinned_backend"], entry["pinned_account"]
    earlier = store.pending_before(conn, entry, now)
    counts = store.slot_counts(conn)
    candidates, wait_until, capacity_blocked, in_flight, capacity = collect_candidates(
        conn, admission, now, counts, excluded, excluded_backends=excluded_backends,
        preferred_account=preferred_account, model_override=model_override,
    )
    if earlier and (excluded or excluded_backends or preferred_account is not None):
        earlier_candidates, _, _, sim_in_flight, sim_capacity = collect_candidates(
            conn, admission, now, counts, set(),
        )
    else:
        earlier_candidates, sim_in_flight, sim_capacity = candidates, in_flight, capacity
    global_free = max(0, store.max_concurrency(store.read_config(conn)) - sum(counts.values()))
    reserved, reserved_total = simulate_reservations(
        earlier, earlier_candidates, counts, sim_in_flight, sim_capacity, global_free,
    )
    ready_at = entry["ready_at"]
    hit = (pick_candidate(entry, candidates, reserved, preferred_account=preferred_account)
           if ready_at <= now and reserved_total < global_free else None)
    if hit is not None:
        return launch_decision(*hit[0], now)
    if backend is not None:
        candidates, wait_until, capacity_blocked = candidates_only(
            conn, admission, now, counts, excluded, backend_filter=backend, account_filter=account,
            excluded_backends=excluded_backends, model_override=model_override,
        )
    if queued := compute_wait_decision(candidates, wait_until, capacity_blocked, ready_at, now, len(earlier)):
        return queued
    return repick_evicted(rejection_diagnostics(
        conn, admission, now, excluded, excluded_backends,
        backend_filter=backend, account_filter=account,
    ))


def has_dead_active_slot(conn) -> bool:
    rows = conn.execute(
        """SELECT a.runner_pid, a.runner_create_time, (r.finished_at IS NOT NULL) AS finished
           FROM active_slots a
           LEFT JOIN runs r ON r.run_id = a.run_id"""
    ).fetchall()
    for pid, created, finished in rows:
        if finished:
            return True
        if pid and pid > 0 and not is_alive(pid, created):
            return True
    return False


def poll_slot(run_id: str, snapshot: admission_mod.AdmissionSnapshot, excluded: set,
              excluded_backends: frozenset[str], *,
              preferred_account: tuple[str, str] | None = None,
              model_override: str | None = None,
              now: float | None = None) -> dict | None:
    """Return a blocked pending decision using SQLite and the last external observation."""
    now = time.time() if now is None else now
    with db.connect() as conn:
        conn.execute("BEGIN")
        if snapshot.pool_fingerprint is not None and admission_mod.pool_fingerprint(conn) != snapshot.pool_fingerprint:
            return None
        if has_dead_active_slot(conn):
            return None
        entry = store.pending_entry(conn, run_id)
        if entry is None or entry["runner_pid"] != os.getpid():
            return None
        decision = pending_decision(
            conn, snapshot, entry, now, excluded, excluded_backends,
            preferred_account=preferred_account, model_override=model_override,
        )
    return decision if decision["state"] == "queued" else None


def defer_slot(run_id: str, delay: float, *, pinned_backend=None, pinned_account=None,
               excluded_accounts=None, excluded_backends=(), now: float | None = None) -> None:
    """Yield the active slot and queue this run for a retry after the provider's delay."""
    pid = os.getpid()
    created = create_time(pid)
    with db.transaction() as conn:
        moment = time.time() if now is None else now
        store.remove_slot(conn, run_id)
        store.enqueue(conn, run_id, moment, pinned_backend, pinned_account, pid=pid, created=created,
                      ready_at=moment + delay, excluded_accounts=excluded_accounts,
                      excluded_backends=excluded_backends)


def resume_prepared(run_id: str) -> None:
    with db.transaction() as conn:
        store.set_ready_at(conn, run_id, 0)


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
    poll: admission_mod.AdmissionPoll | None = None,
    prepared_backends: set[str] | None = None,
    capture_fn=admission_mod.capture_admission,
    now_fn=time.time,
    monotonic_fn=time.monotonic,
) -> dict:
    """Revalidate environment before claiming capacity or refreshing orphan evidence."""
    pid = os.getpid()
    excluded = {(admission_mod.require_backend(backend), store.require_str(account, "account"))
                for backend, account in excluded_accounts or ()}
    blocked_backends = frozenset(admission_mod.require_backend(backend) for backend in excluded_backends)
    backend_only = admission_mod.require_backend(pinned_backend) if pinned_backend else None
    preferred = (admission_mod.require_backend(preferred_account[0]), store.require_str(preferred_account[1], "account")) \
        if preferred_account else None
    if poll is not None and poll.snapshot is not None and monotonic_fn() < poll.refresh_at:
        if decision := poll_slot(run_id, poll.snapshot, excluded, blocked_backends,
                                 preferred_account=preferred, model_override=model_override, now=now_fn()):
            return decision
    created = create_time(pid)
    admission = capture_fn()
    if poll is not None:
        poll.snapshot = admission
        poll.refresh_at = monotonic_fn() + admission_mod.ADMISSION_REFRESH_S
    with db.transaction() as conn:
        now = now_fn()
        store.reap_dead(conn, admission.stale_waiters)
        run_row = conn.execute(
            "SELECT finished_at, cancel_state FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if run_row is not None and (run_row["finished_at"] is not None or run_row["cancel_state"] != ""):
            store.remove_slot(conn, run_id)
            store.remove_pending(conn, run_id)
            return {"state": "cancelled"}
        if store.active_slot(conn, run_id) is not None:
            counts = store.slot_counts(conn, excluding=run_id)
            candidates, wait_until, capacity_blocked = candidates_only(
                conn, admission, now, counts, excluded, backend_filter=backend_only, account_filter=pinned_account,
                excluded_backends=blocked_backends, preferred_account=preferred, model_override=model_override,
            )
            if candidates:
                hit = (next((c for c in candidates if c[0] == preferred), candidates[0])
                       if preferred is not None and pinned_account is None else candidates[0])
                backend, account = hit[0]
                if prepared_backends is not None and backend not in prepared_backends:
                    store.remove_slot(conn, run_id)
                    store.enqueue(conn, run_id, now, backend_only, pinned_account,
                                  pid=pid, created=created, ready_at=math.inf,
                                  excluded_accounts=excluded, excluded_backends=blocked_backends)
                    return {"state": "prepare", "backend": backend}
                store.reserve_launch(conn, backend, account, now)
                store.transfer_slot(conn, run_id, backend, account, now)
                return launch_decision(backend, account, now)
            store.remove_slot(conn, run_id)
            if wait_until is not None or capacity_blocked:
                store.enqueue(conn, run_id, now, backend_only, pinned_account, pid=pid, created=created,
                              excluded_accounts=excluded, excluded_backends=blocked_backends)
                return {"state": "queued", "position": store.pending_position(conn, store.pending_entry(conn, run_id)),
                        "waitUntil": None if capacity_blocked else wait_until}
            return repick_evicted(rejection_diagnostics(
                conn, admission, now, excluded, blocked_backends,
                backend_filter=backend_only, account_filter=pinned_account,
            ))

        entry = store.pending_entry(conn, run_id)
        if entry is None:
            if not acquire_if_absent:
                return {"state": "absent"}
            store.enqueue(conn, run_id, now, backend_only, pinned_account, pid=pid, created=created,
                          excluded_accounts=excluded, excluded_backends=blocked_backends)
            entry = store.pending_entry(conn, run_id)
        else:
            store.set_excluded(conn, run_id, excluded, blocked_backends)
        store.register_waiter(conn, run_id, pid, created)
        decision = pending_decision(
            conn, admission, entry, now, excluded, blocked_backends,
            preferred_account=preferred, model_override=model_override,
        )
        if decision["state"] == "launch" and prepared_backends is not None:
            backend = decision["backend"]
            if backend not in prepared_backends:
                store.set_ready_at(conn, run_id, math.inf)
                return {"state": "prepare", "backend": backend}
        if decision["state"] != "queued":
            store.remove_pending(conn, run_id)
        if decision["state"] == "launch":
            backend, account = decision["backend"], decision["account"]
            store.reserve_launch(conn, backend, account, now)
            store.add_slot(conn, run_id, backend, account, pid, created, now, now)
        return decision


def admit_in_transaction(conn, admission: admission_mod.AdmissionSnapshot, run_id: str, *,
                         pinned_backend=None, pinned_account=None, model_override=None,
                         now: float | None = None, get_backends=admission_mod.cli_backends) -> dict:
    now = time.time() if now is None else now
    store.reap_dead(conn, admission.stale_waiters)
    if store.active_slot(conn, run_id) is not None:
        return {
            "accepted": False,
            "error_code": "E_DUPLICATE_REQUEST",
            "error": "该 runId 已在统一队列执行中，拒绝重复入队",
        }
    entry = store.pending_entry(conn, run_id)
    if entry is not None:
        return {"accepted": True, "queued": True, "position": store.pending_position(conn, entry)}
    pinned_b = pinned_backend.strip() if isinstance(pinned_backend, str) and pinned_backend.strip() else None
    pinned_a = pinned_account.strip() if isinstance(pinned_account, str) and pinned_account.strip() else None
    backends = get_backends()
    if pinned_a:
        if not (pinned_b and pinned_b in backends):
            return {
                "accepted": False,
                "error_code": "E_CONTINUE_ACCOUNT_UNAVAILABLE",
                "error": CONTINUE_UNAVAILABLE_TEXT,
            }
        issue = pinned_continue_issue(conn, admission, pinned_b, pinned_a, now)
        if issue is not None:
            return {
                "accepted": False,
                "error_code": "E_CONTINUE_ACCOUNT_UNAVAILABLE",
                "error": issue,
            }
    elif pinned_b:
        if pinned_b not in backends:
            return {
                "accepted": False,
                "error_code": "E_UNKNOWN_BACKEND",
                "error": f"未知或不支持队列调度的执行者: {pinned_b}",
            }
    avail = admission_mod.pool_availability(
        conn, admission, now=now, backend_filter=pinned_b, model_override=model_override
    )
    if avail["serviceable"] == 0 and avail["busyEarliest"] is None:
        _, detail = admission_mod.availability_reason(avail)
        return {
            "accepted": False,
            "error_code": "E_QUEUE_ZERO_ACCOUNTS",
            "error": f"统一队列无可用账号：{detail}。请打开面板 {panel_url()} 完成配置后再派工",
            **({"diagnostics": avail["diagnostics"]} if avail.get("diagnostics") else {}),
        }
    store.enqueue(conn, run_id, now, pinned_b, pinned_a)
    return {"accepted": True, "queued": True,
            "position": store.pending_position(conn, store.pending_entry(conn, run_id))}
