# -*- coding: utf-8 -*-
"""监视一次管家工作流运行，报告完成或异常退出。

主对话将回执的 completionMonitor 挂为宿主后台任务。新一轮
workflow-summary.json 落盘后，本脚本输出 guanjia.workflow.completed
并退出，由后台任务完成通知唤醒主会话。

脚本使用启动时的 PID、进程创建时间及旧 summary 的修改时间识别本轮。
runner 退出且本轮没有 summary 时，输出 E_WORKFLOW_RUNNER_EXITED。

用法：pythonw -X utf8 watch_workflow.py <stateDir> <previousSummary> <runnerPid> <runnerCreated>
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "guanjia"))
from butler_lib import process_identity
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


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
