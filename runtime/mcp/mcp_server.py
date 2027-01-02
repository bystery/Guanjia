# -*- coding: utf-8 -*-
"""MCP stdio server: exposes the 8 host tools plus panel UI resources."""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import subprocess
import sys
import time
import traceback
import webbrowser
from functools import partial
from pathlib import Path
from threading import Event, Lock, Thread

_GUANJIA_DIR = Path(__file__).resolve().parents[1] / "guanjia"
if _GUANJIA_DIR.is_dir() and str(_GUANJIA_DIR) not in sys.path:
    sys.path.insert(0, str(_GUANJIA_DIR))

from butler_lib import db, dispatch_queue, host_links, readiness as executor_readiness, recovery, runs_gc, runtime_config, setup_probe
from butler_lib.secrets import redact
from butler_lib.backends import REGISTRY
from butler_lib.jsonrpc import response as _resp, serve
from butler_lib.panel_assets import app_version
from butler_lib.picker_http import LocalPicker, _panel_endpoint_path, _panel_healthy, open_panel_app
from butler_lib.process_identity import is_alive
from butler_lib.tool_errors import ToolError as _ToolError

from . import guides, mcp_tools_dispatch, mcp_tools_query
from .mcp_context import McpContext, allowed_roots
from .mcp_tools_account import _tool_panel, picker_actions
from .mcp_tools_dispatch import _tool_dispatch, _tool_stop
from .mcp_tools_query import _tool_result, _tool_status, _tool_wait
from .mcp_tools_workflow import _tool_workflow, _tool_workflow_resume

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "guanjia", "version": app_version()}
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
    try:
        log_path = runtime_config.data_dir() / "server.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(log_path, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        for root_name in ("guanjia", "butler_lib"):
            pkg_logger = logging.getLogger(root_name)
            pkg_logger.setLevel(logging.INFO)
            pkg_logger.propagate = False
            if not any(isinstance(h, RotatingFileHandler) for h in pkg_logger.handlers):
                pkg_logger.addHandler(handler)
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
             "ownerSessionId": {"type": "string", "description": _TASK_OWNER_DESC},
             "full": {"type": "boolean", "default": False, "description": "是否保留完整诊断字段（diagnostics/observation/browserEvidenceDir）"}},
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
_registered_live_host: str | None = None


def _is_host_disconnected() -> bool:
    host = runtime_config.host_id()
    return bool(host and host != "standalone" and host_links.is_disabled(host))


def _sync_live_host() -> None:
    global _registered_live_host
    if _is_worker_role():
        return
    host = runtime_config.host_id()
    if not host or host == "standalone" or host == _registered_live_host:
        return
    if _registered_live_host:
        try:
            host_links.unregister_live(_registered_live_host)
        except Exception:
            pass
    try:
        host_links.register_live(host)
        _registered_live_host = host
    except Exception:
        pass


def _tools_for_host() -> list[dict]:
    if _is_worker_role() or _is_host_disconnected():
        return []
    return list(_context.visible_tools)


def guides_summary() -> dict:
    return guides.probe_summary(_tools_for_host(), worker_role=_is_worker_role())


def _dispatchable_backends_snapshot() -> list[str]:
    snap = dispatch_queue.snapshot()
    rows = executor_readiness.all_backend_readiness(snap)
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
    if _is_host_disconnected():
        payload = {"error": "E_HOST_DISCONNECTED", "detail": "当前宿主已在管家面板断开连接，请在管家面板重新开启开关后使用"}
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
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}], "isError": is_error}


