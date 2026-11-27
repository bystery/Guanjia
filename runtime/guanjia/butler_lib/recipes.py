"""Compatibility entry points for invoking the registered backends."""
from __future__ import annotations

from . import accounts, executor_policy
from .backends import REGISTRY, get_backend
from .dispatch_contract import AccountBinding, DispatchReceipt, ExecutionProfile

def check_availability(route: str) -> dict:
    backend = REGISTRY.get(route)
    if backend is None:
        return {"available": False, "reason": "该执行者路线尚未接入，暂不可用"}
    return backend.availability()

def execution_profile(backend: str, options: dict, account: AccountBinding | None = None) -> ExecutionProfile:
    model = str(options.get("model") or "").strip() or get_backend(backend).default_model
    entry = account if isinstance(account, dict) else {"account": "default"}
    profile: ExecutionProfile = {"account": str(entry.get("account") or "default"),
               "accountEntry": entry, "model": model,
               "effort": options.get("effort", "product_default"),
               "access": executor_policy.execution_access({}, options.get("access"))}
    if options.get("contextWindow"):
        profile["contextWindow"] = options["contextWindow"]
    if options.get("managedSession"):
        profile.update(managedSession=True, nativeSessionId=options.get("nativeSessionId"),
                       managedSessionId=options.get("managedSessionId"),
                       managedCredentialFingerprint=options.get("managedCredentialFingerprint"),
                       managedPreviousRunId=options.get("managedPreviousRunId"),
                       round=options.get("round"))
    elif get_backend(backend).reply_only:
  # 网页继续对话不是 managed CLI 会话（reply_only 无 managed_run，
  # continueFrom/managedSession 不适用）：order 携带 conversationId/targetId
  # 直接透传。conversationId 即已记录的会话 URL（nativeSessionId 语义）。
        conversation = options.get("conversationId") or options.get("nativeSessionId")
        if conversation:
            profile["nativeSessionId"] = conversation
        if options.get("targetId"):
            profile["targetId"] = options["targetId"]
        if options.get("managedPreviousRunId"):
            profile["managedPreviousRunId"] = options["managedPreviousRunId"]
    return profile

def account_pool(backend: str, *, include_disabled: bool = False) -> list:
    adapter = get_backend(backend)
    pool = accounts.load_pool(backend, adapter.default_pool(), include_disabled=include_disabled)
    if not adapter.managed_account_selection:
  # This adapter starts the CLI with the host identity and cannot bind account labels.
        pool = [entry for entry in pool if entry["account"] == adapter.default_account]
    elif adapter.native_accounts_only:
  # 只保留有隔离档案的真实账号；default 条目会读取本机桌面凭据，是必须清除的
  # 主机回落通道（缺省池仅由 default_pool() 提供，native-only 时它返回 []）。
        pool = [entry for entry in pool if entry.get("nativeProfile")]
    return pool

def dispatch(route: str, prompt, cwd, run_dir, profile: ExecutionProfile,
             timeout_s: int | None = None, *, attachments=None) -> DispatchReceipt:
    adapter = get_backend(route)
    run = adapter.managed_run if profile.get("managedSession") else adapter.run
    if run is None:
        return {"accepted": False, "dispatchState": "not_sent",
                "error_code": "E_NATIVE_SESSION_UNSUPPORTED"}
  # 授权附件原样透传到 backend 调用层（keyword-only attachments）。无附件时
  # 保持旧调用形态，兼容未声明该参数的适配器/测试桩。
    if attachments:
        return run(prompt, cwd, run_dir, profile, timeout_s, attachments=attachments)
    return run(prompt, cwd, run_dir, profile, timeout_s)
