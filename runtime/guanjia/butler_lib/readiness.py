# -*- coding: utf-8 -*-
"""Executor configuration, account and browser readiness."""
from __future__ import annotations

import json
from pathlib import Path

from . import accounts, catalog, executor_policy
from . import dispatch_contract as contract
from .backends import REGISTRY, account_pool
from .runtime_config import runs_root
from .storage import read_journal


def _queue_serviceable(backend: str, pool: list, adapter) -> bool:
    if adapter.reply_only:
        return bool(pool)
    from butler_lib import dispatch_queue

    rows = {
        (row.get("backend"), row.get("account")): row
        for row in dispatch_queue.snapshot().get("rows", [])
    }
    for entry in pool:
        if entry.get("enabled") is False:
            continue
        row = rows.get((backend, str(entry["account"]))) or {}
        if row.get("status") in ("SKIPPED_12H", "DISABLED"):
            continue
        return True
    return False


def backend_status(backend: str) -> dict:
    adapter = REGISTRY[backend]
    availability = adapter.availability()
    try:
        pool = account_pool(backend)
        pool_error = None
    except (OSError, ValueError):
        pool = []
        pool_error = "E_ACCOUNT_POOL_INVALID"
    try:
        policy = executor_policy.read(backend)
    except (OSError, ValueError):
        policy = {"enabled": False}
    model = (
        adapter.default_model
        if adapter.reply_only
        else next(iter(catalog.dispatch_models(backend, policy, cache_only=True)), None)
    )
    return {
        "wired": True,
        "installed": availability.get("available", False),
        "defaultModel": model,
        "dispatchable": bool(availability.get("available"))
        and (
            policy.get("enabled") is not False
            if adapter.reply_only
            else bool(model) and not executor_policy.denies(policy, model)
        )
        and _queue_serviceable(backend, pool, adapter),
        "managedSession": REGISTRY[backend].managed_run is not None,
        "replyOnlyExecutor": REGISTRY[backend].reply_only,
        "accountSelection": REGISTRY[backend].managed_account_selection,
        "steerSupported": bool(getattr(REGISTRY[backend], "steer_supported", False)),
        "managedEfforts": REGISTRY[backend].managed_efforts,
        "accountPoolError": pool_error,
        "accounts": accounts.status_summary(backend, pool),
    }


CDP_NOT_CONNECTED = "browser_not_connected"
CDP_NOT_LOGGED_IN = "site_not_logged_in"
CDP_UNVERIFIED = "connected_unverified"
CDP_BLOCKED = "page_blocked"
CDP_READY = "send_receive_ready"


def browser_setup_command() -> str | None:
    from butler_lib import browser_profile
    from butler_lib.install_paths import saved_paths
    from butler_lib.setup_probe import BROWSER_EXE

    info = BROWSER_EXE.inspect(saved_paths())
    if not info.get("verified"):
        return None
    value = Path(info["value"])
    if value.name.lower() not in ("chrome.exe", "msedge.exe"):
        return None
    if browser_profile.conflict(value):
        return None
    try:
        from butler_lib.web_browser.transport import debug_port

        port = debug_port()
    except (OSError, ValueError):
        port = 9333
    return f'"{value}" --remote-debugging-port={port} --user-data-dir="{Path.home() / ".guanjia-browser"}"'


