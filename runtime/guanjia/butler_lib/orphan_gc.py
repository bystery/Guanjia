# -*- coding: utf-8 -*-
"""butler_lib.orphan_gc — 无主原生账号档案的确认与整档回收。

纪律：
- 只处理 <data_dir>/native-accounts/<backend>/<ref>，ref 必须是 32 位十六进制
  的 nativeProfile 标识；backend 根、homes 层与其他目录不进入删除面。
- 引用优先：账号池（含停用条目）、login-enrollments、runs 里的
  order/receipt/native-turn/chain-result/selected-account 只要引用该档案，
  整档保留（只报告体积，绝不只删其中会话或数据库条目）。
- 删除缺一不可：无引用、子树最新 mtime 早于保留窗、无进程占用、路径 resolve
  后仍严格位于该 backend 目录、非符号链接/junction。
- 链接不跟随也不穿透；判定失败、权限不足、无法证实空闲一律保留并如实记账，
  绝不把失败计成 removed。
- 删除失败写入 <data_dir>/orphan-gc-retry.json，下一轮先重试；dry_run 只统计，
  不删除也不改台账。
"""
from __future__ import annotations

import getpass
import json
import os
import re
import stat
import time
from pathlib import Path

from .storage import RESERVED_RUNS_NAMES, file_lock, now_iso, write_json

RETRY_FILENAME = "orphan-gc-retry.json"
RETRY_SCHEMA = "butler-orphan-gc-retry/1"
NATIVE_ROOT = "native-accounts"

_REF = re.compile(r"[a-f0-9]{32}")
_BACKEND = re.compile(r"[a-z][a-z0-9_]*")
_RUN_FILES = ("order.json", "receipt.json", "native-turn.json",
              "chain-result.json", "selected-account.json")
_EXAMPLES_LIMIT = 20

# run/回执里可能承载账号归属的字段名（只认 32 位十六进制值，free text 不参与）。
_REF_KEYS = frozenset({
    "account", "managedaccount", "nativeprofile", "nativeaccount", "profile", "profileid",
    "profiledir", "nativeconfigdir", "configsrc", "authsource",
    "databasedir", "homedir", "home", "sessiondir", "sessionpath",
})
# 只有路径形态的字段才按 native-accounts/<backend>/<ref> 解析，避免把回复正文
# 里提到的路径当成活跃归属（free text 不是证据）。
_PATH_KEYS = frozenset({
    "account", "nativeprofile", "nativeaccount", "profile", "profileid",
    "profiledir", "nativeconfigdir", "configsrc", "authsource",
    "databasedir", "homedir", "home", "sessiondir", "sessionpath", "path",
})

_SECRET_NAMES = frozenset({
    ".credential-secret", "credential-secret", "credentials.json", "credential.json",
    "auth.json", "auth.v1.dat", "product.json", "local state", "desktop-auth.lock",
    ".auth", ".credentials", "config.json", "provider_config.json",
    "telemetry-state.json",
})


# ---------------------------------------------------------------------------
# 基础判定
# ---------------------------------------------------------------------------

def _is_link(path) -> bool:
    """符号链接/junction：junction 在 Windows 上 is_symlink() 为 False，
    必须显式识别；判定失败按链接处理（不碰）。"""
    try:
        if os.path.islink(path):
            return True
        is_junction = getattr(os.path, "isjunction", None)
        return bool(is_junction and is_junction(path))
    except OSError:
        return True


def _norm(value):
    try:
        return os.path.normcase(os.path.abspath(os.fspath(value)))
    except (TypeError, ValueError, OSError):
        return None


def _within(path, root) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _tree_stats(path: Path) -> tuple[int, float]:
    """(子树文件字节数, 子树最新 mtime)。不跟随链接/junction，不穿透删除面；
    子项不可读直接抛出——调用方按"判定失败"保留，绝不在读不全时删除。"""
    total = 0
    latest = path.lstat().st_mtime
    stack = [path]
    while stack:
        current = stack.pop()
        for entry in os.scandir(current):
            if _is_link(entry.path):
                continue
            meta = entry.stat(follow_symlinks=False)
            if stat.S_ISDIR(meta.st_mode):
                stack.append(entry.path)
            elif stat.S_ISREG(meta.st_mode):
                total += meta.st_size
            latest = max(latest, meta.st_mtime)
    return total, latest