def _handle(req: dict):
    if "id" not in req:
        return None
    rid = req.get("id")
    method = str(req.get("method") or "")
    params = req.get("params")
    if method == "initialize":
        runtime_config.observe_client(params.get("clientInfo") if isinstance(params, dict) else None)
        _sync_live_host()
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
        if _is_worker_role() or _is_host_disconnected():
            return _resp(rid, {"resources": []})
        return _resp(rid, {"resources": list(guides.list_resources(worker_role=False))})
    if method == "resources/read":
        if _is_worker_role():
            return _resp(rid, error={"code": -32602, "message": "worker 子进程禁止读取管家资源"})
        if _is_host_disconnected():
            return _resp(rid, error={"code": -32602, "message": "当前宿主已在管家面板断开连接"})
        uri = params.get("uri") if isinstance(params, dict) else None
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
        if _is_host_disconnected():
            return _resp(rid, {"prompts": []})
        return _resp(rid, {"prompts": guides.list_prompts(worker_role=_is_worker_role())})
    if method == "prompts/get":
        if _is_host_disconnected():
            return _resp(rid, error={"code": -32602, "message": "当前宿主已在管家面板断开连接"})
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
        previous = _context.local_picker
        _context.local_picker = picker
    same_reused = (
        reused
        and previous is not None
        and previous.key is None
        and getattr(previous, "url", None) == picker.url
    )
    if not same_reused:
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


def _open_panel_url(url: str) -> dict:
    return open_panel_app(url)


def _default_launcher() -> Path | None:
    candidate = Path(__file__).resolve().parents[2] / "bin" / "launch_mcp.py"
    return candidate if candidate.is_file() else None


def _module_workdir() -> Path:
    repo_root = Path(__file__).resolve().parents[2]
    return repo_root if (repo_root / "runtime").is_dir() else BASE_DIR.parent


