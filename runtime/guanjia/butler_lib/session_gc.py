# -*- coding: utf-8 -*-
"""butler_lib.session_gc — 执行者隔离档案内过期会话/日志/缓存的回收（不触碰凭据与在途引用）。"""
from __future__ import annotations

import json
import stat
import time
from dataclasses import dataclass
from pathlib import Path

from . import db, fs_safety, process_usage, runs_store
from .storage import now_iso

RETRY_KEY = "gc.session_retry"
RETRY_SCHEMA = "butler-session-gc-retry/1"
EXAMPLES_LIMIT = 10

# native-accounts uses product IDs directly.
NATIVE_ACCOUNT_BACKENDS = frozenset({
    "antigravity", "zcode", "qoder", "qoder_cn", "qoderwork_cn",
    "codex", "workbuddy", "workbuddy_ai",
})

AGY_CLI = Path(".gemini") / "antigravity-cli"
# 文件存储 marker 是 Antigravity 登录态的一部分（存在才免 keyring），不可当缓存删。
AGY_CACHE_KEEP = ("antigravity-keyring-unavailable",)


@dataclass(frozen=True)
class _Candidate:
    """单个待判定条目：path 是删除单位（文件或整棵会话目录）。"""

    path: Path
    backend: str
    kind: str
    newest: float | None
    sid: str | None = None
    profile: str | None = None


_read_json = fs_safety.read_json_dict
_is_link = fs_safety.is_link_or_junction
_newest_mtime = fs_safety.newest_mtime
_os_reason = fs_safety.os_reason
_rmtree_force = fs_safety.rmtree_force


def _iter_files(directory: Path) -> list:
    if not directory.is_dir() or _is_link(directory):
        return []
    try:
        return sorted(
            path for path, meta in fs_safety.tree_entries(directory) if stat.S_ISREG(meta.st_mode)
        )
    except OSError:
        return []


