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
from pathlib import Path

from . import db, fs_safety, housekeeping, process_identity, runs_store, runtime_config, workflow_index
from .fs_safety import read_json_dict
from .recovery import CANCEL_GRACE_SECONDS
from .storage import RESERVED_RUNS_NAMES as RESERVED_NAMES
from .storage import file_lock, iso_epoch, now_iso

GC_STATE_KEY = "gc.runs"
GC_STATE_SCHEMA = "butler-runs-gc/1"
GC_SCOPE_VERSION = 7  # 迁移至 guanjia.db 单一事实源，范围变更重置 dryRunCount 灰度
GC_MIN_INTERVAL_SECONDS = 3600
TEMP_WORKDIR_MAX_AGE_SECONDS = 2 * 3600
UNKNOWN_ORPHAN_MAX_AGE_SECONDS = 24 * 3600
_ORPHAN_SWEEP_MIN_AGE_S = 3600  # 避开 reserve 先落会话记录再入库 run 的窄窗口
GC_DELETE_CAP_PER_TRIGGER = 100
CANCEL_REQUEST_FILENAME = "cancel-request.json"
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
    CANCEL_REQUEST_FILENAME,
})
_RUN_EVIDENCE_PREFIXES = ("steer-",)
_BROWSER_KEEP_NAMES = frozenset({"evidence.json", "journal.json", "reply.md"})
_WORKFLOW_DIR_PREFIX = ".butler-workflow-"
HOUSEKEEPING_MIN_INTERVAL_SECONDS = 86400
_EXAMPLES_LIMIT = 10


# ---------------------------------------------------------------------------
# 安全判定（SQLite 单一事实源 + 进程探活 fail-closed）
# ---------------------------------------------------------------------------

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
    except Exception:
        return True


def _cancel_pending(row, run_dir: Path, now: float) -> bool:
    """未决取消保护：刚请求停止且未过宽限、或临时取消信号文件尚未到期时留给 recovery 定案。"""
    if row is not None and row["cancel_state"] and row["cancel_state"] != "confirmed":
        req_at = row["cancel_requested_at"]
        if req_at is None or now - req_at < CANCEL_GRACE_SECONDS:
            return True
    request_path = run_dir / CANCEL_REQUEST_FILENAME
    if not request_path.is_file():
        return False
    request = read_json_dict(request_path)
    requested = iso_epoch(request.get("requestedAt"))
    if requested is None:
        try:
            requested = request_path.stat().st_mtime
        except OSError:
            return True
    return now - requested < CANCEL_GRACE_SECONDS


def _failure_evidence(conn, row) -> str | None:
    """unknown 终态是否有明确失败/未送达证据（有则按 cutoff 回收，无则按 24h 僵尸兜底窗）。"""
    facts = runs_store.decode(row["facts_json"])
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


def _row_candidate(conn, row, run_dir: Path, cutoff: float, orphan_cutoff: float,
                   now: float, pid_source) -> dict | None:
    if _runner_alive(row, pid_source):
        return None
    state = row["state"]
    finished = row["finished_at"]
    if finished is None:
        if _cancel_pending(row, run_dir, now):
            return None
        anchor = row["heartbeat_at"] or row["updated_at"] or row["created_at"]
        if anchor > orphan_cutoff:
            return None
        return {"dispatchState": state or "unknown", "ageEpoch": anchor,
                "backend": row["backend"], "evidence": "orphan-timeout"}
    if state == "unknown":
        if _cancel_pending(row, run_dir, now):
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
    if finished > cutoff:
        return None
    return {"dispatchState": state or "unknown", "ageEpoch": finished,
            "backend": row["backend"], "evidence": None}


def _untracked_dir_candidate(run_dir: Path, orphan_cutoff: float, now: float) -> dict | None:
    """数据库无记录的游离目录（如中断写入）：按 24 小时僵尸窗兜底回收。"""
    if _cancel_pending(None, run_dir, now):
        return None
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


# ---------------------------------------------------------------------------
# collect_garbage：主入口
# ---------------------------------------------------------------------------

_rmtree_force = fs_safety.rmtree_force


def _fresh_eligible(conn, run_id: str, previous_row, run_dir: Path, cutoff: float,
                    orphan_cutoff: float, pid_source) -> tuple[bool, str | None]:
    fresh = runs_store.get(run_id, conn=conn)
    if previous_row is None:
        if fresh is not None:
            return False, None
        return _untracked_dir_candidate(run_dir, orphan_cutoff, time.time()) is not None, None
    if fresh is None:
        return False, None
    same_identity = (
        (fresh["runner_pid"], fresh["runner_create_time"])
        == (previous_row["runner_pid"], previous_row["runner_create_time"])
    )
    if _row_candidate(
        conn, fresh, run_dir, cutoff, orphan_cutoff, time.time(),
        pid_source if same_identity else None,
    ) is None:
        return False, None
    return True, fresh["session_key"]


