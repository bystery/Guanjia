"""Outbox-safe orphan settlement and read-only workflow reconciliation."""
from __future__ import annotations

import sys
import time
from pathlib import Path

from . import db, dispatch_contract, process_identity, queue_store, runs_store, workcopy
from .fs_safety import read_json_dict
from .runner_common import cancelled_chain, refused_chain
from .session_io import NativeTurnFiles
from .storage import STATE_FILENAME, read_native_reply_preview

CANCEL_GRACE_SECONDS = 15
E_CANCEL_UNCONFIRMED = "E_CANCEL_UNCONFIRMED"
SUBMISSION_GRACE_SECONDS = 60
_WEB_RECONCILE_COOLDOWN_S = 30.0
_WEB_RECONCILE_WINDOW_S = 1800.0
_last_web_reconcile: dict[str, float] = {}


def _orphan(row, now: float) -> bool:
    pid = row["runner_pid"]
    if pid is None:
        return now - row["created_at"] >= SUBMISSION_GRACE_SECONDS
    return not process_identity.is_alive(pid, row["runner_create_time"])


def _orphan_chain(row, attempt, run_dir: Path | None = None) -> dict:
    order = runs_store.order_of(row)
    if attempt is not None and attempt["delivery"] in ("maybe_sent", "confirmed"):
        code = E_CANCEL_UNCONFIRMED if row["cancel_state"] else "E_EXECUTION_UNKNOWN"
        is_web = row["backend"] in dispatch_contract.DIRECT_WEB_BACKENDS
        message = (
            "派工进程已退出，无法确认网页端终态。请继续核对同一 runId 等待自动对账，勿重派。"
            if is_web else
            "派工进程已退出且本地 CLI 无后台补证，无法确认终态；请核对工作区改动与日志后决定是否重派。"
        )
        receipt: dict = {"dispatchState": "unknown", "accepted": False, "error_code": code,
                         "error": message, "deliveryUncertain": True}
        extra: dict = {}
        if run_dir is not None and run_dir.is_dir():
            progress = NativeTurnFiles(run_dir).read_progress()
            native_sid = progress.get("nativeSessionId") if isinstance(progress, dict) else None
            if isinstance(native_sid, str) and native_sid.strip():
                receipt["nativeSessionId"] = native_sid.strip()
                extra["native_session_id"] = native_sid.strip()
            preview_text, preview_err = read_native_reply_preview(run_dir)
            if preview_text:
                receipt["partialReply"] = True
            if preview_err:
                receipt["partialReplyReadError"] = preview_err
        return {"order": order, "error": code, "accepted": False, "needs_review": True,
                **extra, "receipt": receipt, "one_line_report": message}
    if row["cancel_state"]:
        return cancelled_chain(order)
    return refused_chain(order, "E_RUNNER_EXIT_BEFORE_SEND", "派工进程未完成启动，未发送任务。")


