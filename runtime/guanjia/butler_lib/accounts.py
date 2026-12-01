# -*- coding: utf-8 -*-
"""Authorized account pool discovery and SQLite persistence."""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

from . import db
from .runtime_config import data_dir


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
    auth_dir = entry.get("authDir")
    if isinstance(auth_dir, str) and auth_dir.strip():
        path = Path(auth_dir)
        return path.is_dir() or path.is_file()
    return True


_NATIVE_CREDENTIAL_FILES = (("configSrc", "product.json"), ("authSource", "auth.json"))


def _normalize_entry(backend: str, entry: dict) -> dict:
    row = dict(entry)
    profile = row.get("nativeProfile")
    if not isinstance(profile, str) or not profile.strip():
        return row
    root = native_account_dir(backend, profile.strip())
    for key, filename in _NATIVE_CREDENTIAL_FILES:
        value = row.get(key)
        if not isinstance(value, str) or not value.strip():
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


def save_account(backend: str, defaults: list, account: str, changes: dict, *, add=False) -> None:
    with db.transaction() as conn:
        pool = _read_pool_rows(conn, backend, defaults)
        entry = next((row for row in pool if row["account"] == account), None)
        if add:
            digest = changes.get("identityDigest")
            uid = changes.get("uid")
            if entry is not None or any(
                (digest and row.get("identityDigest") == digest)
                or (uid and row.get("uid") == uid)
                for row in pool
            ):
                raise AccountAlreadyConnected("该账号已在账号池中")
            pool.append(_normalize_entry(backend, {"account": account, **changes}))
        elif entry is not None:
            entry.update(changes)
        else:
            raise ValueError("账号不存在")
        _write_pool_rows(conn, backend, pool)


def remove_account(backend: str, defaults: list, account: str) -> None:
    with db.transaction() as conn:
        pool = _read_pool_rows(conn, backend, defaults)
        entry = next((row for row in pool if row["account"] == account), None)
        if not entry or entry.get("enabled") is not False:
            raise ValueError("请先停用该账号，再从账号池移除")
        _write_pool_rows(conn, backend, [row for row in pool if row is not entry])


def format_time(moment: float | None) -> str | None:
    return datetime.fromtimestamp(moment).astimezone().isoformat(timespec="seconds") if moment else None


def status_summary(backend: str, pool: list) -> list:
    from . import dispatch_queue
    canonical = backend
    try:
        rows = {(row.get("backend"), row.get("account")): row
                for row in dispatch_queue.snapshot().get("rows", [])}
    except (OSError, ValueError):
        rows = {}
    now = time.time()
    out = []
    for entry in pool:
        name = str(entry["account"])
        queue_row = rows.get((canonical, name)) or {}
        status = str(queue_row.get("status") or "ACTIVE")
        until = float(queue_row.get("untilMs") or 0) / 1000.0
        until_iso = format_time(until) if until > now else None
        last_launch = float(queue_row.get("lastLaunchAt") or 0)
        out.append({
            "account": name,
            "nickname": entry.get("nickname") or name,
            "note": entry.get("note") or "",
            "enabled": entry.get("enabled") is not False,
            "source": ("desktop_snapshot" if entry.get("authSource") == "desktop_snapshot" else
                       "browser" if entry.get("nativeProfile") else "configured"),
            "loginStatus": ("browser_confirmed" if entry.get("loginConfirmed") else
                            "previously_used" if last_launch else "unverified"),
            "quota": None,
            "consecutiveFailures": 0,
            "exhaustedUntil": until_iso if status == "SKIPPED_12H" else None,
            "rateLimitedUntil": until_iso if status == "BUSY_PAUSE" else None,
            "retrySource": None,
            "lastSuccess": None,
        })
    return out
