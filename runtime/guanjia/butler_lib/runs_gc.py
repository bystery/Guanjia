# -*- coding: utf-8 -*-
"""butler_lib.runs_gc — 终态 run（SQLite + 磁盘目录）与可弃临时产物的分层回收。

第一层按 2 小时窗清理 wb-attempt-*/CLI 日志/浏览器中间产物；
第二层按 SQLite 终态、进程探活与保留窗安全回收整条 run、关联事件、attempts 及无引用 sessions。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path

from . import db, fs_safety, housekeeping, process_identity, runs_store, runtime_config, workcopy, workflow_index
from .fs_safety import read_json_dict
from .recovery import CANCEL_GRACE_SECONDS
from .storage import RESERVED_RUNS_NAMES as RESERVED_NAMES
from .storage import file_lock, iso_epoch, now_iso

GC_STATE_KEY = "gc.runs"
GC_STATE_SCHEMA = "butler-runs-gc/1"
GC_SCOPE_VERSION = 1
GC_MIN_INTERVAL_SECONDS = 3600
TEMP_WORKDIR_MAX_AGE_SECONDS = 2 * 3600
UNKNOWN_ORPHAN_MAX_AGE_SECONDS = 24 * 3600
_ORPHAN_SWEEP_MIN_AGE_S = 3600  # 避开 reserve 先落会话记录再入库 run 的窄窗口
GC_DELETE_CAP_PER_TRIGGER = 100
_RUN_TEMP_LOG_SUFFIXES = (".stdout.log", ".stderr.log")


def _temp_prefixes() -> tuple[tuple[str, ...], tuple[str, ...]]:
    from .backends import REGISTRY

    dirs, logs = [], []
    for adapter in REGISTRY.values():
        dirs.extend(getattr(adapter, "temp_dir_prefixes", ()) or ())
        logs.extend(getattr(adapter, "temp_log_prefixes", ()) or ())
    return tuple(dict.fromkeys(dirs)), tuple(dict.fromkeys(logs))


_RUN_EVIDENCE_NAMES = frozenset({
    "native-turn.json", "native-reply.txt", "native-io.log",
    "selected-account.json", "acceptance-diagnostics.json",
})
_BROWSER_KEEP_NAMES = frozenset({"evidence.json", "journal.json", "reply.md", "reply.html"})
_WORKFLOW_DIR_PREFIX = ".butler-workflow-"
HOUSEKEEPING_MIN_INTERVAL_SECONDS = 86400
_EXAMPLES_LIMIT = 10


# 安全判定（SQLite 单一事实源 + 进程探活 fail-closed）

def _norm_root(path: Path) -> str:
    return os.path.normcase(str(Path(path).resolve()))


def _runner_alive(row, pid_source) -> bool:
    """进程仍在案或无法证实死亡 → True（保留，fail-closed）。"""
    pid = row["runner_pid"]
    if pid is None:
        return False
    try:
        pids = pid_source() if pid_source is not None else process_identity.system_pids()
        if pids is not None and pid not in pids:
            return False
        return process_identity.is_alive(pid, row["runner_create_time"]) is not False
    except OSError as exc:
        print(f"run GC retained {row['run_id']} after PID {pid} inspection failed: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return True


def _cancel_pending(row, now: float) -> bool:
    if row["cancel_state"] != "requested":
        return False
    requested = row["cancel_requested_at"]
    return requested is None or now - requested < CANCEL_GRACE_SECONDS


def _failure_evidence(conn, row) -> str | None:
    """unknown 终态是否有明确失败/未送达证据（有则按 cutoff 回收，无则按 24h 僵尸兜底窗）。"""
    receipt = runs_store.decode(row["receipt_json"]) or {}
    facts = (receipt.get("runOutcome") or {}).get("facts") or receipt.get("facts")
    execution = facts.get("execution") if isinstance(facts, dict) else None
    exec_status = execution.get("status") if isinstance(execution, dict) else None
    if exec_status in ("failed", "not_sent"):
        return "facts.execution.status=" + exec_status
    latest = runs_store.latest_attempt(row["run_id"], conn=conn)
    if latest is not None:
        outcome = runs_store.decode(latest["evidence_json"]).get("outcome")
        if latest["delivery"] == "not_sent" or outcome == "not_sent":
            return "attempt=not_sent"
    if row["runner_pid"] is not None:
        return "runner-pid-dead"
    return None


def _workflow_cancellation_pending(row, *, out: dict | None = None) -> bool:
    if row["task_id"] is None or row["started_at"] is not None:
        return False
    location = workflow_index.locate(row["run_id"])
    if location is None:
        return False
    cwd, directory, task_id = location
    path = workflow_index.state_path(cwd, directory)
    if path is None or not path.is_file():
        return False
    try:
        state = read_json_dict(path, strict=True)
        tasks = state.get("tasks")
        if not isinstance(tasks, dict):
            raise ValueError(f"{path} 缺少 tasks 对象")
        task = tasks.get(task_id)
        if task is None:
            return False
        if not isinstance(task, dict):
            raise ValueError(f"{path} 任务 {task_id!r} 格式无效")
        if task.get("run_id") != row["run_id"]:
            return False
        status = task.get("status")
        if not isinstance(status, str):
            raise ValueError(f"{path} 任务 {task_id!r} 缺少 status")
        return status in ("pending", "ready", "dispatched")
    except (OSError, ValueError) as exc:
        if out is not None:
            out["errors"] += 1
        print(
            f"guanjia: runs gc retained {row['run_id']} after workflow state "
            f"inspection failed ({path}): {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return True


def _row_candidate(conn, row, cutoff: float, orphan_cutoff: float,
                   now: float, pid_source, *, out: dict | None = None) -> dict | None:
    if _runner_alive(row, pid_source):
        return None
    state = row["state"]
    finished = row["finished_at"]
    if finished is None:
        if _cancel_pending(row, now):
            return None
        anchor = row["heartbeat_at"] or row["updated_at"] or row["created_at"]
        if anchor > orphan_cutoff:
            return None
        return {"dispatchState": state or "unknown", "ageEpoch": anchor,
                "backend": row["backend"], "evidence": "orphan-timeout"}
    if state == "unknown":
        if _cancel_pending(row, now):
            return None
        evidence = _failure_evidence(conn, row)
        if evidence is None:
            if finished > orphan_cutoff:
                return None
            evidence = "orphan-timeout"
        elif finished > cutoff:
            return None
        return {"dispatchState": "unknown", "ageEpoch": finished,
                "backend": row["backend"], "evidence": evidence}
    if finished > cutoff or (state == "cancelled" and _workflow_cancellation_pending(row, out=out)):
        return None
    return {"dispatchState": state or "unknown", "ageEpoch": finished,
            "backend": row["backend"], "evidence": None}


def _untracked_dir_candidate(run_dir: Path, orphan_cutoff: float) -> dict | None:
    """数据库无记录的游离目录（如中断写入）：按 24 小时僵尸窗兜底回收。"""
    try:
        mtime = run_dir.stat().st_mtime
    except OSError:
        return None
    if mtime > orphan_cutoff:
        return None
    return {"dispatchState": "unknown", "ageEpoch": mtime,
            "backend": None, "evidence": "orphan-timeout"}


class _PidBatch:
    """单轮 GC 的 tasklist 全量 PID 表按需缓存。"""

    def __init__(self):
        self._loaded = False
        self._pids = None

    def __call__(self):
        if not self._loaded:
            self._pids = process_identity.system_pids()
            self._loaded = True
        return self._pids


_rmtree_force = fs_safety.rmtree_force


def _delete_run_record(conn, run_id: str, previous_row) -> bool:
    fresh = runs_store.get(run_id, conn=conn)
    if previous_row is None:
        return fresh is None
    if fresh is None or tuple(fresh) != tuple(previous_row):
        return False
    conn.execute("DELETE FROM pending_queue WHERE run_id=?", (run_id,))
    conn.execute("DELETE FROM active_slots WHERE run_id=?", (run_id,))
    conn.execute("DELETE FROM runs WHERE run_id=?", (run_id,))
    return True


def collect_garbage(runs_root, *, older_than_days: float = 1, dry_run: bool = False,
                    force_temp: bool = False) -> dict:
    """回收满足安全条件的已定态 run、关联 managed-sessions 及可弃临时产物（按 cap 分批）。"""
    try:
        with file_lock(runtime_config.data_dir() / "locks" / "runs-gc.lock", timeout_s=5.0):
            return _collect_garbage(runs_root, older_than_days, dry_run, force_temp)
    except TimeoutError:
        return {"examined": 0, "removed": 0, "wouldRemove": 0,
                "removedSessions": 0, "wouldRemoveSessions": 0,
                "kept": 0, "examples": [], "dryRun": bool(dry_run),
                "errors": 0, "deferred": 1, "skippedLockBusy": True}


def _collect_garbage(runs_root, older_than_days: float, dry_run: bool, force_temp: bool) -> dict:
    runs_root = Path(runs_root)
    now = time.time()
    out = {"examined": 0, "removed": 0, "wouldRemove": 0,
           "removedSessions": 0, "wouldRemoveSessions": 0,
           "kept": 0, "examples": [], "dryRun": bool(dry_run), "errors": 0, "deferred": 0}
    cutoff = now - older_than_days * 86400
    orphan_cutoff = now - UNKNOWN_ORPHAN_MAX_AGE_SECONDS
    temp_cutoff = now - TEMP_WORKDIR_MAX_AGE_SECONDS
    norm_root = _norm_root(runs_root)

    children = sorted(runs_root.iterdir()) if runs_root.is_dir() else []
    disk_dirs = {child.name: child for child in children
                 if child.is_dir() and child.name not in RESERVED_NAMES}

    db_rows = {}
    with db.connect() as conn:
        for row in conn.execute(
            "SELECT * FROM runs ORDER BY coalesce(finished_at, updated_at, created_at) ASC"
        ).fetchall():
            if _norm_root(Path(row["run_root"])) == norm_root:
                db_rows[row["run_id"]] = row

        pid_source = _PidBatch()
        candidates = []
        all_ids = sorted(set(db_rows) | set(disk_dirs))
        for run_id in all_ids:
            out["examined"] += 1
            row = db_rows.get(run_id)
            run_dir = disk_dirs.get(run_id) or (runs_root / run_id)
            verdict = (_row_candidate(conn, row, cutoff, orphan_cutoff, now, pid_source, out=out)
                       if row is not None else _untracked_dir_candidate(run_dir, orphan_cutoff))
            if verdict is None:
                out["kept"] += 1
            else:
                candidates.append((run_id, row, run_dir, verdict))
        cwds = _workspace_cwds(db_rows.values())

    workspace_gc = workcopy.collect_expired(cutoff, dry_run=dry_run)
    out["workspaces"] = workspace_gc
    out["errors"] += len(workspace_gc["errors"])
    _gc_events(norm_root, cutoff, out, dry_run)
    candidates.sort(key=lambda item: item[3]["ageEpoch"])

    for run_id, row, run_dir, verdict in candidates:
        if not dry_run and out["removed"] >= GC_DELETE_CAP_PER_TRIGGER:
            out["deferred"] += 1
            continue
        example = {"runId": run_id, "dispatchState": verdict["dispatchState"],
                   "backend": verdict.get("backend"),
                   "ageDays": round(max(0.0, time.time() - verdict["ageEpoch"]) / 86400, 1)}
        if verdict.get("evidence"):
            example["evidence"] = verdict["evidence"]
        if dry_run:
            out["wouldRemove"] += 1
        else:
            with db.transaction() as conn:
                if not _delete_run_record(conn, run_id, row):
                    out["kept"] += 1
                    continue
            out["removed"] += 1
            try:
                if run_dir.exists():
                    _rmtree_force(run_dir)
            except OSError as exc:
                out["errors"] += 1
                print("guanjia: runs gc remove failed %s: %s" % (run_id, exc), file=sys.stderr)
            session_key = row["session_key"] if row is not None else None
            _remove_session_entry(runs_root, session_key or run_id, out, dry_run)
        if len(out["examples"]) < _EXAMPLES_LIMIT:
            out["examples"].append(example)

    _gc_orphan_sessions(runs_root, out, dry_run, now=now)
    _sweep_run_workdirs(children, temp_cutoff, out, dry_run and not force_temp)
    _sweep_workflow_indexes(cwds, cutoff, out, dry_run)
    _sweep_workflow_copies([*cwds, *workflow_index.projects()], cutoff, out, dry_run)
    return out


def _session_referenced(conn, session_key: str) -> bool:
    return conn.execute(
        """SELECT 1 FROM runs WHERE session_key=? OR run_id=(
               SELECT last_run_id FROM sessions WHERE session_key=?) LIMIT 1""", (session_key, session_key),
    ).fetchone() is not None


def _remove_session_entry(runs_root: Path, session_key: str, out: dict, dry_run: bool) -> None:
    """回收无任何 run 引用的托管会话目录与 SQLite sessions 记录。"""
    ms_entry = runs_root / "managed-sessions" / session_key
    lock_file = runs_root / "managed-sessions" / (session_key + ".lock")
    with db.connect() as conn:
        has_row = conn.execute("SELECT 1 FROM sessions WHERE session_key=?", (session_key,)).fetchone() is not None
        if _session_referenced(conn, session_key):
            return
    if not ms_entry.exists() and not has_row:
        return
    if dry_run:
        out["wouldRemoveSessions"] += 1
        return

    try:
        with file_lock(lock_file):
            with db.transaction() as conn:
                if _session_referenced(conn, session_key):
                    return
                conn.execute("DELETE FROM sessions WHERE session_key=?", (session_key,))
            if ms_entry.exists():
                _rmtree_force(ms_entry)
            out["removedSessions"] += 1
    except OSError as exc:
        out["errors"] += 1
        print("guanjia: runs gc session removal failed %s: %s" % (ms_entry, exc), file=sys.stderr)


def _gc_orphan_sessions(runs_root: Path, out: dict, dry_run: bool, *, now: float | None = None) -> None:
    """清扫既无对应 run 行也过新鲜度门的孤儿 sessions 行与托管会话目录。"""
    now = time.time() if now is None else now
    ms_dir = Path(runs_root) / "managed-sessions"
    known_sessions = {}
    with db.connect() as conn:
        for row in conn.execute("SELECT session_key, updated_at FROM sessions").fetchall():
            known_sessions[row["session_key"]] = row["updated_at"]
    for session_key, updated_at in sorted(known_sessions.items()):
        if now - (updated_at or 0) < _ORPHAN_SWEEP_MIN_AGE_S:
            continue
        _remove_session_entry(runs_root, session_key, out, dry_run)
    if not ms_dir.is_dir():
        return
    try:
        for entry in sorted(ms_dir.iterdir()):
            if not entry.is_dir() or fs_safety.is_link_or_junction(entry):
                continue
            sid = entry.name
            if sid in known_sessions:
                continue
            try:
                if now - entry.stat().st_mtime < _ORPHAN_SWEEP_MIN_AGE_S:
                    continue
            except OSError as exc:
                out["errors"] += 1
                print("guanjia: runs gc orphan session stat failed %s: %s" % (entry, exc), file=sys.stderr)
                continue
            _remove_session_entry(runs_root, sid, out, dry_run)
    except OSError as exc:
        print("guanjia: runs gc orphan sessions failed: %s" % exc, file=sys.stderr)
        out["errors"] += 1


def _example_bucket(report: dict, payload: dict) -> None:
    if len(report["examples"]) < _EXAMPLES_LIMIT:
        report["examples"].append(payload)


def _is_evidence_name(name: str) -> bool:
    return name in _RUN_EVIDENCE_NAMES


def _run_temp_targets(run_dir: Path):
    dir_prefixes, log_prefixes = _temp_prefixes()
    for entry in run_dir.iterdir():
        name = entry.name
        if _is_evidence_name(name) or entry.is_symlink():
            continue
        if entry.is_dir() and dir_prefixes and name.startswith(dir_prefixes):
            yield entry
        elif entry.is_file() and ((log_prefixes and name.startswith(log_prefixes))
                                  or name.endswith(_RUN_TEMP_LOG_SUFFIXES)):
            yield entry
    browser = run_dir / "browser"
    if browser.is_dir() and not browser.is_symlink():
        for entry in browser.iterdir():
            if entry.name in _BROWSER_KEEP_NAMES or entry.name.endswith(".lock"):
                continue
            if entry.is_symlink() or not entry.is_file():
                continue
            yield entry


def _sweep_run_workdirs(children, cutoff: float, out: dict, dry_run: bool) -> None:
    report = {"examined": 0, "removed": 0, "wouldRemove": 0, "kept": 0, "errors": 0,
              "deferred": 0, "examples": []}
    out["workdirs"] = report
    for run_dir in children:
        if not run_dir.is_dir() or run_dir.name in RESERVED_NAMES:
            continue
        row = runs_store.get(run_dir.name)
        if row is not None and row["state"] in runs_store.LIVE_STATES:
            report["kept"] += 1
            continue
        report["examined"] += 1
        try:
            if run_dir.stat().st_mtime > cutoff:
                continue
            targets = list(_run_temp_targets(run_dir))
        except OSError as exc:
            report["errors"] += 1
            _example_bucket(report, {"runId": run_dir.name, "reason": "scan-failed",
                                     "detail": str(exc)})
            continue
        for target in targets:
            try:
                if target.stat().st_mtime > cutoff:
                    continue
            except OSError as exc:
                report["errors"] += 1
                _example_bucket(report, {"runId": run_dir.name, "reason": "stat-failed",
                                         "path": target.name, "detail": str(exc)})
                continue
            if not fs_safety.is_within(run_dir, target):
                report["errors"] += 1
                _example_bucket(report, {"runId": run_dir.name, "reason": "outside-run",
                                         "path": str(target)})
                continue
            if not dry_run and report["removed"] >= GC_DELETE_CAP_PER_TRIGGER:
                report["deferred"] += 1
                continue
            rel = "%s/%s" % (target.parent.name, target.name) \
                if target.parent != run_dir else target.name
            if dry_run:
                report["wouldRemove"] += 1
                _example_bucket(report, {"runId": run_dir.name, "path": rel,
                                         "reason": "dry-run"})
                continue
            try:
                if target.is_dir():
                    _rmtree_force(target)
                else:
                    target.unlink()
            except OSError as exc:
                report["errors"] += 1
                report["kept"] += 1
                _example_bucket(report, {"runId": run_dir.name, "path": rel,
                                         "reason": "remove-failed", "detail": str(exc)})
                print("guanjia: runs gc workdir remove failed %s: %s" % (target, exc),
                      file=sys.stderr)
                continue
            report["removed"] += 1
            _example_bucket(report, {"runId": run_dir.name, "path": rel})


def _workflow_owner_cwds(path: Path) -> list:
    for part in (path, *path.parents):
        if part.name.startswith(_WORKFLOW_DIR_PREFIX):
            return [part, part.parent]
    return []


def _workspace_cwds(db_rows) -> list:
    """从 SQLite runs 表提取去重且仍存在的项目 cwd。"""
    cwds = {}
    raw_paths = [row["cwd"] for row in db_rows if row["cwd"]]
    for raw in raw_paths:
        if not isinstance(raw, str) or not raw.strip() or not os.path.isabs(raw):
            continue
        try:
            cwd = Path(raw).resolve()
        except OSError:
            continue
        if not cwd.is_dir():
            continue
        for candidate in (cwd, *_workflow_owner_cwds(cwd)):
            if candidate.is_dir():
                cwds.setdefault(os.path.normcase(str(candidate)), candidate)
    return list(cwds.values())


def _summary_terminal(summary: dict) -> bool:
    return bool(summary.get("error") or "verified" in summary
                or "incomplete" in summary or "failed" in summary
                or "blocked" in summary or "not_started" in summary)


def _workflow_index_drop_reason(entry: dict, cutoff: float) -> str | None:
    raw = entry.get("stateDir")
    if not isinstance(raw, str) or not raw.strip():
        return "stateDir-unset"
    state_dir = Path(raw)
    if not state_dir.is_dir():
        return "stateDir-missing"
    summary = read_json_dict(state_dir / "workflow-summary.json")
    if not summary or not _summary_terminal(summary):
        return None
    finished = iso_epoch(summary.get("finished_at"))
    if finished is None or finished > cutoff:
        return None
    pid, created = process_identity.read_runner_identity(state_dir / "runner.pid")
    if pid and process_identity.is_alive(pid, created):
        return None
    return "summary-expired"


def _filter_index_items(items: list, cutoff: float):
    keep, dropped = [], []
    for entry in items:
        if not isinstance(entry, dict):
            keep.append(entry)
            continue
        reason = _workflow_index_drop_reason(entry, cutoff)
        if reason is None:
            keep.append(entry)
        else:
            dropped.append((entry, reason))
    return keep, dropped


def _sweep_workflow_indexes(cwds, cutoff: float, out: dict, dry_run: bool) -> None:
    report = {"examined": 0, "removed": 0, "wouldRemove": 0, "kept": 0, "errors": 0, "examples": []}
    out["workflowIndexes"] = report
    projects = {os.path.normcase(str(Path(cwd).resolve())): Path(cwd)
                for cwd in [*cwds, *workflow_index.projects()]}
    for cwd in projects.values():
        try:
            result = workflow_index.prune(
                cwd, lambda items: _filter_index_items(items, cutoff), dry_run=dry_run,
            )
        except (OSError, ValueError) as exc:
            report["errors"] += 1
            _example_bucket(report, {"cwd": str(cwd), "reason": "unreadable", "detail": str(exc)})
            continue
        if result is None:
            continue
        keep, dropped = result
        report["examined"] += 1
        report["kept"] += len(keep)
        report["wouldRemove" if dry_run else "removed"] += len(dropped)
        for entry, reason in dropped[:_EXAMPLES_LIMIT]:
            _example_bucket(report, {"cwd": str(cwd), "reason": reason, "workflowId": entry.get("workflowId")})


def _remove_workflow_copy(path: Path) -> None:
    pointer = path / ".git"
    if not pointer.is_file():
        _rmtree_force(path)
        return
    prefix, _, raw = pointer.read_text(encoding="utf-8").strip().partition(":")
    if prefix != "gitdir" or not raw.strip():
        raise ValueError(f"无效的 Git 工作树指针: {pointer}")
    gitdir = (path / raw.strip()).resolve()
    if gitdir.parent.name != "worktrees":
        raise ValueError(f"Git 工作树目录无效: {gitdir}")
    subprocess.run(
        ["git", "--git-dir", str(gitdir.parent.parent), "worktree", "remove", "--force", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=True,
    )


def _expired_workflow(state_dir: Path, cutoff: float) -> bool:
    summary_path = state_dir / "workflow-summary.json"
    summary = read_json_dict(summary_path)
    finished = iso_epoch(summary.get("finished_at"))
    if (finished is None or finished > cutoff or "verified" not in summary
            or any(summary.get(key) for key in ("error", "in_flight", "needs_review", "needs_escalation"))):
        return False
    state_path = state_dir / "orchestrator-state.json"
    state = read_json_dict(state_path)
    tasks = state.get("tasks")
    if not isinstance(tasks, dict) or state_path.stat().st_mtime > summary_path.stat().st_mtime:
        return False
    for task in tasks.values():
        if not isinstance(task, dict) or task.get("status") in ("dispatched", "submitted"):
            return False
        if str(task.get("error") or "").startswith("E_EXECUTION_UNKNOWN"):
            row = runs_store.get(task.get("run_id"))
            if row is not None and row["finished_at"] is None:
                return False
    return True


def _sweep_workflow_copies(cwds, cutoff: float, out: dict, dry_run: bool) -> None:
    from .workflow_runner import _single_flight, _WorkflowAlreadyRunning

    report = {"examined": 0, "removed": 0, "wouldRemove": 0, "kept": 0, "errors": 0, "examples": []}
    out["workflowCopies"] = report
    projects = {os.path.normcase(str(Path(cwd).resolve())): Path(cwd) for cwd in cwds}
    for cwd in projects.values():
        try:
            state_dirs = sorted(p for p in Path(cwd).glob(_WORKFLOW_DIR_PREFIX + "*")
                                if p.is_dir() and not fs_safety.is_link_or_junction(p))
        except OSError as exc:
            report["errors"] += 1
            _example_bucket(report, {"cwd": str(cwd), "reason": "scan-failed",
                                     "detail": str(exc)})
            continue
        for state_dir in state_dirs:
            copies_root = state_dir / "workcopies"
            if not copies_root.is_dir() or fs_safety.is_link_or_junction(copies_root):
                continue
            try:
                with _single_flight(state_dir):
                    if _expired_workflow(state_dir, cutoff):
                        _sweep_workflow_copy_dirs(copies_root, report, dry_run)
            except _WorkflowAlreadyRunning:
                continue
            except (OSError, ValueError) as exc:
                report["errors"] += 1
                _example_bucket(report, {"stateDir": state_dir.name, "reason": "scan-failed",
                                         "detail": str(exc)})


def _sweep_workflow_copy_dirs(copies_root: Path, report: dict, dry_run: bool) -> None:
    state_dir = copies_root.parent.name
    for copy_dir in sorted(p for p in copies_root.iterdir() if p.is_dir()):
        report["examined"] += 1
        entry = {"stateDir": state_dir, "copy": copy_dir.name}
        if fs_safety.is_link_or_junction(copy_dir) or not fs_safety.is_within(copies_root, copy_dir):
            report["kept"] += 1
            _example_bucket(report, {**entry, "reason": "kept-outside-copy-root"})
            continue
        if not dry_run:
            try:
                _remove_workflow_copy(copy_dir)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                report["errors"] += 1
                report["kept"] += 1
                detail = getattr(exc, "stderr", None) or str(exc)
                _example_bucket(report, {**entry, "reason": "remove-failed", "detail": detail})
                print(f"guanjia: runs gc workcopy remove failed {copy_dir}: {detail}", file=sys.stderr)
                continue
        report["wouldRemove" if dry_run else "removed"] += 1
        _example_bucket(report, {**entry, **({"reason": "dry-run"} if dry_run else {})})


def _gc_events(norm_root: str, cutoff: float, out: dict, dry_run: bool) -> None:
    """清理已 ack 且超保留窗的 SQLite run_events 终态通知事件。"""
    report = {"examined": 0, "removed": 0, "wouldRemove": 0, "kept": 0, "errors": 0, "examples": []}
    out["consumedNotifications"] = report
    consumed = []
    with db.connect() as conn:
        rows = conn.execute(
            """SELECT e.event_id, e.run_id, e.acked_at, r.run_root
               FROM run_events e JOIN runs r ON r.run_id = e.run_id
               WHERE e.kind LIKE 'turn_%'"""
        ).fetchall()
    for row in rows:
        if _norm_root(Path(row["run_root"])) != norm_root:
            continue
        report["examined"] += 1
        acked = row["acked_at"]
        if acked is None or acked > cutoff:
            report["kept"] += 1
            continue
        consumed.append((row["event_id"],))
        _example_bucket(report, {"eventId": row["event_id"], "runId": row["run_id"], "reason": "consumed"})
    if consumed and not dry_run:
        with db.transaction() as conn:
            conn.executemany("DELETE FROM run_events WHERE event_id=?", consumed)
    report["wouldRemove" if dry_run else "removed"] = len(consumed)
    if consumed:
        out["wouldRemoveNotifications" if dry_run else "removedNotifications"] = len(consumed)


def maybe_auto_collect(runs_root, *, now: float | None = None) -> dict | None:
    runs_root = Path(runs_root)
    if not runs_root.is_dir():
        return None
    now = time.time() if now is None else now
    with db.transaction() as conn:
        state = db.read_kv_object(conn, GC_STATE_KEY)
        last = state.get("lastTriggerAt")
        if isinstance(last, (int, float)) and now - last < GC_MIN_INTERVAL_SECONDS:
            return None
        db.write_kv(conn, GC_STATE_KEY, {**state, "lastTriggerAt": now})
    dry_runs = state.get("dryRunCount")
    dry_runs = dry_runs if isinstance(dry_runs, int) and dry_runs >= 0 else 0
    if state.get("scopeVersion") != GC_SCOPE_VERSION:
        dry_runs = 0
    dry_run = dry_runs < 1
    result = collect_garbage(runs_root, dry_run=dry_run, force_temp=True)
    housekeeping_report = None
    last_housekeeping = state.get("lastHousekeepingAt")
    if (not isinstance(last_housekeeping, (int, float))
            or now - last_housekeeping >= HOUSEKEEPING_MIN_INTERVAL_SECONDS):
        housekeeping_report = _run_housekeeping(now, runs_root, dry_run)
        if not dry_run and not (housekeeping_report or {}).get("skippedLockBusy"):
            last_housekeeping = now
    if housekeeping_report is not None:
        result["housekeeping"] = housekeeping_report
    summary = {key: result.get(key) for key in
               ("examined", "removed", "wouldRemove", "removedSessions", "wouldRemoveSessions", "kept", "errors", "deferred")}
    finished = {
        "schema": GC_STATE_SCHEMA,
        "scopeVersion": GC_SCOPE_VERSION,
        "lastTriggerAt": now,
        "lastTriggerAtIso": now_iso(),
        "dryRunCount": dry_runs + (0 if result.get("skippedLockBusy") else 1),
        "lastMode": "dry-run" if dry_run else "delete",
        "lastHousekeepingAt": last_housekeeping,
        "lastResult": summary,
    }
    with db.transaction() as conn:
        if db.read_kv_object(conn, GC_STATE_KEY).get("lastTriggerAt") == now:
            db.write_kv(conn, GC_STATE_KEY, finished)
    print("guanjia: runs gc (%s): %s" % ("dry-run" if dry_run else "delete",
                                         json.dumps(summary, ensure_ascii=False)),
          file=sys.stderr)
    return {**result, "triggered": True}


def _run_housekeeping(now: float, runs_root: Path, dry_run: bool) -> dict:
    try:
        data_dir = runtime_config.data_dir()
        with file_lock(data_dir / "locks" / "runs-gc.lock", timeout_s=5.0):
            return housekeeping.run_housekeeping(data_dir, runs_root, now=now, dry_run=dry_run)
    except TimeoutError:
        return {"dryRun": bool(dry_run), "errors": 0, "removed": 0, "wouldRemove": 0, "skippedLockBusy": True}
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        return {"dryRun": bool(dry_run), "removed": 0, "errors": 1,
                "detail": "%s: %s" % (type(exc).__name__, exc)}
