"""Executor policy and account settings shared by both picker transports."""
from concurrent.futures import ThreadPoolExecutor
import http.client

from . import accounts, catalog, dispatch_queue, executor_policy
from .backends import account_pool, get_backend
from .tool_errors import ToolError

_HTTP_REFRESH_BACKENDS = frozenset(("workbuddy", "workbuddy_ai", "antigravity"))
_REFRESH_STATUS_MESSAGES = {
    "authentication_required": "登录凭据已失效，请重新登录",
    "identity_mismatch": "账号身份不符，请重新登录",
    "unavailable": "刷新服务暂时不可用，请稍后重试",
}


def token_refresh_mode(backend: str, adapter) -> str:
    if adapter.reply_only:
        return "none"
    return "http" if backend in _HTTP_REFRESH_BACKENDS else "cli_managed"


def form_capabilities(adapter, *, available: bool, backend: str = "") -> dict:
    return {
        "replyOnlyExecutor": adapter.reply_only,
        "catalogCapabilities": adapter.catalog_policy.panel_options(),
        "permissionOptions": adapter.panel_permissions(),
        "quotaLayout": adapter.quota_layout,
        "browserLogin": bool(adapter.browser_login and available),
        "loginProviders": [{"id": provider, "label": label}
                           for provider, label, _ in adapter.browser_login_choices],
        "tokenRefreshMode": token_refresh_mode(backend, adapter) if backend else ("none" if adapter.reply_only else "cli_managed"),
    }