def settle_runs(root: Path, *, run_ids=None, now=None) -> dict:
    now = time.time() if now is None else now
    rows = (runs_store.list_runs(states=runs_store.LIVE_STATES) if run_ids is None
            else [row for rid in run_ids if (row := runs_store.get(rid)) is not None])
    report = {"examined": len(rows), "reaped": 0, "cancel_repaired": 0, "dead_runner_repaired": 0}
    for previous in rows:
        if previous["finished_at"] is not None:
            continue
        run_id = previous["run_id"]
        dead = _orphan(previous, now)
        stalled = runs_store.observation(previous, now=now)["stalled"]
        if not (dead or stalled):
            continue
        abandon_target = None
        with db.transaction() as conn:
            row = runs_store.get(run_id, conn=conn)
            if row is None or row["finished_at"] is not None:
                continue
            if (row["runner_pid"], row["runner_create_time"]) != (previous["runner_pid"], previous["runner_create_time"]):
                continue
            if not dead:
                if row["heartbeat_at"] != previous["heartbeat_at"]:
                    continue
                prior_event = conn.execute(
                    "SELECT created_at FROM run_events WHERE run_id=? AND kind='stalled' ORDER BY event_id DESC LIMIT 1",
                    (run_id,),
                ).fetchone()
                if prior_event is None or prior_event["created_at"] < (row["heartbeat_at"] or row["created_at"]):
                    runs_store.add_event(conn, run_id, "stalled", runs_store.observation(row, now=now), at=now)
                continue
            attempt = runs_store.latest_attempt(run_id, conn=conn)
            chain = _orphan_chain(row, attempt, runs_store.directory(row))
            order = runs_store.order_of(row)
            attempt_id = attempt["attempt_id"] if attempt is not None else None
            if runs_store.finish(conn, run_id, chain, attempt_id=attempt_id, at=now):
                queue_store.remove_pending(conn, run_id)
                needs_abandon = bool(row["runner_pid"] and workcopy.uses_workspace(order))
                if not needs_abandon:
                    queue_store.remove_slot(conn, run_id)
                report["reaped"] += 1
                report["dead_runner_repaired"] += 1
                if row["cancel_state"]:
                    report["cancel_repaired"] += 1
                if needs_abandon:
                    abandon_target = (order, runs_store.directory(row))
        if abandon_target is not None:
            abandon_order, abandon_dir = abandon_target
            try:
                delivery = workcopy.abandon(abandon_order, abandon_dir)
            except Exception as exc:
                print(f"guanjia: workcopy abandon {run_id} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
                delivery = {
                    "cleanup": {
                        "state": "failed",
                        "error": "E_WORKCOPY_ABANDON",
                        "detail": f"{type(exc).__name__}: {exc}",
                    }
                }
            with db.transaction() as conn:
                queue_store.remove_slot(conn, run_id)
                if delivery is not None:
                    settled = runs_store.get(run_id, conn=conn)
                    if settled is not None:
                        meta = runs_store.decode(settled["result_meta_json"]) or {}
                        meta["workspace"] = delivery
                        conn.execute(
                            "UPDATE runs SET result_meta_json=?, updated_at=? WHERE run_id=?",
                            (runs_store.encode(meta), time.time(), run_id),
                        )
    return report


def reconcile_uncertain_web_runs(root: Path, *, now: float | None = None) -> dict:
    """Best-effort background CDP reconciliation for recent uncertain web runs."""
    import sys
    from . import backend_browser

    now = time.time() if now is None else now
    rows = runs_store.list_runs(states=("unknown",), limit=20)
    report = {"examined": 0, "reconciled": 0, "errors": 0}
    cutoff = now - _WEB_RECONCILE_WINDOW_S
    for row in rows:
        if row["backend"] not in dispatch_contract.DIRECT_WEB_BACKENDS:
            continue
        finished_at = row["finished_at"] or row["updated_at"] or 0.0
        if finished_at < cutoff:
            continue
        run_id = row["run_id"]
        if now - _last_web_reconcile.get(run_id, 0.0) < _WEB_RECONCILE_COOLDOWN_S:
            continue
        run_dir = Path(row["run_root"]) / run_id
        if not (run_dir / "browser" / "journal.json").is_file():
            continue
        report["examined"] += 1
        _last_web_reconcile[run_id] = now
        try:
            receipt = backend_browser.recover_run(run_dir, reconcile=True)
            if (receipt.get("accepted") is True
                    or receipt.get("dispatchState") in ("completed", "failed", "not_sent", "cancelled")
                    or dispatch_contract.site_terminal_failure(receipt)):
                report["reconciled"] += 1
        except Exception as exc:
            report["errors"] += 1
            print(f"guanjia: web reconcile {run_id} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
    return report


def reconcile(state_dir: Path, runs_root: Path, *, can_read_run=None) -> dict:
    state = read_json_dict(Path(state_dir) / STATE_FILENAME, strict=True)
    if not state:
        return {"present": False, "state": "not_configured"}
    out = {"present": True, "confirmed_done": [], "confirmed_failed": [],
           "unknown_missing_receipt": [], "unknown_no_journal": []}
    for task_id, task in state["tasks"].items():
        if task.get("status") not in ("dispatched", "submitted"):
            continue
        run_id = task.get("run_id") or task.get("runId")
        request_id = task.get("requestId")
        row = runs_store.get(run_id) if run_id else runs_store.find_request(request_id)
        if row is not None and can_read_run is not None and not can_read_run(row["run_id"]):
            continue
        run_id = row["run_id"] if row is not None else run_id
        if row is None:
            bucket = "unknown_no_journal"
        elif row["finished_at"] is None or row["state"] == "unknown":
            bucket = "unknown_missing_receipt"
        else:
            bucket = "confirmed_done" if row["accepted"] else "confirmed_failed"
        out[bucket].append({"taskId": task_id, "runId": run_id, "requestId": request_id})
    return out
