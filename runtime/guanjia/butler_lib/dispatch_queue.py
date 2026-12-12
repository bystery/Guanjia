# -*- coding: utf-8 -*-
"""Unified two-tier dispatch queue kernel backed by SQLite (``queue_store``).

Environment checks are collected before the transaction. Candidate selection and
capacity are resolved against current SQLite state when the queue is written.
"""
from __future__ import annotations

import math
import os
import random
import time
from dataclasses import dataclass, field

from . import catalog, db, executor_policy, session_access
from .accounts import credential_ok
from .backends import REGISTRY, account_pool, backend_name, get_backend
from . import dispatch_contract as contract
from . import queue_store as store
from .executor_contract import ALL_CATEGORIES, valid_reset_epoch
from .runtime_config import panel_url
from .process_identity import create_time, is_alive, matches_creation, system_pids

DIRECT_WEB_BACKENDS = frozenset({"deepseek_web", "gemini_web"})
ORPHAN_PENDING_S = 60.0
ADMISSION_REFRESH_S = 20.0

DEFAULT_MAX_CONCURRENCY = store.DEFAULT_MAX_CONCURRENCY
DEFAULT_MAX_ACCOUNT_IN_FLIGHT = store.DEFAULT_MAX_ACCOUNT_IN_FLIGHT
ACCOUNT_MAX_FAILS = 2
MODEL_MAX_FAILS = 2
SKIP_12H_S = 12 * 3600.0
RATE_LIMIT_DEFAULT_S = 45.0
EXECUTOR_COOLDOWN_S = 90.0
LAUNCH_GAP_S = 1.5
_EXECUTOR_COOLDOWN_KV = "queue.executor_cooldowns"

STATUS_ACTIVE = store.STATUS_ACTIVE
STATUS_BUSY_PAUSE = store.STATUS_BUSY_PAUSE
STATUS_SKIPPED_12H = store.STATUS_SKIPPED_12H
STATUS_DISABLED = store.STATUS_DISABLED
CATEGORIES = ALL_CATEGORIES
CONTINUE_UNAVAILABLE_TEXT = "原续聊账号当前不可用（冷却/跳过中），请新开非续聊任务由队列重新分配"


def _config_view(config: dict) -> dict:
    return {
        "maxConcurrency": store.max_concurrency(config),
        "scaffolds": {backend: store.scaffold_row(config, backend) for backend in _cli_backends()},
    }


def _cli_backends() -> list:
    return sorted({
        name
        for name, adapter in REGISTRY.items()
        if not adapter.reply_only and name not in DIRECT_WEB_BACKENDS
    })


def _require_backend(value) -> str:
    backend = backend_name(value)
    if backend is None:
        raise ValueError(f"未知执行者: {value!r}")
    return backend


def _pool(backend, *, include_disabled: bool = False) -> list:
    return account_pool(backend, include_disabled=include_disabled)


def _pool_entries(backend, *, include_disabled: bool = False) -> list:
    out = []
    for entry in _pool(backend, include_disabled=include_disabled):
        if not isinstance(entry, dict):
            continue
        account = entry.get("account")
        if not isinstance(account, str) or not account.strip():
            continue
        out.append(entry)
    return out


def _credential_ok(backend: str, entry: dict) -> bool:
    return credential_ok(backend, entry)


def _admission(backend: str, account_entry: dict, backend_denial: str | None) -> str | None:
    if account_entry.get("enabled") is False:
        return "账号已停用"
    if backend_denial:
        return backend_denial
    if not _credential_ok(backend, account_entry):
        return "凭据缺失（未登录或隔离档案不存在）"
    return None


def _backend_denial(backend: str, policy: dict) -> str | None:
    denial = session_access.denial(backend)
    if denial is not None:
        return f"该执行者已在管家面板全局关闭（{denial}）"
    policy_denial = executor_policy.denies(policy, policy.get("defaultModel"))
    if policy_denial == "E_EXECUTOR_DISABLED":
        return "执行者策略已停用"
    if policy_denial == "E_MODEL_NOT_ALLOWED":
        return "执行者策略没有允许的模型" if not policy.get("allowedModels") else "执行者策略禁止默认模型"
    availability = get_backend(backend).availability()
    if not availability["available"]:
        return f"执行者环境不可用（{availability['reason']}）"
    return None


@dataclass(frozen=True)
class AdmissionSnapshot:
    accounts: dict
    models: dict
    disabled_backends: frozenset[str]
    stale_waiters: tuple
    account_models: dict = field(default_factory=dict)
    pool_fingerprint: tuple | None = None


@dataclass
class AdmissionPoll:
    snapshot: AdmissionSnapshot | None = None
    refresh_at: float = 0


