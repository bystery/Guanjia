# -*- coding: utf-8 -*-
"""Queue configuration, outcome recording, account cooldown queries, and read-only snapshots."""
from __future__ import annotations

import math
import random
import time

from . import db
from . import dispatch_contract as contract
from . import queue_admission as admission_mod
from . import queue_store as store
from .executor_contract import ALL_CATEGORIES, valid_reset_epoch

ACCOUNT_MAX_FAILS = 2
MODEL_MAX_FAILS = 2
SKIP_12H_S = 12 * 3600.0
RATE_LIMIT_DEFAULT_S = 45.0
EXECUTOR_COOLDOWN_S = 90.0
CATEGORIES = ALL_CATEGORIES


def config_view(config: dict, *, get_backends=admission_mod.cli_backends) -> dict:
    return {
        "maxConcurrency": store.max_concurrency(config),
        "scaffolds": {backend: store.scaffold_row(config, backend) for backend in get_backends()},
    }


def set_config(patch: dict, *, get_backends=admission_mod.cli_backends) -> dict:
    if not isinstance(patch, dict):
        raise ValueError("config patch 必须是 JSON object")
    max_conc = patch.get("maxConcurrency")
    if max_conc is not None and (type(max_conc) is not int or max_conc < 1):
        raise ValueError("maxConcurrency 必须是 ≥1 的整数")
    scaffolds = patch.get("scaffolds")
    if scaffolds is not None:
        if not isinstance(scaffolds, dict):
            raise ValueError("scaffolds 必须是 object")
        known = set(get_backends())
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
        return config_view(config, get_backends=get_backends)


def account_doc(conn, backend, account, astate: dict, now: float) -> dict:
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
    now_fn=time.time,
) -> dict:
    backend = admission_mod.require_backend(backend)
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
            now = now_fn()
            state = store.normalize_state(store.account_state(conn, backend, account), now)
            return account_doc(conn, backend, account, state, now)

    with db.transaction() as conn:
        now = now_fn()
        astate = store.normalize_state(store.account_state(conn, backend, account), now)
        if category == "executor_unavailable":
            cooldowns = admission_mod.executor_cooldowns(conn, now)
            cooldowns[backend] = {"until": now + EXECUTOR_COOLDOWN_S, "reason": reason or "执行者暂不可用"}
            admission_mod.save_executor_cooldowns(conn, cooldowns)
            return account_doc(conn, backend, account, astate, now)
        failures = astate["failureTimes"]
        model_id = contract.normalize_model_id(model)
        model_key = f"model:{model_id}"
        if category == "ok":
            cooldowns = admission_mod.executor_cooldowns(conn, now)
            if cooldowns.pop(backend, None) is not None:
                admission_mod.save_executor_cooldowns(conn, cooldowns)
            for key in ("account", "transient", model_key):
                failures.pop(key, None)
            if model_id:
                astate["modelBusyUntil"].pop(model_id, None)
            if not (astate["skippedUntil"] > now or astate["busyUntil"] > now):
                astate["skipReason"] = ""
        elif category == "rate_limited" and model_scoped:
            if not model_id:
                raise ValueError(f"{category} 必须提供有效 model")
            delay = min(SKIP_12H_S, retry_after_s or RATE_LIMIT_DEFAULT_S)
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
            delay = min(SKIP_12H_S, retry_after_s or RATE_LIMIT_DEFAULT_S)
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
        return account_doc(conn, backend, account, astate, now)


def account_skip_state(backend, account, *, now_fn=time.time) -> dict:
    backend = admission_mod.require_backend(backend)
    account = store.require_str(account, "account")
    now = now_fn()
    with db.connect() as conn:
        astate = store.normalize_state(store.account_state(conn, backend, account), now)
    return {
        "status": store.status_of(astate, now),
        "busyUntil": store.as_float(astate.get("busyUntil")),
        "skippedUntil": store.as_float(astate.get("skippedUntil")),
        "reason": str(astate.get("skipReason") or ""),
    }


def model_cooldowns(backend, account, *, now_fn=time.time) -> tuple[dict[str, float], dict[str, float]]:
    backend = admission_mod.require_backend(backend)
    account = store.require_str(account, "account")
    now = now_fn()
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


def skipped_models(backend, account, *, now_fn=time.time) -> dict:
    hard, soft = model_cooldowns(backend, account, now_fn=now_fn)
    merged = dict(hard)
    for key, value in soft.items():
        merged[key] = max(value, merged.get(key, 0.0))
    return merged


def reset_account(backend, account, *, now_fn=time.time) -> dict:
    backend = admission_mod.require_backend(backend)
    account = store.require_str(account, "account")
    with db.transaction() as conn:
        now = now_fn()
        store.reset_account_state(conn, backend, account)
        cooldowns = admission_mod.executor_cooldowns(conn, now)
        if cooldowns.pop(backend, None) is not None:
            admission_mod.save_executor_cooldowns(conn, cooldowns)
        return account_doc(conn, backend, account, store.fresh_account_row(), now)


def build_snapshot(conn, admission: admission_mod.AdmissionSnapshot, *,
                   now: float, get_backends=admission_mod.cli_backends) -> dict:
    avail = admission_mod.pool_availability(conn, admission, now=now)
    available, reason = admission_mod.availability_reason(avail)
    config = store.read_config(conn)
    max_conc = store.max_concurrency(config)
    counts = store.slot_counts(conn)
    active = sum(counts.values())
    pending = store.pending_entries(conn)
    exec_cooldowns = admission_mod.executor_cooldowns(conn, now)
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
            acct_models = admission_mod.models_for_account(admission, backend, account)
            effective_busy = max(admission_mod.effective_busy_until(astate, acct_models, now), exec_until)
            status = (
                store.STATUS_BUSY_PAUSE
                if enabled and store.as_float(astate.get("skippedUntil")) <= now and effective_busy > now
                else store.status_of(astate, now, enabled=enabled)
            )
            refusal = refusal or admission_mod.cooldown_refusal(astate, acct_models, now)
            in_flight = counts.get((backend, account), 0)
            queue_count = max(0, x - in_flight) if (refusal is None and status == store.STATUS_ACTIVE) else 0
            pending_untils = [
                until
                for until in (effective_busy, store.as_float(astate.get("skippedUntil")))
                if until > now
            ]
            reason_text = refusal or (
                (
                    exec_reason if exec_until > now and not str(astate.get("skipReason") or "")
                    else str(astate.get("skipReason") or "")
                )
                if pending_untils else ""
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
        "config": config_view(config, get_backends=get_backends),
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
                "createdAt": admission_mod.format_epoch(store.as_float(e["created_at"])),
            }
            for e in pending
        ],
        "queueLength": queue_len,
        "coolingAccounts": sum(
            1 for row in rows if row["status"] in (store.STATUS_BUSY_PAUSE, store.STATUS_SKIPPED_12H)
        ),
        "rows": rows,
    }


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
