# -*- coding: utf-8 -*-
"""MCP tools: status, result, and wait."""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

from butler_lib.backends import REGISTRY
from butler_lib.path_security import canonical_display, within as _within
from butler_lib import readiness as executor_readiness
from butler_lib import (
    dispatch_queue,
    orchestrator,
    recovery,
    runs_store,
    runtime_config,
    session_access,
    workflow_index,
)
from butler_lib.storage import STATE_FILENAME
from butler_lib.tool_errors import ToolError as _ToolError
from .mcp_context import McpContext, RUN_ID_RE, require, resolve_run_id, wait_budget
from .result_presenter import result_for_run, result_payload as _result_payload
from .result_presenter import slim_result as _slim_result

_MODULE_STARTED_AT = time.time()
_INFLIGHT_ITEM_LIMIT = 50
JOURNAL_RECENT = 5
JOURNAL_SUMMARY_CHARS = 80
WAIT_MAX_SECONDS = 300


def _process_started_at() -> str | None:
    try:
        return datetime.fromtimestamp(_MODULE_STARTED_AT).astimezone().isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


def _orch_summary(cwd: Path) -> dict:
    sf = cwd / STATE_FILENAME
    if not sf.is_file():
        return {"present": False, "state": "not_configured"}
    try:
        state = json.loads(sf.read_text(encoding="utf-8"))
        tasks = state["tasks"]
        if not isinstance(tasks, dict):
            raise ValueError("tasks 不是 dict")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"present": True, "needs_review": True, "error": f"E_BAD_STATE: {exc}"}
    buckets = orchestrator.task_buckets(tasks)
    in_flight = sorted(
        t for t, x in tasks.items() if isinstance(x, dict) and x.get("status") in ("dispatched", "submitted")
    )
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
        "cancelled": buckets["cancelled"],
        "not_started": buckets["not_started"],
        "in_flight": in_flight,
        "escalate": buckets["escalate"],
    }


