# -*- coding: utf-8 -*-
"""MCP tools: guanjia_dispatch and guanjia_stop."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from butler_lib.fs_safety import read_json_dict

from butler_lib import readiness as executor_readiness
from butler_lib import (
    dispatch_contract,
    dispatch_queue,
    dispatch_template,
    executor_policy,
    managed_cli,
    monitor,
    observation,
    orders,
    parent_chain,
    project_rules,
    recovery,
    runtime_config,
)
from butler_lib.backend_browser import SITE_ADAPTERS
from butler_lib.backends import backend_name, get_backend
from butler_lib.path_security import anchor_path, realpath as _realpath, within as _within
from butler_lib.storage import now_iso, write_json
from butler_lib.tool_errors import ToolError as _ToolError
from .mcp_context import McpContext, check_session_access, require, require_run_scope, resolve_run_id
from .result_presenter import read_result_record as _read_result_record

DISPATCH_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "goal": {"type": "string", "description": "任务目标"},
        "cwd": {"type": "string", "description": "工作目录"},
        "attachments": {"type": "array", "items": {"type": "string"}, "description": "已授权材料绝对路径"},
        "backend": {"type": "string", "description": "可选：指定执行者（如 deepseek_web/gemini_web/codex/qoder_cn）；留空由统一队列自动分配"},
        "access": {"type": "string", "enum": ["full", "accept-edits"], "description": "执行权限档"},
        "continueFrom": {"type": "string", "description": "续接的上一轮 runId"},
        "expectedArtifacts": {"type": "array", "items": {"type": "object"}, "description": "文件交付要求"},
        "acceptance": {"type": "array", "items": {"type": "object"}, "description": "自动验收条件"},
        "projectContext": {"type": "string", "description": "背景；网页并入 goal"},
        "ownerSessionId": {"type": "string", "description": "会话标识"},
        "taskId": {"type": "string", "description": "外部任务 id"},
        "allowedPaths": {"type": "array", "items": {"type": "string"}, "description": "cwd 外可写路径"},
    },
    "required": ["goal"],
}

ATTACHMENTS_PROPERTY = DISPATCH_INPUT_SCHEMA["properties"]["attachments"]
_MULTI_STAGE_KEYS = ("stages", "tasks", "plan")
_WEB_DIRECT_BACKENDS = dispatch_queue.DIRECT_WEB_BACKENDS
_CONTINUE_CODES = ("E_MANAGED_RUN_NOT_RESUMABLE", "E_MANAGED_RUN_NOT_FOUND")
_CONTINUE_UNAVAILABLE_DETAIL = (
    "该轮没有已确认终态回执（或身份不一致），不能续聊。先 guanjia_result 查看；"
    "若进程已消失，按产物/mtime 评估后全新派工，不要 continueFrom。"
)
_CONTINUE_IDENTITY_DETAIL = "原生会话续聊校验未通过：须从该会话最新一轮已确认回执续接，且身份核对一致"

_CANCEL_GRACE_NOTE = "请求已落盘，15 秒宽限后按进程证据收口；不强杀、不伪造终态。"
_STOP_WAIT_DEFAULT_SECONDS = 10
_STOP_WAIT_MAX_SECONDS = 25
_STOP_POLL_SECONDS = 0.1


def _validate_attachments(value) -> list:
    if not isinstance(value, list):
        raise _ToolError("E_BAD_ATTACHMENTS", "attachments 必须是字符串数组（用户已授权材料的绝对路径列表）")
    for i, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise _ToolError("E_BAD_ATTACHMENTS", f"attachments[{i}] 必须是非空字符串绝对路径，请提供已授权文件的完整路径")
        if not os.path.isabs(item):
            raise _ToolError("E_BAD_ATTACHMENTS", f"attachments[{i}] 必须是绝对路径，收到相对路径 {item!r}；请提供完整绝对路径")
    return value


def _canonical_run_id(ctx: McpContext, raw) -> tuple[str | None, dict | None]:
    run_id, _order, bad = resolve_run_id(ctx.runs_root(), raw)
    return (run_id, None) if bad is None else (None, bad)


def _display_scope_value(value) -> str:
    return json.dumps(value, ensure_ascii=False) if isinstance(value, str) and value else "（未提供）"


def _scope_mismatch_detail(args: dict, previous: dict) -> str:
    explicit_backend = args.get("backend").strip() if isinstance(args.get("backend"), str) and args.get("backend").strip() else None
    rows = []
    for name, expected, provided, same in (
        ("account", previous.get("managedAccount"), args.get("account"), "account" in args and args.get("account") == previous.get("managedAccount")),
        ("cwd", previous.get("cwd"), args.get("cwd"), "cwd" in args and _realpath(args.get("cwd")) == previous.get("cwd")),
        ("backend", previous.get("backend"), explicit_backend, explicit_backend is not None and backend_name(explicit_backend) == previous.get("backend")),
    ):
        if provided is None:
            continue
        rows.append(f"{name}：请求值 {_display_scope_value(provided)} vs 上轮值 {_display_scope_value(expected)}（{'一致' if same else '不一致'}）")
    return (
        f"续聊参数与上一轮不一致。字段对照：{'；'.join(rows) or '（无）'}。"
        f"修正建议（可复制）：省略 account 与 backend（执行者与账号由统一队列按上一轮自动钉住）；"
        f"cwd 传回 {_display_scope_value(previous.get('cwd'))}。"
    )


def _continue_error(code: str, *, args: dict | None = None, previous: dict | None = None) -> _ToolError:
    if code == "E_MANAGED_SCOPE_MISMATCH" and isinstance(args, dict) and isinstance(previous, dict):
        return _ToolError(code, _scope_mismatch_detail(args, previous))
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
    try:
        previous = managed_cli.prior_order(root, run_id)
    except (ValueError, TypeError) as exc:
        code = str(exc) if isinstance(exc, ValueError) else "E_BAD_MANAGED_RUN_ID"
        raise _continue_error(code) from exc
    explicit_backend = args.get("backend").strip() if isinstance(args.get("backend"), str) and args.get("backend").strip() else None
    explicit_account = args.get("account")
    explicit_cwd = args.get("cwd")
    if (
        (explicit_account is not None and explicit_account != previous.get("managedAccount"))
        or (explicit_cwd is not None and _realpath(explicit_cwd) != previous["cwd"])
        or (explicit_backend is not None and backend_name(explicit_backend) != previous["backend"])
    ):
        raise _continue_error("E_MANAGED_SCOPE_MISMATCH", args=args, previous=previous)
    merged = {
        **args,
        "cwd": previous["cwd"],
        "managedSession": True,
        "model": args.get("model") or previous.get("model"),
        "effort": args.get("effort") or previous.get("effort"),
        "contextWindow": args.get("contextWindow") or previous.get("contextWindow"),
        "access": args.get("access", previous.get("access")),
    }
    return {key: value for key, value in merged.items() if value is not None}, previous


def _reply_only_arguments(goal: str, args: dict) -> tuple[str, dict]:
    args = dict(args)
    context = args.get("projectContext")
    if isinstance(context, str):
        args.pop("projectContext")
        if context.strip():
            goal = f"{goal.rstrip()}\n\n【项目上下文】\n{context.strip()}"
    args.pop("access", None)
    return goal, args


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
        "isError": True,
    }


def _tool_dispatch(ctx: McpContext, args: dict) -> dict:
    for key in _MULTI_STAGE_KEYS:
        if args.get(key) is not None:
            return {
                "accepted": False,
                "error": "E_MULTI_STAGE_USE_WORKFLOW",
                "detail": f"检测到多阶段/多执行者结构（{key}）。guanjia_dispatch 只执行单个任务；请改用 guanjia_workflow。",
                "isError": True,
            }
    if args.get("account") is not None:
        return {
            "accepted": False, "error": "E_BACKEND_QUEUE_HINT", "isError": True,
            "detail": f"账号由统一队列自动分配，请在配置面板 {runtime_config.panel_url()} 配置账号。",
        }

    scope = ctx.session_scope(args)
    args, previous = _inherit_continue_from(ctx, args)
    raw_backend = args.get("backend")
    if raw_backend is not None and not isinstance(raw_backend, str):
        return {"accepted": False, "error": "E_BAD_BACKEND", "detail": "backend 必须是字符串；留空即由统一队列自动分配", "isError": True}
    requested_backend = raw_backend.strip() if isinstance(raw_backend, str) else ""
    backend = backend_name(requested_backend) if requested_backend else None
    if requested_backend and backend is None:
        return {"accepted": False, "error": "E_BAD_BACKEND", "detail": f"未知执行者 {requested_backend!r}；留空即由统一队列自动分配", "isError": True}
    web_direct = backend in _WEB_DIRECT_BACKENDS if backend is not None else False
    pinned_cli_backend = backend if (backend is not None and not web_direct) else None
    goal = require(args, "goal")
    if not isinstance(goal, str):
        raise _ToolError("E_BAD_GOAL", "任务目标必须是文字")
    attachments = _validate_attachments(args["attachments"]) if args.get("attachments") is not None else []
    cwd_raw = str(require(args, "cwd"))

    roots, source = ctx.allowed_roots()
    adapter = None
    if web_direct:
        check_session_access(backend)
        adapter = get_backend(backend)
        if adapter.reply_only:
            goal, args = _reply_only_arguments(goal, args)
    managed = args.get("managedSession", True if not web_direct else adapter.managed_run is not None)
    if not isinstance(managed, bool):
        raise _ToolError("E_BAD_MANAGED_MODE", "managedSession 必须为布尔值")
    if web_direct and managed:
        if adapter.managed_run is None:
            raise _ToolError("E_NATIVE_SESSION_UNSUPPORTED", "当前执行者未接入原生会话管理")
        if args.get("access") not in (None, *executor_policy.ACCESS_MODES):
            raise _ToolError("E_MANAGED_OPTIONS", "管理型会话必须保留执行者，并使用支持的权限档")
        if args.get("effort") not in (None, "product_default", *adapter.managed_efforts):
            raise _ToolError("E_MANAGED_EFFORT", "请使用该思考档对应的原生模型 ID")
    if roots and not _within(cwd_raw, roots):
        return {
            "accepted": False,
            "error": "E_CWD_OUTSIDE_ALLOWED_ROOTS",
            "detail": f"cwd 不在任何允许根内: {cwd_raw}（resolved={_realpath(cwd_raw)!r}；允许根 source={source} resolved={[ _realpath(r) for r in roots]!r}）",
            "isError": True,
        }
    allowed_paths = [str(x) for x in (args.get("allowedPaths") or [])]
    for p in allowed_paths:
        q = anchor_path(p, cwd_raw)
        if roots and not _within(q, roots):
            return {"accepted": False, "error": "E_ALLOWED_PATH_OUTSIDE_ROOTS", "detail": f"allowedPaths 项不在任何允许根内: {p}", "isError": True}

    resolved_cwd = _realpath(cwd_raw)
    if resolved_cwd is None:
        return {"accepted": False, "error": "E_BAD_CWD", "detail": f"工作目录无法解析（路径无效或断链）: {cwd_raw}", "isError": True}
    cwd = Path(resolved_cwd).resolve()
    order = orders.build_order(backend, goal, cwd) if web_direct else orders.build_order(None, goal, cwd, mode="queue_auto")
    if pinned_cli_backend:
        check_session_access(pinned_cli_backend)
        order["pinnedBackend"] = pinned_cli_backend
    order["sessionScope"] = scope or ctx.connection_scope
    if args.get("ownerSessionId"):
        order["ownerSessionId"] = args["ownerSessionId"]
    order["goal"] = goal
    if attachments:
        order["attachments"] = attachments
    if web_direct:
        rules = project_rules.path_for(cwd, backend)
        if rules.is_file() and not rules.is_symlink() and _within(rules, [cwd]):
            order["projectInstructionsFile"] = rules.name
    if allowed_paths:
        order["allowedPaths"] = allowed_paths
    for key in (
        "taskId", "expectedArtifacts", "expectedReply", "acceptance", "projectContext",
        "model", "effort", "contextWindow", "access", "conversationId", "targetId",
    ):
        if args.get(key) is not None:
            order[key] = args[key]
    if "reportChildren" in args:
        if type(args["reportChildren"]) is not bool:
            raise _ToolError("E_BAD_CHILD_REPORT_MODE", "reportChildren 必须为布尔值")
        if args["reportChildren"]:
            order["reportChildren"] = True
    if args.get("parentRunId") is not None:
        parent_id = args["parentRunId"]
        if not isinstance(parent_id, str) or not parent_chain.RUN_ID_RE.fullmatch(parent_id):
            raise _ToolError("E_BAD_PARENT_RUN_ID", "parentRunId 必须是 w-butler-<32hex> 形式的 runId")
        order["parentRunId"] = parent_id
        try:
            parent_chain.validate_parent(ctx.runs_root(), parent_id, order)
        except ValueError as exc:
            raise _ToolError(str(exc), "parentRunId 归属校验未通过（父订单须存在且同 cwd/owner，防伪造归属）") from exc
    if managed:
        order.update(managedSession=True, ownerSessionId=args.get("ownerSessionId"))
        if web_direct:
            policy = executor_policy.read(backend)
            if not previous and not executor_policy.ordered_models(policy):
                order.setdefault("model", policy.get("defaultModel") or adapter.default_model)
            order.setdefault("access", executor_policy.execution_access(policy))
    if not cwd.is_dir():
        return {
            "accepted": False,
            "error": "E_CWD_MISSING",
            "detail": "工作目录不存在：请提供真实存在的项目目录（管家不会自动创建目录）",
            "cwd": str(cwd),
            "isError": True,
        }
    if web_direct and (error := orders.validate_options(args, backend)):
        return {"accepted": False, "error": error, "isError": True}
    valid, errors = orders.validate_order_contract(order)
    if not valid:
        raise _ToolError(errors[0]["code"], errors[0]["detail"])

    return _submit_dispatch(ctx, order, previous, managed=managed, web_direct=web_direct)


def _submit_dispatch(ctx: McpContext, order: dict, previous: dict | None, *,
                     managed: bool, web_direct: bool) -> dict:
    backend = order.get("backend")
    pinned_backend = None
    queue_verdict = None
    admitted = False
    if not web_direct:
        pinned_backend = backend_name(order.get("pinnedBackend"))
        pinned_account = None
        if previous is not None:
            pinned_backend = backend_name(previous.get("backend"))
            if pinned_backend is None:
                return {
                    "accepted": False,
                    "error": "E_UNKNOWN_BACKEND",
                    "detail": f"上轮执行者 {previous.get('backend')!r} 不在当前支持列表，无法续聊；请新开任务由统一队列分配",
                    "isError": True,
                }
            pinned_account = previous.get("managedAccount") or previous.get("account")
            if not pinned_account:
                return {
                    "accepted": False,
                    "error": "E_MANAGED_IDENTITY_UNVERIFIED",
                    "detail": "上轮订单缺少可钉住的账号记录，无法续聊；请新开任务由统一队列分配",
                    "isError": True,
                }
            try:
                managed_cli.resumable_turn(ctx.runs_root(), previous)
            except (TypeError, ValueError) as exc:
                raise _continue_error(str(exc) if isinstance(exc, ValueError) else "E_BAD_MANAGED_RUN_ID") from exc
        verdict = dispatch_queue.admit(order["runId"], pinned_backend=pinned_backend, pinned_account=pinned_account)
        if not verdict.get("accepted"):
            return _queue_admit_rejection(verdict)
        queue_verdict = verdict
        admitted = True
        if pinned_backend:
            order["pinnedBackend"] = str(pinned_backend)
        if pinned_account:
            order["pinnedAccount"] = str(pinned_account)
    else:
        unavailable = _availability_precheck(backend)
        if unavailable is not None:
            return unavailable

    try:
        return _launch_dispatch(ctx, order, previous, managed=managed, pinned_backend=pinned_backend,
                                queue_verdict=queue_verdict)
    except Exception:
        if admitted:
            try:
                dispatch_queue.cancel(order["runId"])
            except Exception as cleanup_exc:
                ctx.log(f"queue cancel after pre-launch failure for {order['runId']}: {cleanup_exc!r}")
        raise


def _launch_dispatch(ctx: McpContext, order: dict, previous: dict | None, *, managed: bool,
                     pinned_backend: str | None, queue_verdict: dict | None) -> dict:
    root = ctx.runs_root()
    if managed:
        reserve_order = order if (pinned_backend is None) else {**order, "backend": pinned_backend}
        try:
            managed_cli.reserve(root, reserve_order, previous)
        except ValueError as exc:
            raise _continue_error(str(exc)) from exc
        if reserve_order is not order:
            reserve_order.pop("backend", None)
            order.update(reserve_order)
    run_dir = root / order["runId"]
    run_dir.mkdir(parents=True, exist_ok=False)
    order_path = run_dir / "order.json"
    write_json(order_path, order)
    if order.get("parentRunId"):
        parent_chain.register_child(root, order["parentRunId"], order["runId"])
    Path(order["promptFile"]).write_text(dispatch_template.render_dispatch_prompt(order), encoding="utf-8")
    monitor.write_expected(run_dir, order["runId"], order["requestId"])
    log_path = run_dir / "dispatch-runner.log"
    chain_path = run_dir / "chain-result.json"
    identity = {"runId": order["runId"], "requestId": order["requestId"], "backend": order.get("backend")}
    try:
        ctx.spawn_runner_detached(
            [*ctx.runner_command, str(order_path), str(chain_path)],
            log_path,
        )
    except OSError as exc:
        ctx.log(f"runner failed to start for {order['runId']}: {exc}")
        error = "E_RUNNER_START"
        try:
            dispatch_queue.cancel(order["runId"])
        except Exception as cleanup_exc:
            ctx.log(f"queue cancel after runner-start failure: {cleanup_exc!r}")
        write_json(
            chain_path,
            {**identity, "order": order, "accepted": False, "error": error, "receipt": {"accepted": False, "dispatchState": "not_sent", "error_code": error}},
        )
        return {
            "runId": order["runId"],
            "accepted": False,
            "error": error,
            "detail": "派工进程未启动，请重试一次；仍失败请查看该 run 目录下的 dispatch-runner.log",
            "isError": True,
        }
    return _dispatch_response(order, run_dir, queue_verdict=queue_verdict)


def _dispatch_response(order: dict, run_dir: Path, *, queue_verdict: dict | None = None) -> dict:
    out = {
        "runId": order["runId"],
        "status": "submitted",
        "queued": bool((queue_verdict or {}).get("queued")),
    }
    if os.name == "nt":
        out["completionMonitor"] = _completion_monitor(run_dir / "chain-result.json", order)
    if order.get("taskId") is not None:
        out["taskId"] = order["taskId"]
    return out


def _completion_monitor(chain_path: Path, order: dict) -> dict:
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    wrapper = Path(__file__).with_name("watch_hidden.py")
    result, run, request = str(chain_path), order["runId"], order["requestId"]
    if pythonw.is_file() and wrapper.is_file():
        return {
            "program": str(pythonw),
            "args": ["-X", "utf8", str(wrapper), result, run, request],
            "watchdogSeconds": monitor.DEFAULT_WATCHDOG_SECONDS,
            "autoConfirm": True,
            "liveness": {
                "checkIntervalSeconds": observation.CHECK_INTERVAL_SECONDS,
                "stallSeconds": observation.stall_seconds(order.get("backend")),
                "event": "guanjia.stalled",
            },
        }
    return {
        "program": "powershell.exe",
        "args": [
            "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-File",
            str(wrapper.with_name("watch_run.ps1")), "-ResultFile", result, "-RunId", run, "-RequestId", request,
        ],
        "watchdogSeconds": monitor.DEFAULT_WATCHDOG_SECONDS,
        "autoConfirm": False,
    }


def _record_cancel_request(run_dir: Path, run_id: str) -> dict:
    path = run_dir / "cancel-request.json"
    existing = _read_result_record(path, "CANCEL_REQUEST")
    if isinstance(existing, dict) and existing.get("requestedAt"):
        return existing
    request = {"runId": run_id, "requestedAt": now_iso(), "source": "guanjia_stop"}
    write_json(path, request)
    return request


def _stop_wait_seconds(args: dict) -> int:
    value = args.get("waitSeconds")
    if type(value) is not int:
        return _STOP_WAIT_DEFAULT_SECONDS
    return max(0, min(_STOP_WAIT_MAX_SECONDS, value))


def _stop_receipt(run_dir: Path) -> dict | None:
    receipt = _read_result_record(run_dir / "receipt.json", "RECEIPT")
    if receipt is None:
        chain = _read_result_record(run_dir / "chain-result.json", "CHAIN_RESULT")
        if chain is not None:
            receipt = chain.get("receipt") or {"error": chain.get("error"), "needs_review": True}
    return receipt


def _stop_terminal_response(run_id: str, receipt: dict, *, status: str | None = None) -> dict:
    unknown = receipt.get("dispatchState") == "unknown" or receipt.get("needs_review") is True
    out = {"runId": run_id, "stoppable": False, "reason": "execution_unknown" if unknown else "already_finished"}
    if status:
        out["status"] = status
    return out


def _await_cancel(run_dir: Path, run_id: str, wait_s: int, *, note: str) -> dict:
    deadline = time.monotonic() + wait_s
    while True:
        receipt = _stop_receipt(run_dir)
        if receipt is not None and dispatch_contract.settlement_state(receipt) is not None:
            status = "cancelled" if receipt.get("dispatchState") == dispatch_contract.CANCELLED else "terminal"
            return _stop_terminal_response(run_id, receipt, status=status)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(_STOP_POLL_SECONDS, remaining))
    repair = recovery.repair_cancelled_terminal(run_dir, run_id)
    if repair.get("state") == "repaired":
        receipt = _stop_receipt(run_dir) or {"dispatchState": dispatch_contract.CANCELLED}
        return _stop_terminal_response(run_id, receipt, status="cancelled")
    return {
        "runId": run_id,
        "stoppable": True,
        "status": "cancel_requested",
        "note": f"{note}，{wait_s} 秒内未见终态回执。{_CANCEL_GRACE_NOTE}",
    }


def _tool_stop(ctx: McpContext, args: dict) -> dict:
    root, run_id, bad = ctx.located_run(args, stoppable=False)
    if bad is not None:
        return bad
    run_dir = root / run_id
    wait_s = _stop_wait_seconds(args)
    verdict = recovery.terminal_verdict(run_dir, run_id=run_id)
    if verdict.get("terminal"):
        return _stop_terminal_response(run_id, _stop_receipt(run_dir) or {})
    if dispatch_queue.is_pending(run_id):
        _record_cancel_request(run_dir, run_id)
        if dispatch_queue.cancel(run_id).get("removed"):
            return {"runId": run_id, "cancelled": True, "fromQueue": True, "note": "已取消排队任务，未发送任何执行者。"}
    receipt = _stop_receipt(run_dir)
    if receipt is not None:
        _record_cancel_request(run_dir, run_id)
        return _await_cancel(run_dir, run_id, wait_s, note="已请求停止")
    order = read_json_dict(run_dir / "order.json")
    if order.get("managedSession"):
        _record_cancel_request(run_dir, run_id)
        return _await_cancel(run_dir, run_id, wait_s, note="已请求原生停止（已生成内容保留）")
    if str(order.get("backend") or "").endswith("_web"):
        site = str(order.get("backend") or "")[: -len("_web")]
        adapter_cls = SITE_ADAPTERS.get(site)
        cap = getattr(adapter_cls, "upload_capability", None)
        cancellable = bool(cap.get("cancellable")) if isinstance(cap, dict) else False
        if cancellable:
            _record_cancel_request(run_dir, run_id)
            return _await_cancel(run_dir, run_id, wait_s, note="已请求取消（已生成内容保留）")
        return {"runId": run_id, "stoppable": False, "reason": "cancel_unsupported", "advice": "该站点暂不支持取消，任务继续至自然终态并按实际结果落账。"}
    return {"runId": run_id, "stoppable": False, "reason": "execution_cancel_unavailable", "advice": "本工具不强杀，请等待终止回执或查询同一 runId。"}