def configure(backend: str, args: dict) -> dict:
    if "maxAccountInFlight" in args:
        raise ToolError("E_BAD_EXECUTOR_SETTINGS", "请通过队列设置修改单账号并发上限")
    adapter = get_backend(backend)
    if adapter.reply_only and any(key in args for key in
                                  ("allowedModels", "rankedModels", "defaultModel", "modelOptions", "model", "autoRefreshToken")):
        raise ToolError("E_WEB_DEFAULT_ONLY", "网页版使用网页当前设置，不提供模型、思考档或 Token 刷新配置")
    pool = account_pool(backend, include_disabled=True)
    if {"accountScope", "preferredAccount", "autoRotate"} & args.keys():
        raise ToolError("E_BAD_EXECUTOR_SETTINGS", "账号路由由统一队列管理")
    changes = {key: args[key] for key in ("enabled", "allowedModels", "defaultModel", "access", "autoRefreshToken")
               if key in args}
    if "enabled" in changes and type(changes["enabled"]) is not bool:
        raise ToolError("E_BAD_EXECUTOR_SETTINGS", "enabled 必须是布尔值")
    if "autoRefreshToken" in changes and type(changes["autoRefreshToken"]) is not bool:
        raise ToolError("E_BAD_EXECUTOR_SETTINGS", "autoRefreshToken 必须是布尔值")
    if "access" in changes and changes["access"] not in executor_policy.ACCESS_MODES:
        raise ToolError("E_BAD_EXECUTOR_SETTINGS", "请选择完全访问或允许编辑")
    allowed = changes.get("allowedModels")
    if allowed is not None and (not isinstance(allowed, list)
                                or any(not isinstance(item, str) or not item for item in allowed)):
        raise ToolError("E_BAD_EXECUTOR_SETTINGS", "允许模型必须是模型 ID 列表")
    ranked = args.get("rankedModels", False)
    if type(ranked) is not bool:
        raise ToolError("E_BAD_EXECUTOR_SETTINGS", "rankedModels 必须是布尔值")
    if ranked:
        if allowed is None or len(allowed) != len(set(allowed)):
            raise ToolError("E_BAD_EXECUTOR_SETTINGS", "请提供无重复的模型顺序")
        changes.update(defaultModel=allowed[0] if allowed else None, orderedModels=True)
    default = changes.get("defaultModel")
    if default is not None and (not isinstance(default, str) or not default.strip()):
        raise ToolError("E_BAD_EXECUTOR_SETTINGS", "默认模型必须是原生 ID")
    target = args.get("model")
    if target is not None and (not isinstance(target, str) or not target):
        raise ToolError("E_BAD_MODEL", "模型必须为原生 ID")
    requested = set(allowed or ()) | ({default} if default else set())
    model_options = args.get("modelOptions")
    if "modelOptions" in args:
        if (not isinstance(model_options, dict)
                or any(not key or not isinstance(value, dict) or not value
                       or set(value) - {"effort", "contextWindow"}
                       or ("effort" in value and not isinstance(value["effort"], str))
                       or ("contextWindow" in value and type(value["contextWindow"]) is not int)
                       for key, value in model_options.items())):
            raise ToolError("E_BAD_EXECUTOR_SETTINGS", "模型设置格式无效")
        if allowed is not None and not ({executor_policy.normalize_id(backend, key) for key in model_options}
                                        <= {executor_policy.normalize_id(backend, model) for model in allowed}):
            raise ToolError("E_BAD_EXECUTOR_SETTINGS", "只可设置允许使用的模型")
        requested.update(model_options)
    if requested:
        normalized = {executor_policy.normalize_id(backend, model) for model in requested}
        selectable = {}
        for row in catalog.snapshot(backend)["models"]:
            if row.get("selectable") is not False:
                selectable[executor_policy.normalize_id(backend, row["id"])] = row
        # 已持久化的旧模型可能暂时不可派工（目录权重/额度刷新），仍允许保留，
        # 否则它会在校验期误伤同批其他模型的思考档/上下文保存。
        current = executor_policy.read(backend)
        persisted = set()
        for model in (current.get("allowedModels") or []):
            persisted.add(executor_policy.normalize_id(backend, model))
        for model in (current.get("modelOptions") or {}):
            persisted.add(executor_policy.normalize_id(backend, model))
        if current.get("defaultModel"):
            persisted.add(executor_policy.normalize_id(backend, current["defaultModel"]))
        if not normalized <= selectable.keys() | persisted:
            raise ToolError("E_MODEL_UNAVAILABLE", "设置包含未发现的模型 ID")
        for key, value in (model_options or {}).items():
            row = selectable.get(executor_policy.normalize_id(backend, key))
            if row is None:
                continue  # 暂不可派工的旧模型：保留原设置，不校验其当前能力
            if "effort" in value and value["effort"] not in row.get("efforts", ()):
                raise ToolError("E_EFFORT_UNSUPPORTED", "当前目录未确认该模型支持这个思考档")
            if "contextWindow" in value and value["contextWindow"] not in row.get("contextWindows", ()):
                raise ToolError("E_CONTEXT_WINDOW_UNSUPPORTED", "当前目录未确认该模型支持这个上下文窗口")
    if model_options is not None:
        changes["modelOptions"] = model_options
    try:
        row = executor_policy.update(backend, changes) if changes else executor_policy.read(backend)
    except ValueError as exc:
        raise ToolError("E_BAD_EXECUTOR_SETTINGS", str(exc)) from exc
    if adapter.reply_only:
        model = adapter.default_model
    else:
        models = catalog.dispatch_models(backend, row, cache_only=True)
        model = target or next(iter(models), None)
    status = accounts.status_summary(backend, pool)
    effective_row = {
        **row,
        "access": executor_policy.execution_access(row),
        "autoRefreshToken": executor_policy.auto_refresh_enabled(backend, row),
    }
    available = adapter.availability()["available"]
    return {"backend": backend, "settings": effective_row, "globalSettings": effective_row, "model": model,
            "installed": adapter.installed(), "dependenciesReady": available,
            "accountSelection": adapter.managed_account_selection,
            **form_capabilities(adapter, available=available, backend=backend),
            "accounts": status}


