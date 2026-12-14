# -*- coding: utf-8 -*-
"""MCP stdio server: exposes the 8 host tools plus panel UI resources."""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import traceback
import webbrowser
from functools import partial
from pathlib import Path
from threading import Event, Thread

_GUANJIA_DIR = Path(__file__).resolve().parents[1] / "guanjia"
if _GUANJIA_DIR.is_dir() and str(_GUANJIA_DIR) not in sys.path:
    sys.path.insert(0, str(_GUANJIA_DIR))

from butler_lib import db, dispatch_queue, recovery, runs_gc, runtime_config, setup_probe
from butler_lib.backend_runtime import redact
from butler_lib.backends import REGISTRY
from butler_lib.jsonrpc import response as _resp, serve
from butler_lib.panel_assets import app_version, render_panel_html
from butler_lib.picker_http import LocalPicker, _panel_endpoint_path, _panel_healthy
from butler_lib.process_identity import is_alive
from butler_lib.tool_errors import ToolError as _ToolError

from . import guides, mcp_tools_dispatch, mcp_tools_query
from .mcp_context import McpContext, allowed_roots
from .mcp_tools_account import (
    PICKER_ACTION_NAMES as _PICKER_ACTION_NAMES,
    _tool_executor_settings,
    _tool_models,
    _tool_panel,
    _tool_picker,
    _tool_picker_action,
    _tool_probe,
    picker_actions,
)
from .mcp_tools_dispatch import _tool_dispatch, _tool_stop
from .mcp_tools_query import _tool_result, _tool_status, _tool_wait
from .mcp_tools_workflow import _tool_workflow, _tool_workflow_resume

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "guanjia", "version": app_version()}
PICKER_URI = "ui://guanjia/model-picker.html"
PICKER_MIME = "text/html;profile=mcp-app"
PICKER_PAGE = Path(__file__).with_name("panel") / "index.html"
BASE_DIR = Path(runtime_config.__file__).resolve().parents[1]


_SERVER_LOGGER = None


def _server_logger():
    global _SERVER_LOGGER
    if _SERVER_LOGGER is not None:
        return _SERVER_LOGGER
    import logging
    from logging.handlers import RotatingFileHandler

    logger = logging.getLogger("guanjia.mcp.server")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        log_path = runtime_config.data_dir() / "server.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(log_path, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        logger.addHandler(handler)
    except OSError:
        return None
    _SERVER_LOGGER = logger
    return _SERVER_LOGGER


def _log(*args) -> None:
    message = "[guanjia-mcp] " + " ".join(redact(str(arg)) for arg in args)
    logger = _server_logger()
    if logger is not None:
        try:
            logger.info(message)
        except OSError:
            pass
    print(message, file=sys.stderr, flush=True)


def _detached_popen_kwargs(extra_env: dict | None = None, *, worker_role: bool = True) -> dict:
    env = os.environ.copy()
    if worker_role:
        env["GUANJIA_HOOK_ROLE"] = "worker"
    env["PYTHONUTF8"] = "1"
    env["GUANJIA_RUNS_ROOT"] = str(runtime_config.runs_root())
    env["GUANJIA_DATA_DIR"] = str(runtime_config.data_dir())
    if extra_env:
        env.update(extra_env)
    kwargs: dict = {"cwd": str(BASE_DIR), "stdin": subprocess.DEVNULL, "env": env}
    if os.name == "nt":
        kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.CREATE_NO_WINDOW
            | 0x01000000
        )
    else:
        kwargs["start_new_session"] = True
    return kwargs


def _spawn_runner_detached(cmd: list, log_path, extra_env: dict | None = None, *, worker_role: bool = True) -> tuple[subprocess.Popen, bool]:
    log_fh = log_path.open("ab")
    try:
        try:
            return subprocess.Popen(
                cmd, stdout=log_fh, stderr=subprocess.STDOUT,
                **_detached_popen_kwargs(extra_env, worker_role=worker_role),
            ), True
        except PermissionError:
            if os.name != "nt":
                raise
            kwargs = _detached_popen_kwargs(extra_env, worker_role=worker_role)
            kwargs["creationflags"] = int(kwargs.get("creationflags") or 0) & ~0x01000000
            return subprocess.Popen(cmd, stdout=log_fh, stderr=subprocess.STDOUT, **kwargs), False
    finally:
        log_fh.close()