def collect_garbage(runs_root, *, older_than_days: float = 1, dry_run: bool = False,
                    force_temp: bool = False) -> dict:
    """回收满足安全条件的已定态 run、关联 managed-sessions 及可弃临时产物（按 cap 分批）。"""
    runs_root = Path(runs_root)
    now = time.time()
    out = {"examined": 0, "removed": 0, "removedSessions": 0, "kept": 0,
           "examples": [], "dryRun": bool(dry_run), "errors": 0, "deferred": 0}
    cutoff = now - older_than_days * 86400
    orphan_cutoff = now - UNKNOWN_ORPHAN_MAX_AGE_SECONDS
    temp_cutoff = now - TEMP_WORKDIR_MAX_AGE_SECONDS
    norm_root = _norm_root(runs_root)

    try:
        children = sorted(runs_root.iterdir()) if runs_root.is_dir() else []
    except OSError:
        children = []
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
            verdict = (_row_candidate(conn, row, run_dir, cutoff, orphan_cutoff, now, pid_source)
                       if row is not None else _untracked_dir_candidate(run_dir, orphan_cutoff, now))
            if verdict is None:
                out["kept"] += 1
            else:
                candidates.append((run_id, row, run_dir, verdict))
        cwds = _workspace_cwds(db_rows.values(), children)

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
            out["removed"] += 1
        else:
            session_key = None
            with db.transaction() as conn:
                eligible, session_key = _fresh_eligible(
                    conn, run_id, row, run_dir, cutoff, orphan_cutoff, pid_source
                )
                if not eligible:
                    out["kept"] += 1
                    continue
                if run_dir.exists():
                    try:
                        _rmtree_force(run_dir)
                    except OSError as exc:
                        out["errors"] += 1
                        out["kept"] += 1
                        print("guanjia: runs gc remove failed %s: %s" % (run_id, exc), file=sys.stderr)
                        continue
                if row is not None:
                    conn.execute("DELETE FROM run_events WHERE run_id=?", (run_id,))
                    conn.execute("DELETE FROM attempts WHERE run_id=?", (run_id,))
                    conn.execute("DELETE FROM runs WHERE run_id=?", (run_id,))
            out["removed"] += 1
            _remove_session_entry(runs_root, session_key or run_id, out, dry_run)
        if len(out["examples"]) < _EXAMPLES_LIMIT:
            out["examples"].append(example)

    _gc_orphan_sessions(runs_root, out, dry_run, now=now)
    _sweep_run_workdirs(children, temp_cutoff, out, dry_run and not force_temp)
    _sweep_workflow_indexes(cwds, cutoff, out, dry_run)
    _sweep_workflow_copies(cwds, cutoff, out, dry_run)
    return out


def _session_referenced(session_key: str) -> bool:
    with db.connect() as conn:
        row = conn.execute("SELECT last_run_id FROM sessions WHERE session_key=?", (session_key,)).fetchone()
        if conn.execute("SELECT 1 FROM runs WHERE session_key=? LIMIT 1", (session_key,)).fetchone():
            return True
        if row is not None and row["last_run_id"]:
            return conn.execute("SELECT 1 FROM runs WHERE run_id=? LIMIT 1", (row["last_run_id"],)).fetchone() is not None
        return False


def _remove_session_entry(runs_root: Path, session_key: str, out: dict, dry_run: bool) -> None:
    """回收无任何 run 引用的托管会话目录与 SQLite sessions 记录。"""
    ms_entry = runs_root / "managed-sessions" / session_key
    lock_file = runs_root / "managed-sessions" / (session_key + ".lock")
    with db.connect() as conn:
        has_row = conn.execute("SELECT 1 FROM sessions WHERE session_key=?", (session_key,)).fetchone() is not None

    if not ms_entry.exists() and not has_row:
        return
    if _session_referenced(session_key):
        return
    if dry_run:
        out["removedSessions"] += 1
        return

    def _purge() -> None:
        if _session_referenced(session_key):
            return
        home_removed = True
        if ms_entry.exists():
            try:
                _rmtree_force(ms_entry)
                out["removedSessions"] += 1
            except OSError as exc:
                home_removed = False
                print("guanjia: runs gc session home remove failed %s: %s"
                      % (ms_entry, exc), file=sys.stderr)
        if home_removed:
            with db.transaction() as conn:
                if conn.execute("SELECT 1 FROM runs WHERE session_key=? LIMIT 1", (session_key,)).fetchone() is None:
                    cur = conn.execute("DELETE FROM sessions WHERE session_key=?", (session_key,))
                    if cur.rowcount and not ms_entry.exists():
                        pass

    try:
        if ms_entry.exists() or lock_file.exists():
            ms_entry.parent.mkdir(parents=True, exist_ok=True)
            with file_lock(lock_file):
                _purge()
            try:
                if lock_file.is_file():
                    lock_file.unlink()
            except OSError:
                pass
        else:
            _purge()
            if has_row:
                out["removedSessions"] += 1
    except OSError as exc:
        print("guanjia: runs gc session lock failed %s: %s" % (lock_file, exc), file=sys.stderr)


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
            except OSError:
                pass
            _remove_session_entry(runs_root, sid, out, dry_run)
    except OSError as exc:
        print("guanjia: runs gc orphan sessions failed: %s" % exc, file=sys.stderr)
        out["errors"] += 1


