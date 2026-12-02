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
from dataclasses import dataclass
from pathlib import Path

from . import db, executor_policy, session_access
from .accounts import credential_ok
from .backends import REGISTRY, account_pool, backend_name, get_backend
from . import dispatch_contract as contract
from . import queue_store as store
from . import runs_store
from .executor_contract import ALL_CATEGORIES, valid_reset_epoch
from .runtime_config import panel_url
from .process_identity import create_time, is_alive

DIRECT_WEB_BACKENDS = frozenset({"deepseek_web", "gemini_web"})
POLL_INTERVAL_S = 2.0
ORPHAN_PENDING_S = 600.0

DEFAULT_MAX_CONCURRENCY = store.DEFAULT_MAX_CONCURRENCY
DEFAULT_MAX_ACCOUNT_IN_FLIGHT = store.DEFAULT_MAX_ACCOUNT_IN_FLIGHT
MAX_FAILS = 3
SKIP_12H_S = 12 * 3600.0
RATE_LIMIT_DEFAULT_S = 45.0
RATE_LIMIT_MAX_S = 1800.0
LAUNCH_GAP_S = 1.5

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


def capture_admission() -> AdmissionSnapshot:
    """Read policy, external availability, credentials and process identity before the write transaction."""
    accounts, models, disabled = {}, {}, set()
    for backend in _cli_backends():
        policy = executor_policy.read(backend)
        if session_access.denial(backend) is not None:
            disabled.add(backend)
        models[backend] = tuple(contract.normalize_model_id(model) for model in
                                executor_policy.configured_models(policy))
        entries = _pool_entries(backend, include_disabled=True)
        denial = _backend_denial(backend, policy) if any(entry.get("enabled") is not False for entry in entries) else None
        accounts[backend] = {
            entry["account"]: (entry.get("enabled") is not False, _admission(backend, entry, denial))
            for entry in entries
        }
    with db.connect() as conn:
        waiting = store.waiter_identities(conn, time.time() - ORPHAN_PENDING_S)
    stale = tuple((table, *identity) for table, *identity in waiting
                  if identity[1] is None or identity[1] <= 0 or not is_alive(identity[1], identity[2]))
    return AdmissionSnapshot(accounts, models, frozenset(disabled), stale)


def _cooldown_refusal(astate: dict, ordered: tuple, now: float) -> str | None:
    if store.as_float(astate.get("skippedUntil")) > now:
        return f"账号处于 12 小时跳过中（{astate.get('skipReason') or '跳过'}）"
    if ordered:
        skips = astate.get("modelSkippedUntil") or {}
        if not any(store.as_float(skips.get(model)) <= now for model in ordered):
            return "全部已配模型仍在冷却"
    return None


def _pool_availability(conn, admission: AdmissionSnapshot, *, now: float | None = None,
                       backend_filter: str | None = None) -> dict:
    now = time.time() if now is None else now
    enabled = serviceable = busy = denied = 0
    refusals = set()
    busy_earliest = None
    backends = [backend_filter] if backend_filter else admission.accounts
    for backend in backends:
        for account, (is_enabled, refusal) in admission.accounts[backend].items():
            if not is_enabled:
                continue
            if backend in admission.disabled_backends:
                denied += 1
                continue
            enabled += 1
            astate = store.normalize_state(store.account_state(conn, backend, account), now)
            if refusal := refusal or _cooldown_refusal(astate, admission.models[backend], now):
                refusals.add(refusal)
                continue
            until = store.as_float(astate.get("busyUntil"))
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


def _candidates(conn, admission: AdmissionSnapshot, now: float, counts: dict, excluded: set, *,
                backend_filter: str | None = None,
                account_filter: str | None = None,
                excluded_backends: frozenset[str] = frozenset()) -> tuple[list, float | None, bool]:
    cfg = store.read_config(conn)
    global_full = sum(counts.values()) >= store.max_concurrency(cfg)
    in_flight = {}
    for (backend, _), count in counts.items():
        in_flight[backend] = in_flight.get(backend, 0) + count

    candidates = []
    capacity = {}
    busy_untils = []
    capacity_blocked = False
    backends = [backend_filter] if backend_filter else admission.accounts
    for backend in backends:
        if backend in excluded_backends or backend in admission.disabled_backends:
            continue
        limit = store.scaffold_row(cfg, backend)["maxAccountInFlight"]
        capacity[backend] = 0
        for account, (enabled, denial) in admission.accounts[backend].items():
            if account_filter is not None and account != account_filter:
                continue
            state = store.normalize_state(store.account_state(conn, backend, account), now)
            if not enabled or denial or _cooldown_refusal(state, admission.models[backend], now):
                continue
            capacity[backend] += limit
            key = (backend, account)
            if key in excluded:
                continue
            ready = max(state["busyUntil"], state["lastLaunchAt"] + LAUNCH_GAP_S if state["lastLaunchAt"] else 0)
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
        return (in_flight.get(backend, 0) / capacity[backend], state["lastLaunchAt"], backend, account)

    candidates.sort(key=rank)
    return candidates, min(busy_untils, default=None), capacity_blocked