_context = McpContext(
    runs_root=runtime_config.runs_root,
    allowed_roots=allowed_roots,
    spawn_runner_detached=_spawn_runner_detached,
    log=_log,
    picker_page=PICKER_PAGE,
    version=SERVER_INFO["version"],
)


def _schema(properties: dict, required: list) -> dict:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": True}


_OWNER_DESC = "取宿主会话"
_TASK_OWNER_DESC = "按 runId 访问"

# Public host tools (8)
TOOLS = [
    {
        "name": "guanjia_status",
        "description": "查看当前可用执行者、空闲槽位与面板地址（panelUrl）。detail='full' 返回各执行者就绪详情与近期派工；detail='diag' 返回全量账号与诊断字段。",
        "inputSchema": _schema(
            {
                "cwd": {"type": "string", "description": "工作目录（可选；传入时附带近期派工与工作流索引）"},
                "ownerSessionId": {"type": "string", "description": _OWNER_DESC},
                "detail": {"type": "string", "enum": ["brief", "full", "diag"], "default": "brief"},
                "journalLimit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 5, "description": "近期派工条数（仅 full/diag 生效）"},
            },
            [],
        ),
    },
    {
        "name": "guanjia_panel",
        "description": "打开管家本机 Web 配置面板（用于登录/启停账号、调整模型优先级、切换执行者授权或并发数），并返回 panelUrl。",
        "inputSchema": _schema(
            {"openBrowser": {"type": "boolean", "default": True, "description": "是否自动在默认浏览器打开（默认 true）"}},
            [],
        ),
    },
    {
        "name": "guanjia_dispatch",
        "description": "默认派工工具，独立任务可并发派发。CLI 写任务在临时副本执行，验收通过且无冲突后自动合回原 cwd；只读与网页任务在原 cwd 执行。最小示例：{\"goal\":\"检查 tests 失败原因\",\"cwd\":\"C:/repo\",\"readOnly\":true,\"acceptance\":[{\"type\":\"reply_non_empty\"}]}",
        "inputSchema": mcp_tools_dispatch.DISPATCH_INPUT_SCHEMA,
    },
    {
        "name": "guanjia_result",
        "description": "查询单轮或 DAG 子任务结果，包含自动验收与合回结果；runId 不存在返回 E_RUN_NOT_FOUND，冲突时返回 diff 路径。",
        "inputSchema": _schema(
            {"runId": {"type": "string", "description": "派工或 DAG 子任务回执的 runId"},
             "ownerSessionId": {"type": "string", "description": _TASK_OWNER_DESC}},
            ["runId"],
        ),
    },
    {
        "name": "guanjia_wait",
        "description": "查询或限时等待派工结果（0–300 秒）。超时仅返回 terminal=false，不影响后台任务；长任务可挂载回执中的 completionMonitor。",
        "inputSchema": _schema(
            {"runId": {"type": "string"}, "ownerSessionId": {"type": "string", "description": _TASK_OWNER_DESC}, "waitSeconds": {"type": "integer", "minimum": 0, "maximum": 300, "default": 0, "description": "等待秒数（0–300，默认 0 立即返回；超时不中止任务）"}},
            ["runId"],
        ),
    },
    {
        "name": "guanjia_stop",
        "description": "停止在途任务。cancel_requested 仅表示已请求，alive 非终态；不可取消或已终态返回 stoppable=false。",
        "inputSchema": _schema(
            {"ownerSessionId": {"type": "string", "description": _TASK_OWNER_DESC},
             "runId": {"type": "string", "description": "runId（必填）"},
             "waitSeconds": {"type": "integer", "minimum": 0, "maximum": 300, "default": 0}},
            ["runId"],
        ),
    },
    {
        "name": "guanjia_workflow",
        "description": "异步编排有依赖的多任务 DAG。CLI 写任务通过验收且无冲突后合回原 cwd，下游读取最新 cwd。分别挂载子任务和工作流汇总监控。",
        "inputSchema": _schema(
            {
                "ownerSessionId": {"type": "string", "description": _OWNER_DESC},
                "plan": {
                    "type": "object",
                    "description": "静态 DAG 计划，支持 tasks 或分阶段 stages。",
                    "properties": {
                        "original_request": {"type": "string", "description": "工作流原始总需求（readOnly=true 子节点可省略 goal 自动继承）"},
                        "maxParallel": {"type": "integer", "minimum": 1, "maximum": 16},
                        "tasks": {"type": "array", "items": _schema({
                            "id": {"type": "string"},
                            "goal": {"type": "string", "description": "任务目标（readOnly=true 时可省略并自动继承 plan.original_request）"},
                            "deps": {"type": "array", "items": {"type": "string"}},
                            "stage": {"type": "integer", "minimum": 0},
                            "readOnly": {"type": "boolean", "default": False},
                        }, ["id"])},
                    },
                },
                "cwd": {"type": "string", "description": "工作目录（绝对路径）"},
            },
            ["plan"],
        ),
    },
    {
        "name": "guanjia_workflow_resume",
        "description": "按 cwd 或 workflowId 恢复未完成工作流。",
        "inputSchema": _schema(
            {"cwd": {"type": "string", "description": "工作目录（须在允许根内且与提交一致）"}, "workflowId": {"type": "string", "description": "可选；缺省取该 cwd 最新"}, "ownerSessionId": {"type": "string", "description": _OWNER_DESC}},
            [],
        ),
    },
    # Embedded MCP App UI tools (not exposed in host tools/list)
    {
        "name": "guanjia_model_picker",
        "description": "打开本机配置面板。",
        "inputSchema": _schema({"ownerSessionId": {"type": "string", "description": _OWNER_DESC}}, []),
        "_meta": {"ui": {"resourceUri": PICKER_URI}},
    },
    {
        "name": "guanjia_picker_action",
        "description": "配置面板动作分发。",
        "inputSchema": _schema(
            {"key": {"type": "string"}, "action": {"type": "string", "enum": list(_PICKER_ACTION_NAMES)}, "args": {"type": "object"}},
            ["key", "action", "args"],
        ),
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "guanjia_models",
        "description": "列出指定执行者的模型与状态。",
        "inputSchema": _schema({"backend": {"type": "string", "enum": sorted(REGISTRY)}, "refresh": {"type": "boolean"}, "cacheOnly": {"type": "boolean"}}, ["backend"]),
    },
    {
        "name": "guanjia_executor_settings",
        "description": "读取或更新执行者设置与账号状态。",
        "inputSchema": _schema({"backend": {"type": "string", "enum": sorted(REGISTRY)}}, ["backend"]),
    },
    {
        "name": "guanjia_probe",
        "description": "检查执行者本机安装路径。",
        "inputSchema": _schema({"apply": {"type": "boolean"}, "backend": {"type": "string", "enum": sorted(REGISTRY)}}, []),
    },
]