# ---------------------------------------------------------------------------
# 第一层回收：run 内临时产物 / 已确认事件 / 过期索引 / 可丢弃工作流副本
# ---------------------------------------------------------------------------

def _example_bucket(report: dict, payload: dict) -> None:
    if len(report["examples"]) < _EXAMPLES_LIMIT:
        report["examples"].append(payload)


def _is_evidence_name(name: str) -> bool:
    return name in _RUN_EVIDENCE_NAMES or name.startswith(_RUN_EVIDENCE_PREFIXES)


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
    report = {"examined": 0, "removed": 0, "kept": 0, "errors": 0,
              "deferred": 0, "examples": []}
    out["workdirs"] = report
    for run_dir in children:
        if not run_dir.is_dir() or run_dir.name in RESERVED_NAMES:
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
                report["removed"] += 1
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


def _workspace_cwds(db_rows, children) -> list:
    """从 SQLite runs 表提取去重且仍存在的项目 cwd。"""
    cwds = {}
    raw_paths = [row["cwd"] for row in db_rows if row["cwd"]]
    for child in children:
        if child.is_dir() and child.name not in RESERVED_NAMES and (child / "order.json").is_file():
            raw = read_json_dict(child / "order.json").get("cwd")
            if isinstance(raw, str):
                raw_paths.append(raw)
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
    report = {"examined": 0, "removed": 0, "kept": 0, "errors": 0, "examples": []}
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
        report["removed"] += len(dropped)
        for entry, reason in dropped[:_EXAMPLES_LIMIT]:
            _example_bucket(report, {"cwd": str(cwd), "reason": reason, "workflowId": entry.get("workflowId")})


