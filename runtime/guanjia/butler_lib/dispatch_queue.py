# -*- coding: utf-8 -*-
"""Unified two-tier dispatch queue kernel backed by SQLite (``queue_store``).

Account states are derived purely from timestamps:
  ACTIVE / BUSY_PAUSE(busyUntil) / SKIPPED_12H(skippedUntil) / DISABLED.
Model-level cooldowns live in ``modelSkippedUntil``. Admission logic is
centralized in ``_admission`` and shared across ``tier1_refusal``,
``snapshot``, ``_pool_availability``, and slot scheduling.
"""
from __future__ import annotations

import math
import os
import random
import time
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
from .storage import now_iso, write_json

SCHEMA = store.SCHEMA
RUN_HEARTBEAT_FILENAME = "queue-state.json"

DIRECT_WEB_BACKENDS = frozenset({"deepseek_web", "gemini_web"})
POLL_INTERVAL_S = 2.0
ORPHAN_PENDING_S = 600.0

DEFAULT_MAX_CONCURRENCY = store.DEFAULT_MAX_CONCURRENCY
DEFAULT_MAX_ACCOUNT_IN_FLIGHT = store.DEFAULT_MAX_ACCOUNT_IN_FLIGHT
MAX_FAILS = 3
SKIP_12H_S = 12 * 3600.0
RATE_LIMIT_DEFAULT_S = 45.0
RATE_LIMIT_MAX_S = 1800.0
FAILURE_WINDOW_S = 1800.0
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


def _configured_models(backend: str) -> tuple:
    return executor_policy.configured_models(executor_policy.read(backend))


def _admission(backend, account_entry: dict, astate: dict, now: float) -> str | None:
    """Return None if eligible to take work, otherwise a concise denial string."""
    backend = _require_backend(backend)
    account = account_entry.get("account") if isinstance(account_entry, dict) else None
    if not isinstance(account, str) or not account.strip():
        return "账号条目无效（缺少有效 account）"
    if account_entry.get("enabled") is False:
        return "账号已停用"
    denial = session_access.denial(backend)
    if denial is not None:
        return f"该执行者已在管家面板全局关闭（{denial}）"
    try:
        if not get_backend(backend).installed():
            return "脚手架未安装"
    except KeyError:
        return "执行者未注册"
    if not _credential_ok(backend, account_entry):
        return "凭据缺失（未登录或隔离档案不存在）"
    if store.as_float(astate.get("skippedUntil")) > now:
        return f"账号处于 12 小时跳过中（{astate.get('skipReason') or '跳过'}）"
    ordered = _configured_models(backend)
    if ordered:
        skips = astate.get("modelSkippedUntil") or {}
        if not any(store.as_float(skips.get(contract.normalize_model_id(model))) <= now for model in ordered):
            return "全部已配模型仍在冷却"
    return None


def tier1_refusal(backend, account_entry, astate, now=None) -> str | None:
    now = time.time() if now is None else now
    return _admission(backend, account_entry, astate or {}, now)


def _pool_availability(conn, *, now: float | None = None, backend_filter: str | None = None) -> dict:
    now = time.time() if now is None else now
    enabled = serviceable = busy = denied = skipped = 0
    busy_earliest = None
    backends = [backend_filter] if backend_filter else _cli_backends()
    for backend in backends:
        if session_access.denial(backend) is not None:
            denied += len(_pool_entries(backend))
            continue
        for entry in _pool_entries(backend):
            enabled += 1
            astate = store.account_state(conn, backend, entry["account"])
            store.normalize_state(astate, now)
            if _admission(backend, entry, astate, now) is not None:
                if store.status_of(astate, now) == STATUS_SKIPPED_12H:
                    skipped += 1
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
        "skippedAccounts": skipped,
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
        return False, "启用的 CLI 账号全部处于 12 小时跳过/停用状态（可在面板重置账号）"
    if avail["serviceable"] == 0:
        return False, f"全部 CLI 账号均在短喘息中，预计 {_format_epoch(avail['busyEarliest'])} 恢复"
    return True, None