_TOOL_HANDLERS = {
    "guanjia_status": partial(_tool_status, _context),
    "guanjia_panel": partial(_tool_panel, _context),
    "guanjia_dispatch": partial(_tool_dispatch, _context),
    "guanjia_result": partial(_tool_result, _context),
    "guanjia_wait": partial(_tool_wait, _context),
    "guanjia_stop": partial(_tool_stop, _context),
    "guanjia_workflow": partial(_tool_workflow, _context),
    "guanjia_workflow_resume": partial(_tool_workflow_resume, _context),
    "guanjia_model_picker": partial(_tool_picker, _context),
    "guanjia_picker_action": partial(_tool_picker_action, _context),
    "guanjia_models": _tool_models,
    "guanjia_executor_settings": _tool_executor_settings,
    "guanjia_probe": _tool_probe,
}

_VISIBLE_TOOLS = frozenset({
    "guanjia_status",
    "guanjia_panel",
    "guanjia_dispatch",
    "guanjia_result",
    "guanjia_wait",
    "guanjia_stop",
    "guanjia_workflow",
    "guanjia_workflow_resume",
})
_context.visible_tools = tuple(tool for tool in TOOLS if tool["name"] in _VISIBLE_TOOLS)

_is_worker_role = guides.is_worker_role


def _tools_for_host() -> list[dict]:
    if _is_worker_role():
        return []
    return list(_context.visible_tools)


def guides_summary() -> dict:
    return guides.probe_summary(_tools_for_host(), worker_role=_is_worker_role())


def _dispatchable_backends_snapshot() -> list[str]:
    snap = dispatch_queue.snapshot()
    rows = mcp_tools_query._all_backend_readiness(snap)
    return [name for name, _, rd in rows if rd["state"] == "ready"]