def cdp_readiness(installed: bool, account_rows: list) -> dict:
    from butler_lib import browser_profile

    if not installed:
        from butler_lib.install_paths import saved_paths
        from butler_lib.setup_probe import BROWSER_EXE

        info = BROWSER_EXE.inspect(saved_paths())
        mismatch = browser_profile.conflict(Path(info["value"])) if info.get("verified") else None
        if mismatch:
            return {
                "tier": CDP_NOT_CONNECTED,
                "reason": "调试浏览器未启动，且专属档案与当前选定的浏览器品牌不一致",
                "userAction": f"{mismatch}。请改回创建该档案的浏览器；确需换用请删除该档案目录并重新登录",
            }
        command = browser_setup_command()
        if command:
            return {
                "tier": CDP_NOT_CONNECTED,
                "reason": "调试浏览器未启动（不影响已保存的登录会话）",
                "userAction": f"点击「打开浏览器」以调试模式启动专属档案（已登录会话会自动保留）；或复制以下命令手动运行：{command}",
            }
        return {
            "tier": CDP_NOT_CONNECTED,
            "reason": "调试浏览器未启动（不影响已保存的登录会话）",
            "userAction": "点击「打开浏览器」以调试模式启动专属档案；或在同一档案上用 --remote-debugging-port=9333 --user-data-dir=<独立档案目录> 启动 Chrome/Edge 后重试",
        }
    if any(isinstance(a, dict) and a.get("loginStatus") == "authentication_required" for a in account_rows or []):
        return {
            "tier": CDP_NOT_LOGGED_IN,
            "reason": "目标站点认证已失效（真实回执证据）",
            "userAction": "在调试浏览器窗口中登录对应站点后重试",
        }
    return {
        "tier": CDP_UNVERIFIED,
        "reason": "调试端口已连接，收发能力待首轮真实派工核验",
        "userAction": "如尚未登录，先在该浏览器登录对应站点，再派工一次以验证收发",
    }


def web_dispatch_tier(receipt: dict) -> str | None:
    if not isinstance(receipt, dict):
        return None
    state = contract.dispatch_state(receipt)
    if state == contract.COMPLETED and receipt.get("accepted") is True:
        return CDP_READY
    if receipt.get("error_code") in ("E_SITE_BUSY", "E_BROWSER_BLOCKED"):
        return CDP_BLOCKED
    return None


def latest_web_tier(backend: str) -> str | None:
    try:
        root = runs_root()
        for entry in reversed(read_journal(root)):
            if entry.get("backend") != backend:
                continue
            run_id = entry.get("runId")
            if not isinstance(run_id, str) or not run_id:
                continue
            try:
                receipt = json.loads((root / run_id / "receipt.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            return web_dispatch_tier(receipt)
        return None
    except Exception:
        return None


def backend_readiness(name: str, status: dict, *, session_denial: str | None = None) -> dict:
    reply_only = REGISTRY[name].reply_only
    if session_denial is not None:
        return {
            "state": "blocked",
            "reason": "该执行者已在管家面板全局关闭（全局启用清单未包含）",
            "userAction": "打开管家设置，勾选该执行者并保存全局启用清单",
        }
    rows = status.get("accounts") or []
    if not status.get("installed"):
        if reply_only:
            return {"state": "blocked", **cdp_readiness(False, rows)}
        return {"state": "blocked", "reason": f"未检测到 {name} 客户端安装", "userAction": f"安装并登录 {name} 后重试"}
    if reply_only:
        latest = latest_web_tier(name)
        if latest == CDP_READY:
            return {
                "state": "ready",
                "tier": CDP_READY,
                "reason": "真实派工已验证收发（最近一次回执 completed 且 accepted）",
                "userAction": None,
            }
        if latest == CDP_BLOCKED:
            return {
                "state": "blocked",
                "tier": CDP_BLOCKED,
                "reason": "最近一次真实派工被站点阻挡（站点繁忙或页面拦截）",
                "userAction": "在调试浏览器中打开目标站点，确认无验证码/风控拦截后重试派工",
            }
        tier = cdp_readiness(True, rows)
        state = "unverified" if tier["tier"] == CDP_UNVERIFIED else "blocked"
        return {"state": state, **tier}
    if status.get("dispatchable"):
        return {"state": "ready", "reason": "已安装，可直接派工", "userAction": None}
    if rows and all(isinstance(a, dict) and a.get("loginStatus") == "authentication_required" for a in rows):
        return {"state": "blocked", "reason": f"{name} 未登录", "userAction": f"登录 {name} 后重试"}
    if rows and all(isinstance(a, dict) and a.get("enabled") is False for a in rows):
        return {"state": "blocked", "reason": "账号已全部停用", "userAction": "在管家设置启用或添加账号"}
    if rows and not status.get("defaultModel"):
        return {"state": "unverified", "reason": "尚未发现可派工模型", "userAction": "在管家设置刷新目录并选择模型"}
    return {"state": "blocked", "reason": "暂无可用账号或默认模型被停用", "userAction": "在管家设置登录/启用账号，或调整默认模型"}
