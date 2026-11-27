# -*- coding: utf-8 -*-
"""MCP 工具职责模块：结果查询与观察确认。

工具：guanjia_status / guanjia_result / guanjia_wait / guanjia_children /
guanjia_events / guanjia_monitor / guanjia_observe_lost / guanjia_ack。
内聚职责：只读状态呈现 + 观察/确认入口（含网页 UNKNOWN run 的恢复对账触发）。

共享助手（会话归属/run 定位/允许根等）在 mcp_server；本模块在调用时
`import mcp_server as srv` 晚绑定——无循环导入，且对 mcp_server 属性的
测试补丁（mock.patch.object）对本模块可见。状态分桶的单一权威是
butler_lib.orchestrator.task_buckets（与编排器 summary 共用，防两套判定漂移）。
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import routes
from butler_lib import (catalog, dispatch_contract, managed_cli, monitor,
                        observation, orchestrator, parent_chain, recovery,
                        result_view, runs_gc, runtime_config, session_access)
from butler_lib.backends import display_name as _display_name
from butler_lib.dispatch_contract import (
    NATIVE_UNVERIFIED_CODES as _NATIVE_UNVERIFIED_CODES,
    TERMINAL_DISPATCH_STATES as _TERMINAL_DISPATCH_STATES)
from butler_lib.storage import RESERVED_RUNS_NAMES as _INFLIGHT_RESERVED_DIRS
from butler_lib.storage import STATE_FILENAME, read_journal as _read_journal, write_json
from butler_lib.tool_errors import ToolError as _ToolError
from mcp_tools_workflow import _workflow_index_read

# 本模块（被 mcp_server 启动期导入）导入完成的墙钟时刻，作为 MCP 进程启动时间的
# 近似：mcp_server 无既有进程启动时间戳变量，且进程启动到本模块导入只隔其模块体
# 执行（亚秒级），用于诊断"改了代码没生效"（常驻进程持旧模块）足够。不回推
# time.process_time（起始点不可靠）。
_MODULE_STARTED_AT = time.time()

RELATED_RUN_IDS_CAP = 50  # events full 档 related_run_ids 上限（无调度决策需要 200 个历史 id），超出只回最新 50 个，总数见 relatedRunCount


# ---------------------------------------------------------------------------
# codeStale：runtimeVersion/processStartedAt 之外补"改了源码没改版本号"的漂移
# 闭环。模块导入时（= MCP 进程启动期，mcp_server 末尾统一导入工具模块）对插件
# runtime 源码树（mcp/*.py、guanjia/**/*.py、*.ps1，排除 __pycache__/runs）做
# 一次 {相对路径: mtime} 基线快照；_tool_status 每次按同一口径重算当前快照
# （含新增文件），任一 mtime 变化/新增/删除 → codeStale=true，codeFilesChanged
# 给改动计数（0 或 N）。成本：源码树几百个文件，遍历远低于在飞视图扫描，不做
# 增量失效缓存。
# ---------------------------------------------------------------------------
_CODE_ROOT = Path(__file__).resolve().parents[1]  # runtime/（mcp/ 与 guanjia/ 的共同父目录）
_CODE_SCAN_DIRS = ("mcp", "guanjia")
_CODE_SCAN_SUFFIXES = (".py", ".ps1")


def _snapshot_code_mtimes() -> dict:
    snapshot = {}
    for name in _CODE_SCAN_DIRS:
        for dirpath, dirnames, filenames in os.walk(_CODE_ROOT / name):
            dirnames[:] = [d for d in dirnames if d != "__pycache__" and d != "runs"]
            # runs 是数据目录（repo_fallback 布局下位于 guanjia/ 下）：会话 home
            # 携带成千上万缓存文件，其 .py/.ps1 增删会把 codeStale 永久打成 true，
            # 全量 walk 也随 run 积压线性变慢；源码快照只看代码，不看数据。
            for filename in filenames:
                if not filename.endswith(_CODE_SCAN_SUFFIXES):
                    continue
                try:
                    mtime = (Path(dirpath) / filename).stat().st_mtime
                except OSError:
                    continue  # 单文件 stat 失败不进快照，对照口径两侧一致
                snapshot[str(Path(dirpath, filename).relative_to(_CODE_ROOT))
                         .replace("\\", "/")] = mtime
    return snapshot


_CODE_MTIME_BASELINE = _snapshot_code_mtimes()


def _code_staleness() -> tuple:
    """(codeStale, codeFilesChanged)：当前 mtime 快照对照导入期基线。
    mtime 变化、新增、被删文件都计入改动；基线为空（目录不可读）时两侧同为
    空 → false，不误报。"""
    current = _snapshot_code_mtimes()
    changed = sum(1 for rel, mtime in current.items()
                  if _CODE_MTIME_BASELINE.get(rel) != mtime)
    changed += sum(1 for rel in _CODE_MTIME_BASELINE if rel not in current)
    return bool(changed), changed


def _runtime_version(srv) -> str | None:
  # 复用 mcp_server 的清单版本单一来源（SERVER_INFO ← _server_version()，读
  # .qoder-plugin/plugin.json，GUANJIA_PLUGIN_VERSION 可覆盖）；取不到如实 None。
    info = getattr(srv, "SERVER_INFO", None)
    version = info.get("version") if isinstance(info, dict) else None
    return version if isinstance(version, str) and version else None


def _process_started_at() -> str | None:
    try:
        return datetime.fromtimestamp(_MODULE_STARTED_AT).astimezone().isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


def _orch_summary(cwd: Path) -> dict:
    """orchestrator-state 摘要（分桶复用 orchestrator.task_buckets 单一权威，只读）；
    文件损坏 → needs_review，不炸。"""
    sf = cwd / STATE_FILENAME
    if not sf.is_file():
        return {"present": False, "state": "not_configured"}
    try:
        state = json.loads(sf.read_text(encoding="utf-8"))
        tasks = state["tasks"]
        if not isinstance(tasks, dict):
            raise ValueError("tasks 不是 dict")
    except Exception as exc:
        return {"present": True, "needs_review": True, "error": "E_BAD_STATE: %s" % exc}

    buckets = orchestrator.task_buckets(tasks)
    in_flight = sorted(t for t, x in tasks.items()
                       if isinstance(x, dict) and x.get("status") in ("dispatched", "submitted"))
    return {
        "present": True,
        "schema": state.get("schema"),
        "taskCount": len(tasks),
        "original_request": state.get("original_request", ""),
        "plan_revision": state.get("plan_revision"),
        "updated_at": state.get("updated_at"),
        "verified": buckets["verified"],
        "failed": buckets["failed"],
        "blocked": buckets["blocked"],
        "not_started": buckets["not_started"],
        "in_flight": in_flight,
        "escalate": buckets["escalate"],
    }


# 默认档执行者行只留能驱动派工/排障动作的字段；逐账号 quota/models/limits、
# managedEfforts、wired/candidateModel/accountSelection 等面板遥测留 full。
_COMPACT_BACKEND_KEYS = ("name", "installed", "dispatchable", "managedSession",
                         "replyOnlyExecutor", "steerSupported", "defaultModel",
                         "sessionPermitted")
_JOURNAL_BRIEF_KEYS = ("requestId", "backend", "runId", "recorded_at",
                       "goalSummary", "goalChars", "cwd", "ownerSessionId")
JOURNAL_RECENT = 10  # 取消收口与 full 档共用的最近 journal 深度
JOURNAL_BRIEF_LIMIT = 5  # 默认档只回最近 5 条

# 在飞视图：runs 根下非 run 目录（保留名单单一事实源=storage.RESERVED_RUNS_NAMES）；
# 在飞回执态（终态词表单一事实源=dispatch_contract，not_sent/unknown 属"非终态在飞"）
_INFLIGHT_ITEM_LIMIT = 50


def _inflight_view(runs_root: Path) -> dict:
    """在飞视图（status 专用）：扫 runs 读 order.json + 生效回执，复用
    observation.in_flight_verdict 单一判定——settled（含 unknown+facts failed）
    /死 runner/僵尸不再计入 count（水位）。items 保留候选 run 并附
    inFlight/reason/evidenceGrade 供核对为何不计；count 为真实在飞数，
    slotCount/pendingCount 按证据分级区分真正占槽与待确认历史记录。条目按
    ageMinutes 降序（最老优先），上限 50 条；stalled 复用 observation 单一权威判定，
    只为列出的 ≤50 条计算（全量计算会把心跳读盘放大到每个 run）。order
    缺失的孤儿目录不进视图（无法归因 backend，展示无意义）。"""
    now = time.time()
    try:
        children = sorted(runs_root.iterdir())
    except OSError:
        return {"count": 0, "slotCount": 0, "pendingCount": 0, "items": []}

    def _age_min(child: Path) -> int:
        try:
            return max(0, int((now - child.stat().st_mtime) // 60))
        except OSError:
            return 0

    found = []
    for child in children:
        if not child.is_dir() or child.name in _INFLIGHT_RESERVED_DIRS:
            continue
        try:
            receipt = managed_cli.read(child / "receipt.json")
  # chain-result 是全量大文件（含回复正文），只在不缺 receipt 时才需要读：
  # 生效回执=receipt 优先、chain.receipt 兜底，receipt 在案的 run 不读 chain，
  # 否则大文件读会把扫描拖到秒级以上。
            chain_receipt = {}
            if not receipt and (child / "chain-result.json").is_file():
                chain_receipt = (managed_cli.read(child / "chain-result.json")
                                 or {}).get("receipt") or {}
            native = receipt or chain_receipt
            if native:
                state = native.get("dispatchState")
                if state in _TERMINAL_DISPATCH_STATES or native.get("accepted") is True:
                    continue  # 原始终态回执在案：不必进入判定
            elif (child / "chain-result.json").is_file():
                continue  # 仅遗留 chain（无 receipt 字段）：旧终账，不在飞
            order = managed_cli.read(child / "order.json")
        except OSError:
            continue
        if not order:
            continue
        verdict = observation.in_flight_verdict(child, order, native or None, now=now)
        found.append((child, order, _age_min(child), verdict))
    found.sort(key=lambda row: row[2], reverse=True)
    items = []
    for child, order, age_min, verdict in found[:_INFLIGHT_ITEM_LIMIT]:
        try:
            obs = observation.snapshot(child, order, chain_present=False, result_ready=False)
            stalled = bool(obs.get("stalled"))
        except Exception:
            stalled = False  # 单条观察失败不炸视图（fail-fast 到条目级）
        item = {"runId": child.name, "backend": order.get("backend"),
                "account": verdict.get("account") or order.get("account")
                           or order.get("managedAccount"),
                "ageMinutes": age_min, "stalled": stalled,
                "inFlight": bool(verdict.get("inFlight")),
                "evidenceGrade": verdict.get("grade") or "pending"}
        if verdict.get("reason"):
            item["reason"] = verdict["reason"]
        items.append(item)
  # 无 cwd 时也能区分"真正占槽"与"待确认历史记录"：两者都计入 count，
  # 但证据分级不同，面板可据此提示后者先核实而非当作真实在飞水位。
    in_flight = [row[3] for row in found if row[3].get("inFlight")]
    return {
        "count": len(in_flight),
        "slotCount": sum(1 for v in in_flight if v.get("grade") == "slot"),
        "pendingCount": sum(1 for v in in_flight if v.get("grade") == "pending"),
        "items": items,
    }


def _compact_backend(row: dict) -> dict:
    out = {key: row[key] for key in _COMPACT_BACKEND_KEYS if key in row}
    readiness = row.get("readiness") or {}
    out["readiness"] = {key: readiness[key]
                        for key in ("state", "reason", "userAction", "tier")
                        if readiness.get(key) is not None}
    cdp = row.get("cdp")
    if isinstance(cdp, dict):
        out["cdp"] = {key: cdp[key] for key in ("tier", "reason", "userAction")
                      if cdp.get(key) is not None}
    accounts = row.get("accounts")
    cooling = row.get("coolingUntil")
    count = len(accounts) if isinstance(accounts, list) else None
    if count is not None or cooling:
        out["accountsSummary"] = {"count": count, "coolingUntil": cooling}
    if row.get("accountLedgerError"):
  # 账本错误会让 dispatchable 假阴，必须随默认档如实上报
        out["accountLedgerError"] = row["accountLedgerError"]
    return out


def _goal_brief(entry: dict, runs_root: Path):
    """journal 条目的目标摘要/长度：新记录自带（派工落账）；旧记录按 order.json
    的 goal 折叠补齐，面板才看得到"这轮在做什么"（只读，不改账）。"""
    summary = entry.get("goalSummary")
    if isinstance(summary, str) and summary.strip():
        return summary, entry.get("goalChars")
    run_id = entry.get("runId")
    if not isinstance(run_id, str) or not run_id:
        return None, None
    goal = managed_cli.read(Path(runs_root) / run_id / "order.json").get("goal")
    if not isinstance(goal, str) or not goal.strip():
        return None, None
    return " ".join(goal.split())[:160], len(goal)


def _journal_brief(entry: dict, runs_root: Path) -> dict:
    brief = {key: entry[key] for key in _JOURNAL_BRIEF_KEYS if key in entry}
    goal_summary, goal_chars = _goal_brief(entry, runs_root)
    if goal_summary:
        brief["goalSummary"] = goal_summary
    if goal_chars is not None:
        brief["goalChars"] = goal_chars
    return brief


def _compact_orchestrator(value: dict) -> dict:
    out = {"present": bool(value.get("present"))}
    if value.get("taskCount") is not None:
        out["taskCount"] = value["taskCount"]
    if value.get("state"):
        out["state"] = value["state"]
  # 状态文件损坏必须显式上报，不能因精简把 needs_review 藏掉
    if value.get("needs_review"):
        out["needs_review"] = True
    if value.get("error"):
        out["error"] = value["error"]
    return out


def _compact_reconcile(value: dict) -> dict:
  # recovery.reconcile 的返回值只有分桶（无 present 键）：缺键=已执行，按 present
  # 处理；显式 present=False 才是没配置编排状态。
    if value.get("present") is False:
        return {"present": False, "state": value.get("state")}
    if value.get("error"):
  # E_NO_STATE 就是"没有状态文件"，不能把 present 说成 True
        return {"present": value["error"] != "E_NO_STATE", "state": value["error"]}
    unknown = sum(len(value.get(key) or []) for key in
                  ("unknown_missing_receipt", "unknown_no_journal"))
    out = {"present": True, "state": "needs_review" if unknown else "settled"}
    if unknown:
        out["unknown"] = unknown
    return out


def _status_brief(srv, cwd_raw, ready_rows, default_selection, next_action,
                  inflight_view, orchestrator_view) -> dict:
    """brief 档：一屏读完的要点。只组装版本/就绪名单/默认选择/在飞计数与一句
    结论；journal、reconcile、codeStale、执行者全量行等重型视图不组装。"""
    version = _runtime_version(srv)
    ready = [row["name"] for row in ready_rows]
    default = {key: default_selection[key] for key in ("backend", "model")
               if default_selection.get(key)}
    counts = {key: inflight_view[key] for key in ("count", "slotCount", "pendingCount")}
    parts = []
    if version:
        parts.append("管家 %s" % version)
    parts.append("可用 %s" % ("、".join(_display_name(name) for name in ready) or "无"))
    default_backend = default.get("backend")
    parts.append("默认 %s" % (_display_name(default_backend) if default_backend else "未设置"))
    parts.append("在飞 %d（占槽 %d，待确认 %d）"
                 % (counts["count"], counts["slotCount"], counts["pendingCount"]))
    out = {"detail": "brief", "cwd": cwd_raw or None,
           "runtimeVersion": version, "ready": ready,
           "defaultSelection": default, "inflight": counts,
           "headline": " · ".join(parts)}
    if next_action:
        out["nextAction"] = next_action
  # 工作流状态目录：只压缩成计数与待复核标记，任务轨迹/原请求留 summary/full
    if orchestrator_view.get("present"):
        workflow = {}
        if "taskCount" in orchestrator_view:
            workflow["taskCount"] = orchestrator_view["taskCount"]
            for key in ("verified", "failed", "blocked", "not_started", "escalate"):
                workflow[key] = len(orchestrator_view.get(key) or [])
        if orchestrator_view.get("needs_review"):
            workflow["needs_review"] = True
        if orchestrator_view.get("error"):
            workflow["error"] = orchestrator_view["error"]
        out["workflow"] = workflow
    return out


def _auto_gc_report(runs_root: Path) -> dict | None:
    """尾部自动 GC（每小时最多一次）：异常只打 stderr，绝不拖垮查询；调用方
    决定是否把报告附进回执（brief 只需触发，不展示）。"""
    try:
        report = runs_gc.maybe_auto_collect(runs_root)
    except Exception as exc:
        print("guanjia: runs gc failed: %r" % exc, file=sys.stderr)
        return None
    if report is None:
        return None
    return {k: report.get(k) for k in ("dryRun", "examined", "removed", "removedSessions",
                                       "kept", "errors", "deferred")}


def _tool_status(args: dict) -> dict:
    import mcp_server as srv
    mode = str(args.get("detail") or "brief").strip().lower()
    full = mode == "full"
    brief = mode == "brief"
  # cwd 可省略：面板/排障常只想知道全局在飞与执行者状态，缺省以 runs 根为
  # 范围（journal/reconcile 这类工作区视图跳过），绝不因此报 E_MISSING_PARAM。
    cwd_raw = str(args.get("cwd") or "").strip()
    cwd = Path(cwd_raw) if cwd_raw else None
    if cwd is not None and not cwd.is_dir():
        return {"cwd": cwd_raw, "error": "E_CWD_MISSING",
                "detail": "cwd 指向的目录不存在（与派工口径同一错误码）。请让用户选择一个真实存在的工作区（绝对路径）。",
                "isError": True}
    runs_root = srv._runs_root()
    scope = srv._session_scope(args)
    own_state = cwd is not None and srv._workflow_scope_matches(cwd, scope)
    journal = []
  # 最近派工是"工作区"视图：按 cwd 归属展示，不再用 owner 过滤——owner 跨轮
  # 会变，按 owner 过滤会让本人上一轮刚派的 run 从面板消失。旧记录无 cwd 时
  # 才回退归属判定。无 cwd 时该视图整体跳过（范围见 cwd:null/scope）。
    if cwd is not None and not brief:
        for entry in reversed(_read_journal(runs_root)):
            entry_cwd = entry.get("cwd")
            if isinstance(entry_cwd, str) and entry_cwd.strip():
                if srv._norm(entry_cwd) != srv._norm(cwd_raw):
                    continue
            elif not srv._run_visible(runs_root, entry.get("runId"), scope):
                continue
            journal.append(entry)
            if len(journal) == JOURNAL_RECENT:
                break
  # 终态补账收敛到唯一入口（recovery.maybe_settle_runs）：按小时节流的广域扫，
  # 只在有据且需要时补写；取消收口不再依赖是否查到工作区 journal，也不再每次
  # status 都全树 reap。异常吞掉只打 stderr，绝不拖垮查询。
    settle_report = None
    try:
        settle_report = recovery.maybe_settle_runs(runs_root)
        if settle_report and (settle_report.get("reaped")
                              or settle_report.get("cancel_repaired")
                              or settle_report.get("dead_runner_repaired")):
            print("guanjia: settle runs: %s" % json.dumps(
                {k: settle_report[k] for k in
                 ("examined", "cancel_repaired", "dead_runner_repaired", "reaped")},
                ensure_ascii=False), file=sys.stderr)
    except Exception as exc:
        print("guanjia: settle runs failed: %r" % exc, file=sys.stderr)
    backends = []
    for name in sorted(routes.BACKENDS):
        denial = session_access.denial(name)
        row = {"name": name, **routes.backend_status(name),
               "sessionPermitted": denial is None}
        row["readiness"] = routes.backend_readiness(name, row, session_denial=denial)
        if row.get("replyOnlyExecutor"):
  # cdp 与 readiness 同源：复用 readiness 的浏览器档位结论（backend_readiness
  # 按 latest_web_tier 取最新真实回执定档），避免两套判定漂移。会话未授权时
  # readiness 无浏览器档位 → 回落本机 cdp 探测。
            rd = row["readiness"]
            if rd.get("tier"):
                cdp = {"tier": rd["tier"], "reason": rd["reason"], "userAction": rd["userAction"]}
                if rd["tier"] in (routes.CDP_READY, routes.CDP_BLOCKED):
                    cdp["evidence"] = "latest_dispatch_receipt"
                row["cdp"] = cdp
            else:
                row["cdp"] = routes.cdp_readiness(bool(row.get("installed")), row.get("accounts") or [])
        backends.append(row)
    ready_rows = [r for r in backends if r["readiness"]["state"] == "ready"]
    pending_rows = [r for r in backends if r["readiness"]["state"] in ("blocked", "unverified")]
    session_allowed = srv._session_allowed()
    default_selection = catalog.read_selection() or {}
    default_backend = str(default_selection.get("backend") or "") or None
  # 下一步优先默认执行者：它待处理时给它的 userAction，而非全局第一个
  # pending；无默认或默认不在待处理列表才回落现状。
    default_row = (next((r for r in pending_rows if r["name"] == default_backend), None)
                   if default_backend else None)
    action_row = default_row or (pending_rows[0] if pending_rows else None)
    next_action = action_row["readiness"]["userAction"] if action_row else None
    if isinstance(session_allowed, list) and not session_allowed:
  # 全局允许清单显式为空 = 已限制为不允许任何执行者（全局授权口径）
        summary = {"usable": False,
                   "headline": "执行者已限制为不允许任何执行者",
                   "nextAction": "打开管家设置，勾选允许的执行者后再派工"}
    elif ready_rows:
        headline = "%d 个执行者可直接派工" % len(ready_rows)
        if pending_rows:
            headline += "，%d 个待处理" % len(pending_rows)
        summary = {"usable": True, "headline": headline,
                   "defaultExecutor": default_backend,
                   "nextAction": next_action}
    else:
        summary = {"usable": False, "headline": "暂无可直接派工的执行者",
                   "nextAction": (next_action if pending_rows
                                  else "打开 guanjia_model_picker 完成执行者与账号配置")}
    orchestrator_view = _orch_summary(cwd) if own_state else {"present": False}
    if brief:
        _auto_gc_report(runs_root)
        return _status_brief(srv, cwd_raw, ready_rows, default_selection,
                             summary.get("nextAction"), _inflight_view(runs_root),
                             orchestrator_view)
    reconcile_view = (recovery.reconcile(
        cwd, runs_root, can_read_run=lambda rid: srv._run_visible(runs_root, rid, scope))
        if own_state else {"present": False, "state": "not_configured"})
    inflight_view = _inflight_view(runs_root)
    code_stale, code_changed = _code_staleness()  # 源码 mtime 相对进程启动基线的漂移
    out = {
        "summary": summary,
        "cwd": cwd_raw or None,
  # 无 cwd 时如实注明范围：在飞/执行者/GC 全局可用，journal/reconcile 等
  # 工作区视图已跳过（不拿空 cwd 冒充某个工作区）。
        **({"scope": "runs_root", "runsRoot": str(runs_root)} if cwd is None else {}),
        "dataDir": str(runtime_config.data_dir()),  # 诊断数据根分裂（MCP 与 hook 是否同根）
        "defaultSelection": default_selection,
        "sessionAllowed": session_allowed,  # 全局允许清单（None=未限制；复用 :351 的一次读取）
        **runtime_config.host_identity(),
        "runtime_source": srv.BOOTSTRAP_SOURCE,  # plugin_layout | repo_fallback
        "runtimeVersion": _runtime_version(srv),  # 插件清单版本（mcp_server.SERVER_INFO 同源）
        "processStartedAt": _process_started_at(),  # 诊断"改了代码没生效"（常驻进程持旧模块）
        "codeStale": code_stale,  # 源码 mtime 相对启动基线有变化/新增（改码未升版本/未重启）
        "codeFilesChanged": code_changed,
        "orchestrator": orchestrator_view,
        "recent_dispatch_journal": list(reversed(journal)),
        "reconcile": reconcile_view,
        "inflight": inflight_view,
  # 广域终态补账报告：节流窗口内未触发为 None；保留旧字段之外的新诊断键。
        "settle": settle_report,
        "backends": backends,
  # 首次使用：可用路线立即可派工；不可用给真实原因+用户唯一动作（不阻塞）。
  # 网页执行者 unverified 档：端口已连但收发能力未经真实派工
  # 验证，不冒充就绪（也不算 blocked：无需用户处理即可尝试派工）。
        "readiness": {
            "ready": [r["name"] for r in backends if r["readiness"]["state"] == "ready"],
            "unverified": [{"backend": r["name"], "reason": r["readiness"]["reason"],
                            "userAction": r["readiness"]["userAction"]}
                           for r in backends if r["readiness"]["state"] == "unverified"],
            "blocked": [{"backend": r["name"], "reason": r["readiness"]["reason"],
                         "userAction": r["readiness"]["userAction"]}
                        for r in backends if r["readiness"]["state"] == "blocked"],
        },
    }
    if not full:
  # summary 档只给要点：执行者行、journal 最近 5 条、对账/编排摘要；full 保留旧全量。
        out["backends"] = [_compact_backend(r) for r in backends]
        out["recent_dispatch_journal"] = [_journal_brief(e, runs_root)
                                          for e in reversed(journal[:JOURNAL_BRIEF_LIMIT])]
        out["orchestrator"] = _compact_orchestrator(orchestrator_view)
        out["reconcile"] = _compact_reconcile(reconcile_view)
  # cwd 下有 workflow 定位索引时只读附报（exists=orchestrator-state.json
  # 还在——续跑工具据此如实拒绝，status 不伪造可用性）；无索引/无 cwd 则省略。
    wf_items = _workflow_index_read(cwd) if cwd is not None else None
    if wf_items is not None:
        out["workflows"] = [
            {"workflowId": str(e.get("workflowId") or ""),
             "stateDir": str(e.get("stateDir") or ""),
             "exists": bool(str(e.get("stateDir") or "").strip())
                       and (Path(str(e.get("stateDir"))) / STATE_FILENAME).is_file()}
            for e in srv._visible_workflows(cwd, wf_items, scope)[:srv.WORKFLOW_INDEX_MAX]]
  # 尾部自动 GC（每小时最多一次，灰度先 dry_run 后真删）：触发时附带精简
  # 报告供面板留痕（brief 档只触发、不展示）。
    gc_report = _auto_gc_report(runs_root)
    if gc_report is not None:
        out["gc"] = gc_report
    return out


def _read_result_record(path: Path, kind: str) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("结果必须是 JSON 对象")
        return value
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        return {"needs_review": True, "error": f"E_BAD_{kind}: {exc}"}


PARTIAL_REPLY_FILENAME = "native-reply.txt"
PARTIAL_PREVIEW_CHARS = 2000


def _partial_reply_fields(run_dir: Path) -> dict:
    """C1 过程文本兜底：回执 reply 缺/空时读 native-reply.txt（缺失/损坏/非
    UTF-8 按无文本处理，绝不抛错）。给一段可直接阅读的预览 + 全文指针，
    主控不必先点文件才能判断"外部已经干过活"。"""
    path = Path(run_dir) / PARTIAL_REPLY_FILENAME
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    stripped = text.strip()
    chars = len(stripped)
    if chars <= 0:
        return {}
    try:
        age = int(max(0.0, time.time() - path.stat().st_mtime))
    except OSError:
        age = None
    preview = stripped[:PARTIAL_PREVIEW_CHARS]
    out = {"partialReply": True, "partialReplyChars": chars,
           "partialReplyPreview": preview + ("…" if chars > PARTIAL_PREVIEW_CHARS else ""),
           "partialReplyTruncated": chars > PARTIAL_PREVIEW_CHARS,
           "partialReplyFile": str(path)}
    if age is not None:
        out["partialReplyAgeSeconds"] = age
    return out


def _effective_reply(native: dict, chain: dict) -> str:
    for holder in (native, chain):
        reply = holder.get("reply") if isinstance(holder, dict) else None
        if isinstance(reply, str) and reply.strip():
            return reply
    return ""


PARTIAL_REPLY_ACTION = "已有过程文本，核对已有产物，勿整单重派。"


def _runner_info(run_dir: Path, order: dict, chain: dict | None, *, full: bool) -> dict:
    log_path = run_dir / "dispatch-runner.log"
  # 观察态判定单一权威在 observation.runner_state（与 observation 块/监视
  # 活性检查同源），本函数只补 full 诊断字段，不留第二份宽限窗判定。
  # chain 全文已由调用方放在顶层 chain_result，这里不再重复一份。
    state = observation.runner_state(run_dir, order, chain is not None)
    native_path = run_dir / "native-turn.json"
    native_turn = managed_cli.read(native_path) if order.get("managedSession") or full else {}
    info = {"state": state}
    if not full:
        return info
    info["orderFile"] = str(run_dir / "order.json")
    if native_turn:
        info["nativeTurn"] = native_turn
    if log_path.is_file():
        try:
            info["logTail"] = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-20:]
        except OSError as exc:
            info["logTail"] = [f"<log 读取失败: {exc!r}>"]
        info["runnerLog"] = str(log_path)
    return info


def _native_unverified_produced(native: dict, completion: dict,
                                runner_state: str | None) -> bool:
    """已产出但仅原生会话身份未核实的识别（纯只读分类，不改任何终态）。

    runner 已 finished（或 chain 在案）、原生回复完整且非空、项目已验证，
    回执只因原生身份未核实错误码落 dispatchState=unknown。无显式验收条件
    时不因 accept_order 的 pass=False 挡在门外——但显式声明了验收
    条件仍要求 pass is True。这不是"可能仍在执行"：按 awaiting_acceptance
    呈现并附未核实标记，避免主控把已交付的轮次整单重派。真正活着、失联、
    无回复一律不在此列。
    """
    if not isinstance(native, dict) or not isinstance(completion, dict):
        return False
    if completion.get("needs_review") or completion.get("error") in (
            "E_RUNNER_EXCEPTION", "E_RUNNER_BAD_CHAIN"):
        return False
    if runner_state is not None and runner_state != "finished":
        return False
    if runner_state is None and not completion:
        return False
    if dispatch_contract.dispatch_state(native) != dispatch_contract.UNKNOWN:
        return False
    codes = {native.get("error_code"), completion.get("error"),
             (completion.get("receipt") or {}).get("error_code")
             if isinstance(completion.get("receipt"), dict) else None}
    if not any(code in _NATIVE_UNVERIFIED_CODES for code in codes):
        return False
    reply = native.get("reply") or completion.get("reply")
    if not isinstance(reply, str) or not reply.strip():
        return False
    integrity = native.get("replyIntegrity") or completion.get("replyIntegrity")
    if not (native.get("replyComplete") is True
            or completion.get("replyComplete") is True
            or (completion.get("receipt") or {}).get("replyComplete") is True
            or integrity == "complete"):
        return False
  # 显式验收条件（checks 在案或 pass_basis=criteria_verified/artifact_scan）
  # 才要求 pass is True；reply_received_only/not_accepted 属无显式条件，不挡门。
    acceptance = completion.get("acceptance") or native.get("acceptance")
    if isinstance(acceptance, dict):
        basis = acceptance.get("pass_basis")
        if (basis in ("criteria_verified", "artifact_scan") or acceptance.get("checks")) \
                and acceptance.get("pass") is not True:
            return False
    verification = native.get("verification") or (completion.get("receipt") or {}).get("verification")
    if not (native.get("projectVerified") is True
            or (completion.get("receipt") or {}).get("projectVerified") is True
            or (isinstance(verification, dict) and verification.get("project") == "match")):
        return False
    return True


def _result_status(native: dict, completion: dict, *, awaiting_chain: bool,
                   runner_state: str | None) -> str:
    """MCP 结果状态判定（纯函数，可离线单测）：已产出但仅原生身份未核实 →
    awaiting_acceptance；unknown/needs_review/runner 异常/观察失联 →
    observation_unknown（等待超时与未知绝不改判 failed）；监视在案待验收 →
    awaiting_acceptance；cancelled → 对应终态；其余终态委托 derive_public_result
    单一权威——恢复后残留的旧 accepted=False
    不得把已完成的原生终态误判 failed。无原生回执的遗留 chain-only 记录保留旧语义。
    native=生效回执（receipt 优先、chain.receipt 兜底），completion=chain-result
    （或 {}），runner_state=runner 观察态（无 runner → None）。"""
    if _native_unverified_produced(native, completion, runner_state):
        return "awaiting_acceptance"
    dispatch_state = dispatch_contract.dispatch_state(native) if native else None
  # 站点终态失败（unknown + E_SITE_FAILED/E_EVIDENCE_INTEGRITY）不是观察失联，
  # 不得呈现"任务可能仍在执行"；交给权威派生判 failed。dispatch_state 是派生
  # 结论：unknown 回执的 facts.execution.status=failed 视为已定态，不再挂
  # observation_unknown 永等下去。
    if ((dispatch_state == dispatch_contract.UNKNOWN
         and not dispatch_contract.site_terminal_failure(native))
            or completion.get("needs_review")
            or completion.get("error") in ("E_RUNNER_EXCEPTION", "E_RUNNER_BAD_CHAIN")
            or runner_state == "observation_unknown"):
        return "observation_unknown"
    if awaiting_chain:
        return "awaiting_acceptance"
    if dispatch_state == dispatch_contract.CANCELLED:
        return "cancelled"
    if native:
        view = _public_view(native, completion, None)
        if view is not None:
            status = view.get("status")
            if status == dispatch_contract.COMPLETED:
                return "ok"
            if status == dispatch_contract.UNKNOWN:
                return "observation_unknown"
            if status in ("failed", dispatch_contract.NOT_SENT, dispatch_contract.CANCELLED):
                return "cancelled" if status == dispatch_contract.CANCELLED else "failed"
    if completion.get("accepted") is False or native.get("accepted") is False:
        return "failed"
    return "ok"


def _public_view(receipt: dict | None, chain: dict | None, order: dict | None) -> dict | None:
    """权威终态完整视图（Orchestrator.public_result 同源派生）。软依赖 
    derive_public_result——接口未就位/异常时返回 None，调用方回退已有字段，
    绝不另造终态判定，也不硬依赖 public_result。"""
    derive = getattr(orchestrator, "derive_public_result", None)
    if callable(derive):
        try:
            return derive(receipt or {}, chain or {}, order)
        except Exception:
            pass
    return None


def _public_facts(receipt: dict | None, chain: dict | None, order: dict | None) -> dict:
    """透传权威终态的 facts/configCompliant（三事实分离）。"""
    view = _public_view(receipt, chain, order)
    if view is not None:
        return {k: view[k] for k in ("facts", "configCompliant") if k in view}
    out = {}
    for src in (receipt, chain):
        if isinstance(src, dict):
            for key in ("facts", "configCompliant"):
                if key in src and key not in out:
                    out[key] = src[key]
    return out


# 失败说人话：哪个执行者/为什么/用户唯一动作。E_INTERNAL 等内部错误如实标明
# 是管家内部问题，不把排障丢给用户（绝不"请自查"）。未知错误只呈现首行人类
# 可读摘要（堆栈/底层输出不透传），下一步统一给"重试或切换已授权执行者"。
_FAILURE_ACTIONS = {
    "E_QUOTA_EXHAUSTED": ("额度已耗尽", "等待额度恢复，或改用其他已授权执行者，或打开管家设置刷新额度后重派"),
    "E_MODEL_COOLING": ("模型冷却中", "等待冷却结束，或改用其他已授权执行者"),
    "E_BACKEND_UNAVAILABLE": ("执行者不可用（未安装/未连接）", "安装并登录该执行者，或改用其他已授权执行者"),
    "E_SESSION_ACCESS_REQUIRED": ("当前对话尚未获准使用执行者", "打开管家设置，为当前对话勾选允许的执行者"),
    "E_SESSION_EXECUTOR_NOT_ALLOWED": ("当前对话未获准使用该执行者", "打开管家设置调整授权，或改用已授权执行者"),
    "E_CWD_OUTSIDE_ALLOWED_ROOTS": ("工作目录超出已授权范围", "请用户选择已授权工作区内的目录"),
    "E_PROMPT_TRANSPORT_LIMIT": ("Prompt 超出命令行长度上限（未发送、未裁剪）", "改用支持文件输入的执行者"),
    "E_ATTACHMENT_UNSUPPORTED": ("该站点不支持附件上传", "改用支持附件的站点或 CLI 执行者"),
    "E_ATTACHMENT_INLINE_LIMIT": ("附件超出网页执行者内联限额（未发送）", "按错误原因中的具体数值合并或精简材料后重派"),
    "E_ATTACHMENT_DROPPED": ("站点收到文件但始终未展示附件卡（未发送）", "确认文件类型为该站点可接受后重试，或改用 CLI 执行者"),
    "E_BROWSER_TIMEOUT": ("页面加载超时（未发送）", "重试一次；若持续失败，重启专用浏览器（CDP 9333）后再派"),
    "E_BROWSER_SESSION_CLOSED": ("浏览器会话已断开（未发送）", "重启专用浏览器（CDP 9333，用管家设置里的浏览器入口）后重试；必要时检查浏览器是否被关闭"),
    "E_SITE_BUSY": ("页面阻挡：站点正在生成", "等待当前生成结束后重试"),
    "E_SESSION_SETUP_TIMEOUT": ("执行者会话建立超时（未开始执行）", "稍后重试；并发大量派工时请降低并发或分批派工"),
    "E_BROWSER_BLOCKED": ("页面阻挡：未登录/弹窗/验证/页面未就绪", "在该浏览器登录对应站点或处理弹窗后重试"),
    "E_SITE_FAILED": ("站点明确报告本轮失败（终态，不会继续执行）", "重试一次；若持续失败请查看 run 目录日志或改用其他执行者"),
    "E_DELIVERY_UNCERTAIN": ("已确认发送，但结果未被本地观察证实（远端未取消）",
                             "继续查询同一 runId 或 guanjia_observe_lost 只读补证；不要重新派工"),
    "E_EVIDENCE_INTEGRITY": ("回复证据校验失败（内容与回执不符）", "重试一次；若持续出现请反馈 run 目录日志"),
    "E_RUN_STALLED": ("任务长时间无心跳且无进程证据，已按失联收口（unconfirmed）",
                      "如需继续请重派"),
}
_INTERNAL_CODES = {"E_INTERNAL", "E_TOOL_EXCEPTION", "E_BROWSER_INTERNAL",
                   "E_RUNNER_EXCEPTION", "E_RUNNER_BAD_CHAIN"}


def _failure_view(code, native_error) -> tuple:
    code = str(code or "")
    if code in _FAILURE_ACTIONS:
        return _FAILURE_ACTIONS[code]
    if code in _INTERNAL_CODES:
        return ("管家内部错误（非用户操作问题）",
                "重试一次；若仍失败，切换其他已授权执行者重派，并反馈 run 目录日志")
    text = native_error if isinstance(native_error, str) and native_error.strip() else code
    text = str(text or "").strip()
    first = text.splitlines()[0].strip() if text else ""
    if not first or first.startswith(("Traceback ", 'File "')):
        reason = "执行未通过验收"
    else:
        reason = first if len(first) <= 120 else first[:117] + "…"
    return (reason, "重试一次；若仍失败，切换其他已授权执行者重派")


def _headline(status: str, summary: dict, chain: dict | None, obs: dict | None = None,
              unverified: dict | None = None) -> str:
    """用户可见一句话：成功=做了什么/结果在哪/是否完成；失败=执行者/原因/唯一动作。
    不堆 runId/哈希/堆栈（完整证据在 receipt/chain_result，detail=full 可查）。"""
    backend = summary.get("backend") or "执行者"
    report = (chain or {}).get("one_line_report")
    if status == "ok":
        return report or f"{backend} 已完成任务，结果见本回执（reply/产物路径）。"
    if status == "cancelled":
  # 补写的取消终态没有原生回执：如实说明"按取消定态"，不冒充执行者已确认停止
        if summary.get("error") == recovery.E_CANCEL_UNCONFIRMED:
            return (f"{backend} 的停止请求已生效，但执行进程未写回执："
                    "按取消定态处理（已产出内容保留）。")
        return f"{backend} 的任务已取消。"
    if status == "observation_unknown":
  # 心跳静默证据在案时不得只说"可能仍在执行"：给静默时长与产物事实，
  # 引导核实/验收而非盲等或重派。无证据时保留原文案（不虚构时长）。
        age = (obs or {}).get("nativeTurnAgeSeconds")
        if isinstance(age, (int, float)) and age > observation.SILENCE_WORDING_SECONDS:
            text = f"{backend} 已 {age} 秒无原生进展，可能已中断"
            if (obs or {}).get("artifactsPresent"):
                text += "；已有产物落盘，可直接验收或补跑缺失部分"
            return text + "。继续查询同一 runId 或用 guanjia_observe_lost 核实，不要重新派工。"
        return f"{backend} 的执行终态未确认（任务可能仍在执行）：继续查询同一 runId，不要重新派工。"
    if status == "awaiting_acceptance":
        if unverified and unverified.get("nativeUnverified"):
            return (f"{backend} 产物已验收、回复完整，但原生执行身份未核实"
                    "（执行状态未确认）：不要重派，继续查询同一 runId 核对。")
        return f"{backend} 已执行，等待产物验收。"
    if status == "failed":
        reason, action = _failure_view(summary.get("error"), (chain or {}).get("error"))
        return f"{backend} 未完成：{reason}。下一步：{action}"
    return report or f"{backend}：{status}"


_PENDING_ACTION = ("继续查询同一 runId（guanjia_wait 或 guanjia_result）或等待完成通知；"
                   "run 已存在，不要重新派工。")


def _pending_status(run_dir: Path, runner_state: str | None,
                    cancel_info: dict | None = None) -> str:
    """无回执 run 的公开状态（纯观察，绝不臆断完成）：未起跑=queued，有日志且
    pid 证据可核=running，观察失联/执行进程已消失/无 pid 证据=observation_unknown。
    已请求停止时返回非终态 cancel_requested / cancel_requested_alive；只有进程
    确凿消失且无终态时 repair_cancelled_terminal 才负责写取消终态。"""
    if cancel_info is None:
        cancel_info = recovery.cancel_request_info(run_dir)
    if cancel_info:
        age = cancel_info.get("ageSeconds")
        if age is not None and age < recovery.CANCEL_GRACE_SECONDS:
            return "cancel_requested"
        if cancel_info.get("processAlive") is False and cancel_info.get("pid") is not None:
            return "observation_unknown"
        return "cancel_requested_alive"
    if runner_state == "observation_unknown":
        return "observation_unknown"
    if runner_state in (None, "not_started"):
        return "queued"
    pid, create_time = recovery._run_pid_identity(run_dir)
    if pid is None:
  # 没有 pid 就不能声称“正在执行”；这不等于判死，按未知继续查询/接管。
        return "observation_unknown"
  # quiet_minutes=0 只为取 pid_alive 证据；目录用 run_dir（小），不递归扫产物树
    if recovery.guard_frozen(
            run_dir, quiet_minutes=0, pid=pid,
            pid_create_time=create_time).get("pid_alive") is False:
        return "observation_unknown"
    return "running"


def _pending_headline(status: str, backend, obs: dict | None) -> str:
    backend = backend or "执行者"
    if status == "queued":
        return f"{backend} 已接单，执行尚未开始（尚无回执）。"
    if status == "running":
        return f"{backend} 正在执行，尚无回执。"
    if status == "cancel_requested":
        return f"{backend} 已收到停止请求（15 秒宽限内），等待执行者写回取消回执；不会强杀。"
    if status == "cancel_requested_alive":
        return (f"{backend} 的停止请求已过宽限，但执行进程仍存活或无法探活；"
                "这是非终态，插件不会伪造取消。")
    return _headline(status, {"backend": backend}, None, obs)


def _with_owner(out: dict, order: dict, owner_mismatch) -> dict:
    """附 run 记录的 owner；显式 owner 不一致只提示 ownerMismatch，绝不阻断查询
    （ownerSessionId 会跨轮变化，查询/停止按 runId 能力访问）。"""
    if order.get("ownerSessionId"):
        out["ownerSessionId"] = order["ownerSessionId"]
    if owner_mismatch:
        out["ownerMismatch"] = owner_mismatch
    return out


def _tool_result(args: dict, *, _web_reconcile: bool = True) -> dict:
    import mcp_server as srv
    raw = str(srv._require(args, "runId"))
    root = srv._runs_root()
  # runId 定位单一权威在 mcp_server：完整 id 与唯一前缀同一入口，不存在即
  # E_RUN_NOT_FOUND——绝不复用 scope mismatch 让主控误以为归属错误。
    run_id, order, bad = srv._resolve_run_id(root, raw)
    if bad is not None:
        return bad
    order = order or {}
    full = args.get("detail") == "full"
    run_dir = root / run_id
  # 读盘前先晋升迟到正常结果（幂等）：看门狗超时产物不是真实终态，
  # 合法 .normal 须在 guanjia_result/wait 中一致体现为正常完成。
    try:
        recovery.promote_late_normal(run_dir)
    except Exception as exc:
        print("guanjia: promote late normal %s failed: %r" % (run_id, exc), file=sys.stderr)
  # 读盘前先收口：取消/失联终态补账统一走 recovery.settle_runs（只收本 run、
  # 有据才补，绝不杀进程/发信号）；wait 轮询反复进这里也不做全树扫描。
    try:
        recovery.settle_runs(root, run_ids=[run_id])
    except Exception as exc:
        print("guanjia: settle run %s failed: %r" % (run_id, exc), file=sys.stderr)
    owner_mismatch = srv._owner_mismatch(order, args)
    try:
        scope = srv._session_scope(args)
    except _ToolError:
  # owner 只影响附属信息（父 run/工作流）可见性，按 runId 的查询本身绝不因
  # 归属省略或格式而失败。
        scope = None
    receipt = _read_result_record(run_dir / "receipt.json", "RECEIPT")
    if receipt and receipt.get("needs_review") is True and not receipt.get("dispatchState"):
        return _with_owner({"runId": run_id, "found": True, **receipt}, order, owner_mismatch)
    chain_file = "chain-result.json"
    chain = _read_result_record(run_dir / "chain-result.json", "CHAIN_RESULT")
    if chain is None:
        legacy_results = sorted(run_dir.glob("chain-result-*.json"))
        if legacy_results:
            chain_file = legacy_results[-1].name
            chain = _read_result_record(legacy_results[-1], "CHAIN_RESULT")
    awaiting_chain = chain is None and (run_dir / monitor.MONITOR_FILENAME).is_file()
    no_record = receipt is None and chain is None
  # runner 观察态只在"等验收/尚无任何记录"时参与判定（与旧口径一致），终态
  # 一律由回执派生——日志静默不得把已定态改判。
    runner_state = (observation.runner_state(run_dir, order, chain is not None)
                    if (awaiting_chain or no_record) else None)
    if no_record:
  # run 目录已在、只是回执还没写：found 必须为 True，否则主控会当成"派工没
  # 成功"重派，制造重复任务。同时给观察态与下一步，便于如实等待/核实。
        obs = observation.snapshot(run_dir, order, chain_present=False, result_ready=False)
        cancel_info = recovery.cancel_request_info(run_dir)
        status = _pending_status(run_dir, runner_state, cancel_info)
        partial = _partial_reply_fields(run_dir)
        if partial:
            pending_action = PARTIAL_REPLY_ACTION
        elif status == "cancel_requested":
            pending_action = "停止请求已收到；继续查询同一 runId 等执行者回执，不要重派。"
        elif status == "cancel_requested_alive":
            pending_action = ("停止请求已过宽限，但执行进程仍存活或无法探活；"
                              "插件不会强杀或伪造终态，继续查询同一 runId 并核对进程证据。")
        else:
            pending_action = obs.get("guidance") or _PENDING_ACTION
        out = _with_owner({
            "runId": run_id, "found": True, "status": status,
            "summary": {"backend": order.get("backend"), "dispatchState": None,
                        "accepted": None, "verified": None},
            "observation": obs,
            "headline": _pending_headline(status, order.get("backend"), obs),
            "userAction": pending_action,
            **partial,
            **({"cancelRequest": cancel_info} if cancel_info else {}),
        }, order, owner_mismatch)
    else:
        completion = chain or {}
        native = receipt or completion.get("receipt") or {}
        dispatch_state = dispatch_contract.dispatch_state(native) if native else None
        error = completion.get("error")
        native_unverified = _native_unverified_produced(native, completion, runner_state)
        status = _result_status(native, completion, awaiting_chain=awaiting_chain,
                                runner_state=runner_state)
        dialogs = native.get("dialogHandling")
  # summary 与权威派生同源——ok 不残留旧 chain 错误码；accepted/verified
  # 跟随派生结论（artifact passed/failed/skipped→True/False/None），不用业务
  # accepted 反推产物，也不让恢复前的旧落账覆盖原生终态。
        view = _public_view(native, completion, order)
        if view is not None:
            pub = {k: view[k] for k in ("facts", "configCompliant") if k in view}
            accepted = view.get("accepted")
        else:
            pub = _public_facts(native, completion, order)
            accepted = native.get("accepted")
        artifact_status = ((pub.get("facts") or {}).get("artifact") or {}).get("status")
        if view is not None:
  # skipped=无独立验收记录 → verified=None，绝不回退业务 accepted（循环污染）
            verified = {"passed": True, "failed": False}.get(artifact_status)
        else:
            verified = dispatch_contract.verification_status(completion)
        out = _with_owner({
            "runId": run_id, "found": True, "status": status,
            "summary": {
                "ok": native.get("ok"),
                "accepted": accepted,
                "error": None if status == "ok" else (native.get("error_code") or error or native.get("error")),
                "elapsed_ms": native.get("elapsed_ms"),
                "backend": native.get("backend") or order.get("backend"),
                "dialog_handling_steps": len(dialogs) if isinstance(dialogs, list) else None,
                "dispatchState": dispatch_state,
                "verified": verified,
            },
            "receipt": receipt,
            "chain_result": chain,
        }, order, owner_mismatch)
  # 三事实透传 + 用户可见一句话（compact 保留顶层键）。
        out.update(pub)
  # 仅在途/失联/待验收三态附观测块：终态（ok/failed/cancelled）证据已在
  # 回执，活性字段只是噪音。
        obs = (observation.snapshot(run_dir, order, chain_present=chain is not None,
                                    result_ready=(receipt is not None or chain is not None))
               if status in ("running", "observation_unknown", "awaiting_acceptance") else None)
        if obs is not None:
            out["observation"] = obs
        unverified = ({"nativeUnverified": True, "executionUnverified": True}
                      if status == "awaiting_acceptance" and native_unverified else None)
        if unverified:
          # 已产出但原生身份未核实：顶层标记随 compact 档透传，headline 明说不要重派
            out.update(unverified)
            if obs is not None:
                obs.update(unverified)
            out["userAction"] = ("产物已验收、回复完整，但原生执行身份未核实；"
                                 "继续查询同一 runId 核对，不要重派。")
        out["headline"] = _headline(status, out["summary"], completion, obs,
                                    unverified=unverified)
        if status == "failed":
            action = _failure_view(out["summary"].get("error"), error)[1]
            if "日志" in action:
                # 让用户能一步到达证据：失败时的日志/回执目录直接给绝对路径
                action = "%s（本任务目录：%s）" % (action, run_dir)
            out["userAction"] = action
  # 回执缺 reply/终态 unknown 时保留的过程文本是本轮唯一的产出证据：必须在
  # userAction 上明说，否则主控会把"已干过活"的 run 当没干活整单重派。
        partial = (_partial_reply_fields(run_dir)
                   if not _effective_reply(native, completion) else {})
        if partial:
            out.update(partial)
            out["userAction"] = PARTIAL_REPLY_ACTION + (
                (" " + out["userAction"]) if out.get("userAction") else "")
        bname = routes.backend_name(out["summary"].get("backend"))
        if bname and routes.REGISTRY[routes.BACKENDS[bname]].reply_only:
            tier = routes.web_dispatch_tier(native)
            if tier:
                out["cdpTier"] = tier
  # 读走即消费（删除通知签收仪式）——guanjia_result 读到终态
  # chain 即按订单自身身份自动签收，宿主不必为每个 managed run 再调
  # guanjia_ack（工具保留供显式使用）。签收失败只影响 pending 列表多显示
  # 一次，不影响结果本身。
  # 自动 ack 走 read_order——无独立 order.json 时从 chain-result.order 回落，
  # 绝不因元数据文件缺失漏掉签收。
    ack_order = managed_cli.read_order(root, run_id)
    if chain is not None and ack_order.get("managedSession") and ack_order.get("turnId"):
        try:
            managed_cli.acknowledge(root, ack_order, ack_order["turnId"],
                                    ack_order.get("ownerSessionId"))
        except (OSError, ValueError):
            pass
  # 网页 run 观察失联/无记录/runner 静默超窗 → 普通查询直接触发
  # 身份对账（重连原标签页，绝不重发）。
  # 对账定态且已补账 → 按对账后盘上记录重出结果（_web_reconcile=False 关闭递归）；
  # 其余情况如实附报 webRecovery，继续常规观察流程。
    web = _recover_web_unknown(run_dir, args, current=out) if _web_reconcile else None
    if web is not None and web.get("dispatchState") and web.get("persisted"):
        return {**_tool_result(args, _web_reconcile=False), "webRecovery": web}
    if web is not None:
        out = {**out, "webRecovery": web}
    if srv._run_visible(root, order.get("parentRunId"), scope):
        out["parentRunId"] = order["parentRunId"]
    if order.get("children") and out["found"]:
        try:
            summary = parent_chain.children_summary(root, run_id)
            out["childrenSummary"] = summary
            out["childrenIncomplete"] = summary["childrenIncomplete"]
        except ValueError:
            pass
    if full:
        if steer_history := managed_cli.steer_journal(root, run_id):
            out["steerJournal"] = steer_history
        if order:
            out["runner"] = _runner_info(run_dir, order, chain, full=True)
        if no_record:
            out["detail"] = f"runs/{run_id}/receipt.json 与 chain-result.json 均不存在"
        if (monitor_state := monitor.monitor_state(run_dir)) is not None:
            out["monitor"] = monitor_state
        return out
  # detail=compact 面向多路并行汇总：回复只留预览，全文按 replyFile 回读；
  # 默认 summary 保留完整 reply（绝不默认截断正文）。
    if args.get("detail") == "compact":
        return result_view.preview(out, run_dir=run_dir, chain_file=chain_file)
    return result_view.compact(out, run_dir=run_dir, chain_file=chain_file)


def _tool_children(args: dict) -> dict:
    """父子回执验收：给定父 run，汇总 children 终态与产物清单，并对账
    项目内约定文件 .guanjia/child-reports.jsonl（外部执行者派子 agent 后写入）；
    差异如实上报：claimed-but-unverified / unclaimed-dispatched / parse_errors。
    子 run 复用现有 receipt/ack 链，不另造第二套。"""
    import mcp_server as srv
    root, run_id, bad = srv._located_run(args)
    if bad is not None:
        return bad
    try:
        summary = parent_chain.children_summary(root, run_id)
        reconciliation = parent_chain.reconcile_child_reports(root, run_id)
    except ValueError as exc:
        return {"runId": run_id, "error": str(exc),
                "detail": "父子回执汇总失败（父订单缺失或 runId 非法）", "isError": True}
    return {"runId": run_id, "parentState": summary["parentState"],
            "childrenSummary": summary, "childrenIncomplete": summary["childrenIncomplete"],
            "childReportsReconciliation": reconciliation}


def _tool_wait(args: dict) -> dict:
    import mcp_server as srv
  # wait 保持 raise 风格且不做 str 强转（非字符串 runId 一律拒绝），错误回执
  # 不带 runId 键——与 _located_run 的返回式回执不同，故不套用。
    raw = srv._require(args, "runId")
    if not isinstance(raw, str) or not srv.RUN_ID_RE.fullmatch(raw):
        raise _ToolError("E_BAD_RUN_ID", "runId 含非法字符")
  # 默认 15s、上限 25s：这是查询等待，不是任务执行期限（宿主 MCP 30s 超时
  # 必须留余量）；等待超时只返回当前状态，绝不取消/中止远端。
    wait_seconds = args.get("waitSeconds", 15)
    if type(wait_seconds) is not int or not 0 <= wait_seconds <= 25:
        raise _ToolError("E_BAD_WAIT_SECONDS",
                         "waitSeconds 必须为 0 到 25 的整数（查询等待，不是任务执行期限）")
    root = srv._runs_root()
  # 前缀先规范化为完整 runId：等待与查询用同一 id，避免中途新 run 造成歧义。
    run_id, _order, bad = srv._resolve_run_id(root, raw)
    if bad is not None:
        return bad
    result_file = root / run_id / "chain-result.json"
    deadline = time.monotonic() + wait_seconds
    while not result_file.is_file():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.25, remaining))
    result = _tool_result({**args, "runId": run_id})
    if result.get("status") in ("ok", "failed", "cancelled"):
        return {**result, "terminal": True}
    if result.get("found") is not True:
        return {**result, "terminal": False}
  # 非终态只回寻址与告警：完整 result 形状留到终态（正文仍按文件指针回读）
    run_dir = root / run_id
    out = {"runId": run_id, "status": result.get("status"), "terminal": False,
           "resultFile": str(run_dir / "chain-result.json")}
    if result.get("headline"):
        out["headline"] = result["headline"]
    if result.get("userAction"):
        out["userAction"] = result["userAction"]
  # 已有过程文本是"勿整单重派"的必要告警：只带标记/长度/指针，不带预览正文
    out.update({key: result[key] for key in
                ("partialReply", "partialReplyChars", "partialReplyFile")
                if result.get(key)})
    observation_block = result.get("observation")
    if isinstance(observation_block, dict) and observation_block.get("stalled") is True:
        out["stalled"] = True
    watchdog = monitor.read_watchdog(run_dir)
    if watchdog and not watchdog.get("acked"):
        out["watchdog"] = watchdog
    return out


def _tool_events(args: dict) -> dict:
    import mcp_server as srv
  # cwd 可省略：缺省以 runs 根为范围汇总事件（无需先知道工作区），不再
  # E_MISSING_PARAM；cwd:null + scope 注明范围。
    cwd_raw = str(args.get("cwd") or "").strip()
    cwd = Path(cwd_raw) if cwd_raw else None
    full = str(args.get("detail") or "brief").strip().lower() == "full"
    explicit_limit = args.get("limit") is not None and str(args.get("limit")).strip() != ""
    try:
        limit = int(args.get("limit") or 20)
    except (TypeError, ValueError):
        limit = 20
    limit = max(1, min(limit, 200))
    runs_root = srv._runs_root()
    scope = srv._session_scope(args)
    journal = _read_journal(runs_root)

  # 该 cwd 相关 runId 集合：orchestrator-state 任务轨迹 + notifications journal（cwd 匹配）
    sf = cwd / STATE_FILENAME if cwd is not None else None
    run_ids: set = set()
    state = None
    if sf is not None and sf.is_file() and srv._workflow_scope_matches(cwd, scope):
        try:
            state = json.loads(sf.read_text(encoding="utf-8"))
            for t in (state.get("tasks") or {}).values():
                if not isinstance(t, dict):
                    continue
                if t.get("run_id"):
                    run_ids.add(str(t["run_id"]))
                for h in (t.get("history") or []):
                    if isinstance(h, dict) and h.get("run_id"):
                        run_ids.add(str(h["run_id"]))
        except Exception:
            state = None
    nj = runs_root / "notifications" / "journal.jsonl"  # 与 _notify 落点一致（RUNS/notifications）
    if nj.is_file():
        for line in nj.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except Exception:
                continue
            if not isinstance(e, dict):
                continue
            if cwd is not None and srv._norm(e.get("cwd") or "") != srv._norm(cwd_raw):
                continue
            ev = str(e.get("eventId") or "")
            if ev.startswith("turn-"):
                run_ids.add(ev[len("turn-"):])

  # 孤儿 run 扫描：runId 只从
  # orchestrator-state 与通知 journal 收集，而 watchdog 兜底的目标场景
  # （从未完成的 run）恰恰两者都不收录——监视/兜底事件会永远扫不到。
  # 补扫 runs 根下带 monitor/watchdog 文件的 run 目录，按 order.json cwd 匹配。
    try:
        for child in sorted(runs_root.iterdir()):
            if len(run_ids) > 2000:  # 成本护栏：run 集异常庞大时放弃补扫
                break
            if not child.is_dir() or child.name in run_ids:
                continue
            if (
                    (child / monitor.MONITOR_FILENAME).is_file()
                    or (child / monitor.WATCHDOG_FILENAME).is_file()):
                order = monitor._read(child / "order.json")
                if order and (cwd is None
                              or srv._norm(str(order.get("cwd") or "")) == srv._norm(cwd_raw)):
                    run_ids.add(child.name)
    except OSError:
        pass

    for entry in journal:
        if not isinstance(entry.get("runId"), str):
            continue
        if cwd is None or (isinstance(entry.get("cwd"), str)
                           and srv._norm(entry["cwd"]) == srv._norm(cwd_raw)):
            run_ids.add(entry["runId"])
    # 事件视图按 cwd 归属；owner 跨轮会变，不在这里做二次过滤，否则上一轮
  # 未确认的通知/监视会从列表消失。确认入口本身按 runId 幂等。
    related = [e for e in journal if str(e.get("runId") or "") in run_ids]
    pending = managed_cli.pending_notifications(runs_root, [entry.get("runId") for entry in related],
                                               None, limit)

  # orchestrator 状态变化计数（history 轨迹条数，只读）
    changes = {"history_entries": 0, "by_task": {}}
    if isinstance(state, dict):
        for tid, t in (state.get("tasks") or {}).items():
            n = len(t.get("history") or []) if isinstance(t, dict) else 0
            changes["by_task"][tid] = n
            changes["history_entries"] += n
  # related_run_ids 全量可膨胀到大量 id：按 journal 追加序取尾 = 时间序最新
  # （runId 是 uuid4 hex，字典序与时间无关）。full 沿用 0.8.2 的 50 上限；
  # brief 与 journal_recent 同步只回少量。显式 limit 同时限制历史行与历史 ID，
  # 总数与截断标记如实保留；pending/pendingMonitor 仍按全量 related 计算。
    related_ids = list(dict.fromkeys(
        str(e.get("runId")) for e in related if e.get("runId")))
    if full:
        journal_limit = limit
        related_cap = RELATED_RUN_IDS_CAP
    else:
        journal_limit = (min(limit, JOURNAL_BRIEF_LIMIT) if explicit_limit
                         else JOURNAL_BRIEF_LIMIT)
        related_cap = journal_limit
    out = {"cwd": cwd_raw or None,
           **({"scope": "runs_root", "runsRoot": str(runs_root)} if cwd is None else {}),
           "related_run_ids": related_ids[-related_cap:],
           "relatedRunCount": len(related_ids),
           "journal_recent": related[-journal_limit:],
           "pendingManagedNotifications": pending,
  # 监视可信度闭环：未确认监视 / watchdog 事件纳入 pending
  # 提醒——兜底不依赖主对话恰好在线时看到 watch_run.ps1 的 stdout。
           "pendingMonitor": monitor.scan_pending(runs_root, related_ids, limit),
           "orchestrator_state_changes": changes}
    if not full:
        out["detail"] = "brief"
    if len(related_ids) > related_cap:
        out["relatedRunIdsTruncated"] = True
    return out


def _tool_monitor(args: dict) -> dict:
    """监视入口（三动作）：
    - action 省略/status：只读返回监视状态（monitor-expected.json 状态机 +
      watchdog/stalled 事件），不写任何文件；
    - action=confirm：主对话跑起 watch_run.ps1 后把"监视已建立"落盘
      （monitor-expected.json → confirmed），服务端从此知道有人在盯；
    - action=ack-watchdog：消费 watchdog 兜底提醒（watchdog-event.json → acked），
      guanjia_events.pendingMonitor 随之清除。"""
    import mcp_server as srv
    action = str(args.get("action") or "status").strip().lower()
    root, run_id, bad = srv._located_run(args)
    if bad is not None:
        return bad
    run_dir = root / run_id
    try:
        if action in ("status", "state"):
            state = monitor.monitor_state(run_dir)
            watchdog = monitor.read_watchdog(run_dir)
            stalled = monitor.read_stalled(run_dir)
            if state is None and watchdog is None and stalled is None:
                return {"runId": run_id, "action": "status", "status": "not_monitored",
                        "detail": "该 run 没有监视记录（非异步派工或旧 run）：无需确认，按 guanjia_result 查询执行状态"}
            return {"runId": run_id, "action": "status",
                    "status": state.get("status") if state else None,
                    "monitor": state, "watchdog": watchdog, "stalled": stalled,
                    "monitorFile": (str(run_dir / monitor.MONITOR_FILENAME)
                                    if state is not None else None),
                    "watchdogFile": (str(run_dir / monitor.WATCHDOG_FILENAME)
                                     if watchdog is not None else None),
                    "stalledFile": (str(run_dir / monitor.STALLED_FILENAME)
                                    if stalled is not None else None)}
        if action == "confirm":
            record = monitor.confirm(run_dir, run_id)
            return {"runId": run_id, "action": "confirm", "status": record.get("status"),
                    "confirmedAt": record.get("confirmedAt"),
                    "confirmCount": record.get("confirmCount"),
                    "monitorFile": str(run_dir / monitor.MONITOR_FILENAME)}
        if action in ("ack-watchdog", "ack_watchdog"):
            record = monitor.ack_watchdog(run_dir, run_id)
            return {"runId": run_id, "action": "ack-watchdog", "acked": record.get("acked"),
                    "ackedAt": record.get("ackedAt"), "firedAt": record.get("firedAt"),
                    "watchdogFile": str(run_dir / monitor.WATCHDOG_FILENAME)}
    except ValueError as exc:
        raise _ToolError("E_MONITOR_SCOPE", str(exc)) from exc
    return {"runId": run_id, "error": "E_BAD_MONITOR_ACTION",
            "detail": "action 必须是 status、confirm 或 ack-watchdog", "isError": True}


def _recover_web_unknown(run_dir: Path, args: dict, current: dict | None = None) -> dict | None:
    """网页 UNKNOWN run 恢复对账（消费 WEB-FINAL 契约 API
    backend_browser.recover_run(run_dir, *, timeout_s=None, reconcile=False)
    -> DispatchReceipt）。

    普通查询（guanjia_result / guanjia_wait）即触发恢复对账，本层固定
    reconcile=True（查询伴生对账短预算，WHY：MCP stdio 是单线程同步循环，
    一次对账阻塞数分钟会让宿主 30s 工具超时雪崩）——站点锁等待钳到 ≤5s，
    锁忙（E_SITE_QUEUE_TIMEOUT）即放弃对账、如实返回当前 unknown，绝不
    伪造终态（后续查询幂等重试）；观察 15s + 只读回读 30s，对账最坏
    <60s。全新派工路径不经过本层（reconcile=False），预算不受影响。
    current=调用方已算出的结果 dict（_tool_result 传入以免递归）；缺省时补算一次
    （_web_reconcile=False 关闭递归，guanjia_observe_lost 仍走此路径）。

    触发条件（全部成立才调用，否则返回 None 走常规失联观察）：
    - run_dir/browser/journal.json 在案——网页 run 的证据标记，与 recover_run
      读取的账本同源（无 journal 的 CLI run 绝不触发）；
    - 当前结果状态为 observation_unknown；尚无任何结果记录（无 receipt 且无
      chain——run 存在但回执没落，注意 found 现为 true，不能再用 found=false
      判断）；或 running 且 runner 日志超出静默窗（观察进程可能已失联/卡死，
      run 会永久停在 running）——复用 _tool_result 的权威判定，不建第二套
      状态机；已定态与新鲜在途 run 一律不打扰。recover_run 只按身份对账绝不
      重发，对健康在途 run 最多返回 unknown 不落账，故静默超窗触发安全。

    对账纪律：recover_run 按 journal 存储的 port/targetId 重连原标签页，
    state>=submitting 绝不重发；本层只触发 + 如实报告 + 补账落盘（原子写，
    与盘上回执相同则跳过），绝不伪造终态。恢复失败/异常 → 如实附报，
    调用方继续常规观察流程（观察失联≠失败）。"""
    if not (run_dir / "browser" / "journal.json").is_file():
        return None
    if current is None:
        current = _tool_result(args, _web_reconcile=False)
    status = current.get("status")
    unknown = status == "observation_unknown"
  # found 现为"run 存在即为 true"：无回执的判定必须看盘上有没有 receipt/chain，
  # 否则 found=true 会让本分支永不触发，网页 run 卡在未知态无人对账。running
  # 且日志新鲜的在途 run 一律不打扰（静默超窗由 stalled_running 接管）。
    no_record = (current.get("found") is True
                 and current.get("receipt") is None and current.get("chain_result") is None
                 and status in ("queued", "observation_unknown"))
    stalled_running = False
    if status == "running":
  # 仅在 runner 日志超出静默窗（无生命迹象）时才对账；新鲜在途 run 绝不
  # 打扰。recover_run 只按身份对账绝不重发，故静默超窗触发亦安全。
        try:
            quiet = int(args.get("quietMinutes") or recovery.DEFAULT_QUIET_MINUTES)
        except (TypeError, ValueError):
            quiet = recovery.DEFAULT_QUIET_MINUTES
        quiet = max(1, min(quiet, 24 * 60))
        try:
            age = time.time() - (run_dir / "dispatch-runner.log").stat().st_mtime
            stalled_running = age > quiet * 60
        except OSError:
            stalled_running = True
    if not (unknown or no_record or stalled_running):
        return None
    from butler_lib import backend_browser
    try:
  # reconcile=True：对账短预算（锁 ≤5s / 观察 15s / 回读 30s）。锁忙抛
  # E_SITE_QUEUE_TIMEOUT、其余恢复不可用同样走 except——一律如实附报并
  # 继续常规观察，绝不伪造终态。
        receipt = backend_browser.recover_run(run_dir, reconcile=True)
    except Exception as exc:  # 恢复不可用（浏览器未连接/非网页 run/锁忙等）→ 如实附报，不伪造
        return {"attempted": True,
                "error": getattr(exc, "error_code", None) or "E_WEB_RECOVERY",
                "detail": "%s: %s" % (type(exc).__name__, exc)}
    if not isinstance(receipt, dict) or not receipt.get("dispatchState"):
        return {"attempted": True, "error": "E_WEB_RECOVERY_CONTRACT",
                "detail": "recover_run 未返回有效 DispatchReceipt: %r" % (receipt,)}
    report = {"attempted": True, "dispatchState": receipt.get("dispatchState"),
              "accepted": receipt.get("accepted"), "receipt": receipt,
              "persisted": True}
  # 落账是 recover_run 的职责（其内部 _settle_recovered 原子写 receipt.json +
  # chain-result.json，内容一致时跳过）：查询层不再重复补写——两处 compare-
  # then-write 是历史残留，删掉避免"谁写终态"双权威。回执在内存里随 report
  # 返回，guanjia_result 本轮即读到定态。
    return report


def _tool_observe_lost(args: dict) -> dict:
    """失联接管入口：确认执行进程失联 → run 标记
    observed_lost（不是 failed），产出恢复建议（重连读取证据文件 / 可续聊时给
    managed reserve 参数）供主对话决定接管方式；证据不齐 → observation_unknown，
    绝不自动把未知改判失败。回执在案（定态）→ E_ALREADY_SETTLED 拒绝。

    网页 run：browser/journal.json 在案且结果 UNKNOWN 时先触发
    backend_browser.recover_run 对账（重连原标签页，绝不重发）——对账定态 →
    直接如实返回；仍未知/不可用 → 附 webRecovery 报告走常规观察。"""
    import mcp_server as srv
    root, run_id, bad = srv._located_run(args)
    if bad is not None:
        return bad
    try:
        quiet = int(args.get("quietMinutes") or recovery.DEFAULT_QUIET_MINUTES)
    except (TypeError, ValueError):
        raise _ToolError("E_BAD_QUIET_MINUTES", "quietMinutes 必须是整数分钟")
    quiet = max(1, min(quiet, 24 * 60))
    web_report = _recover_web_unknown(root / run_id, args)
    if web_report is not None and web_report.get("dispatchState"):
        state = dispatch_contract.dispatch_state(web_report["receipt"])
        if state in (dispatch_contract.COMPLETED, dispatch_contract.CANCELLED,
                     dispatch_contract.NOT_SENT):
            return {"ok": True, "runId": run_id, "status": "web_recovered",
                    "detail": "网页 run 恢复对账完成（dispatchState=%s，重连原标签页核实，未重发）" % state,
                    "webRecovery": web_report, "never_failed": True}
    out = recovery.observe_lost(root, run_id, quiet_minutes=quiet)
    if web_report is not None:
        out = {**out, "webRecovery": web_report}
    if out.get("ok") is False:
        return {**out, "isError": True}
    return out


def _tool_ack(args: dict) -> dict:
    import mcp_server as srv
  # ack 宽松校验：格式合法才查归属，非法 runId 交给 prior_order 统一报错
  # （幂等确认入口，错误文案以 managed_cli 为准），不套用 _located_run。
    run_id = srv._require(args, "runId")
    root = srv._runs_root()
    if isinstance(run_id, str) and srv.RUN_ID_RE.fullmatch(run_id):
  # 归属校验同时把 runId 规范化（唯一前缀也可确认）；owner 不一致只提示不阻断
        run_id = srv._require_run_scope(root, run_id, args)
    order = managed_cli.read(root / run_id / "order.json")
    backend = order.get("backend")
    reply_only = bool(backend and backend in routes.BACKENDS
                      and routes.REGISTRY[routes.BACKENDS[backend]].reply_only)
    if order.get("runId") == run_id and reply_only and not order.get("managedSession"):
  # 网页/reply_only 无 managed 会话：幂等 native 确认，绝不套用 CLI-only
  # managed ack（按 Backend 能力路由确认方式）。runId 即能力：ownerSessionId
  # 跨轮会变，显式不一致只提示，绝不因此拒绝确认。
        run_dir = root / run_id
        ack = {"runId": run_id, "eventId": order.get("turnId"),
               "acknowledged": True, "mode": "native_reply"}
        with managed_cli.file_lock(run_dir / "notification-ack.lock"):
            path = run_dir / "notification-ack.json"
            if not path.is_file():
                managed_cli.write_json(path, ack)
  # 提示只随回执返回，不写进确认文件（证据文件保持幂等形状）
        if (mismatch := srv._owner_mismatch(order, args)):
            ack = {**ack, "ownerMismatch": mismatch}
        return ack
    try:
        prior = managed_cli.prior_order(root, run_id)
      # 确认是"已有 run"操作：owner 跨轮会变，统一用 order 记录值；显式传错
      # 只提示不阻断（runId 即能力，确认本身幂等）。
        ack = managed_cli.acknowledge(root, prior, args.get("eventId", prior.get("turnId")),
                                      prior.get("ownerSessionId"))
        if (mismatch := srv._owner_mismatch(prior, args)):
            ack = {**ack, "ownerMismatch": mismatch}
        return ack
    except (TypeError, ValueError) as exc:
        raise _ToolError(str(exc), "无法确认此通知归属及回执") from exc