def _kind(path: Path) -> str:
    """档案形状：empty / secret / bin / profile，仅供报告定位，不参与删除判定。"""
    files = []
    stack = [path]
    try:
        while stack:
            current = stack.pop()
            for entry in os.scandir(current):
                if _is_link(entry.path):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    files.append(Path(entry.path).relative_to(path))
    except OSError:
        return "unknown"
    if not files:
        return "empty"
    if all(part.name.casefold() in _SECRET_NAMES for part in files):
        return "secret"
    if all(part.parts[0] in (".bin", ".qoder-cn") for part in files):
        return "bin"
    return "profile"


def _remove_tree(path: Path) -> None:
    """自底向上删除，遇链接/junction 只删链接本身，绝不穿透到目标。"""
    for entry in list(os.scandir(path)):
        if _is_link(entry.path):
            if os.path.islink(entry.path):
                os.unlink(entry.path)
            else:
                os.rmdir(entry.path)  # junction：只移除重解析点
            continue
        if entry.is_dir(follow_symlinks=False):
            _remove_tree(Path(entry.path))
            continue
        os.chmod(entry.path, stat.S_IWRITE)
        os.unlink(entry.path)
    os.rmdir(path)


# ---------------------------------------------------------------------------
# 引用索引（账号池 / 登录登记 / run 证据）
# ---------------------------------------------------------------------------

class _References:
    """(backend, ref) 到引用来源的映射；backend 为 None 表示来源未标明执行者。"""

    def __init__(self):
        self._by_key: dict[tuple[str | None, str], str] = {}
        self.failures: list[str] = []

    def add(self, backend, ref, source: str) -> None:
        self._by_key.setdefault((backend, ref), source)
        self._by_key.setdefault((None, ref), source)

    def lookup(self, backend: str, ref: str) -> str | None:
        return self._by_key.get((backend, ref)) or self._by_key.get((None, ref))


def _load(path: Path):
    """读 JSON；缺失返回 None，空文件按空对象。损坏/不可读抛给调用方记账。"""
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None
    if not raw.strip():
        return {}
    return json.loads(raw)


def _ref(value) -> str | None:
    if isinstance(value, str):
        candidate = value.strip().casefold()
        if _REF.fullmatch(candidate):
            return candidate
    return None


def _profile_from_path(value) -> tuple[str, str] | None:
    """从任意路径里识别 native-accounts/<backend>/<ref>（含带用户名的绝对路径）。"""
    if not isinstance(value, str) or not value.strip():
        return None
    segments = [seg for seg in value.replace("\\", "/").split("/") if seg]
    for index in range(len(segments) - 2):
        if segments[index] != NATIVE_ROOT:
            continue
        backend, ref = segments[index + 1], _ref(segments[index + 2])
        if _BACKEND.fullmatch(backend) and ref:
            return backend, ref
    return None


def _collect(value, backend, refs: _References, source: str) -> None:
    if isinstance(value, dict):
        declared = value.get("backend")
        local = declared if isinstance(declared, str) and _BACKEND.fullmatch(declared) else backend
        for key, item in value.items():
            name = str(key).casefold()
            if isinstance(item, str):
                if name in _PATH_KEYS:
                    hit = _profile_from_path(item)
                    if hit:
                        refs.add(hit[0], hit[1], source)
                        continue
                if name in _REF_KEYS:
                    ref = _ref(item)
                    if ref:
                        refs.add(local, ref, source)
            else:
                _collect(item, local, refs, source)
    elif isinstance(value, list):
        for item in value:
            _collect(item, backend, refs, source)


def _collect_file(path: Path, backend, refs: _References, source: str) -> None:
    try:
        document = _load(path)
    except (OSError, ValueError) as exc:
        refs.failures.append("%s: %s" % (path.name, exc))
        return
    if document is not None:
        _collect(document, backend, refs, source)


