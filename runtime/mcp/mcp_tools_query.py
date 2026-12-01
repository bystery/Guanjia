# -*- coding: utf-8 -*-
"""MCP tools: status, result, and wait."""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from butler_lib.backends import REGISTRY
from butler_lib.path_security import normalized_path
import routes
from butler_lib import (
    catalog,
    dispatch_queue,
    managed_cli,
    observation,
    orchestrator,
    recovery,
    runs_gc,
    runtime_config,
    session_access,
)
from butler_lib.dispatch_contract import TERMINAL_DISPATCH_STATES as _TERMINAL_DISPATCH_STATES
from butler_lib.storage import RESERVED_RUNS_NAMES as _INFLIGHT_RESERVED_DIRS
from butler_lib.storage import STATE_FILENAME, read_journal as _read_journal
from butler_lib.tool_errors import ToolError as _ToolError
from .mcp_context import McpContext, RUN_ID_RE, require, resolve_run_id
from .mcp_tools_workflow import WORKFLOW_INDEX_MAX, _workflow_index_read
from .result_presenter import result_payload as _result_payload
from .result_presenter import slim_result as _slim_result

_MODULE_STARTED_AT = time.time()
_CODE_ROOT = Path(__file__).resolve().parents[1]
_CODE_SCAN_DIRS = ("mcp", "guanjia")
_CODE_SCAN_SUFFIXES = (".py", ".ps1")
_INFLIGHT_ITEM_LIMIT = 50
JOURNAL_RECENT = 10

STATUS_MINIMAL_FIELDS = (
    "available",
    "maxConcurrency",
    "idleSlots",
    "queuedTasks",
    "directWebBackends",
    "reason",
)


def _snapshot_code_mtimes() -> dict[str, float]:
    snapshot: dict[str, float] = {}
    for name in _CODE_SCAN_DIRS:
        for dirpath, dirnames, filenames in os.walk(_CODE_ROOT / name):
            dirnames[:] = [d for d in dirnames if d != "__pycache__" and d != "runs"]
            for filename in filenames:
                if not filename.endswith(_CODE_SCAN_SUFFIXES):
                    continue
                try:
                    mtime = (Path(dirpath) / filename).stat().st_mtime
                except OSError:
                    continue
                snapshot[str(Path(dirpath, filename).relative_to(_CODE_ROOT)).replace("\\", "/")] = mtime
    return snapshot


_CODE_MTIME_BASELINE = _snapshot_code_mtimes()


def _code_staleness() -> tuple[bool, int]:
    current = _snapshot_code_mtimes()
    changed = sum(1 for rel, mtime in current.items() if _CODE_MTIME_BASELINE.get(rel) != mtime)
    changed += sum(1 for rel in _CODE_MTIME_BASELINE if rel not in current)
    return bool(changed), changed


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
    except Exception as exc:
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
        "not_started": buckets["not_started"],
        "in_flight": in_flight,
        "escalate": buckets["escalate"],
    }


def _inflight_view(runs_root: Path) -> dict:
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
            chain_receipt = {}
            if not receipt and (child / "chain-result.json").is_file():
                chain_receipt = (managed_cli.read(child / "chain-result.json") or {}).get("receipt") or {}
            native = receipt or chain_receipt
            if native:
                state = native.get("dispatchState")
                if state in _TERMINAL_DISPATCH_STATES or native.get("accepted") is True:
                    continue
            elif (child / "chain-result.json").is_file():
                continue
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
            stalled = False
        item = {
            "runId": child.name,
            "backend": order.get("backend"),
            "account": verdict.get("account") or order.get("account") or order.get("managedAccount"),
            "ageMinutes": age_min,
            "stalled": stalled,
            "inFlight": bool(verdict.get("inFlight")),
            "evidenceGrade": verdict.get("grade") or "pending",
        }
        if verdict.get("reason"):
            item["reason"] = verdict["reason"]
        items.append(item)
    in_flight = [row[3] for row in found if row[3].get("inFlight")]
    return {
        "count": len(in_flight),
        "slotCount": sum(1 for v in in_flight if v.get("grade") == "slot"),
        "pendingCount": sum(1 for v in in_flight if v.get("grade") == "pending"),
        "items": items,
    }


