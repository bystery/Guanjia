# -*- coding: utf-8 -*-
"""MCP 工具职责模块：账号、模型选择与配置面板。

工具：guanjia_models / guanjia_set_selection / guanjia_executor_settings /
guanjia_model_picker / guanjia_picker_models / guanjia_picker_action /
guanjia_probe / guanjia_prepare_project。
内聚职责：执行者目录/选择/设置、账号编辑与网页登录、本机配置面板、
安装探测与项目规则准备。

共享助手（会话归属/允许根/分离启动/面板连接态）在 mcp_server；本模块在调用时
`import mcp_server as srv` 晚绑定——无循环导入，且对 mcp_server 属性的
测试补丁对本模块可见。_local_pickers 连接态由 mcp_server 持有（_session_scope
依赖它），本模块只读写。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import routes
from butler_lib import (accounts, catalog, executor_policy, login_broker,
                        mcp_executor_settings, native_clipboard, project_rules,
                        runtime_config, session_access, setup_probe)
from butler_lib.backend_browser import SITE_ADAPTERS
from butler_lib.backends import display_name, get_backend
from butler_lib.path_security import realpath as _realpath, within as _within
from butler_lib.picker_http import LocalPicker
from butler_lib.tool_errors import ToolError as _ToolError

_BROWSER_COLD_START_SECONDS = 15
_BROWSER_READY_POLL_SECONDS = 0.25


def _wait_browser_ready(transport, *, seconds=_BROWSER_COLD_START_SECONDS,
                        interval=_BROWSER_READY_POLL_SECONDS, clock=time.monotonic,
                        sleep=time.sleep) -> bool:
    """Chrome/Edge 冷启动窗口；持续轮询，避免短暂未连接误报。"""
    deadline = clock() + seconds
    while clock() < deadline:
        if transport.browser_ready():
            return True
        sleep(interval)
    return False


def _spawn_login_runner(cmd):
    """登录 broker 的分离启动（晚绑定 mcp_server 共享助手，补丁可见）。"""
    import mcp_server as srv
    # LoginBroker 按进程句柄消费（poll/terminate/wait），只取进程，脱离诊断无消费方。
    proc, _ = srv._spawn_runner_detached(
        cmd, runtime_config.data_dir() / "login-broker.log", extra_env=srv._runner_extra_env())
    return proc


_login_jobs = login_broker.LoginBroker(_spawn_login_runner)


def _catalog_backend(args: dict) -> str:
    import mcp_server as srv
    backend = routes.backend_name(srv._require(args, "backend"))
    if backend is None:
        raise _ToolError("E_UNKNOWN_BACKEND", "未知脚手架")
    return backend


def _upload_capability(backend: str):
    """附件通路声明：网页执行者挂在站点适配器类上（SITE_ADAPTERS，与
    guanjia_stop 的 cancellable 判定同源），CLI 执行者未声明 → None。"""
    cap = getattr(get_backend(backend), "upload_capability", None)
    if not isinstance(cap, dict) and backend.endswith("_web"):
        site_adapter = SITE_ADAPTERS.get(backend.removesuffix("_web"))
        cap = getattr(site_adapter, "upload_capability", None)
    return cap if isinstance(cap, dict) and cap else None


def _capability_block(backend: str) -> dict:
    """执行者能力矩阵（guanjia_models / guanjia_probe 单一来源）。
    未声明附件通路的执行者如实给 None，不臆造默认值。"""
    adapter = get_backend(backend)
    cap = _upload_capability(backend) or {}
    return {"managedSession": adapter.managed_run is not None,
            "steerSupported": bool(getattr(adapter, "steer_supported", False)),
            "replyOnlyExecutor": bool(adapter.reply_only),
            "attachments": ({"supported": cap.get("supported"),
                             "nativeUpload": cap.get("native_upload"),
                             "inlineText": cap.get("inline_text"),
                             "inlineTextMaxBytes": cap.get("inline_text_max_total_bytes"),
                             "reason": cap.get("reason") or None} if cap else None)}


def _readiness_entry(key: str) -> dict | None:
    try:
        denial = session_access.denial(key)
        return {"id": key,
                **routes.backend_readiness(key, routes.backend_status(key),
                                           session_denial=denial)}
    except Exception:
        return None  # 单个执行者探测失败不拖垮面板；条目缺席即“未知”


def _readiness_entries() -> list:
    """init 与执行者授权保存共用的 readiness 单一来源：逐执行者按
    session_access.denial 判定全局授权，未授权不得显示“可直接派工”。"""
    with ThreadPoolExecutor(max_workers=8) as pool:
        rows = list(pool.map(lambda key: _readiness_entry(key), sorted(routes.BACKENDS)))
    return [row for row in rows if row is not None]


def _save_session_access(args: dict) -> dict:
    allowed = args.get("allowed")
    if not isinstance(allowed, list) or any(routes.backend_name(item) is None for item in allowed):
        raise ValueError("请勾选受支持的脚手架")
    saved = session_access.update_allowed([routes.backend_name(item) for item in allowed])
  # 保存后立即重算全量 readiness（与 init 同源），前端据此即时刷新就绪状态。
    return {"sessionAllowed": saved, "readiness": _readiness_entries()}


def _account_text(args: dict, field: str, limit: int) -> str:
    value = args.get(field, "")
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"{field} 长度最多 {limit} 字")
    return value.strip()


def _edit_account(args: dict) -> dict:
    backend = routes.backend_name(args.get("backend"))
    account = args.get("account")
    if not backend or not isinstance(account, str) or not account:
        raise ValueError("请选择有效账号")
    if args.get("operation") == "remove":
        accounts.remove_account(backend, get_backend(backend).default_pool(), account)
        return {"saved": True, "removed": True}
    changes = {key: _account_text(args, key, limit) for key, limit in (("nickname", 80), ("note", 240))
               if key in args}
    if "enabled" in args:
        if type(args["enabled"]) is not bool:
            raise ValueError("账号状态只能是启用或停用")
        changes["enabled"] = args["enabled"]
    accounts.save_account(backend, get_backend(backend).default_pool(), account, changes)
    return {"saved": True}


def _account_login(scope: str, args: dict) -> dict:
    action = args.get("operation")
    if action == "active":
        return _login_jobs.request(scope, {"operation": action})
    if action == "start":
        backend = routes.backend_name(args.get("backend"))
        adapter = get_backend(backend) if backend else None
        provider = args.get("provider")
        if provider is not None and not isinstance(provider, str):
            raise ValueError("请选择有效的登录平台")
        login, provider = adapter.select_browser_login(provider) if adapter else (None, None)
        if not login or not adapter.availability()["available"]:
            raise ValueError("当前脚手架没有可用的网页登录入口")
        return _login_jobs.request(scope, {"operation": action, "backend": backend,
                                          "nickname": _account_text(args, "nickname", 80),
                                          **({"provider": provider} if provider else {})})
    reference = args.get("id")
    if action == "copy-link" and isinstance(reference, str):
        job = _login_jobs.request(scope, {"operation": "status", "id": reference})
        link = job.get("loginUrl")
        if job.get("state") != "pending" or not isinstance(link, str) or not link.startswith("https://"):
            raise ValueError("授权链接已失效，请重新发起登录")
        try:
            return {"copied": native_clipboard.copy_text(link)}
        except (OSError, UnicodeEncodeError):
            return {"copied": False}
    if action in ("status", "cancel", "ack", "retry-save") and isinstance(reference, str):
        return _login_jobs.request(scope, {"operation": action, "id": reference})
    raise ValueError("无效的登录请求")


def _tool_models(args: dict) -> dict:
    refresh = args.get("refresh", False)
    cache_only = args.get("cacheOnly", False)
    if not isinstance(refresh, bool) or not isinstance(cache_only, bool) or (refresh and cache_only):
        raise _ToolError("E_BAD_REFRESH_MODE", "refresh 和 cacheOnly 必须为布尔值，且不能同时启用")
    backend = _catalog_backend(args)
    return {**catalog.snapshot(backend, refresh=refresh, cache_only=cache_only),
            **_capability_block(backend)}


def _tool_set_selection(args: dict) -> dict:
    backend = _catalog_backend(args)
    import mcp_server as srv
    model = srv._require(args, "model")
    if not isinstance(model, str) or not model.strip():
        raise _ToolError("E_BAD_MODEL", "必须提供原生模型 ID")
    try:
        return catalog.save_selection(backend, model)
    except ValueError as exc:
        raise _ToolError("E_MODEL_UNAVAILABLE", str(exc)) from exc


def _executor_row(key: str) -> dict:
    adapter = get_backend(key)
    return {"id": key, "label": display_name(key), "installed": adapter.installed(),
            "installKeys": (["GUANJIA_BROWSER_EXECUTABLE"] if adapter.reply_only else [item.key for item in adapter.install_paths]),
            "replyOnlyExecutor": adapter.reply_only,
            "catalogCapabilities": adapter.catalog_policy.panel_options(),
            "dependenciesReady": adapter.availability()["available"]}


def _picker_state(scope: str | None = None, backend: str | None = None) -> dict:
    import mcp_server as srv
    keys = routes.backend_scope()
    targets = keys if backend is None else routes.backend_scope(backend)
    # 探针相互独立；串行会叠加 2s 级端口超时并超过面板 init 的 8s abort 阈，故两组同池并发（保序）。
    # scoped 刷新只提交目标执行者，不得连带其他执行者或账号的探测。
    with ThreadPoolExecutor(max_workers=16) as pool:
        readiness_futures = [pool.submit(_readiness_entry, key) for key in targets]
        executor_futures = [pool.submit(_executor_row, key) for key in targets]
        readiness = [row for row in (f.result() for f in readiness_futures) if row is not None]
        executors = [f.result() for f in executor_futures]
    state = {"readiness": readiness,
             "selection": catalog.read_selection(),
             "backends": keys, **runtime_config.host_identity(),
             "executors": executors,
             "sessionScope": scope,
             "sessionAllowed": srv._session_allowed(),
             "textTools": {"list": "guanjia_models", "set": "guanjia_set_selection",
                           "probe": "guanjia_probe"}}
    from butler_lib import dispatch_queue
    snap = dispatch_queue.snapshot()
    state["queue"] = {"maxConcurrency": snap["maxConcurrency"],
                      "queueLength": snap["queueLength"],
                      "coolingAccounts": snap["coolingAccounts"]}
    return state


def _picker_call(name: str, args: dict) -> dict:
    import mcp_server as srv
    result = srv._tools_call({"name": name, "arguments": args})
    return {**json.loads(result["content"][0]["text"]), "isError": result["isError"]}


def _picker_settings(scope: str, args: dict) -> dict:
    try:
        return _tool_executor_settings(args, session_scope=scope)
    except _ToolError as exc:
        return {"error": exc.code, "detail": exc.detail, "isError": True}


def _tool_executor_settings(args: dict, *, session_scope=None) -> dict:
    return mcp_executor_settings.configure(_catalog_backend(args), args, session_scope=session_scope)


def _tool_picker_models(args: dict) -> dict:
    if args.get("model") is not None:
        return _tool_set_selection(args)
    return _tool_models(args)


def _picker_start_browser(args: dict) -> dict:
    """Open the requested web site in external Chrome/Edge, not the host WebView.

    Every click invokes the external executable, even if CDP is already ready.
    The browser routes the URL to the existing instance for the same persistent
    private profile. Never use the user's default browser profile or a WebView.
    Resolution reuses setup_probe.BROWSER_EXE (same source as
    routes.browser_setup_command): saved/explicit path first, then Chrome/Edge
    detection — Edge-only installs launch with the same CDP flags.
    """
    route = routes.backend_name(args.get('backend'))
    if route not in ('deepseek_web', 'gemini_web'):
        raise ValueError('仅网页执行者可以打开浏览器')
    if os.name != 'nt':
        raise ValueError('外部浏览器启动目前仅支持 Windows')
    from butler_lib.web_browser import transport
    from butler_lib.install_paths import _saved
    info = setup_probe.BROWSER_EXE.inspect(_saved())
    exe = Path(info.get('value') or '')
    if not info.get('verified') or not exe.is_file() or exe.name.lower() not in ('chrome.exe', 'msedge.exe'):
        raise ValueError('尚未找到 Chrome 或 Edge，请点击左侧文件夹指定浏览器安装目录')
    # Preserve the existing independent browser directory so users stay logged in.
    profile = Path.home() / '.guanjia-browser'
    profile.mkdir(parents=True, exist_ok=True)
    port = transport.debug_port()
    site_url = ('https://gemini.google.com/app' if route == 'gemini_web'
                else 'https://chat.deepseek.com/')
    # Do not early-return on browser_ready() and do not use window.open() or
    # CDP open_tab() for this user-requested external browser action.
    was_ready = transport.browser_ready()
    cmd = [str(exe), f'--remote-debugging-port={port}',
           f'--user-data-dir={profile}', '--no-first-run', site_url]
    flags = (getattr(subprocess, 'DETACHED_PROCESS', 0) |
             getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0))
    try:
        process = subprocess.Popen(cmd, shell=False, cwd=str(exe.parent),
                                   stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL,
                                   close_fds=True, creationflags=flags)
    except OSError as error:
        raise ValueError(f'外部浏览器启动失败：{error}') from error
    if was_ready:
        connected = True
    else:
        connected = _wait_browser_ready(transport)
    return {'started': True, 'openedExternal': True, 'connected': connected,
            'pid': process.pid, 'port': port}


def _queue_config_action(values: dict) -> dict:
    """面板动作 queue-config：无 patch 读配置；带 patch 写入后把
    maxAccountInFlight 镜像进 executor_policy。

    双写说明：dispatch_queue 的配置是并发行为的单一事实源；executor_policy 里的
    maxAccountInFlight 只服务轮转自身的在飞门控，两处必须一致，故写队列后立即
    镜像（config_write 已完成校验，镜像不会引入非法值）。
    """
    from butler_lib import dispatch_queue as queue
    patch = values.get("patch")
    if patch is None:
        return queue.config_read()
    if not isinstance(patch, dict):
        raise ValueError("patch 必须是 JSON object")
    queue.config_write(patch)
    scaffolds = patch.get("scaffolds")
    if isinstance(scaffolds, dict):
        for backend, row in scaffolds.items():
            if isinstance(row, dict) and row.get("maxAccountInFlight") is not None:
                executor_policy.update(backend, {"maxAccountInFlight": row["maxAccountInFlight"]})
    return queue.config_read()


def _queue_overview_action(values: dict) -> dict:
    from butler_lib import dispatch_queue
    return dispatch_queue.queue_overview()


def _clear_cooldown_action(values: dict) -> dict:
    backend, account = values.get("backend"), values.get("account")
    if not isinstance(backend, str) or not backend or not isinstance(account, str) or not account:
        raise ValueError("请提供有效的执行者与账号")
    from butler_lib import dispatch_queue
    return dispatch_queue.clear_cooldown(backend, account)


def picker_actions(scope: str | None) -> dict:
    """面板动作表单一来源：MCP 会话面板（_tool_picker）与独立面板
    （picker_http.main，scope 恒为 None）共用。"""
    return {
        "init": lambda values: _picker_state(scope, values.get("backend")),
        "models": lambda values: _picker_call("guanjia_models", values),
        "select": lambda values: _picker_call("guanjia_set_selection", values),
        "settings": lambda values: _picker_settings(scope, values),
        "probe": lambda values: _picker_call("guanjia_probe", values),
        "manual-path": lambda values: setup_probe.manual_paths(values.get('overrides', {})),
        "browser-start": _picker_start_browser,
        "session-access": _save_session_access,
        "account": _edit_account,
        "login": lambda values: _account_login(scope, values),
        "queue-config": _queue_config_action,
        "queue-overview": _queue_overview_action,
        "clear-cooldown": _clear_cooldown_action,
    }


def _tool_picker(args: dict) -> dict:
    import mcp_server as srv
    scope = srv._session_scope(args, picker=True)
    picker = srv._local_pickers.get(scope)
    if picker is None or picker.key is None:
        # key 为 None 的是复用占位（面板归其他进程所有），不缓存：每次重探，
        # 属主退出释放端口后本进程可自动接管。固定端口下首个会话绑定成功，
        # 其余会话复用同一地址。
        fresh, reused = LocalPicker.attach_or_create(srv.PICKER_PAGE, picker_actions(scope))
        if reused:
            sys.stderr.write(f"已有健康的管家面板在 {fresh.url} 运行，复用\n")
        else:
            srv._local_pickers[scope] = fresh
        picker = fresh
    panel_url = picker.url + ("#" + picker.key if picker.key else "")
    return {**_picker_state(scope), "panelUrl": panel_url,
            "openHint": "在本机浏览器打开此链接（裸链接亦可，key 已注入页面）。"}


def _tool_picker_action(args: dict) -> dict:
    import mcp_server as srv
    key, name, values = args.get("key"), args.get("action"), args.get("args")
    if not isinstance(key, str) or not isinstance(values, dict) or name not in ("init", "session-access", "account", "login", "settings", "manual-path", "browser-start", "queue-config", "queue-overview", "clear-cooldown"):
        raise _ToolError("E_PICKER_ACTION", "无效的面板操作")
    if name == "init" and values.get("backend") is not None:
        try:
            routes.backend_scope(values["backend"])
        except ValueError as exc:
            raise _ToolError("E_BAD_BACKEND", "未知执行者") from exc
    for picker in srv._local_pickers.values():
        if picker.key == key:
            try:
                return picker.actions[name](values)
            except ValueError as exc:
                # 面板动作里的 ValueError 都是带中文指引的用户校验，如实透传，
                # 不许落进"管家内部错误"兜底。
                raise _ToolError("E_PANEL_INPUT_INVALID", str(exc)) from exc
    raise _ToolError("E_PICKER_SCOPE", "请从当前会话重新打开设置")


def _tool_probe(args: dict) -> dict:
    apply = args.get("apply", False)
    if not isinstance(apply, bool):
        raise _ToolError("E_BAD_PROBE_MODE", "apply 必须为 true 或 false")
    backend = args.get("backend")
    if backend is not None:
        normalized = routes.backend_name(backend)
        if normalized is None:
            raise _ToolError("E_BAD_BACKEND", "未知执行者")
        backend = routes.BACKENDS[normalized]
    result = setup_probe.run(apply=apply, backend=backend)
  # 结构允许时补一个紧凑能力块（不改原有探测字段）：与本机安装探查分开，
  # 只读适配器声明，不触发任何额外探测。
    key = routes.backend_name(backend) if backend is not None else None
    if not isinstance(result, dict):
        return result
    keys = [key] if key else sorted(routes.BACKENDS)
    return {**result, "capabilities": {name: _capability_block(name) for name in keys}}


def _tool_prepare_project(args: dict) -> dict:
    import mcp_server as srv
    backend = _catalog_backend(args)
    raw_cwd = srv._require(args, "cwd")
    if not isinstance(raw_cwd, str) or not Path(raw_cwd).is_absolute():
        raise _ToolError("E_BAD_CWD", "项目路径必须为绝对路径")
    roots, _ = srv._allowed_roots()
    cwd = Path(_realpath(raw_cwd))
    if roots and not _within(cwd, roots):
        raise _ToolError("E_CWD_OUTSIDE_ALLOWED_ROOTS", "项目路径不在已有授权范围")
    instructions = args.get("instructions")
  # 用户内容写文件，无 OS 硬限制：只校验类型与非空，不设定长上限、不截断。
    if instructions is not None and (not isinstance(instructions, str) or not instructions.strip()):
        raise _ToolError("E_BAD_PROJECT_RULES", "项目说明必须是非空文本")
    try:
        return project_rules.prepare(cwd, backend, instructions, args.get("expectedSha256"))
    except (OSError, ValueError) as exc:
        raise _ToolError("E_PROJECT_RULES", str(exc)) from exc