def _runs_root(data_dir: Path) -> Path:
    configured = os.environ.get("GUANJIA_RUNS_ROOT", "").strip()
    return Path(configured) if configured else data_dir / "runs"


def _reference_index(data_dir: Path) -> _References:
    refs = _References()
    try:
        pools = _load(data_dir / "account-pools.json")
    except (OSError, ValueError) as exc:
        refs.failures.append("account-pools.json: %s" % exc)
        pools = None
    if pools is not None:
        if not isinstance(pools, dict):
            refs.failures.append("account-pools.json 不是 JSON 对象")
        else:
            for backend, entries in pools.items():
                if isinstance(backend, str) and _BACKEND.fullmatch(backend):
                    _collect(entries, backend, refs, "账号池")
    enrollments = data_dir / "login-enrollments"
    if enrollments.is_dir() and not _is_link(enrollments):
        try:
            files = sorted(enrollments.glob("*.json"))
        except OSError as exc:
            refs.failures.append("login-enrollments: %s" % exc)
            files = []
        for path in files:
            ref = _ref(path.stem)
            try:
                record = _load(path)
            except (OSError, ValueError) as exc:
                # 损坏的登记仍按文件名（nativeProfile 引用）保护；文件名不是档案
                # 引用时无法定位保护对象，按引用证据不可读整体保留本轮。
                if ref:
                    refs.add(None, ref, "登录登记")
                else:
                    refs.failures.append("login-enrollments/%s: %s" % (path.name, exc))
                continue
            backend = record.get("backend") if isinstance(record, dict) else None
            backend = backend if isinstance(backend, str) and _BACKEND.fullmatch(backend) else None
            if ref:
                refs.add(backend, ref, "登录登记")
            if record is not None:
                _collect(record, backend, refs, "登录登记")
    _collect_file(data_dir / "selected-account.json", None, refs, "selected-account")
    runs = _runs_root(data_dir)
    if runs.is_dir():
        try:
            children = sorted(runs.iterdir())
        except OSError as exc:
            refs.failures.append("runs: %s" % exc)
            children = []
        for child in children:
            if not child.is_dir() or child.name in RESERVED_RUNS_NAMES or _is_link(child):
                continue
            for name in _RUN_FILES:
                _collect_file(child / name, None, refs, "run 证据")
    return refs


# ---------------------------------------------------------------------------
# 进程占用（psutil；pid_source 供测试注入）
# ---------------------------------------------------------------------------

def _short_user(value) -> str:
    return str(value or "").replace("/", "\\").split("\\")[-1].strip().casefold()


# 可能持有账号档案句柄的进程名（CLI 运行时、浏览器、Electron 壳）。open_files
# 每次全表枚举约 30s，只对这类进程做句柄检查；cwd/HOME 仍对全部进程检查。
_OPENFILE_HINTS = ("node", "qoder", "zcode", "agy", "workbuddy", "codebuddy",
                   "gemini", "chrome", "msedge", "electron", "claude")


def _may_hold_open_files(name: str) -> bool:
    lowered = str(name or "").casefold()
    return not lowered or any(hint in lowered for hint in _OPENFILE_HINTS)


def _ctypes_records():
    """psutil 缺失时的回退：ctypes 快照只提供 cwd/env（无 openFiles 通道）。

    只保留本用户可达或名称/命令行属执行者家族的进程：读不到的系统组件与档案
    无关，若一并保留会让整轮扫描被当成"占用"而永不回收。"""
    from . import process_usage

    snapshot = process_usage.scan_processes()
    if snapshot is None:
        return None
    records = []
    for record in snapshot:
        name = str(record.get("name") or "")
        cmdline = str(record.get("cmdline") or "")
        environment = record.get("env") or {}
        hinted = any(hint in (name + " " + cmdline).casefold() for hint in _OPENFILE_HINTS)
        # 跨用户/跨会话进程在 OpenProcess 阶段即被拒绝，能读到环境即同一用户。
        readable = bool(cmdline) or bool(record.get("cwd")) or bool(
            environment.get("HOME") or environment.get("USERPROFILE"))
        if not hinted and not readable:
            continue
        item = {"pid": record.get("pid"), "name": name, "cmdline": cmdline,
                "cwd": record.get("cwd"), "env": environment}
        if record.get("unreadable"):
            item["error"] = "进程信息不可读（ctypes 回退）"
        records.append(item)
    return records


