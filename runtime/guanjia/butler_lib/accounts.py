# -*- coding: utf-8 -*-
"""Authorized account pool discovery and SQLite persistence."""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

from . import db, fs_safety, queue_store
from .runtime_config import data_dir

_TRUE_FLAGS = frozenset({"true", "1", "yes", "on"})
_FALSE_FLAGS = frozenset({"false", "0", "no", "off"})


def _flag(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().casefold()
        if text in _TRUE_FLAGS:
            return True
        if text in _FALSE_FLAGS:
            return False
    return default


flag_enabled = _flag


def http_refresh_allowed(entry: dict, *, backend: str | None = None) -> bool:
    """Whether guanjia may refresh this account's OAuth token over HTTP."""
    if _flag(entry.get("externalRefreshOnly"), False):
        return False
    if not _flag(entry.get("autoRefresh"), True):
        return False
    if backend:
        from . import executor_policy

        if not executor_policy.auto_refresh_enabled(backend):
            return False
    return True


class AccountAlreadyConnected(ValueError):
    pass


def native_account_dir(backend: str, native_profile: str) -> Path:
    return data_dir() / "native-accounts" / backend / native_profile


def credential_ok(backend: str, entry: dict) -> bool:
    if not isinstance(entry, dict):
        return False
    profile = entry.get("nativeProfile")
    if isinstance(profile, str) and profile.strip():
        path = native_account_dir(backend, profile.strip())
        return path.is_dir() or path.is_file()
    return True


_NATIVE_CREDENTIAL_FILES = (("configSrc", "product.json"), ("authSource", "auth.json"))


def _normalize_entry(backend: str, entry: dict) -> dict:
    row = dict(entry)
    profile = row.get("nativeProfile")
    if not isinstance(profile, str) or not profile.strip():
        return row
    root = native_account_dir(backend, profile.strip())
    external_only = _flag(row.get("externalRefreshOnly"), False)
    for key, filename in _NATIVE_CREDENTIAL_FILES:
        value = row.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        if key == "authSource" and external_only:
            continue
        if Path(value).name == filename:
            row[key] = str(root / filename)
        else:
            row.pop(key, None)
    row.pop("seedSrc", None)
    return row


def _validate_entries(backend: str, items: list) -> list:
    canonical = backend
    entries = []
    names = set()
    for item in items:
        entry = {"account": item.strip()} if isinstance(item, str) else item
        name = entry.get("account") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError(f"{backend} 的账号标识无效或重复")
        if "enabled" in entry and type(entry["enabled"]) is not bool:
            raise ValueError(f"{backend} 的账号启用状态必须为布尔值")
        names.add(name)
        entries.append(_normalize_entry(canonical, dict(entry)))
    return entries


def _read_pool_rows(conn, backend: str, defaults: list | None) -> list:
    canonical = backend
    rows = conn.execute(
        "SELECT account, enabled, meta_json FROM account_pools WHERE backend = ? ORDER BY position ASC, account ASC",
        (canonical,),
    ).fetchall()
    if not rows:
        return _validate_entries(backend, defaults if defaults is not None else [])
    items = []
    for row in rows:
        meta = json.loads(row["meta_json"])
        meta["account"] = row["account"]
        if "enabled" not in meta and not row["enabled"]:
            meta["enabled"] = False
        items.append(meta)
    return _validate_entries(backend, items)


def _write_pool_rows(conn, backend: str, pool: list) -> None:
    canonical = backend
    conn.execute("DELETE FROM account_pools WHERE backend = ?", (canonical,))
    for pos, entry in enumerate(pool):
        account = str(entry["account"])
        enabled = 0 if entry.get("enabled") is False else 1
        conn.execute(
            "INSERT INTO account_pools (backend, account, enabled, position, meta_json) VALUES (?, ?, ?, ?, ?)",
            (canonical, account, enabled, pos, json.dumps(entry, ensure_ascii=False)),
        )


def native_pool_gate(backend: str, pool: list) -> str | None:
    if not pool:
        from .backends import get_backend
        if get_backend(backend).native_accounts_only:
            return "E_ACCOUNT_AUTH_REQUIRED"
    return None


def load_pool(backend: str, default_entries: list | None = None, *, include_disabled: bool = False) -> list:
    with db.connect() as conn:
        entries = _read_pool_rows(conn, backend, default_entries)
    return entries if include_disabled else [e for e in entries if e.get("enabled") is not False]


def save_account(
    backend: str,
    defaults: list,
    account: str,
    changes: dict,
    *,
    add=False,
    reset_state: bool = False,
) -> None:
    target_entry = None
    should_reset = False
    with db.transaction() as conn:
        pool = _read_pool_rows(conn, backend, defaults)
        entry = next((row for row in pool if row["account"] == account), None)
        reenabled = entry is not None and entry.get("enabled") is False and changes.get("enabled") is True
        if add:
            digest = changes.get("identityDigest")
            uid = changes.get("uid")
            if entry is not None or any(
                (digest and row.get("identityDigest") == digest)
                or (uid and row.get("uid") == uid)
                for row in pool
            ):
                raise AccountAlreadyConnected("该账号已在账号池中")
            target_entry = _normalize_entry(backend, {"account": account, **changes})
            pool.append(target_entry)
        elif entry is not None:
            entry.update(changes)
            target_entry = _normalize_entry(backend, entry)
            pool = [target_entry if row is entry else row for row in pool]
        else:
            raise ValueError("账号不存在")
        _write_pool_rows(conn, backend, pool)
        should_reset = bool(add or reenabled or reset_state)
        if should_reset:
            _reset_account_runtime_state(conn, backend, account)
    if should_reset and target_entry is not None:
        _clear_negative_auth_cache(target_entry)


def _clear_negative_auth_cache(entry: dict) -> None:
    cfg = entry.get("configSrc")
    if not isinstance(cfg, str) or not cfg.strip():
        return
    try:
        key = hashlib.sha256(str(Path(cfg).resolve()).encode()).hexdigest()
        (data_dir() / "account-auth-status" / (key + ".json")).unlink(missing_ok=True)
    except OSError:
        pass


def _quota_kv_key(backend: str) -> str:
    return f"quota.observations:{backend}"


def record_quota_observation(backend: str, account: str, quota: dict) -> None:
    if not isinstance(quota, dict) or not account:
        return
    key = _quota_kv_key(backend)
    with db.transaction() as conn:
        existing = db.read_kv_object(conn, key)
        existing[str(account)] = dict(quota)
        db.write_kv(conn, key, existing)


def _clear_quota_observation(conn, backend: str, account: str) -> None:
    key = _quota_kv_key(backend)
    existing = db.read_kv_object(conn, key)
    if account in existing:
        existing.pop(account, None)
        db.write_kv(conn, key, existing)


def _reset_account_runtime_state(conn, backend: str, account: str) -> None:
    queue_store.reset_account_state(conn, backend, account)
    _clear_quota_observation(conn, backend, account)


def _read_quota_observations(backend: str) -> dict:
    return db.get_kv_object(_quota_kv_key(backend))


def _carry_over_sessions(backend: str, old_dir: Path, new_dir: Path) -> None:
    """Preserve isolated native session history when re-logging into the same account."""
    from .backends import REGISTRY

    adapter = REGISTRY.get(backend)
    spec = adapter.profile_spec if adapter is not None else None
    rel_paths = spec.session_rel_paths if spec is not None else ()
    for rel in rel_paths:
        src = old_dir / rel
        dst = new_dir / rel
        if src.is_dir() and not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dst)
        elif src.is_file() and not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)