def _models_for_account(admission: AdmissionSnapshot, backend: str, account: str) -> tuple:
    return admission.account_models.get((backend, account)) or admission.models.get(backend, ())


def _pool_fingerprint(conn) -> tuple:
    rows = conn.execute(
        "SELECT backend, account, enabled FROM account_pools ORDER BY backend ASC, account ASC"
    ).fetchall()
    return tuple((row["backend"], row["account"], row["enabled"]) for row in rows)


def capture_admission() -> AdmissionSnapshot:
    """Read policy, external availability, credentials and process identity before the write transaction."""
    accounts, models, account_models, disabled = {}, {}, {}, set()
    for backend in _cli_backends():
        policy = executor_policy.read(backend)
        if session_access.denial(backend) is not None:
            disabled.add(backend)
        configured = executor_policy.configured_models(policy)
        candidate_models = configured or catalog.dispatch_models(backend, policy, cache_only=True)
        models[backend] = tuple(contract.normalize_model_id(model) for model in candidate_models)
        entries = _pool_entries(backend, include_disabled=True)
        denial = _backend_denial(backend, policy) if any(entry.get("enabled") is not False for entry in entries) else None
        accounts[backend] = {
            entry["account"]: (entry.get("enabled") is not False, _admission(backend, entry, denial))
            for entry in entries
        }
        if not configured:
            for entry in entries:
                if entry.get("enabled") is False:
                    continue
                acct_models = catalog.dispatch_models(backend, policy, account=entry["account"], cache_only=True)
                if acct_models:
                    account_models[(backend, entry["account"])] = tuple(
                        contract.normalize_model_id(model) for model in acct_models
                    )
    with db.connect() as conn:
        fingerprint = _pool_fingerprint(conn)
    return AdmissionSnapshot(accounts, models, frozenset(disabled), _stale_waiters(), account_models, fingerprint)


def _stale_waiters() -> tuple:
    with db.connect() as conn:
        waiting = store.waiter_identities(conn, time.time() - ORPHAN_PENDING_S)
    pids = system_pids() if any(not row[5] and row[2] and row[2] > 0 for row in waiting) else None
    alive = {}
    stale = []
    for row in waiting:
        _, _, pid, created, _, finished = row
        if finished or not pid or pid <= 0:
            stale.append(tuple(row[:5]))
            continue
        identity = (pid, created)
        if identity not in alive:
            if pids is None and os.name != "nt":
                alive[identity] = is_alive(pid, created)
            else:
                alive[identity] = (pids is None or pid in pids) and matches_creation(pid, created)
        if not alive[identity]:
            stale.append(tuple(row[:5]))
    return tuple(stale)


def _cooldown_refusal(astate: dict, ordered: tuple, now: float) -> str | None:
    if store.as_float(astate.get("skippedUntil")) > now:
        return f"账号处于 12 小时跳过中（{astate.get('skipReason') or '跳过'}）"
    if ordered:
        skips = astate.get("modelSkippedUntil") or {}
        if not any(store.as_float(skips.get(model)) <= now for model in ordered):
            return "全部已配模型仍在冷却"
    return None


def _model_busy_until(astate: dict, ordered: tuple, now: float) -> float | None:
    """When all non-skipped models are temporarily rate-limited, return the earliest recovery epoch."""
    if not ordered:
        return None
    skips = astate.get("modelSkippedUntil") or {}
    busies = astate.get("modelBusyUntil") or {}
    non_skipped = [model for model in ordered if store.as_float(skips.get(model)) <= now]
    if not non_skipped:
        return None
    if any(store.as_float(busies.get(model)) <= now for model in non_skipped):
        return None
    return min(store.as_float(busies.get(model)) for model in non_skipped)


def _effective_busy_until(astate: dict, ordered: tuple, now: float) -> float:
    return max(store.as_float(astate.get("busyUntil")), _model_busy_until(astate, ordered, now) or 0.0)


def _executor_cooldowns(conn, now: float) -> dict[str, dict]:
    raw = db.read_kv_object(conn, _EXECUTOR_COOLDOWN_KV)
    cooldowns = {}
    for backend, info in raw.items():
        if not isinstance(backend, str) or not isinstance(info, dict):
            raise ValueError(f"{_EXECUTOR_COOLDOWN_KV} contains an invalid backend entry")
        if store.as_float(info.get("until")) > now:
            cooldowns[backend] = dict(info)
    return cooldowns


def _save_executor_cooldowns(conn, cooldowns: dict[str, dict]) -> None:
    db.write_kv(conn, _EXECUTOR_COOLDOWN_KV, cooldowns)