class _Context:
    def __init__(self, data_dir: Path, runs_root: Path, *, older_than_days: float,
                 dry_run: bool, now: float, pid_source):
        self.data_dir = Path(data_dir).resolve()
        self.runs_root = Path(runs_root).resolve()
        self.older_than_days = float(older_than_days)
        self.now = float(now)
        self.cutoff = self.now - self.older_than_days * 86400
        self.dry_run = bool(dry_run)
        self.pid_source = pid_source
        self.allowed_roots = tuple(
            root for root in (self.data_dir / "native-accounts", self.runs_root / "managed-sessions")
            if root is not None)
        self.report = _new_report(self.dry_run)
        self.refs = _References()
        self.ledger = []
        self._processes = None
        self._processes_loaded = False
        self._busy_cache = {}
        self._notes = []

    # -- 引用与进程 ---------------------------------------------------------
    def collect_references(self) -> None:
        self.refs = _scan_references(self.runs_root, self.data_dir)
        self._notes.extend(self.refs.notes)

    def processes(self) -> list | None:
        if not self._processes_loaded:
            source = self.pid_source if self.pid_source is not None else process_usage.usage_snapshot
            self._processes = source()
            self._processes_loaded = True
            if self._processes is None:
                self.note("Process snapshot unavailable")
        return self._processes

    def profile_busy(self, profile: Path, backend_dir: str) -> bool:
        key = (backend_dir, str(profile))
        if key not in self._busy_cache:
            self._busy_cache[key] = process_usage.profile_usage(
                backend_dir, profile, self.processes()
            ) is not None
        return self._busy_cache[key]

    def stats(self, backend: str) -> dict:
        return self.report["backends"].setdefault(
            backend, {"examined": 0, "removed": 0, "kept": 0, "errors": 0})

    def count(self, backend: str, field: str, value: int = 1) -> None:
        self.stats(backend)[field] += value
        self.report[field] += value

    def example(self, candidate: _Candidate, verdict: str, reason: str | None = None) -> None:
        if len(self.report["examples"]) >= EXAMPLES_LIMIT:
            return
        age = (None if candidate.newest is None
               else round(max(self.now - candidate.newest, 0) / 86400, 1))
        row = {"backend": candidate.backend, "kind": candidate.kind,
               "path": str(candidate.path), "ageDays": age, "verdict": verdict}
        if reason:
            row["reason"] = reason
        self.report["examples"].append(row)

    def note(self, text: str) -> None:
        if text not in self.report["notes"]:
            self.report["notes"].append(text)

    # -- 安全判定 -----------------------------------------------------------
    def unsafe_reason(self, path: Path) -> str | None:
        if _is_link(path):
            return "symbolic link/junction"
        try:
            resolved = path.resolve(strict=False)
        except (OSError, RuntimeError):
            return "unresolvable path"
        inside = False
        for root in self.allowed_roots:
            try:
                root_resolved = root.resolve()
            except (OSError, RuntimeError):
                continue
            if resolved == root_resolved:
                return "refuses to delete the scope root"
            if resolved.is_relative_to(root_resolved):
                inside = True
                break
        return None if inside else "outside allowed roots"

    # -- 判定 + 删除 --------------------------------------------------------
    def consider(self, candidate: _Candidate, protected: str | None = None) -> None:
        backend = candidate.backend
        self.count(backend, "examined")
        if protected:
            self.count(backend, "kept")
            return
        if candidate.newest is None:
            self.count(backend, "kept")
            return
        if candidate.newest > self.cutoff:
            self.count(backend, "kept")
            return
        reason = self.unsafe_reason(candidate.path)
        if reason:
            self.count(backend, "errors")
            self.count(backend, "kept")
            self.example(candidate, "rejected", reason)
            return
        if self.dry_run:
            self.count(backend, "removed")
            self.example(candidate, "removed")
            return
        try:
            if candidate.path.is_dir():
                _rmtree_force(candidate.path)
            else:
                candidate.path.unlink()
        except OSError as exc:
            detail = _os_reason(exc)
            self.count(backend, "errors")
            self.count(backend, "kept")
            self.queue(candidate, detail)
            self.example(candidate, "failed", detail)
            return
        self.count(backend, "removed")
        self.example(candidate, "removed")
        self.drop_ledger(candidate.path)

    # -- 重试台账 -----------------------------------------------------------
    def load_ledger(self) -> None:
        raw = db.get_kv(RETRY_KEY, {"entries": []}, base_dir=self.data_dir)
        self.ledger = [entry for entry in raw["entries"]
                       if isinstance(entry, dict) and isinstance(entry.get("path"), str)]

    def save_ledger(self) -> None:
        payload = {"schema": RETRY_SCHEMA, "updatedAt": now_iso(), "entries": self.ledger}
        db.set_kv(RETRY_KEY, payload, base_dir=self.data_dir)

    def queue(self, candidate: _Candidate, reason: str) -> None:
        for entry in self.ledger:
            if entry.get("path") == str(candidate.path):
                entry.update(reason=reason, at=now_iso(), backend=candidate.backend,
                             kind=candidate.kind, sid=candidate.sid, profile=candidate.profile)
                return
        self.ledger.append({"path": str(candidate.path), "reason": reason, "at": now_iso(),
                            "backend": candidate.backend, "kind": candidate.kind,
                            "sid": candidate.sid, "profile": candidate.profile})

    def drop_ledger(self, path: Path) -> None:
        self.ledger = [entry for entry in self.ledger if entry.get("path") != str(path)]

    def _retry_allowed(self, entry: dict, path: Path) -> bool:
        """台账条目只允许落在本模块的清理面内，防止被篡改的台账扩大删除范围。"""
        backend = str(entry.get("backend") or "")
        if backend != "antigravity":
            return False  # 当前只有 Antigravity 会话条目会进入删除台账
        try:
            parts = path.resolve(strict=False).parts
        except (OSError, RuntimeError):
            return False
        return ".gemini" in parts and "antigravity-cli" in parts

    def retry_ledger(self) -> None:
        self.report["retried"] = 0
        if self.dry_run or not self.ledger:
            return
        remaining = []
        for entry in self.ledger:
            path = Path(entry["path"])
            candidate = _Candidate(path, str(entry.get("backend") or ""),
                                   str(entry.get("kind") or "session"),
                                   _newest_mtime(path) if path.exists() or path.is_symlink() else None,
                                   entry.get("sid"), entry.get("profile"))
            if not (path.exists() or path.is_symlink()):
                continue  # 已不存在：视为上轮已达成，条目出账
            if not self._retry_allowed(entry, path):
                entry["reason"] = "retry path outside cleanup scope"
                entry["at"] = now_iso()
                remaining.append(entry)
                self.report["errors"] += 1
                continue
            if self._protected(candidate):
                entry["reason"] = "protected"
                entry["at"] = now_iso()
                remaining.append(entry)
                continue
            reason = self.unsafe_reason(path)
            if reason:
                entry["reason"] = reason
                entry["at"] = now_iso()
                remaining.append(entry)
                self.count(candidate.backend, "errors")
                continue
            try:
                if path.is_dir():
                    _rmtree_force(path)
                else:
                    path.unlink()
            except OSError as exc:
                entry["reason"] = _os_reason(exc)
                entry["at"] = now_iso()
                remaining.append(entry)
                self.count(candidate.backend, "errors")
                continue
            self.report["retried"] += 1
            self.count(candidate.backend, "removed")
            self.example(candidate, "retried-removed")
        self.ledger = remaining

    def _protected(self, candidate: _Candidate) -> bool:
        if candidate.sid and candidate.sid in self.refs.sids:
            return True
        profile = candidate.profile
        if profile and profile in self.refs.profiles:
            return True
        return False


