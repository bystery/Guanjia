# -*- coding: utf-8 -*-
"""butler_lib.housekeeping — 低频磁盘维护：陈旧锁、旧版登录文件、原生档缓存、
执行者会话残留与无主原生档案。

纪律（每一项独立 fail-soft，绝不让 GC 尾部路径被磁盘异常拖垮）：
- 所有删除先 resolve + is_relative_to 校验，严格限制在传入根内；
- 只删 mtime 超过保留窗的普通文件；符号链接/junction 不跟随、不进入、
  不删除（lstat 判定，链接既不是清理对象也不是穿越通道）；
- 缓存清理只认已知 Electron 缓存目录，凭据（auth*、Local State、*.dat、
  network）无论多旧都不碰；
- 单个路径的 OSError 计入 errors/skipped 后继续，不向上抛。
"""
from __future__ import annotations

import os
import stat
import time
from pathlib import Path

from . import orphan_gc, session_gc

# 保留窗：超过 7 天未被动过的锁/旧版文件/缓存文件才进入清理范围。
STALE_DAYS = 7

# 旧版登录 broker 文件（v5 是当前版本，绝不在此列表内）。
_LEGACY_BROKER_FILES = tuple(
    "login-broker-%s.%s" % (version, extension)
    for version in ("v1", "v2", "v3")
    for extension in ("json", "lock")
)

# 已知 Electron 缓存目录：只有这些目录内部会被裁剪，其余一律不碰。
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
_PROTECTED_NAMES = ("local state", "network")
_PROTECTED_PREFIXES = ("auth",)
_PROTECTED_SUFFIXES = (".dat",)


def _new_report(dry_run: bool) -> dict:
    return {"examined": 0, "removed": 0, "skipped": 0, "errors": 0,
            "dryRun": bool(dry_run)}


def _is_link(path: Path) -> bool:
    """符号链接/junction 判定：junction 在 Windows 上 is_symlink() 为 False，
    os.walk 仍会进入——必须显式识别，否则清理会穿透到链接目标。"""
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        return bool(is_junction and is_junction())
    except OSError:
        return True  # 判定失败按链接处理：不碰


def _inside(root: Path, path: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except (OSError, RuntimeError):
        return False


def _protected(name: str) -> bool:
    lowered = name.casefold()
    return (lowered in _PROTECTED_NAMES or lowered.startswith(_PROTECTED_PREFIXES)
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
        out["removed"] += 1
        return
    try:
        path.unlink()
        out["removed"] += 1
    except OSError:
        out["skipped"] += 1  # 正被占用：删不动就跳过，绝不重试卡住整轮


def cleanup_stale_locks(data_dir, now=None, min_age_days: float = STALE_DAYS, *,
                        runs_root=None, dry_run: bool = False) -> dict:
    """回收超期的派工锁：<data_dir>/locks/web-*.lock（同站派工锁）与
    <runs_root>/managed-sessions/*.lock（会话条目锁）。锁文件由 site_lock
    以独占方式打开，正被持有的文件在 Windows 上 unlink 会失败——直接按
    "跳过"处理，不冒险删除活跃锁。"""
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


def cleanup_legacy(data_dir, now=None, min_age_days: float = STALE_DAYS, *,
                   dry_run: bool = False) -> dict:
    """回收旧版登录 broker 的端点/锁文件：只枚举 v1~v3 的固定文件，v5 与
    其他状态文件（blackbox-test、account-auth-status、pending-scan.json）
    不进入扫描面，绝不误删。"""
    data_dir = Path(data_dir)
    cutoff = _cutoff(now, min_age_days)
    out = _new_report(dry_run)
    for name in _LEGACY_BROKER_FILES:
        _unlink_stale(data_dir / name, data_dir, cutoff, out, dry_run)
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
            out["removed"] += 1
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
            out["removed"] += 1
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


def run_housekeeping(data_dir, runs_root, now=None, *, dry_run: bool = False) -> dict:
    """汇总五类维护；每类独立捕获异常计入 errors，绝不向上抛（调用方是
    status 尾部路径，维护失败不能影响 GC 主结果）。"""
    data_dir = Path(data_dir)
    runs_root = Path(runs_root)
    report = {"dryRun": bool(dry_run), "errors": 0, "removed": 0}
    sections = (
        ("locks", lambda: cleanup_stale_locks(
            data_dir, now=now, runs_root=runs_root, dry_run=dry_run)),
        ("legacy", lambda: cleanup_legacy(data_dir, now=now, dry_run=dry_run)),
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
        except Exception:
            section = _new_report(dry_run)
            section["errors"] += 1
        report[key] = section
        report["errors"] += section["errors"]
        report["removed"] += section["removed"]
    return report