def _pool_availability(conn, admission: AdmissionSnapshot, *, now: float | None = None,
                       backend_filter: str | None = None) -> dict:
    now = time.time() if now is None else now
    # 可用账号口径：enabled 且无 denial（准入拒绝）且无 12h skip 且无全模型硬冷却
    # 且无短喘息冷却（含全模型临时限流）。全部来自 account_states 的惰性读取。
    enabled = serviceable = busy = denied = 0
    refusals = set()
    diagnostics = []
    busy_earliest = None
    exec_cooldowns = _executor_cooldowns(conn, now)
    backends = [backend_filter] if backend_filter else sorted(admission.accounts)
    for backend in backends:
        exec_until = store.as_float((exec_cooldowns.get(backend) or {}).get("until"))
        entries = admission.accounts.get(backend) or {}
        if not entries:
            diagnostics.append({
                "backend": backend,
                "reason": "执行者已在面板全局关闭" if backend in admission.disabled_backends else "无已配置账号",
            })
            continue
        for account, (is_enabled, refusal) in entries.items():
            if not is_enabled:
                diagnostics.append({"backend": backend, "account": account, "reason": "账号已停用"})
                continue
            if backend in admission.disabled_backends:
                denied += 1
                diagnostics.append({"backend": backend, "account": account, "reason": "执行者已在面板全局关闭"})
                continue
            enabled += 1
            astate = store.normalize_state(store.account_state(conn, backend, account), now)
            acct_models = _models_for_account(admission, backend, account)
            if refusal := refusal or _cooldown_refusal(astate, acct_models, now):
                refusals.add(refusal)
                diagnostics.append({"backend": backend, "account": account, "reason": refusal})
                continue
            until = max(_effective_busy_until(astate, acct_models, now), exec_until)
            if until > now:
                busy += 1
                busy_earliest = until if busy_earliest is None else min(busy_earliest, until)
            else:
                serviceable += 1
    return {
        "enabled": enabled,
        "serviceable": serviceable,
        "busyAccounts": busy,
        "refusals": sorted(refusals),
        "diagnostics": diagnostics[:20],
        "deniedAccounts": denied,
        "busyEarliest": busy_earliest,
    }


def _availability_reason(avail: dict) -> tuple[bool, str | None]:
    if avail["enabled"] == 0:
        return False, (
            f"管家面板全局配置未启用任何执行者（请打开 {panel_url()} 勾选）"
            if avail["deniedAccounts"]
            else "没有任何启用的 CLI 账号（请打开管家设置面板完成账号登录）"
        )
    if avail["serviceable"] == 0 and avail["busyEarliest"] is None:
        return False, "；".join(avail["refusals"])
    if avail["serviceable"] == 0:
        return False, f"全部 CLI 账号均在短喘息中，预计 {_format_epoch(avail['busyEarliest'])} 恢复"
    return True, None


def _collect_candidates(conn, admission: AdmissionSnapshot, now: float, counts: dict, excluded: set, *,
                        backend_filter: str | None = None,
                        account_filter: str | None = None,
                        excluded_backends: frozenset[str] = frozenset(),
                        preferred_account: tuple[str, str] | None = None):
    cfg = store.read_config(conn)
    global_full = sum(counts.values()) >= store.max_concurrency(cfg)

    candidates = []
    in_flight = {}
    capacity = {}
    busy_untils = []
    capacity_blocked = False
    exec_cooldowns = _executor_cooldowns(conn, now)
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
            acct_models = _models_for_account(admission, backend, account)
            if not enabled or denial or _cooldown_refusal(state, acct_models, now):
                continue
            busy_until = max(_effective_busy_until(state, acct_models, now), exec_until)
            # 负载比分子与分母采用同口径：只统计本轮可承接的账号（未排除、未硬跳过、未短喘息）。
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

    def rank(candidate):
        (backend, account), state, _ = candidate
        return (
            in_flight[backend] / capacity[backend],
            counts.get((backend, account), 0),
            state["lastLaunchAt"],
            backend,
            account,
        )

    candidates.sort(key=rank)
    return candidates, min(busy_untils, default=None), capacity_blocked, in_flight, capacity


def _candidates(conn, admission: AdmissionSnapshot, now: float, counts: dict, excluded: set, *,
                backend_filter: str | None = None,
                account_filter: str | None = None,
                excluded_backends: frozenset[str] = frozenset(),
                preferred_account: tuple[str, str] | None = None) -> tuple[list, float | None, bool]:
    candidates, wait_until, capacity_blocked, _, _ = _collect_candidates(
        conn, admission, now, counts, excluded,
        backend_filter=backend_filter,
        account_filter=account_filter,
        excluded_backends=excluded_backends,
        preferred_account=preferred_account,
    )
    return candidates, wait_until, capacity_blocked