def _candidates(conn, now: float, counts: dict, excluded: set, *, backend_filter: str | None = None,
                account_filter: str | None = None) -> tuple[list, float | None, bool]:
    cfg = store.read_config(conn)
    if sum(counts.values()) >= store.max_concurrency(cfg):
        return [], None, True
    in_flight = {}
    for (backend, _), count in counts.items():
        in_flight[backend] = in_flight.get(backend, 0) + count

    candidates = []
    capacity = {}
    busy_untils = []
    capacity_blocked = False
    backends = [backend_filter] if backend_filter else _cli_backends()
    for backend in backends:
        if session_access.denial(backend) is not None:
            continue
        limit = store.scaffold_row(cfg, backend)["maxAccountInFlight"]
        capacity[backend] = 0
        for entry in _pool_entries(backend):
            account = entry["account"]
            if account_filter is not None and account != account_filter:
                continue
            state = store.normalize_state(store.account_state(conn, backend, account), now)
            if _admission(backend, entry, state, now) is not None:
                continue
            capacity[backend] += limit
            key = (backend, account)
            if key in excluded:
                continue
            if state["busyUntil"] > now:
                busy_untils.append(state["busyUntil"])
                continue
            free = limit - counts.get(key, 0)
            if free <= 0:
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


def _pinned_continue_issue(conn, backend, account, now: float) -> str | None:
    astate = store.normalize_state(store.account_state(conn, backend, account), now)
    if store.status_of(astate, now) == STATUS_SKIPPED_12H:
        return CONTINUE_UNAVAILABLE_TEXT
    pool_entry = next(
        (e for e in _pool_entries(backend, include_disabled=True) if e["account"] == account),
        None,
    )
    if pool_entry is None or pool_entry.get("enabled") is False:
        return CONTINUE_UNAVAILABLE_TEXT
    return _admission(backend, pool_entry, astate, now)


def _planned_launch(conn, now: float, hit) -> float:
    (backend, account), state, _ = hit
    planned = max(now, state["lastLaunchAt"] + LAUNCH_GAP_S) if state["lastLaunchAt"] else now
    store.reserve_launch(conn, backend, account, planned)
    return planned


def _launch_decision(backend, account, planned) -> dict:
    return {"state": "launch", "backend": backend, "account": account, "plannedLaunchAt": planned}


def _poll_pending(conn, entry, pid, created, now, excluded: set) -> dict:
    run_id = entry["run_id"]
    store.register_waiter(conn, run_id, pid, created)
    backend, account = entry["pinned_backend"], entry["pinned_account"]
    if backend and account:
        issue = _pinned_continue_issue(conn, backend, account, now)
        if issue is not None:
            store.remove_pending(conn, run_id)
            return {"state": "evicted", "error_code": "E_CONTINUE_ACCOUNT_UNAVAILABLE", "error": issue}
    earlier = store.pending_before(conn, entry, now)
    if entry["ready_at"] > now:
        return {"state": "queued", "position": len(earlier), "waitUntil": entry["ready_at"], "retryable": True}
    counts = store.slot_counts(conn)
    candidates, wait_until, capacity_blocked = _candidates(conn, now, counts, excluded)
    reserved = {}
    for waiter in earlier:
        hit = _pick(waiter, candidates, reserved)
        if hit is not None:
            key = hit[0]
            reserved[key] = reserved.get(key, 0) + 1
    hit = _pick(entry, candidates, reserved)
    if hit is None:
        if backend is not None:
            rel_candidates, rel_wait, rel_blocked = _candidates(
                conn, now, counts, excluded, backend_filter=backend, account_filter=account
            )
            return {
                "state": "queued",
                "position": len(earlier),
                "waitUntil": rel_wait,
                "retryable": bool(rel_candidates) or rel_wait is not None or rel_blocked,
            }
        return {
            "state": "queued", "position": len(earlier), "waitUntil": wait_until,
            "retryable": bool(candidates) or wait_until is not None or capacity_blocked,
        }
    backend, account = hit[0]
    planned = _planned_launch(conn, now, hit)
    store.remove_pending(conn, run_id)
    store.add_slot(conn, run_id, backend, account, pid, created, now, planned)
    return _launch_decision(backend, account, planned)


def _poll_once(run_id: str, pid: int, created: float | None) -> dict:
    with db.transaction() as conn:
        now = time.time()
        store.reap_dead(conn, is_alive, now - ORPHAN_PENDING_S)
        slot = store.active_slot(conn, run_id)
        if slot is not None:
            return _launch_decision(slot["backend"], slot["account"], slot["planned_launch_at"])
        entry = store.pending_entry(conn, run_id)
        if entry is None:
            return {"state": "absent"}
        return _poll_pending(conn, entry, pid, created, now, set())


