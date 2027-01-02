# -*- coding: utf-8 -*-
"""User preferences for executors backed by SQLite."""
from __future__ import annotations

import json
import time

from . import db
from .dispatch_contract import normalize_model_id

DEFAULT_ACCESS = "full"
ACCESS_MODES = ("full", "accept-edits")


def read(backend: str) -> dict:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT policy_json FROM executor_policies WHERE backend = ?", (backend,)
        ).fetchone()
    data = json.loads(row["policy_json"]) if row is not None else {}
    if not isinstance(data, dict):
        raise ValueError("执行者设置格式无效")
    return _normalize(backend, data)


def normalize_id(backend: str, model) -> str:
    from .backends import get_backend

    if not isinstance(model, str):
        return model
    adapter = get_backend(backend)
    return adapter.parse_model(model)[0] if adapter.model_selection else model


def _normalize(backend: str, row: dict) -> dict:
    from .backends import get_backend

    adapter = get_backend(backend)
    if not adapter.model_selection:
        return row
    row = dict(row)
    options = row.get("modelOptions", {})
    if not isinstance(options, dict):
        raise ValueError("模型参数设置格式无效")
    migrated = {normalize_id(backend, model): value for model, value in options.items()}
    ranked = row.get("allowedModels")
    if isinstance(ranked, list):
        parsed = [adapter.parse_model(model) for model in ranked]
        row["allowedModels"] = list(dict.fromkeys(model for model, _ in parsed))
        for model, effort in parsed:
            if effort:
                migrated.setdefault(model, {"effort": effort})
    if default := row.get("defaultModel"):
        model, effort = adapter.parse_model(default)
        row["defaultModel"] = model
        if effort:
            migrated.setdefault(model, {"effort": effort})
    if migrated or "modelOptions" in row:
        row["modelOptions"] = migrated
    return row


def update(backend: str, changes: dict) -> dict:
    now = time.time()
    with db.transaction() as conn:
        existing_row = conn.execute(
            "SELECT policy_json FROM executor_policies WHERE backend = ?", (backend,)
        ).fetchone()
        existing = json.loads(existing_row["policy_json"]) if existing_row is not None else {}
        if not isinstance(existing, dict):
            raise ValueError("执行者设置格式无效")
        current = _normalize(backend, {**_normalize(backend, existing), **changes})
        allow = current.get("allowedModels")
        default = current.get("defaultModel")
        if allow is None or allow == [] or changes.get("orderedModels") is False:
            current.pop("orderedModels", None)
        if allow is not None and default and default not in allow:
            raise ValueError("该执行者的默认模型必须在允许名单中")
        if isinstance(allow, list) and isinstance(current.get("modelOptions"), dict):
            current["modelOptions"] = {
                model: options for model, options in current["modelOptions"].items()
                if model in allow
            }
        conn.execute(
            """INSERT INTO executor_policies (backend, policy_json, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(backend) DO UPDATE SET policy_json = excluded.policy_json,
                                                  updated_at = excluded.updated_at""",
            (backend, json.dumps(current, ensure_ascii=False), now),
        )
    return current


def ordered_models(row: dict) -> tuple:
    allowed = row.get("allowedModels")
    return tuple(allowed) if row.get("orderedModels") is True and isinstance(allowed, list) else ()


def configured_models(policy: dict) -> tuple[str, ...]:
    ordered = ordered_models(policy)
    if ordered:
        return ordered
    allowed = policy.get("allowedModels")
    default = policy.get("defaultModel")
    if isinstance(allowed, list) and allowed:
        if isinstance(default, str) and default in allowed:
            return tuple([default] + [m for m in allowed if m != default])
        return tuple(allowed)
    return (default,) if allowed is None and default else ()


def denies(row: dict, model: str | None = None) -> str | None:
    if row.get("enabled") is False:
        return "E_EXECUTOR_DISABLED"
    allow = row.get("allowedModels")
    if allow is None:
        return None
    if not isinstance(allow, list) or not allow:
        return "E_MODEL_NOT_ALLOWED"
    if model is not None and normalize_model_id(model) not in {normalize_model_id(m) for m in allow}:
        return "E_MODEL_NOT_ALLOWED"
    return None


def canonical_model(row: dict, model: str) -> str:
    allow = row.get("allowedModels")
    if isinstance(allow, list):
        key = normalize_model_id(model)
        for m in allow:
            if normalize_model_id(m) == key:
                return m
    return model


def model_options(row: dict, model: str) -> dict:
    options = row.get("modelOptions", {})
    config = options.get(model, {}) if isinstance(options, dict) else {}
    return config if isinstance(config, dict) else {}


def execution_access(policy: dict, explicit: str | None = None) -> str:
    access = explicit if explicit is not None else policy.get("access", DEFAULT_ACCESS)
    if access not in ACCESS_MODES:
        raise ValueError("执行权限设置无效")
    return access


def auto_refresh_enabled(backend: str, policy: dict | None = None) -> bool:
    """Whether automatic token refresh is enabled at the executor (tool) level."""
    row = policy if isinstance(policy, dict) else read(backend)
    return row.get("autoRefreshToken") is not False
