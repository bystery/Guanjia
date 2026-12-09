# -*- coding: utf-8 -*-
"""MCP 工具职责模块：多任务工作流。

工具：guanjia_workflow / guanjia_workflow_resume。
内聚职责：plan 校验与路径改写、workflow 定位索引（指针表，非账本）、
分离启动 workflow_runner、续跑前的状态/路径再校验（信任边界）。
编排状态源仍是各 stateDir 的 orchestrator-state.json（butler_lib.orchestrator）。

"""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

from butler_lib import dag, orders, process_identity, runs_store, workflow_index
from butler_lib.orchestrator import Orchestrator
from butler_lib.workcopy import workflow_parallelism
from butler_lib.backends import backend_name, get_backend
from butler_lib.dag import Dag, normalize_plan
from butler_lib.dispatch_queue import DIRECT_WEB_BACKENDS as _WEB_DIRECT_BACKENDS
from butler_lib.path_security import anchor_path, canonical_display, realpath as _realpath, within as _within
from butler_lib.storage import STATE_FILENAME, write_json
from butler_lib.tool_errors import ToolError as _ToolError

from .mcp_context import McpContext, RUN_ID_RE, check_session_access, require_cwd, watch_command

def _prepare_workflow_plan(plan: dict, cwd_raw: str, roots: list) -> dict:
    """校验允许根并将 plan.cwd、各 task.cwd 与 allowedPaths 归一化为真实绝对路径。"""
    top_real = canonical_display(cwd_raw)
    if top_real is None:
        return {"ok": False, "error": "E_CWD_OUTSIDE_ALLOWED_ROOTS",
                "detail": "顶层 cwd 无法解析: %s" % cwd_raw}
    if roots and not _within(top_real, roots):
        return {"ok": False, "error": "E_CWD_OUTSIDE_ALLOWED_ROOTS",
                "detail": "顶层 cwd 不在任何允许根内: %s" % cwd_raw}
    for att in (plan.get("attachments") or []):
        if not isinstance(att, str) or not att.strip():
            return {"ok": False, "error": "E_BAD_ATTACHMENT",
                    "detail": "plan.attachments 项必须是非空路径: %r" % (att,)}
        q = anchor_path(att, top_real)
        if roots and not _within(q, roots):
            return {"ok": False, "error": "E_ATTACHMENT_OUTSIDE_ROOTS",
                    "detail": "plan.attachments 项不在任何允许根内: %s" % att}
    try:
        orders.validate_input_fields(plan)
    except _ToolError as exc:
        return {"ok": False, "error": exc.code, "detail": exc.detail}
    for t in plan["tasks"]:
        if not isinstance(t, dict):
            return {"ok": False, "error": "E_BAD_PLAN",
                    "detail": "plan.tasks 条目必须是 object: %r" % (t,)}
        if not dag.task_id_ok(t.get("id")):
            return {"ok": False, "error": "E_BAD_PLAN",
                    "detail": "taskId 不合法（须为 1-64 位字母/数字/下划线/连字符）: %r"
                              % (t.get("id"),)}
        try:
            orders.validate_input_fields(t)
        except _ToolError as exc:
            return {"ok": False, "error": exc.code, "detail": f"task[{t['id']}] {exc.detail}"}
        if orders.has_model_settings(t):
            return {"ok": False, "error": orders.PANEL_MODEL_SETTINGS_CODE,
                    "detail": f"task[{t['id']}]：{orders.PANEL_MODEL_SETTINGS_DETAIL}"}
        raw_backend = t.get("backend")
        raw_pinned = t.get("pinnedBackend")
        if raw_backend is not None and not isinstance(raw_backend, str):
            return {"ok": False, "error": "E_BAD_BACKEND",
                    "detail": "task[%s].backend 必须是字符串；省略即由统一队列自动分配"
                              % t.get("id")}
        if raw_pinned is not None and not isinstance(raw_pinned, str):
            return {"ok": False, "error": "E_BAD_BACKEND",
                    "detail": "task[%s].pinnedBackend 必须是字符串" % t.get("id")}
        explicit_b = (backend_name(raw_backend)
                      if isinstance(raw_backend, str) and raw_backend.strip() else None)
        if isinstance(raw_backend, str) and raw_backend.strip() and explicit_b is None:
            return {"ok": False, "error": "E_BAD_BACKEND", "detail": t.get("id")}
        pinned_b = (backend_name(raw_pinned)
                    if isinstance(raw_pinned, str) and raw_pinned.strip() else None)
        if isinstance(raw_pinned, str) and raw_pinned.strip() and pinned_b is None:
            return {"ok": False, "error": "E_BAD_BACKEND", "detail": t.get("id")}
        if explicit_b is not None and pinned_b is not None and explicit_b != pinned_b:
            return {"ok": False, "error": "E_BAD_BACKEND", "detail": t.get("id")}
        backend = explicit_b or pinned_b
        try:
            managed = orders.managed_session(t, backend)
        except _ToolError as exc:
            return {"ok": False, "error": exc.code, "detail": f"task[{t['id']}] {exc.detail}"}
        if backend is None or backend not in _WEB_DIRECT_BACKENDS:
            # 队列任务：执行者未定——validate_options/适配器能力校验移交 runner 出槽
            # 后（execution.execute 复核全量契约）；backend 键从任务中移除，runner 以
            # "无 backend" 识别队列订单（交付闸照常适用，统一队列只调度 CLI）。
            t.pop("backend", None)
            if backend is not None:
                t["pinnedBackend"] = backend
        else:
            if error := orders.validate_options(t, backend):
                return {"ok": False, "error": error, "detail": t.get("id")}
            if managed or t.get("expectedReply") is not None:
                adapter = get_backend(backend)
                if not adapter.managed_run:
                    return {"ok": False, "error": "E_MANAGED_OPTIONS", "detail": t.get("id")}
            t["backend"] = backend
        t_cwd = str(t.get("cwd") or "").strip()
        # 生效 cwd：task 自带 cwd 优先（相对则以顶层真实 cwd 为基准），否则顶层
        eff_raw = anchor_path(t_cwd, top_real) if t_cwd else top_real
        effective = canonical_display(eff_raw)
        if effective is None or (roots and not _within(effective, roots)):
            return {"ok": False, "error": "E_TASK_CWD_OUTSIDE_ALLOWED_ROOTS",
                    "detail": "task[%s].cwd 不在任何允许根内或无法解析: %s"
                              % (t.get("id"), t_cwd)}
        if not Path(effective).is_dir():
            return {"ok": False, "error": "E_CWD_MISSING", "detail": f"task[{t['id']}].cwd: {effective}"}
        t["cwd"] = effective
        ap = t.get("allowedPaths") or []
        if ap:
            new_ap = []
            for ps in ap:
                q_raw = anchor_path(ps, effective)
                q = _realpath(q_raw)
                if q is None or (roots and not _within(q, roots)):
                    return {"ok": False, "error": "E_TASK_ALLOWED_PATH_OUTSIDE_ROOTS",
                            "detail": "task[%s].allowedPaths 项不在任何允许根内: %s"
                                      % (t.get("id"), ps)}
                new_ap.append(q)
            t["allowedPaths"] = new_ap
        for att in (t.get("attachments") or []):
            if not isinstance(att, str) or not att.strip():
                return {"ok": False, "error": "E_BAD_ATTACHMENT",
                        "detail": "task[%s].attachments 项必须是非空路径: %r" % (t.get("id"), att)}
            q_raw = anchor_path(att, effective)
            if roots and not _within(q_raw, roots):
                return {"ok": False, "error": "E_ATTACHMENT_OUTSIDE_ROOTS",
                        "detail": "task[%s].attachments 项不在任何允许根内: %s" % (t.get("id"), att)}
    plan["cwd"] = top_real
    return {"ok": True, "plan": plan}


