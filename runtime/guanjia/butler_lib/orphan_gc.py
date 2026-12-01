# -*- coding: utf-8 -*-
"""butler_lib.orphan_gc — 无主原生账号档案的确认与整档回收（仅处理 native-accounts/<backend>/<ref>）。"""
from __future__ import annotations

import json
import os
import re
import stat
import time
from pathlib import Path

from . import db, fs_safety, process_usage
from .path_security import normalized_path, within
from .storage import RESERVED_RUNS_NAMES, now_iso

_is_link = fs_safety.is_link_or_junction
_remove_tree = fs_safety.rmtree_force

RETRY_KEY = "gc.orphan_retry"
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

def _tree_stats(path: Path, latest: float) -> tuple[int, float, str]:
    total = 0
    file_count = 0
    only_secrets = True
    only_bin = True
    for child, metadata in fs_safety.tree_entries(path):
        latest = max(latest, metadata.st_mtime)
        if not stat.S_ISREG(metadata.st_mode):
            continue
        file_count += 1
        total += metadata.st_size
        only_secrets &= child.name.casefold() in _SECRET_NAMES
        only_bin &= child.relative_to(path).parts[0] in (".bin", ".qoder-cn")
    kind = "empty" if not file_count else "secret" if only_secrets else "bin" if only_bin else "profile"
    return total, latest, kind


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
        document = fs_safety.read_json_dict(path, strict=True)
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
    if db.db_path(data_dir).is_file():
        try:
            with db.connect(data_dir) as conn:
                for row in conn.execute("SELECT backend, meta_json FROM account_pools").fetchall():
                    if _BACKEND.fullmatch(row["backend"]):
                        _collect(json.loads(row["meta_json"]), row["backend"], refs, "账号池")
                for row in conn.execute(
                    "SELECT backend, account, order_json, receipt_json, result_meta_json FROM runs"
                ).fetchall():
                    backend = row["backend"] if isinstance(row["backend"], str) and _BACKEND.fullmatch(row["backend"]) else None
                    if row["account"]:
                        ref = _ref(row["account"])
                        if ref:
                            refs.add(backend, ref, "run 证据")
                    for raw_json in (row["order_json"], row["receipt_json"], row["result_meta_json"]):
                        if raw_json:
                            _collect(json.loads(raw_json), backend, refs, "run 证据")
                for row in conn.execute("SELECT backend, account FROM sessions").fetchall():
                    backend = row["backend"] if isinstance(row["backend"], str) and _BACKEND.fullmatch(row["backend"]) else None
                    ref = _ref(row["account"])
                    if ref:
                        refs.add(backend, ref, "run 证据")
        except Exception as exc:
            refs.failures.append(f"guanjia.db: {exc}")
    try:
        pools = fs_safety.read_json_dict(data_dir / "account-pools.json", strict=True)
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
                record = fs_safety.read_json_dict(path, strict=True)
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
        if normalized_path(resolved) != normalized_path(path) or not within(resolved, [backend_root]):
            verdict["reason"] = "解析后不在 native-accounts 归档目录内"
            return verdict
        size, latest, verdict["kind"] = _tree_stats(path, meta.st_mtime)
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
    why = process_usage.profile_usage(backend, path, records())
    if why is not None:
        verdict["reason"] = why
        verdict["queue"] = True
        return verdict
    verdict["action"] = "remove"
    verdict["reason"] = "无引用且已超保留窗"
    return verdict


# ---------------------------------------------------------------------------
# 重试台账
# ---------------------------------------------------------------------------

def _read_retry(data_dir: Path) -> list[dict]:
    document = db.get_kv(RETRY_KEY, {"entries": []}, base_dir=data_dir)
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
    if normalized_path(path) != normalized_path(candidate):
        return None
    return parts[0], parts[1], path


def _write_retry(data_dir: Path, entries: list[dict]) -> None:
    db.set_kv(RETRY_KEY, {"schema": RETRY_SCHEMA, "entries": entries}, base_dir=data_dir)


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def sweep_orphans(data_dir, *, older_than_days: float = 1.0, dry_run: bool = False,
                  now: float | None = None, pid_source=None) -> dict:
    """回收 native-accounts 下无引用、已超保留窗且未被进程占用的整份档案（含 SQLite 重试台账）。"""
    data = Path(data_dir)
    root = data / NATIVE_ROOT
    out = {"examined": 0, "removed": 0, "kept": 0, "errors": 0, "retryQueued": 0,
           "removedBytes": 0, "examples": [], "dryRun": bool(dry_run)}
    current = time.time() if now is None else float(now)
    cutoff = current - float(older_than_days) * 86400
    records = _LazyRecords(pid_source if pid_source is not None else process_usage.usage_snapshot)
    if not root.is_dir() or _is_link(root):
        if not dry_run and _read_retry(data):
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
            handled.add(normalized_path(path))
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
        if normalized_path(path) in handled:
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
        merged = {normalized_path(entry.get("path")): entry for entry in remaining}
        merged.update({normalized_path(entry["path"]): entry for entry in queued})
        _write_retry(data, list(merged.values()))
        out["retryQueued"] = len(merged)

    rows.sort(key=lambda row: (row["action"] != "remove", not row.get("queue")))
    out["examples"] = rows[:_EXAMPLES_LIMIT]
    return out