def _repick_wait(wait_until, retryable: bool) -> dict:
    return {
        "state": "wait", "waitUntil": wait_until, "retryable": retryable,
        "error_code": "E_ACCOUNT_CONCURRENCY" if retryable else "E_NO_AVAILABLE_ACCOUNT",
        "error": ("重选时账号暂时满载或短喘息，已重新排队等待空槽" if retryable
                  else "重选时没有可承接的账号（候选均被排除或不可用）"),
    }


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
    acquire_if_absent: bool = False,
    pinned_backend: str | None = None,
    pinned_account: str | None = None,
) -> dict:
    """Transfer the active slot or queue for another eligible account atomically."""
    pid = os.getpid()
    created = create_time(pid)
    excluded = {(_require_backend(backend), store.require_str(account, "account"))
                for backend, account in excluded_accounts or ()}
    backend_only = _require_backend(pinned_backend) if pinned_backend else None
    with db.transaction() as conn:
        now = time.time()
        store.reap_dead(conn, is_alive, now - ORPHAN_PENDING_S)
        if store.active_slot(conn, run_id) is not None:
            counts = store.slot_counts(conn, excluding=run_id)
            candidates, wait_until, capacity_blocked = _candidates(
                conn, now, counts, excluded, backend_filter=backend_only, account_filter=pinned_account
            )
            if candidates:
                hit = candidates[0]
                backend, account = hit[0]
                planned = _planned_launch(conn, now, hit)
                store.transfer_slot(conn, run_id, backend, account, planned)
                return _launch_decision(backend, account, planned)
            store.remove_slot(conn, run_id)
            retryable = wait_until is not None or capacity_blocked
            if retryable:
                store.enqueue(conn, run_id, now, backend_only, pinned_account, pid=pid, created=created)
            return _repick_wait(wait_until, retryable)

        entry = store.pending_entry(conn, run_id)
        if entry is None:
            if not acquire_if_absent:
                return {"state": "absent"}
            store.enqueue(conn, run_id, now, backend_only, pinned_account, pid=pid, created=created)
            entry = store.pending_entry(conn, run_id)
        decision = _poll_pending(conn, entry, pid, created, now, excluded)
        if decision["state"] == "queued":
            if not decision["retryable"]:
                store.remove_pending(conn, run_id)
            return {**_repick_wait(decision["waitUntil"], decision["retryable"]), "position": decision["position"]}
        if decision["state"] == "evicted":
            return {**decision, "state": "wait", "waitUntil": None, "retryable": False}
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


def config_read() -> dict:
    with db.connect() as conn:
        return _config_view(store.read_config(conn))


def scaffold_max_in_flight(backend: str) -> int:
    backend = _require_backend(backend)
    with db.connect() as conn:
        return store.scaffold_row(store.read_config(conn), backend)["maxAccountInFlight"]


