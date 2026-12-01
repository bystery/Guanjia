"""Connection state and shared run access rules for MCP tools."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from butler_lib import managed_cli, runtime_config, session_access
from butler_lib.backends import backend_name
from butler_lib.login_broker import LoginBroker
from butler_lib.path_security import realpath as _realpath, within as _within
from butler_lib.storage import STATE_FILENAME, read_journal
from butler_lib.tool_errors import ToolError as _ToolError

RUN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


@dataclass
class McpContext:
    runs_root: Callable[[], Path]
    allowed_roots: Callable[[], tuple[list, str]]
    spawn_runner_detached: Callable[..., tuple[subprocess.Popen, bool]]
    log: Callable[..., None]
    picker_page: Path
    version: str
    runtime_source: str
    runner_command: tuple[str, ...] = (sys.executable, "-m", "butler_lib.dispatch_worker")
    workflow_runner_command: tuple[str, ...] = (sys.executable, "-m", "butler_lib.mcp_workflow_runner")
    connection_scope: str = field(default_factory=lambda: "connection:" + uuid.uuid4().hex)
    local_pickers: dict = field(default_factory=dict)
    login_jobs: LoginBroker = field(init=False)

    def __post_init__(self) -> None:
        self.login_jobs = LoginBroker(self._spawn_login_runner)

    def _spawn_login_runner(self, cmd):
        process, _ = self.spawn_runner_detached(cmd, runtime_config.data_dir() / "login-broker.log")
        return process

    def session_scope(self, args: dict, *, picker=False) -> str | None:
        owner = args.get("ownerSessionId")
        if owner is not None:
            if not isinstance(owner, str) or not owner.strip() or len(owner) > 200:
                raise _ToolError("E_BAD_MANAGED_OWNER", "ownerSessionId 必须是 1–200 字符的非空字符串")
            return "owner:" + owner
        if picker or self.connection_scope in self.local_pickers:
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
        raw = str(require(args, "runId"))
        root = self.runs_root()
        run_id, order, error = resolve_run_id(root, raw)
        if error is not None:
            return None, raw, {**error, **bad_extra}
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
            data = managed_cli.read(path)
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
    if os.environ.get("GUANJIA_DATA_DIR", "").strip() or os.environ.get("GUANJIA_QODER_DATA_DIR", "").strip():
        cfg = runtime_config.data_dir() / "mcp-allowed-roots.json"
        if cfg.is_file():
            try:
                raw = json.loads(cfg.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError) as exc:
                raise _ToolError("E_ALLOWED_ROOTS_CONFIG", "工作区边界配置不可读，请检查 mcp-allowed-roots.json") from exc
            items = raw.get("allowedRoots") if isinstance(raw, dict) else raw
            if not isinstance(items, list) or not all(isinstance(item, str) and item.strip() for item in items):
                raise _ToolError("E_ALLOWED_ROOTS_CONFIG", "mcp-allowed-roots.json 需为非空路径字符串数组")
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
    directory = root / run_id
    if directory.resolve() != root.resolve() / run_id:
        return None
    path = directory / "order.json"
    if path.is_symlink():
        return None
    try:
        order = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    if not isinstance(order, dict) or order.get("runId", run_id) != run_id:
        return None
    return order


def _recent_runs_brief(root: Path, *, limit: int = 5) -> list | None:
    try:
        tail = read_journal(Path(root))[-10:]
    except Exception:
        return None
    out = []
    for entry in reversed(tail):
        run_id = entry.get("runId")
        if not isinstance(run_id, str) or not run_id:
            continue
        brief = {"runId": run_id}
        if isinstance(entry.get("goalSummary"), str) and entry["goalSummary"].strip():
            brief["goalSummary"] = entry["goalSummary"]
        if isinstance(entry.get("recorded_at"), str) and entry["recorded_at"].strip():
            brief["recordedAt"] = entry["recorded_at"]
        out.append(brief)
        if len(out) == limit:
            break
    return out or None


def resolve_run_id(root: Path, raw) -> tuple[str | None, dict | None, dict | None]:
    text = raw.strip() if isinstance(raw, str) else ""
    if not text or not RUN_ID_RE.fullmatch(text):
        return None, None, _bad_run_id(text or str(raw))
    try:
        if (Path(root) / text).is_dir() and (Path(root) / text).resolve() == Path(root).resolve() / text:
            return text, (_run_order(root, text) or {}), None
    except OSError:
        pass
    try:
        base = Path(root).resolve()
        names = sorted(
            child.name
            for child in Path(root).iterdir()
            if child.name.startswith(text)
            and RUN_ID_RE.fullmatch(child.name)
            and child.is_dir()
            and child.resolve() == base / child.name
        )
    except OSError:
        names = []
    if not names:
        error = {
            "runId": text,
            "error": "E_RUN_NOT_FOUND",
            "detail": "找不到该 runId 对应的管家轮次：请核对是否原样取自派工回执（支持唯一前缀）",
            "isError": True,
        }
        recent = _recent_runs_brief(root)
        if recent is not None:
            error["recentRuns"] = recent
            error["detail"] += "；请从下方 recentRuns 或派工回执原样复制"
        return None, None, error
    if len(names) > 1:
        return None, None, {
            "runId": text,
            "error": "E_RUN_ID_AMBIGUOUS",
            "detail": "runId 前缀同时匹配多个管家轮次：请改用完整 runId",
            "candidates": names[:10],
            "isError": True,
        }
    resolved = names[0]
    return resolved, (_run_order(root, resolved) or {}), None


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