class _References:
    def __init__(self):
        self.sids = set()
        self.inflight_sessions = set()
        self.profiles = set()  # 受保护档案的 resolve 字符串
        self.notes = []


def _load_pools_for_gc(conn, data_dir: Path) -> dict:
    pools = _read_json(data_dir / "account-pools.json") if (data_dir / "account-pools.json").is_file() else {}
    if conn is not None:
        for row in conn.execute("SELECT backend, meta_json FROM account_pools").fetchall():
            pools.setdefault(row["backend"], []).append(json.loads(row["meta_json"]))
    return pools


def _scan_references(runs_root: Path, data_dir: Path) -> _References:
    """从 guanjia.db 收集受保护的 native 会话/账号：未定态或仍为续聊链头的 run。"""
    refs = _References()
    if not db.db_path(data_dir).is_file():
        return refs
    with db.connect(data_dir) as conn:
        pools = _load_pools_for_gc(conn, data_dir)
        heads = {
            row["last_run_id"]
            for row in conn.execute("SELECT last_run_id FROM sessions WHERE last_run_id IS NOT NULL").fetchall()
            if row["last_run_id"]
        }
        rows = conn.execute(
            """SELECT run_id, state, finished_at, session_key, backend, account,
                      native_session_id, order_json, receipt_json, result_meta_json
               FROM runs"""
        ).fetchall()
    for row in rows:
        in_flight = row["finished_at"] is None or row["state"] in ("queued", "running", "unknown")
        resumable_head = row["run_id"] in heads
        if not in_flight and not resumable_head:
            continue
        if in_flight and row["session_key"]:
            refs.inflight_sessions.add(row["session_key"])
        order = runs_store.decode(row["order_json"])
        receipt = runs_store.decode(row["receipt_json"])
        meta = runs_store.decode(row["result_meta_json"])
        backend = row["backend"] or order.get("backend") or receipt.get("backend")
        directory = backend if backend in NATIVE_ACCOUNT_BACKENDS else None
        for sid in (
            row["native_session_id"],
            receipt.get("native_session_id"),
            receipt.get("nativeSessionId"),
            receipt.get("conversationId"),
            order.get("nativeSessionId"),
            meta.get("native_session_id"),
        ):
            if isinstance(sid, str) and sid:
                refs.sids.add(sid)
        if directory is None:
            continue
        names = {
            value for value in (
                row["account"], order.get("account"), order.get("managedAccount"), receipt.get("account"),
            ) if isinstance(value, str) and value
        }
        for name in names:
            refs.profiles.add(str((data_dir / "native-accounts" / directory / name).resolve()))
        for entry in pools.get(str(backend)) or []:
            if not isinstance(entry, dict):
                continue
            account, profile = entry.get("account"), entry.get("nativeProfile")
            if account in names and isinstance(profile, str) and profile:
                refs.profiles.add(str((data_dir / "native-accounts" / directory / profile).resolve()))
    return refs


