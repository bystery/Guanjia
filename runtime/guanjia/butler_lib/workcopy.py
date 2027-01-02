"""Isolated task workspaces and serialized delivery for dispatch and workflow."""
from __future__ import annotations

import fnmatch
import logging
import os
import shutil
import subprocess
import traceback
import uuid
from contextlib import nullcontext
from pathlib import Path

from . import db, process_identity, process_usage, runs_store
from .secrets import redact
from .fs_safety import is_link_or_junction, rmtree_force
from .parent_chain import RUN_ID_RE
from .path_security import canonical_cwd, canonical_display, same_cwd, scoped_file
from .runtime_config import data_dir
from .storage import site_lock

_INTERNAL_IGNORE_DIRS = {
    ".git", "__pycache__", ".pytest_cache", ".mypy_cache", "node_modules",
    ".venv", "venv", ".tox", ".idea", "workcopies", ".next", ".nuxt",
    ".cache", ".turbo",
}
_OUTPUT_IGNORE_DIRS = {"runs", "dist", "build", "out", "target", "coverage"}
_COPY_IGNORE_DIRS = _INTERNAL_IGNORE_DIRS | _OUTPUT_IGNORE_DIRS
_SENSITIVE_COPY_FILES = (".env", ".env.*", "*.pem", "*.key", "*.pfx", "*.p12", "id_rsa*")
_DEFAULT_MAX_COPY_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
_DEFAULT_MAX_COPY_FILES = 50_000
_MIN_FREE_MARGIN_BYTES = 512 * 1024 * 1024  # 512 MiB


def _copy_budget() -> tuple[int, int]:
    max_bytes = int(os.environ.get("GUANJIA_WORKCOPY_MAX_BYTES", str(_DEFAULT_MAX_COPY_BYTES)))
    max_files = int(os.environ.get("GUANJIA_WORKCOPY_MAX_FILES", str(_DEFAULT_MAX_COPY_FILES)))
    return max(1, max_bytes), max(1, max_files)


def _check_copy_budget(source: Path, dest_parent: Path) -> None:
    """Pre-flight size/count & free-space check for non-git full-copy workcopies."""
    max_bytes, max_files = _copy_budget()
    total_bytes = 0
    total_files = 0
    for directory, dirs, files in os.walk(source):
        excluded = _copy_ignore(source, directory, [*dirs, *files])
        dirs[:] = [name for name in dirs if name not in excluded]
        for name in files:
            if name in excluded:
                continue
            total_files += 1
            if total_files > max_files:
                raise RuntimeError(
                    f"E_WORKCOPY_TOO_LARGE: non-git source {source} exceeds {max_files} files"
                )
            try:
                total_bytes += (Path(directory) / name).stat().st_size
            except OSError:
                continue
            if total_bytes > max_bytes:
                raise RuntimeError(
                    f"E_WORKCOPY_TOO_LARGE: non-git source {source} exceeds {max_bytes} bytes"
                )
    probe = dest_parent if dest_parent.exists() else dest_parent.parent
    try:
        free_bytes = shutil.disk_usage(probe).free
    except OSError:
        return
    needed = total_bytes * 2 + _MIN_FREE_MARGIN_BYTES
    if free_bytes < needed:
        raise RuntimeError(
            f"E_WORKCOPY_TOO_LARGE: insufficient disk space on {probe} "
            f"(free={free_bytes}, needed>={needed})"
        )


def wc_ignore(directory, names, *, include_output_dirs: bool = False) -> set:
    ignored_dirs = _INTERNAL_IGNORE_DIRS if include_output_dirs else _COPY_IGNORE_DIRS
    return {name for name in names if name in ignored_dirs
            or name.startswith(".butler-workflow")
            or any(fnmatch.fnmatch(name.lower(), pattern) for pattern in _SENSITIVE_COPY_FILES)
            or is_link_or_junction(Path(directory) / name)}


