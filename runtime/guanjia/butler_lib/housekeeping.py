# -*- coding: utf-8 -*-
"""butler_lib.housekeeping — 低频磁盘维护：清理超期锁、旧版登录文件、Electron 缓存并调用 session_gc/orphan_gc。"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import sys
import time
import traceback
from pathlib import Path

from . import fs_safety, orphan_gc, process_identity, session_gc
from .backends import credential_filenames

_is_link = fs_safety.is_link_or_junction
_inside = fs_safety.is_within

# 保留窗：超过 7 天未被动过的锁/旧版文件/缓存文件才进入清理范围。
STALE_DAYS = 7

_ELECTRON_CACHE_DIRS = (
    "Cache",
    "Code Cache",
    "GPUCache",
    "DawnCache",
    "GrShaderCache",
    "ShaderCache",
    "CachedData",
    "logs",
    "Crashpad",
)

# 凭据保护：即便同名文件恰好落在缓存目录里也绝不删除（防御性，不依赖布局假设）。
_PROTECTED_PREFIXES = ("auth",)
_PROTECTED_SUFFIXES = (".dat",)


def _new_report(dry_run: bool) -> dict:
    return {"examined": 0, "removed": 0, "wouldRemove": 0, "skipped": 0, "errors": 0,
            "dryRun": bool(dry_run)}


def _protected(name: str) -> bool:
    lowered = name.casefold()
    return (lowered in credential_filenames() or lowered.startswith(_PROTECTED_PREFIXES)
            or lowered.endswith(_PROTECTED_SUFFIXES))


def _cutoff(now: float | None, min_age_days: float) -> float:
    current = time.time() if now is None else float(now)
    return current - min_age_days * 86400


def _unlink_stale(path: Path, root: Path, cutoff: float, out: dict,
                  dry_run: bool) -> None:
    """单个普通文件的超期删除：不满足条件/越界/无法判定 → 跳过；
    删除失败（被占用、权限不足）也跳过，留给下一轮。"""
    if _protected(path.name):
        out["skipped"] += 1
        return
    try:
        meta = path.lstat()
    except OSError:
        out["skipped"] += 1
        return
    if not stat.S_ISREG(meta.st_mode) or meta.st_mtime > cutoff:
        out["skipped"] += 1
        return
    out["examined"] += 1
    if not _inside(root, path):
        out["skipped"] += 1
        return
    if dry_run:
        out["wouldRemove"] += 1
        return
    try:
        path.unlink()
        out["removed"] += 1
    except OSError:
        out["skipped"] += 1  # 正被占用：删不动就跳过，绝不重试卡住整轮


def cleanup_stale_locks(data_dir, now=None, min_age_days: float = STALE_DAYS, *,
                        runs_root=None, dry_run: bool = False) -> dict:
    """回收超期派工锁与会话锁（占用中文件在 Windows 上 unlink 失败即跳过）。"""
    data_dir = Path(data_dir)
    cutoff = _cutoff(now, min_age_days)
    out = _new_report(dry_run)
    runs = Path(runs_root) if runs_root is not None else data_dir / "runs"
    scopes = ((data_dir / "locks", "web-*.lock", data_dir),
              (runs / "managed-sessions", "*.lock", runs))
    for directory, pattern, root in scopes:
        if not directory.is_dir() or _is_link(directory):
            continue
        try:
            candidates = sorted(directory.glob(pattern))
        except OSError:
            out["errors"] += 1
            continue
        for path in candidates:
            _unlink_stale(path, root, cutoff, out, dry_run)
    return out


def _home_dirs(backend: Path) -> list:
    """原生账号档的 HOME 目录：常规布局是 <backend>/homes/<home>；部分后端
    直接把 HOME 落在 <backend>/<ref>（无 homes 层）。两处都只暴露候选根，
    真正的删除仍只发生在已知缓存目录内部。"""
    homes = []
    nested = backend / "homes"
    if nested.is_dir() and not _is_link(nested):
        try:
            homes.extend(path for path in nested.iterdir()
                         if path.is_dir() and not _is_link(path))
        except OSError:
            pass
    try:
        homes.extend(path for path in backend.iterdir()
                     if path.is_dir() and not _is_link(path) and path.name != "homes")
    except OSError:
        pass
    return homes


def _prune_cache_dir(cache_dir: Path, root: Path, cutoff: float, out: dict,
                     dry_run: bool) -> None:
    """裁剪单个已知缓存目录：先收齐 mtime 再删文件（目录 mtime 会随子项删除
    被刷新，收齐才能按“原本超期”判定空目录），最后自底向上清空目录。"""
    files = []
    directories = []
    try:
        for dirpath, dirnames, filenames in os.walk(cache_dir, topdown=True,
                                                    followlinks=False):
            current = Path(dirpath)
            dirnames[:] = [name for name in dirnames
                           if not _is_link(current / name)]
            for name in dirnames:
                try:
                    directories.append((current / name,
                                        (current / name).lstat().st_mtime))
                except OSError:
                    out["skipped"] += 1
            for name in filenames:
                path = current / name
                try:
                    meta = path.lstat()
                except OSError:
                    out["skipped"] += 1
                    continue
                if stat.S_ISREG(meta.st_mode):
                    files.append((path, meta.st_mtime))
    except OSError:
        out["errors"] += 1
        return
    for path, mtime in files:
        if _protected(path.name) or mtime > cutoff:
            out["skipped"] += 1
            continue
        out["examined"] += 1
        if not _inside(root, path):
            out["skipped"] += 1
            continue
        if dry_run:
            out["wouldRemove"] += 1
            continue
        try:
            path.unlink()
            out["removed"] += 1
        except OSError:
            out["skipped"] += 1
    directories.sort(key=lambda pair: len(pair[0].parts), reverse=True)
    for path, mtime in directories:
        if _protected(path.name):
            continue
        if not _inside(root, path) or _is_link(path):
            out["skipped"] += 1
            continue
        try:
            if any(path.iterdir()):
                continue  # 还有残留内容（新鲜文件/凭据）：目录本身保留
        except OSError:
            out["skipped"] += 1
            continue
        if mtime > cutoff:
            out["skipped"] += 1
            continue
        out["examined"] += 1
        if dry_run:
            out["wouldRemove"] += 1
            continue
        try:
            path.rmdir()
            out["removed"] += 1
        except OSError:
            out["skipped"] += 1


def prune_native_profiles(data_dir, now=None, min_age_days: float = STALE_DAYS, *,
                          dry_run: bool = False) -> dict:
    """裁剪原生账号档（native-accounts）里的 Electron 缓存：只进入已知缓存
    目录，只删超期普通文件与空目录；auth*、Local State、*.dat、network 等
    凭据类条目任何情况下都不删除。"""
    root = Path(data_dir) / "native-accounts"
    cutoff = _cutoff(now, min_age_days)
    out = _new_report(dry_run)
    if not root.is_dir() or _is_link(root):
        return out
    try:
        backends = [path for path in root.iterdir()
                    if path.is_dir() and not _is_link(path)]
    except OSError:
        out["errors"] += 1
        return out
    for backend in backends:
        for home in _home_dirs(backend):
            for name in _ELECTRON_CACHE_DIRS:
                cache_dir = home / name
                if not cache_dir.is_dir() or _is_link(cache_dir):
                    continue
                _prune_cache_dir(cache_dir, root, cutoff, out, dry_run)
    return out


def cleanup_dead_panel_endpoints(data_dir, *, dry_run: bool = False) -> dict:
    """清理对应进程已退出的 panel-endpoint-*.json（以 pid+created FILETIME 校验防 PID 复用）。"""
    data_dir = Path(data_dir)
    out = _new_report(dry_run)
    if not data_dir.is_dir() or _is_link(data_dir):
        return out
    for path in sorted(data_dir.glob("panel-endpoint-*.json")):
        if not path.is_file() or _is_link(path):
            continue
        out["examined"] += 1
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = None
        if isinstance(meta, dict):
            pid, created = meta.get("pid"), meta.get("created")
            if type(pid) is int and type(created) is int and process_identity.is_alive(pid, created):
                out["skipped"] += 1
                continue
        if dry_run:
            out["wouldRemove"] += 1
            continue
        try:
            path.unlink(missing_ok=True)
            out["removed"] += 1
        except OSError:
            out["errors"] += 1
    return out


def run_housekeeping(data_dir, runs_root, now=None, *, dry_run: bool = False) -> dict:
    """汇总五类维护；可预期 I/O、数据或 SQLite 异常独立计入 errors，
    非预期编程错误打印完整堆栈并显式抛出。"""
    data_dir = Path(data_dir)
    runs_root = Path(runs_root)
    report = {"dryRun": bool(dry_run), "errors": 0, "removed": 0, "wouldRemove": 0}
    sections = (
        ("locks", lambda: cleanup_stale_locks(
            data_dir, now=now, runs_root=runs_root, dry_run=dry_run)),
        ("panelEndpoints", lambda: cleanup_dead_panel_endpoints(
            data_dir, dry_run=dry_run)),
        ("nativeProfiles", lambda: prune_native_profiles(
            data_dir, now=now, dry_run=dry_run)),
        ("sessionResidue", lambda: session_gc.collect_session_residue(
            data_dir, runs_root, now=now, dry_run=dry_run)),
        ("orphans", lambda: orphan_gc.sweep_orphans(
            data_dir, now=now, dry_run=dry_run)),
    )
    for key, run in sections:
        try:
            section = run()
        except (OSError, ValueError, sqlite3.Error) as exc:
            traceback.print_exc(file=sys.stderr)
            print(f"guanjia: housekeeping {key} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            section = _new_report(dry_run)
            section["errors"] += 1
        except Exception:
            traceback.print_exc(file=sys.stderr)
            raise
        report[key] = section
        report["errors"] += section["errors"]
        report["removed"] += section["removed"]
        report["wouldRemove"] += section.get("wouldRemove", 0)
    return report
