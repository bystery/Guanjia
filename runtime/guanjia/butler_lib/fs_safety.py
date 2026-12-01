# -*- coding: utf-8 -*-
"""Shared filesystem safety helpers for GC and housekeeping modules."""
from __future__ import annotations

import json
import os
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


def tree_entries(root: Path):
    """Yield paths and metadata without traversing symlinks or junctions."""
    pending = [Path(root)]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                path = Path(entry.path)
                if is_link_or_junction(path):
                    continue
                metadata = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(metadata.st_mode):
                    pending.append(path)
                yield path, metadata


def newest_mtime(path: Path) -> float | None:
    """Return the newest mtime from a complete scan, or None on error."""
    try:
        root = path.lstat()
        if not stat.S_ISDIR(root.st_mode) or is_link_or_junction(path):
            return root.st_mtime
        newest = max((item.st_mtime for _, item in tree_entries(path)), default=root.st_mtime)
        return max(root.st_mtime, newest)
    except OSError:
        return None