def _account_doc(conn, backend, account, astate: dict, now: float) -> dict:
    return {
        "backend": backend,
        "account": str(account),
        "status": store.status_of(astate, now),
        "busyUntil": store.as_float(astate.get("busyUntil")),
        "skippedUntil": store.as_float(astate.get("skippedUntil")),
        "reason": str(astate.get("skipReason") or ""),
        "accountFailCount": store.as_int(astate.get("accountFailCount")),
        "transientFailCount": store.as_int(astate.get("transientFailCount")),
        "modelFailCount": dict(astate.get("modelFailCount") or {}),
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
    if category in ("queued", "task_failed"):
        with db.connect() as conn:
            now = time.time()
            state = store.normalize_state(store.account_state(conn, backend, account), now)
            return _account_doc(conn, backend, account, state, now)

    with db.transaction() as conn:
        now = time.time()
        astate = store.normalize_state(store.account_state(conn, backend, account), now)
        if category == "ok":
            astate["accountFailCount"] = 0
            astate["transientFailCount"] = 0
            astate["modelFailCount"].pop(contract.normalize_model_id(model), None)
            if not (astate["skippedUntil"] > now or astate["busyUntil"] > now):
                astate["skipReason"] = ""
        elif category == "model_unavailable" or (category == "rate_limited" and model_scoped):
            model_id = contract.normalize_model_id(model)
            if not model_id:
                raise ValueError(f"{category} 必须提供有效 model")
            until = 0.0
            if category == "rate_limited":
                delay = min(RATE_LIMIT_MAX_S, retry_after_s or RATE_LIMIT_DEFAULT_S)
                until = now + delay * random.uniform(0.75, 1.25)
            elif valid_reset_epoch(reset_at, now):
                until = reset_at + random.uniform(1.0, 15.0)
                astate["modelFailCount"][model_id] = 0
            elif astate["modelSkippedUntil"].get(model_id, 0) <= now:
                count = astate["modelFailCount"].get(model_id, 0) + 1
                astate["modelFailCount"][model_id] = count
                if count >= MAX_FAILS:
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
            count = astate["transientFailCount"] + 1
            astate["transientFailCount"] = count
            delay = min(600.0, 30.0 * 2 ** min(count - 1, 5))
            astate["busyUntil"] = max(astate["busyUntil"], now + delay * random.uniform(0.75, 1.25))
            if astate["skippedUntil"] <= now:
                astate["skipReason"] = reason or "上游暂时异常"
        elif category == "account_unavailable":
            count = astate["accountFailCount"] if now - astate["lastAccountFailAt"] <= FAILURE_WINDOW_S else 0
            astate["accountFailCount"] = count + 1
            astate["lastAccountFailAt"] = now
            astate["skipReason"] = reason or "账号不可用"
            if count + 1 >= MAX_FAILS and astate["skippedUntil"] <= now:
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
    with db.connect() as conn:
        conn.execute("BEGIN")
        return _snapshot(conn)


def _snapshot(conn) -> dict:
    now = time.time()
    avail = _pool_availability(conn, now=now)
    available, reason = _availability_reason(avail)
    config = store.read_config(conn)
    max_conc = store.max_concurrency(config)
    counts = store.slot_counts(conn)
    active = sum(counts.values())
    pending = store.pending_entries(conn)
    rows = []
    for backend in _cli_backends():
        if session_access.denial(backend) is not None:
            continue
        x = store.scaffold_row(config, backend)["maxAccountInFlight"]
        for entry in _pool_entries(backend, include_disabled=True):
            account = entry["account"]
            astate = store.normalize_state(store.account_state(conn, backend, account), now)
            enabled = entry.get("enabled") is not False
            status = store.status_of(astate, now, enabled=enabled)
            refusal = _admission(backend, entry, astate, now)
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

    with db.transaction() as conn:
        return admit_in_transaction(conn, run_id, pinned_backend=pinned_backend, pinned_account=pinned_account)


def admit_in_transaction(conn, run_id: str, *, pinned_backend=None, pinned_account=None) -> dict:
    now = time.time()
    store.reap_dead(conn, is_alive, now - ORPHAN_PENDING_S)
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
        issue = _pinned_continue_issue(conn, pinned_b, pinned_a, now)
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
    avail = _pool_availability(conn, now=now, backend_filter=pinned_b)
    if avail["serviceable"] == 0 and avail["busyEarliest"] is None:
        detail = (
            f"管家面板全局配置未启用任何执行者，请打开 {panel_url()} 勾选"
            if avail["enabled"] == 0 and avail["deniedAccounts"]
            else "没有任何启用的 CLI 账号"
            if avail["enabled"] == 0
            else "启用的账号全部处于 12 小时跳过/停用状态"
            if avail["skippedAccounts"]
            else "启用的账号全部停用或未完成登录（凭据缺失）"
        )
        return {
            "accepted": False,
            "error_code": "E_QUEUE_ZERO_ACCOUNTS",
            "error": f"统一队列无可用账号：{detail}。请打开面板 {panel_url()} 完成配置后再派工",
        }
    store.enqueue(
        conn, run_id, now,
        pinned_backend.strip() if pinned_backend else None,
        pinned_account.strip() if pinned_account else None,
    )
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
            runs_store.set_queue_state(run_id, "queued", position=decision.get("position"))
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
    planned = store.as_float(decision.get("plannedLaunchAt"))
    try:
        while True:
            if cancel_requested():
                return {"state": "cancelled", "runId": run_id}
            remaining = planned - time.time()
            if remaining <= 0:
                break
            time.sleep(min(remaining, 0.5))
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