def upsert_login_account(
    backend: str,
    defaults: list,
    reference: str,
    entry: dict,
    *,
    custom_nickname: str = "",
) -> tuple[str, bool]:
    """Insert a new login account, or update an existing matching account's credentials in place."""
    digest = entry.get("identityDigest")
    uid = entry.get("uid")

    def _find_existing(pool: list[dict]) -> dict | None:
        return next(
            (
                row for row in pool
                if row["account"] == reference
                or (digest and row.get("identityDigest") == digest)
                or (uid and row.get("uid") == uid)
            ),
            None,
        )

    # Carry over native session history BEFORE the DB commit switches nativeProfile
    # and re-enables the account so queued dispatches cannot race ahead of copytree.
    with db.connect() as conn:
        pre_existing = _find_existing(_read_pool_rows(conn, backend, defaults))
    pre_old_profile = pre_existing.get("nativeProfile") if pre_existing else None
    if isinstance(pre_old_profile, str) and pre_old_profile and pre_old_profile != reference:
        old_dir = native_account_dir(backend, pre_old_profile)
        new_dir = native_account_dir(backend, reference)
        if old_dir.is_dir() and new_dir.is_dir():
            _carry_over_sessions(backend, old_dir, new_dir)

    old_profile = None
    in_flight = 0
    with db.transaction() as conn:
        pool = _read_pool_rows(conn, backend, defaults)
        existing = _find_existing(pool)
        if existing is None:
            pool.append(_normalize_entry(backend, {"account": reference, **entry}))
            _write_pool_rows(conn, backend, pool)
            _reset_account_runtime_state(conn, backend, reference)
            return reference, False

        old_profile = existing.get("nativeProfile")
        target_account = str(existing["account"])
        in_flight = queue_store.account_in_flight(conn, backend, target_account)
        updated = dict(existing)
        for key, value in entry.items():
            if key == "nickname":
                if custom_nickname.strip():
                    updated["nickname"] = custom_nickname.strip()
                elif not updated.get("nickname"):
                    updated["nickname"] = value
            else:
                updated[key] = value
        updated["account"] = target_account
        updated["enabled"] = True
        updated["loginConfirmed"] = True
        was_external = _flag(existing.get("externalRefreshOnly"), False)
        if "externalRefreshOnly" not in entry:
            updated.pop("externalRefreshOnly", None)
        if "autoRefresh" not in entry and was_external:
            updated.pop("autoRefresh", None)
        normalized = _normalize_entry(backend, updated)
        new_pool = [normalized if row is existing else row for row in pool]
        _write_pool_rows(conn, backend, new_pool)
        _reset_account_runtime_state(conn, backend, target_account)
    _clear_negative_auth_cache(normalized)
    if isinstance(old_profile, str) and old_profile and old_profile != reference:
        old_dir = native_account_dir(backend, old_profile)
        new_dir = native_account_dir(backend, reference)
        if old_dir.is_dir():
            if old_profile != pre_old_profile and new_dir.is_dir():
                _carry_over_sessions(backend, old_dir, new_dir)
            if in_flight == 0:
                _remove_native_profile_dir(backend, old_profile)
    return target_account, True