def _validate_resume_plan_paths(plan: dict, roots: list) -> str | None:
    """resume 前重新核对落盘 plan 中的 cwd 与 allowedPaths 是否为合法真实路径（防状态篡改）。"""
    try:
        orders.validate_input_fields(plan)
    except _ToolError as exc:
        return exc.detail
    plan_cwd = str(plan.get("cwd") or "").strip()
    if not plan_cwd:
        return "plan.cwd 缺失（不回退推断，状态不可信）"
    if not os.path.isabs(plan_cwd):
        # 相对路径的校验锚点是服务器进程 cwd，而 runner 执行锚点是
        # BASE_DIR——锚点不一致可被篡改绕到插件目录执行。合法 state 的 plan.cwd
        # 在 submit 时已被改写为绝对真实路径，相对路径一律判不可信。
        return ("plan.cwd 不是绝对路径（submit 时本应改写为绝对真实路径）: %s"
                % plan_cwd)
    if roots and not _within(plan_cwd, roots):
        return ("plan.cwd 不在任何允许根内或无法解析: %s（resolved=%r）"
                % (plan_cwd, _realpath(plan_cwd)))
    for att in (plan.get("attachments") or []):
        if not isinstance(att, str) or not att.strip():
            return "plan.attachments 项必须是非空路径: %r" % (att,)
        q_raw = anchor_path(att, plan_cwd)
        if roots and not _within(q_raw, roots):
            return "plan.attachments 项不在任何允许根内或无法解析: %s（resolved=%r）" % (att, _realpath(q_raw))
    for t in (plan.get("tasks") or []):
        if not isinstance(t, dict):
            continue
        try:
            orders.validate_input_fields(t)
        except _ToolError as exc:
            return f"task[{t.get('id')}] {exc.detail}"
        t_cwd = str(t.get("cwd") or "").strip()
        eff = anchor_path(t_cwd, plan_cwd) if t_cwd else plan_cwd
        if roots and not _within(eff, roots):
            return ("task[%s].cwd 不在任何允许根内或无法解析: %s（resolved=%r）"
                    % (t.get("id"), t_cwd or plan_cwd, _realpath(eff)))
        for p in (t.get("allowedPaths") or []):
            ps = str(p)
            q_raw = anchor_path(ps, eff)
            if roots and not _within(q_raw, roots):
                return ("task[%s].allowedPaths 项不在任何允许根内: %s（resolved=%r）"
                        % (t.get("id"), ps, _realpath(q_raw)))
        for att in (t.get("attachments") or []):
            if not isinstance(att, str) or not att.strip():
                return "task[%s].attachments 项必须是非空路径: %r" % (t.get("id"), att)
            q_raw = anchor_path(att, eff)
            if roots and not _within(q_raw, roots):
                return ("task[%s].attachments 项不在任何允许根内: %s（resolved=%r）"
                        % (t.get("id"), att, _realpath(q_raw)))
    return None


