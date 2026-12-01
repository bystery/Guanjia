# -*- coding: utf-8 -*-
"""Global executor allowlist and per-session account preferences / ownership."""
from __future__ import annotations

import json
import time

from . import db
from .runtime_config import host_id

GLOBAL_SCOPE = "global"


def read_allowed() -> list[str] | None:
    allowed = db.get_kv("session_access.allowed", None)
    if allowed is None:
        return None
    if not isinstance(allowed, list) or any(not isinstance(item, str) for item in allowed):
        raise ValueError("执行者授权清单无效")
    return allowed


def update_allowed(allowed: list[str]) -> list[str]:
    normalized = sorted(set(allowed))
    db.set_kv("session_access.allowed", normalized)
    return normalized


def denial(backend: str) -> str | None:
    allowed = read_allowed()
    return "E_SESSION_EXECUTOR_NOT_ALLOWED" if allowed is not None and backend not in allowed else None


def account_policy(scope: str | None, backend: str) -> dict:
    if scope is None:
        return {}
    shash = db.scope_hash(scope)
    with db.connect() as conn:
        row = conn.execute(
            "SELECT policy_json FROM session_account_policies WHERE scope_hash = ? AND backend = ?",
            (shash, backend),
        ).fetchone()
    if row is None:
        return {}
    data = json.loads(row["policy_json"])
    if not isinstance(data, dict):
        raise ValueError("会话账号偏好无效")
    if (
        set(data) - {"preferredAccount", "autoRotate"}
        or ("autoRotate" in data and type(data["autoRotate"]) is not bool)
        or (data.get("preferredAccount") is not None and not isinstance(data["preferredAccount"], str))
    ):
        raise ValueError("会话账号偏好无效")
    return data


def update_account_policy(scope: str, backend: str, changes: dict | None) -> None:
    shash = db.scope_hash(scope)
    now = time.time()
    with db.transaction() as conn:
        if changes is None:
            conn.execute(
                "DELETE FROM session_account_policies WHERE scope_hash = ? AND backend = ?",
                (shash, backend),
            )
            return
        row = conn.execute(
            "SELECT policy_json FROM session_account_policies WHERE scope_hash = ? AND backend = ?",
            (shash, backend),
        ).fetchone()
        existing = json.loads(row["policy_json"]) if row is not None else {}
        merged = {**(existing if isinstance(existing, dict) else {}), **changes}
        conn.execute(
            """INSERT INTO session_account_policies (scope_hash, backend, policy_json, updated_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(scope_hash, backend) DO UPDATE SET
                   policy_json = excluded.policy_json,
                   updated_at = excluded.updated_at""",
            (shash, backend, json.dumps(merged, ensure_ascii=False), now),
        )


def recorded_scope(record: dict) -> str | None:
    owner = record.get("ownerSessionId")
    scope = record.get("sessionScope")
    if owner is not None and (not isinstance(owner, str) or not owner.strip() or len(owner) > 200):
        raise ValueError("无效的任务归属")
    owner_scope = "owner:" + owner if owner is not None else None
    if scope is None:
        return owner_scope
    if (
        not isinstance(scope, str)
        or not scope.startswith(("owner:", "connection:"))
        or not scope.partition(":")[2].strip()
        or (owner_scope and scope != owner_scope)
    ):
        raise ValueError("无效的任务归属")
    return scope


def owns(record: dict, scope: str | None) -> bool:
    try:
        saved = recorded_scope(record)
    except ValueError:
        return False
    if saved is None and host_id() != "standalone":
        return False
    return saved == scope