def _psutil_records():
    """当前用户进程的 cwd/env/openFiles 快照；通道不可用返回 None（无法判定）。"""
    try:
        import psutil
    except ImportError:
        return _ctypes_records()
    try:
        me = _short_user(getpass.getuser())
        records = []
        seen = False
        for proc in psutil.process_iter(["pid"]):
            seen = True
            try:
                user = _short_user(proc.username())
            except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
                continue
            if me and user and user != me:
                continue
            try:
                name = proc.name()
            except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
                name = ""
            record = {"pid": proc.info.get("pid"), "name": name}
            unreadable = False
            gone = False
            getters = [("cwd", proc.cwd), ("env", proc.environ)]
            if _may_hold_open_files(name):
                getters.append(("openFiles", proc.open_files))
            for key, getter in getters:
                try:
                    record[key] = getter()
                except psutil.NoSuchProcess:
                    gone = True
                    break
                except (psutil.AccessDenied, OSError):
                    unreadable = True
            if gone:
                continue
            if unreadable and not any(key in record for key in ("cwd", "env", "openFiles")):
                # 三项全不可读的多为 ctfmon 之类系统组件，无法持有隔离档案的 HOME；
                # 整张表都不可读才由上面的异常分支按"无法判定"保留。
                continue
            records.append(record)
        return records if records or not seen else None
    except Exception:
        return None  # 进程表异常：调用方保留并记录原因（fail-closed）


class _LazyRecords:
    """单轮扫描只取一次进程快照（psutil 全表遍历是秒级开销）。"""

    def __init__(self, source):
        self._source = source
        self._loaded = False
        self._records = None

    def __call__(self):
        if not self._loaded:
            self._records = self._source()
            self._loaded = True
        return self._records


def _probe_usage(path: Path, records) -> tuple[bool, str | None]:
    """(是否被占用, 无法判定/占用原因)。快照整体不可用 → 视为占用（保留）。"""
    snapshot = records()
    if snapshot is None:
        return True, "无法枚举进程（psutil 不可用或进程表不可读），按占用保留"
    target = _norm(path)
    for record in snapshot:
        if not isinstance(record, dict):
            return True, "进程快照记录形状无效，无法判定"
        if record.get("error"):
            return True, "进程占用无法判定：%s" % record["error"]
        values = []
        if record.get("cwd"):
            values.append(record["cwd"])
        env = record.get("env")
        if isinstance(env, dict):
            values.extend(env.get(key) for key in ("HOME", "USERPROFILE"))
        for item in record.get("openFiles") or ():
            values.append(getattr(item, "path", item))
        for value in values:
            candidate = _norm(value)
            if candidate and target and _within(candidate, target):
                return True, "进程 %s 正在使用该档案" % record.get("pid", "?")
        cmdline = record.get("cmdline")
        if isinstance(cmdline, str) and cmdline and target:
            text = os.path.normcase(cmdline).replace("/", "\\")
            if target in text:
                return True, "进程 %s 的命令行引用该档案" % record.get("pid", "?")
    return False, None


# ---------------------------------------------------------------------------
# 候选判定
# ---------------------------------------------------------------------------