def _workflow_cwd_guard(ctx: McpContext, cwd_raw: str) -> tuple[list, dict | None]:
    """workflow/resume 同款 cwd 允许根门（配置了才启用；_within 内部 realpath，
    junction/symlink 按真实目标判定）。返回 (roots, 错误回执|None)；roots 供
    后续 plan 路径校验复用，避免两处各读一次配置。"""
    roots, source = ctx.allowed_roots()
    if roots and not _within(cwd_raw, roots):
        return roots, {"accepted": False, "error": "E_CWD_OUTSIDE_ALLOWED_ROOTS",
                       "detail": "cwd 不在任何允许根内: %s（允许根 source=%s）" % (cwd_raw, source),
                       "isError": True}
    return roots, None


def _check_task_access(task: dict) -> None:
    check_session_access(task.get("backend") or task.get("pinnedBackend"))


def _tool_workflow(ctx: McpContext, args: dict) -> dict:
    """提交多任务工作流（落盘 plan、启动 detached workflow_runner 并返回 workflowId）。"""
    plan = args.get("plan")
    cwd_raw = require_cwd(args)
    if not isinstance(plan, dict):
        return {"accepted": False, "error": "E_BAD_PLAN",
                "detail": "plan 必须是含非空 tasks 数组的 JSON object", "isError": True}
    # 自然语言阶段结构（stages/depends）→ 现有 tasks/deps/stage 形态；
    # 用户无需手写每任务依赖声明。非法结构如实拒绝。
    try:
        plan = normalize_plan(plan)
    except (ValueError, TypeError) as exc:
        return {"accepted": False, "error": "E_BAD_PLAN",
                "detail": str(exc), "isError": True}
    if not isinstance(plan.get("tasks"), list) or not plan["tasks"]:
        return {"accepted": False, "error": "E_BAD_PLAN",
                "detail": "plan 必须是含非空 tasks 数组的 JSON object", "isError": True}

    roots, roots_error = _workflow_cwd_guard(ctx, cwd_raw)
    if roots_error is not None:
        return roots_error

    # 逐任务 cwd/allowedPaths 允许根校验（真实路径口径）+ 绝对真实路径改写 +
    # 顶层 cwd 注入（见 helper）
    prep = _prepare_workflow_plan(plan, cwd_raw, roots)
    if not prep.get("ok"):
        return {"accepted": False, "error": prep["error"],
                "detail": prep.get("detail"), "isError": True}
    plan = prep["plan"]
    # 提交即用 dag.py 建真实依赖并校验（环/缺失依赖/stage 逆序 fail-closed），
    # 不等 runner 异步才报 E_INVALID_PLAN。
    dag_errors = Dag(plan).errors()
    if dag_errors:
        return {"accepted": False, "error": "E_BAD_PLAN",
                "detail": "任务依赖非法: " + "; ".join(dag_errors), "isError": True}
    try:
        workflow_parallelism(plan)
    except (OSError, ValueError, TypeError) as exc:
        raise _ToolError("E_WORKFLOW_PARALLEL_SCOPE", str(exc)) from exc
    scope = ctx.session_scope(args)
    for task in plan["tasks"]:
        _check_task_access(task)
    plan.pop("sessionScope", None)
    plan.pop("ownerSessionId", None)
    plan["sessionScope"] = scope or ctx.connection_scope
    if args.get("ownerSessionId"):
        plan["ownerSessionId"] = args["ownerSessionId"]

    # stateDir 建在解析后的真实 cwd 下（与 plan.cwd/索引指针同口径）
    cwd = Path(canonical_display(cwd_raw) or cwd_raw)
    # cwd fail-fast：绝不静默创建目录——打错字的工作目录会被自动建成空目录并把
    # 整个 workflow 派进错误项目；目录必须真实存在才放行。
    if not cwd.is_dir():
        return {"accepted": False, "error": "E_CWD_MISSING",
                "detail": ("工作目录不存在：请提供真实存在的项目目录（管家不会自动创建目录）；"
                           "确认路径拼写与盘符"),
                "cwd": str(cwd), "isError": True}
    # stateDir 名追加短 uuid 且 exist_ok=False：同秒两次提交不会拿到同名目录
    # 静默共用（编排状态互相覆盖）；冲突即失败，绝不共用。
    state_dir = cwd / (".butler-workflow-%s-%s"
                       % (time.strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:6]))
    try:
        state_dir.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        return {"accepted": False, "error": "E_STATE_DIR_CONFLICT",
                "detail": "stateDir 已存在: %s: %s" % (state_dir, exc),
                "isError": True}
    plan_path = state_dir / "plan.json"
    write_json(plan_path, plan)
    state = Orchestrator(plan, state_dir).initialize()
    summary_path = state_dir / "workflow-summary.json"
    log_path = state_dir / "workflow-runner.log"

    workflow_index.add(cwd, {
        "workflowId": state_dir.name,
        "stateDir": str(state_dir),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
        "summaryFile": str(summary_path),
    }, state["tasks"])
    process, _ = ctx.spawn_runner_detached(
        [*ctx.workflow_runner_command, str(plan_path),
         str(state_dir), str(summary_path)], log_path)

    runner = _monitor_identity(process)
    monitor_info = _completion_monitor(state_dir, 0, runner)
    receipt = {
        "workflowId": state_dir.name, "stateDir": str(state_dir),
        "planFile": str(plan_path), "summaryFile": str(summary_path),
        "runnerLog": str(log_path),
        "status": "workflow_submitted_async",
        "completionMonitor": monitor_info,
        "taskCompletionMonitors": _task_monitors(state_dir, state["tasks"], 0, runner),
        "note": ("立即将 completionMonitor 和 taskCompletionMonitors 各自挂为宿主后台任务。"
                 "子任务终态独立通知，工作流汇总见 summaryFile。"),
    }
    return receipt


