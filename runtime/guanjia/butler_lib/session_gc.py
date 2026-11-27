# -*- coding: utf-8 -*-
"""butler_lib.session_gc — CLI 执行者隔离档案内的会话残留回收（第二层 GC）。

范围与纪律：
- 只清理 data_dir/native-accounts 下执行者档案内的会话/日志/缓存条目；
  档案根目录本身的回收归孤儿清扫，本模块绝不整档删除。
- 删除目标 resolve 后必须仍位于 data_dir/native-accounts 或
  runs_root/managed-sessions 内；符号链接/junction 不跟随、不删除。
- 登录态、产品配置与续聊状态永不清：Antigravity 的 oauth token、
  .gemini/config、installation_id、builtin、updater；ZCode 的 .zcode/v2
  凭据/配置/secret/telemetry；Qoder 共享快照的 auth/Local State/lock；
  WorkBuddy 的 auth.json/product.json。
- 在途（未定态/无回执）与仍可续聊（managed-sessions 指针链头）的 run
  所引用的 native 会话、账号档案受保护；进程仍持有档案（HOME/
  USERPROFILE/open_files 指向档案）时整档保留，无法判定按保留处理。
- 删除失败（占用/权限）不计成功，原子写入 data_dir/session-gc-retry.json
  供下轮重试；dry_run 只统计、不改盘。
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import time
from dataclasses import dataclass
from pathlib import Path

from .dispatch_contract import settlement_state
from .storage import RESERVED_RUNS_NAMES, file_lock, now_iso, write_json

try:  # 本机常态可用；缺失时进程占用判定按"无法判定 → 保留"处理
    import psutil
except ImportError:  # pragma: no cover - 环境能力探测，不构成业务分支
    psutil = None

RETRY_FILENAME = "session-gc-retry.json"
RETRY_SCHEMA = "butler-session-gc-retry/1"
EXAMPLES_LIMIT = 10

# 后端 id → native-accounts 目录名（目录按产品落盘，与后端 id 不同名）。
BACKEND_DIRS = {
    "antigravity_cli": "antigravity",
    "zcode_cli": "zcode",
    "qoder_cn_cli": "qoder_cn",
    "qoderwork_cn_cli": "qoderwork_cn",
    "workbuddy_cli": "workbuddy",
    "workbuddy_ai_cli": "workbuddy_ai",
}

# 只有可能持有某个档案的进程才值得读环境/打开文件：按执行者二进制标记预筛，
# 避免对所有系统进程逐个 open_files（慢且大面积权限不足）。
PROCESS_MARKERS = {
    "antigravity": ("agy",),
    "zcode": ("zcode",),
    "qoder_cn": ("qoder",),
    "qoderwork_cn": ("qoder",),
    "workbuddy": ("workbuddy", "codebuddy"),
    "workbuddy_ai": ("workbuddy", "codebuddy"),
}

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


def _read_json(path: Path) -> dict:
    """只读解析；缺失/损坏返回空 dict。调用方按"缺证据=未定态"保护，绝不据此删除。"""
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _is_link(path: Path) -> bool:
    """符号链接/junction 判定：junction 的 is_symlink() 为 False，必须显式识别。"""
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        return bool(is_junction and is_junction())
    except OSError:
        return True  # 判定失败按链接处理：不碰


def _newest_mtime(path: Path) -> float | None:
    """条目内部最新 mtime（不跟随链接）；读不到时间返回 None（按保留处理）。"""
    newest = None

    def take(candidate: Path) -> None:
        nonlocal newest
        try:
            stamp = candidate.lstat().st_mtime
        except OSError:
            return
        newest = stamp if newest is None else max(newest, stamp)

    if _is_link(path):
        take(path)
        return newest
    if path.is_dir():
        try:
            for dirpath, dirnames, filenames in os.walk(path, topdown=True, followlinks=False):
                current = Path(dirpath)
                dirnames[:] = [name for name in dirnames if not _is_link(current / name)]
                for name in dirnames:
                    take(current / name)
                for name in filenames:
                    take(current / name)
        except OSError:
            return None
    take(path)
    return newest


def _iter_files(directory: Path) -> list:
    """目录内普通文件（递归、不跟随链接）；目录不可读返回空列表。"""
    if not directory.is_dir() or _is_link(directory):
        return []
    found = []
    try:
        for dirpath, dirnames, filenames in os.walk(directory, topdown=True, followlinks=False):
            current = Path(dirpath)
            dirnames[:] = [name for name in dirnames if not _is_link(current / name)]
            found.extend(current / name for name in filenames)
    except OSError:
        return []
    return sorted(found)


def _same_dir(value, profile: Path) -> bool:
    try:
        return Path(value).resolve() == profile.resolve()
    except (OSError, RuntimeError, TypeError):
        return False


def _os_reason(exc: OSError) -> str:
    detail = getattr(exc, "strerror", None) or str(exc)
    return f"{type(exc).__name__}: {detail}"[:200]


def _rmtree_force(path: Path) -> None:
    """Windows 只读文件会让 rmtree 失败：先解除只读再删；单文件仍失败向上抛。"""
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                os.chmod(os.path.join(root, name), stat.S_IWRITE)
            except OSError:
                pass
    shutil.rmtree(path)


def _ctypes_processes() -> list | None:
    """psutil 缺失时的回退：ctypes 读 PEB；读不到的命令行/环境按 unknown 保留。"""
    from . import process_usage

    snapshot = process_usage.scan_processes()
    if snapshot is None:
        return None
    markers = tuple(marker for group in PROCESS_MARKERS.values() for marker in group)
    records = []
    for record in snapshot:
        cmdline = str(record.get("cmdline") or "")
        name = str(record.get("name") or "").casefold()
        lowered = cmdline.casefold()
        if not any(marker in name or marker in lowered for marker in markers):
            continue
        environment = record.get("env") or {}
        records.append({"pid": record.get("pid"), "name": name, "cmdline": cmdline,
                        "home": environment.get("HOME"),
                        "userprofile": environment.get("USERPROFILE"),
                        "openPaths": [], "unknown": bool(record.get("unreadable"))})
    return records


def _system_processes() -> list | None:
    """枚举可能持有执行者档案的进程；返回 [{pid, cmdline, home, userprofile,
    openPaths, unknown}]，进程表不可得返回 None（按无法判定处理）。

    unknown=True 表示该类进程确属执行者、但环境/打开文件读不到（权限/僵尸）：
    无法证明它没在用档案，调用方必须保留。"""
    if psutil is None:
        return _ctypes_processes()
    try:
        pids = psutil.pids()
    except (psutil.Error, OSError):
        return None
    markers = tuple(marker for group in PROCESS_MARKERS.values() for marker in group)
    records = []
    for pid in pids:
        try:
            proc = psutil.Process(pid)
            cmdline = " ".join(proc.cmdline())
        except (psutil.Error, OSError):
            continue
        lowered = cmdline.casefold()
        if not cmdline or not any(marker in lowered for marker in markers):
            continue
        record = {"pid": pid, "cmdline": cmdline, "home": None,
                  "userprofile": None, "openPaths": [], "unknown": False}
        try:
            record["name"] = proc.name()
        except (psutil.Error, OSError):
            record["name"] = ""
        try:
            environment = proc.environ()
            record["home"] = environment.get("HOME")
            record["userprofile"] = environment.get("USERPROFILE")
        except psutil.AccessDenied:
            record["unknown"] = True
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        except OSError:
            record["unknown"] = True
        try:
            record["openPaths"] = [item.path for item in proc.open_files()]
        except psutil.AccessDenied:
            record["unknown"] = True
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        except OSError:
            pass
        records.append(record)
    return records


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
        self._busy_cache = {}
        self._notes = []

    # -- 引用与进程 ---------------------------------------------------------
    def collect_references(self) -> None:
        self.refs = _scan_references(self.runs_root, self.data_dir)
        self._notes.extend(self.refs.notes)

    def processes(self) -> list | None:
        if self._processes is None:
            records = (list(self.pid_source()) if self.pid_source is not None
                       else _system_processes())
            if records is None and psutil is None:
                self.note("进程表不可得（psutil 缺失且 ctypes 枚举失败），"
                          "档案占用按无法判定保留")
            self._processes = records
        return self._processes

    def profile_busy(self, profile: Path, backend_dir: str) -> bool:
        key = (backend_dir, str(profile))
        if key in self._busy_cache:
            return self._busy_cache[key]
        records = self.processes()
        busy = False
        if records is None:
            busy = True  # 进程表不可得：无法证明档案空闲，按保留处理
        else:
            profile_text = str(profile).casefold()
            markers = PROCESS_MARKERS.get(backend_dir, ())
            for record in records:
                cmdline = str(record.get("cmdline") or "").casefold()
                name = str(record.get("name") or "").casefold()
                relevant = (any(marker in name or marker in cmdline for marker in markers)
                            or profile_text in cmdline)
                if not relevant:
                    continue
                if profile_text in cmdline:
                    busy = True
                    break
                if record.get("unknown"):
                    busy = True
                    break
                if (_same_dir(record.get("home"), profile)
                        or _same_dir(record.get("userprofile"), profile)):
                    busy = True
                    break
                for opened in record.get("openPaths") or []:
                    try:
                        if Path(opened).resolve().is_relative_to(profile.resolve()):
                            busy = True
                            break
                    except (OSError, RuntimeError):
                        busy = True
                        break
                if busy:
                    break
        self._busy_cache[key] = busy
        return busy

    # -- 统计与示例 ---------------------------------------------------------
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
        path = self.data_dir / RETRY_FILENAME
        if not path.is_file():
            return
        raw = _read_json(path)
        entries = raw.get("entries")
        if not isinstance(entries, list):
            self.note("session-gc retry ledger malformed; ignored")
            self.report["errors"] += 1
            return
        self.ledger = [entry for entry in entries
                       if isinstance(entry, dict) and isinstance(entry.get("path"), str)]

    def save_ledger(self) -> None:
        path = self.data_dir / RETRY_FILENAME
        if not self.ledger:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            return
        payload = {"schema": RETRY_SCHEMA, "updatedAt": now_iso(), "entries": self.ledger}
        with file_lock(path.with_suffix(".lock")):
            write_json(path, payload)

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
        self.profiles = set()  # 受保护档案的 resolve 字符串
        self.notes = []


def _settled(receipt: dict) -> bool:
    if not receipt:
        return False
    if settlement_state(receipt) is not None:
        return True
    chain_receipt = receipt.get("receipt")
    return isinstance(chain_receipt, dict) and settlement_state(chain_receipt) is not None


def _scan_references(runs_root: Path, data_dir: Path) -> _References:
    """收集受保护的 native 会话/账号：非终态或仍为续聊链头的 run。"""
    refs = _References()
    if not runs_root.is_dir():
        return refs
    pools = _read_json(data_dir / "account-pools.json")
    heads = set()
    managed_dir = runs_root / "managed-sessions"
    if managed_dir.is_dir():
        for pointer in managed_dir.glob("*.json"):
            last_run = _read_json(pointer).get("lastRunId")
            if isinstance(last_run, str) and last_run:
                heads.add(last_run)
    try:
        children = sorted(runs_root.iterdir())
    except OSError:
        refs.notes.append("runs root unreadable; in-flight protection incomplete")
        return refs
    for child in children:
        if not child.is_dir() or child.name in RESERVED_RUNS_NAMES:
            continue
        order = _read_json(child / "order.json")
        receipt = _read_json(child / "receipt.json")
        chain = _read_json(child / "chain-result.json")
        turn = _read_json(child / "native-turn.json")
        resumable_head = child.name in heads
        # 未定态（含无回执/unknown/取消未决）一律按在途保护；已定态但仍是
        # managed-sessions 指针链头的 run 可被续聊，其会话同样保留。
        in_flight = turn.get("state") == "running" or not (
            _settled(receipt) or _settled(chain))
        if not in_flight and not resumable_head:
            continue
        backend = (order.get("backend") or chain.get("backend")
                   or receipt.get("backend") or turn.get("backend"))
        directory = BACKEND_DIRS.get(str(backend))
        for source in (receipt, chain, turn, order):
            sid = (source.get("native_session_id") or source.get("nativeSessionId")
                   or source.get("conversationId"))
            if isinstance(sid, str) and sid:
                refs.sids.add(sid)
        if directory is None:
            continue
        names = {value for value in (order.get("account"), order.get("managedAccount"),
                                     receipt.get("account"), chain.get("account"),
                                     turn.get("account")) if isinstance(value, str) and value}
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


def _scan_workbuddy(ctx: _Context) -> None:
    for backend in ("workbuddy", "workbuddy_ai"):
        for profile in _profile_dirs(ctx, backend):
            for path in _iter_files(profile):
                ctx.consider(_Candidate(path, backend, "account-profile",
                                        _newest_mtime(path), None, str(profile)),
                             "account credential")
    ctx.note("workbuddy/workbuddy_ai: 档案仅 auth.json/product.json，无会话；"
             "会话 home 由 runs_gc/_remove_session_entry + _gc_orphan_sessions 回收")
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
    without_pointer = sorted(entry.name for entry in entries
                             if not (managed_dir / (entry.name + ".json")).is_file())
    ctx.report["managedSessions"] = {"entries": len(entries),
                                     "withoutPointer": len(without_pointer),
                                     "examples": without_pointer[:5]}
    if without_pointer:
        ctx.note("managed-sessions: 存在没有 <sid>.json 指针的会话 home，现有 GC 只按指针"
                 "枚举，属覆盖缺口，交由主控评估（本模块不删）")


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def collect_session_residue(data_dir, runs_root, *, older_than_days: float = 1.0,
                            dry_run: bool = False, now: float | None = None,
                            pid_source=None) -> dict:
    """回收执行者档案内的过期会话残留。

    返回 {examined, removed, kept, errors, retryQueued, examples, backends,
    notes, dryRun}（另有 retried/managedSessions 诊断键）。删除失败只入重试
    台账并计 errors，绝不按成功计；dry_run 只统计不改盘。"""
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
    _scan_workbuddy(ctx)
    if not ctx.dry_run:
        ctx.save_ledger()
    ctx.report["retryQueued"] = len(ctx.ledger)
    return ctx.report