def _evaluate(backend: str, ref: str, path: Path, backend_root: Path,
              refs: _References, cutoff: float, now: float,
              records) -> dict:
    """单个档案的处置判定；返回 action ∈ {remove, keep}，queue 表示写重试台账。"""
    verdict = {"backend": backend, "ref": ref, "action": "keep", "queue": False,
               "kind": "unknown", "sizeBytes": 0, "ageDays": 0.0, "reason": ""}
    try:
        meta = path.lstat()
        if not stat.S_ISDIR(meta.st_mode) or _is_link(path):
            verdict["reason"] = "不是档案目录或为符号链接/junction，不处理"
            return verdict
        resolved = path.resolve()
        if _norm(resolved) != _norm(path) or not _within(_norm(resolved), _norm(backend_root.resolve())):
            verdict["reason"] = "解析后不在 native-accounts 归档目录内"
            return verdict
        verdict["kind"] = _kind(path)
        size, latest = _tree_stats(path)
        verdict["sizeBytes"] = size
        verdict["ageDays"] = round(max(0.0, (now - latest) / 86400), 2)
    except OSError as exc:
        verdict["reason"] = "档案状态不可读：%s" % exc
        verdict["queue"] = True
        return verdict
    source = refs.lookup(backend, ref)
    if source:
        verdict["reason"] = "被%s引用，整档保留" % source
        return verdict
    if latest > cutoff:
        verdict["reason"] = "子树最新写入未过保留窗（%.2f 天）" % verdict["ageDays"]
        return verdict
    in_use, why = _probe_usage(path, records)
    if in_use:
        verdict["reason"] = why or "进程占用，无法证实空闲"
        verdict["queue"] = True
        return verdict
    verdict["action"] = "remove"
    verdict["reason"] = "无引用且已超保留窗"
    return verdict


# ---------------------------------------------------------------------------
# 重试台账
# ---------------------------------------------------------------------------

def _retry_path(data_dir: Path) -> Path:
    return data_dir / RETRY_FILENAME


def _read_retry(data_dir: Path) -> list[dict]:
    path = _retry_path(data_dir)
    try:
        document = _load(path)
    except (OSError, ValueError) as exc:
        raise ValueError("orphan-gc-retry.json 损坏或不可读：%s" % exc) from exc
    if document is None:
        return []
    if not isinstance(document, dict) or not isinstance(document.get("entries"), list):
        raise ValueError("orphan-gc-retry.json 结构无效")
    return [entry for entry in document["entries"] if isinstance(entry, dict)]


def _retry_target(entry: dict, root: Path) -> tuple[str, str, Path] | None:
    raw = entry.get("path")
    if not isinstance(raw, str) or not raw.strip():
        return None
    candidate = Path(os.path.normpath(raw))
    try:
        relative = candidate.relative_to(root)
    except ValueError:
        return None
    parts = relative.parts
    if len(parts) != 2 or not _BACKEND.fullmatch(parts[0]) or not _REF.fullmatch(parts[1]):
        return None
    path = root / parts[0] / parts[1]
    if _norm(path) != _norm(candidate):
        return None
    return parts[0], parts[1], path


