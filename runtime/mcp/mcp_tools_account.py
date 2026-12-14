# -*- coding: utf-8 -*-
"""MCP tools: account, model catalog, probe, and configuration panel."""
from __future__ import annotations

import os
import secrets
import subprocess
import sys
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from butler_lib import readiness as executor_readiness
from butler_lib import (
    accounts,
    browser_profile,
    catalog,
    dispatch_queue,
    executor_settings,
    native_clipboard,
    runtime_config,
    session_access,
    setup_probe,
)
from butler_lib.backend_browser import SITE_ADAPTERS
from butler_lib.backends import REGISTRY, backend_name, backend_scope, display_name, get_backend
from butler_lib.picker_http import LocalPicker
from butler_lib.tool_errors import ToolError as _ToolError

from .mcp_context import McpContext, require

_BROWSER_COLD_START_SECONDS = 15
_BROWSER_READY_POLL_SECONDS = 0.25

PICKER_ACTION_NAMES = (
    "init",
    "models",
    "probe",
    "session-access",
    "account",
    "quota-test",
    "quota-refresh-all",
    "login",
    "settings",
    "manual-path",
    "browser-start",
    "queue-snapshot",
    "queue-set-config",
    "queue-reset-account",
)


def _wait_browser_ready(
    transport,
    *,
    seconds=_BROWSER_COLD_START_SECONDS,
    interval=_BROWSER_READY_POLL_SECONDS,
    clock=time.monotonic,
    sleep=time.sleep,
) -> bool:
    deadline = clock() + seconds
    while clock() < deadline:
        if transport.browser_ready():
            return True
        sleep(interval)
    return False


def _catalog_backend(args: dict) -> str:
    backend = backend_name(require(args, "backend"))
    if backend is None:
        raise _ToolError("E_UNKNOWN_BACKEND", "未知脚手架")
    return backend


def _upload_capability(backend: str):
    cap = getattr(get_backend(backend), "upload_capability", None)
    if not isinstance(cap, dict) and backend.endswith("_web"):
        site_adapter = SITE_ADAPTERS.get(backend.removesuffix("_web"))
        cap = getattr(site_adapter, "upload_capability", None)
    return cap if isinstance(cap, dict) and cap else None


def _capability_block(backend: str) -> dict:
    adapter = get_backend(backend)
    cap = _upload_capability(backend) or {}
    return {
        "managedSession": adapter.managed_run is not None,
        "replyOnlyExecutor": bool(adapter.reply_only),
        "attachments": (
            {
                "supported": cap.get("supported"),
                "nativeUpload": cap.get("native_upload"),
                "inlineText": cap.get("inline_text"),
                "inlineTextMaxBytes": cap.get("inline_text_max_total_bytes"),
                "reason": cap.get("reason") or None,
            }
            if cap
            else None
        ),
    }


def _readiness_entry(key: str, queue_snapshot: dict) -> dict:
    denial = session_access.denial(key)
    status = executor_readiness.backend_status(key, queue_snapshot=queue_snapshot)
    return {"id": key, **executor_readiness.backend_readiness(key, status, session_denial=denial)}


def _readiness_entries() -> list:
    queue_snapshot = dispatch_queue.snapshot()
    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(lambda key: _readiness_entry(key, queue_snapshot), sorted(REGISTRY)))


def _save_session_access(args: dict) -> dict:
    allowed = args.get("allowed")
    if not isinstance(allowed, list) or any(backend_name(item) is None for item in allowed):
        raise ValueError("请勾选受支持的脚手架")
    saved = session_access.update_allowed([backend_name(item) for item in allowed])
    return {"sessionAllowed": saved, "readiness": _readiness_entries()}


def _account_text(args: dict, field: str, limit: int) -> str:
    value = args.get(field, "")
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"{field} 长度最多 {limit} 字")
    return value.strip()