def _quota_probe_entry(backend: str, adapter, entry: dict, model: str | None) -> tuple[dict, str]:
    probe = adapter.quota({**entry, "quotaModel": model}) if adapter.quota else {"status": "unsupported"}
    state = probe.get("status")
    auto_refresh_disabled = state == "authentication_required" and probe.get("reason") == "auto_refresh_disabled"
    if state in ("authentication_required", "validation_required", "banned") and not auto_refresh_disabled:
        reasons = {
            "authentication_required": "额度查询返回登录失效",
            "validation_required": "额度查询返回账号需要验证",
            "banned": "额度查询返回账号已受限/封禁",
        }
        dispatch_queue.record_outcome(backend, entry["account"], category="account_unavailable",
                                     auth_invalid=True, reason=reasons[state])
    login_status = (
        "authentication_required" if state in ("authentication_required", "validation_required", "banned")
        else "observed" if state in ("observed", "authenticated")
        else ("browser_confirmed" if entry.get("loginConfirmed") else "unverified")
    )
    return probe, login_status


def quota_test(backend: str, account: str, *, _auto_reset: bool = True) -> dict:
    """Probe quota and login status for a single configured account and persist the observation."""
    if not isinstance(account, str) or not account.strip():
        raise ToolError("E_UNKNOWN_ACCOUNT", "额度查询需要一个已配置账号")
    adapter = get_backend(backend)
    pool = account_pool(backend, include_disabled=True)
    entry = next((item for item in pool if item["account"] == account), None)
    if entry is None:
        raise ToolError("E_UNKNOWN_ACCOUNT", "额度查询需要一个已配置账号")
    model = adapter.default_model
    if not adapter.reply_only:
        row = executor_policy.read(backend)
        models = catalog.dispatch_models(backend, row, cache_only=True)
        model = next(iter(models), None)
    probe, login_status = _quota_probe_entry(backend, adapter, entry, model)
    accounts.record_quota_observation(backend, account, probe)
    if _auto_reset and probe.get("status") in ("observed", "authenticated") and probe.get("exhausted") is not True:
        accounts._clear_negative_auth_cache(entry)
        dispatch_queue.reset_account(backend, account)
    return {
        "backend": backend,
        "account": account,
        "quota": probe,
        "loginStatus": login_status,
    }


def quota_refresh_all(backend: str) -> dict:
    """Refresh quotas in parallel for all enabled accounts of one backend."""
    adapter = get_backend(backend)
    pool = account_pool(backend, include_disabled=True)
    enabled_ids = [item["account"] for item in pool if item.get("enabled") is not False]
    model = adapter.default_model
    if not adapter.reply_only:
        row = executor_policy.read(backend)
        models = catalog.dispatch_models(backend, row, cache_only=True)
        model = next(iter(models), None)
    if adapter.quota and enabled_ids:
        def _probe_live(account_id: str) -> tuple[str, dict] | None:
            latest = next(
                (row for row in account_pool(backend, include_disabled=True) if row["account"] == account_id),
                None,
            )
            if latest is None or latest.get("enabled") is False:
                return None
            return account_id, _quota_probe_entry(backend, adapter, latest, model)[0]

        with ThreadPoolExecutor(max_workers=min(6, len(enabled_ids))) as pool_exec:
            results = [res for res in pool_exec.map(_probe_live, enabled_ids) if res is not None]
        for acct, probe in results:
            accounts.record_quota_observation(backend, acct, probe)
    return {
        "backend": backend,
        "refreshed": len(enabled_ids) if adapter.quota else 0,
        "accounts": accounts.status_summary(backend, account_pool(backend, include_disabled=True)),
    }


def _refresh_failure(backend: str, account: str, mode: str, status: str, detail: str,
                     *, reason: str | None = None, http_status: int | None = None) -> dict:
    probe = {"status": status, "stage": "credential_refresh", "error": detail}
    if reason:
        probe["reason"] = reason
    if http_status is not None:
        probe["httpStatus"] = http_status
    accounts.record_quota_observation(backend, account, probe)
    login_status = "authentication_required" if status in ("authentication_required", "validation_required", "banned") else "unverified"
    return {
        "backend": backend,
        "account": account,
        "refreshed": False,
        "syncedFromSource": False,
        "mode": mode,
        "status": status,
        "detail": detail,
        "quota": probe,
        "loginStatus": login_status,
    }


