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


def canonical_display(cwd) -> str | None:
    """Resolve a workspace path to its canonical display path (preserving filesystem casing)."""
    if isinstance(cwd, os.PathLike):
        cwd = os.fspath(cwd)
    if not isinstance(cwd, str) or not cwd.strip():
        return None
    resolved = realpath(cwd)
    if resolved is not None:
        return resolved
    try:
        return str(Path(cwd).resolve())
    except (OSError, RuntimeError, ValueError):
        return None


def canonical_cwd(cwd) -> str | None:
    """Normalize a workspace path into a comparison key (case-folded on Windows)."""
    display = canonical_display(cwd)
    return os.path.normcase(display) if display is not None else None


def same_cwd(left, right) -> bool:
    """Compare two workspace paths after realpath resolution and OS case normalization."""
    a, b = canonical_cwd(left), canonical_cwd(right)
    return a is not None and a == b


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
            if parent == ancestor:
                return None
            if not leaf:
                ancestor = parent
                continue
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


def check_attachments(items, anchor, roots, *, prefix: str = "") -> tuple[str, str] | None:
    """Validate attachment entries are non-empty strings anchored inside allowed roots."""
    for att in items or ():
        if not isinstance(att, str) or not att.strip():
            return ("E_BAD_ATTACHMENT", f"{prefix}attachments 项必须是非空路径: {att!r}")
        anchored = anchor_path(att, anchor)
        if roots and not within(anchored, roots):
            return ("E_ATTACHMENT_OUTSIDE_ROOTS", f"{prefix}attachments 项不在允许根内: {att}")
    return None


def check_allowed_paths(
    items, anchor, roots, *, error_code: str = "E_ALLOWED_PATH_OUTSIDE_ROOTS",
    prefix: str = "", resolve: bool = False,
) -> tuple[list[str], tuple[str, str] | None]:
    """Validate (and optionally realpath-resolve) allowedPaths inside allowed roots."""
    resolved_items: list[str] = []
    for item in items or ():
        anchored = anchor_path(str(item), anchor)
        target = realpath(anchored) if resolve else anchored
        if (resolve and target is None) or (roots and not within(target, roots)):
            return [], (error_code, f"{prefix}allowedPaths 项不在允许根内: {item}")
        resolved_items.append(target)
    return resolved_items, None
