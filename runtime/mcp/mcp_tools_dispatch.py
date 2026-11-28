# -*- coding: utf-8 -*-
"""MCP 工具职责模块：派工与在途控制。

工具：guanjia_dispatch / guanjia_stop / guanjia_steer。
内聚职责：单 run 的提交（订单构建/允许根/权限门/分离启动）与在途干预
（原生停止请求、纠偏指令）。结果查询见 mcp_tools_query。

共享助手（会话归属/run 定位/允许根/分离启动）在 mcp_server；本模块在调用时
`import mcp_server as srv` 晚绑定——无循环导入，且对 mcp_server 属性的
测试补丁（如 _spawn_runner_detached / RUNNER_PY）对本模块可见。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

import routes
from butler_lib import (decider, dispatch_contract, dispatch_queue, dispatch_template,
                        executor_policy, managed_cli, monitor, observation, parent_chain,
                        project_rules, recovery)
from butler_lib.backend_browser import SITE_ADAPTERS, inline_attachment_contract_text
from butler_lib.backends import get_backend
from butler_lib.path_security import realpath as _realpath, within as _within
from butler_lib.tool_errors import ToolError as _ToolError
from mcp_tools_query import _read_result_record


# 附件契约的唯一权威定义：guanjia_dispatch 可选 attachments。mcp_server 的
# TOOLS 引用本常量（单一事实源，防文案漂移）。入口只做形态校验（绝对/非空字符串），
# 存在性/授权/站点类型由 backend 侧校验；绝不自动附加用户未列出的文件。
# 网页执行者的内联限额文案由 inline_attachment_contract_text() 从
# ChatLifecycle 常量与适配器声明同源生成（数值不在接口层复写）。
ATTACHMENTS_PROPERTY = {
    "type": "array", "items": {"type": "string"},
    "description": ("用户已授权材料的绝对路径列表；不得自动发送未授权/私密文件。"
                    "给网页执行者的材料一律用模型可读格式（.txt/.md/.pdf 等；代码/报告"
                    "先合并成纯文本）；zip/压缩包能上传但模型读不到内容（只见文件名），"
                    "仅当文件本身是交付物时才传。网页执行者附件通路："
                    + inline_attachment_contract_text()),
}

# 多阶段/多执行者结构字段：guanjia_dispatch 只执行单任务，携带这些字段说明请求
# 属于工作流，应走既有 guanjia_workflow（不新建第二套调度）。
_MULTI_STAGE_KEYS = ("stages", "tasks", "plan")

# 统一队列契约（Module C）：执行者/模型/账号的选择整体移交队列与 README 面板。
# backend 只剩两种合法形态：留空=队列自动分配；deepseek_web/gemini_web=网页直连
# （词表单一事实源=dispatch_queue.DIRECT_WEB_BACKENDS，队列侧永不入队的执行者）。
_WEB_DIRECT_BACKENDS = dispatch_queue.DIRECT_WEB_BACKENDS
_QUEUE_HINT_DETAIL = ("无需指定 CLI 执行者：留空 backend 即由统一队列自动分配账号与模型"
                      "（网页咨询才显式传 deepseek_web / gemini_web）。"
                      "账号/模型/并发/防风控均在 README 面板（http://127.0.0.1:18765/）配置。")

# 附件纪律提示的判定：goal 里出现盘符/UNC 路径 = 任务引用了本地文件 = 大概率
# 需要文件内容才做得成。UNC 分支匹配连续两个反斜杠（\\server\share 前缀）。
# 纯启发式，只提示不阻断——路径本身当字符串用也合法。
_GOAL_PATH_RE = re.compile(r"[A-Za-z]:[\\/]|\\\\")
# 网页模型读不到压缩包正文（上传后只见文件名清单）；这些后缀出现在 goal 或
# 附件里即提示转纯文本。CLI 执行者有本机 shell 可自行解包，无需提示。
_ARCHIVE_RE = re.compile(r"\.(?:zip|7z|rar|tar|gz|tgz)\b", re.IGNORECASE)


def _attachment_warnings(goal: str, attachments: list, *, web_executor: bool) -> list:
    # 本机 CLI 执行者能直接读工作区文件；"goal 有路径但没传附件"只对确实读不到
    # 本地文件的网页执行者成立，对 CLI 恒亮会淹没真正需要主控处理的风险提示。
    if not web_executor:
        return []
    warnings: list = []
    if not attachments and _GOAL_PATH_RE.search(goal):
        warnings.append("goal 引用了文件路径但未传 attachments：执行者看不到本地文件内容；"
                        "除一眼可答的简单问答外，请把相关材料以模型可读格式（.txt/.md/.pdf 等，"
                        "代码/报告先合并成纯文本）的绝对路径传入 attachments")
    if (any(_ARCHIVE_RE.search(item) for item in attachments)
            or (not attachments and _ARCHIVE_RE.search(goal))):
        warnings.append("压缩包对网页模型只可读文件名、读不到包内内容：要模型阅读的材料请先"
                        "解包/合并为 .txt/.pdf 等纯文本再传；压缩包仅当文件本身是交付物时才传")
    return warnings


def _validate_attachments(value) -> list:
    """形态校验（不做存在性/授权校验，那是 backend 职责）：必须是字符串数组，
    每项为非空绝对路径。拒绝相对路径/空串/非字符串，逐项给出具体原因与唯一动作。
    原样返回（不截断/不去重/不改写），保证用户材料完整透传。"""
    if not isinstance(value, list):
        raise _ToolError("E_BAD_ATTACHMENTS",
                         "attachments 必须是字符串数组（用户已授权材料的绝对路径列表）")
    for i, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise _ToolError("E_BAD_ATTACHMENTS",
                             "attachments[%d] 必须是非空字符串绝对路径，请提供已授权文件的完整路径" % i)
        if not os.path.isabs(item):
            raise _ToolError("E_BAD_ATTACHMENTS",
                             "attachments[%d] 必须是绝对路径，收到相对路径 %r；请提供已授权文件的完整绝对路径"
                             % (i, item))
    return value


# 续聊只能从已确认终态续接：这两个码意味着"没有可信的上一轮回执"，
# 文案直接指向"先查再评估"，避免主控把它当作可重试的会话错误反复续接。
_CONTINUE_CODES = ("E_MANAGED_RUN_NOT_RESUMABLE", "E_MANAGED_RUN_NOT_FOUND")
_CONTINUE_UNAVAILABLE_DETAIL = (
    "该轮没有已确认终态回执（或身份不一致），不能续聊。先 guanjia_result 查看；"
    "若进程已消失，按产物/mtime 评估后全新派工，不要 continueFrom。")
_CONTINUE_IDENTITY_DETAIL = "原生会话续聊校验未通过：须从该会话最新一轮已确认回执续接，且身份核对一致"


def _canonical_run_id(raw) -> tuple[str | None, dict | None]:
    """continueFrom 的 runId 规范化：复用 mcp_server._resolve_run_id（完整或唯一
    前缀）；不存在 → E_RUN_NOT_FOUND，绝不复用归属错误码误导重派。"""
    import mcp_server as srv
    run_id, _order, bad = srv._resolve_run_id(srv._runs_root(), raw)
    return (run_id, None) if bad is None else (None, bad)


def _display_scope_value(value) -> str:
    return json.dumps(value, ensure_ascii=False) if isinstance(value, str) and value else "（未提供）"


def _scope_mismatch_detail(args: dict, previous: dict) -> str:
    """续聊作用域不一致的可操作明细：逐字段列"请求值 vs 上轮值"并给可直接照抄的
    修正参数。只说"须省略或与上轮一致"会让主控拿同一组参数反复重试。
    统一队列契约：backend 不再是续聊请求参数（由队列钉住上轮执行者），
    仅当显式传入且与上轮不一致时列出；修正建议不再包含 backend/account。"""
    explicit_backend = (args.get("backend") if isinstance(args.get("backend"), str)
                        and args.get("backend").strip() else None)
    rows = []
    for name, expected, provided, same in (
            ("account", previous.get("managedAccount"), args.get("account"),
             "account" in args and args.get("account") == previous.get("managedAccount")),
            ("cwd", previous.get("cwd"), args.get("cwd"),
             "cwd" in args and _realpath(args.get("cwd")) == previous.get("cwd")),
            ("backend", previous.get("backend"), explicit_backend,
             explicit_backend is not None
             and routes.backend_name(explicit_backend) == previous.get("backend"))):
        if provided is None:
            continue  # 队列契约下未显式传入的字段不构成不一致，不进对照表
        rows.append("%s：请求值 %s vs 上轮值 %s（%s）" % (
            name, _display_scope_value(provided), _display_scope_value(expected),
            "一致" if same else "不一致"))
    return ("续聊参数与上一轮不一致。字段对照：%s。修正建议（可复制）：省略 account 与 "
            "backend（执行者与账号由统一队列按上一轮自动钉住，不能改写）；cwd 传回 %s。"
            % ("；".join(rows) or "（无）", _display_scope_value(previous.get("cwd"))))


def _continue_error(code: str, *, args: dict | None = None,
                    previous: dict | None = None) -> _ToolError:
    if code == "E_MANAGED_SCOPE_MISMATCH" and isinstance(args, dict) and isinstance(previous, dict):
        return _ToolError(code, _scope_mismatch_detail(args, previous))
    detail = (_CONTINUE_UNAVAILABLE_DETAIL if code in _CONTINUE_CODES
              else _CONTINUE_IDENTITY_DETAIL)
    return _ToolError(code, detail)


def _inherit_continue_from(args: dict) -> tuple[dict, dict | None]:
    """续聊参数继承：runId 规范化（唯一前缀）+ 上一轮订单读取 + account/cwd
    一致性核对 + 字段继承；纯 args 变换，可离线单测。
    无 continueFrom → (args, None)；有则返回继承后的 (args, previous)。
    统一队列契约：上一轮的执行者/账号不再注入 args——它们变成队列钉住项
    （pinned_backend/pinned_account，_tool_dispatch 用 previous 组装并交给
    dispatch_queue.admit）；args 仍继承 cwd/model/effort/contextWindow/access。
    显式传入的 backend 仅在非空且与上轮不一致时参与作用域核对。归属/一致性
    不符一律 _ToolError 如实拒绝，绝不静默换目录/换执行者续聊。"""
    import mcp_server as srv
    continue_from = args.get("continueFrom")
    if continue_from is None:
        return args, None
    run_id, bad = _canonical_run_id(continue_from)
    if bad is not None:
      # recentRuns 自纠清单随 extra 透传（与 _require_run_scope 同口径）——
      # detail 里"从 recentRuns 复制"的指引不能指向不存在的字段。
        raise _ToolError(bad.get("error") or "E_RUN_NOT_FOUND",
                         bad.get("detail") or "无法定位要续接的派工；请使用派工回执里的 runId",
                         extra={"recentRuns": bad["recentRuns"]}
                         if isinstance(bad.get("recentRuns"), list) else None)
    root = srv._runs_root()
  # 续聊必须严格核对归属（查询/停止可省略 owner，续聊不能，防跨会话续接）。
    srv._require_run_scope(root, run_id, args, strict_owner=True)
    try:
        previous = managed_cli.prior_order(root, run_id)
    except (ValueError, TypeError) as exc:
        code = str(exc) if isinstance(exc, ValueError) else "E_BAD_MANAGED_RUN_ID"
        raise _continue_error(code) from exc
    explicit_backend = (args.get("backend") if isinstance(args.get("backend"), str)
                        and args.get("backend").strip() else None)
    if (("account" in args and args["account"] != previous.get("managedAccount"))
            or ("cwd" in args and _realpath(args["cwd"]) != previous["cwd"])
            or (explicit_backend is not None
                and routes.backend_name(explicit_backend) != previous["backend"])):
        raise _continue_error("E_MANAGED_SCOPE_MISMATCH", args=args, previous=previous)
    args = {**args, "cwd": previous["cwd"], "managedSession": True,
            "model": args.get("model") or previous.get("model"),
            "effort": args.get("effort") or previous.get("effort"),
            "contextWindow": args.get("contextWindow") or previous.get("contextWindow"),
            "access": args.get("access", previous.get("access"))}
    args = {key: value for key, value in args.items() if value is not None}
    return args, previous


def _reply_only_arguments(goal: str, args: dict) -> tuple[str, dict, list]:
    """网页执行者只接收一条文本消息：projectContext 合并进 goal（不丢内容、不裁剪），
    access 无对应权限档故忽略。两者都只告警、不拒单。"""
    warnings: list = []
    args = dict(args)
    context = args.get("projectContext")
    if isinstance(context, str):
        args.pop("projectContext")
        if context.strip():
            goal = "%s\n\n【项目上下文】\n%s" % (goal.rstrip(), context.strip())
            warnings.append("projectContext 已并入 goal 发送给网页执行者")
    if "access" in args:
        ignored = args.pop("access")
        if ignored is not None:
            warnings.append("网页执行者无文件权限档，access 已忽略")
    return goal, args, warnings


def _availability_precheck(backend: str, args: dict) -> dict | None:
    """派工前可用性预检：blocked 同步拒绝（不创建 run，防幽灵 run）；
    unverified 放行；预检自身异常只记日志后放行，绝不让预检故障阻断派工。
    声明了 fallbackBackend 时由回退链承接首选不可用，不在此拦截。"""
    import mcp_server as srv
    if args.get("fallbackBackend") is not None:
        return None
    try:
        status = routes.backend_status(backend)
        readiness = routes.backend_readiness(backend, status)
    except Exception as exc:
        srv._log("dispatch precheck skipped for %s: %r" % (backend, exc))
        return None
    if readiness.get("state") != "blocked":
        return None
    if readiness.get("tier") == routes.CDP_BLOCKED:
  # page_blocked 是"上次真实派工被站点挡"的历史回执推断，不是此刻发不出去：
  # 拦截会让站点繁忙/风控偶发后永久无法用新派工复验（自锁），故放行重新取证。
        return None
    reason = readiness.get("reason") or "该执行者当前不可用"
    action = readiness.get("userAction") or "在管家设置检查该执行者后重试"
    return {"accepted": False, "error": "E_BACKEND_UNAVAILABLE", "backend": backend,
            "detail": "%s 当前不可派工：%s。下一步：%s" % (backend, reason, action),
            "reason": reason, "userAction": action,
            "readiness": {key: readiness[key] for key in ("state", "tier", "reason", "userAction")
                          if key in readiness},
            "isError": True}


# 同指纹重复派工检测（只警告不阻断）：指纹 = backend + cwd + 完整 goal 的 sha256
# （routes.goal_sha256，与 journal 落账同源）。命中只提示确认，绝不拒单：刻意重跑是合法动作。
# 窗口 48h；最多列 3 条；旧条目无 goalSha256 字段自然不命中（不回填历史）。
_DUPLICATE_WINDOW_HOURS = 48
_DUPLICATE_MAX_HINTS = 3


def _entry_age_hours(entry: dict, now: datetime) -> float | None:
    """journal 条目距现在的小时数；recorded_at 缺失/无法解析 → None（不参与判定）。"""
    try:
        recorded = datetime.strptime(str(entry.get("recorded_at") or ""),
                                     "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return None
    return max(0.0, (now - recorded).total_seconds() / 3600.0)


def _prior_dispatch_state(run_dir: Path) -> str:
    """旧 run 当前状态（生效回执口径与 mcp_tools_query 一致：receipt.json 优先、
    chain-result 嵌套 receipt 兜底）：有 dispatchState 取之；无回执/损坏 →
    in-flight（无终态回执即在途，不推测）。"""
    receipt = _read_result_record(run_dir / "receipt.json", "RECEIPT")
    if not (isinstance(receipt, dict) and receipt.get("dispatchState")):
        chain = _read_result_record(run_dir / "chain-result.json", "CHAIN_RESULT")
        receipt = chain.get("receipt") if isinstance(chain, dict) else None
    state = receipt.get("dispatchState") if isinstance(receipt, dict) else None
    return state if isinstance(state, str) and state else "in-flight"


def _duplicate_dispatch_warnings(root: Path, backend, cwd: Path, goal: str) -> list:
    """同指纹近期派工检测（纯只读，可离线单测）：扫派工 journal，命中同
    backend（backend=None 表示队列模式执行者未定——指纹退化为 cwd+goal，跨
    执行者比对）+ 同 cwd + 同 goalSha256 且 recorded_at 在窗口内的旧条目，逐条查
    该 run 当前状态；in-flight 排最前并标注，其余按 recorded_at 新→旧，最多列
    _DUPLICATE_MAX_HINTS 条。journal 读不了 → 无警告（只警告，不阻断派工）。"""
    try:
        journal = routes.read_journal(root)
    except OSError:
        return []
    goal_sha = routes.goal_sha256(goal)
    cwd_key = os.path.normcase(os.path.normpath(str(cwd)))
    now = datetime.now().astimezone()
    hits = []
    for entry in journal:
        if not isinstance(entry, dict):
            continue
        if backend is not None and (entry.get("backend"), entry.get("goalSha256")) != (backend, goal_sha):
            continue
        if backend is None and entry.get("goalSha256") != goal_sha:
            continue
        if os.path.normcase(os.path.normpath(str(entry.get("cwd") or ""))) != cwd_key:
            continue
        age_h = _entry_age_hours(entry, now)
        if age_h is None or age_h > _DUPLICATE_WINDOW_HOURS:
            continue
        run_id = entry.get("runId")
        state = (_prior_dispatch_state(root / run_id)
                 if isinstance(run_id, str) and run_id else "in-flight")
        hits.append({"runId": run_id, "state": state, "ageH": age_h,
                     "recordedAt": str(entry.get("recorded_at") or "")})
    if not hits:
        return []
    newest_first = sorted(hits, key=lambda hit: hit["ageH"])
    ordered = ([hit for hit in newest_first if hit["state"] == "in-flight"]
               + [hit for hit in newest_first if hit["state"] != "in-flight"])
    warnings = []
    for hit in ordered[:_DUPLICATE_MAX_HINTS]:
        state = ("in-flight（在途，尚无终态回执）" if hit["state"] == "in-flight"
                 else hit["state"])
        warnings.append(
            "检测到同指纹近期派工（runId=%s，状态=%s，%s小时前）：确认不是重复任务再继续；"
            "若是刻意重跑请忽略" % (hit["runId"], state, "%g" % round(hit["ageH"], 1)))
    return warnings


def _build_queue_order(goal: str, cwd: Path) -> dict:
    """队列模式订单构建（执行者未定）：与 routes.build_order 保持键位一致，但
    不含 backend——出槽后由 dispatch_queue._prepare_order 注入分配到的
    backend/account、补项目规则并重渲染 prompt（runner 契约：runner 以
    "订单无 backend" 识别队列订单，含管理型续聊）。projectInstructionsFile
    依赖执行者（project_rules.path_for(cwd, backend)），此处不设。
    butler.mode="queue_auto" 是订单自描述标记（排队/出槽证据留痕）。"""
    rid = "w-butler-" + uuid.uuid4().hex
    return {
        "runId": rid,
        "turnId": f"turn-{rid}",
        "requestId": f"req-{rid}",
        "round": 1,
        "cwd": str(cwd),
        "promptFile": str(routes.runs_root() / rid / f"order-prompt-{rid}.md"),
        "childReportsFile": parent_chain.child_reports_path(cwd, rid),
        "goal": goal,
        "butler": {"nl": goal, "goal": goal, "mode": "queue_auto",
                   "model": None, "free_evidence": None,
                   "permission": decider.DEFAULT_PERMISSION, "sessions": 1,
                   "review_requested": False, "tag": ""},
    }


def _queue_admit_rejection(verdict: dict) -> dict:
    """dispatch_queue.admit 拒单回执（原样透出）：error_code 作为 error 键，
    文案进 detail；admit 附带的 account/cooldownUntil 证据随回执透传。
    此时 run 目录尚未创建——不产幽灵 run（受理在写盘前）。"""
    out = {"accepted": False,
           "error": verdict.get("error_code") or "E_QUEUE_ADMIT_REJECTED",
           "detail": verdict.get("error") or "统一队列拒绝受理", "isError": True}
    for key in ("account", "cooldownUntil"):
        if verdict.get(key) is not None:
            out[key] = verdict[key]
    return out


def _tool_dispatch(args: dict) -> dict:
    import mcp_server as srv
    # 权限档仅 full/accept-edits，无只读档；静默忽略会把只读意图升为 full 权限，故拒绝。
    if "replyOnly" in args:
        raise _ToolError("E_BAD_DISPATCH_OPTION", "不支持的参数：replyOnly（派工权限档仅 full/accept-edits，无只读派工）")
    for key in _MULTI_STAGE_KEYS:
        if args.get(key) is not None:
            return {"accepted": False, "error": "E_MULTI_STAGE_USE_WORKFLOW",
                    "detail": ("检测到多阶段/多执行者结构（%s）。guanjia_dispatch 只执行单个任务；"
                               "请改用 guanjia_workflow，把各阶段放入 plan.tasks（含 deps/stage），"
                               "由既有工作流按依赖自动交接，无需另做任何编排。" % key),
                    "isError": True}
    if srv.RUNNER_PY is None:
        raise _ToolError("E_RUNNER_MISSING", "安装包缺少派工运行器，请重新安装插件后重试")
  # 统一队列契约：账号/备用执行者已不再是派工参数（schema 已移除）——残留旧参数
  # 如实拒绝并给队列指引，绝不静默忽略。
    for key, why in (("account", "账号由统一队列自动分配，请在 README 面板配置账号"),
                     ("fallbackBackend", "fallbackBackend 已随统一队列取消（额度/风控由队列统一调度）")):
        if args.get(key) is not None:
            return {"accepted": False, "error": "E_BACKEND_QUEUE_HINT",
                    "detail": "%s。%s" % (why, _QUEUE_HINT_DETAIL), "isError": True}
    scope = srv._session_scope(args)
    args, previous = _inherit_continue_from(args)
  # backend 三分支（统一队列契约）：留空=队列自动分配（默认口径）；
  # deepseek_web/gemini_web=显式网页直连；其余（含旧 CLI 执行者名）= 指引回
  # 队列，绝不静默转换语义。
    raw_backend = args.get("backend")
    if raw_backend is not None and not isinstance(raw_backend, str):
        return {"accepted": False, "error": "E_BAD_BACKEND",
                "detail": "backend 必须是字符串；留空（或省略）即由统一队列自动分配", "isError": True}
    requested_backend = raw_backend.strip() if isinstance(raw_backend, str) else ""
    backend = routes.backend_name(requested_backend) if requested_backend else None
    if requested_backend and backend not in _WEB_DIRECT_BACKENDS:
        return {"accepted": False, "error": "E_BACKEND_QUEUE_HINT",
                "detail": _QUEUE_HINT_DETAIL, "isError": True}
    web_direct = backend is not None
    goal = srv._require(args, "goal")
    if not isinstance(goal, str):
        raise _ToolError("E_BAD_GOAL", "任务目标必须是文字")
    attachments = (_validate_attachments(args["attachments"])
                   if args.get("attachments") is not None else [])
    attachment_hints = _attachment_warnings(goal, attachments, web_executor=web_direct)
    cwd_raw = str(srv._require(args, "cwd"))

    roots, source = srv._allowed_roots()
    adapter = None
    reply_warnings: list = []
    if web_direct:
        srv._check_session_access(backend)
        adapter = get_backend(backend)
        if adapter.reply_only:
            goal, args, reply_warnings = _reply_only_arguments(goal, args)
  # 队列模式默认管理型会话（队内执行者均为 CLI 脚手架）；网页直连沿用适配器能力。
    managed = args.get("managedSession",
                       True if not web_direct else adapter.managed_run is not None)
    if not isinstance(managed, bool):
        raise _ToolError("E_BAD_MANAGED_MODE", "managedSession 必须为布尔值")
    if web_direct and managed:
        if adapter.managed_run is None:
            raise _ToolError("E_NATIVE_SESSION_UNSUPPORTED", "当前执行者未接入原生会话管理")
        if args.get("access") not in (None, *executor_policy.ACCESS_MODES):
            raise _ToolError("E_MANAGED_OPTIONS", "管理型会话必须保留执行者，并使用支持的权限档")
        if args.get("effort") not in (None, "product_default", *adapter.managed_efforts):
            raise _ToolError("E_MANAGED_EFFORT", "请使用该思考档对应的原生模型 ID")
    if web_direct and (error := routes.validate_options(args, backend)):
        return {"accepted": False, "error": error, "isError": True}
    if roots and not _within(cwd_raw, roots):
        return {"accepted": False, "error": "E_CWD_OUTSIDE_ALLOWED_ROOTS",
                "detail": ("cwd 不在任何允许根内: %s（resolved=%r；允许根 source=%s "
                           "resolved=%r）" % (cwd_raw, _realpath(cwd_raw), source,
                                             [_realpath(r) for r in roots])),
                "isError": True}
    allowed_paths = [str(x) for x in (args.get("allowedPaths") or [])]
    for p in allowed_paths:
        q = routes.anchor_path(p, cwd_raw)
        if roots and not _within(q, roots):
            return {"accepted": False, "error": "E_ALLOWED_PATH_OUTSIDE_ROOTS",
                    "detail": "allowedPaths 项不在任何允许根内: %s" % p, "isError": True}

    resolved_cwd = _realpath(cwd_raw)
    if resolved_cwd is None:
        return {"accepted": False, "error": "E_BAD_CWD",
                "detail": "工作目录无法解析（路径无效或断链）: %s" % cwd_raw, "isError": True}
    cwd = Path(resolved_cwd).resolve()
    order = routes.build_order(backend, goal, cwd) if web_direct else _build_queue_order(goal, cwd)
    order["sessionScope"] = scope or srv._connection_scope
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
  # model/effort/contextWindow/access 仅经 continueFrom 继承进入（schema 已移除
  # 入口）；account/fallbackBackend 已在入口处如实拒绝。
    for key in ("taskId", "expectedArtifacts", "expectedReply", "acceptance", "projectContext",
                "model", "effort", "contextWindow", "access", "conversationId", "targetId"):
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
            parent_chain.validate_parent(srv._runs_root(), parent_id, order)
        except ValueError as exc:
            raise _ToolError(str(exc),
                             "parentRunId 归属校验未通过（父订单须存在且同 cwd/owner，防伪造归属）") from exc
    if managed:
        order.update(managedSession=True, ownerSessionId=args.get("ownerSessionId"))
        if web_direct:
            policy = executor_policy.read(backend)
            if not previous and not executor_policy.ordered_models(policy):
                order.setdefault("model", policy.get("defaultModel") or adapter.default_model)
            order.setdefault("access", executor_policy.execution_access(policy))
  # 队列模式的 access/model 留空：按出槽执行者的策略默认解析（rotation 侧），
  # 不在执行者未定时预注入。
  # cwd fail-fast（先于订单契约校验——契约里 reply_only 分支自带的
  # E_BAD_CWD 存在性检查已删除，CLI/网页两路统一走这一个门，错误码不再分裂；
  # 且绝不静默创建目录——打错字的工作目录会被自动建成空目录并把任务派进错误项目）。
    if not cwd.is_dir():
        return {"accepted": False, "error": "E_CWD_MISSING",
                "detail": ("工作目录不存在：请提供真实存在的项目目录（管家不会自动创建目录）；"
                           "确认路径拼写与盘符"),
                "cwd": str(cwd), "isError": True}
  # 订单契约校验对"无 backend"宽容（validate_order_contract 只在 backend 在场时
  # 才进执行者能力分支，其余产物/验收/越界检查与执行者无关），队列订单照跑全量
  # 契约检查；backend 存在性与 routes.execute 的 validate_order 在 runner 出槽
  # 补齐 backend 后复核。
    valid, errors = routes.validate_order_contract(order)
    if not valid:
        raise _ToolError(errors[0]["code"], errors[0]["detail"])
    duplicate_warnings = _duplicate_dispatch_warnings(srv._runs_root(), backend, cwd, goal)
    queue_verdict = None
    admitted = False  # 统一队列受理标记：受理后、发车前的异常须先回收排队条目（见下方 except）
    if not web_direct:
      # ---- 统一队列模式：受理/钉住/占位交给 dispatch_queue；per-backend 预检
      # （可用性/账号池/session_access）不再在工具侧做——Tier-1 静态门与零账号
      # fail-fast 由 admit 承担，出槽后 rotation.run 仍做 session_access.denial
      # 与账号池硬闸（runner 契约）。
        pinned_backend = pinned_account = None
        if previous is not None:
          # 管理型续聊：上轮 (backend, managedAccount) 成为队列钉住项；钉住账号
          # 冷却/停用时 admit 明确拒单并给预计恢复时刻（E_CONTINUE_ACCOUNT_*）。
            pinned_backend = routes.backend_name(previous.get("backend"))
            if pinned_backend is None:
                return {"accepted": False, "error": "E_UNKNOWN_BACKEND",
                        "detail": ("上轮执行者 %r 不在当前支持列表，无法续聊；"
                                   "请新开任务由统一队列分配" % previous.get("backend")),
                        "isError": True}
            pinned_account = previous.get("managedAccount") or previous.get("account")
            if not pinned_account:
                return {"accepted": False, "error": "E_MANAGED_IDENTITY_UNVERIFIED",
                        "detail": "上轮订单缺少可钉住的账号记录，无法续聊；请新开任务由统一队列分配",
                        "isError": True}
          # 受理前只读预检续聊链（resumable_turn 与 reserve 同判定）：链已断/身份
          # 不符在消耗队列名额前如实拒绝；admit 后的 reserve 仍会复查竞态窗。
            try:
                managed_cli.resumable_turn(srv._runs_root(), previous)
            except (TypeError, ValueError) as exc:
                raise _continue_error(str(exc) if isinstance(exc, ValueError)
                                      else "E_BAD_MANAGED_RUN_ID") from exc
      # admit 先于建目录/落盘：零账号、续聊账号冷却或停用在此 fail-fast，
      # 不产幽灵 run、不占队列名额（runner 侧 run_queued 依此幂等受理）。
        verdict = dispatch_queue.admit(order["runId"], pinned_backend=pinned_backend,
                                       pinned_account=pinned_account)
        if not verdict.get("accepted"):
            return _queue_admit_rejection(verdict)
        queue_verdict = verdict
        admitted = True
      # 钉住项落盘进订单：runner 自愈受理（admit 竞态窗后无 pending 条目时）从
      # 订单恢复钉住项，续聊会话身份绝不漂移到其他执行者。
        if pinned_backend:
            order["pinnedBackend"] = str(pinned_backend)
        if pinned_account:
            order["pinnedAccount"] = str(pinned_account)
    else:
        unavailable = _availability_precheck(backend, args)
        if unavailable is not None:
            return unavailable
    try:
      # admit 之后、spawn 之前的整段关键区（reserve/建目录/订单与 prompt 落盘/
      # 启动参数/spawn）：任何异常都必须先回收队列受理条目再原样上抛。队列只
      # 会回收"有 runnerPid 且已死"的条目，此处尚未发车、永远无人认领，不回收
      # 就会以无人认领条目占住严格 FIFO 队头，其后所有派工无限排队且无提示。
        if managed:
          # managed_cli.reserve 需要订单携带与上轮回执一致的 backend 做原生会话身份
          # 核对；但 runner 以"订单无 backend"识别队列订单（run_queued 出槽时由
          # _prepare_order 写入钉住的同值）——身份核对在带钉住项的副本上完成，
          # 持久化订单保持无 backend（队列订单统一形状）。
            reserve_order = order if (web_direct or previous is None) \
                else {**order, "backend": pinned_backend}
            try:
                managed_cli.reserve(srv._runs_root(), reserve_order, previous)
            except ValueError as exc:
              # 竞态窗内的 reserve 失败（他人已续接同会话）：队列模式此时已受理
              # 入队，由外层统一回收排队条目后再如实拒绝，不静默换道。
                raise _continue_error(str(exc)) from exc
            if reserve_order is not order:
                reserve_order.pop("backend", None)
                order.update(reserve_order)
        run_dir = srv._runs_root() / order["runId"]
        run_dir.mkdir(parents=True, exist_ok=False)
        order_path = run_dir / "order.json"
        routes.write_json(order_path, order)
        if order.get("parentRunId"):
            parent_chain.register_child(srv._runs_root(), order["parentRunId"], order["runId"])
        Path(order["promptFile"]).write_text(dispatch_template.render_dispatch_prompt(order), encoding="utf-8")
        monitor_expected = monitor.write_expected(run_dir, order["runId"], order["requestId"])
        log_path = run_dir / "dispatch-runner.log"
        chain_path = run_dir / "chain-result.json"
        identity = {"runId": order["runId"], "requestId": order["requestId"],
                    "backend": order.get("backend")}
        try:
            _, detached = srv._spawn_runner_detached(
                [sys.executable, str(srv.RUNNER_PY), str(order_path), str(chain_path)], log_path,
                extra_env=srv._runner_extra_env())
        except OSError as exc:
            srv._log(f"runner failed to start for {order['runId']}: {exc}")
            error = "E_RUNNER_START"
          # runner 起不来就回收本单的排队条目，不留孤儿队头堵住 FIFO；回收失败
          # 仅记日志（不掩盖主错误 E_RUNNER_START）。
            try:
                dispatch_queue.cancel(order["runId"])
            except Exception as cleanup_exc:
                srv._log(f"queue cancel after runner-start failure: {cleanup_exc!r}")
            routes.write_json(chain_path, {
                **identity, "order": order, "accepted": False, "error": error,
                "receipt": {"accepted": False, "dispatchState": "not_sent", "error_code": error},
            })
            return {**identity, "accepted": False, "error": error,
                    "detail": "派工进程未启动，请重试一次；仍失败请查看该 run 目录下的 dispatch-runner.log", "isError": True}
    except Exception:
      # 发车前异常的统一收口：先回收队列受理条目（cancel 幂等；回收失败仅记
      # 日志，不掩盖原始异常），再原样上抛保持 fail-fast，绝不留无人认领的
      # 队头堵死 FIFO。spawn 已成功后的失败（_dispatch_response 等）不在此列
      # ——runner 已认领条目并自行收口，此时再 cancel 会误删在途任务。
        if admitted:
            try:
                dispatch_queue.cancel(order["runId"])
            except Exception as cleanup_exc:
                srv._log(f"queue cancel after pre-launch failure for {order['runId']}: {cleanup_exc!r}")
        raise

    response = _dispatch_response(
        backend, order, run_dir, identity, detached=detached,
        warnings=reply_warnings + attachment_hints + duplicate_warnings,
        managed=managed, monitor_expected=monitor_expected, order_path=order_path,
        log_path=log_path, cwd=cwd, detail=args.get("detail"),
        queue_verdict=queue_verdict)
    return response


# 自动选号回执的等待窗：runner 选定账号后立刻落 selected-account.json，派工响应
# 在这里等它落盘再回显；2 秒是"回执立刻可用"与"不拖慢派工"的折中，超时如实
# 给 pending，绝不编造账号。
SELECTED_ACCOUNT_POLL_SECONDS = 2.0
_SELECTED_ACCOUNT_POLL_INTERVAL = 0.1


def _selected_account_fields(backend, order: dict, run_dir: Path, *,
                             timeout_s: float = SELECTED_ACCOUNT_POLL_SECONDS) -> dict:
    """回执账号字段：订单已定账号直接回显；自动选号轮询 run 目录的
    selected-account.json，拿到给 accountSelection=auto，拿不到给 pending。
    队列模式（订单未定执行者）时出槽结果同时携带 backend——原样透出，供主
    对话核对队列分配了哪个执行者（直连/续聊路径订单已带 backend，不重复回显）。"""
    import mcp_server as srv
    account = order.get("account") or order.get("managedAccount")
    if not isinstance(account, str) or not account.strip():
        account = None
  # 生效 backend：订单已定（直连/续聊钉住）优先，其次出槽结果文件。
    picked_backend = None
    for candidate in (order.get("backend"), backend):
        if isinstance(candidate, str) and candidate.strip():
            picked_backend = candidate
            break
    auto = account is None
    if auto:
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            picked = managed_cli.read(run_dir / "selected-account.json")
            picked_account = picked.get("account")
            if isinstance(picked_account, str) and picked_account.strip():
                account = picked_account
                if isinstance(picked.get("backend"), str) and picked["backend"].strip():
                    picked_backend = picked["backend"]
                break
            if time.monotonic() >= deadline:
                return {"accountSelection": "pending"}
            time.sleep(_SELECTED_ACCOUNT_POLL_INTERVAL)
    fields = {"account": account}
    if order.get("backend") is None and isinstance(picked_backend, str) and picked_backend.strip():
        fields["backend"] = picked_backend
    if isinstance(picked_backend, str) and picked_backend.strip():
        fields["accountInFlight"] = observation.account_in_flight(
            srv._runs_root(), picked_backend, account)
    if auto:
        fields["accountSelection"] = "auto"
    return fields


def _dispatch_response(backend, order: dict, run_dir: Path, identity: dict, *,
                       detached: bool, warnings: list, managed: bool,
                       monitor_expected: dict, order_path: Path, log_path: Path,
                       cwd: Path, detail: str | None = None,
                       selection_timeout_s: float = SELECTED_ACCOUNT_POLL_SECONDS,
                       queue_verdict: dict | None = None) -> dict:
    """派工提交回执（单一组装点）：taskId 原样回显（外部系统对齐用），账号与
    同账号在飞数随回执给出，派工当下即可核对并发，不必另发查询。队列模式附
    queue.queued（admit 受理结果）；backend=None 表示统一队列尚未分配执行者。"""
    response = {**identity, "model": order.get("model"), "status": "dispatch_submitted_async"}
    if queue_verdict is not None:
        response["queue"] = {"queued": bool(queue_verdict.get("queued"))}
    if order.get("taskId") is not None:
        response["taskId"] = order["taskId"]
    dispatch_warnings = list(warnings or [])
    if dispatch_warnings:
        response["warnings"] = dispatch_warnings
    if managed:
        response.update({key: order[key] for key in ("managedSessionId", "round", "turnId")})
    # run 绑定派工时的 owner，宿主逐轮注入值会变，后续查询/确认须沿用此值。
    if order.get("ownerSessionId"):
        response["ownerSessionId"] = order["ownerSessionId"]
        response["sessionScope"] = order.get("sessionScope")
    response.update(_selected_account_fields(backend, order, run_dir,
                                             timeout_s=selection_timeout_s))
    # 脱离降级如实回显：detached=False 时宿主退出可能连坐 runner。
    response["runnerDetached"] = detached
    if os.name == "nt":
        response["completionMonitor"] = _completion_monitor(run_dir / "chain-result.json", order)
    if detail == "full":
        response.update(
            cwd=str(cwd), promptFile=order["promptFile"], orderFile=str(order_path),
            runnerLog=str(log_path), monitorExpected={
                "file": str(run_dir / monitor.MONITOR_FILENAME),
                **{key: monitor_expected.get(key) for key in ("status", "windowEndsAt", "watchdogSeconds")},
            },
        )
    return response


def _completion_monitor(chain_path: Path, order: dict) -> dict:
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    wrapper = Path(__file__).with_name("watch_hidden.py")
    result, run, request = str(chain_path), order["runId"], order["requestId"]
    if pythonw.is_file() and wrapper.is_file():
        # liveness 只承诺给 pythonw 隐藏窗口路径（watch_hidden 内有活性监视线程）；
        # powershell 回退无活性线程，如实不承诺。
        return {"program": str(pythonw), "args": ["-X", "utf8", str(wrapper), result, run, request],
                "watchdogSeconds": monitor.DEFAULT_WATCHDOG_SECONDS,
                "autoConfirm": True,
                             "liveness": {"checkIntervalSeconds": observation.CHECK_INTERVAL_SECONDS,
                                          "stallSeconds": observation.stall_seconds(order.get("backend")),
                                          "event": "guanjia.stalled"}}
    return {"program": "powershell.exe",
            "args": ["-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-File",
                     str(wrapper.with_name("watch_run.ps1")), "-ResultFile", result, "-RunId", run,
                     "-RequestId", request],
            "watchdogSeconds": monitor.DEFAULT_WATCHDOG_SECONDS,
            "autoConfirm": False, "confirmHint": "启动后调用 guanjia_monitor(action=confirm)。"}


# 取消请求落盘的统一协议（managed 原生会话与可取消网页站点共用）：
# requestedAt 是后续 15s 宽限的计时起点，source 用于事后区分请求来源；
# 本工具只表达"请求取消"，绝不强杀执行进程。
_CANCEL_GRACE_NOTE = ("请求落盘 15s 宽限后，若执行进程已退出仍无回执，后续 "
                      "guanjia_result / guanjia_status 会自动按 E_CANCEL_UNCONFIRMED 收口；"
                      "若进程仍存活/无法探活，后续查询显示非终态 cancel_requested_alive。"
                      "本工具不强杀执行进程，也不伪造取消终态。")


def _cancel_request(run_id: str) -> dict:
    return {"runId": run_id, "requestedAt": routes._now_iso(), "source": "guanjia_stop"}


def _record_cancel_request(run_dir: Path, run_id: str) -> dict:
    """幂等落取消请求：重复 stop 不得刷新 requestedAt 把 15s 宽限无限延后。"""
    path = run_dir / "cancel-request.json"
    existing = _read_result_record(path, "CANCEL_REQUEST")
    if isinstance(existing, dict) and existing.get("requestedAt"):
        return existing
    request = _cancel_request(run_id)
    routes.write_json(path, request)
    return request


_STOP_WAIT_DEFAULT_SECONDS = 10
_STOP_WAIT_MAX_SECONDS = 25
_STOP_POLL_SECONDS = 0.1


def _stop_wait_seconds(args: dict) -> int:
    value = args.get("waitSeconds")
    if type(value) is not int:
        return _STOP_WAIT_DEFAULT_SECONDS
    return max(0, min(_STOP_WAIT_MAX_SECONDS, value))


def _settlement_state(receipt: dict) -> str | None:
    """生效终态（completed/failed/cancelled/not_sent）：优先复用
    dispatch_contract.settlement_state（单一事实源）；该函数未部署时就地按同一
    词表判定，防止停止与查询两处对"已定态"的理解漂移。"""
    settled = getattr(dispatch_contract, "settlement_state", None)
    if callable(settled):
        return settled(receipt)
    state = receipt.get("dispatchState")
    if receipt.get("accepted") is True or state in dispatch_contract.TERMINAL_DISPATCH_STATES:
        return state if state in dispatch_contract.TERMINAL_DISPATCH_STATES else dispatch_contract.COMPLETED
    if state == dispatch_contract.NOT_SENT and receipt.get("requestAccepted") is not True:
        return dispatch_contract.NOT_SENT
    return None


def _stop_receipt(run_dir: Path) -> dict | None:
    """当前生效回执（receipt.json 优先、chain-result 嵌套 receipt 兜底；chain
    只有错误时按 needs_review 如实标注，不推测终态）。"""
    receipt = _read_result_record(run_dir / "receipt.json", "RECEIPT")
    if receipt is None:
        chain = _read_result_record(run_dir / "chain-result.json", "CHAIN_RESULT")
        if chain is not None:
            receipt = chain.get("receipt") or {
                "error": chain.get("error"),
                "needs_review": True,
            }
    return receipt


def _stop_terminal_response(run_id: str, receipt: dict, *, status: str | None = None) -> dict:
    unknown = receipt.get("dispatchState") == "unknown" or receipt.get("needs_review") is True
    summary = {key: receipt[key] for key in ("ok", "accepted", "error", "error_code", "needs_review")
               if key in receipt}
    out = {"runId": run_id, "stoppable": False,
           "reason": "execution_unknown" if unknown else "already_finished",
           "receipt_summary": summary}
    if status:
        out["status"] = status
    return out


def _await_cancel(run_dir: Path, run_id: str, wait_s: int, *, note: str) -> dict:
    """取消请求落盘后的收口等待：wait_s 内轮询真实回执；仍无终态就把收口交给
    recovery.repair_cancelled_terminal（请求+宽限+进程确死三证据）。补不齐只
    回报 cancel_requested——本工具只提交请求，绝不伪造取消终态。"""
    deadline = time.monotonic() + wait_s
    while True:
        receipt = _stop_receipt(run_dir)
        if receipt is not None and _settlement_state(receipt) is not None:
            status = ("cancelled" if receipt.get("dispatchState") == dispatch_contract.CANCELLED
                      else "terminal")
            return _stop_terminal_response(run_id, receipt, status=status)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(_STOP_POLL_SECONDS, remaining))
    repair = recovery.repair_cancelled_terminal(run_dir, run_id)
    if repair.get("state") == "repaired":
        receipt = _stop_receipt(run_dir) or {"dispatchState": dispatch_contract.CANCELLED}
        return _stop_terminal_response(run_id, receipt, status="cancelled")
    return {"runId": run_id, "stoppable": True, "status": "cancel_requested",
            "waitSeconds": wait_s, "cancelRepair": repair.get("state"),
            "note": "%s：%d 秒内未见终态回执。" % (note, wait_s) + _CANCEL_GRACE_NOTE}


def _queue_pending_entry(run_id: str) -> dict | None:
    """统一队列 pendingQueue 成员查询（只读公共 API）：命中返回该条目，否则
    None。成员即"已受理、未发车"——发车即移出 pendingQueue 进 activeSlots，
    终态路径均先移除条目，故成员关系不与已发车/已终态重叠。状态文件损坏按
    队列侧契约 fail-fast 上抛（与 admit 同一口径），绝不静默降级成"未排队"。"""
    overview = dispatch_queue.queue_overview()
    for entry in overview.get("pendingQueue") or []:
        if isinstance(entry, dict) and entry.get("runId") == run_id:
            return entry
    return None


def _tool_stop(args: dict) -> dict:
    """排队中（未发车）任务直接回收统一队列条目；已发车 run 只有终态回执可确认
    结束，unknown/非终态回执允许请求取消并等待收口。"""
    import mcp_server as srv
    root, run_id, bad = srv._located_run(args, stoppable=False)
    if bad is not None:
        return bad
    run_dir = root / run_id
    wait_s = _stop_wait_seconds(args)
  # 终态判定复用 recovery 单一裁决（与 status/result 同口径），本入口不再
  # 各自拼 settlement_state；unknown 回执仍非终态，允许请求取消。
    verdict = recovery.terminal_verdict(run_dir, run_id=run_id)
    if verdict.get("terminal"):
        return _stop_terminal_response(run_id, _stop_receipt(run_dir) or {})
  # 排队中（统一队列已受理、未发车）：不走执行进程取消通路，直接回收队列
  # 条目——此前排队任务对用户不可停止，只能等出槽或 runner 自灭。
    if _queue_pending_entry(run_id) is not None:
      # 取消请求先落盘：存活的排队 runner 下个轮询（≤2s）按取消退出并落
      # E_CANCELLED_BEFORE_SEND 回执，不会触发"absent 自愈重新入队"。
        _record_cancel_request(run_dir, run_id)
        if dispatch_queue.cancel(run_id).get("removed"):
            return {"runId": run_id, "cancelled": True, "fromQueue": True,
                    "note": ("已取消统一队列中的排队任务，未发送任何执行者；"
                             "若排队 runner 仍在运行，它会随即退出并落取消回执")}
      # removed=False：条目恰在检测后被回收（排队 runner 已自行取消退出），
      # 继续走既有回执收口，不伪造队列取消结果。
    receipt = _stop_receipt(run_dir)
    if receipt is not None:
      # unknown/非终态回执不是"已结束"：run 可能仍在执行且永远不会自写终态，
      # 允许请求取消；是否真取消由执行者回执或三证据收口决定。
        _record_cancel_request(run_dir, run_id)
        return _await_cancel(run_dir, run_id, wait_s, note="已请求停止")
    order = managed_cli.read(run_dir / "order.json")
    if order.get("managedSession"):
        _record_cancel_request(run_dir, run_id)
        return _await_cancel(run_dir, run_id, wait_s,
                             note="已请求原生停止（已生成内容保留）")
  # 网页执行者取消通路：按适配器能力如实应答——实现
  # cancel_generation 的站点（capability.cancellable）落盘 cancel-request.json
  # （与 managed 同一协议），观察循环点击站点停止按钮，回执按 interrupted
  # 落账；未实现的站点如实 stoppable:false，任务继续至自然终态，
  # 不承诺无法兑现的取消。
    if str(order.get("backend") or "").endswith("_web"):
        site = str(order.get("backend") or "")[:-len("_web")]
        adapter_cls = SITE_ADAPTERS.get(site)
        cap = getattr(adapter_cls, "upload_capability", None)
  # capability 是字典，判定必须用 dict.get：getattr 取不到字典键，
  # 会永远落到默认 False，把可取消站点误判为不支持取消。
        cancellable = bool(cap.get("cancellable")) if isinstance(cap, dict) else False
        if cancellable:
            _record_cancel_request(run_dir, run_id)
            return _await_cancel(run_dir, run_id, wait_s,
                                 note="已请求取消（已生成内容保留）")
        return {"runId": run_id, "stoppable": False, "reason": "cancel_unsupported",
                "advice": ("该站点适配器暂未实现取消通路；任务将继续至自然终态，"
                           "回执按实际结果落账（不会被误标为取消）。"
                           "怀疑执行者失联时用 guanjia_observe_lost 核实进程证据，"
                           "并按产物/mtime 评估实际进展；本工具不强杀执行进程。")}
    return {
        "runId": run_id, "stoppable": False, "reason": "execution_cancel_unavailable",
        "advice": ("本工具不提供强杀：请等待终止回执或用 guanjia_status 观察；"
                   "怀疑执行者失联时用 guanjia_observe_lost 核实进程证据"
                   "（runner.pid 的 pid 已死 + 目录 mtime 冻结双证据），并按产物/mtime 评估实际进展。"),
    }


def _tool_steer(args: dict) -> dict:
    """Queue an instruction for the active turn, leaving delivery to its CLI adapter."""
    import mcp_server as srv
  # 错误优先级：runId 格式 → instruction 合法性 → 归属校验，
  # 不套用 _located_run（其会把归属校验提前到 instruction 之前）。
    run_id = str(srv._require(args, "runId"))
    if not srv.RUN_ID_RE.fullmatch(run_id):
        return srv._bad_run_id(run_id, accepted=False)
    instruction = args.get("instruction")
  # 纠偏指令经 steer-request 文件 + 会话流完整传递，无 OS 硬限制：只校验类型与非空。
    if not isinstance(instruction, str) or not instruction.strip():
        return {"runId": run_id, "accepted": False, "error": "E_BAD_INSTRUCTION",
                "detail": "instruction 必须为非空文本", "isError": True}
    root = srv._runs_root()
    run_id = srv._require_run_scope(root, run_id, args)
    recorded = managed_cli.read(root / run_id / "order.json")
  # 纠偏是"已有 run"操作：runId 即能力。owner 跨轮会变，身份门统一用 order
  # 记录的 owner（显式传错只提示，不让本人历史轮次因 owner 变化而无法纠偏）。
    claim = {**args, "ownerSessionId": recorded.get("ownerSessionId") or args.get("ownerSessionId")}
    try:
        order = managed_cli.verify_steer_identity(root, run_id, claim)
    except (TypeError, ValueError) as exc:
        raise _ToolError(str(exc), "纠偏校验未通过：请确认 run 仍在途，且 runId/归属会话与派工回执一致") from exc
    owner_mismatch = srv._owner_mismatch(recorded, args)
    adapter = get_backend(order.get("backend"))
    if not adapter.steer_supported:
        return {"runId": run_id, "accepted": False, "steerSupported": False,
                "backend": order.get("backend"), "error": "E_STEER_UNSUPPORTED",
                "detail": ("该执行者不支持运行中纠偏。如确需改变方向，请用 "
                           "guanjia_stop 停止，确认终态回执后另行派工。"),
                "isError": True}
    steer = managed_cli.open_steer(root, run_id, instruction.strip(), order["turnId"])
    return {
        "runId": run_id, "accepted": True, "steerSupported": True, "status": "steer_submitted",
        **{key: steer[key] for key in ("steerId", "seq", "turnId", "nextTurnId")},
        **({"ownerMismatch": owner_mismatch} if owner_mismatch else {}),
    }