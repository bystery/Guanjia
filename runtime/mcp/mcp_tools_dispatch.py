# -*- coding: utf-8 -*-
"""MCP tools: guanjia_dispatch and guanjia_stop."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from butler_lib import readiness as executor_readiness
from butler_lib import (
    db,
    dispatch_queue,
    executor_policy,
    managed_cli,
    orders,
    parent_chain,
    process_identity,
    queue_store,
    runs_store,
    runtime_config,
)
from butler_lib.backend_browser import SITE_ADAPTERS
from butler_lib.backends import backend_name, get_backend
from butler_lib.fs_safety import rmtree_force
from butler_lib.path_security import (
    anchor_path, canonical_display, check_allowed_paths, check_attachments, same_cwd, within as _within,
)
from butler_lib.runner_common import cancelled_chain, prepare_run_dir, refused_chain
from butler_lib.tool_errors import ToolError as _ToolError
from .mcp_context import McpContext, check_session_access, require, require_cwd, require_run_scope, resolve_run_id, wait_budget, watch_command

DISPATCH_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "goal": {"type": "string", "description": "任务目标"},
        "cwd": {"type": "string", "description": "工作目录"},
        "readOnly": {"type": "boolean", "default": False, "description": "只读任务在原 cwd 执行；默认在隔离副本执行后自动合回"},
        "attachments": {"type": "array", "items": {"type": "string"}, "description": "已授权材料绝对路径"},
        "backend": {"type": "string", "description": "指定执行者；留空由队列自动分配"},
        "model": {"type": "string", "description": "仅当用户明确要求指定模型时传入，须同时指定 backend；平时一律省略由管家面板管理"},
        "effort": {"type": "string", "description": "仅当用户明确要求指定思考程度时传入，须同时指定 backend；平时一律省略由管家面板管理"},
        "access": {"type": "string", "enum": ["full", "accept-edits"], "description": "执行权限档"},
        "continueFrom": {"type": "string", "description": "续接的上一轮 runId"},
        "sessionHandoff": {"type": "boolean", "default": False, "description": "原会话失效/限流时基于 continueFrom 新开会话接力"},
        "expectedArtifacts": {
            "type": "array",
            "description": "文件交付要求（逐个校验文件存在性与内容）",
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对 cwd 或 allowedPaths 内的文件路径"},
                    "contains": {"type": "string", "description": "文件须包含的子串（可选）"},
                    "mustContain": {"type": "string", "description": "contains 的别名（可选）"},
                },
                "required": ["path"],
            },
        },
        "acceptance": {
            "type": "array",
            "description": "自动验收条件（按顺序逐条校验）",
            "items": {
                "oneOf": [
                    {
                        "type": "object",
                        "properties": {
                            "type": {"const": "file_contains"},
                            "path": {"type": "string", "description": "相对 cwd 或 allowedPaths 内的文件路径"},
                            "value": {"type": "string", "description": "文件须包含的文本"},
                        },
                        "required": ["type", "path", "value"],
                    },
                    {
                        "type": "object",
                        "properties": {
                            "type": {"const": "file_not_empty"},
                            "path": {"type": "string", "description": "相对 cwd 或 allowedPaths 内的文件路径"},
                        },
                        "required": ["type", "path"],
                    },
                    {
                        "type": "object",
                        "properties": {"type": {"const": "reply_non_empty"}},
                        "required": ["type"],
                    },
                    {
                        "type": "object",
                        "properties": {
                            "type": {"const": "reply_contains"},
                            "value": {"type": "string", "description": "完整原生回复须包含的非空文本"},
                        },
                        "required": ["type", "value"],
                    },
                    {
                        "type": "object",
                        "properties": {
                            "type": {"const": "script"},
                            "cmd": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "命令与参数数组（允许 python|python3|py -m <白名单模块> [args]、python <相对 .py>、node --test [相对 .js/.mjs/.cjs...]、node --check <相对脚本>、node <相对脚本>）",
                            },
                            "path": {"type": "string", "description": "可选：限制在允许目录内的相关路径"},
                        },
                        "required": ["type", "cmd"],
                    },
                ],
            },
        },
        "projectContext": {"type": "string", "description": "背景；网页并入 goal"},
        "ownerSessionId": {"type": "string", "description": "会话标识"},
        "taskId": {"type": "string", "description": "外部任务 id"},
        "allowedPaths": {"type": "array", "items": {"type": "string"}, "description": "cwd 外可写路径"},
    },
    "required": ["goal"],
}

_MULTI_STAGE_KEYS = ("stages", "tasks", "plan")
_WEB_DIRECT_BACKENDS = dispatch_queue.DIRECT_WEB_BACKENDS
_CONTINUE_CODES = ("E_MANAGED_RUN_NOT_RESUMABLE", "E_MANAGED_RUN_NOT_FOUND")
_CONTINUE_UNAVAILABLE_DETAIL = "该轮未确认终态或身份不匹配，无法续聊；请先用 guanjia_result 核对或新开派工。"
_CONTINUE_IDENTITY_DETAIL = "原生会话续聊身份校验未通过，须从最新已确认回执续接"

_CANCEL_GRACE_NOTE = "停止请求已记录，终态由执行者回执与进程状态决定。"
_STOP_WAIT_MAX_SECONDS = 300
_STOP_POLL_SECONDS = 0.1


def _canonical_run_id(ctx: McpContext, raw) -> tuple[str | None, dict | None]:
    run_id, _order, bad = resolve_run_id(ctx.runs_root(), raw)
    return (run_id, None) if bad is None else (None, bad)


def _display_scope_value(value) -> str:
    return json.dumps(value, ensure_ascii=False) if isinstance(value, str) and value else "（未提供）"


def _scope_mismatch_detail(args: dict, previous: dict) -> str:
    explicit_backend = args.get("backend").strip() if isinstance(args.get("backend"), str) and args.get("backend").strip() else None
    rows = []
    for name, expected, provided, same in (
        ("cwd", previous.get("cwd"), args.get("cwd"), "cwd" in args and same_cwd(args.get("cwd"), previous.get("cwd"))),
        ("backend", previous.get("backend"), explicit_backend, explicit_backend is not None and backend_name(explicit_backend) == previous.get("backend")),
    ):
        if provided is None:
            continue
        rows.append(f"{name}：请求值 {_display_scope_value(provided)} vs 上轮值 {_display_scope_value(expected)}（{'一致' if same else '不一致'}）")
    return (
        f"续聊参数与上一轮不一致（{'；'.join(rows) or '无'}）；"
        f"省略 backend 可沿用上轮执行者，cwd 须为 {_display_scope_value(previous.get('cwd'))}。"
    )


def _continue_error(code: str, *, args: dict | None = None, previous: dict | None = None) -> _ToolError:
    if code == "E_MANAGED_SCOPE_MISMATCH" and isinstance(args, dict) and isinstance(previous, dict):
        return _ToolError(code, _scope_mismatch_detail(args, previous))
    if code == "E_MANAGED_MODEL_CHANGE_REQUIRES_HANDOFF":
        return _ToolError(code, "原原生会话不支持直接切换模型；请传 sessionHandoff=true 开启新会话接力，或省略 model 沿用原模型。")
    detail = _CONTINUE_UNAVAILABLE_DETAIL if code in _CONTINUE_CODES else _CONTINUE_IDENTITY_DETAIL
    return _ToolError(code, detail)


def _inherit_continue_from(ctx: McpContext, args: dict) -> tuple[dict, dict | None]:
    continue_from = args.get("continueFrom")
    if continue_from is None:
        return args, None
    run_id, bad = _canonical_run_id(ctx, continue_from)
    if bad is not None:
        raise _ToolError(
            bad.get("error") or "E_RUN_NOT_FOUND",
            bad.get("detail") or "无法定位要续接的派工；请使用派工回执里的 runId",
            extra={"recentRuns": bad["recentRuns"]} if isinstance(bad.get("recentRuns"), list) else None,
        )
    root = ctx.runs_root()
    require_run_scope(root, run_id, args, strict_owner=True)
    if "sessionHandoff" in args and type(args["sessionHandoff"]) is not bool:
        raise _ToolError("E_MANAGED_OPTIONS", "sessionHandoff 必须为布尔值")
    handoff = args.get("sessionHandoff") is True
    try:
        previous = managed_cli.read_order(root, run_id) if handoff else managed_cli.prior_order(root, run_id)
    except (ValueError, TypeError) as exc:
        code = str(exc) if isinstance(exc, ValueError) else "E_BAD_MANAGED_RUN_ID"
        raise _continue_error(code) from exc
    if handoff and not previous:
        raise _continue_error("E_MANAGED_RUN_NOT_FOUND")
    explicit_backend = args.get("backend").strip() if isinstance(args.get("backend"), str) and args.get("backend").strip() else None
    explicit_cwd = args.get("cwd")
    if (
        (explicit_cwd is not None and not same_cwd(explicit_cwd, previous["cwd"]))
        or (not handoff and explicit_backend is not None and backend_name(explicit_backend) != previous["backend"])
    ):
        raise _continue_error("E_MANAGED_SCOPE_MISMATCH", args=args, previous=previous)
    prior_read_only = previous.get("readOnly", False)
    if "readOnly" in args and args["readOnly"] != prior_read_only:
        raise _ToolError("E_MANAGED_WORKSPACE_MODE", "续聊须保持上一轮的 readOnly 工作目录模式")
    original_goal = previous.get("originalGoal") or previous.get("goal")
    merged = {
        **args,
        "continueFrom": run_id,
        "readOnly": prior_read_only,
        "cwd": previous["cwd"],
        "managedSession": True,
        **({"originalGoal": original_goal} if isinstance(original_goal, str) and original_goal.strip() else {}),
        **({"managedPreviousRunId": run_id, "sessionHandoff": True} if handoff else {}),
        "ownerSessionId": (args["ownerSessionId"] if args.get("ownerSessionId") is not None
                           else previous.get("ownerSessionId")),
        "contextWindow": args.get("contextWindow") or previous.get("contextWindow"),
        "access": args.get("access", previous.get("access")),
    }
    cleaned = {key: value for key, value in merged.items() if value is not None}
    return cleaned, (None if handoff else previous)


def _availability_precheck(backend: str) -> dict | None:
    status = executor_readiness.backend_status(backend)
    readiness = executor_readiness.backend_readiness(backend, status)
    if readiness.get("state") != "blocked" or readiness.get("tier") == executor_readiness.CDP_BLOCKED:
        return None
    reason = readiness.get("reason") or "该执行者当前不可用"
    action = readiness.get("userAction") or "在管家设置检查该执行者后重试"
    return {
        "accepted": False,
        "error": "E_BACKEND_UNAVAILABLE",
        "detail": f"当前不可派工：{reason}。下一步：{action}",
        "reason": reason,
        "isError": True,
    }


def _queue_admit_rejection(verdict: dict) -> dict:
    return {
        "accepted": False,
        "error": verdict.get("error_code") or "E_QUEUE_ADMIT_REJECTED",
        "detail": verdict.get("error") or "统一队列拒绝受理",
        **({"diagnostics": verdict["diagnostics"]} if verdict.get("diagnostics") else {}),
        "isError": True,
    }


def _tool_dispatch(ctx: McpContext, args: dict) -> dict:
    for key in _MULTI_STAGE_KEYS:
        if args.get(key) is not None:
            return {
                "accepted": False,
                "error": "E_MULTI_STAGE_USE_WORKFLOW",
                "detail": f"检测到多阶段结构（{key}）；单任务派工请勿传入，多阶段请改用 guanjia_workflow。",
                "isError": True,
            }
    if args.get("account") is not None:
        return {
            "accepted": False, "error": "E_BACKEND_QUEUE_HINT", "isError": True,
            "detail": f"账号由统一队列自动分配，请在配置面板 {runtime_config.panel_url()} 配置账号。",
        }

    orders.validate_input_fields(args)
    args, previous = _inherit_continue_from(ctx, args)
    scope = ctx.session_scope(args)
    try:
        backend = orders.resolve_requested_backend(args.get("backend"), hint="留空即由统一队列自动分配")
    except _ToolError as exc:
        return {"accepted": False, "error": exc.code, "detail": exc.detail, "isError": True}
    if override_err := orders.validate_model_override(args, backend):
        return {"accepted": False, "error": override_err[0], "detail": override_err[1], "isError": True}
    if args.get("model") is not None:
        args = {**args, "explicitModel": True}
    if args.get("effort") is not None:
        args = {**args, "explicitEffort": True}
    web_direct = backend in _WEB_DIRECT_BACKENDS if backend is not None else False
    pinned_cli_backend = backend if (backend is not None and not web_direct) else None
    goal = require(args, "goal")
    if not isinstance(goal, str):
        raise _ToolError("E_BAD_GOAL", "任务目标必须是文字")
    cwd_raw = require_cwd(args)
    orders.validate_input_fields(args)

    roots, source = ctx.allowed_roots()
    adapter = None
    if web_direct:
        check_session_access(backend)
        adapter = get_backend(backend)
        if adapter.reply_only:
            args = {key: value for key, value in args.items() if key != "access"}
    managed = orders.managed_session(args, backend)
    if web_direct and managed:
        if not adapter.supports_managed_session:
            raise _ToolError("E_NATIVE_SESSION_UNSUPPORTED", "当前执行者未接入原生会话管理")
        if args.get("access") not in (None, *executor_policy.ACCESS_MODES):
            raise _ToolError("E_MANAGED_OPTIONS", "管理型会话必须保留执行者，并使用支持的权限档")
    if roots and not _within(cwd_raw, roots):
        return {
            "accepted": False,
            "error": "E_CWD_OUTSIDE_ALLOWED_ROOTS",
            "detail": f"cwd 不在允许根内: {cwd_raw}（source={source}）",
            "isError": True,
        }
    _, err = check_allowed_paths(args.get("allowedPaths"), cwd_raw, roots)
    if err is not None:
        return {"accepted": False, "error": err[0], "detail": err[1], "isError": True}
    if err := check_attachments(args.get("attachments"), cwd_raw, roots):
        return {"accepted": False, "error": err[0], "detail": err[1], "isError": True}

    resolved_cwd = canonical_display(cwd_raw)
    if resolved_cwd is None:
        return {"accepted": False, "error": "E_BAD_CWD", "detail": f"工作目录无法解析: {cwd_raw}", "isError": True}
    cwd = Path(resolved_cwd).resolve()
    if pinned_cli_backend:
        check_session_access(pinned_cli_backend)
    order = orders.build_and_validate_order(
        {**args, "goal": goal, "managedSession": managed, "sessionScope": scope or ctx.connection_scope},
        cwd, backend=backend if web_direct else None, pinned_backend=pinned_cli_backend,
    )
    if args.get("parentRunId") is not None:
        parent_id = args["parentRunId"]
        if not isinstance(parent_id, str) or not parent_chain.RUN_ID_RE.fullmatch(parent_id):
            raise _ToolError("E_BAD_PARENT_RUN_ID", "parentRunId 必须是 w-butler-<32hex> 形式的 runId")
        try:
            parent_chain.validate_parent(ctx.runs_root(), parent_id, order)
        except ValueError as exc:
            raise _ToolError(str(exc), "parentRunId 归属校验未通过（父订单须存在且与当前 cwd/owner 一致）") from exc
    if managed:
        order["managedSession"] = True
    if not cwd.is_dir():
        return {
            "accepted": False,
            "error": "E_CWD_MISSING",
            "detail": "工作目录不存在，请提供真实存在的项目目录",
            "cwd": str(cwd),
            "isError": True,
        }
    if _within(cwd, [runtime_config.data_dir() / "workcopies", runtime_config.data_dir() / "workspaces"]):
        raise _ToolError("E_WORKCOPY_CWD_INTERNAL", "请使用原项目 cwd")
    if web_direct and (error := orders.validate_options(args, backend)):
        return {"accepted": False, "error": error, "isError": True}
    return _submit_dispatch(ctx, order, previous, managed=managed, web_direct=web_direct)


def _submit_dispatch(ctx: McpContext, order: dict, previous: dict | None, *,
                     managed: bool, web_direct: bool) -> dict:
    root = ctx.runs_root()
    if web_direct:
        unavailable = _availability_precheck(order["backend"])
        if unavailable is not None:
            return unavailable
    pinned_backend = backend_name(order.get("pinnedBackend"))
    pinned_account = order.get("pinnedAccount")
    if previous is not None:
        pinned_backend = backend_name(previous.get("backend") or previous.get("pinnedBackend"))
        pinned_account = previous.get("managedAccount") or previous.get("account") or previous.get("pinnedAccount")
        if not pinned_backend or not pinned_account:
            raise _continue_error("E_MANAGED_IDENTITY_UNVERIFIED")
        order.update(pinnedBackend=pinned_backend, pinnedAccount=pinned_account)

    admission = None if web_direct else dispatch_queue.capture_admission()
    directory = prepare_run_dir(order)
    recorded = False
    try:
        result = _record_submission(root, order, previous, managed=managed, admission=admission,
                                    pinned_backend=pinned_backend, pinned_account=pinned_account)
        if result is not None and not result.get("accepted"):
            return _queue_admit_rejection(result)
        recorded = True
    finally:
        if not recorded:
            rmtree_force(directory)
    return _launch_dispatch(ctx, order, queue_verdict=result)


def _record_submission(root: Path, order: dict, previous: dict | None, *, managed: bool,
                       admission: dispatch_queue.AdmissionSnapshot | None,
                       pinned_backend: str | None, pinned_account: str | None) -> dict | None:
    verdict = None
    with db.transaction() as conn:
        unique, _ = orders.check_duplicate_request(order, conn=conn)
        if not unique:
            return {"error_code": "E_DUPLICATE_REQUEST", "error": "该 requestId 已有派工记录"}
        if order.get("parentRunId"):
            try:
                parent_chain.validate_parent(root, order["parentRunId"], order, conn=conn)
            except ValueError as exc:
                raise _ToolError(str(exc), "parentRunId 归属校验未通过") from exc
        if admission is not None:
            override_model = order.get("model") if order.get("explicitModel") else None
            verdict = dispatch_queue.admit_in_transaction(conn, admission, order["runId"],
                                                          pinned_backend=pinned_backend,
                                                          pinned_account=pinned_account,
                                                          model_override=override_model)
            if not verdict.get("accepted"):
                return verdict
        if managed:
            try:
                managed_cli.reserve(conn, root, order, previous)
            except ValueError as exc:
                raise _continue_error(str(exc)) from exc
        orders.record_dispatch(conn, order, root)
    return verdict


def _launch_dispatch(ctx: McpContext, order: dict, *, queue_verdict: dict | None) -> dict:
    run = order["runId"]
    run_dir = ctx.runs_root() / run
    try:
        ctx.spawn_runner_detached([*ctx.runner_command, run], run_dir / "dispatch-runner.log")
    except OSError as exc:
        ctx.log(f"runner failed to start for {run}: {exc}")
        error = "E_RUNNER_START"
        with db.transaction() as conn:
            queue_store.remove_pending(conn, run)
            runs_store.finish(conn, run, refused_chain(order, error, str(exc)))
        return {"runId": run, "accepted": False, "error": error, "isError": True,
                "detail": "派工进程未启动，请查看该 run 目录下的 dispatch-runner.log"}
    return _dispatch_response(order, queue_verdict=queue_verdict)


def _dispatch_response(order: dict, *, queue_verdict: dict | None = None) -> dict:
    out = {"runId": order["runId"], "status": "submitted", "queued": bool((queue_verdict or {}).get("queued"))}
    if os.name == "nt":
        out["completionMonitor"] = _completion_monitor(order)
    if order.get("taskId") is not None:
        out["taskId"] = order["taskId"]
    return out


def _completion_monitor(order: dict) -> dict:
    return {
        **watch_command("watch_workflow.py", "--run", runtime_config.data_dir(), order["runId"], order["requestId"]),
        "watchdogSeconds": runtime_config.completion_watchdog_seconds(),
        "autoConfirm": True,
        "liveness": {"checkIntervalSeconds": 20,
                     "stallSeconds": runs_store.stall_seconds(order.get("backend")), "event": "guanjia.stalled"},
    }


def _stop_wait_seconds(args: dict) -> int:
    value = args.get("waitSeconds", 0)
    if type(value) is not int or not 0 <= value <= _STOP_WAIT_MAX_SECONDS:
        raise _ToolError("E_BAD_WAIT_SECONDS", f"waitSeconds 必须为 0 到 {_STOP_WAIT_MAX_SECONDS} 的整数")
    return value


def _stop_terminal_response(row, *, waited=False) -> dict:
    out = {"runId": row["run_id"], "stoppable": False,
           "reason": "execution_unknown" if row["state"] == "unknown" else "already_finished"}
    if waited:
        out["status"] = "cancelled" if row["state"] == "cancelled" else "terminal"
    return out


def _tool_stop(ctx: McpContext, args: dict) -> dict:
    wait_s = _stop_wait_seconds(args)
    _, run_id, bad = ctx.located_run(args, stoppable=False)
    if bad is not None:
        if bad.get("error") == "E_RUN_NOT_FOUND" and parent_chain.RUN_ID_RE.fullmatch(run_id):
            from .mcp_tools_workflow import stop_workflow_task

            pending = stop_workflow_task(ctx, args, run_id)
            if pending is not None:
                return pending
            if runs_store.get(run_id) is not None:
                return _tool_stop(ctx, args)
        return bad
    with db.transaction() as conn:
        row = runs_store.get(run_id, conn=conn)
        if row["finished_at"] is not None:
            return _stop_terminal_response(row)
        order = runs_store.order_of(row)
        if args.get("ownerSessionId") and not ctx.record_visible(order, ctx.session_scope(args)):
            raise _ToolError("E_SESSION_SCOPE_MISMATCH", "当前主会话不能停止该派工")
        latest = runs_store.latest_attempt(run_id, conn=conn)
        attempt_id = latest["attempt_id"] if latest is not None else None
        pending = queue_store.remove_pending(conn, run_id)
        worker_alive = (
            row["runner_pid"] is not None
            and process_identity.is_alive(row["runner_pid"], row["runner_create_time"])
        )
        if pending and latest is not None and worker_alive:
            stamp = runs_store.request_cancel(conn, run_id)
        elif pending or (row["runner_pid"] is None and latest is None):
            runs_store.request_cancel(conn, run_id)
            runs_store.finish(conn, run_id, cancelled_chain(order), attempt_id=attempt_id)
            return {"runId": run_id, "cancelled": True, "fromQueue": True,
                    "note": "已取消排队任务，未发送任何执行者。"}
        else:
            backend = row["backend"] or ""
            if backend.endswith("_web"):
                site = SITE_ADAPTERS.get(backend.removesuffix("_web"))
                cap = getattr(site, "upload_capability", None)
                if not isinstance(cap, dict) or not cap.get("cancellable"):
                    return {"runId": run_id, "stoppable": False, "reason": "cancel_unsupported",
                            "advice": "该站点暂不支持取消，将等待其运行至终态。"}
            else:
                if not order.get("managedSession"):
                    return {"runId": run_id, "stoppable": False, "reason": "execution_cancel_unavailable",
                            "advice": "未启用托管会话，无法发送中断信号，请用 guanjia_result 查询终态。"}
            stamp = runs_store.request_cancel(conn, run_id)
    if stamp is None:
        return _stop_terminal_response(runs_store.get(run_id))
    with wait_budget(wait_s) as budget:
        deadline = time.monotonic() + budget
        while True:
            row = runs_store.get(run_id)
            if row["finished_at"] is not None:
                return _stop_terminal_response(row, waited=True)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"runId": run_id, "stoppable": True, "status": "cancel_requested",
                        "note": _CANCEL_GRACE_NOTE}
            time.sleep(min(_STOP_POLL_SECONDS, remaining))
