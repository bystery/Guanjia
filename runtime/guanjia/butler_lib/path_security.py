"""Resolve real filesystem targets before comparing workspace boundaries."""
from __future__ import annotations

import ntpath
import os
from pathlib import Path


def scoped_file(path, cwd) -> Path:
    """产物文件定位单一规则：绝对原样，否则相对 cwd。观测（observation）
    与验收（accept_order）共用——两侧必须看同一批文件，否则"已落盘"
    引导会指向验收不认的路径。"""
    raw = str(path)
    return Path(raw) if os.path.isabs(raw) else Path(str(cwd)) / raw


def anchor_path(path, cwd) -> str:
    raw = str(path)
    return raw if os.path.isabs(raw) or ntpath.splitdrive(raw)[0] else os.path.join(str(cwd), raw)


def normalized_path(value) -> str | None:
    try:
        return os.path.normcase(os.path.abspath(os.fspath(value)))
    except (TypeError, ValueError, OSError):
        return None


def realpath(path) -> str | None:
    raw = str(path)
    if ntpath.splitdrive(raw)[0] and not os.path.isabs(raw):
        return None
    ancestor = anchor_path(raw, os.getcwd())
    missing = []
    while True:
        try:
            resolved = os.path.realpath(ancestor, strict=True)
            return os.path.normpath(os.path.join(resolved, *reversed(missing)))
        except FileNotFoundError:
  # A broken link can acquire a target later. Treat it as unresolved.
            if os.path.lexists(ancestor):
                return None
            parent, leaf = os.path.split(ancestor)
            if parent == ancestor or not leaf:
                return None
            missing.append(leaf)
            ancestor = parent
        except (OSError, ValueError):
            return None


def within(path, roots) -> bool:
    resolved = realpath(path)
    if resolved is None:
        return False
    target = os.path.normcase(resolved)
    for root in roots:
        resolved_root = realpath(root)
        if resolved_root is None:
            continue
        anchor = os.path.normcase(resolved_root)
        try:
            if os.path.commonpath((target, anchor)) == anchor:
                return True
        except ValueError:
            continue
    return False