def _pick(entry, candidates, reserved):
    backend, account = entry["pinned_backend"], entry["pinned_account"]
    return next(
        (candidate for candidate in candidates
         if (backend is None or candidate[0][0] == backend)
         and (account is None or candidate[0][1] == account)
         and candidate[2] > reserved.get(candidate[0], 0)),
        None,
    )


def _pinned_continue_issue(conn, admission: AdmissionSnapshot, backend, account, now: float) -> str | None:
    astate = store.normalize_state(store.account_state(conn, backend, account), now)
    if store.status_of(astate, now) == STATUS_SKIPPED_12H:
        return CONTINUE_UNAVAILABLE_TEXT
    entry = admission.accounts[backend].get(account)
    if entry is None or not entry[0] or backend in admission.disabled_backends:
        return CONTINUE_UNAVAILABLE_TEXT
    return entry[1] or _cooldown_refusal(astate, admission.models[backend], now)


def _launch_decision(backend, account, planned) -> dict:
    return {"state": "launch", "backend": backend, "account": account, "plannedLaunchAt": planned}


def _poll_pending(conn, admission: AdmissionSnapshot, entry, pid, created, now, excluded: set,
                  excluded_backends: frozenset[str] = frozenset()) -> dict:
    run_id = entry["run_id"]
    store.register_waiter(conn, run_id, pid, created)
    backend, account = entry["pinned_backend"], entry["pinned_account"]
    if backend and account:
        issue = _pinned_continue_issue(conn, admission, backend, account, now)
        if issue is not None:
            store.remove_pending(conn, run_id)
            return {"state": "evicted", "error_code": "E_CONTINUE_ACCOUNT_UNAVAILABLE", "error": issue}
    earlier = store.pending_before(conn, entry, now)
    counts = store.slot_counts(conn)
    candidates, wait_until, capacity_blocked = _candidates(
        conn, admission, now, counts, excluded, excluded_backends=excluded_backends
    )
    earlier_candidates = (
        _candidates(conn, admission, now, counts, set())[0]
        if earlier and (excluded or excluded_backends) else candidates
    )
    reserved = {}
    for waiter in earlier:
        hit = _pick(waiter, earlier_candidates, reserved)
        if hit is not None:
            key = hit[0]
            reserved[key] = reserved.get(key, 0) + 1
    ready_at = entry["ready_at"]
    hit = _pick(entry, candidates, reserved) if ready_at <= now else None
    if hit is None:
        if backend is not None:
            candidates, wait_until, capacity_blocked = _candidates(
                conn, admission, now, counts, excluded, backend_filter=backend, account_filter=account,
                excluded_backends=excluded_backends
            )
        if candidates or wait_until is not None or capacity_blocked:
            if ready_at > now:
                wait_until = max(ready_at, wait_until or ready_at)
            return {"state": "queued", "position": len(earlier), "waitUntil": wait_until}
        store.remove_pending(conn, run_id)
        return _repick_evicted()
    backend, account = hit[0]
    store.reserve_launch(conn, backend, account, now)
    store.remove_pending(conn, run_id)
    store.add_slot(conn, run_id, backend, account, pid, created, now, now)
    return _launch_decision(backend, account, now)


def _poll_once(run_id: str, pid: int, created: float | None) -> dict:
    admission = capture_admission()
    with db.transaction() as conn:
        now = time.time()
        store.reap_dead(conn, admission.stale_waiters)
        slot = store.active_slot(conn, run_id)
        if slot is not None:
            return _launch_decision(slot["backend"], slot["account"], slot["planned_launch_at"])
        entry = store.pending_entry(conn, run_id)
        if entry is None:
            return {"state": "absent"}
        return _poll_pending(conn, admission, entry, pid, created, now, set())


def _repick_evicted() -> dict:
    return {"state": "evicted", "error_code": "E_NO_AVAILABLE_ACCOUNT",
            "error": "没有可承接的账号（候选均被排除或不可用）"}


def defer_slot(run_id: str, delay: float, *, pinned_backend=None, pinned_account=None) -> None:
    """Yield the active slot and queue this run for a retry after the provider's delay."""
    pid = os.getpid()
    created = create_time(pid)
    with db.transaction() as conn:
        now = time.time()
        store.remove_slot(conn, run_id)
        store.enqueue(conn, run_id, now, pinned_backend, pinned_account, pid=pid, created=created,
                      ready_at=now + delay)