def _new_report(dry_run: bool) -> dict:
    return {"examined": 0, "removed": 0, "kept": 0, "errors": 0, "retryQueued": 0,
            "examples": [], "backends": {}, "notes": [], "dryRun": bool(dry_run)}


# ---------------------------------------------------------------------------
# 各执行者适配器
# ---------------------------------------------------------------------------

def _profile_dirs(ctx: _Context, backend_dir: str) -> list:
    root = ctx.data_dir / "native-accounts" / backend_dir
    if not root.is_dir() or _is_link(root):
        return []
    try:
        children = sorted(root.iterdir())
    except OSError as exc:
        ctx.report["errors"] += 1
        ctx.note(f"{backend_dir}: profile root unreadable ({_os_reason(exc)})")
        return []
    return [child for child in children if child.is_dir() and not _is_link(child)]


def _scan_antigravity(ctx: _Context) -> None:
    backend = "antigravity"
    for profile in _profile_dirs(ctx, backend):
        cli = profile / AGY_CLI
        if not cli.is_dir() or _is_link(cli):
            continue
        profile_key = str(profile)
        busy = ctx.profile_busy(profile, backend)
        conversation_dir = cli / "conversations"
        brain_dir = cli / "brain"
        sids = set()
        if conversation_dir.is_dir() and not _is_link(conversation_dir):
            try:
                for entry in conversation_dir.iterdir():
                    if ".db" in entry.name:
                        sids.add(entry.name.split(".db", 1)[0])
            except OSError:
                ctx.report["errors"] += 1
        if brain_dir.is_dir() and not _is_link(brain_dir):
            try:
                sids.update(child.name for child in brain_dir.iterdir()
                            if child.is_dir() and not _is_link(child))
            except OSError:
                ctx.report["errors"] += 1
        for sid in sorted(sids):
            members = [conversation_dir / f"{sid}.db",
                       conversation_dir / f"{sid}.db-shm",
                       conversation_dir / f"{sid}.db-wal",
                       brain_dir / sid]
            existing = [path for path in members if path.exists() or path.is_symlink()]
            if not existing:
                continue
            newest = None
            for path in existing:
                stamp = _newest_mtime(path)
                if stamp is not None:
                    newest = stamp if newest is None else max(newest, stamp)
            reason = ("profile in use" if busy
                      else "referenced by current run" if sid in ctx.refs.sids
                      else "profile referenced by current run" if profile_key in ctx.refs.profiles
                      else None)
            for path in existing:
                ctx.consider(_Candidate(path, backend, "session", newest, sid, profile_key), reason)
        for path in _iter_files(cli / "log"):
            if path.match("cli-*.log"):
                ctx.consider(_Candidate(path, backend, "log", _newest_mtime(path),
                                        None, profile_key), "profile in use" if busy else None)
        for folder, kind in (("crashes", "crash"), ("implicit", "implicit"),
                             ("cache", "cache"), ("presence", "presence")):
            for path in _iter_files(cli / folder):
                if folder == "cache" and path.name in AGY_CACHE_KEEP:
                    continue
                sid = path.stem if folder == "presence" and path.suffix == ".lock" else None
                reason = ("profile in use" if busy
                          else "session in use" if sid and sid in ctx.refs.sids
                          else None)
                ctx.consider(_Candidate(path, backend, kind, _newest_mtime(path), sid, profile_key),
                             reason)
        ctx.note("antigravity: conversation_summaries.db / jetbox_summaries_proto.pb "
                 "为跨会话共享文件，未做行级清理")
    ctx.note("antigravity: 保留 oauth token、.gemini/config、installation_id、builtin、updater")


