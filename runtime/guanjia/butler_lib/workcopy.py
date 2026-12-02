# -*- coding: utf-8 -*-
"""Lazy workcopy isolation (git worktree + copytree fallback) for workflow tasks."""
from __future__ import annotations

import fnmatch
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

from .backends import get_backend
from .fs_safety import is_link_or_junction, rmtree_force
from .orders import backend_name
from .path_security import realpath, scoped_file, within

_COPY_IGNORE_DIRS = {
    ".git", "__pycache__", ".pytest_cache", ".mypy_cache",
    "node_modules", ".venv", "venv", ".tox", ".idea", "workcopies", "runs",
    "dist", "build", "out", "target", ".next", ".nuxt", ".cache",
    "coverage", ".turbo",
}
_SHARED_RUNTIME_DIRS = ("node", "python")
_SENSITIVE_COPY_FILES = (".env", ".env.*", "*.pem", "*.key", "*.pfx", "*.p12", "id_rsa*")


def isolation_groups(plan: dict) -> dict:
    workers = plan.get("maxParallel", 1)
    if isinstance(workers, int) and not isinstance(workers, bool) and workers <= 1:
        return {}
    groups: dict[str, list] = {}
    for t in plan.get("tasks") or []:
        route = t.get("backend") or t.get("pinnedBackend")
        if route:
            backend = backend_name(route)
            if backend is None:
                raise ValueError(f"E_UNKNOWN_BACKEND: task[{t.get('id')}]: {route!r}")
            if get_backend(backend).reply_only:
                continue
        cwd = t.get("cwd") or plan.get("cwd")
        if not cwd:
            continue
        groups.setdefault(str(Path(cwd).resolve()), []).append(t)
    return {src: ts for src, ts in groups.items() if len(ts) >= 2 and Path(src).is_dir()}


def isolation_map(plan: dict) -> dict[str, str]:
    return {str(t.get("id")): src for src, ts in isolation_groups(plan).items() for t in ts}


def workflow_parallelism(plan: dict) -> int:
    workers = plan.get("maxParallel", 1)
    if type(workers) is not int or workers < 1:
        raise ValueError("maxParallel 必须是 ≥1 的整数")
    if workers == 1:
        return workers
    isolated = {t.get("id") for ts in isolation_groups(plan).values() for t in ts}
    stages: dict = {}
    for task in plan["tasks"]:
        raw_cwd = task.get("cwd") or plan.get("cwd")
        if not isinstance(raw_cwd, str) or not Path(raw_cwd).is_absolute():
            raise ValueError("并行任务需要独立的绝对工作目录")
        cwd = Path(raw_cwd).resolve()
        if any(not within(scoped_file(path, cwd), [cwd]) for path in (task.get("allowedPaths") or ())):
            raise ValueError("并行任务的允许路径必须留在各自的工作目录内")
        if task.get("id") in isolated:
            cwd = cwd / "workcopies" / str(task.get("id"))
        peers = stages.setdefault(task.get("stage", 1), [])
        if any(cwd.is_relative_to(peer) or peer.is_relative_to(cwd) for peer in peers):
            raise ValueError("同阶段并行任务的工作目录不能重叠")
        peers.append(cwd)
    return workers


def workflow_dependency_warnings(plan: dict) -> list[str]:
    workers = plan.get("maxParallel", 1)
    if type(workers) is not int or workers <= 1:
        return []
    groups = isolation_groups(plan)
    if not groups or not any(t.get("deps") for t in plan.get("tasks") or []):
        return []
    involved = "；".join(
        f"{src}（任务 {', '.join(str(t.get('id')) for t in ts)}）"
        for src, ts in sorted(groups.items())
    )
    return [
        f"maxParallel={workers} 且多任务共享同一目录（{involved}）且有 deps 依赖边：并行+共享目录"
        "会做 workcopy 隔离，下游只继承最近验证的同目录上游副本。需汇总多份上游产物时，请安排串行"
        "（maxParallel=1）或在独立目录间显式交接文件。"
    ]


def wc_ignore(_dir, names) -> set:
    out = {
        n
        for n in names
        if n in _COPY_IGNORE_DIRS or n.startswith(".butler-workflow") or n == "workcopies"
    }
    isjunction = getattr(os.path, "isjunction", None)
    for n in names:
        if n in out:
            continue
        if any(fnmatch.fnmatch(n.lower(), pat) for pat in _SENSITIVE_COPY_FILES):
            out.add(n)
            continue
        try:
            p = Path(_dir) / n
            if p.is_symlink() or (isjunction and isjunction(p)):
                out.add(n)
        except OSError:
            out.add(n)
    return out


def _git_run(cwd: Path, *args, binary: bool = False):
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=not binary,
        timeout=300,
        encoding=None if binary else "utf-8",
        errors=None if binary else "replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _git_paths(cwd: Path, *args) -> list[str]:
    result = _git_run(cwd, *args, "-z")
    if result.returncode != 0:
        raise ValueError((result.stderr or "git 查询失败").strip()[:300])
    return [item for item in (result.stdout or "").split("\0") if item]


def _worktree_eligible(seed: Path) -> bool:
    try:
        result = _git_run(seed, "rev-parse", "--show-toplevel")
    except (OSError, ValueError):
        return False
    if result.returncode != 0:
        return False
    try:
        if Path(result.stdout.strip()).resolve() != seed.resolve():
            return False
        head = _git_run(seed, "rev-parse", "--verify", "--quiet", "HEAD")
        return head.returncode == 0
    except OSError:
        return False