_PANEL_FAILOVER_INTERVAL_S = 10.0
_last_panel_check_at = 0.0


def _ensure_fixed_panel() -> None:
    global _last_panel_check_at
    if not _context.picker_start_lock.acquire(blocking=False):
        return
    try:
        with _context.local_picker_lock:
            current = _context.local_picker
        if current is not None and current.key is not None:
            return
        now = time.monotonic()
        if now - _last_panel_check_at < _PANEL_FAILOVER_INTERVAL_S:
            return
        _last_panel_check_at = now
        _start_fixed_panel()
    finally:
        _context.picker_start_lock.release()


def _tools_call(params) -> dict:
    if _is_worker_role():
        payload = {"error": "E_WORKER_RECURSION_BLOCKED", "detail": "worker 子进程禁止调用管家工具，防止递归派工"}
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}], "isError": True}
    params = params if isinstance(params, dict) else {}
    name = str(params.get("name") or "")
    args = params.get("arguments")
    if not isinstance(args, dict):
        args = {}
    try:
        handler = _TOOL_HANDLERS.get(name)
        if handler is None:
            payload = {"error": "E_UNKNOWN_TOOL", "detail": name or "(empty)", "known": sorted(_TOOL_HANDLERS), "isError": True}
        else:
            payload = handler(args)
    except _ToolError as exc:
        payload = {"error": exc.code, "detail": redact(exc.detail), "isError": True}
        if exc.extra:
            payload.update(exc.extra)
    except Exception as exc:
        _log(f"tool {name} crashed:\n{traceback.format_exc()}")
        payload = {"error": "E_TOOL_EXCEPTION",
                   "detail": f"{name}: {type(exc).__name__}: {redact(str(exc))}", "isError": True}
    payload = dict(payload) if isinstance(payload, dict) else {"payload": payload}
    is_error = bool(payload.pop("isError", False))
    result = {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}], "isError": is_error}
    if name in ("guanjia_model_picker", "guanjia_picker_action"):
        result["structuredContent"] = payload
    return result


def _handle(req: dict):
    if "id" not in req:
        return None
    rid = req.get("id")
    method = str(req.get("method") or "")
    params = req.get("params")
    if method == "initialize":
        runtime_config.observe_client(params.get("clientInfo") if isinstance(params, dict) else None)
        client_v = params.get("protocolVersion") if isinstance(params, dict) else None
        payload = {
            "protocolVersion": client_v if isinstance(client_v, str) and client_v else PROTOCOL_VERSION,
            "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
            "serverInfo": dict(SERVER_INFO),
        }
        if instructions := guides.initialize_instructions(worker_role=_is_worker_role()):
            payload["instructions"] = instructions
        return _resp(rid, payload)
    if method == "ping":
        return _resp(rid, {})
    if method == "resources/list":
        if _is_worker_role():
            return _resp(rid, {"resources": []})
        return _resp(
            rid,
            {
                "resources": [
                    {"uri": PICKER_URI, "name": "管家配置面板", "mimeType": PICKER_MIME},
                    *guides.list_resources(worker_role=False),
                ]
            },
        )
    if method == "resources/read":
        if _is_worker_role():
            return _resp(rid, error={"code": -32602, "message": "worker 子进程禁止读取管家资源"})
        uri = params.get("uri") if isinstance(params, dict) else None
        if uri == PICKER_URI:
            text = render_panel_html(PICKER_PAGE, version=SERVER_INFO["version"])
            return _resp(rid, {"contents": [{"uri": PICKER_URI, "mimeType": PICKER_MIME, "text": text}]})
        if isinstance(uri, str) and guides.is_guide_uri(uri):
            _log(f"resources/read {uri}")
            ready = _dispatchable_backends_snapshot() if uri == guides.TOOLS_URI else None
            content = guides.read_resource(
                uri,
                worker_role=False,
                tools=_tools_for_host(),
                dispatchable_backends=ready,
                panel_url=runtime_config.panel_url(),
            )
            return _resp(rid, {"contents": [content]})
        return _resp(rid, error={"code": -32602, "message": "Unknown resource"})
    if method == "prompts/list":
        return _resp(rid, {"prompts": guides.list_prompts(worker_role=_is_worker_role())})
    if method == "prompts/get":
        name = str(params.get("name") or "") if isinstance(params, dict) else ""
        arguments = params.get("arguments") if isinstance(params, dict) else None
        try:
            prompt = guides.get_prompt(name, arguments, worker_role=_is_worker_role())
        except ValueError as exc:
            return _resp(rid, error={"code": -32602, "message": str(exc)})
        _log(f"prompts/get {name}")
        return _resp(rid, prompt)
    if method == "tools/list":
        return _resp(rid, {"tools": _tools_for_host()})
    if method == "tools/call":
        return _resp(rid, _tools_call(params))
    return _resp(rid, None, {"code": -32601, "message": "Method not found", "data": method})