def _tool_workflow_resume(ctx: McpContext, args: dict) -> dict:
    """从项目 workflow 索引恢复已有工作流并启动 workflow_runner --resume。"""
    cwd_raw = require_cwd(args)
    roots, roots_error = _workflow_cwd_guard(ctx, cwd_raw)
    if roots_error is not None:
        return roots_error
    cwd = Path(canonical_display(cwd_raw) or cwd_raw)
    if not cwd.is_dir():
        return {"accepted": False, "error": "E_CWD_MISSING",
                "detail": "工作目录不存在，请提供真实存在的项目目录",
                "isError": True}
    items = workflow_index.read(cwd)
    if items is None:
        return {"accepted": False, "error": "E_NO_WORKFLOW_INDEX",
                "detail": f"SQLite 中没有项目 {cwd} 的工作流索引，请先用 guanjia_workflow 提交工作流。",
                "isError": True}
    scope = ctx.session_scope(args)
    items = ctx.visible_workflows(cwd, items, scope)
    wf_id = str(args.get("workflowId") or "").strip()
    if wf_id:
        entry = next((e for e in items if e.get("workflowId") == wf_id), None)
        if entry is None:
            located = workflow_index.find(cwd, wf_id)
            entry = next(iter(ctx.visible_workflows(cwd, [located], scope)), None) if located else None
        if entry is None:
            return {"accepted": False, "error": "E_WORKFLOW_NOT_IN_INDEX",
                    "detail": "workflowId 不在该 cwd 的定位索引中: %s" % wf_id,
                    "known": [str(e.get("workflowId") or "") for e in items],
                    "isError": True}
    elif items:
        entry = items[0]  # 缺省取最新一条（索引最新在前）
    else:
        raise _ToolError("E_SESSION_SCOPE_MISMATCH", "当前主对话没有可恢复的工作流")
    state_dir = Path(str(entry.get("stateDir") or "").strip())
    if not str(entry.get("stateDir") or "").strip() or not state_dir.is_dir():
        return {"accepted": False, "error": "E_STATE_DIR_MISSING",
                "detail": "索引指向的 stateDir 不存在: %s"
                          % entry.get("stateDir"), "isError": True}
    # stateDir 必须真实位于该 cwd 之下（realpath 前缀校验）——索引
    # 文件可被改指别处（同机其他目录甚至允许根外），编排状态与索引所指位置同源才
    # 可信；_within 内部走 _realpath，junction/symlink 按真实目标判定。
    if not _within(state_dir, [str(cwd)]):
        return {"accepted": False, "error": "E_RESUME_STATE_UNTRUSTED",
                "detail": ("stateDir 不在 cwd 之下（索引指针不可信）: %s（cwd=%s，"
                           "resolved=%r）" % (state_dir, cwd, _realpath(state_dir))),
                "isError": True}
    state_file = state_dir / STATE_FILENAME
    if not state_file.is_file():
        return {"accepted": False, "error": "E_NO_STATE",
                "detail": "<stateDir>/orchestrator-state.json 不存在: %s" % state_file,
                "isError": True}
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
        # state 必须是 dict 且含 plan(dict) 与 tasks(dict)——
        # 结构不可信即拒绝（无 plan 无法保真续跑；tasks 非 dict 非编排器落盘格式）。
        if (not isinstance(state, dict)
                or not isinstance(state.get("plan"), dict)
                or not isinstance(state.get("tasks"), dict)):
            raise ValueError("状态文件须含 plan(object) 与 tasks(object)（无法保真续跑）")
    except Exception as exc:
        return {"accepted": False, "error": "E_BAD_STATE",
                "detail": "orchestrator-state.json 缺失/损坏: %s: %s"
                          % (type(exc).__name__, exc), "isError": True}
    # plan.cwd / task.cwd / task.allowedPaths 逐项真实路径+允许根
    # 再校验（state 文件可被篡改，submit 时的校验不作 resume 时的信任凭证）；
    # 未授权/状态不可信 → 拒绝续跑，绝不 spawn（不自动重派）。
    untrusted = _validate_resume_plan_paths(state["plan"], roots)
    if untrusted is not None:
        return {"accepted": False, "error": "E_RESUME_STATE_UNTRUSTED",
                "detail": untrusted, "isError": True}
    if not ctx.record_visible(state["plan"], scope):
        raise _ToolError("E_SESSION_SCOPE_MISMATCH", "请从原主对话恢复此工作流")
    for task in state["plan"].get("tasks") or []:
        if not isinstance(task, dict):
            return {"accepted": False, "error": "E_BACKEND_ARCHIVED_OR_UNKNOWN",
                    "detail": "plan.tasks 条目必须是 object", "isError": True}
        raw_backend = task.get("backend") or task.get("pinnedBackend")
        if raw_backend is not None and backend_name(raw_backend) is None:
            # 显式 backend 不在当前支持列表：历史计划照旧如实拒绝（不猜测改派）。
            # 无 backend 的队列任务合法，续跑出槽时由队列分配执行者。
            return {"accepted": False, "error": "E_BACKEND_ARCHIVED_OR_UNKNOWN",
                    "detail": "task[%s] 的执行者不在当前支持列表: %s"
                              % (task.get("id"), raw_backend), "isError": True}
        _check_task_access(task)
    # 索引里的 summaryFile 不作写入路径——索引可被允许根内
    # 的会话篡改，照写等于任意路径建目录+覆写文件。summary 一律落在 stateDir 之下
    # （write_summary 本就只写这一个文件），索引字段仅作展示回显。
    summary_file = state_dir / "workflow-summary.json"
    previous_summary = summary_file.stat().st_mtime_ns if summary_file.is_file() else 0
    summary_path = str(summary_file)
    log_path = state_dir / "workflow-resume.log"
    process, _ = ctx.spawn_runner_detached(
        [*ctx.workflow_runner_command, "--resume",
         str(state_dir), str(summary_path)], log_path)
    runner = _monitor_identity(process)
    return {
        "status": "workflow_resume_submitted_async",
        "workflowId": str(entry.get("workflowId") or ""),
        "stateDir": str(state_dir), "summaryFile": summary_path,
        "resumeLog": str(log_path),
        "completionMonitor": _completion_monitor(state_dir, previous_summary, runner),
        "taskCompletionMonitors": _task_monitors(state_dir, state["tasks"], previous_summary, runner, resuming=True),
        "note": ("立即将 completionMonitor 和 taskCompletionMonitors 各自挂为宿主后台任务。"
                 "续跑汇总见 summaryFile。"),
    }