def _copy_filtered(seed: Path, dest: Path, rel: str) -> None:
    parts = Path(rel).parts
    if any(part in _COPY_IGNORE_DIRS or part.startswith(".butler-workflow") for part in parts):
        return
    if len(parts) >= 2 and parts[0] == "runtime" and parts[1] in _SHARED_RUNTIME_DIRS:
        return
    if any(fnmatch.fnmatch(Path(rel).name.lower(), pat) for pat in _SENSITIVE_COPY_FILES):
        return
    src, dst = seed / rel, dest / rel
    try:
        if src.is_file() and not src.is_symlink():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        elif not src.exists() and dst.exists() and not dst.is_dir():
            dst.unlink()
    except OSError as exc:
        raise ValueError(f"E_WORKCOPY_SYNC_FAILED: {rel} ({exc})") from exc


def _git_worktree_create(seed: Path, dest: Path) -> bool:
    if not _worktree_eligible(seed):
        return False
    result = _git_run(seed, "worktree", "add", "--detach", str(dest), "HEAD")
    result.check_returncode()
    try:
        dirty = _git_paths(seed, "diff", "HEAD", "--name-only")
        untracked = _git_paths(seed, "ls-files", "--others", "--exclude-standard")
        for rel in [*dirty, *untracked]:
            _copy_filtered(seed, dest, rel)
    except (OSError, ValueError):
        _git_run(seed, "worktree", "remove", "--force", str(dest)).check_returncode()
        raise
    return True


def _dep_ids_transitive(task_id: str, tasks_by_id: dict) -> list[str]:
    seen: list[str] = []
    stack = list((tasks_by_id.get(task_id) or {}).get("deps") or [])
    while stack:
        dep = str(stack.pop())
        if dep in seen or dep not in tasks_by_id:
            continue
        seen.append(dep)
        stack.extend((tasks_by_id.get(dep) or {}).get("deps") or [])
    return seen


def _copy_order_paths(task: dict, source: Path, dest: Path) -> dict:
    def mapped(raw: str) -> str:
        resolved = realpath(scoped_file(raw, source))
        if resolved is None or not Path(resolved).is_relative_to(source):
            raise ValueError(f"E_PATH_ESCAPES: task[{task['id']}] 工作副本路径越界: {raw!r}")
        target = dest / Path(resolved).relative_to(source)
        target_resolved = realpath(target)
        if target_resolved is None or not Path(target_resolved).is_relative_to(dest):
            raise ValueError(f"E_PATH_ESCAPES: task[{task['id']}] 工作副本目标越界: {target}")
        return str(target)

    def entry(item):
        if isinstance(item, dict):
            return {**item, "path": mapped(item["path"])} if item.get("path") else item
        return mapped(str(item))

    fields = {}
    for key in ("allowedPaths", "expectedArtifacts", "outputs", "artifacts"):
        if task.get(key) is not None:
            fields[key] = [entry(item) for item in task[key]]
    if task.get("acceptance") is not None:
        fields["acceptance"] = [entry(item) for item in task["acceptance"]]
    return fields


def ensure_work_copy(task: dict, ctx: dict, iso_map: dict, plan: dict, ledger: dict) -> None:
    tid = str(task.get("id") or "")
    src_key = iso_map.get(tid)
    if not src_key:
        return
    wc_root = Path(ctx.get("state_dir") or ".") / "workcopies"
    dest = wc_root.resolve() / tid
    if (is_link_or_junction(wc_root) or dest.parent != wc_root.resolve()
            or dest.resolve() != dest or is_link_or_junction(dest)):
        raise ValueError(f"E_BAD_PLAN: 副本路径越界 taskId={tid!r}")
    source = seed = Path(src_key)
    remapped = _copy_order_paths(task, source, dest)
    if not dest.exists():
        tasks_by_id = {str(t.get("id")): t for t in plan.get("tasks") or []}
        verified = ctx["verified_tasks"]
        with ledger["lock"]:
            completed_at = dict(ledger["completed_at"])
        best: Path | None = None
        best_key = None
        for dep in _dep_ids_transitive(tid, tasks_by_id):
            if iso_map.get(dep) != src_key or dep not in verified:
                continue
            cand = wc_root / dep
            if not cand.is_dir():
                continue
            stamp = completed_at.get(dep)
            if stamp is None:
                stamp = time.mktime(time.strptime(verified[dep][0], "%Y-%m-%dT%H:%M:%S"))
            key = (stamp, dep)
            if best_key is None or key > best_key:
                best, best_key = cand, key
        if best is not None:
            seed = best
        wc_root.mkdir(parents=True, exist_ok=True)
        mode = "git_worktree" if _git_worktree_create(seed, dest) else "copytree"
        if mode == "copytree":
            def _ignore(dirpath, names, _root=Path(seed)):
                ignored = wc_ignore(dirpath, names)
                try:
                    rel = Path(dirpath).resolve().relative_to(_root.resolve())
                except (OSError, ValueError):
                    return ignored
                if rel.parts == ("runtime",):
                    ignored.update(n for n in names if n in _SHARED_RUNTIME_DIRS)
                return ignored

            staging = wc_root / f".{tid}.{uuid.uuid4().hex}.tmp"
            try:
                shutil.copytree(seed, staging, ignore=_ignore)
                staging.rename(dest)
            finally:
                if staging.is_dir():
                    rmtree_force(staging)
    else:
        mode = "reused"
    for key, entries in remapped.items():
        for item in entries:
            target = item.get("path") if isinstance(item, dict) else item
            if target and not within(target, [dest]):
                raise ValueError(f"E_PATH_ESCAPES: task[{tid}] 工作副本目标越界: {key}: {target}")
    task.update(remapped, cwd=str(dest))
    with ledger["lock"]:
        ledger.setdefault("created", []).append({"task": tid, "path": str(dest), "seed": str(seed), "mode": mode})