def repick_slot(
    run_id: str,
    *,
    excluded_accounts=None,
    excluded_backends=(),
    acquire_if_absent: bool = False,
    pinned_backend: str | None = None,
    pinned_account: str | None = None,
) -> dict:
    """Transfer the active slot or queue for another eligible account atomically."""
    pid = os.getpid()
    created = create_time(pid)
    excluded = {(_require_backend(backend), store.require_str(account, "account"))
                for backend, account in excluded_accounts or ()}
    blocked_backends = frozenset(_require_backend(backend) for backend in excluded_backends)
    backend_only = _require_backend(pinned_backend) if pinned_backend else None
    admission = capture_admission()
    with db.transaction() as conn:
        now = time.time()
        store.reap_dead(conn, admission.stale_waiters)
        if store.active_slot(conn, run_id) is not None:
            counts = store.slot_counts(conn, excluding=run_id)
            candidates, wait_until, capacity_blocked = _candidates(
                conn, admission, now, counts, excluded, backend_filter=backend_only, account_filter=pinned_account,
                excluded_backends=blocked_backends
            )
            if candidates:
                hit = candidates[0]
                backend, account = hit[0]
                store.reserve_launch(conn, backend, account, now)
                store.transfer_slot(conn, run_id, backend, account, now)
                return _launch_decision(backend, account, now)
            store.remove_slot(conn, run_id)
            if wait_until is not None or capacity_blocked:
                store.enqueue(conn, run_id, now, backend_only, pinned_account, pid=pid, created=created)
                return {"state": "queued", "position": store.pending_position(conn, store.pending_entry(conn, run_id)),
                        "waitUntil": wait_until}
            return _repick_evicted()

        entry = store.pending_entry(conn, run_id)
        if entry is None:
            if not acquire_if_absent:
                return {"state": "absent"}
            store.enqueue(conn, run_id, now, backend_only, pinned_account, pid=pid, created=created)
            entry = store.pending_entry(conn, run_id)
        return _poll_pending(conn, admission, entry, pid, created, now, excluded, blocked_backends)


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


def config_read() -> dict:
    with db.connect() as conn:
        return _config_view(store.read_config(conn))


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
    if category in ("queued", "task_failed", "executor_unavailable"):
        with db.connect() as conn:
            now = time.time()
            state = store.normalize_state(store.account_state(conn, backend, account), now)
            return _account_doc(conn, backend, account, state, now)

    with db.transaction() as conn:
        now = time.time()
        astate = store.normalize_state(store.account_state(conn, backend, account), now)
        failures = astate["failureTimes"]
        model_id = contract.normalize_model_id(model)
        model_key = f"model:{model_id}"
        if category == "ok":
            for key in ("account", "transient", model_key):
                failures.pop(key, None)
            if not (astate["skippedUntil"] > now or astate["busyUntil"] > now):
                astate["skipReason"] = ""
        elif category == "model_unavailable" or (category == "rate_limited" and model_scoped):
            if not model_id:
                raise ValueError(f"{category} 必须提供有效 model")
            until = 0.0
            if category == "rate_limited":
                delay = min(RATE_LIMIT_MAX_S, retry_after_s or RATE_LIMIT_DEFAULT_S)
                until = now + delay * random.uniform(0.75, 1.25)
            elif valid_reset_epoch(reset_at, now):
                until = reset_at + random.uniform(1.0, 15.0)
                failures.pop(model_key, None)
            elif astate["modelSkippedUntil"].get(model_id, 0) <= now:
                times = failures.setdefault(model_key, [])
                times.append(now)
                if len(times) >= MAX_FAILS:
                    until = now + SKIP_12H_S * random.uniform(0.75, 1.25)
            if until > 0:
                astate["modelSkippedUntil"][model_id] = max(until, astate["modelSkippedUntil"].get(model_id, 0))
            if astate["skippedUntil"] <= now and astate["busyUntil"] <= now:
                astate["skipReason"] = reason or "模型暂不可用"
        elif category == "rate_limited":
            delay = min(RATE_LIMIT_MAX_S, retry_after_s or RATE_LIMIT_DEFAULT_S)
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
            if len(times) >= MAX_FAILS and astate["skippedUntil"] <= now:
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


def skipped_models(backend, account) -> dict:
    backend = _require_backend(backend)
    account = store.require_str(account, "account")
    now = time.time()
    with db.connect() as conn:
        astate = store.normalize_state(store.account_state(conn, backend, account), now)
    return {
        key: store.as_float(until)
        for key, until in (astate.get("modelSkippedUntil") or {}).items()
        if store.as_float(until) > now
    }


