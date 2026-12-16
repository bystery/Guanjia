# -*- coding: utf-8 -*-
"""Executor configuration, account and browser readiness."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import accounts, catalog, executor_policy, session_access
from . import dispatch_contract as contract
from .backends import REGISTRY, account_pool


def backend_status(backend: str, *, queue_snapshot: dict | None = None) -> dict:
    if queue_snapshot is None:
        from . import dispatch_queue

        queue_snapshot = dispatch_queue.snapshot()
    adapter = REGISTRY[backend]
    availability = adapter.availability()
    try:
        pool = account_pool(backend, include_disabled=True)
        pool_error = None
    except (OSError, ValueError):
        pool = []
        pool_error = "E_ACCOUNT_POOL_INVALID"
    policy = executor_policy.read(backend)
    models = catalog.dispatch_models(backend, policy, cache_only=True)
    if adapter.reply_only:
        has_enabled = any(entry.get("enabled") is not False for entry in pool)
        dispatchable = bool(availability.get("available") and has_enabled) and policy.get("enabled") is not False
    else:
        dispatchable = any(row["backend"] == backend and row["admissible"]
                           for row in queue_snapshot["rows"])
    return {
        "wired": True,
        "installed": availability.get("available", False),
        "installReason": availability.get("reason"),
        "missingDependencies": list(availability.get("missing") or ()),
        "defaultModel": next(iter(models), None),
        "dispatchable": dispatchable,
        "managedSession": REGISTRY[backend].supports_managed_session,
        "replyOnlyExecutor": REGISTRY[backend].reply_only,
        "accountSelection": REGISTRY[backend].managed_account_selection,
        "managedEfforts": REGISTRY[backend].managed_efforts,
        "accountPoolError": pool_error,
        "accounts": accounts.status_summary(backend, pool, queue_snapshot=queue_snapshot),
    }


CDP_NOT_CONNECTED = "browser_not_connected"
CDP_UNVERIFIED = "connected_unverified"
CDP_BLOCKED = "page_blocked"
CDP_READY = "send_receive_ready"


def browser_setup_command(
    *, info: dict | None = None, conflict: str | None = None, check_conflict: bool = True
) -> str | None:
    from butler_lib import browser_profile
    from butler_lib.install_paths import saved_paths
    from butler_lib.setup_probe import BROWSER_EXE

    if info is None:
        info = BROWSER_EXE.inspect(saved_paths())
    if not info.get("verified"):
        return None
    value = Path(info["value"])
    if value.name.lower() not in ("chrome.exe", "msedge.exe"):
        return None
    if conflict is None and check_conflict:
        conflict = browser_profile.conflict(value)
    if conflict:
        return None
    try:
        from butler_lib.web_browser.transport import debug_port

        port = debug_port()
    except (OSError, ValueError):
        return None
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
        command = browser_setup_command(info=info, conflict=mismatch, check_conflict=False)
        if command:
            return {
                "tier": CDP_NOT_CONNECTED,
                "reason": "调试浏览器未启动（不影响已保存的登录会话）",
                "command": command,
                "userAction": "在管家面板点「打开浏览器」以调试模式启动专属档案（已登录会话会自动保留），或直接执行 command 字段中的命令",
            }
        return {
            "tier": CDP_NOT_CONNECTED,
            "reason": "调试浏览器未启动（不影响已保存的登录会话）",
            "userAction": "在管家面板点「打开浏览器」以调试模式启动专属档案，或用 --remote-debugging-port=9333 --user-data-dir=<独立档案目录> 启动 Chrome/Edge 后重试",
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
    from . import db, runs_store

    with db.connect() as conn:
        row = conn.execute(
            "SELECT receipt_json FROM runs WHERE backend=? AND receipt_json IS NOT NULL ORDER BY finished_at DESC LIMIT 1",
            (backend,),
        ).fetchone()
    return web_dispatch_tier(runs_store.decode(row["receipt_json"])) if row is not None else None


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
            missing = status.get("missingDependencies") or ()
            if any(Path(item).stem.lower() == "node" or str(item).lower() == "node" for item in missing):
                return {
                    "state": "blocked",
                    "reason": "未检测到 Node.js（网页执行者需要 Node.js 22+）",
                    "userAction": "安装 Node.js 22+ 并确保 node 在 PATH 中（或配置 GUANJIA_NODE）后重试",
                }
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
    if not rows:
        return {"state": "blocked", "reason": "尚未配置账号", "userAction": "在管家设置点击「新增账号」完成登录"}
    if all(isinstance(a, dict) and a.get("enabled") is False for a in rows):
        return {"state": "blocked", "reason": "账号已全部停用", "userAction": "在管家设置启用或添加账号"}
    policy = executor_policy.read(name)
    policy_denial = executor_policy.denies(policy, policy.get("defaultModel"))
    if policy_denial == "E_EXECUTOR_DISABLED":
        return {"state": "blocked", "reason": "执行者策略已停用", "userAction": "在管家设置重新启用该执行者"}
    if policy_denial == "E_MODEL_NOT_ALLOWED":
        return {"state": "blocked", "reason": "模型配置为空或默认模型被排除", "userAction": "点击右上角「模型配置」添加或调整默认模型"}
    return {"state": "blocked", "reason": "暂无可用账号（凭据缺失或处于冷却/跳过中）", "userAction": "在管家设置重新登录、启用账号或解除跳过"}


def all_backend_readiness(
    queue_snapshot: dict | None = None,
    *,
    backends: list[str] | tuple[str, ...] | None = None,
) -> list[tuple[str, dict, dict]]:
    """Compute (name, status, readiness) concurrently for registered executors."""
    if queue_snapshot is None:
        from . import dispatch_queue

        queue_snapshot = dispatch_queue.snapshot()

    def _row(name: str) -> tuple[str, dict, dict]:
        denial = session_access.denial(name)
        status = backend_status(name, queue_snapshot=queue_snapshot)
        readiness = backend_readiness(name, status, session_denial=denial)
        return name, status, readiness

    targets = sorted(REGISTRY) if backends is None else list(backends)
    with ThreadPoolExecutor(max_workers=max(1, len(targets))) as pool:
        return list(pool.map(_row, targets))