def _scan_zcode(ctx: _Context) -> None:
    backend = "zcode"
    for profile in _profile_dirs(ctx, backend):
        db_dir = profile / ".zcode" / "cli" / "db"
        for path in _iter_files(db_dir):
            # 会话库是单一共享 SQLite：无经核验的离线行级删除路径，整库保留。
            ctx.consider(_Candidate(path, backend, "session-db", _newest_mtime(path),
                                    None, str(profile)), "no native delete capability")
    ctx.note("zcode: 会话库 .zcode/cli/db 为共享 SQLite，无经核验的离线删除路径"
             "（原生 deleteSession 需启动 app-server）；保留并记录")
    ctx.note("zcode: 保留 .zcode/v2 的凭据/配置/secret/telemetry")


def _scan_qoder(ctx: _Context) -> None:
    for backend in ("qoder_cn", "qoderwork_cn"):
        for profile in _profile_dirs(ctx, backend):
            for path in _iter_files(profile):
                ctx.consider(_Candidate(path, backend, "shared-snapshot",
                                        _newest_mtime(path), None, str(profile)),
                             "shared credential snapshot")
    ctx.note("qoder_cn/qoderwork_cn: 共享快照只保留 auth/Local State/lock，"
             ".bin 为厂商运行时，均不删除；run/managed home 的会话随 run 由现有 GC 回收")


def _scan_logs_and_cache(ctx: _Context, backend: str, folders) -> None:
    """只回收可再生的 logs/cache；会话、凭据与产品配置一律保留。"""
    for profile in _profile_dirs(ctx, backend):
        busy = ctx.profile_busy(profile, backend)
        profile_key = str(profile)
        for folder, kind in folders:
            for path in _iter_files(profile / folder):
                ctx.consider(_Candidate(path, backend, kind, _newest_mtime(path),
                                        None, profile_key),
                             "profile in use" if busy else None)


def _scan_qoder_cli(ctx: _Context) -> None:
    _scan_logs_and_cache(ctx, "qoder", (("logs", "log"), (".cache", "cache")))
    ctx.note("qoder: 会话/项目/凭据目录无经核验的离线清理路径，保留；只回收 logs/.cache")


def _scan_codex(ctx: _Context) -> None:
    _scan_logs_and_cache(ctx, "codex", (("logs", "log"), ("cache", "cache")))
    ctx.note("codex: auth.json/sessions/*.sqlite 为凭据与会话权威，保留；只回收 logs/cache")


_CREDENTIAL_NAMES = frozenset({
    ".credential-secret", "credential-secret", "credentials.json", "credential.json",
    "auth.json", "auth.v1.dat", "auth-v2.dat", "product.json", "local state",
})


def _plugins_dirs(store: Path) -> list[Path]:
    """会话隔离根内深度不超过 3 的 plugins 目录（<sid>/<home>/plugins）。"""
    found: list[Path] = []
    queue: list[tuple[Path, int]] = [(store, 0)]
    while queue:
        base, depth = queue.pop()
        if depth > 2:
            continue
        try:
            children = sorted(base.iterdir())
        except OSError:
            continue
        for child in children:
            if _is_link(child) or not child.is_dir():
                continue
            if child.name == "plugins":
                found.append(child)
            elif depth < 2:
                queue.append((child, depth + 1))
    return found