def _start_fixed_panel():
    try:
        picker, reused = LocalPicker.attach_or_create(PICKER_PAGE, picker_actions(_context))
    except (OSError, RuntimeError) as exc:
        _log("配置面板未启动，MCP 工具仍可使用。可用 GUANJIA_PICKER_PORT 指定其他端口。", exc)
        return None
    with _context.local_picker_lock:
        _context.local_picker = picker
    _log(f"panel at {picker.url}{'（复用既有实例）' if reused else ''}")
    return picker.url


def _ensure_stdio_streams() -> None:
    """pythonw.exe 下 stdout/stderr 可能为 None，重定向到 panel.log 避免写日志崩溃。"""
    if sys.stdout is not None and sys.stderr is not None:
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8")
        return
    log_path = runtime_config.data_dir() / "panel.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    fh = log_path.open("a", encoding="utf-8", errors="replace")
    if sys.stdout is None:
        sys.stdout = fh
    elif hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = fh
    elif hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")


def _open_panel_url(url: str) -> None:
    if os.name == "nt":
        os.startfile(url)
    else:
        webbrowser.open(url)


def _gui_python_executable() -> Path:
    exe = Path(sys.executable)
    if os.name == "nt":
        pythonw = exe.with_name("pythonw.exe")
        if pythonw.is_file():
            return pythonw
    return exe


def first_run_main() -> int:
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    from butler_lib import first_run

    print(json.dumps(first_run.run(), ensure_ascii=False, separators=(",", ":")), flush=True)
    return 0


def panel_main(*, open_browser: bool = True) -> int:
    _ensure_stdio_streams()
    setup_probe.run(apply=True)
    picker, reused = LocalPicker.attach_or_create(PICKER_PAGE, picker_actions(_context))
    print(f"管家面板已启动：{picker.url}" if not reused else f"复用管家面板：{picker.url}", flush=True)
    if open_browser and os.environ.get("GUANJIA_PANEL_NO_OPEN") != "1":
        _open_panel_url(picker.url)
    if not reused:
        try:
            picker.wait()
        except KeyboardInterrupt:
            pass
        finally:
            picker.close()
    return 0


def panel_start(launcher: Path | None = None, *, open_browser: bool = True) -> int:
    """确保管家面板在后台常驻运行，并按需在默认浏览器打开。"""
    _ensure_stdio_streams()
    port = runtime_config.panel_port()
    url = runtime_config.panel_url(port)
    if _panel_healthy(port):
        print(f"复用管家面板：{url}", flush=True)
        if open_browser:
            _open_panel_url(url)
        return 0
    program = _gui_python_executable()
    if launcher is not None:
        cmd = [str(program), "-X", "utf8", str(launcher), "--panel-daemon"]
    else:
        cmd = [str(program), "-X", "utf8", "-m", "runtime.mcp.mcp_server", "--panel-daemon"]
    log_path = runtime_config.data_dir() / "panel.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    proc, _ = _spawn_runner_detached(cmd, log_path, worker_role=False)
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        if _panel_healthy(port):
            print(f"管家面板已常驻启动：{url}", flush=True)
            if open_browser:
                _open_panel_url(url)
            return 0
        if proc.poll() is not None:
            raise RuntimeError(f"管家面板后台进程提前退出（exit={proc.returncode}），请查看 {log_path}")
        time.sleep(0.1)
    raise RuntimeError(f"管家面板启动超时，请查看 {log_path}")


