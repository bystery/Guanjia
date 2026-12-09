# -*- coding: utf-8 -*-
"""MCP stdio server: exposes the 8 host tools plus panel UI resources."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import traceback
from functools import partial
from pathlib import Path
from threading import Event, Thread

from butler_lib import db, recovery, runs_gc, runtime_config, setup_probe
from butler_lib.backend_runtime import redact
from butler_lib.backends import REGISTRY
from butler_lib.jsonrpc import response as _resp, serve
from butler_lib.panel_assets import app_version, render_panel_html
from butler_lib.picker_http import LocalPicker
from butler_lib.tool_errors import ToolError as _ToolError

from . import mcp_tools_dispatch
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


def _log(*args) -> None:
    print("[guanjia-mcp]", *(redact(str(arg)) for arg in args), file=sys.stderr, flush=True)


def _detached_popen_kwargs(extra_env: dict | None = None) -> dict:
    env = os.environ.copy()
    env.setdefault("GUANJIA_HOOK_ROLE", "worker")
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


def _spawn_runner_detached(cmd: list, log_path, extra_env: dict | None = None) -> tuple[subprocess.Popen, bool]:
    log_fh = log_path.open("ab")
    try:
        try:
            return subprocess.Popen(cmd, stdout=log_fh, stderr=subprocess.STDOUT, **_detached_popen_kwargs(extra_env)), True
        except PermissionError:
            if os.name != "nt":
                raise
            kwargs = _detached_popen_kwargs(extra_env)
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
    runtime_source="plugin_layout" if os.environ.get("GUANJIA_RUNTIME_ROOT") else "repo_fallback",
)


_OWNER_AUTOFILL_TOOLS = frozenset({
    "guanjia_dispatch",
    "guanjia_workflow",
    "guanjia_workflow_resume",
    "guanjia_status",
    "guanjia_model_picker",
    "guanjia_picker_action",
})


def _autofill_host_context(args: dict, tool: str | None = None) -> dict:
    want_owner = tool is None or tool in _OWNER_AUTOFILL_TOOLS
    skip_cwd = tool == "guanjia_dispatch" and bool(args.get("continueFrom"))
    if (args.get("cwd") or skip_cwd) and (args.get("ownerSessionId") or not want_owner):
        return args
    try:
        hint = os.getcwd()
    except OSError:
        hint = None
    ctx = runtime_config.host_context(cwd_hint=hint) or {}
    if not ctx:
        return args
    filled = dict(args)
    if want_owner and not filled.get("ownerSessionId") and ctx.get("ownerSessionId"):
        filled["ownerSessionId"] = ctx["ownerSessionId"]
    if not skip_cwd and not filled.get("cwd") and ctx.get("cwd") and Path(ctx["cwd"]).is_dir():
        filled["cwd"] = ctx["cwd"]
    return filled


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
        "description": "限时查询等待派工或 DAG 子任务（0–300 秒）。到期仅返回 terminal=false，绝不中止后台任务；长任务建议挂回执中的 completionMonitor。",
        "inputSchema": _schema(
            {"runId": {"type": "string"}, "ownerSessionId": {"type": "string", "description": _TASK_OWNER_DESC}, "waitSeconds": {"type": "integer", "minimum": 0, "maximum": 300, "default": 0, "description": "本次查询等待秒数 0–300（默认 0 立即返回；绝不杀任务）"}},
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
                        "maxParallel": {"type": "integer", "minimum": 1, "maximum": 16},
                        "tasks": {"type": "array", "items": _schema({
                            "id": {"type": "string"},
                            "goal": {"type": "string"},
                            "deps": {"type": "array", "items": {"type": "string"}},
                            "stage": {"type": "integer", "minimum": 0},
                            "readOnly": {"type": "boolean", "default": False},
                        }, ["id", "goal"])},
                    },
                },
                "cwd": {"type": "string", "description": "工作目录（绝对路径）"},
            },
            ["plan"],
        ),
    },
    {
        "name": "guanjia_workflow_resume",
        "description": "按工作区/workflowId 恢复。",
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


def _tool_status_visible(args: dict) -> dict:
    return _tool_status(_context, args)


_TOOL_HANDLERS = {
    "guanjia_status": _tool_status_visible,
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


def _tools_for_host() -> list[dict]:
    return [tool for tool in TOOLS if tool["name"] in _VISIBLE_TOOLS]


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
    params = params if isinstance(params, dict) else {}
    name = str(params.get("name") or "")
    args = params.get("arguments")
    if not isinstance(args, dict):
        args = {}
    args = _autofill_host_context(args, name)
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
        print(redact(traceback.format_exc()), file=sys.stderr, end="")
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
        return _resp(
            rid,
            {
                "protocolVersion": client_v if isinstance(client_v, str) and client_v else PROTOCOL_VERSION,
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": dict(SERVER_INFO),
            },
        )
    if method == "ping":
        return _resp(rid, {})
    if method == "resources/list":
        return _resp(rid, {"resources": [{"uri": PICKER_URI, "name": "管家配置面板", "mimeType": PICKER_MIME}]})
    if method == "resources/read":
        if not isinstance(params, dict) or params.get("uri") != PICKER_URI:
            return _resp(rid, error={"code": -32602, "message": "Unknown resource"})
        text = render_panel_html(PICKER_PAGE, version=SERVER_INFO["version"])
        return _resp(rid, {"contents": [{"uri": PICKER_URI, "mimeType": PICKER_MIME, "text": text}]})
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


def panel_main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    setup_probe.run(apply=True)
    picker, reused = LocalPicker.attach_or_create(PICKER_PAGE, picker_actions(_context))
    print(f"管家面板已启动：{picker.url}" if not reused else f"复用管家面板：{picker.url}", flush=True)
    if not reused:
        try:
            picker.wait()
        except KeyboardInterrupt:
            pass
        finally:
            picker.close()
    return 0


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
    stop_maintenance = Event()
    maintenance = None
    try:
        with db.connect():
            pass
        try:
            setup_probe.run(apply=True)
        except OSError as exc:
            _log("installation probe:", type(exc).__name__)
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
    args = parser.parse_args()
    return main(start_panel=not args.no_panel)


if __name__ == "__main__":
    sys.exit(cli_main())