def _pick(entry, candidates, reserved, *, preferred_account: tuple[str, str] | None = None):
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


def _pick_dynamic(entry, candidates, reserved, sim_counts, sim_in_flight, capacity):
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
    return min(
        eligible,
        key=lambda candidate: (
            sim_in_flight[candidate[0][0]] / capacity[candidate[0][0]],
            sim_counts.get(candidate[0], 0),
            candidate[1]["lastLaunchAt"],
            candidate[0][0],
            candidate[0][1],
        ),
    )


def _pinned_continue_issue(conn, admission: AdmissionSnapshot, backend, account, now: float) -> str | None:
    astate = store.normalize_state(store.account_state(conn, backend, account), now)
    if store.status_of(astate, now) == STATUS_SKIPPED_12H:
        return CONTINUE_UNAVAILABLE_TEXT
    entry = admission.accounts[backend].get(account)
    if entry is None or not entry[0] or backend in admission.disabled_backends:
        return CONTINUE_UNAVAILABLE_TEXT
    return entry[1] or _cooldown_refusal(astate, _models_for_account(admission, backend, account), now)


def _launch_decision(backend, account, planned) -> dict:
    return {"state": "launch", "backend": backend, "account": account, "plannedLaunchAt": planned}


def _rejection_diagnostics(
    conn,
    admission: AdmissionSnapshot,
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
                reason = _cooldown_refusal(astate, _models_for_account(admission, backend, account), now) or "当前无可用配额/容量"
            diagnostics.append({"backend": backend, "account": account, "reason": reason})
    return diagnostics[:20]


def _pending_decision(conn, admission: AdmissionSnapshot, entry, now, excluded: set,
                      excluded_backends: frozenset[str], *,
                      preferred_account: tuple[str, str] | None = None) -> dict:
    backend, account = entry["pinned_backend"], entry["pinned_account"]
    if backend and account:
        issue = _pinned_continue_issue(conn, admission, backend, account, now)
        if issue is not None:
            return {"state": "evicted", "error_code": "E_CONTINUE_ACCOUNT_UNAVAILABLE", "error": issue}
    earlier = store.pending_before(conn, entry, now)
    counts = store.slot_counts(conn)
    candidates, wait_until, capacity_blocked, in_flight, capacity = _collect_candidates(
        conn, admission, now, counts, excluded, excluded_backends=excluded_backends,
        preferred_account=preferred_account,
    )
    if earlier and (excluded or excluded_backends or preferred_account is not None):
        earlier_candidates, _, _, sim_in_flight, sim_capacity = _collect_candidates(
            conn, admission, now, counts, set(),
        )
    else:
        earlier_candidates = candidates
        sim_in_flight = dict(in_flight)
        sim_capacity = capacity
    cfg = store.read_config(conn)
    global_free = max(0, store.max_concurrency(cfg) - sum(counts.values()))
    reserved = {}
    sim_counts = dict(counts)
    reserved_total = 0
    for waiter in earlier:
        if reserved_total >= global_free:
            break
        hit = _pick_dynamic(waiter, earlier_candidates, reserved, sim_counts, sim_in_flight, sim_capacity)
        if hit is not None:
            key = hit[0]
            reserved[key] = reserved.get(key, 0) + 1
            sim_counts[key] = sim_counts.get(key, 0) + 1
            sim_in_flight[key[0]] = sim_in_flight.get(key[0], 0) + 1
            reserved_total += 1
    ready_at = entry["ready_at"]
    hit = (_pick(entry, candidates, reserved, preferred_account=preferred_account)
           if ready_at <= now and reserved_total < global_free else None)
    if hit is None:
        if backend is not None:
            candidates, wait_until, capacity_blocked = _candidates(
                conn, admission, now, counts, excluded, backend_filter=backend, account_filter=account,
                excluded_backends=excluded_backends,
            )
        if candidates or wait_until is not None or capacity_blocked:
            # 只要存在空闲或仅受容量/前方排队阻塞的账号，槽位可能随时释放，
            # 不得被池中无关账号的长 busyUntil 拖入 20s 慢睡眠。
            if candidates or capacity_blocked:
                effective_wait = ready_at if ready_at > now else None
            else:
                effective_wait = max(ready_at, wait_until) if ready_at > now else wait_until
            return {"state": "queued", "position": len(earlier), "waitUntil": effective_wait}
        return _repick_evicted(_rejection_diagnostics(
            conn, admission, now, excluded, excluded_backends,
            backend_filter=backend, account_filter=account,
        ))
    return _launch_decision(*hit[0], now)


def _has_dead_active_slot(conn) -> bool:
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


def poll_slot(run_id: str, snapshot: AdmissionSnapshot, excluded: set,
              excluded_backends: frozenset[str], *,
              preferred_account: tuple[str, str] | None = None) -> dict | None:
    """Return a blocked pending decision using SQLite and the last external observation."""
    with db.connect() as conn:
        conn.execute("BEGIN")
        if snapshot.pool_fingerprint is not None and _pool_fingerprint(conn) != snapshot.pool_fingerprint:
            return None
        if _has_dead_active_slot(conn):
            return None
        entry = store.pending_entry(conn, run_id)
        if entry is None or entry["runner_pid"] != os.getpid():
            return None
        decision = _pending_decision(
            conn, snapshot, entry, time.time(), excluded, excluded_backends,
            preferred_account=preferred_account,
        )
    return decision if decision["state"] == "queued" else None


def _repick_evicted(diagnostics: list[dict] | None = None) -> dict:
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


def defer_slot(run_id: str, delay: float, *, pinned_backend=None, pinned_account=None,
               excluded_accounts=None, excluded_backends=()) -> None:
    """Yield the active slot and queue this run for a retry after the provider's delay."""
    pid = os.getpid()
    created = create_time(pid)
    with db.transaction() as conn:
        now = time.time()
        store.remove_slot(conn, run_id)
        store.enqueue(conn, run_id, now, pinned_backend, pinned_account, pid=pid, created=created,
                      ready_at=now + delay, excluded_accounts=excluded_accounts,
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
    poll: AdmissionPoll | None = None,
    prepared_backends: set[str] | None = None,
) -> dict:
    """Revalidate environment before claiming capacity or refreshing orphan evidence."""
    pid = os.getpid()
    excluded = {(_require_backend(backend), store.require_str(account, "account"))
                for backend, account in excluded_accounts or ()}
    blocked_backends = frozenset(_require_backend(backend) for backend in excluded_backends)
    backend_only = _require_backend(pinned_backend) if pinned_backend else None
    preferred = (_require_backend(preferred_account[0]), store.require_str(preferred_account[1], "account")) \
        if preferred_account else None
    if poll is not None and poll.snapshot is not None and time.monotonic() < poll.refresh_at:
        if decision := poll_slot(run_id, poll.snapshot, excluded, blocked_backends, preferred_account=preferred):
            return decision
    created = create_time(pid)
    admission = capture_admission()
    if poll is not None:
        poll.snapshot = admission
        poll.refresh_at = time.monotonic() + ADMISSION_REFRESH_S
    with db.transaction() as conn:
        now = time.time()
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
            candidates, wait_until, capacity_blocked = _candidates(
                conn, admission, now, counts, excluded, backend_filter=backend_only, account_filter=pinned_account,
                excluded_backends=blocked_backends, preferred_account=preferred,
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
                return _launch_decision(backend, account, now)
            store.remove_slot(conn, run_id)
            if wait_until is not None or capacity_blocked:
                store.enqueue(conn, run_id, now, backend_only, pinned_account, pid=pid, created=created,
                              excluded_accounts=excluded, excluded_backends=blocked_backends)
                return {"state": "queued", "position": store.pending_position(conn, store.pending_entry(conn, run_id)),
                        "waitUntil": None if capacity_blocked else wait_until}
            return _repick_evicted(_rejection_diagnostics(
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
        decision = _pending_decision(
            conn, admission, entry, now, excluded, blocked_backends, preferred_account=preferred,
        )
        if decision["state"] == "launch" and prepared_backends is not None:
            backend = decision["backend"]
            if backend not in prepared_backends:
                # An ineligible waiter retains its sequence, and cannot reserve a candidate for another run.
                store.set_ready_at(conn, run_id, math.inf)
                return {"state": "prepare", "backend": backend}
        if decision["state"] != "queued":
            store.remove_pending(conn, run_id)
        if decision["state"] == "launch":
            backend, account = decision["backend"], decision["account"]
            store.reserve_launch(conn, backend, account, now)
            store.add_slot(conn, run_id, backend, account, pid, created, now, now)
        return decision


def set_config(patch: dict) -> dict:
    if not isinstance(patch, dict):
        raise ValueError("config patch 必须是 JSON object")
    max_conc = patch.get("maxConcurrency")
    if max_conc is not None and (type(max_conc) is not int or max_conc < 1):
        raise ValueError("maxConcurrency 必须是 ≥1 的整数")
    scaffolds = patch.get("scaffolds")
    if scaffolds is not None:
        if not isinstance(scaffolds, dict):
            raise ValueError("scaffolds 必须是 object")
        known = set(_cli_backends())
        for backend, row in scaffolds.items():
            if backend not in known:
                raise ValueError(f"未知执行者: {backend}")
            if not isinstance(row, dict):
                raise ValueError(f"scaffolds.{backend} 必须是 object")
            in_flight = row.get("maxAccountInFlight")
            if in_flight is not None and (type(in_flight) is not int or in_flight < 1):
                raise ValueError("maxAccountInFlight 必须是 ≥1 的整数")

    with db.transaction() as conn:
        config = store.read_config(conn)
        if max_conc is not None:
            config["maxConcurrency"] = max_conc
        for backend, row in (scaffolds or {}).items():
            if row.get("maxAccountInFlight") is not None:
                config["scaffolds"][backend] = {"maxAccountInFlight": row["maxAccountInFlight"]}
        store.save_config(conn, config)
        return _config_view(config)


def _account_doc(conn, backend, account, astate: dict, now: float) -> dict:
    failures = astate["failureTimes"]
    model_counts = dict.fromkeys(astate["modelSkippedUntil"], 0)
    model_counts.update({key.removeprefix("model:"): len(times) for key, times in failures.items()
                         if key.startswith("model:")})
    return {
        "backend": backend,
        "account": str(account),
        "status": store.status_of(astate, now),
        "busyUntil": store.as_float(astate.get("busyUntil")),
        "skippedUntil": store.as_float(astate.get("skippedUntil")),
        "reason": str(astate.get("skipReason") or ""),
        "accountFailCount": len(failures.get("account", ())),
        "transientFailCount": len(failures.get("transient", ())),
        "modelFailCount": model_counts,
        "modelSkippedUntil": dict(astate.get("modelSkippedUntil") or {}),
        "modelBusyUntil": dict(astate.get("modelBusyUntil") or {}),
        "inFlight": store.account_in_flight(conn, backend, account),
    }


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
    backend = _require_backend(backend)
    account = store.require_str(account, "account")
    if not isinstance(category, str) or category not in CATEGORIES:
        raise ValueError(f"未知结局分类: {category!r}")
    if model is not None and not isinstance(model, str):
        raise ValueError("model 必须是字符串或 None")
    if retry_after_s is not None and (type(retry_after_s) not in (int, float)
                                      or not math.isfinite(retry_after_s) or retry_after_s <= 0):
        raise ValueError("retry_after_s 必须是有限正数或 None")
    if category in ("queued", "task_failed") or (category == "executor_unavailable" and not backend_wide):
        with db.connect() as conn:
            now = time.time()
            state = store.normalize_state(store.account_state(conn, backend, account), now)
            return _account_doc(conn, backend, account, state, now)

    with db.transaction() as conn:
        now = time.time()
        astate = store.normalize_state(store.account_state(conn, backend, account), now)
        if category == "executor_unavailable":
            cooldowns = _executor_cooldowns(conn, now)
            cooldowns[backend] = {"until": now + EXECUTOR_COOLDOWN_S, "reason": reason or "执行者暂不可用"}
            _save_executor_cooldowns(conn, cooldowns)
            return _account_doc(conn, backend, account, astate, now)
        failures = astate["failureTimes"]
        model_id = contract.normalize_model_id(model)
        model_key = f"model:{model_id}"
        if category == "ok":
            cooldowns = _executor_cooldowns(conn, now)
            if cooldowns.pop(backend, None) is not None:
                _save_executor_cooldowns(conn, cooldowns)
            for key in ("account", "transient", model_key):
                failures.pop(key, None)
            if model_id:
                astate["modelBusyUntil"].pop(model_id, None)
            if not (astate["skippedUntil"] > now or astate["busyUntil"] > now):
                astate["skipReason"] = ""
        elif category == "rate_limited" and model_scoped:
            if not model_id:
                raise ValueError(f"{category} 必须提供有效 model")
            delay = retry_after_s or RATE_LIMIT_DEFAULT_S
            until = now + delay * random.uniform(0.75, 1.25)
            astate["modelBusyUntil"][model_id] = max(until, astate["modelBusyUntil"].get(model_id, 0))
            if astate["skippedUntil"] <= now and astate["busyUntil"] <= now:
                astate["skipReason"] = reason or "模型触发速率限制"
        elif category == "model_unavailable":
            if not model_id:
                raise ValueError(f"{category} 必须提供有效 model")
            until = 0.0
            if valid_reset_epoch(reset_at, now):
                until = reset_at + random.uniform(1.0, 15.0)
                failures.pop(model_key, None)
            elif astate["modelSkippedUntil"].get(model_id, 0) <= now:
                times = failures.setdefault(model_key, [])
                times.append(now)
                if len(times) >= MODEL_MAX_FAILS:
                    until = now + SKIP_12H_S * random.uniform(0.75, 1.25)
            if until > 0:
                astate["modelSkippedUntil"][model_id] = max(until, astate["modelSkippedUntil"].get(model_id, 0))
            if astate["skippedUntil"] <= now and astate["busyUntil"] <= now:
                astate["skipReason"] = reason or "模型暂不可用"
        elif category == "rate_limited":
            delay = retry_after_s or RATE_LIMIT_DEFAULT_S
            astate["busyUntil"] = max(astate["busyUntil"], now + delay * random.uniform(0.75, 1.25))
            if astate["skippedUntil"] <= now:
                astate["skipReason"] = reason or "触发速率限制"
        elif category == "transient":
            times = failures.setdefault("transient", [])
            times.append(now)
            count = len(times)
            delay = min(600.0, 30.0 * 2 ** min(count - 1, 5))
            astate["busyUntil"] = max(astate["busyUntil"], now + delay * random.uniform(0.75, 1.25))
            if astate["skippedUntil"] <= now:
                astate["skipReason"] = reason or "上游暂时异常"
        elif category == "account_unavailable":
            times = failures.setdefault("account", [])
            times.append(now)
            astate["skipReason"] = reason or "账号不可用"
            if (auth_invalid or len(times) >= ACCOUNT_MAX_FAILS) and astate["skippedUntil"] <= now:
                astate["skippedUntil"] = now + SKIP_12H_S
        store.save_account_state(conn, backend, account, astate)
        return _account_doc(conn, backend, account, astate, now)


def account_skip_state(backend, account) -> dict:
    backend = _require_backend(backend)
    account = store.require_str(account, "account")
    now = time.time()
    with db.connect() as conn:
        astate = store.normalize_state(store.account_state(conn, backend, account), now)
    return {
        "status": store.status_of(astate, now),
        "busyUntil": store.as_float(astate.get("busyUntil")),
        "skippedUntil": store.as_float(astate.get("skippedUntil")),
        "reason": str(astate.get("skipReason") or ""),
    }


def model_cooldowns(backend, account) -> tuple[dict[str, float], dict[str, float]]:
    backend = _require_backend(backend)
    account = store.require_str(account, "account")
    now = time.time()
    with db.connect() as conn:
        astate = store.normalize_state(store.account_state(conn, backend, account), now)
    hard = {
        key: value
        for key, until in (astate.get("modelSkippedUntil") or {}).items()
        if (value := store.as_float(until)) > now
    }
    soft = {
        key: value
        for key, until in (astate.get("modelBusyUntil") or {}).items()
        if (value := store.as_float(until)) > now
    }
    return hard, soft


def skipped_models(backend, account) -> dict:
    hard, soft = model_cooldowns(backend, account)
    merged = dict(hard)
    for key, value in soft.items():
        merged[key] = max(value, merged.get(key, 0.0))
    return merged


def reset_account(backend, account) -> dict:
    backend = _require_backend(backend)
    account = store.require_str(account, "account")

    with db.transaction() as conn:
        now = time.time()
        store.reset_account_state(conn, backend, account)
        cooldowns = _executor_cooldowns(conn, now)
        if cooldowns.pop(backend, None) is not None:
            _save_executor_cooldowns(conn, cooldowns)
        return _account_doc(conn, backend, account, store.fresh_account_row(), now)


def snapshot() -> dict:
    admission = capture_admission()
    with db.transaction() as conn:
        store.reap_dead(conn, admission.stale_waiters)
        return _snapshot(conn, admission)


def _snapshot(conn, admission: AdmissionSnapshot) -> dict:
    now = time.time()
    avail = _pool_availability(conn, admission, now=now)
    available, reason = _availability_reason(avail)
    config = store.read_config(conn)
    max_conc = store.max_concurrency(config)
    counts = store.slot_counts(conn)
    active = sum(counts.values())
    pending = store.pending_entries(conn)
    exec_cooldowns = _executor_cooldowns(conn, now)
    rows = []
    for backend, accounts in admission.accounts.items():
        if backend in admission.disabled_backends:
            continue
        exec_cd = exec_cooldowns.get(backend) or {}
        exec_until = store.as_float(exec_cd.get("until"))
        exec_reason = str(exec_cd.get("reason") or "")
        x = store.scaffold_row(config, backend)["maxAccountInFlight"]
        for account, (enabled, refusal) in accounts.items():
            astate = store.normalize_state(store.account_state(conn, backend, account), now)
            acct_models = _models_for_account(admission, backend, account)
            effective_busy = max(_effective_busy_until(astate, acct_models, now), exec_until)
            status = (
                STATUS_BUSY_PAUSE
                if enabled and store.as_float(astate.get("skippedUntil")) <= now and effective_busy > now
                else store.status_of(astate, now, enabled=enabled)
            )
            refusal = refusal or _cooldown_refusal(astate, acct_models, now)
            in_flight = counts.get((backend, account), 0)
            queue_count = max(0, x - in_flight) if (refusal is None and status == STATUS_ACTIVE) else 0
            pending_untils = [
                until
                for until in (effective_busy, store.as_float(astate.get("skippedUntil")))
                if until > now
            ]
            reason_text = refusal or (
                exec_reason if exec_until > now and not str(astate.get("skipReason") or "")
                else str(astate.get("skipReason") or "")
            )
            rows.append({
                "backend": backend,
                "account": account,
                "enabled": enabled,
                "status": status,
                "admissible": refusal is None,
                "queueCount": queue_count,
                "inFlight": in_flight,
                "maxAccountInFlight": x,
                "untilMs": int(max(pending_untils) * 1000) if pending_untils else None,
                "busyRemainingS": max(0.0, effective_busy - now),
                "skippedRemainingS": max(0.0, store.as_float(astate.get("skippedUntil")) - now),
                "reason": reason_text,
                "modelSkippedUntil": dict(astate.get("modelSkippedUntil") or {}),
                "modelBusyUntil": dict(astate.get("modelBusyUntil") or {}),
                "lastLaunchAt": store.as_float(astate.get("lastLaunchAt")),
            })
    queue_len = sum(row["queueCount"] for row in rows)
    return {
        "available": available,
        "reason": reason,
        "config": _config_view(config),
        "maxConcurrency": max_conc,
        "activeSlots": active,
        "idleSlots": min(queue_len, max(0, max_conc - active)),
        "queuedTasks": len(pending),
        "pendingQueue": [
            {
                "runId": e["run_id"],
                "seq": e["seq"],
                "pinnedBackend": e["pinned_backend"],
                "pinnedAccount": e["pinned_account"],
                "createdAt": _format_epoch(store.as_float(e["created_at"])),
            }
            for e in pending
        ],
        "queueLength": queue_len,
        "coolingAccounts": sum(
            1 for row in rows if row["status"] in (STATUS_BUSY_PAUSE, STATUS_SKIPPED_12H)
        ),
        "rows": rows,
    }


def admit_in_transaction(conn, admission: AdmissionSnapshot, run_id: str, *,
                         pinned_backend=None, pinned_account=None) -> dict:
    now = time.time()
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
    if pinned_a:
        if not (pinned_b and pinned_b in _cli_backends()):
            return {
                "accepted": False,
                "error_code": "E_CONTINUE_ACCOUNT_UNAVAILABLE",
                "error": CONTINUE_UNAVAILABLE_TEXT,
            }
        issue = _pinned_continue_issue(conn, admission, pinned_b, pinned_a, now)
        if issue is not None:
            return {
                "accepted": False,
                "error_code": "E_CONTINUE_ACCOUNT_UNAVAILABLE",
                "error": issue,
            }
    elif pinned_b:
        if pinned_b not in _cli_backends():
            return {
                "accepted": False,
                "error_code": "E_UNKNOWN_BACKEND",
                "error": f"未知或不支持队列调度的执行者: {pinned_b}",
            }
    avail = _pool_availability(conn, admission, now=now, backend_filter=pinned_b)
    if avail["serviceable"] == 0 and avail["busyEarliest"] is None:
        _, detail = _availability_reason(avail)
        return {
            "accepted": False,
            "error_code": "E_QUEUE_ZERO_ACCOUNTS",
            "error": f"统一队列无可用账号：{detail}。请打开面板 {panel_url()} 完成配置后再派工",
            **({"diagnostics": avail["diagnostics"]} if avail.get("diagnostics") else {}),
        }
    store.enqueue(conn, run_id, now, pinned_b, pinned_a)
    return {"accepted": True, "queued": True,
            "position": store.pending_position(conn, store.pending_entry(conn, run_id))}


def release_run(run_id: str) -> None:
    with db.transaction() as conn:
        store.remove_pending(conn, run_id)
        store.remove_slot(conn, run_id)


def is_pending(run_id: str) -> bool:
    with db.connect() as conn:
        return store.pending_entry(conn, run_id) is not None


def cancel(run_id: str) -> dict:
    with db.transaction() as conn:
        return {"removed": store.remove_pending(conn, run_id)}


def _format_epoch(moment: float) -> str | None:
    from .accounts import format_time

    return format_time(moment)
