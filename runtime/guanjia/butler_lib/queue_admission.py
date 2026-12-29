# -*- coding: utf-8 -*-
"""Queue admission snapshots, availability evaluation, and cooldown helpers."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field

from . import catalog, db, executor_policy, session_access
from . import dispatch_contract as contract
from . import queue_store as store
from .accounts import credential_ok
from .backends import REGISTRY, account_pool, backend_name, get_backend
from .process_identity import is_alive, matches_creation, system_pids
from .runtime_config import panel_url

DIRECT_WEB_BACKENDS = frozenset(contract.DIRECT_WEB_BACKENDS)
ORPHAN_PENDING_S = 60.0
ADMISSION_REFRESH_S = 20.0
_EXECUTOR_COOLDOWN_KV = "queue.executor_cooldowns"


def cli_backends() -> list:
    return sorted({
        name
        for name, adapter in REGISTRY.items()
        if not adapter.reply_only and name not in DIRECT_WEB_BACKENDS
    })


def require_backend(value) -> str:
    backend = backend_name(value)
    if backend is None:
        raise ValueError(f"未知执行者: {value!r}")
    return backend


def pool_entries(backend, *, include_disabled: bool = False) -> list:
    out = []
    for entry in account_pool(backend, include_disabled=include_disabled):
        if not isinstance(entry, dict):
            continue
        account = entry.get("account")
        if not isinstance(account, str) or not account.strip():
            continue
        out.append(entry)
    return out


def check_admission(backend: str, account_entry: dict, backend_denial: str | None, *,
                    cred_check=credential_ok) -> str | None:
    if account_entry.get("enabled") is False:
        return "账号已停用"
    if backend_denial:
        return backend_denial
    if not cred_check(backend, account_entry):
        return "凭据缺失（未登录或隔离档案不存在）"
    return None


def backend_denial(backend: str, policy: dict) -> str | None:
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


def models_for_account(admission: AdmissionSnapshot, backend: str, account: str) -> tuple:
    return admission.account_models.get((backend, account)) or admission.models.get(backend, ())


def pool_fingerprint(conn) -> tuple:
    rows = conn.execute(
        "SELECT backend, account, enabled FROM account_pools ORDER BY backend ASC, account ASC"
    ).fetchall()
    return tuple((row["backend"], row["account"], row["enabled"]) for row in rows)


def stale_waiters(*, now: float | None = None) -> tuple:
    now = time.time() if now is None else now
    with db.connect() as conn:
        waiting = store.waiter_identities(conn, now - ORPHAN_PENDING_S)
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


def capture_admission(*, get_backends=cli_backends, get_entries=pool_entries,
                      check_entry=check_admission, now: float | None = None) -> AdmissionSnapshot:
    """Read policy, external availability, credentials and process identity before the write transaction."""
    accounts, models, account_models, disabled = {}, {}, {}, set()
    for backend in get_backends():
        policy = executor_policy.read(backend)
        if session_access.denial(backend) is not None:
            disabled.add(backend)
        configured = executor_policy.configured_models(policy)
        candidate_models = configured or catalog.dispatch_models(backend, policy, cache_only=True)
        models[backend] = tuple(contract.normalize_model_id(model) for model in candidate_models)
        entries = get_entries(backend, include_disabled=True)
        denial = backend_denial(backend, policy) if any(entry.get("enabled") is not False for entry in entries) else None
        accounts[backend] = {
            entry["account"]: (entry.get("enabled") is not False, check_entry(backend, entry, denial))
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
        fingerprint = pool_fingerprint(conn)
    return AdmissionSnapshot(accounts, models, frozenset(disabled), stale_waiters(now=now), account_models, fingerprint)


def cooldown_refusal(astate: dict, ordered: tuple, now: float) -> str | None:
    if store.as_float(astate.get("skippedUntil")) > now:
        return f"账号处于 12 小时跳过中（{astate.get('skipReason') or '跳过'}）"
    if ordered:
        skips = astate.get("modelSkippedUntil") or {}
        if not any(store.as_float(skips.get(model)) <= now for model in ordered):
            return "全部已配模型仍在冷却"
    return None


def model_busy_until(astate: dict, ordered: tuple, now: float) -> float | None:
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


def effective_busy_until(astate: dict, ordered: tuple, now: float) -> float:
    return max(store.as_float(astate.get("busyUntil")), model_busy_until(astate, ordered, now) or 0.0)


def executor_cooldowns(conn, now: float) -> dict[str, dict]:
    raw = db.read_kv_object(conn, _EXECUTOR_COOLDOWN_KV)
    cooldowns = {}
    for backend, info in raw.items():
        if not isinstance(backend, str) or not isinstance(info, dict):
            raise ValueError(f"{_EXECUTOR_COOLDOWN_KV} contains an invalid backend entry")
        if store.as_float(info.get("until")) > now:
            cooldowns[backend] = dict(info)
    return cooldowns


def save_executor_cooldowns(conn, cooldowns: dict[str, dict]) -> None:
    db.write_kv(conn, _EXECUTOR_COOLDOWN_KV, cooldowns)


def format_epoch(moment: float) -> str | None:
    from .accounts import format_time

    return format_time(moment)


def pool_availability(conn, admission: AdmissionSnapshot, *, now: float | None = None,
                      backend_filter: str | None = None,
                      model_override: str | None = None) -> dict:
    now = time.time() if now is None else now
    norm_override = contract.normalize_model_id(model_override) if model_override else None
    enabled = serviceable = busy = denied = 0
    refusals = set()
    diagnostics = []
    busy_earliest = None
    exec_cooldowns = executor_cooldowns(conn, now)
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
            acct_models = (norm_override,) if norm_override else models_for_account(admission, backend, account)
            if refusal := refusal or cooldown_refusal(astate, acct_models, now):
                refusals.add(refusal)
                diagnostics.append({"backend": backend, "account": account, "reason": refusal})
                continue
            until = max(effective_busy_until(astate, acct_models, now), exec_until)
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


def availability_reason(avail: dict) -> tuple[bool, str | None]:
    if avail["enabled"] == 0:
        return False, (
            f"管家面板全局配置未启用任何执行者（请打开 {panel_url()} 勾选）"
            if avail["deniedAccounts"]
            else "没有任何启用的 CLI 账号（请打开管家设置面板完成账号登录）"
        )
    if avail["serviceable"] == 0 and avail["busyEarliest"] is None:
        return False, "；".join(avail["refusals"])
    if avail["serviceable"] == 0:
        return False, f"全部 CLI 账号均在短喘息中，预计 {format_epoch(avail['busyEarliest'])} 恢复"
    return True, None
