# -*- coding: utf-8 -*-
"""MCP 工具职责模块：多任务工作流。

工具：guanjia_workflow / guanjia_workflow_resume。
内聚职责：plan 校验与路径改写、workflow 定位索引（指针表，非账本）、
分离启动 mcp_workflow_runner、续跑前的状态/路径再校验（信任边界）。
编排状态源仍是各 stateDir 的 orchestrator-state.json（butler_lib.orchestrator）。

共享助手（会话归属/允许根/分离启动）在 mcp_server；本模块在调用时
`import mcp_server as srv` 晚绑定——无循环导入，且对 mcp_server 属性的
测试补丁（如 WORKFLOW_RUNNER_PY / _spawn_runner_detached）对本模块可见。
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from pathlib import Path

import routes
from butler_lib import dag, session_access
from butler_lib.backends import get_backend
from butler_lib.dag import Dag, normalize_plan
from butler_lib.dispatch_queue import DIRECT_WEB_BACKENDS as _WEB_DIRECT_BACKENDS
from butler_lib.path_security import realpath as _realpath, within as _within
from butler_lib.storage import STATE_FILENAME, file_lock
from butler_lib.tool_errors import ToolError as _ToolError


def _workflow_index_read(cwd) -> list | None:
    """读 cwd 的 workflow 定位索引（最新在前）；不存在/损坏 → None（调用方如实
    省略或拒绝，不推测）。"""
    import mcp_server as srv
    idx = Path(cwd) / srv.WORKFLOW_INDEX_NAME
    if not idx.is_file():
        return None
    try:
        raw = json.loads(idx.read_text(encoding="utf-8"))
    except Exception:
        return None
    if isinstance(raw, dict) and isinstance(raw.get("workflows"), list):
        return [e for e in raw["workflows"] if isinstance(e, dict)]
    return None


def _workflow_index_add(cwd, entry: dict) -> None:
    """把 workflow 定位指针原子合并进 cwd 索引（.tmp + os.replace，
    仿 runner 的 write_summary；最新在前，上限 WORKFLOW_INDEX_MAX 条；同
    workflowId 去重）。不承载编排状态——只是状态目录查找表。"""
    import mcp_server as srv
    idx = Path(cwd) / srv.WORKFLOW_INDEX_NAME
    with file_lock(idx.with_suffix(".lock")):
        items = _workflow_index_read(cwd) or []
        items = [e for e in items if e.get("workflowId") != entry.get("workflowId")]
        items.insert(0, entry)
        routes.write_json(idx, {"schema": srv.WORKFLOW_INDEX_SCHEMA,
                                "workflows": items[:srv.WORKFLOW_INDEX_MAX]})


def _prepare_workflow_plan(plan: dict, cwd_raw: str, roots: list) -> dict:
    """workflow plan 预处理（纯函数，可离线测试）：
    - 逐任务 cwd/allowedPaths 路径解析与改写：task.cwd 相对路径以
      顶层 cwd_raw 解析，与 dispatch 的 allowedPaths 同口径；
    - 允许根校验（配置了才启用）：候选与允许根都经 _within（内部 realpath）——
      junction/symlink 按真实目标判定，解析失败一律拒绝；
    - 校验通过后把每个 task.cwd 与 allowedPaths 改写为解析后的绝对真实路径再
      落盘（校验路径=执行路径：plan 若落相对路径，runner build_task_order 以
      runner 进程 cwd 为基准 join，校验与执行可能不是同一目录）；
    - 顶层 cwd 注入 plan（解析后的真实路径）——工具参数 cwd 是权威缺省工作目录，
      runner 的 build_task_order 按 task.cwd → plan.cwd → default_cwd 逐级取用；
      plan 必须注入 cwd，否则任务未自带 cwd 会全部 E_MISSING_CWD。
    返回 {"ok": True, "plan": plan} 或 {"ok": False, "error", "detail"}。"""
    top_real = _realpath(cwd_raw)
    if top_real is None:
        return {"ok": False, "error": "E_CWD_OUTSIDE_ALLOWED_ROOTS",
                "detail": "顶层 cwd 无法解析: %s" % cwd_raw}
    if roots and not _within(top_real, roots):
        return {"ok": False, "error": "E_CWD_OUTSIDE_ALLOWED_ROOTS",
                "detail": "顶层 cwd 不在任何允许根内: %s" % cwd_raw}
    for t in plan["tasks"]:
        if not isinstance(t, dict):
            return {"ok": False, "error": "E_BAD_PLAN",
                    "detail": "plan.tasks 条目必须是 object: %r" % (t,)}
        if not dag.task_id_ok(t.get("id")):
            return {"ok": False, "error": "E_BAD_PLAN",
                    "detail": "taskId 不合法（须为 1-64 位字母/数字/下划线/连字符）: %r"
                              % (t.get("id"),)}
        raw_backend = t.get("backend")
        if raw_backend is not None and not isinstance(raw_backend, str):
            return {"ok": False, "error": "E_BAD_BACKEND",
                    "detail": "task[%s].backend 必须是字符串；省略即由统一队列自动分配"
                              % t.get("id")}
        backend = (routes.backend_name(raw_backend)
                   if isinstance(raw_backend, str) and raw_backend.strip() else None)
        if backend is not None and backend not in _WEB_DIRECT_BACKENDS:
          # 显式点名 CLI 执行者是旧契约的残留意图，必须可见地拒绝并指引回队列，
          # 绝不静默丢弃 backend 转队列（任务级显式意图要如实反馈，点名哪个任务）。
            return {"ok": False, "error": "E_BACKEND_QUEUE_HINT",
                    "detail": ("task[%s] 显式指定了 CLI 执行者 %s：省略 backend 即由统一队列"
                               "自动分配执行者与账号（仅网页咨询显式传 deepseek_web / gemini_web）"
                               % (t.get("id"), raw_backend))}
        managed = t.get("managedSession", False)
        if type(managed) is not bool:
            return {"ok": False, "error": "E_BAD_MANAGED_MODE", "detail": t.get("id")}
        if backend is None:
          # 队列任务：执行者未定——validate_options/适配器能力校验移交 runner 出槽
          # 后（routes.execute 复核全量契约）；backend 键从任务中移除，runner 以
          # "无 backend" 识别队列订单（交付闸照常适用，统一队列只调度 CLI）。
            t.pop("backend", None)
        else:
            if error := routes.validate_options(t, backend):
                return {"ok": False, "error": error, "detail": t.get("id")}
            if managed or t.get("expectedReply") is not None:
                adapter = get_backend(backend)
                if (not adapter.managed_run or t.get("fallbackBackend") or t.get("fallback_backends")
                        or t.get("effort") not in (None, "product_default", *adapter.managed_efforts)):
                    return {"ok": False, "error": "E_MANAGED_OPTIONS", "detail": t.get("id")}
            t["backend"] = backend
        t_cwd = str(t.get("cwd") or "").strip()
  # 生效 cwd：task 自带 cwd 优先（相对则以顶层真实 cwd 为基准），否则顶层
        eff_raw = routes.anchor_path(t_cwd, top_real) if t_cwd else top_real
        effective = _realpath(eff_raw)
        if effective is None or (roots and not _within(effective, roots)):
            return {"ok": False, "error": "E_TASK_CWD_OUTSIDE_ALLOWED_ROOTS",
                    "detail": "task[%s].cwd 不在任何允许根内或无法解析: %s"
                              % (t.get("id"), t_cwd)}
        t["cwd"] = effective  # 校验路径=执行路径：落盘前改写为绝对真实路径
        ap = t.get("allowedPaths") or []
        if ap:
            new_ap = []
            for p in ap:
                ps = str(p)
                q_raw = routes.anchor_path(ps, effective)
                q = _realpath(q_raw)
                if q is None or (roots and not _within(q, roots)):
                    return {"ok": False, "error": "E_TASK_ALLOWED_PATH_OUTSIDE_ROOTS",
                            "detail": "task[%s].allowedPaths 项不在任何允许根内: %s"
                                      % (t.get("id"), ps)}
                new_ap.append(q)
            t["allowedPaths"] = new_ap
    plan["cwd"] = top_real
    return {"ok": True, "plan": plan}


def _expected_deliverables_violations(plan: dict) -> list[str]:
    """提交闸（纯函数，可离线测试）：非 reply-only 执行者且 goal 非空的任务必须
    声明至少一种可验收交付（outputs / acceptance / expectedReply 至少其一，
    直接给 expectedArtifacts 亦可）。判定口径与 runner build_task_order 的
    运行时最后防线共用同一个 task_missing_deliverable——把"提交成功、
    运行期 40ms 炸 E_NO_EXPECTED_ARTIFACTS"提前到提交即拒，拒单不建 stateDir。
    前置条件：plan 已过 normalize_plan + _prepare_workflow_plan（队列任务无
    backend 键，按 CLI 执行者对待——统一队列只调度 CLI 脚手架，交付闸照常适用；
    显式 CLI 执行者已由 E_BACKEND_QUEUE_HINT 前置拒绝，此处不重复判定）。
    返回违规任务 id 列表（空 = 通过）。"""
    from butler_lib.mcp_workflow_runner import task_missing_deliverable
    violations = []
    for t in plan["tasks"]:
        backend = t.get("backend")
        reply_only = bool(backend) and get_backend(backend).reply_only
        if not reply_only and str(t.get("goal") or "").strip() and task_missing_deliverable(t):
            violations.append(str(t.get("id")))
    return violations


def _validate_resume_plan_paths(plan: dict, roots: list) -> str | None:
    """resume 前对 orchestrator-state.json 里 plan 的路径再校验（纯函数，可离线
    测试）。为什么：state 文件在允许根内的普通目录里、可被手工篡改，
    submit 时的允许根校验不能当作 resume 时的信任凭证——服务器是信任边界，续跑前
    必须按真实路径（_within 内部走 _realpath，junction/symlink 按真实目标判定）
    重新核对：
    - plan.cwd 必须真实存在且在允许根内（缺失不回退推断——缺失本身即状态不可信）；
    - 每个 task.cwd（有则校验，缺省回退 plan.cwd，与 runner build_task_order 取用
      顺序一致）、task.allowedPaths 逐项校验（相对路径以生效 cwd 解析）。
    返回 None=全部可信；否则返回具体哪条路径出根/不可解析的 detail（fail-closed，
    调用方拒绝续跑且绝不 spawn）。"""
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
    for t in (plan.get("tasks") or []):
        if not isinstance(t, dict):
            continue
        t_cwd = str(t.get("cwd") or "").strip()
        eff = routes.anchor_path(t_cwd, plan_cwd) if t_cwd else plan_cwd
        if roots and not _within(eff, roots):
            return ("task[%s].cwd 不在任何允许根内或无法解析: %s（resolved=%r）"
                    % (t.get("id"), t_cwd or plan_cwd, _realpath(eff)))
        for p in (t.get("allowedPaths") or []):
            ps = str(p)
            q_raw = routes.anchor_path(ps, eff)
            if roots and not _within(q_raw, roots):
                return ("task[%s].allowedPaths 项不在任何允许根内: %s（resolved=%r）"
                        % (t.get("id"), ps, _realpath(q_raw)))
    return None


def _check_workflow_task_access(task: dict) -> None:
    import mcp_server as srv
    alternatives = task.get("fallback_backends")
    if alternatives is not None and not isinstance(alternatives, list):
        raise _ToolError("E_BAD_PLAN", "fallback_backends（备用执行者）须为列表")
    srv._check_session_access(task.get("backend"), task.get("fallbackBackend"), *(alternatives or []))


def _workflow_cwd_guard(cwd_raw: str) -> tuple[list, dict | None]:
    """workflow/resume 同款 cwd 允许根门（配置了才启用；_within 内部 realpath，
    junction/symlink 按真实目标判定）。返回 (roots, 错误回执|None)；roots 供
    后续 plan 路径校验复用，避免两处各读一次配置。"""
    import mcp_server as srv
    roots, source = srv._allowed_roots()
    if roots and not _within(cwd_raw, roots):
        return roots, {"accepted": False, "error": "E_CWD_OUTSIDE_ALLOWED_ROOTS",
                       "detail": "cwd 不在任何允许根内: %s（允许根 source=%s）" % (cwd_raw, source),
                       "isError": True}
    return roots, None


def _workflow_runner_missing() -> dict:
    """workflow/resume 同款运行器缺失回执（找不到执行体如实报错，绝不静默
    伪造提交成功）。"""
    import mcp_server as srv
    return {"accepted": False, "error": "E_RUNNER_MISSING",
            "detail": ("找不到 butler_lib/mcp_workflow_runner.py（BASE_DIR=%s 及其"
                       "上溯均未命中），请重新安装插件后重试" % srv.BASE_DIR),
            "isError": True}


def _tool_workflow(args: dict) -> dict:
    """多任务工作流（异步立即返回）：校验允许根（真实路径）→ plan 落盘
    cwd/.butler-workflow-<ts>-<uuid6>/plan.json → 分离启动
    butler_lib.mcp_workflow_runner（runner 内构造 butler_lib.orchestrator.
    Orchestrator 串行 run()；executor 每任务组订单调 routes.execute——权限门/
    费用门/契约闸/重复派工闸全部继承）→ 立即返回 workflowId，并把定位指针原子
    合并进 cwd 的 workflow 索引（新窗口续跑入口用）。编排状态 =
    <stateDir>/orchestrator-state.json（状态源唯一），用 guanjia_status(cwd=
    <stateDir>) 轮询；结果摘要落 <stateDir>/workflow-summary.json（异常也落，
    防卡 running）。"""
    import mcp_server as srv
    plan = args.get("plan")
    cwd_raw = str(srv._require(args, "cwd"))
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

    roots, roots_error = _workflow_cwd_guard(cwd_raw)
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
    from butler_lib.mcp_workflow_runner import (workflow_dependency_warnings,
                                                workflow_parallelism)
    try:
        workflow_parallelism(plan)
    except (OSError, ValueError, TypeError) as exc:
        raise _ToolError("E_WORKFLOW_PARALLEL_SCOPE", str(exc)) from exc
  # 依赖断链预警（只警告不阻断）：并行+共享目录+deps 边时 workcopy 隔离会让
  # 上游产物对下游不可见，提交回执明确提示改法（用户就是要并行互不相干任务
  # 时可忽略）。
    dep_warnings = workflow_dependency_warnings(plan)
    scope = srv._session_scope(args)
    for task in plan["tasks"]:
        _check_workflow_task_access(task)
    plan.pop("sessionScope", None)
    plan.pop("ownerSessionId", None)
    plan["sessionScope"] = scope or srv._connection_scope
    if args.get("ownerSessionId"):
        plan["ownerSessionId"] = args["ownerSessionId"]

    if srv.WORKFLOW_RUNNER_PY is None:
        return _workflow_runner_missing()

  # stateDir 建在解析后的真实 cwd 下（与 plan.cwd/索引指针同口径）
    cwd = Path(_realpath(cwd_raw) or cwd_raw)
  # cwd fail-fast：绝不静默创建目录——打错字的工作目录会被自动建成空目录并把
  # 整个 workflow 派进错误项目；目录必须真实存在才放行。
    if not cwd.is_dir():
        return {"accepted": False, "error": "E_CWD_MISSING",
                "detail": ("工作目录不存在：请提供真实存在的项目目录（管家不会自动创建目录）；"
                           "确认路径拼写与盘符"),
                "cwd": str(cwd), "isError": True}
  # 提交闸：非 reply-only 且 goal 非空的任务必须声明至少一种可验收交付——
  # 不满足提交即拒（尚未建 stateDir），错误列出违规任务 id 与修法（可操作）；
  # 运行时同款闸保留作最后防线（口径共用 task_missing_deliverable，不分叉）。
  # 放在 cwd 门之后：五入口 E_CWD_MISSING 错误码统一的契约不被截胡。
    missing = _expected_deliverables_violations(plan)
    if missing:
        return {"accepted": False, "error": "E_NO_EXPECTED_ARTIFACTS",
                "detail": ("以下任务未声明任何可验收交付: %s。修法：给任务声明 "
                           "outputs / acceptance / expectedReply 之一（如 \"outputs\": "
                           "[\"产物相对路径\"] 或 \"expectedReply\": \"确认完成\"），"
                           "否则运行期组单必被拒" % ", ".join(missing)),
                "isError": True}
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
    plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    summary_path = state_dir / "workflow-summary.json"
    log_path = state_dir / "workflow-runner.log"

    srv._spawn_runner_detached(
        [sys.executable, str(srv.WORKFLOW_RUNNER_PY), str(plan_path),
         str(state_dir), str(summary_path)], log_path,
        extra_env=srv._runner_extra_env())

  # 提交成功后把定位指针原子合并进 cwd 索引（新窗口续跑入口的查找表）
    _workflow_index_add(cwd, {
        "workflowId": state_dir.name,
        "stateDir": str(state_dir),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
        "summaryFile": str(summary_path),
    })

    receipt = {
        "workflowId": state_dir.name, "stateDir": str(state_dir),
        "planFile": str(plan_path), "summaryFile": str(summary_path),
        "runnerLog": str(log_path),
        "status": "workflow_submitted_async",
        "note": ("立即把 runtime/mcp/watch_workflow.py <stateDir> 挂成宿主后台任务；"
                 "workflow-summary.json 落盘时它输出完成事件并退出（唤醒主会话）。"
                 "也可用 guanjia_status(cwd=<stateDir>) 查询编排现状"
                 "（orchestrator-state.json）；结果摘要在 <stateDir>/workflow-summary.json"),
    }
    if dep_warnings:
        receipt["warnings"] = dep_warnings  # 断链预警：不阻断，供主会话转告用户
    return receipt


def _tool_workflow_resume(args: dict) -> dict:
    """新窗口续跑最薄入口（复用现有编排器，不建第二套账本）：从 cwd 的
    workflow 定位索引定位 stateDir（workflowId 缺省取最新一条），校验
    <stateDir>/orchestrator-state.json 存在且含 plan 后，分离启动
    butler_lib.mcp_workflow_runner --resume（同款 DETACHED+BREAKAWAY）。证据门控
    （receipt 补账/冻结判定/在途不重派）由 orchestrator.resume() 现有逻辑继承——
    本工具只做定位与校验，无索引/无状态文件一律如实拒绝，绝不伪造续跑成功。"""
    import mcp_server as srv
    cwd_raw = str(srv._require(args, "cwd"))
    roots, roots_error = _workflow_cwd_guard(cwd_raw)
    if roots_error is not None:
        return roots_error
    cwd = Path(cwd_raw)
    if not cwd.is_dir():
        return {"accepted": False, "error": "E_CWD_MISSING",
                "detail": "cwd 不是存在的目录（与派工口径同一错误码，见 SKILL 自检清单）",
                "isError": True}
    items = _workflow_index_read(cwd)
    if items is None:
        return {"accepted": False, "error": "E_NO_WORKFLOW_INDEX",
                "detail": "cwd 下无 workflow 定位索引（%s）：本工具只续跑由 "
                          "guanjia_workflow 提交过的 workflow" % (cwd / srv.WORKFLOW_INDEX_NAME),
                "isError": True}
    scope = srv._session_scope(args)
    items = srv._visible_workflows(cwd, items, scope)
    wf_id = str(args.get("workflowId") or "").strip()
    if wf_id:
        entry = next((e for e in items
                      if str(e.get("workflowId") or "") == wf_id), None)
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
    if not srv._record_visible(state["plan"], scope):
        raise _ToolError("E_SESSION_SCOPE_MISMATCH", "请从原主对话恢复此工作流")
    scope = session_access.recorded_scope(state["plan"])
    for task in state["plan"].get("tasks") or []:
        if not isinstance(task, dict):
            return {"accepted": False, "error": "E_BACKEND_ARCHIVED_OR_UNKNOWN",
                    "detail": "plan.tasks 条目必须是 object", "isError": True}
        raw_backend = task.get("backend")
        if isinstance(raw_backend, str) and raw_backend.strip() \
                and routes.backend_name(raw_backend) is None:
          # 显式 backend 不在当前支持列表：历史计划照旧如实拒绝（不猜测改派）。
          # 无 backend 的队列任务合法（Module C），续跑出槽时由队列分配执行者。
            return {"accepted": False, "error": "E_BACKEND_ARCHIVED_OR_UNKNOWN",
                    "detail": "task[%s] 的执行者不在当前支持列表: %s"
                              % (task.get("id"), raw_backend), "isError": True}
        _check_workflow_task_access(task)
    if srv.WORKFLOW_RUNNER_PY is None:
        return _workflow_runner_missing()
  # 索引里的 summaryFile 不作写入路径——索引可被允许根内
  # 的会话篡改，照写等于任意路径建目录+覆写文件。summary 一律落在 stateDir 之下
  # （write_summary 本就只写这一个文件），索引字段仅作展示回显。
    summary_path = str(state_dir / "workflow-summary.json")
    log_path = state_dir / "workflow-resume.log"
    srv._spawn_runner_detached(
        [sys.executable, str(srv.WORKFLOW_RUNNER_PY), "--resume",
         str(state_dir), str(summary_path)], log_path,
        extra_env=srv._runner_extra_env())
    return {
        "status": "workflow_resume_submitted_async",
        "workflowId": str(entry.get("workflowId") or ""),
        "stateDir": str(state_dir), "summaryFile": summary_path,
        "resumeLog": str(log_path),
        "note": ("续跑已分离启动（--resume），回执稍后落 summaryFile；编排现状用 "
                 "guanjia_status(cwd=<stateDir>) 轮询"),
    }