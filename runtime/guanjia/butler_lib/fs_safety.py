# -*- coding: utf-8 -*-
"""Shared filesystem safety helpers for GC and housekeeping modules."""
from __future__ import annotations

import json
import os
import shutil
import stat
from pathlib import Path


def is_link_or_junction(path) -> bool:
    """Return True for symlinks, Windows junctions, or unreadable entries (fail-closed)."""
    try:
        p = Path(path)
        if p.is_symlink():
            return True
        is_junction = getattr(p, "is_junction", None)
        return bool(is_junction and is_junction())
    except OSError:
        return True


def is_within(root, path) -> bool:
    """Return True if resolved ``path`` stays strictly inside resolved ``root``."""
    try:
        return Path(path).resolve().is_relative_to(Path(root).resolve())
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


def read_json_dict(path: Path) -> dict:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def os_reason(exc: OSError) -> str:
    detail = getattr(exc, "strerror", None) or str(exc)
    return f"{type(exc).__name__}: {detail}"[:200]


def rmtree_force(path: Path) -> None:
    """Delete a directory tree safely, clearing read-only bits without following links."""
    target = Path(path)
    if is_link_or_junction(target):
        if os.path.islink(target):
            os.unlink(target)
        else:
            os.rmdir(target)
        return
    for entry in list(os.scandir(target)):
        if is_link_or_junction(entry.path):
            if os.path.islink(entry.path):
                os.unlink(entry.path)
            else:
                os.rmdir(entry.path)
            continue
        if entry.is_dir(follow_symlinks=False):
            rmtree_force(Path(entry.path))
            continue
        try:
            os.chmod(entry.path, stat.S_IWRITE)
        except OSError:
            pass
        os.unlink(entry.path)
    os.rmdir(target)


def newest_mtime(path: Path) -> float | None:
    """Return newest mtime inside ``path`` without following links; None on error."""
    newest = None

    def take(candidate: Path) -> None:
        nonlocal newest
        try:
            stamp = candidate.lstat().st_mtime
        except OSError:
            return
        newest = stamp if newest is None else max(newest, stamp)

    if is_link_or_junction(path):
        take(path)
        return newest
    if path.is_dir():
        try:
            for dirpath, dirnames, filenames in os.walk(path, topdown=True, followlinks=False):
                current = Path(dirpath)
                dirnames[:] = [name for name in dirnames if not is_link_or_junction(current / name)]
                for name in dirnames:
                    take(current / name)
                for name in filenames:
                    take(current / name)
        except OSError:
            return None
    take(path)
    return newest