def _write_retry(data_dir: Path, entries: list[dict]) -> None:
    path = _retry_path(data_dir)
    with file_lock(path.with_suffix(".lock")):
        if entries:
            write_json(path, {"schema": RETRY_SCHEMA, "entries": entries})
        else:
            path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def sweep_orphans(data_dir, *, older_than_days: float = 1.0, dry_run: bool = False,
                  now: float | None = None, pid_source=None) -> dict:
    """回收 native-accounts 下已确认无主的整份档案。

    安全条件缺一不可：未被账号池/登录登记/run 证据引用；子树最新 mtime 早于
    older_than_days；无进程占用（无法判定也算占用）；路径 resolve 后严格位于
    data_dir/native-accounts/<backend>/；非符号链接/junction。返回
    {examined, removed, kept, errors, retryQueued, removedBytes, examples, dryRun}；
    examples 每项含 backend/ref/kind/sizeBytes/ageDays/reason/action。

    dry_run 只统计不删除、不写台账。删除失败写 data_dir/orphan-gc-retry.json
    （file_lock + write_json），下一轮先重试；失败绝不计入 removed。
    """
    data = Path(data_dir)
    root = data / NATIVE_ROOT
    out = {"examined": 0, "removed": 0, "kept": 0, "errors": 0, "retryQueued": 0,
           "removedBytes": 0, "examples": [], "dryRun": bool(dry_run)}
    current = time.time() if now is None else float(now)
    cutoff = current - float(older_than_days) * 86400
    records = _LazyRecords(pid_source if pid_source is not None else _psutil_records)
    if not root.is_dir() or _is_link(root):
        if not dry_run and _retry_path(data).exists():
            _write_retry(data, [])  # 归档根已不存在：台账项全部失效
        return out

    # 先把候选收齐：任一 backend 不可读都视为判定失败，本轮整体不删（fail-closed）。
    candidates: list[tuple[str, Path]] = []
    try:
        for backend_dir in sorted(root.iterdir()):
            if (not backend_dir.is_dir() or _is_link(backend_dir)
                    or not _BACKEND.fullmatch(backend_dir.name)):
                continue
            for path in sorted(backend_dir.iterdir()):
                if _REF.fullmatch(path.name):
                    candidates.append((backend_dir.name, path))
    except OSError as exc:
        out["errors"] += 1
        out["detail"] = "native-accounts 不可读，本轮不删除：%s" % exc
        return out

    refs = _reference_index(data)
    rows: list[dict] = []
    if refs.failures:
        for backend, path in candidates:
            out["examined"] += 1
            verdict = _evaluate(backend, path.name, path, root / backend,
                                refs, cutoff, current, records)
            verdict.update(action="keep", queue=False, reason="引用证据不可读，本轮不删除")
            rows.append(verdict)
            out["kept"] += 1
        out["errors"] += 1
        out["blocked"] = "；".join(refs.failures[:3])
        rows.sort(key=lambda row: row["sizeBytes"], reverse=True)
        out["examples"] = rows[:_EXAMPLES_LIMIT]
        return out

    handled: set = set()
    remaining: list[dict] = []
    if not dry_run:
        for entry in _read_retry(data):
            target = _retry_target(entry, root)
            if target is None:
                continue  # 越界/形状失效：移除台账项，绝不删除
            backend, ref, path = target
            if not path.is_dir():
                continue  # 已被删除或从未存在
            out["examined"] += 1
            handled.add(_norm(path))
            verdict = _evaluate(backend, ref, path, root / backend, refs, cutoff, current, records)
            if verdict["action"] == "remove":
                try:
                    _remove_tree(path)
                except OSError as exc:
                    out["errors"] += 1
                    out["kept"] += 1
                    verdict.update(action="keep", reason="删除失败：%s" % exc)
                    entry.update(path=str(path), reason=verdict["reason"],
                                 at=now_iso(), backend=backend)
                    remaining.append(entry)
                    rows.append(verdict)
                    continue
                out["removed"] += 1
                out["removedBytes"] += verdict["sizeBytes"]
                rows.append(verdict)
                continue
            out["kept"] += 1
            if verdict["queue"]:
                entry.update(path=str(path), reason=verdict["reason"],
                             at=now_iso(), backend=backend)
                remaining.append(entry)
            rows.append(verdict)

    queued: list[dict] = []
    for backend, path in candidates:
        out["examined"] += 1
        if _norm(path) in handled:
            continue
        verdict = _evaluate(backend, path.name, path, root / backend,
                            refs, cutoff, current, records)
        rows.append(verdict)
        if verdict["action"] == "remove":
            if dry_run:
                out["removed"] += 1
                out["removedBytes"] += verdict["sizeBytes"]
                continue
            try:
                _remove_tree(path)
            except OSError as exc:
                out["errors"] += 1
                out["kept"] += 1
                verdict.update(action="keep", reason="删除失败：%s" % exc, queue=True)
                queued.append({"path": str(path), "reason": verdict["reason"],
                               "at": now_iso(), "backend": backend})
                continue
            out["removed"] += 1
            out["removedBytes"] += verdict["sizeBytes"]
        else:
            out["kept"] += 1
            if verdict["queue"]:
                queued.append({"path": str(path), "reason": verdict["reason"],
                               "at": now_iso(), "backend": backend})

    if dry_run:
        out["retryQueued"] = len(queued)
    else:
        merged = {_norm(entry.get("path")): entry for entry in remaining}
        merged.update({_norm(entry["path"]): entry for entry in queued})
        _write_retry(data, list(merged.values()))
        out["retryQueued"] = len(merged)

    rows.sort(key=lambda row: (row["action"] != "remove", not row.get("queue")))
    out["examples"] = rows[:_EXAMPLES_LIMIT]
    return out