def _edit_account(args: dict) -> dict:
    backend = backend_name(args.get("backend"))
    account = args.get("account")
    if not backend or not isinstance(account, str) or not account:
        raise ValueError("请选择有效账号")
    adapter = get_backend(backend)
    if args.get("operation") == "remove":
        accounts.remove_account(backend, adapter.default_pool(), account)
        return {"saved": True, "removed": True}
    changes = {key: _account_text(args, key, limit) for key, limit in (("nickname", 80), ("note", 240)) if key in args}
    if "enabled" in args:
        if type(args["enabled"]) is not bool:
            raise ValueError("账号状态只能是启用或停用")
        changes["enabled"] = args["enabled"]
    accounts.save_account(backend, adapter.default_pool(), account, changes)
    return {"saved": True}


def _account_login(ctx: McpContext, args: dict) -> dict:
    action = args.get("operation")
    if action == "active":
        return ctx.login_jobs.request({"operation": action})
    if action == "start":
        backend = backend_name(args.get("backend"))
        adapter = get_backend(backend) if backend else None
        provider = args.get("provider")
        if provider is not None and not isinstance(provider, str):
            raise ValueError("请选择有效的登录平台")
        login, provider = adapter.select_browser_login(provider) if adapter else (None, None)
        if not login or not adapter.availability()["available"]:
            raise ValueError("当前脚手架没有可用的网页登录入口")
        return ctx.login_jobs.request(
            {
                "operation": action,
                "backend": backend,
                "nickname": _account_text(args, "nickname", 80),
                **({"provider": provider} if provider else {}),
            },
        )
    reference = args.get("id")
    if action == "copy-link" and isinstance(reference, str):
        job = ctx.login_jobs.request({"operation": "status", "id": reference})
        link = job.get("loginUrl")
        if job.get("state") != "pending" or not isinstance(link, str) or not link.startswith("https://"):
            raise ValueError("授权链接已失效，请重新发起登录")
        try:
            return {"copied": native_clipboard.copy_text(link)}
        except (OSError, UnicodeEncodeError):
            return {"copied": False}
    if action in ("status", "cancel", "ack", "retry-save") and isinstance(reference, str):
        return ctx.login_jobs.request({"operation": action, "id": reference})
    raise ValueError("无效的登录请求")


def _tool_models(args: dict) -> dict:
    refresh = args.get("refresh", False)
    cache_only = args.get("cacheOnly", False)
    if not isinstance(refresh, bool) or not isinstance(cache_only, bool) or (refresh and cache_only):
        raise _ToolError("E_BAD_REFRESH_MODE", "refresh 和 cacheOnly 必须为布尔值，且不能同时启用")
    backend = _catalog_backend(args)
    return {**catalog.snapshot(backend, refresh=refresh, cache_only=cache_only), **_capability_block(backend)}


def _executor_row(key: str) -> dict:
    adapter = get_backend(key)
    available = adapter.availability()["available"]
    return {
        "id": key,
        "label": display_name(key),
        "installed": adapter.installed(),
        "installKeys": (["GUANJIA_BROWSER_EXECUTABLE"] if adapter.reply_only else [item.key for item in adapter.install_paths]),
        **executor_settings.form_capabilities(adapter, available=available),
        "dependenciesReady": available,
    }


def _picker_state(backend: str | None = None) -> dict:
    keys = backend_scope()
    targets = keys if backend is None else backend_scope(backend)
    queue_snapshot = dispatch_queue.snapshot()
    with ThreadPoolExecutor(max_workers=16) as pool:
        readiness_futures = [pool.submit(_readiness_entry, key, queue_snapshot) for key in targets]
        executor_futures = [pool.submit(_executor_row, key) for key in targets]
        readiness = [f.result() for f in readiness_futures]
        executors = [f.result() for f in executor_futures]
    return {
        "readiness": readiness,
        "backends": keys,
        **runtime_config.host_identity(),
        "executors": executors,
        "sessionAllowed": session_access.read_allowed(),
        "textTools": {"list": "guanjia_models", "probe": "guanjia_probe"},
        "queue": queue_snapshot,
    }