def _contains_credentials(root: Path) -> bool:
    for path in _iter_files(root):
        if path.name.casefold() in _CREDENTIAL_NAMES:
            return True
    return False


def _scan_workbuddy_plugins(ctx: _Context) -> None:
    managed_dir = ctx.runs_root / "managed-sessions"
    if not managed_dir.is_dir() or _is_link(managed_dir):
        return
    try:
        entries = sorted(path for path in managed_dir.iterdir() if path.is_dir() and not _is_link(path))
    except OSError:
        return
    for session_dir in entries:
        sid = session_dir.name
        in_flight = sid in ctx.refs.inflight_sessions
        for plugins in _plugins_dirs(session_dir):
            home = plugins.parent
            busy = in_flight or ctx.profile_busy(home, "workbuddy") or ctx.profile_busy(home, "workbuddy_ai")
            for name in ("cache", "marketplaces"):
                target = plugins / name
                if not target.is_dir() or _is_link(target):
                    continue
                reason = ("session in use" if busy
                          else "contains credentials" if _contains_credentials(target)
                          else None)
                ctx.consider(
                    _Candidate(target, "workbuddy", "plugin-cache", _newest_mtime(target), sid, str(home)),
                    reason,
                )


def _scan_workbuddy(ctx: _Context) -> None:
    for backend in ("workbuddy", "workbuddy_ai"):
        for profile in _profile_dirs(ctx, backend):
            for path in _iter_files(profile):
                ctx.consider(_Candidate(path, backend, "account-profile",
                                        _newest_mtime(path), None, str(profile)),
                             "account credential")
    _scan_workbuddy_plugins(ctx)
    ctx.note("workbuddy/workbuddy_ai: 保留账号凭据；回收 managed-sessions 内过期 plugins 缓存，会话 home 随 run 回收")
    _report_managed_sessions(ctx)


def _report_managed_sessions(ctx: _Context) -> None:
    managed_dir = ctx.runs_root / "managed-sessions"
    if not managed_dir.is_dir() or _is_link(managed_dir):
        return
    try:
        entries = [path for path in managed_dir.iterdir()
                   if path.is_dir() and not _is_link(path)]
    except OSError as exc:
        ctx.report["errors"] += 1
        ctx.note(f"managed-sessions unreadable ({_os_reason(exc)})")
        return
    known = set()
    if db.db_path(ctx.data_dir).is_file():
        with db.connect(ctx.data_dir) as conn:
            known = {row["session_key"] for row in conn.execute("SELECT session_key FROM sessions").fetchall()}
    without_pointer = sorted(entry.name for entry in entries if entry.name not in known)
    ctx.report["managedSessions"] = {"entries": len(entries),
                                     "withoutPointer": len(without_pointer),
                                     "examples": without_pointer[:5]}
    if without_pointer:
        ctx.note("managed-sessions: 存在未登记到 SQLite sessions 表的会话 home，将由 runs_gc 孤儿清扫按宽限窗处理")


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def collect_session_residue(data_dir, runs_root, *, older_than_days: float = 1.0,
                            dry_run: bool = False, now: float | None = None,
                            pid_source=None) -> dict:
    """回收隔离档案内的过期会话残留，删除失败写入重试台账。"""
    ctx = _Context(Path(data_dir), Path(runs_root), older_than_days=older_than_days,
                   dry_run=dry_run, now=time.time() if now is None else float(now),
                   pid_source=pid_source)
    ctx.collect_references()
    if not ctx.dry_run:
        ctx.load_ledger()
        ctx.retry_ledger()
    _scan_antigravity(ctx)
    _scan_zcode(ctx)
    _scan_qoder(ctx)
    _scan_qoder_cli(ctx)
    _scan_codex(ctx)
    _scan_workbuddy(ctx)
    if not ctx.dry_run:
        ctx.save_ledger()
    ctx.report["retryQueued"] = len(ctx.ledger)
    return ctx.report