def reset_account(backend, account) -> dict:
    backend = _require_backend(backend)
    account = store.require_str(account, "account")

    with db.transaction() as conn:
        store.reset_account_state(conn, backend, account)
        return _account_doc(conn, backend, account, store.fresh_account_row(), time.time())


def snapshot() -> dict:
    admission = capture_admission()
    with db.connect() as conn:
        conn.execute("BEGIN")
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
    rows = []
    for backend, accounts in admission.accounts.items():
        if backend in admission.disabled_backends:
            continue
        x = store.scaffold_row(config, backend)["maxAccountInFlight"]
        for account, (enabled, refusal) in accounts.items():
            astate = store.normalize_state(store.account_state(conn, backend, account), now)
            status = store.status_of(astate, now, enabled=enabled)
            refusal = refusal or _cooldown_refusal(astate, admission.models[backend], now)
            in_flight = counts.get((backend, account), 0)
            queue_count = max(0, x - in_flight) if (refusal is None and status == STATUS_ACTIVE) else 0
            pending_untils = [
                until
                for until in (store.as_float(astate.get("busyUntil")), store.as_float(astate.get("skippedUntil")))
                if until > now
            ]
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
                "busyRemainingS": max(0.0, store.as_float(astate.get("busyUntil")) - now),
                "skippedRemainingS": max(0.0, store.as_float(astate.get("skippedUntil")) - now),
                "reason": refusal or str(astate.get("skipReason") or ""),
                "modelSkippedUntil": dict(astate.get("modelSkippedUntil") or {}),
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
        "directWebBackends": sorted(DIRECT_WEB_BACKENDS),
        "rows": rows,
    }


def admit(run_id: str, *, pinned_backend=None, pinned_account=None) -> dict:
    if not isinstance(run_id, str) or not run_id.strip():
        return {"accepted": False, "error_code": "E_QUEUE_BAD_RUN_ID", "error": "缺少有效 runId，无法入队"}

    admission = capture_admission()
    with db.transaction() as conn:
        return admit_in_transaction(conn, admission, run_id, pinned_backend=pinned_backend, pinned_account=pinned_account)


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


def release_slot(run_id: str) -> bool:
    with db.transaction() as conn:
        return store.remove_slot(conn, run_id)


def run_queued(
    order: dict,
    run_dir,
    execute,
    *,
    cancel_requested=None,
    on_launch=None,
    on_wait=None,
) -> dict:
    run_id = str(order.get("runId") or "")
    if not run_id:
        raise ValueError("E_QUEUE_MISSING_RUN_ID: order 缺少 runId，无法排队")
    if cancel_requested is None:
        cancel_requested = lambda: False
    run_dir = Path(run_dir)
    runner_pid = os.getpid()
    runner_created = create_time(runner_pid)
    try:
        while True:
            if cancel_requested():
                release_run(run_id)
                return {"state": "cancelled", "runId": run_id}
            decision = _poll_once(run_id, runner_pid, runner_created)
            if decision["state"] == "launch":
                break
            if decision["state"] == "evicted":
                return {
                    "state": "refused",
                    "runId": run_id,
                    "error_code": decision.get("error_code"),
                    "error": decision.get("error"),
                }
            if decision["state"] == "absent":
                verdict = admit(
                    run_id,
                    pinned_backend=order.get("pinnedBackend"),
                    pinned_account=order.get("pinnedAccount") or order.get("managedAccount"),
                )
                if not verdict.get("accepted"):
                    return {
                        "state": "refused",
                        "runId": run_id,
                        "error_code": verdict.get("error_code"),
                        "error": verdict.get("error"),
                    }
                continue
            if decision["state"] != "queued":
                raise ValueError(f"E_BAD_QUEUE_STATE: {decision['state']!r}")
            runs_store.set_queue_state(run_id, "queued", position=decision["position"])
            if on_wait is not None:
                on_wait(int(decision.get("position") or 0))
            wait_until = decision.get("waitUntil")
            delay = POLL_INTERVAL_S
            if wait_until is not None:
                delay = max(0.05, min(POLL_INTERVAL_S, float(wait_until) - time.time() + 0.05))
            time.sleep(delay)
    except Exception:
        release_run(run_id)
        raise

    backend, account = decision["backend"], decision["account"]
    try:
        if cancel_requested():
            return {"state": "cancelled", "runId": run_id}
        _prepare_order(order, backend, account, run_dir)
        runs_store.set_queue_state(run_id, "running", backend=backend, account=account)
        if on_launch is not None:
            on_launch()
        return execute(order)
    finally:
        release_slot(run_id)


def _prepare_order(order: dict, backend: str, account: str, run_dir: Path) -> None:
    from .runner_common import sync_runtime_order

    sync_runtime_order(order, run_dir, backend, account)


def _format_epoch(moment: float) -> str | None:
    from .accounts import format_time

    return format_time(moment)