def _auto_gc_report(runs_root: Path) -> dict | None:
    try:
        report = runs_gc.maybe_auto_collect(runs_root)
    except Exception as exc:
        print(f"guanjia: runs gc failed: {exc!r}", file=sys.stderr)
        return None
    if report is None:
        return None
    return {k: report.get(k) for k in ("dryRun", "examined", "removed", "removedSessions", "kept", "errors", "deferred")}


def _tool_status(ctx: McpContext, args: dict) -> dict:
    mode = str(args.get("detail") or "brief").strip().lower()
    runs_root = ctx.runs_root()
    settle_report = None
    try:
        settle_report = recovery.maybe_settle_runs(runs_root)
        if settle_report and (
            settle_report.get("reaped")
            or settle_report.get("cancel_repaired")
            or settle_report.get("dead_runner_repaired")
        ):
            print(
                "guanjia: settle runs: "
                + json.dumps(
                    {k: settle_report[k] for k in ("examined", "cancel_repaired", "dead_runner_repaired", "reaped")},
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
    except Exception as exc:
        print(f"guanjia: settle runs failed: {exc!r}", file=sys.stderr)
    if mode != "full":
        _auto_gc_report(runs_root)
        snap = dispatch_queue.snapshot()
        minimal = {key: snap.get(key) for key in STATUS_MINIMAL_FIELDS}
        return {**minimal, "detail": mode}
    return _full_status_payload(ctx, args, runs_root, settle_report)


def _full_status_payload(ctx: McpContext, args: dict, runs_root: Path, settle_report) -> dict:
    cwd_raw = str(args.get("cwd") or "").strip()
    cwd = Path(cwd_raw) if cwd_raw else None
    scope = ctx.session_scope(args)
    own_state = cwd is not None and ctx.workflow_scope_matches(cwd, scope)
    journal = []
    if cwd is not None:
        for entry in reversed(_read_journal(runs_root)):
            entry_cwd = entry.get("cwd")
            if isinstance(entry_cwd, str) and entry_cwd.strip():
                if normalized_path(entry_cwd) != normalized_path(cwd_raw):
                    continue
            elif not ctx.run_visible(runs_root, entry.get("runId"), scope):
                continue
            journal.append(entry)
            if len(journal) == JOURNAL_RECENT:
                break
    backends = []
    for name in sorted(REGISTRY):
        denial = session_access.denial(name)
        row = {"name": name, **routes.backend_status(name), "sessionPermitted": denial is None}
        row["readiness"] = routes.backend_readiness(name, row, session_denial=denial)
        if row.get("replyOnlyExecutor"):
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
    session_allowed = session_access.read_allowed()
    default_selection = catalog.read_selection() or {}
    default_backend = str(default_selection.get("backend") or "") or None
    default_row = next((r for r in pending_rows if r["name"] == default_backend), None) if default_backend else None
    action_row = default_row or (pending_rows[0] if pending_rows else None)
    next_action = action_row["readiness"]["userAction"] if action_row else None
    if isinstance(session_allowed, list) and not session_allowed:
        summary = {
            "usable": False,
            "headline": "执行者已限制为不允许任何执行者",
            "nextAction": "打开管家设置，勾选允许的执行者后再派工",
        }
    elif ready_rows:
        headline = f"{len(ready_rows)} 个执行者可直接派工"
        if pending_rows:
            headline += f"，{len(pending_rows)} 个待处理"
        summary = {"usable": True, "headline": headline, "defaultExecutor": default_backend, "nextAction": next_action}
    else:
        summary = {
            "usable": False,
            "headline": "暂无可直接派工的执行者",
            "nextAction": next_action if pending_rows else f"打开 Web 配置台（{runtime_config.panel_url()}）完成执行者与账号配置",
        }
    orchestrator_view = _orch_summary(cwd) if own_state else {"present": False}
    reconcile_view = (
        recovery.reconcile(cwd, runs_root, can_read_run=lambda rid: ctx.run_visible(runs_root, rid, scope))
        if own_state
        else {"present": False, "state": "not_configured"}
    )
    inflight_view = _inflight_view(runs_root)
    code_stale, code_changed = _code_staleness()
    out = {
        "summary": summary,
        "cwd": cwd_raw or None,
        **({"scope": "runs_root", "runsRoot": str(runs_root)} if cwd is None else {}),
        "dataDir": str(runtime_config.data_dir()),
        "defaultSelection": default_selection,
        "sessionAllowed": session_allowed,
        **runtime_config.host_identity(),
        "runtime_source": ctx.runtime_source,
        "runtimeVersion": ctx.version,
        "processStartedAt": _process_started_at(),
        "codeStale": code_stale,
        "codeFilesChanged": code_changed,
        "orchestrator": orchestrator_view,
        "recent_dispatch_journal": list(reversed(journal)),
        "reconcile": reconcile_view,
        "inflight": inflight_view,
        "settle": settle_report,
        "backends": backends,
        "readiness": {
            "ready": [r["name"] for r in backends if r["readiness"]["state"] == "ready"],
            "unverified": [
                {"backend": r["name"], "reason": r["readiness"]["reason"], "userAction": r["readiness"]["userAction"]}
                for r in backends
                if r["readiness"]["state"] == "unverified"
            ],
            "blocked": [
                {"backend": r["name"], "reason": r["readiness"]["reason"], "userAction": r["readiness"]["userAction"]}
                for r in backends
                if r["readiness"]["state"] == "blocked"
            ],
        },
    }
    wf_items = _workflow_index_read(cwd) if cwd is not None else None
    if wf_items is not None:
        out["workflows"] = [
            {
                "workflowId": str(e.get("workflowId") or ""),
                "stateDir": str(e.get("stateDir") or ""),
                "exists": bool(str(e.get("stateDir") or "").strip())
                and (Path(str(e.get("stateDir"))) / STATE_FILENAME).is_file(),
            }
            for e in ctx.visible_workflows(cwd, wf_items, scope)[: WORKFLOW_INDEX_MAX]
        ]
    gc_report = _auto_gc_report(runs_root)
    if gc_report is not None:
        out["gc"] = gc_report
    return out


def _tool_result(ctx: McpContext, args: dict, *, _web_reconcile: bool = True) -> dict:
    return _slim_result(_result_payload(ctx, args, _web_reconcile=_web_reconcile))


def _tool_wait(ctx: McpContext, args: dict) -> dict:
    raw = require(args, "runId")
    if not isinstance(raw, str) or not RUN_ID_RE.fullmatch(raw):
        raise _ToolError("E_BAD_RUN_ID", "runId 含非法字符")
    wait_seconds = args.get("waitSeconds", 15)
    if type(wait_seconds) is not int or not 0 <= wait_seconds <= 25:
        raise _ToolError("E_BAD_WAIT_SECONDS", "waitSeconds 必须为 0 到 25 的整数（查询等待，不是任务执行期限）")
    root = ctx.runs_root()
    run_id, _order, bad = resolve_run_id(root, raw)
    if bad is not None:
        return bad
    result_file = root / run_id / "chain-result.json"
    deadline = time.monotonic() + wait_seconds
    while not result_file.is_file():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.25, remaining))
    payload = _result_payload(ctx, {**args, "runId": run_id})
    slim = _slim_result(payload)
    if payload.get("status") in ("ok", "failed", "cancelled") or "error" in slim:
        return {**slim, "terminal": True}
    if payload.get("found") is not True:
        return {**slim, "terminal": False}
    out = {"runId": run_id, "status": slim.get("status"), "terminal": False}
    if slim.get("headline"):
        out["headline"] = slim["headline"]
    return out