def create_desktop_shortcut(launcher: Path | None = None, *, desktop_dir: Path | None = None) -> dict:
    """Create a zero-console desktop .lnk shortcut that opens the Guanjia App panel."""
    if os.name != "nt":
        raise RuntimeError("桌面快捷方式目前仅支持 Windows")
    import shutil
    import tempfile

    target = _gui_python_executable()
    if launcher is None:
        launcher = _default_launcher()
    if launcher is not None and Path(launcher).is_file():
        resolved = Path(launcher).resolve()
        args = f'-X utf8 "{resolved}" --panel-start'
        workdir = str(resolved.parents[1])
    else:
        args = "-X utf8 -m runtime.mcp.mcp_server --panel-start"
        workdir = str(_module_workdir())

    icon_file = PICKER_PAGE.with_name("helm.ico")
    icon_location = f"{icon_file.resolve()},0" if icon_file.is_file() else f"{target},0"

    # WScript.Shell.CreateShortcut uses the ANSI codepage for the .lnk filename on some Windows locales
    # (turning Chinese names into '????.lnk' on en-US). Always save to an ASCII temp .lnk, then move via Python UTF-16 API.
    tmp_lnk_dir = Path(tempfile.mkdtemp(prefix="guanjia_lnk_"))
    tmp_lnk = tmp_lnk_dir / "guanjia_panel.lnk"
    resolved_desktop: Path | None = Path(desktop_dir) if desktop_dir is not None else None
    try:
        pwsh = shutil.which("pwsh")
        if pwsh:
            def _ps_sq(value: str) -> str:
                return "'" + value.replace("'", "''") + "'"

            desktop_expr = _ps_sq(str(resolved_desktop)) if resolved_desktop is not None else "[Environment]::GetFolderPath('Desktop')"
            script = (
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                f"$desktop = {desktop_expr}; "
                "$ws = New-Object -ComObject WScript.Shell; "
                f"$sc = $ws.CreateShortcut({_ps_sq(str(tmp_lnk))}); "
                f"$sc.TargetPath = {_ps_sq(str(target))}; "
                f"$sc.Arguments = {_ps_sq(args)}; "
                f"$sc.WorkingDirectory = {_ps_sq(workdir)}; "
                "$sc.Description = 'Helm'; "
                f"$sc.IconLocation = {_ps_sq(icon_location)}; "
                "$sc.Save(); "
                "Write-Output $desktop"
            )
            res = subprocess.run(
                [pwsh, "-NoProfile", "-Command", script],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            desktop_out = (res.stdout or "").strip().splitlines()[-1].strip() if (res.stdout or "").strip() else ""
            if res.returncode != 0 or not desktop_out or not tmp_lnk.is_file():
                raise RuntimeError(f"创建桌面快捷方式失败：{res.stderr.strip() or res.stdout.strip()}")
            resolved_desktop = Path(desktop_out)
        else:
            # Zero-dependency fallback for fresh Windows PCs without PowerShell 7: built-in Windows Script Host (cscript JScript).
            cscript = shutil.which("cscript")
            if not cscript:
                raise RuntimeError("未找到 pwsh 或 cscript，无法创建桌面快捷方式")

            desktop_js = json.dumps(str(resolved_desktop), ensure_ascii=True) if resolved_desktop is not None else 'ws.SpecialFolders("Desktop")'
            tmp_js = tmp_lnk_dir / "mk_shortcut.js"
            tmp_out = tmp_lnk_dir / "desktop.txt"
            js_lines = [
                'var ws = new ActiveXObject("WScript.Shell");',
                'var fso = new ActiveXObject("Scripting.FileSystemObject");',
                f"var desktop = {desktop_js};",
                f"var sc = ws.CreateShortcut({json.dumps(str(tmp_lnk), ensure_ascii=True)});",
                f"sc.TargetPath = {json.dumps(str(target), ensure_ascii=True)};",
                f"sc.Arguments = {json.dumps(args, ensure_ascii=True)};",
                f"sc.WorkingDirectory = {json.dumps(workdir, ensure_ascii=True)};",
                'sc.Description = "Helm";',
                f"sc.IconLocation = {json.dumps(icon_location, ensure_ascii=True)};",
                "sc.Save();",
                f"var out = fso.CreateTextFile({json.dumps(str(tmp_out), ensure_ascii=True)}, true, true);",
                "out.Write(desktop);",
                "out.Close();",
            ]
            tmp_js.write_text("\r\n".join(js_lines) + "\r\n", encoding="ascii")
            res = subprocess.run(
                [cscript, "//Nologo", "//E:JScript", str(tmp_js)],
                capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            desktop_out = tmp_out.read_text(encoding="utf-16", errors="replace").strip() if tmp_out.is_file() else ""
            if res.returncode != 0 or not desktop_out or not tmp_lnk.is_file():
                err_msg = (res.stderr or res.stdout).decode("mbcs", errors="replace").strip()
                raise RuntimeError(f"创建桌面快捷方式失败：{err_msg}")
            resolved_desktop = Path(desktop_out)

        resolved_desktop.mkdir(parents=True, exist_ok=True)
        final_lnk = resolved_desktop / "Helm.lnk"
        shutil.move(str(tmp_lnk), str(final_lnk))
        if not final_lnk.is_file():
            raise RuntimeError(f"创建桌面快捷方式失败：{final_lnk}")
        try:
            import ctypes
            # Targeted SHCNE_UPDATEITEM (0x2000) | SHCNF_PATHW (0x0005): refresh only this .lnk without broadcasting globally.
            ctypes.windll.shell32.SHChangeNotify(0x00002000, 0x0005, str(final_lnk), None)
        except Exception:
            pass
        return {"created": True, "path": str(final_lnk), "target": str(target)}
    finally:
        shutil.rmtree(tmp_lnk_dir, ignore_errors=True)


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


def _configure_panel_logging() -> None:
    root = logging.getLogger("butler_lib")
    if not root.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        root.addHandler(handler)
        root.setLevel(logging.INFO)
        root.propagate = False


def panel_main(*, open_browser: bool = True) -> int:
    _ensure_stdio_streams()
    _configure_panel_logging()
    picker, reused = LocalPicker.attach_or_create(PICKER_PAGE, picker_actions(_context), standalone=True)
    if not reused:
        Thread(target=lambda: setup_probe.run(apply=True), name="guanjia-panel-probe", daemon=True).start()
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
    if launcher is None:
        launcher = _default_launcher()
    if launcher is not None and Path(launcher).is_file():
        cmd = [str(program), "-X", "utf8", str(Path(launcher).resolve()), "--panel-daemon"]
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
    """停止正在后台运行的独立管家面板进程（绝不误杀内嵌了面板的 MCP 宿主进程）。"""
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
    if meta.get("standalone") is not True:
        print(
            f"当前面板内嵌于 MCP 进程 (PID {pid}) 中，为避免中断在飞任务，不会强制终止该进程；"
            "请退出对应宿主客户端后再试。",
            flush=True,
        )
        return 1
    if os.name == "nt":
        kill = subprocess.run(
            ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=10,
        )
        if kill.returncode != 0 and is_alive(pid, created):
            print(f"停止管家面板失败 (PID {pid})：{(kill.stderr or kill.stdout).strip()}", flush=True)
            return 1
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
    _ensure_stdio_streams()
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
    global _last_panel_check_at
    if not stop.is_set():
        try:
            setup_probe.run(apply=True)
        except OSError as exc:
            _log(f"installation probe: {type(exc).__name__}: {exc}")
    if start_panel and not stop.is_set():
        _last_panel_check_at = time.monotonic()
        _start_fixed_panel()
    fast_tasks = (recovery.settle_runs, recovery.reconcile_uncertain_web_runs)
    gc_lock = Lock()

    def _run_gc_async(runs_root: Path) -> None:
        if not gc_lock.acquire(blocking=False):
            return
        try:
            runs_gc.maybe_auto_collect(runs_root)
        except Exception:
            _log(f"maintenance failed: runs_gc.maybe_auto_collect\n{traceback.format_exc()}")
        finally:
            gc_lock.release()

    while not stop.is_set():
        if start_panel:
            _ensure_fixed_panel()
        runs_root = _context.runs_root()
        for task in fast_tasks:
            if stop.is_set():
                return
            try:
                task(runs_root)
            except Exception:
                _log(f"maintenance failed: {task.__module__}.{task.__name__}\n{traceback.format_exc()}")
        if not stop.is_set() and not gc_lock.locked():
            Thread(target=_run_gc_async, args=(runs_root,), name="guanjia-runs-gc", daemon=True).start()
        if stop.wait(10):
            return


def main(*, launcher: Path | None = None, start_panel: bool = True) -> int:
    global _last_panel_check_at
    if sys.stdin is not None and hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    if sys.stderr is None:
        log_path = runtime_config.data_dir() / "panel.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        sys.stderr = log_path.open("a", encoding="utf-8", errors="replace")
    elif hasattr(sys.stderr, "reconfigure"):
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
        _sync_live_host()
        maintenance = Thread(target=_maintain_runs, args=(stop_maintenance, start_panel),
                             name="guanjia-recovery", daemon=True)
        maintenance.start()
        return serve(_handle, _log)
    finally:
        stop_maintenance.set()
        with _context.local_picker_lock:
            picker = _context.local_picker
            _context.local_picker = None
        if picker is not None:
            picker.close()
        if maintenance is not None:
            maintenance.join(timeout=2.0)
        if _registered_live_host:
            try:
                host_links.unregister_live(_registered_live_host)
            except Exception:
                pass
        _context.login_jobs.close()


def cli_main() -> int:
    parser = argparse.ArgumentParser(description="Start the Guanjia MCP server over stdio.")
    parser.add_argument("--no-panel", action="store_true", help="skip starting the loopback panel")
    parser.add_argument("--panel-daemon", action="store_true", help="run the loopback panel without opening a browser")
    parser.add_argument("--panel-start", action="store_true", help="ensure background panel daemon is running and open App window")
    parser.add_argument("--panel-stop", action="store_true", help="stop standalone background panel daemon")
    parser.add_argument("--create-shortcut", action="store_true", help="create desktop .lnk shortcut for the panel")
    args = parser.parse_args()
    if args.panel_daemon:
        return panel_main(open_browser=False)
    if args.panel_start:
        return panel_start(open_browser=True)
    if args.panel_stop:
        return panel_stop()
    if args.create_shortcut:
        _ensure_stdio_streams()
        print(json.dumps(create_desktop_shortcut(), ensure_ascii=False), flush=True)
        return 0
    return main(start_panel=not args.no_panel)


if __name__ == "__main__":
    sys.exit(cli_main())