def _git_worktree_remove(path: Path) -> bool:
    pointer = path / ".git"
    try:
        if not pointer.is_file():
            return False
        text = pointer.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return False
    if not text.startswith("gitdir:"):
        return False
    gitdir = Path(text.partition(":")[2].strip())
    if not gitdir.is_absolute():
        gitdir = (path / gitdir).resolve()
    if gitdir.parent.name != "worktrees":
        return False
    repo_root = gitdir.parent.parent.parent
    try:
        result = subprocess.run(["git", "-C", str(repo_root), "worktree", "remove",
                                 "--force", str(path)], capture_output=True, text=True,
                                timeout=120,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode == 0:
        return True
    try:
        subprocess.run(["git", "-C", str(repo_root), "worktree", "prune"],
                       capture_output=True, text=True, timeout=120,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def _copy_drop_reason(copy_dir: Path, delivered_path: str) -> str | None:
    try:
        empty = not any(p.is_file() and p.name != ".git" for p in copy_dir.rglob("*"))
    except OSError:
        return "kept-unreadable"
    if empty:
        return None
    if not delivered_path:
        return "kept-deliverable-unverified"
    try:
        delivered = Path(delivered_path).resolve()
    except OSError:
        return "kept-deliverable-unverified"
    if not delivered.exists():
        return "kept-deliverable-unverified"
    if fs_safety.is_within(copy_dir, delivered):
        return "kept-deliverable-inside-copy"
    return None


def _sweep_workflow_copies(cwds, cutoff: float, out: dict, dry_run: bool) -> None:
    report = {"examined": 0, "removed": 0, "kept": 0, "errors": 0, "examples": []}
    out["workflowCopies"] = report
    for cwd in cwds:
        try:
            state_dirs = sorted(p for p in Path(cwd).glob(_WORKFLOW_DIR_PREFIX + "*")
                                if p.is_dir() and not p.is_symlink())
        except OSError as exc:
            report["errors"] += 1
            _example_bucket(report, {"cwd": str(cwd), "reason": "scan-failed",
                                     "detail": str(exc)})
            continue
        for state_dir in state_dirs:
            try:
                if state_dir.stat().st_mtime > cutoff:
                    continue
            except OSError as exc:
                report["errors"] += 1
                _example_bucket(report, {"stateDir": state_dir.name,
                                         "reason": "stat-failed", "detail": str(exc)})
                continue
            copies_root = state_dir / "workcopies"
            if not copies_root.is_dir():
                continue
            try:
                copies = sorted(p for p in copies_root.iterdir() if p.is_dir())
            except OSError as exc:
                report["errors"] += 1
                _example_bucket(report, {"stateDir": state_dir.name,
                                         "reason": "scan-failed", "detail": str(exc)})
                continue
            summary = read_json_dict(state_dir / "workflow-summary.json")
            final = summary.get("final_delivery") if summary else None
            delivered = str((final or {}).get("delivered_path") or "").strip() \
                if isinstance(final, dict) else ""
            for copy_dir in copies:
                report["examined"] += 1
                if copy_dir.is_symlink():
                    report["kept"] += 1
                    _example_bucket(report, {"stateDir": state_dir.name,
                                             "copy": copy_dir.name, "reason": "kept-symlink"})
                    continue
                if not fs_safety.is_within(state_dir, copy_dir):
                    report["errors"] += 1
                    _example_bucket(report, {"stateDir": state_dir.name,
                                             "copy": str(copy_dir), "reason": "outside-stateDir"})
                    continue
                if not summary:
                    report["kept"] += 1
                    _example_bucket(report, {"stateDir": state_dir.name,
                                             "copy": copy_dir.name,
                                             "reason": "kept-summary-unreadable"})
                    continue
                reason = _copy_drop_reason(copy_dir, delivered)
                if reason is not None:
                    report["kept"] += 1
                    _example_bucket(report, {"stateDir": state_dir.name,
                                             "copy": copy_dir.name, "reason": reason})
                    continue
                if dry_run:
                    report["removed"] += 1
                    _example_bucket(report, {"stateDir": state_dir.name,
                                             "copy": copy_dir.name, "reason": "dry-run"})
                    continue
                try:
                    if not _git_worktree_remove(copy_dir):
                        _rmtree_force(copy_dir)
                except OSError as exc:
                    report["errors"] += 1
                    report["kept"] += 1
                    _example_bucket(report, {"stateDir": state_dir.name,
                                             "copy": copy_dir.name,
                                             "reason": "remove-failed", "detail": str(exc)})
                    print("guanjia: runs gc workcopy remove failed %s: %s" % (copy_dir, exc),
                          file=sys.stderr)
                    continue
                report["removed"] += 1
                _example_bucket(report, {"stateDir": state_dir.name, "copy": copy_dir.name})


def _gc_events(norm_root: str, cutoff: float, out: dict, dry_run: bool) -> None:
    """清理已 ack 且超保留窗的 SQLite run_events 终态通知事件。"""
    report = {"examined": 0, "removed": 0, "kept": 0, "errors": 0, "examples": []}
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
    report["removed"] = len(consumed)
    if consumed:
        out["removedNotifications"] = len(consumed)


def maybe_auto_collect(runs_root, *, now: float | None = None) -> dict | None:
    runs_root = Path(runs_root)
    if not runs_root.is_dir():
        return None
    now = time.time() if now is None else now
    with db.transaction() as conn:
        state = db.read_kv(conn, GC_STATE_KEY, {})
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
        last_housekeeping = now
    if housekeeping_report is not None:
        result["housekeeping"] = housekeeping_report
    summary = {key: result.get(key) for key in
               ("examined", "removed", "removedSessions", "kept", "errors", "deferred")}
    finished = {
        "schema": GC_STATE_SCHEMA,
        "scopeVersion": GC_SCOPE_VERSION,
        "lastTriggerAt": now,
        "lastTriggerAtIso": now_iso(),
        "dryRunCount": dry_runs + 1,
        "lastMode": "dry-run" if dry_run else "delete",
        "lastHousekeepingAt": last_housekeeping,
        "lastResult": summary,
    }
    with db.transaction() as conn:
        if db.read_kv(conn, GC_STATE_KEY, {}).get("lastTriggerAt") == now:
            db.write_kv(conn, GC_STATE_KEY, finished)
    print("guanjia: runs gc (%s): %s" % ("dry-run" if dry_run else "delete",
                                         json.dumps(summary, ensure_ascii=False)),
          file=sys.stderr)
    return {**result, "triggered": True}


def _run_housekeeping(now: float, runs_root: Path, dry_run: bool) -> dict:
    try:
        return housekeeping.run_housekeeping(runtime_config.data_dir(), runs_root,
                                             now=now, dry_run=dry_run)
    except Exception as exc:
        print("guanjia: housekeeping failed: %r" % exc, file=sys.stderr)
        return {"dryRun": bool(dry_run), "removed": 0, "errors": 1,
                "detail": "%s: %s" % (type(exc).__name__, exc)}
