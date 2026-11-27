"""User preferences for executors, separate from account credentials and catalog evidence."""
from __future__ import annotations

import json

from .dispatch_contract import normalize_model_id
from .runtime_config import data_dir
from .storage import file_lock, write_json

DEFAULT_ACCESS = "full"
ACCESS_MODES = ("full", "accept-edits")


def _path():
    return data_dir() / "executor-policy.json"


def _read() -> dict:
    try:
        state = json.loads(_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(state, dict):
        raise ValueError("执行者设置必须是 JSON 对象")
    return state


def read(backend: str) -> dict:
    row = _read().get(backend, {})
    if not isinstance(row, dict):
        raise ValueError("执行者设置格式无效")
    return _normalize(backend, row)


def normalize_id(backend: str, model) -> str:
    """按后端规范化规则归一模型 ID（ZCode 经 adapter.parse_model casefold）。

    校验与落盘共用此口径：modelOptions / allowedModels / defaultModel 的比较
    必须先归一，否则 ZCode 全小写 ID 与前端原样拼写会在校验期失配。
    """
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
    path = _path()
    with file_lock(path.with_suffix(".lock")):
        state = _read()
        current = _normalize(backend, {**_normalize(backend, state.get(backend, {})), **changes})
        allow = current.get("allowedModels")
        default = current.get("defaultModel")
        if allow is None or (allow and default != allow[0]):
            current.pop("orderedModels", None)
        if allow is not None and default and default not in allow:
            raise ValueError("该执行者的默认模型必须在允许名单中")
        if isinstance(allow, list) and isinstance(current.get("modelOptions"), dict):
            current["modelOptions"] = {model: options for model, options in current["modelOptions"].items()
                                       if model in allow}
        write_json(path, {**state, backend: current})
    return current


def ordered_models(row: dict) -> tuple:
    allowed = row.get("allowedModels")
    return tuple(allowed) if row.get("orderedModels") is True and isinstance(allowed, list) else ()


def denies(row: dict, model: str) -> str | None:
    if row.get("enabled") is False:
        return "E_EXECUTOR_DISABLED"
    allow = row.get("allowedModels")
    if allow is not None and (not isinstance(allow, list)
                              or normalize_model_id(model) not in {normalize_model_id(m) for m in allow}):
        return "E_MODEL_NOT_ALLOWED"
    return None


def canonical_model(row: dict, model: str) -> str:
    """别名 → 白名单内的规范 ID（驱动只认规范拼写）；无白名单或未命中保持原样。"""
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