def _monitor_identity(process) -> tuple[int, int]:
    if process is None:
        return 0, 0
    created = process_identity.create_time(process.pid)
    return (-1, 0) if process.poll() is not None else (process.pid, created or 0)


def _completion_monitor(state_dir: Path, previous_summary: int, runner: tuple[int, int]) -> dict:
    return watch_command("watch_workflow.py", state_dir, previous_summary, *runner)


def _task_monitors(state_dir: Path, tasks: dict, previous_summary: int, runner: tuple[int, int], *,
                   resuming: bool = False) -> list:
    return [
        {"taskId": tid, "runId": task.get("run_id"),
         "completionMonitor": watch_command(
             "watch_hidden.py", "--workflow", state_dir, tid, previous_summary,
             task.get("run_id") or "", *runner, task["status"] if resuming else "",
         )}
        for tid, task in tasks.items()
        if not resuming or task["status"] not in ("verified", "cancelled")
    ]


def _workflow_task(ctx: McpContext, args: dict, run_id: str) -> tuple[Path, str, dict] | None:
    if not RUN_ID_RE.fullmatch(run_id):
        return None
    location = workflow_index.locate(run_id)
    if location is None:
        return None
    cwd, directory, tid = location
    state_file = workflow_index.state_path(cwd, directory)
    if state_file is None:
        return None
    try:
        state = json.loads(state_file.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except (ValueError, UnicodeDecodeError) as exc:
        raise _ToolError(
            "E_BAD_STATE",
            f"orchestrator-state.json 缺失/损坏: {type(exc).__name__}: {exc}",
        ) from exc
    if (
        not isinstance(state, dict)
        or not isinstance(state.get("plan"), dict)
        or not isinstance(state.get("tasks"), dict)
    ):
        raise _ToolError("E_BAD_STATE", "状态文件须含 plan(object) 与 tasks(object)")
    task = state["tasks"].get(tid)
    if task is None:
        return None
    if not isinstance(task, dict):
        raise _ToolError("E_BAD_STATE", f"tasks[{tid}] 必须是 object")
    history = task.get("history")
    if history is None:
        history = []
    elif not isinstance(history, list):
        raise _ToolError("E_BAD_STATE", f"tasks[{tid}].history 必须是数组")
    snapshot = task if workflow_index.task_run_id(task) == run_id else next(
        (old for old in history if isinstance(old, dict) and old.get("run_id") == run_id and "status" in old),
        None,
    )
    if snapshot is None:
        return None
    if not isinstance(snapshot.get("status"), str):
        raise _ToolError("E_BAD_STATE", f"tasks[{tid}].status 必须是字符串")
    if args.get("ownerSessionId") is not None and not ctx.record_visible(state["plan"], ctx.session_scope(args)):
        raise _ToolError("E_SESSION_SCOPE_MISMATCH", "当前主会话无权访问该工作流子任务")
    return directory, tid, snapshot


def workflow_task_result(ctx: McpContext, args: dict, run_id: str) -> dict | None:
    located = _workflow_task(ctx, args, run_id)
    if located is None:
        return None
    directory, tid, task = located
    status, error = task["status"], task.get("error")
    with runs_store.db.connect() as conn:
        cancellation = workflow_index.task_cancellation(conn, run_id, tid)
    if cancellation is not None:
        status, error = "cancelled", cancellation
    terminal = status in ("verified", "failed", "cancelled", "blocked")
    result = {"runId": run_id, "workflowId": directory.name, "taskId": tid,
              "status": "queued" if status in ("pending", "ready") else status,
              "taskStatus": status, "terminal": terminal}
    if terminal:
        result["accepted"] = status == "verified"
    if error:
        result["error"] = error
    return result


def stop_workflow_task(ctx: McpContext, args: dict, run_id: str) -> dict | None:
    located = _workflow_task(ctx, args, run_id)
    if located is None:
        return None
    _, _, task = located
    if task["status"] not in ("pending", "ready", "dispatched"):
        return {"runId": run_id, "stoppable": False, "status": task["status"],
                "reason": "already_finished"}
    with runs_store.db.transaction() as conn:
        if not workflow_index.cancel_before_start(conn, run_id):
            return None
    return {"runId": run_id, "cancelled": True, "fromQueue": True, "status": "cancelled"}