def _remove_native_profile_dir(backend: str, native_profile: str) -> None:
    root = (data_dir() / "native-accounts" / backend).resolve()
    target = native_account_dir(backend, native_profile)
    resolved = target.resolve()
    if resolved.parent != root or resolved == root:
        return
    if target.is_dir():
        try:
            fs_safety.rmtree_force(target)
        except OSError as exc:
            print(f"[guanjia] deferred native profile cleanup ({target}): {exc}", file=sys.stderr)


def remove_account(backend: str, defaults: list, account: str) -> None:
    old_profile = None
    still_referenced = False
    removed_entry = None
    with db.transaction() as conn:
        pool = _read_pool_rows(conn, backend, defaults)
        entry = next((row for row in pool if row["account"] == account), None)
        if not entry or entry.get("enabled") is not False:
            raise ValueError("请先停用该账号，再从账号池移除")
        if queue_store.account_in_flight(conn, backend, account) > 0:
            raise ValueError("该账号仍有运行中的任务，请等待任务结束后再移除")
        remaining = [row for row in pool if row is not entry]
        _write_pool_rows(conn, backend, remaining)
        queue_store.reset_account_state(conn, backend, account)
        _clear_quota_observation(conn, backend, account)
        removed_entry = entry
        profile = entry.get("nativeProfile")
        if isinstance(profile, str) and profile.strip():
            old_profile = profile.strip()
            still_referenced = any(row.get("nativeProfile") == old_profile for row in remaining)
    if removed_entry is not None:
        _clear_negative_auth_cache(removed_entry)
    if old_profile and not still_referenced:
        _remove_native_profile_dir(backend, old_profile)