def refresh_account_token(backend: str, account: str) -> dict:
    """Explicitly trigger a one-shot token refresh (or read-only external sync) for one account."""
    if not isinstance(account, str) or not account.strip():
        raise ToolError("E_UNKNOWN_ACCOUNT", "刷新 Token 需要一个已配置账号")
    adapter = get_backend(backend)
    if adapter.reply_only:
        raise ToolError("E_BAD_EXECUTOR_SETTINGS", "网页执行者使用浏览器会话，无需刷新 Token")
    pool = account_pool(backend, include_disabled=True)
    entry = next((item for item in pool if item["account"] == account), None)
    if entry is None:
        raise ToolError("E_UNKNOWN_ACCOUNT", "刷新 Token 需要一个已配置账号")

    refresh_info: dict
    if backend in ("workbuddy", "workbuddy_ai"):
        from . import workbuddy_credentials

        region = "global" if backend == "workbuddy_ai" else "cn"
        external_only = accounts.flag_enabled(entry.get("externalRefreshOnly"), False)
        status = workbuddy_credentials.ensure(
            entry,
            region,
            force=True,
            allow_manual_refresh=not external_only,
        )
        mode = "external_sync" if external_only else "http_refresh"
        if status.get("status") != "ready":
            st = str(status.get("status") or "unavailable")
            raw_detail = status.get("error") or status.get("reason")
            detail = str(raw_detail) if raw_detail else _REFRESH_STATUS_MESSAGES.get(st, "刷新失败")
            return _refresh_failure(
                backend, account, mode, st, detail,
                reason=status.get("reason"), http_status=status.get("httpStatus"),
            )
        accounts._clear_negative_auth_cache(entry)
        refresh_info = {
            "refreshed": bool(status.get("refreshed")),
            "syncedFromSource": bool(status.get("syncedFromSource")),
            "mode": mode,
            "status": "ready",
        }
    elif backend == "antigravity":
        from . import antigravity_profile, antigravity_quota

        home = antigravity_profile.home(entry)
        if home is None:
            raise ToolError("E_ACCOUNT_AUTH_REQUIRED", "Antigravity 隔离档案不存在，请重新登录")
        credential = antigravity_profile.credentials(home)
        if antigravity_profile.identity(credential) != entry.get("identityDigest"):
            raise ToolError("E_ACCOUNT_AUTH_REQUIRED", "Antigravity 账号身份不符，无法刷新")
        try:
            antigravity_quota.refresh_credential(credential, home, force=True)
        except antigravity_quota.InvalidRefreshGrant as exc:
            return _refresh_failure(backend, account, "http_refresh", "authentication_required", str(exc), reason="invalid_grant")
        except (OSError, ValueError, http.client.HTTPException) as exc:
            return _refresh_failure(backend, account, "http_refresh", "unavailable", str(exc), reason="refresh_failed")
        refresh_info = {
            "refreshed": True,
            "syncedFromSource": False,
            "mode": "http_refresh",
            "status": "ready",
        }
    else:
        refresh_info = {
            "refreshed": False,
            "syncedFromSource": False,
            "mode": "cli_managed",
            "status": "ready",
            "detail": "该工具由官方 CLI 自动管理登录态，已执行凭据与额度核验",
        }

    probe_result = quota_test(backend, account, _auto_reset=False)
    probe = probe_result.get("quota") or {}
    probe_state = probe.get("status")
    verified_healthy = probe_state in ("observed", "authenticated") and probe.get("exhausted") is not True
    if verified_healthy or (
        (refresh_info.get("refreshed") or refresh_info.get("syncedFromSource"))
        and probe_state not in ("authentication_required", "validation_required", "banned", "identity_unknown")
        and probe.get("exhausted") is not True
    ):
        dispatch_queue.reset_account(backend, account)
    final_status = (
        probe_state
        if probe_state in ("authentication_required", "validation_required", "banned", "identity_unknown")
        or (refresh_info.get("mode") == "cli_managed" and probe_state == "unknown")
        else refresh_info["status"]
    )
    return {
        **probe_result,
        **refresh_info,
        "status": final_status,
    }
