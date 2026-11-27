"""Executor policy and account settings shared by both picker transports."""
from . import accounts, catalog, executor_policy, recipes, session_access
from .backends import get_backend
from .tool_errors import ToolError


def configure(backend: str, args: dict, *, session_scope: str | None = None) -> dict:
    adapter = get_backend(backend)
    if adapter.reply_only and any(key in args for key in
                                  ("allowedModels", "rankedModels", "defaultModel", "modelOptions", "model")):
        raise ToolError("E_WEB_DEFAULT_ONLY", "网页版使用网页当前设置，不提供模型或思考档配置")
    pool = recipes.account_pool(backend, include_disabled=True)
    changes = {key: args[key] for key in ("enabled", "allowedModels", "defaultModel", "access",
                                          "preferredAccount", "autoRotate", "maxAccountInFlight")
               if key in args}
    for flag in ("enabled", "autoRotate"):
        if flag in changes and type(changes[flag]) is not bool:
            raise ToolError("E_BAD_EXECUTOR_SETTINGS", f"{flag} 必须是布尔值")
    if "maxAccountInFlight" in changes:
        cap = changes["maxAccountInFlight"]
        if cap is not None and (type(cap) is not int or cap < 0):
            raise ToolError("E_BAD_EXECUTOR_SETTINGS",
                            "maxAccountInFlight 必须为 0（不限）、正整数或 null（恢复默认）")
    if "access" in changes and changes["access"] not in executor_policy.ACCESS_MODES:
        raise ToolError("E_BAD_EXECUTOR_SETTINGS", "请选择完全访问或允许编辑")
    allowed = changes.get("allowedModels")
    if allowed is not None and (not isinstance(allowed, list)
                                or any(not isinstance(item, str) or not item for item in allowed)):
        raise ToolError("E_BAD_EXECUTOR_SETTINGS", "允许模型必须是模型 ID 列表")
    ranked = args.get("rankedModels", False)
    use_as_default = args.get("useAsDefault")
    if type(ranked) is not bool or (use_as_default is not None and type(use_as_default) is not bool):
        raise ToolError("E_BAD_EXECUTOR_SETTINGS", "模型顺序或默认脚手架格式无效")
    if ranked:
        if allowed is None or len(allowed) != len(set(allowed)):
            raise ToolError("E_BAD_EXECUTOR_SETTINGS", "请提供无重复的模型顺序")
        changes.update(defaultModel=allowed[0] if allowed else None, orderedModels=True)
    if use_as_default and (not ranked or not allowed or changes.get("enabled") is False):
        raise ToolError("E_BAD_EXECUTOR_SETTINGS", "默认脚手架至少需要一个启用的模型")
    default = changes.get("defaultModel")
    if default is not None and (not isinstance(default, str) or not default.strip()):
        raise ToolError("E_BAD_EXECUTOR_SETTINGS", "默认模型必须是原生 ID")
    preferred = changes.get("preferredAccount")
    if preferred is not None and (not isinstance(preferred, str)
                                  or preferred not in {str(entry["account"]) for entry in pool
                                                       if entry.get("enabled") is not False}):
        raise ToolError("E_UNKNOWN_ACCOUNT", "首选账号不在已配置的账号池里")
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
        preference_scope = args.get("accountScope", "global")
        if preference_scope not in ("global", "session", "inherit") or (preference_scope != "global" and not session_scope):
            raise ValueError("会话账号偏好须从当前会话的设置页保存")
        if preference_scope != "global":
            local_changes = {key: changes.pop(key) for key in ("preferredAccount", "autoRotate") if key in changes}
            session_access.update_account_policy(session_scope, backend,
                                                 local_changes if preference_scope == "session" else None)
        row = executor_policy.update(backend, changes) if changes else executor_policy.read(backend)
        session_policy = session_access.account_policy(session_scope, backend)
        if ranked and use_as_default is not None:
            selection = catalog.set_selection(backend, row["defaultModel"] if use_as_default else None)
        else:
            selection = catalog.read_selection()
    except (OSError, ValueError, TypeError) as exc:
        raise ToolError("E_BAD_EXECUTOR_SETTINGS", str(exc)) from exc
    model = adapter.default_model if adapter.reply_only else target or row.get("defaultModel") or adapter.default_model
    scope = accounts.quota_scope(model, [entry for entry in pool if entry.get("enabled") is not False])
    quota_account = args.get("quotaAccount")
    if quota_account is not None:
        entry = next((item for item in pool if item["account"] == quota_account), None)
        if entry is None:
            raise ToolError("E_UNKNOWN_ACCOUNT", "额度查询需要一个已配置账号")
        quota = adapter.quota({**entry, "quotaModel": model}) if adapter.quota else {"status": "unsupported"}
        accounts.record_quota_observation(backend, quota_account, quota,
                                          scope=scope if adapter.quota_model_scoped and not entry.get("nativeProfile") else None)
    try:
        ledger = accounts.load_ledger()
    except accounts.AccountLedgerInvalid:
        ledger = {}
        ledger_error = "E_ACCOUNT_LEDGER_INVALID"
    else:
        ledger_error = None
    status = accounts.status_summary(ledger, backend, scope, pool)
    effective_row = {**row, "access": executor_policy.execution_access(row)}
    return {"backend": backend, "settings": {**effective_row, **session_policy}, "globalSettings": effective_row, "selection": selection,
            "sessionAccountPolicy": session_policy, "model": model, "quotaScope": scope,
            "installed": adapter.installed(), "dependenciesReady": adapter.availability()["available"],
            "accountSelection": adapter.managed_account_selection,
            "replyOnlyExecutor": adapter.reply_only,
            "catalogCapabilities": adapter.catalog_policy.panel_options(),
            "permissionOptions": adapter.panel_permissions(),
            "browserLogin": bool(adapter.browser_login and adapter.availability()["available"]),
            "loginProviders": [{"id": provider, "label": label}
                               for provider, label, _ in adapter.browser_login_choices],
            "quotaLedgerError": ledger_error,
            "accounts": status}
