"""Connection state and shared run access rules for MCP tools."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import BoundedSemaphore, Lock

from butler_lib.fs_safety import read_json_dict

from butler_lib import account_login, runs_store, runtime_config, session_access
from butler_lib.backends import backend_name, get_backend
from butler_lib.jsonrpc import WORKER_COUNT
from butler_lib.path_security import realpath as _realpath, within as _within
from butler_lib.storage import STATE_FILENAME
from butler_lib.tool_errors import ToolError as _ToolError

RUN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


# Reserve half of the JSON-RPC pool for calls that do not wait for a run.
_wait_slots = BoundedSemaphore(WORKER_COUNT // 2)


@contextmanager
def wait_budget(seconds: int):
    acquired = seconds > 0 and _wait_slots.acquire(blocking=False)
    try:
        yield seconds if acquired else 0
    finally:
        if acquired:
            _wait_slots.release()


def watch_command(script: str, *args) -> dict:
    watcher = Path(__file__).with_name(script)
    exe = Path(sys.executable)
    if os.name == "nt":
        # Must use console python.exe (not pythonw.exe): GUI-subsystem executables return
        # immediately in PowerShell/pwsh with empty stdout and get killed by Job Objects.
        console_py = exe.with_name("python.exe")
        program = console_py if console_py.is_file() else exe
    else:
        program = exe
    return {"program": str(program), "args": ["-X", "utf8", str(watcher), *map(str, args)]}


@dataclass
class McpContext:
    runs_root: Callable[[], Path]
    allowed_roots: Callable[[], tuple[list, str]]
    spawn_runner_detached: Callable[..., tuple[subprocess.Popen, bool]]
    log: Callable[..., None]
    picker_page: Path
    version: str
    visible_tools: tuple[dict, ...] = ()
    runner_command: tuple[str, ...] = (sys.executable, "-X", "utf8", "-m", "butler_lib.dispatch_worker")
    workflow_runner_command: tuple[str, ...] = (sys.executable, "-X", "utf8", "-m", "butler_lib.workflow_runner")
    connection_scope: str = field(default_factory=lambda: "connection:" + uuid.uuid4().hex)
    local_picker: object | None = None
    local_picker_lock: Lock = field(default_factory=Lock, init=False, repr=False)
    picker_start_lock: Lock = field(default_factory=Lock, init=False, repr=False)
    login_jobs: account_login.LoginJobs = field(
        default_factory=lambda: account_login.LoginJobs(lambda backend: get_backend(backend).default_pool()),
        init=False,
    )

    def session_scope(self, args: dict) -> str | None:
        owner = args.get("ownerSessionId")
        if owner is not None:
            if not isinstance(owner, str) or not owner.strip() or len(owner) > 200:
                raise _ToolError("E_BAD_MANAGED_OWNER", "ownerSessionId 必须是 1–200 字符的非空字符串")
            return "owner:" + owner
        with self.local_picker_lock:
            if self.local_picker is not None:
                return self.connection_scope
        return None

    def run_visible(self, root: Path, run_id: str, scope: str | None) -> bool:
        order = _run_order(root, run_id)
        return order is not None and self.record_visible(order, scope)

    def record_visible(self, record: dict, scope: str | None) -> bool:
        if scope is not None:
            return session_access.owns(record, scope)
        return session_access.owns(record, None) or session_access.owns(record, self.connection_scope)

    def located_run(self, args: dict, *, strict_owner: bool = False, **bad_extra) -> tuple[Path | None, str, dict | None]:
        raw = require(args, "runId")
        root = self.runs_root()
        run_id, order, error = resolve_run_id(root, raw)
        if error is not None:
            fallback = raw.strip() if isinstance(raw, str) else str(raw)
            return None, fallback, {**error, **bad_extra}
        mismatch = owner_mismatch(order, args)
        if mismatch and strict_owner:
            return None, run_id, {
                "runId": run_id,
                "error": "E_MANAGED_SCOPE_MISMATCH",
                "detail": _scope_mismatch_detail(mismatch),
                "ownerMismatch": mismatch,
                "isError": True,
                **bad_extra,
            }
        return root, run_id, None

    def workflow_scope_matches(self, directory: Path, scope: str | None) -> bool:
        plan_path = directory / "plan.json"
        state_path = directory / STATE_FILENAME
        for path in (plan_path, state_path):
            if path.is_symlink():
                return False
            if not path.is_file():
                continue
            data = read_json_dict(path)
            plan = data if path == plan_path else data.get("plan", {})
            if not isinstance(plan, dict) or not self.record_visible(plan, scope):
                return False
        return plan_path.is_file() or state_path.is_file() or session_access.owns({}, scope)

    def visible_workflows(self, cwd: Path, items: list, scope: str | None) -> list:
        visible = []
        for item in items:
            path = str(item.get("stateDir") or "").strip()
            if not path or not _within(path, [str(cwd)]) or _realpath(path) == _realpath(cwd):
                if session_access.owns({}, scope):
                    visible.append(item)
                continue
            if self.workflow_scope_matches(Path(path), scope):
                visible.append(item)
        return visible


_SCOPE_MISMATCH_DETAIL = (
    "该 run 的归属会话与本次显式传入的 ownerSessionId 不一致。"
    "查看结果/停止可省略 ownerSessionId；续聊必须使用派工回执里的 ownerSessionId"
)


def _scope_mismatch_detail(mismatch: dict) -> str:
    return (
        f"显式传入的 ownerSessionId={mismatch.get('provided')} 与记录的 ownerSessionId={mismatch.get('recorded')} 不一致。"
        "查看结果/停止可省略 ownerSessionId；续聊必须使用派工回执里的 ownerSessionId"
    )


def allowed_roots() -> tuple[list, str]:
    cfg = runtime_config.data_dir() / "mcp-allowed-roots.json"
    try:
        raw = json.loads(cfg.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        raise _ToolError("E_ALLOWED_ROOTS_CONFIG", "工作区边界配置不可读，请检查 mcp-allowed-roots.json") from exc
    else:
        items = raw.get("allowedRoots") if isinstance(raw, dict) else raw
        if not isinstance(items, list) or not all(isinstance(item, str) and item.strip() for item in items):
            raise _ToolError("E_ALLOWED_ROOTS_CONFIG", "mcp-allowed-roots.json 需为路径字符串数组")
        if items:
            return items, str(cfg)
    env = os.environ.get("GUANJIA_ALLOWED_ROOTS")
    if env and env.strip():
        parts = [p for p in re.split(r"[;,]", env) if p.strip()]
        if parts:
            return parts, "env:GUANJIA_ALLOWED_ROOTS"
    return [], "none"


def require(args: dict, key: str):
    v = args.get(key)
    if v is None or (isinstance(v, str) and not v.strip()):
        if key == "cwd":
            raise _ToolError("E_MISSING_PARAM", "缺少工作目录 cwd：宿主未提供已授权工作区，请指定绝对路径后重试。")
        raise _ToolError("E_MISSING_PARAM", f"缺少必填参数: {key}")
    return v


def require_cwd(args: dict) -> str:
    cwd = require(args, "cwd")
    if not isinstance(cwd, str):
        raise _ToolError("E_BAD_CWD", "工作目录 cwd 必须是字符串")
    return cwd


def _bad_run_id(run_id: str, **extra) -> dict:
    return {
        "runId": run_id,
        "error": "E_BAD_RUN_ID",
        "detail": "runId 含非法字符：只允许字母、数字、点、下划线、连字符，且以字母或数字开头",
        "isError": True,
        **extra,
    }


def _run_order(root: Path, run_id: str) -> dict | None:
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        return None
    row = runs_store.get(run_id)
    return runs_store.order_of(row) if row is not None else None


def _recent_runs_brief(root: Path, *, limit: int = 5) -> list:
    from butler_lib.orders import goal_summary

    return [{"runId": row["run_id"], "goalSummary": goal_summary(row["goal"])}
            for row in runs_store.list_runs(limit=limit)]


def resolve_run_id(root: Path, raw) -> tuple[str | None, dict | None, dict | None]:
    text = raw.strip() if isinstance(raw, str) else ""
    if not text or not RUN_ID_RE.fullmatch(text):
        return None, None, _bad_run_id(text or str(raw))
    order = _run_order(root, text)
    if order is not None:
        return text, order, None
    rows = runs_store.prefix(text)
    if len(rows) == 1:
        return rows[0]["run_id"], runs_store.order_of(rows[0]), None
    if len(rows) > 1:
        return None, None, {"runId": text, "error": "E_RUN_ID_AMBIGUOUS", "isError": True,
                            "detail": "runId 前缀同时匹配多个管家轮次：请改用完整 runId",
                            "candidates": [row["run_id"] for row in rows[:10]]}
    error = {"runId": text, "error": "E_RUN_NOT_FOUND", "isError": True,
             "detail": "找不到该 runId 对应的管家轮次：请核对是否原样取自派工回执（支持唯一前缀）"}
    recent = _recent_runs_brief(root)
    if recent:
        error["recentRuns"] = recent
    return None, None, error


def owner_mismatch(order: dict, args: dict) -> dict | None:
    provided = args.get("ownerSessionId") if isinstance(args, dict) else None
    recorded = order.get("ownerSessionId") if isinstance(order, dict) else None
    if not isinstance(provided, str) or not provided.strip():
        return None
    if not isinstance(recorded, str) or not recorded.strip() or provided == recorded:
        return None
    return {"provided": provided, "recorded": recorded}


def require_run_scope(root: Path, run_id: str, args: dict, *, strict_owner: bool = False) -> str:
    resolved, order, error = resolve_run_id(root, run_id)
    if error is not None:
        raise _ToolError(
            error["error"],
            error.get("detail") or _SCOPE_MISMATCH_DETAIL,
            extra={k: v for k, v in error.items() if k not in ("error", "detail", "isError", "runId")},
        )
    mismatch = owner_mismatch(order, args)
    if mismatch and strict_owner:
        raise _ToolError("E_MANAGED_SCOPE_MISMATCH", _scope_mismatch_detail(mismatch))
    return resolved


def check_session_access(value) -> None:
    backend = backend_name(value)
    if backend and (error := session_access.denial(backend)):
        raise _ToolError(
            error,
            f"未获准使用 {backend}：请在管家配置面板（{runtime_config.panel_url()}）勾选该执行者并保存后重试",
        )
