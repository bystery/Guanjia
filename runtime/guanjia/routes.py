# -*- coding: utf-8 -*-
"""Thin execution facade: readiness, execution entry, notifications, and public helpers."""
from __future__ import annotations

import json
import time
from pathlib import Path

from butler_lib import accounts, acceptance, executor_policy, orders, parent_chain, recipes
from butler_lib import dispatch_contract as contract
from butler_lib.backends import REGISTRY
from butler_lib.mcp_dispatch_runner import orchestrate_order
from butler_lib.runtime_config import runs_root
from butler_lib.storage import file_lock, now_iso, read_journal, write_json

def _notify(chain: dict, task_dir: Path, accepted: bool) -> dict:
    ndir = runs_root() / "notifications"
    ndir.mkdir(parents=True, exist_ok=True)
    j = ndir / "journal.jsonl"
    with file_lock(j.with_suffix(".lock")):
        seq = 0
        if j.exists():
            for line in j.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and isinstance(entry.get("seq"), int):
                    seq = max(seq, entry["seq"])
        seq += 1
        nid = f"notif-{seq}-{chain['order']['runId']}"
        state = contract.dispatch_state(chain.get("receipt") or {})
        site_failed = contract.site_terminal_failure(chain.get("receipt") or {})
        notif = {
            "notificationId": nid,
            "eventId": chain["order"]["turnId"],
            "type": (
                "turn_completed"
                if accepted
                else "turn_cancelled"
                if state == contract.CANCELLED
                else "turn_failed"
                if site_failed
                else "turn_unknown"
                if state == contract.UNKNOWN
                else "turn_failed"
            ),
            "seq": seq,
            "createdAt": now_iso(),
            "consumed": False,
            "source": "butler-entry",
            "cwd": str(task_dir),
            "payload": {
                "backend": (chain.get("receipt") or {}).get(
                    "backend", (chain.get("order") or {}).get("backend")
                ),
                "model": (chain.get("receipt") or {}).get(
                    "requestedModel", (chain.get("order") or {}).get("butler", {}).get("model")
                ),
            },
        }
        write_json(ndir / f"{nid}.json", notif)
        with j.open("a", encoding="utf-8") as f:
            f.write(json.dumps(notif, ensure_ascii=False) + "\n")
    return notif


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
    availability = recipes.check_availability(backend)
    try:
        pool = recipes.account_pool(backend)
        pool_error = None
    except (OSError, ValueError):
        pool = []
        pool_error = "E_ACCOUNT_POOL_INVALID"
    try:
        policy = executor_policy.read(backend)
    except (OSError, ValueError):
        policy = {"enabled": False}
    adapter = REGISTRY[backend]
    model = (
        adapter.default_model
        if adapter.reply_only
        else policy.get("defaultModel") or recipes.execution_profile(backend, {})["model"]
    )
    return {
        "wired": True,
        "installed": availability.get("available", False),
        "defaultModel": model,
        "dispatchable": bool(availability.get("available"))
        and (
            policy.get("enabled") is not False
            if adapter.reply_only
            else not executor_policy.denies(policy, model)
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
    from butler_lib.install_paths import _saved
    from butler_lib.setup_probe import BROWSER_EXE

    info = BROWSER_EXE.inspect(_saved())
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
        from butler_lib.install_paths import _saved
        from butler_lib.setup_probe import BROWSER_EXE

        info = BROWSER_EXE.inspect(_saved())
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
    return {"state": "blocked", "reason": "暂无可用账号或默认模型被停用", "userAction": "在管家设置登录/启用账号，或调整默认模型"}


def _reject(code: str, errors: list | None = None) -> dict:
    return {"accepted": False, "error": code, "errors": errors or [], "one_line_report": f"派工未执行（{code}）。"}


def execute(order: dict, timeout_s: int | None = None) -> dict:
    ok, errors = orders.validate_order(order)
    if not ok:
        return _reject("order_invalid", errors)
    backend = order["backend"]
    if error := orders.validate_options(order, backend):
        return _reject(error)
    ok, errors = orders.validate_order_contract(order)
    if not ok:
        return _reject(errors[0]["code"], errors)
    if order.get("parentRunId"):
        try:
            parent_chain.validate_parent(runs_root(), order["parentRunId"], order)
        except ValueError as exc:
            return _reject("E_PARENT_RUN_INVALID", [{"code": str(exc)}])
    if not Path(order["cwd"]).is_dir():
        return _reject("E_CWD_MISSING", [{"code": "E_CWD_MISSING", "detail": f"工作目录不存在（execute 不自动创建目录）: {order['cwd']}"}])

    run_dir = runs_root() / order["runId"]
    if (run_dir / ".dispatch-started").exists():
        return {**_reject("E_DUPLICATE_REQUEST"), "same_run": True}
    unique, prior = orders.check_duplicate_request(order, runs_root())
    if not unique:
        return _reject("E_DUPLICATE_REQUEST", [{"prior": prior}])
    run_dir.mkdir(parents=True, exist_ok=True)
    try:
        (run_dir / ".dispatch-started").touch(exist_ok=False)
    except FileExistsError:
        return {**_reject("E_DUPLICATE_REQUEST"), "same_run": True}

    prompt = Path(order["promptFile"]).read_text(encoding="utf-8")
    before = acceptance.snapshot_expected(order)
    started = time.time()
    if order.get("parentRunId"):
        parent_chain.register_child(runs_root(), order["parentRunId"], order["runId"])
    orders.record_dispatch(order, runs_root())

    receipt = orchestrate_order(order, run_dir, prompt, timeout_s=timeout_s)
    write_json(run_dir / "receipt.json", receipt)
    state = contract.dispatch_state(receipt)
    declared = acceptance.has_declared_acceptance(order)
    if declared:
        acc = acceptance.accept_order(order, run_dir, before, receipt=receipt)
    elif receipt["accepted"] and order.get("goal"):
        acc = acceptance.accept_order(order, run_dir, before, receipt=receipt)
    elif receipt["accepted"]:
        acc = acceptance.scan_workspace_artifacts(Path(order["cwd"]), order["butler"], started)
        acc["submitted"] = True
    else:
        acc = {"pass": False, "submitted": False, "artifacts": [], "pass_basis": "not_accepted"}

    accepted = bool(acc["pass"]) and state in (contract.COMPLETED, contract.UNKNOWN)
    uncertain = contract.delivery_uncertain(receipt)
    error = None
    if not accepted:
        if state == contract.UNKNOWN and uncertain:
            error = contract.DELIVERY_UNCERTAIN
        elif state == contract.UNKNOWN:
            error = "E_EXECUTION_UNKNOWN"
        else:
            error = receipt.get("error_code") or "E_ACCEPTANCE_FAILED"
    usage = {"cost_usd": "unknown", "credits": "unknown", **(receipt.get("usage") or {})}
    if accepted and uncertain:
        report = f"{receipt['backend']}：产物已验证，但原生回复未被本地证实（可继续查询同一 runId 只读补证，不要重新派工）。"
    elif accepted and state == contract.UNKNOWN:
        report = f"{receipt['backend']}：产物已验证，执行终态未确认（可继续查询同一 runId）。"
    elif accepted and acc.get("verified", True) is None:
        report = f"{receipt['backend']}：原生回复已收到。"
    elif accepted:
        report = f"{receipt['backend']}：验收通过。"
    elif uncertain:
        report = f"{receipt['backend']}：已确认发送，结果未被本地证实（{error}）；继续查询同一 runId 只读补证，不要重新派工。"
    else:
        human = str(receipt.get("error") or "").strip()
        report = f"{receipt['backend']}：未验收通过（{error}{'：' + human if human else ''}）。"

    integrity = acceptance.reply_integrity(receipt)
    if accepted and integrity == "partial":
        report += "；原生回复为流式累计残缺文本（replyComplete=false），回复须人工核对"
    elif accepted and integrity == "empty":
        report += "；原生无文本回复，回复完整性未证实"
    report += f" 费用 cost_usd={usage['cost_usd']}，credits={usage['credits']}。"
    chain = {
        "schema": "butler-entry-execution/1",
        "order": order,
        "receipt": receipt,
        "reply": receipt.get("reply"),
        "usage": usage,
        "native_session_id": receipt.get("nativeSessionId") or receipt.get("native_session_id"),
        "accepted": accepted,
        "acceptance": acc,
        "error": error,
        "deliveryUncertain": uncertain,
        "one_line_report": report,
        "finished_at": now_iso(),
        **({"parentRunId": order["parentRunId"]} if order.get("parentRunId") else {}),
    }
    chain["notification"] = _notify(chain, Path(order["cwd"]), accepted)
    return chain
