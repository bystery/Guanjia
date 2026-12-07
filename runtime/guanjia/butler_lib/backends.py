"""Explicit registrations for the native executor adapters."""
from functools import cache

from . import (
    backend_antigravity,
    backend_browser,
    backend_codex,
    backend_miaoshou,
    backend_qoder,
    backend_workbuddy,
    backend_zcode,
)

from .accounts import load_pool
from .dispatch_contract import DispatchReceipt, ExecutionProfile, not_sent_refusal

REGISTRY = {
    **backend_workbuddy.BACKENDS,
    **backend_qoder.BACKENDS,
    **backend_codex.BACKENDS,
    **backend_antigravity.BACKENDS,
    **backend_zcode.BACKENDS,
    **backend_miaoshou.BACKENDS,
    **backend_browser.BACKENDS,
}


def get_backend(name: str):
    return REGISTRY[name]


@cache
def credential_filenames() -> frozenset[str]:
    shared = {".auth", ".credentials", "credential-secret", "credential.json",
              "local state", "network", "desktop-auth.lock"}
    return frozenset(shared.union(*(adapter.profile_spec.credential_names
                                    for adapter in REGISTRY.values() if adapter.profile_spec)))


def display_name(name: str) -> str:
    adapter = REGISTRY.get(name)
    return (adapter.display_name if adapter else "") or name


def backend_name(name) -> str | None:
    return name if isinstance(name, str) and name in REGISTRY else None


def backend_scope(name=None) -> list[str]:
    if name is None:
        return sorted(REGISTRY)
    key = backend_name(name)
    if key is None:
        raise ValueError("未知执行者")
    return [key]


def account_pool(backend: str, *, include_disabled: bool = False) -> list:
    adapter = get_backend(backend)
    pool = load_pool(backend, adapter.default_pool(), include_disabled=include_disabled)
    if not adapter.managed_account_selection:
        # This adapter starts the CLI with the host identity and cannot bind account labels.
        pool = [entry for entry in pool if entry["account"] == adapter.default_account]
    elif adapter.native_accounts_only:
        # 只保留有隔离档案的真实账号；default 条目会读取本机桌面凭据，是必须清除的
        # 主机回落通道（缺省池仅由 default_pool() 提供，native-only 时它返回 []）。
        pool = [entry for entry in pool if entry.get("nativeProfile")]
    return pool


def run_order(backend: str, prompt, cwd, run_dir, profile: ExecutionProfile,
             timeout_s: int | None = None, *, attachments=None) -> DispatchReceipt:
    adapter = get_backend(backend)
    run = adapter.managed_run if profile.get("managedSession") else adapter.run
    if run is None:
        return not_sent_refusal("E_NATIVE_SESSION_UNSUPPORTED")
    # 授权附件原样透传到 backend 调用层（keyword-only attachments）。无附件时
    # 保持旧调用形态，兼容未声明该参数的适配器/测试桩。
    if attachments:
        return run(prompt, cwd, run_dir, profile, timeout_s, attachments=attachments)
    return run(prompt, cwd, run_dir, profile, timeout_s)
