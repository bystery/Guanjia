# -*- coding: utf-8 -*-
"""Explicit, read-only local-login onboarding summary."""
from __future__ import annotations

from pathlib import Path

from . import (
    backends,
    catalog,
    db,
    dispatch_queue,
    executor_policy,
    local_import,
    readiness,
    runtime_config,
    session_access,
    setup_probe,
)

_FEATURES = [
    "多账号隔离池轮转容灾",
    "5h/本周额度探测",
    "模型优先级与思考档/权限策略",
    "并发槽位上限",
    "guanjia_workflow DAG 编排",
]


def _account_summary(status: dict) -> list[dict]:
    return [
        {
            "account": account.get("account"),
            "identityName": account.get("identityName"),
            "available": account.get("available") is True,
        }
        for account in status.get("accounts") or []
    ]


def _setup_item(name: str, ready: dict) -> dict:
    item = {
        "backend": name,
        "displayName": backends.display_name(name),
        "reason": ready["reason"],
        "userAction": ready["userAction"],
    }
    if ready.get("command"):
        item["command"] = ready["command"]
    return item


def _model_setup_item(name: str, ready: dict, detail: str) -> dict:
    item = _setup_item(name, ready)
    item["reason"] = f"账号已导入但未探测到可用模型：{detail}"
    item["userAction"] = (
        "请检查网络或打开管家面板（http://127.0.0.1:18765/）"
        "刷新模型列表/重新登录该账号"
    )
    return item


def _model_probe_detail(directory: dict) -> str:
    details = []
    for diagnostic in directory.get("diagnostics") or []:
        if isinstance(diagnostic, dict):
            detail = ": ".join(
                str(diagnostic[key]) for key in ("stage", "reason", "detail")
                if diagnostic.get(key)
            )
        else:
            detail = str(diagnostic)
        if detail:
            details.append(detail)
    if details:
        return "；".join(details)
    return "模型目录刷新失败" if directory.get("refreshFailed") else "模型目录为空"


def run(*, home_dir: Path | None = None, env: dict[str, str] | None = None) -> dict:
    with db.connect():
        pass
    setup_probe.run(apply=True)
    import_summary = local_import.import_all(home_dir=home_dir, env=env)
    snapshot = dispatch_queue.snapshot()
    ready_to_dispatch = []
    needs_setup = {"notInstalled": [], "needsAuth": [], "webNeedsBrowser": []}

    for name, adapter in sorted(backends.REGISTRY.items()):
        status = readiness.backend_status(name, queue_snapshot=snapshot)
        denial = session_access.denial(name)
        ready = readiness.backend_readiness(name, status, session_denial=denial)
        if ready["state"] == "ready":
            policy = executor_policy.read(name)
            models = catalog.dispatch_models(name, policy, cache_only=True)
            if not models and not adapter.reply_only:
                try:
                    directory = catalog.snapshot(name, refresh=True)
                    models = catalog.dispatch_models(name, policy, cache_only=True)
                except Exception as exc:
                    needs_setup["needsAuth"].append(
                        _model_setup_item(name, ready, f"{type(exc).__name__}: {exc}")
                    )
                    continue
                if not models:
                    needs_setup["needsAuth"].append(
                        _model_setup_item(name, ready, _model_probe_detail(directory))
                    )
                    continue
            default_model = next(iter(models), None)
            if not default_model:
                needs_setup["needsAuth"].append(
                    _model_setup_item(name, ready, "模型目录为空")
                )
                continue
            ready_to_dispatch.append({
                "backend": name,
                "displayName": adapter.display_name,
                "replyOnly": adapter.reply_only,
                "accounts": _account_summary(status),
                "defaultModel": default_model,
                "modelsTop": list(models[:3]),
                "reason": ready["reason"],
            })
            continue

        group = "webNeedsBrowser" if adapter.reply_only else (
            "notInstalled" if not status.get("installed") else "needsAuth"
        )
        needs_setup[group].append(_setup_item(name, ready))

    return {
        "readyToDispatch": ready_to_dispatch,
        "needsSetup": needs_setup,
        "advancedAndPanel": {
            "panelUrl": runtime_config.panel_url(),
            "panelTool": "guanjia_panel",
            "panelCommand": "guanjia-panel",
            "features": list(_FEATURES),
        },
        "importSummary": import_summary,
        "dataDir": str(runtime_config.data_dir()),
    }