def panel_stop() -> int:
    """停止正在后台运行的管家面板进程。"""
    _ensure_stdio_streams()
    port = runtime_config.panel_port()
    endpoint = _panel_endpoint_path(port)
    try:
        meta = json.loads(endpoint.read_text(encoding="utf-8"))
        pid = meta["pid"]
        created = meta["created"]
    except (OSError, ValueError, KeyError, TypeError):
        print("管家面板未在运行", flush=True)
        return 0
    if type(pid) is not int or type(created) is not int or not is_alive(pid, created):
        endpoint.unlink(missing_ok=True)
        print("管家面板未在运行（已清理过期端点记录）", flush=True)
        return 0
    if os.name == "nt":
        subprocess.run(
            ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=10,
        )
    else:
        os.kill(pid, signal.SIGTERM)
    endpoint.unlink(missing_ok=True)
    print(f"已停止管家面板 (PID {pid})", flush=True)
    return 0


_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_VALUE_NAME = "GuanjiaPanel"


def autostart_command(launcher: Path) -> str:
    program = _gui_python_executable()
    return f'"{program}" -X utf8 "{launcher.resolve()}" --panel-daemon'


def autostart_manage(action: str, launcher: Path) -> int:
    """管理 Windows 当前用户开机自启（HKCU\\...\\Run）。"""
    if os.name != "nt":
        raise RuntimeError("当前仅支持 Windows 开机自启")
    import winreg

    if action == "on":
        cmd = autostart_command(launcher)
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, _RUN_VALUE_NAME, 0, winreg.REG_SZ, cmd)
        print(f"已开启开机自启：{cmd}", flush=True)
        return 0
    if action == "off":
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, _RUN_VALUE_NAME)
        except FileNotFoundError:
            pass
        print("已关闭开机自启", flush=True)
        return 0
    if action == "status":
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_READ) as key:
                value, _ = winreg.QueryValueEx(key, _RUN_VALUE_NAME)
                print(f"开机自启已开启：{value}", flush=True)
                return 0
        except FileNotFoundError:
            print("开机自启未开启", flush=True)
            return 0
    raise ValueError(f"未知 autostart 操作：{action!r}，支持 on / off / status")


def _maintain_runs(stop: Event, start_panel: bool) -> None:
    tasks = (recovery.settle_runs, recovery.reconcile_uncertain_web_runs, runs_gc.maybe_auto_collect)
    while not stop.is_set():
        if start_panel:
            _ensure_fixed_panel()
        for task in tasks:
            if stop.is_set():
                return
            try:
                task(_context.runs_root())
            except Exception:
                _log(f"maintenance failed: {task.__module__}.{task.__name__}\n{traceback.format_exc()}")
        if stop.wait(10):
            return


def main(*, launcher: Path | None = None, start_panel: bool = True) -> int:
    global _last_panel_check_at
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    sys.stderr.reconfigure(encoding="utf-8", newline="\n")
    if launcher is not None:
        command = (sys.executable, "-X", "utf8", str(launcher))
        _context.runner_command = (*command, "--dispatch-worker")
        _context.workflow_runner_command = (*command, "--workflow-worker")
    _log(f"started base={BASE_DIR} runs={_context.runs_root()} pid={os.getpid()}")
    if _is_worker_role():
        _log("worker role detected; exposing zero host tools to prevent recursion")
        return serve(_handle, _log)
    stop_maintenance = Event()
    maintenance = None
    try:
        with db.connect():
            pass
        try:
            setup_probe.run(apply=True)
        except OSError as exc:
            _log(f"installation probe: {type(exc).__name__}: {exc}")
        if start_panel:
            _last_panel_check_at = time.monotonic()
            _start_fixed_panel()
        maintenance = Thread(target=_maintain_runs, args=(stop_maintenance, start_panel),
                             name="guanjia-recovery", daemon=True)
        maintenance.start()
        return serve(_handle, _log)
    finally:
        stop_maintenance.set()
        if maintenance is not None:
            maintenance.join()
        with _context.local_picker_lock:
            picker = _context.local_picker
            _context.local_picker = None
        if picker is not None:
            picker.close()


def cli_main() -> int:
    parser = argparse.ArgumentParser(description="Start the Guanjia MCP server over stdio.")
    parser.add_argument("--no-panel", action="store_true", help="skip starting the loopback panel")
    parser.add_argument("--panel-daemon", action="store_true", help="run the loopback panel without opening a browser")
    args = parser.parse_args()
    if args.panel_daemon:
        return panel_main(open_browser=False)
    return main(start_panel=not args.no_panel)


if __name__ == "__main__":
    sys.exit(cli_main())