def _inflight_view(runs_root: Path, *, diag: bool = False) -> dict:
    now = time.time()
    rows = list(reversed(runs_store.list_runs(states=runs_store.LIVE_STATES)))
    running = sum(row["state"] == "running" for row in rows)
    view = {
        "count": len(rows),
        "items": [
            {"runId": row["run_id"], "backend": row["backend"], "account": row["account"],
             "ageMinutes": max(0, int((now - row["created_at"]) // 60)),
             "stalled": runs_store.observation(row, now=now)["stalled"], "inFlight": True,
             "evidenceGrade": "slot" if row["state"] == "running" else "pending"}
            for row in rows[:_INFLIGHT_ITEM_LIMIT]
        ],
    }
    if diag:
        view["slotCount"] = running
        view["pendingCount"] = len(rows) - running
    return view


def _short_goal(text: str) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= JOURNAL_SUMMARY_CHARS:
        return clean
    return clean[: JOURNAL_SUMMARY_CHARS - 1] + "…"


def _account_counts(accounts_list: list) -> dict:
    enabled = sum(1 for a in accounts_list if isinstance(a, dict) and a.get("enabled") is not False)
    disabled = sum(1 for a in accounts_list if isinstance(a, dict) and a.get("enabled") is False)
    available = sum(1 for a in accounts_list if isinstance(a, dict) and a.get("available") is True)
    return {"total": len(accounts_list), "enabled": enabled, "disabled": disabled,
            "available": available}


def _tool_status(ctx: McpContext, args: dict) -> dict:
    raw_detail = args.get("detail")
    mode = "brief" if raw_detail is None else str(raw_detail).strip().lower()
    if mode not in ("brief", "full", "diag"):
        raise _ToolError("E_BAD_STATUS_DETAIL", "detail 必须为 brief、full 或 diag")
    if mode == "brief":
        snap = dispatch_queue.snapshot()
        rows = executor_readiness.all_backend_readiness(snap)
        dispatchable = [name for name, _, rd in rows if rd["state"] == "ready"]
        blocked = [{"backend": name, "reason": rd["reason"]} for name, _, rd in rows if rd["state"] != "ready"]
        return {
            "available": snap.get("available"),
            "maxConcurrency": snap.get("maxConcurrency"),
            "idleSlots": snap.get("idleSlots"),
            "queuedTasks": snap.get("queuedTasks"),
            "dispatchableBackends": dispatchable,
            "blockedBackends": blocked,
            "dataDir": str(runtime_config.data_dir()),
            "panelUrl": runtime_config.panel_url(),
            **({"reason": snap["reason"]} if snap.get("reason") else {}),
            "detail": mode,
        }
    return _full_status_payload(ctx, args, ctx.runs_root(), diag=(mode == "diag"))


def _full_status_payload(ctx: McpContext, args: dict, runs_root: Path, *, diag: bool = False) -> dict:
    cwd_raw = str(args.get("cwd") or "").strip()
    cwd = Path(canonical_display(cwd_raw) or cwd_raw) if cwd_raw else None
    scope = ctx.session_scope(args)
    own_state = cwd is not None and ctx.workflow_scope_matches(cwd, scope)
    journal_limit = args.get("journalLimit", JOURNAL_RECENT)
    if type(journal_limit) is not int or not 1 <= journal_limit <= 50:
        raise _ToolError("E_BAD_JOURNAL_LIMIT", "journalLimit 必须为 1 到 50 的整数")
    journal = []
    if cwd is not None:
        from butler_lib import db
        from butler_lib.orders import goal_summary

        with db.connect() as conn:
            rows = runs_store.query_by_paths(
                conn,
                "SELECT * FROM runs",
                [("cwd", "cwd", cwd)],
                order_by="created_at DESC",
                limit=None,
                predicate=lambda row: ctx.record_visible(runs_store.order_of(row), scope),
                row_key="run_id",
                sort_key=lambda row: row["created_at"],
            )
        visible_rows = rows[:journal_limit]
        journal = [{
            "runId": row["run_id"],
            "requestId": row["request_id"],
            "backend": row["backend"],
            "state": row["state"],
            "accepted": bool(row["accepted"]) if row["accepted"] is not None else None,
            **({"errorCode": row["error_code"]} if row["error_code"] else {}),
            "recorded_at": datetime.fromtimestamp(row["created_at"]).astimezone().isoformat(),
            "goalSummary": _short_goal(goal_summary(row["goal"])),
        } for row in visible_rows]
    queue_snapshot = dispatch_queue.snapshot()
    backends = []
    for name, status, rd in executor_readiness.all_backend_readiness(queue_snapshot):
        denial = session_access.denial(name)
        clean_rd = {k: v for k, v in rd.items() if v is not None and v != ""}
        row = {
            "name": name,
            "installed": status.get("installed"),
            "dispatchable": status.get("dispatchable"),
            "sessionPermitted": denial is None,
            "readiness": clean_rd,
            "accounts": status["accounts"] if diag else _account_counts(status.get("accounts") or []),
        }
        if status.get("defaultModel") is not None:
            row["defaultModel"] = status["defaultModel"]
        if status.get("accountPoolError") is not None:
            row["accountPoolError"] = status["accountPoolError"]
        if status.get("replyOnlyExecutor"):
            row["replyOnlyExecutor"] = True
        if diag:
            row.update({
                "wired": status.get("wired"),
                "managedSession": status.get("managedSession"),
                "accountSelection": status.get("accountSelection"),
                "managedEfforts": status.get("managedEfforts"),
            })
        backends.append(row)
    ready_rows = [r for r in backends if r["readiness"]["state"] == "ready"]
    pending_rows = [r for r in backends if r["readiness"]["state"] in ("blocked", "unverified")]
    permitted_pending = [r for r in pending_rows if r["sessionPermitted"]]
    session_allowed = session_access.read_allowed()

    def _next_action_from(rows_list: list[dict]) -> dict | None:
        if not rows_list:
            return None
        rd0 = rows_list[0]["readiness"]
        return {
            "backend": rows_list[0]["name"],
            **({"action": rd0["userAction"]} if rd0.get("userAction") else {}),
            **({"command": rd0["command"]} if rd0.get("command") else {}),
        }

    if isinstance(session_allowed, list) and not session_allowed:
        summary = {
            "usable": False,
            "headline": "执行者已限制为不允许任何执行者",
            "nextAction": "打开管家设置，勾选允许的执行者后再派工",
        }
    elif ready_rows:
        headline = f"{len(ready_rows)} 个执行者可直接派工"
        if permitted_pending:
            headline += f"，{len(permitted_pending)} 个已勾选执行者待处理"
        summary = {"usable": True, "headline": headline}
    else:
        next_action = _next_action_from(permitted_pending) or _next_action_from(pending_rows)
        summary = {
            "usable": False,
            "headline": "暂无可直接派工的执行者",
            "nextAction": next_action or f"打开 Web 配置台（{runtime_config.panel_url()}）完成执行者与账号配置",
        }
    out = {
        "summary": summary,
        **({"cwd": cwd_raw} if cwd_raw else {}),
        "dataDir": str(runtime_config.data_dir()),
        "panelUrl": runtime_config.panel_url(),
        "sessionAllowed": session_allowed,
        **runtime_config.host_identity(),
        "runtimeVersion": ctx.version,
        "runtimeRoot": str(Path(runtime_config.__file__).resolve().parents[1]),
        "inflight": _inflight_view(runs_root, diag=diag),
        "backends": backends,
        "readiness": {
            "ready": [r["name"] for r in backends if r["readiness"]["state"] == "ready"],
            "unverified": [
                {"backend": r["name"], "reason": r["readiness"]["reason"]}
                for r in backends
                if r["readiness"]["state"] == "unverified"
            ],
            "blocked": [
                {"backend": r["name"], "reason": r["readiness"]["reason"]}
                for r in backends
                if r["readiness"]["state"] == "blocked"
            ],
        },
    }
    if journal:
        out["recent_dispatch_journal"] = list(reversed(journal))
    wf_items = workflow_index.read(cwd) if cwd is not None else None
    latest_wf_dir: Path | None = None
    if wf_items is not None:
        wf_rows = []
        for entry in ctx.visible_workflows(cwd, wf_items, scope)[: workflow_index.MAX_ENTRIES]:
            raw_dir = str(entry.get("stateDir") or "").strip()
            sdir = Path(raw_dir) if raw_dir else None
            exists = bool(sdir and (sdir / STATE_FILENAME).is_file())
            if exists and latest_wf_dir is None and cwd is not None and _within(sdir, [str(cwd)]):
                latest_wf_dir = sdir
            row = {
                "workflowId": str(entry.get("workflowId") or ""),
                "stateDir": raw_dir,
                "exists": exists,
            }
            if exists:
                row["summary"] = _orch_summary(sdir)
            wf_rows.append(row)
        out["workflows"] = wf_rows
    active_state_dir = latest_wf_dir or (cwd if own_state and cwd is not None and (cwd / STATE_FILENAME).is_file() else None)
    if active_state_dir is not None:
        orch = _orch_summary(active_state_dir)
        orch["stateDir"] = str(active_state_dir)
        if orch.get("present") or diag:
            out["orchestrator"] = orch
        out["reconcile"] = (
            orch if orch.get("needs_review")
            else recovery.reconcile(
                active_state_dir, runs_root, can_read_run=lambda rid: ctx.run_visible(runs_root, rid, scope)
            )
        )
    elif own_state:
        if diag:
            out["orchestrator"] = {"present": False, "state": "not_configured"}
        out["reconcile"] = {"present": False, "state": "not_configured"}
    elif diag:
        out["orchestrator"] = {"present": False}
        out["reconcile"] = {"present": False, "state": "not_configured"}
    if diag:
        from . import guides

        out["processStartedAt"] = _process_started_at()
        out["guides"] = guides.probe_summary(ctx.visible_tools, worker_role=guides.is_worker_role())
        if cwd is None:
            out["scope"] = "runs_root"
            out["runsRoot"] = str(runs_root)
    return out


def _tool_result(ctx: McpContext, args: dict) -> dict:
    full = args.get("full", False)
    if type(full) is not bool:
        raise _ToolError("E_BAD_RESULT_ARGS", "full 必须为布尔值")
    payload = _result_payload(ctx, args, auto_ack=True)
    if payload.get("error") == "E_RUN_NOT_FOUND":
        from .mcp_tools_workflow import workflow_task_result

        raw = str(require(args, "runId")).strip()
        row = runs_store.get(raw)
        if row is not None:
            payload = result_for_run(ctx, args, ctx.runs_root(), raw, runs_store.order_of(row), auto_ack=True)
        elif (task := workflow_task_result(ctx, args, raw)) is not None:
            return task
    if payload.get("status") == "cancelled":
        from .mcp_tools_workflow import workflow_task_result

        task = workflow_task_result(ctx, args, payload["runId"])
        if task is not None:
            return task
    return _slim_result(payload, full=full)


def _tool_wait(ctx: McpContext, args: dict) -> dict:
    raw = require(args, "runId")
    if not isinstance(raw, str):
        raise _ToolError("E_BAD_RUN_ID", "runId 含非法字符")
    raw = raw.strip()
    if not RUN_ID_RE.fullmatch(raw):
        raise _ToolError("E_BAD_RUN_ID", "runId 含非法字符")
    wait_seconds = args.get("waitSeconds", 0)
    if type(wait_seconds) is not int or not 0 <= wait_seconds <= WAIT_MAX_SECONDS:
        raise _ToolError(
            "E_BAD_WAIT_SECONDS",
            f"waitSeconds 必须为 0 到 {WAIT_MAX_SECONDS} 的整数（仅限本次查询等待秒数，绝不中止后台任务）",
        )
    from .mcp_tools_workflow import workflow_task_result

    root = ctx.runs_root()
    run_id, order, bad = resolve_run_id(root, raw)
    if bad is not None and bad["error"] != "E_RUN_NOT_FOUND":
        return bad
    run_id = run_id or raw
    with wait_budget(wait_seconds) as budget:
        deadline = time.monotonic() + budget
        while True:
            row = runs_store.get(run_id)
            remaining = deadline - time.monotonic()
            if row is None:
                task = workflow_task_result(ctx, args, run_id)
                if task is None:
                    # The workflow may have registered its run since the first read.
                    row = runs_store.get(run_id)
                    if row is None:
                        return bad or {"runId": run_id, "error": "E_RUN_NOT_FOUND", "isError": True}
                elif task["terminal"] or remaining <= 0:
                    return task
            if row is not None and (row["finished_at"] is not None or remaining <= 0):
                break
            time.sleep(min(0.25, max(0, remaining)))
    payload = result_for_run(ctx, args, root, run_id, order)
    if payload.get("status") == "cancelled":
        if (task := workflow_task_result(ctx, args, run_id)) is not None:
            return task
    slim = _slim_result(payload)
    if payload.get("found") is not True:
        return {**slim, "terminal": False}
    if row is not None and row["finished_at"] is not None:
        return {**slim, "runId": run_id, "terminal": True}
    if payload.get("status") in ("ok", "failed", "cancelled", "observation_unknown") or "error" in slim:
        return {**slim, "runId": run_id, "terminal": True}
    out = {"runId": run_id, "status": slim.get("status"), "terminal": False}
    for key in ("headline", "partialReplyReadError", "queuePosition"):
        if key in slim:
            out[key] = slim[key]
    obs = payload.get("observation")
    if isinstance(obs, dict):
        for key in ("quietSeconds", "stalled"):
            if obs.get(key) is not None:
                out[key] = obs[key]
    if row is not None:
        start = row["started_at"] or row["created_at"]
        if start:
            out["elapsedSeconds"] = max(0, int(time.time() - start))
    if payload.get("partialReplyChars"):
        out["partialReplyChars"] = payload["partialReplyChars"]
    return out