def format_time(moment: float | None) -> str | None:
    return datetime.fromtimestamp(moment).astimezone().isoformat(timespec="seconds") if moment else None


def status_summary(backend: str, pool: list, *, queue_snapshot: dict | None = None) -> list:
    if queue_snapshot is None:
        from . import dispatch_queue

        queue_snapshot = dispatch_queue.snapshot()
    rows = {row["account"]: row for row in queue_snapshot["rows"] if row["backend"] == backend}
    observations = _read_quota_observations(backend)
    from . import executor_policy

    backend_auto_refresh = executor_policy.auto_refresh_enabled(backend)
    now = time.time()
    out = []
    for entry in pool:
        name = str(entry["account"])
        queue_row = rows.get(name) or {}
        status = str(queue_row.get("status") or "ACTIVE")
        until = float(queue_row.get("untilMs") or 0) / 1000.0
        until_iso = format_time(until) if until > now else None
        last_launch = float(queue_row.get("lastLaunchAt") or 0)
        obs = observations.get(name) if isinstance(observations.get(name), dict) else None
        obs_status = obs.get("status") if obs else None
        login_status = (
            "authentication_required" if obs_status in ("authentication_required", "validation_required", "banned")
            else "observed" if obs_status in ("observed", "authenticated")
            else "browser_confirmed" if entry.get("loginConfirmed")
            else "previously_used" if last_launch
            else "unverified"
        )
        identity_name = entry.get("identityName")
        external_only = _flag(entry.get("externalRefreshOnly"), False)
        acct_auto_refresh = _flag(entry.get("autoRefresh"), True)
        row = {
            "account": name,
            "nickname": entry.get("nickname") or identity_name or name,
            "enabled": entry.get("enabled") is not False,
            "source": ("desktop_snapshot" if entry.get("authSource") == "desktop_snapshot" else
                       "browser" if entry.get("nativeProfile") else "configured"),
            "loginStatus": login_status,
            "autoRefresh": acct_auto_refresh,
            "externalRefreshOnly": external_only,
            "effectiveAutoRefresh": (not external_only) and acct_auto_refresh and backend_auto_refresh,
        }
        if isinstance(identity_name, str) and identity_name:
            row["identityName"] = identity_name
        if entry.get("nativeProvider"):
            row["nativeProvider"] = entry["nativeProvider"]
        if entry.get("nativeAuthFamily"):
            row["nativeAuthFamily"] = entry["nativeAuthFamily"]
        if obs is not None:
            row["quota"] = obs
        note = entry.get("note")
        if isinstance(note, str) and note:
            row["note"] = note
        if queue_row:
            # 可用 = enabled 且无 denial（admissible）且无 12h skip 且无 model skip
            # 且无短喘息冷却（status == ACTIVE）。与派工负载比 capacity 同口径，
            # 数据来自 account_states 的惰性读取：只在用户手动「刷新」或真实派工
            # 回执（record_outcome）后变化，不做任何周期性/自动探测。
            row["available"] = (
                entry.get("enabled") is not False
                and queue_row.get("admissible") is not False
                and status == "ACTIVE"
            )
        if until_iso:
            if status == "SKIPPED_12H":
                row["exhaustedUntil"] = until_iso
            elif status == "BUSY_PAUSE":
                row["rateLimitedUntil"] = until_iso
        out.append(row)
    return out
