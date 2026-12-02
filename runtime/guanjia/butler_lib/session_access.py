# -*- coding: utf-8 -*-
"""Global executor allowlist and task ownership."""
from __future__ import annotations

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