def _picker_call(handler, args: dict) -> dict:
    try:
        return handler(args)
    except _ToolError as exc:
        return {"error": exc.code, "detail": exc.detail, "isError": True, **(exc.extra or {})}


def _tool_executor_settings(args: dict) -> dict:
    return executor_settings.configure(_catalog_backend(args), args)


def _tool_quota_test(args: dict) -> dict:
    return executor_settings.quota_test(_catalog_backend(args), require(args, "account"))


def _tool_quota_refresh_all(args: dict) -> dict:
    return executor_settings.quota_refresh_all(_catalog_backend(args))


def _picker_start_browser(args: dict) -> dict:
    from butler_lib.dispatch_contract import DIRECT_WEB_BACKENDS

    route = backend_name(args.get("backend"))
    if route not in DIRECT_WEB_BACKENDS:
        raise ValueError("仅网页执行者可以打开浏览器")
    if os.name != "nt":
        raise ValueError("外部浏览器启动目前仅支持 Windows")
    from butler_lib.install_paths import saved_paths
    from butler_lib.web_browser import transport

    info = setup_probe.BROWSER_EXE.inspect(saved_paths())
    exe = Path(info.get("value") or "")
    if not info.get("verified") or not exe.is_file() or exe.name.lower() not in ("chrome.exe", "msedge.exe"):
        raise ValueError("尚未找到 Chrome 或 Edge，请点击左侧文件夹指定浏览器安装目录")
    profile = browser_profile.PROFILE_DIR
    profile.mkdir(parents=True, exist_ok=True)
    mismatch = browser_profile.conflict(exe, profile)
    if mismatch:
        raise ValueError(mismatch)
    browser_profile.claim(profile, exe)
    port = transport.debug_port()
    site_url = "https://gemini.google.com/app" if route == "gemini_web" else "https://chat.deepseek.com/"
    was_ready = transport.browser_ready()
    cmd = [str(exe), f"--remote-debugging-port={port}", f"--user-data-dir={profile}", "--no-first-run", site_url]
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        process = subprocess.Popen(
            cmd,
            shell=False,
            cwd=str(exe.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=flags,
        )
    except OSError as error:
        raise ValueError(f"外部浏览器启动失败：{error}") from error
    connected = True if was_ready else _wait_browser_ready(transport)
    if not connected and process.poll() is not None:
        raise ValueError(
            "该专属档案已有浏览器窗口在运行但未开启调试端口。"
            "请先关闭占用 ~/.guanjia-browser 的浏览器窗口，再点击「打开浏览器」重试"
        )
    hint = None if connected else "浏览器已启动但调试端口未就绪：若已有该档案的旧窗口，请先关闭后重试"
    return {
        "started": True,
        "openedExternal": True,
        "connected": connected,
        "pid": process.pid,
        "port": port,
        **({"hint": hint} if hint else {}),
    }


def _set_queue_config(values: dict) -> dict:
    patch = values.get("patch")
    if not isinstance(patch, dict):
        raise ValueError("patch 必须是 JSON object")
    return dispatch_queue.set_config(patch)


def _reset_queue_account(values: dict) -> dict:
    backend, account = values.get("backend"), values.get("account")
    if not isinstance(backend, str) or not backend or not isinstance(account, str) or not account:
        raise ValueError("请提供有效的执行者与账号")
    return dispatch_queue.reset_account(backend, account)


def picker_actions(ctx: McpContext) -> dict:
    return {
        "init": lambda values: _picker_state(values.get("backend")),
        "models": lambda values: _picker_call(_tool_models, values),
        "settings": lambda values: _picker_call(_tool_executor_settings, values),
        "probe": lambda values: _picker_call(_tool_probe, values),
        "manual-path": lambda values: setup_probe.manual_paths(values.get("overrides", {})),
        "browser-start": _picker_start_browser,
        "session-access": _save_session_access,
        "account": _edit_account,
        "quota-test": lambda values: _picker_call(_tool_quota_test, values),
        "quota-refresh-all": lambda values: _picker_call(_tool_quota_refresh_all, values),
        "login": lambda values: _account_login(ctx, values),
        "queue-snapshot": lambda _values: dispatch_queue.snapshot(),
        "queue-set-config": _set_queue_config,
        "queue-reset-account": _reset_queue_account,
    }


def ensure_panel(ctx: McpContext):
    with ctx.picker_start_lock:
        with ctx.local_picker_lock:
            picker = ctx.local_picker
        if picker is None or picker.key is None:
            picker, reused = LocalPicker.attach_or_create(ctx.picker_page, picker_actions(ctx))
            if reused:
                sys.stderr.write(f"已有健康的管家面板在 {picker.url} 运行，复用\n")
            else:
                with ctx.local_picker_lock:
                    ctx.local_picker = picker
        return picker


def _tool_panel(ctx: McpContext, args: dict) -> dict:
    picker = ensure_panel(ctx)
    open_browser = args.get("openBrowser", True)
    if type(open_browser) is not bool:
        raise _ToolError("E_BAD_PANEL_ARGS", "openBrowser 必须是布尔值")
    if not open_browser or os.environ.get("GUANJIA_PANEL_NO_OPEN") == "1":
        return {"panelUrl": picker.url, "opened": False}
    try:
        if os.name == "nt":
            os.startfile(picker.url)
            opened = True
        else:
            opened = bool(webbrowser.open(picker.url))
    except OSError as exc:
        return {"panelUrl": picker.url, "opened": False, "openError": str(exc)}
    return {"panelUrl": picker.url, "opened": opened}


def _tool_picker(ctx: McpContext, args: dict) -> dict:
    picker = ensure_panel(ctx)
    return {
        **_picker_state(),
        "panelUrl": picker.url,
        **({"panelKey": picker.key} if picker.key else {}),
        "openHint": "在本机浏览器打开面板。",
    }


def _tool_picker_action(ctx: McpContext, args: dict) -> dict:
    key, name, values = args.get("key"), args.get("action"), args.get("args")
    if not isinstance(key, str) or not isinstance(values, dict) or name not in PICKER_ACTION_NAMES:
        raise _ToolError("E_PICKER_ACTION", "无效的面板操作")
    if name == "init" and values.get("backend") is not None:
        try:
            backend_scope(values["backend"])
        except ValueError as exc:
            raise _ToolError("E_BAD_BACKEND", "未知执行者") from exc
    with ctx.local_picker_lock:
        picker = ctx.local_picker
    if picker is not None and picker.key is None:
        return {
            "isError": True,
            "error": "E_PICKER_REUSED",
            "panelUrl": picker.url,
            "reused": True,
            "openHint": "已有运行中的管家面板，请直接访问 panelUrl 操作。",
        }
    if picker is None or not secrets.compare_digest(picker.key, key):
        raise _ToolError("E_PICKER_SCOPE", "面板链接已失效，请重新打开设置")
    try:
        return picker.actions[name](values)
    except ValueError as exc:
        raise _ToolError("E_PANEL_INPUT_INVALID", str(exc)) from exc


def _tool_probe(args: dict) -> dict:
    apply = args.get("apply", False)
    if not isinstance(apply, bool):
        raise _ToolError("E_BAD_PROBE_MODE", "apply 必须为 true 或 false")
    backend = args.get("backend")
    if backend is not None:
        normalized = backend_name(backend)
        if normalized is None:
            raise _ToolError("E_BAD_BACKEND", "未知执行者")
        backend = normalized
    result = setup_probe.run(apply=apply, backend=backend)
    key = backend_name(backend) if backend is not None else None
    if not isinstance(result, dict):
        return result
    keys = [key] if key else sorted(REGISTRY)
    return {**result, "capabilities": {name: _capability_block(name) for name in keys}}
