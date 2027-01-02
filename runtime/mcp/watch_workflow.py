# -*- coding: utf-8 -*-
"""监视一次管家工作流运行，报告完成或异常退出。

主对话将回执的 completionMonitor 挂为宿主后台任务。新一轮
workflow-summary.json 落盘后，本脚本输出 guanjia.workflow.completed
并退出，由后台任务完成通知唤醒主会话。

脚本使用启动时的 PID、进程创建时间及旧 summary 的修改时间识别本轮。
runner 退出且本轮没有 summary 时，输出 E_WORKFLOW_RUNNER_EXITED。

用法：python -X utf8 watch_workflow.py <stateDir> <previousSummary> <runnerPid> <runnerCreated>
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "guanjia"))
from butler_lib import db, process_identity, run_outcome, runs_store, runtime_config
from butler_lib.storage import STATE_FILENAME

POLL_SECONDS = 1.0
STARTUP_SECONDS = 30.0
_SNAPSHOT_RETRY_SECONDS = 2.0


class SnapshotError(Exception):
    pass


def read_snapshot(path: Path) -> dict | None:
    deadline = time.monotonic() + _SNAPSHOT_RETRY_SECONDS
    while True:
        try:
            value = json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return None
        except (PermissionError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SnapshotError(f"{path}: {exc}") from exc
            time.sleep(min(0.1, remaining))
            continue
        if not isinstance(value, dict):
            raise SnapshotError(f"{path}: JSON 顶层须为对象")
        return value


class WorkflowWatch:
    def __init__(self, state_dir: str, previous_summary: str, runner_pid: str, runner_created: str):
        self.directory = Path(state_dir)
        self.previous_summary = int(previous_summary)
        self.pid = int(runner_pid)
        self.created = int(runner_created) or None
        self.summary_path = self.directory / "workflow-summary.json"
        self.state_path = self.directory / STATE_FILENAME
        self.identity_path = self.directory / "runner.pid"
        self.startup_deadline = time.monotonic() + STARTUP_SECONDS

    def summary(self) -> dict | None:
        try:
            if self.summary_path.stat().st_mtime_ns <= self.previous_summary:
                return None
        except FileNotFoundError:
            return None
        return read_snapshot(self.summary_path)

    def runner_error(self) -> str | None:
        if self.pid < 0:
            return "E_WORKFLOW_RUNNER_EXITED"
        if self.pid:
            return None if process_identity.is_alive(self.pid, self.created) else "E_WORKFLOW_RUNNER_EXITED"
        if not self.previous_summary:
            pid, created = process_identity.read_runner_identity(self.identity_path)
            if pid:
                return None if process_identity.is_alive(pid, created) else "E_WORKFLOW_RUNNER_EXITED"
        if time.monotonic() >= self.startup_deadline:
            return "E_WORKFLOW_RUNNER_NOT_STARTED"
        return None


def main(state_dir: str, previous_summary: str = "0", runner_pid: str = "0",
         runner_created: str = "0") -> int:
    watch = WorkflowWatch(state_dir, previous_summary, runner_pid, runner_created)
    ident = {"workflowId": watch.directory.name, "stateDir": str(watch.directory)}
    try:
        return _watch_summary(watch, ident)
    except SnapshotError as exc:
        print(json.dumps({"type": "guanjia.workflow.error", **ident,
                          "error": "E_WORKFLOW_SNAPSHOT_UNREADABLE", "detail": str(exc)},
                         ensure_ascii=False), flush=True)
        return 1


def _watch_summary(watch: WorkflowWatch, ident: dict) -> int:
    while True:
        summary = watch.summary()
        if summary is not None:
            event_type = (
                "guanjia.workflow.in_flight"
                if summary.get("status") == "in_flight"
                else "guanjia.workflow.completed"
            )
            payload = {"type": event_type, **ident, "summaryPath": str(watch.summary_path)}
            for key in (
                "status",
                "verified",
                "failed",
                "blocked",
                "cancelled",
                "not_started",
                "in_flight",
                "needs_review",
                "needs_escalation",
                "incomplete",
                "error",
            ):
                if key in summary:
                    payload[key] = summary[key]
            print(json.dumps(payload, ensure_ascii=False), flush=True)
            return 0
        error = watch.runner_error()
        if error and watch.summary() is None:
            print(json.dumps({"type": "guanjia.workflow.error", **ident, "error": error},
                             ensure_ascii=False), flush=True)
            return 1
        time.sleep(POLL_SECONDS)


def _emit(event: dict) -> None:
    print(json.dumps(event, ensure_ascii=False, separators=(",", ":")), flush=True)


def watch_run(data_dir: str, run_id: str, request_id: str = "") -> int:
    ident = {"runId": run_id, "requestId": request_id}
    cursor = 0
    started = time.monotonic()
    watchdog_seconds = runtime_config.completion_watchdog_seconds()
    watchdog_fired = False
    with db.read_only(Path(data_dir)) as conn:
        missing_deadline = started + 2.0
        while True:
            conn.execute("BEGIN")
            row = runs_store.get(run_id, conn=conn)
            if row is None:
                conn.commit()
                if time.monotonic() < missing_deadline:
                    time.sleep(0.1)
                    continue
                _emit({"type": "guanjia.monitor.error", **ident, "error": "E_WATCH_RUN_NOT_FOUND"})
                return 1
            if request_id and row["request_id"] != request_id:
                conn.commit()
                _emit({"type": "guanjia.monitor.error", **ident, "error": "E_WATCH_RUN_NOT_FOUND"})
                return 1
            events = conn.execute(
                "SELECT * FROM run_events WHERE run_id=? AND event_id > ? ORDER BY event_id",
                (run_id, cursor),
            ).fetchall()
            conn.commit()
            for event in events:
                cursor = event["event_id"]
                if event["kind"] in ("watchdog", "stalled"):
                    _emit({"type": "guanjia." + event["kind"], **ident,
                           **runs_store.decode(event["payload_json"]), "cursor": cursor})
                    if event["kind"] == "watchdog":
                        watchdog_fired = True
            chain = runs_store.result_of(row)
            if chain is not None:
                result = run_outcome.project_result(chain.get("receipt"), chain, chain["order"])
                outcome = {"completed": "succeeded", "unknown": "uncertain"}.get(result["status"], result["status"])
                _emit({"type": "guanjia.completed", **ident,
                       "eventId": (chain.get("notification") or {}).get("eventId"),
                       "dispatchState": result["dispatchState"], "accepted": result["accepted"],
                       "outcome": outcome, "error": None if result["accepted"] else chain.get("error")})
                return 0
            if not watchdog_fired and time.monotonic() - started >= watchdog_seconds:
                watchdog_fired = True
                _emit({"type": "guanjia.watchdog", **ident})
            time.sleep(0.5)


def watch_task(state_dir: str, task_id: str, previous_summary: str = "0", previous_run: str = "",
               runner_pid: str = "0", runner_created: str = "0", previous_status: str = "") -> int:
    watch = WorkflowWatch(state_dir, previous_summary, runner_pid, runner_created)
    ident = {"workflowId": watch.directory.name, "taskId": task_id, "runId": previous_run}
    try:
        return _watch_task(watch, ident, previous_status)
    except SnapshotError as exc:
        _emit({"type": "guanjia.workflow.task.error", **ident,
               "error": "E_WORKFLOW_SNAPSHOT_UNREADABLE", "detail": str(exc)})
        return 1


def _watch_task(watch: WorkflowWatch, ident: dict, previous_status: str) -> int:
    previous_run = ident["runId"]
    task_id = ident["taskId"]
    while True:
        summary = watch.summary()
        state = read_snapshot(watch.state_path)
        if state is not None and not isinstance(state.get("tasks"), dict):
            raise SnapshotError(f"{watch.state_path}: 缺少 tasks 对象")
        task = state["tasks"].get(task_id) if state is not None else None
        if task is not None and not isinstance(task, dict):
            raise SnapshotError(f"{watch.state_path}: tasks[{task_id}] 须为对象")
        status = task.get("status", "pending") if task is not None else "pending"
        run_id = (task or {}).get("run_id") or previous_run
        ident["runId"] = run_id
        changed = run_id != previous_run or (previous_status and status != previous_status)
        initial = not previous_status and not watch.previous_summary
        if status in ("verified", "failed", "cancelled", "blocked") and (initial or changed or summary is not None):
            _emit({"type": "guanjia.workflow.task.completed", **ident, "status": status,
                   "accepted": status == "verified", "error": task.get("error") or None})
            return 0
        if summary is not None:
            if task_id in (summary.get("in_flight") or ()):
                _emit({"type": "guanjia.workflow.task.in_flight", **ident, "status": status,
                       "summaryStatus": summary.get("status"),
                       "summaryPath": str(watch.summary_path)})
                return 0
            _emit({"type": "guanjia.workflow.task.incomplete", **ident, "status": status,
                   "summaryStatus": summary.get("status"),
                   "summaryPath": str(watch.summary_path), "error": summary.get("error")})
            return 1
        error = watch.runner_error()
        if error and watch.summary() is None and read_snapshot(watch.state_path) == state:
            _emit({"type": "guanjia.workflow.task.error", **ident, "error": error})
            return 1
        time.sleep(0.25)


def watch_runs(data_dir: str, *run_ids: str, wait_any: bool = False) -> int:
    """Watch multiple independent runs in one process; emit each completion event as it finishes."""
    pending = list(dict.fromkeys(r.strip() for r in run_ids if r and r.strip()))
    if not pending:
        return 2
    cursors = {rid: 0 for rid in pending}
    started = time.monotonic()
    missing_deadline = started + 2.0
    watchdog_seconds = runtime_config.completion_watchdog_seconds()
    watchdog_fired: set[str] = set()
    had_error = False
    with db.read_only(Path(data_dir)) as conn:
        while pending:
            conn.execute("BEGIN")
            finished_now: list[str] = []
            for run_id in pending:
                ident = {"runId": run_id}
                row = runs_store.get(run_id, conn=conn)
                if row is None:
                    if time.monotonic() >= missing_deadline:
                        _emit({"type": "guanjia.monitor.error", **ident, "error": "E_WATCH_RUN_NOT_FOUND"})
                        finished_now.append(run_id)
                        had_error = True
                    continue
                events = conn.execute(
                    "SELECT * FROM run_events WHERE run_id=? AND event_id > ? ORDER BY event_id",
                    (run_id, cursors[run_id]),
                ).fetchall()
                for event in events:
                    cursors[run_id] = event["event_id"]
                    if event["kind"] in ("watchdog", "stalled"):
                        _emit({"type": "guanjia." + event["kind"], **ident,
                               **runs_store.decode(event["payload_json"]), "cursor": cursors[run_id]})
                        if event["kind"] == "watchdog":
                            watchdog_fired.add(run_id)
                chain = runs_store.result_of(row)
                if chain is not None:
                    result = run_outcome.project_result(chain.get("receipt"), chain, chain["order"])
                    outcome = {"completed": "succeeded", "unknown": "uncertain"}.get(result["status"], result["status"])
                    _emit({"type": "guanjia.completed", **ident,
                           "eventId": (chain.get("notification") or {}).get("eventId"),
                           "dispatchState": result["dispatchState"], "accepted": result["accepted"],
                           "outcome": outcome, "error": None if result["accepted"] else chain.get("error")})
                    finished_now.append(run_id)
                elif run_id not in watchdog_fired and time.monotonic() - started >= watchdog_seconds:
                    watchdog_fired.add(run_id)
                    _emit({"type": "guanjia.watchdog", **ident})
            conn.commit()
            for rid in finished_now:
                pending.remove(rid)
            if wait_any and finished_now:
                break
            if pending:
                time.sleep(0.5)
    return 1 if had_error else 0


if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] == "--run":
        raise SystemExit(watch_run(*args[1:]))
    if args and args[0] == "--runs":
        rest = args[1:]
        wait_any = False
        if rest and rest[0] == "--any":
            wait_any = True
            rest = rest[1:]
        raise SystemExit(watch_runs(*rest, wait_any=wait_any))
    if args and args[0] == "--task":
        raise SystemExit(watch_task(*args[1:]))
    if args and args[0] == "--workflow":
        raise SystemExit(main(*args[1:]))
    raise SystemExit(main(*args))