def workflow_parallelism(plan: dict) -> int:
    workers = plan.get("maxParallel", 1)
    if type(workers) is not int or not 1 <= workers <= 16:
        raise ValueError("maxParallel 必须是 1–16 的整数")
    for task in plan["tasks"]:
        if type(task.get("readOnly", False)) is not bool:
            raise ValueError(f"E_BAD_READ_ONLY: task[{task['id']}].readOnly 必须为布尔值")
        cwd = task.get("cwd") or plan.get("cwd")
        if workers > 1 and (not cwd or not Path(cwd).is_absolute()):
            raise ValueError("并行任务需要绝对工作目录")
    return workers


def _git(cwd: Path, *args, check=True, input=None, index=None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_PREFIX",
                 "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"):
        env.pop(name, None)
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    command = ["git", "--no-optional-locks", "-C", str(cwd), "-c", f"core.hooksPath={os.devnull}",
               "-c", "user.name=Guanjia", "-c", "user.email=guanjia@localhost",
               "-c", "commit.gpgSign=false", "-c", "gc.auto=0",
               "-c", "diff.noprefix=false", "-c", "color.diff=false", "-c", "color.ui=false",
               *map(str, args)]
    result = subprocess.run(command, input=input, capture_output=True, timeout=300,
                            env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if check and result.returncode:
        raise RuntimeError(f"E_WORKCOPY_GIT: {command!r}\n"
                           f"{result.stdout.decode('utf-8', 'replace')}\n"
                           f"{result.stderr.decode('utf-8', 'replace')}")
    return result


def _git_text(cwd, *args) -> str:
    return _git(cwd, *args).stdout.decode("utf-8").strip()


def _git_paths(cwd, *args) -> list[str]:
    return [p for p in _git(cwd, *args, "-z").stdout.decode("utf-8").split("\0") if p]


def _remove_worktree(repository: Path, path: Path, *options: str) -> None:
    if is_link_or_junction(path):
        raise ValueError(f"E_WORKCOPY_UNSAFE_REMOVE: {path}")
    listed = _git_paths(repository, *options, "worktree", "list", "--porcelain")
    if any(entry.startswith("worktree ") and same_cwd(entry.removeprefix("worktree "), path) for entry in listed):
        _git(repository, *options, "worktree", "remove", "--force", path)
    _git(repository, *options, "worktree", "prune")


def _workcopies() -> Path:
    return Path(canonical_display(data_dir()) or data_dir().resolve()) / "workcopies"


def _git_root(cwd: Path) -> Path | None:
    result = _git(cwd, "rev-parse", "--show-toplevel", check=False)
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace")
        if "not a git repository" not in detail:
            raise RuntimeError(f"E_WORKCOPY_GIT_ROOT: {cwd}: {detail.strip()}")
        return None
    return Path(result.stdout.decode("utf-8").rstrip("\r\n")).resolve()


def _project_write_lock(root: Path):
    key = uuid.uuid5(uuid.NAMESPACE_URL, canonical_cwd(root) or os.path.normcase(str(root))).hex
    return site_lock(data_dir().resolve() / "locks" / f"project-write-{key}.lock", poll_s=0.01)


def _workspace_lock(workspace_id: str):
    return site_lock(data_dir().resolve() / "locks" / f"workcopy-{workspace_id}.lock", poll_s=0.02)


def _copy_ignore(source: Path, directory, names, *, include_output_dirs: bool = False) -> set:
    excluded = wc_ignore(directory, names, include_output_dirs=include_output_dirs)
    if Path(directory).relative_to(source).parts == ("runtime",):
        excluded.update({"node", "python"}.intersection(names))
    return excluded


def _copytree(source: Path, dest: Path) -> None:
    shutil.copytree(source, dest, ignore=lambda directory, names: _copy_ignore(source, directory, names))


def _path_list(values, map_path):
    return [
        ({**item, "path": map_path(item["path"])} if item.get("path") else item)
        if isinstance(item, dict) else map_path(item)
        for item in values
    ]


def _map_order(order: dict, source: Path, task_root: Path, project_root: Path) -> dict:
    cwd = task_root / source.relative_to(project_root)

    def mapped(raw: str) -> str:
        path = scoped_file(raw, source).resolve()
        if path.is_relative_to(project_root):
            target = task_root / path.relative_to(project_root)
            if not target.resolve().is_relative_to(task_root):
                raise ValueError(f"E_PATH_ESCAPES: {raw!r} -> {target}")
            return str(target)
        if project_root.is_relative_to(path):
            raise ValueError(f"E_WORKCOPY_ALLOWED_ANCESTOR: {path} includes the original workspace")
        return str(path)

    local = {**order, "cwd": str(cwd), "originalCwd": str(source)}
    for key in ("allowedPaths", "expectedArtifacts", "acceptance"):
        if key in order:
            local[key] = _path_list(order[key], mapped)
    if isinstance(order.get("childReportsFile"), str) and order["childReportsFile"]:
        local["childReportsFile"] = mapped(order["childReportsFile"])
    if not cwd.is_dir():
        raise ValueError(f"E_WORKCOPY_CWD_MISSING: {cwd}")
    return local


def uses_workspace(order: dict) -> bool:
    from .backends import get_backend
    from .dispatch_queue import DIRECT_WEB_BACKENDS

    backend = order.get("backend") or order.get("pinnedBackend")
    return (not order.get("readOnly", False) and backend not in DIRECT_WEB_BACKENDS
            and (not backend or not get_backend(backend).reply_only))


def _workcopy_id(order: dict) -> str:
    # Native CLI continuation resolves conversations by project path.
    return order.get("managedSessionId") or order["runId"]


def _remove(directory: Path, repository: Path | None = None) -> None:
    task = directory / "task"
    if not same_cwd(directory.parent, _workcopies()) or any(
        is_link_or_junction(path) for path in (directory.parent, directory, task, task / ".git")
    ):
        raise ValueError(f"E_WORKCOPY_UNSAFE_REMOVE: {directory}")
    if (task / ".git").is_file() and not (directory / "objects.git").is_dir():
        probe = _git(task, "rev-parse", "--path-format=absolute", "--git-common-dir", check=False)
        common = probe.stdout.decode("utf-8", "replace").strip() if probe.returncode == 0 else ""
        if common and Path(common).is_dir():
            lock_target = repository if (repository is not None and repository.is_dir()) else Path(common).parent
            with _project_write_lock(lock_target):
                _remove_worktree(directory, task, f"--git-dir={common}")
    elif repository is not None and repository.is_dir():
        with _project_write_lock(repository):
            _remove_worktree(repository, task)
    if directory.is_dir():
        rmtree_force(directory)


def _release(directory: Path, run_id: str, repository: Path | None = None, *, conn=None) -> dict | None:
    try:
        _remove(directory, repository)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        evidence = {"state": "failed", "error": "E_WORKCOPY_CLEANUP",
                    "directory": str(directory), "detail": redact(str(exc))}
        logging.getLogger(__name__).warning("Workspace cleanup failed for %s\n%s",
                                            directory, redact(traceback.format_exc()))
        with (db.transaction() if conn is None else nullcontext(conn)) as writer:
            if runs_store.get(run_id, conn=writer) is not None:
                runs_store.add_event(writer, run_id, "workspace_cleanup_failed", evidence)
        return evidence
    return None


_GIT_PATHS = (
    ".",
    ":(exclude,glob)**/.butler-workflow*",
    ":(exclude,glob)**/.butler-workflow*/**",
    ":(exclude,glob)**/__pycache__",
    ":(exclude,glob)**/__pycache__/**",
    ":(exclude,glob)**/*.pyc",
    ":(exclude,glob)**/*.pyo",
    ":(exclude,glob)**/.pytest_cache",
    ":(exclude,glob)**/.pytest_cache/**",
)


class Workspace:
    """A temporary checkout and its baseline, owned by a single execution."""

    def __init__(self, order: dict):
        self.order = order
        self.source = Path(order["cwd"]).resolve(strict=True)
        self.git_root = _git_root(self.source)
        self.project_root = self.git_root or self.source
        task_id = _workcopy_id(order)
        if not RUN_ID_RE.fullmatch(task_id):
            raise ValueError(f"E_WORKCOPY_RUN_ID: {task_id!r}")
        self.directory = _workcopies() / task_id
        self.task = self.directory / "task"
        self.baseline = self.directory / "baseline"
        if any(is_link_or_junction(p) for p in (self.directory.parent, self.directory, self.task)):
            raise ValueError(f"E_WORKCOPY_PATH_LINK: {self.directory}")
        if self.directory.is_relative_to(self.project_root):
            raise ValueError(f"E_WORKCOPY_DATA_INSIDE_PROJECT: {self.directory}")

    def _options(self, cwd: Path) -> tuple[str, ...]:
        if self.git_root is not None:
            return ()
        return (f"--git-dir={self.directory / 'objects.git'}", f"--work-tree={cwd}",
                "-c", "core.autocrlf=false")

    def _tree(self, cwd: Path, index: Path, *, include_output_dirs: bool = False,
              extra_paths: list[str] = ()) -> str:
        options = self._options(cwd)
        _git(cwd, *options, "read-tree", "--empty", index=index)
        if self.git_root is not None:
            entries = _git(cwd, "ls-files", "--stage", "-z", "--", *_GIT_PATHS).stdout
            if entries:
                _git(cwd, "update-index", "-z", "--index-info", input=entries, index=index)
            _git(cwd, "add", "-A", "--", *_GIT_PATHS, index=index)
        else:
            seen: set[bytes] = set()
            paths = []
            for directory, dirs, files in os.walk(cwd):
                excluded = _copy_ignore(cwd, directory, [*dirs, *files],
                                        include_output_dirs=include_output_dirs)
                dirs[:] = [name for name in dirs if name not in excluded]
                for name in files:
                    if name not in excluded:
                        rel = os.fsencode((Path(directory) / name).relative_to(cwd).as_posix())
                        seen.add(rel)
                        paths.append(rel)
            for rel_str in extra_paths:
                candidate = cwd / rel_str
                if (candidate.is_file() and not is_link_or_junction(candidate)
                        and candidate.resolve().is_relative_to(cwd.resolve())):
                    rel = os.fsencode(Path(rel_str).as_posix())
                    if rel not in seen:
                        seen.add(rel)
                        paths.append(rel)
            if paths:
                _git(cwd, *options, "--literal-pathspecs", "add", "-f",
                     "--pathspec-from-file=-", "--pathspec-file-nul",
                     input=b"\0".join(paths) + b"\0", index=index)
        return _git(cwd, *options, "write-tree", index=index).stdout.decode("ascii").strip()

    def _create_directory(self) -> None:
        workspace_id = self.directory.name
        with _workspace_lock(workspace_id):
            if not self.directory.exists():
                self.directory.mkdir(parents=True)
                return
            previous_id = self.order.get("managedPreviousRunId")
            if not previous_id:
                raise FileExistsError(f"E_WORKCOPY_EXISTS: {self.directory}")
            run_id = self.order["runId"]
            with db.connect() as conn:
                session = runs_store.session(conn, workspace_id)
                rows = {row["run_id"]: row for row in runs_store.workspace_runs(conn, workspace_id)}
                current, previous = rows.get(run_id), rows.get(previous_id)
                if (session is None or session["last_run_id"] != run_id or current is None
                        or current["session_key"] != workspace_id or current["runner_pid"] != os.getpid()
                        or current["finished_at"] is not None or previous is None
                        or previous["session_key"] != workspace_id):
                    raise RuntimeError(f"E_WORKCOPY_OWNERSHIP: {run_id} cannot reclaim {self.directory}")
                if any(_owns_workspace(row, ignore_pid=os.getpid())
                       for other_id, row in rows.items() if other_id != run_id):
                    raise RuntimeError(f"E_WORKCOPY_IN_USE: {self.directory}")
            if process_usage.directory_in_use(self.directory):
                raise RuntimeError(f"E_WORKCOPY_IN_USE: {self.directory}")
            _remove(self.directory, self.git_root)
            self.directory.mkdir()

    def prepare(self) -> tuple[dict, str]:
        if self.git_root is None:
            _check_copy_budget(self.source, self.directory.parent)
        self._create_directory()
        try:
            if self.git_root is not None:
                with _project_write_lock(self.project_root):
                    head = _git(self.git_root, "rev-parse", "--verify", "--quiet", "HEAD", check=False)
                    if head.returncode not in (0, 1):
                        raise RuntimeError(f"E_WORKCOPY_GIT_HEAD: {head.stderr!r}")
                    parent = head.stdout.decode("ascii").strip() or None
                    base = self._tree(self.git_root, self.directory / "base.index")
                    parents = ("-p", parent) if parent else ()
                    commit = _git_text(self.git_root, "commit-tree", base, *parents,
                                       "-m", f"Guanjia baseline {self.order['runId']}")
                    _git(self.git_root, "-c", "core.sparseCheckout=false",
                         "worktree", "add", "--detach", self.task, commit)
            else:
                _git(self.directory, "init", "--quiet", "--bare", self.directory / "objects.git")
                _copytree(self.source, self.task)
                base = self._tree(self.task, self.directory / "base.index")
            self.baseline.write_text(base, encoding="ascii")
            return _map_order(self.order, self.source, self.task, self.project_root), base
        except BaseException:
            self.release_after_run()
            raise

    def _diff(self, before: str, after: str, *flags: str) -> subprocess.CompletedProcess:
        return _git(self.task, *self._options(self.task), "diff", "--no-ext-diff",
                    "--no-textconv", "--no-color", *flags, before, after)

    def _merge(self, base: str, task: str, run_dir: Path, *, changed_files: list[str] = ()) -> dict:
        index = self.directory / "merge.index"
        project = self.project_root
        options = self._options(project)
        with _project_write_lock(project):
            extra = [p for p in changed_files if Path(p).parts and any(part in _OUTPUT_IGNORE_DIRS for part in Path(p).parts)] if self.git_root is None else ()
            current = self._tree(project, index, extra_paths=extra)
            merge = _git(project, *options, "merge-tree", "--write-tree", "--name-only",
                         "--no-messages", "-z", "--merge-base", base, current, task, check=False)
            oid, _, conflict_paths = merge.stdout.partition(b"\0")
            if merge.returncode not in (0, 1) or not oid:
                raise RuntimeError(f"E_WORKCOPY_MERGE: {merge.stdout!r}\n{merge.stderr!r}")
            merged = oid.decode("ascii")
            if merge.returncode == 0:
                patch = self._diff(current, merged, "--binary", "--full-index").stdout
                if not patch:
                    return {"state": "unchanged", "settledTree": current}
                apply = _git(project, *options, "apply", "--index", "--binary", "--whitespace=nowarn",
                             "-", input=patch, index=index, check=False)
                if not apply.returncode:
                    return {"state": "merged", "settledTree": merged}
                diagnostic = apply.stderr or apply.stdout
                conflicts = self._changed_files(current, merged)
            else:
                conflicts = _decode_paths(conflict_paths)
                diagnostic = b"Conflicting paths:\n" + b"\n".join(os.fsencode(path) for path in conflicts)
        ours = run_dir / "integration-side.diff"
        ours.write_bytes(self._diff(base, current, "--binary", "--full-index").stdout)
        conflict = run_dir / "conflict.diff"
        conflict.write_bytes(diagnostic + b"\n" + self._diff(current, merged, "--binary", "--full-index").stdout)
        return {"state": "conflict", "conflictFiles": conflicts,
                "integrationSideDiffFile": str(ours), "conflictDiffFile": str(conflict)}

    def _changed_files(self, before: str, after: str) -> list[str]:
        return _decode_paths(self._diff(before, after, "--name-only", "-z").stdout)

    def settle(self, base: str, run_dir: Path, *, accepted: bool) -> dict:
        if self.git_root is not None:
            with _project_write_lock(self.project_root):
                task = self._tree(self.task, self.directory / "task.index")
        else:
            task = self._tree(self.task, self.directory / "task.index", include_output_dirs=True)
        patch = run_dir / "task.diff"
        patch.write_bytes(self._diff(base, task, "--binary", "--full-index").stdout)
        changed_files = self._changed_files(base, task)
        delivery = {
            "path": str(self.source),
            "taskDiffFile": str(patch),
            "taskSummary": self._diff(base, task, "--stat").stdout.decode("utf-8", "replace").rstrip("\n"),
            "changedFiles": changed_files,
        }
        if not accepted:
            return {**delivery, "state": "rejected"}
        if task != base:
            state = self._merge(base, task, run_dir, changed_files=changed_files)
        else:
            with _project_write_lock(self.project_root):
                settled = self._tree(self.project_root, self.directory / "settled.index")
            state = {"state": "unchanged", "settledTree": settled}
        return {**delivery, **state}

    def snapshot_artifacts(self, chain: dict, run_dir: Path) -> None:
        for item in (chain.get("acceptance") or {}).get("artifacts", []):
            path = Path(item["path"]).resolve()
            if not path.is_relative_to(self.task):
                continue
            target = run_dir / "artifacts" / path.relative_to(self.task)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            item["path"] = str(target)

    def release(self) -> None:
        _remove(self.directory, self.git_root)

    def release_after_run(self, *, conn=None) -> dict | None:
        return _release(self.directory, self.order["runId"], self.git_root, conn=conn)


def _owns_workspace(row, *, ignore_pid=None) -> bool:
    if row["finished_at"] is None:
        return True
    pid = row["runner_pid"]
    return pid is not None and pid != ignore_pid and process_identity.is_alive(pid, row["runner_create_time"])


def _decode_paths(data: bytes) -> list[str]:
    return [os.fsdecode(path) for path in data.split(b"\0") if path]


def abandon(order: dict, run_dir: Path, *, conn=None) -> dict | None:
    task_id = _workcopy_id(order)
    # Durable run settlement also handles rows that could not create a workcopy.
    if not RUN_ID_RE.fullmatch(task_id):
        return None
    directory = _workcopies() / task_id
    with _workspace_lock(task_id):
        if not directory.exists():
            return None
        with (db.connect() if conn is None else nullcontext(conn)) as reader:
            rows = runs_store.workspace_runs(reader, task_id)
            if any(row["run_id"] != order["runId"] and _owns_workspace(row) for row in rows):
                return None
        if in_use := process_usage.directory_in_use(directory):
            return {
                "state": "deferred",
                "cleanup": {
                    "state": "deferred",
                    "error": "E_WORKCOPY_IN_USE",
                    "directory": str(directory),
                    "detail": in_use,
                },
            }
        if not (directory / "baseline").is_file() or not Path(order["cwd"]).is_dir():
            cleanup = _release(directory, order["runId"], conn=conn)
            return {"cleanup": cleanup} if cleanup is not None else None
        workspace = Workspace(order)
        delivery = None
        try:
            delivery = workspace.settle(workspace.baseline.read_text(encoding="ascii"), run_dir, accepted=False)
        finally:
            if delivery is not None:
                cleanup = workspace.release_after_run(conn=conn)
                if cleanup is not None:
                    delivery["cleanup"] = cleanup
        return delivery


def collect_expired(cutoff: float, *, dry_run: bool) -> dict:
    report = {"removed": 0, "wouldRemove": 0, "errors": []}
    root = _workcopies()
    if not root.is_dir():
        return report
    for directory in sorted(root.glob("w-butler-*")):
        try:
            if not RUN_ID_RE.fullmatch(directory.name):
                continue
            with _workspace_lock(directory.name):
                if not directory.exists() or directory.stat().st_mtime >= cutoff:
                    continue
                with db.connect() as conn:
                    if any(_owns_workspace(row) for row in runs_store.workspace_runs(conn, directory.name)):
                        continue
                if process_usage.directory_in_use(directory):
                    continue
                if dry_run:
                    report["wouldRemove"] += 1
                else:
                    _remove(directory)
                    report["removed"] += 1
        except (OSError, ValueError, RuntimeError) as exc:
            report["errors"].append({"path": str(directory), "error": str(exc)})
    return report
