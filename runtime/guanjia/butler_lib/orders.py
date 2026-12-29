# -*- coding: utf-8 -*-
"""Unified order construction, validation, script-argv safety, and dispatch journal."""
from __future__ import annotations

import os
import re
import shutil
import shlex
import uuid
from pathlib import Path

from . import executor_policy, parent_chain, runs_store
from .driver_exec import NODE
from .backends import REGISTRY, backend_name
from .path_security import anchor_path, canonical_display, within
from .runtime_config import runs_root
from .tool_errors import ToolError

ORDER_REQUIRED = ("runId", "turnId", "requestId", "round", "cwd", "promptFile", "backend")

_PY_INTERPRETERS = frozenset({"python", "python3", "py"})
_NODE_SCRIPT_SUFFIXES = (".js", ".mjs", ".cjs")
_MODULE_NAME_RE = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)*$")
_ALLOWED_PY_MODULES = frozenset({
    "pytest",
    "unittest",
    "py_compile",
    "compileall",
    "doctest",
    "mypy",
    "ruff",
    "flake8",
})
_SCRIPT_FORMS = (
    "python|python3|py -m <module> [args]（仅限白名单测试/检查模块："
    "pytest/unittest/py_compile/compileall/doctest/mypy/ruff/flake8）；"
    "python|python3|py <.py 脚本> [args]；"
    "node --test [相对 .js/.mjs/.cjs 脚本...]；"
    "node --check <.js/.mjs/.cjs 脚本>；node <.js/.mjs/.cjs 脚本>"
)


def resolve_requested_backend(raw_backend, *, hint: str | None = None, label: str = "backend") -> str | None:
    """Validate an optional backend name and raise ToolError('E_BAD_BACKEND', ...) if invalid."""
    suffix = f"；{hint}" if hint else ""
    if raw_backend is not None and not isinstance(raw_backend, str):
        raise ToolError("E_BAD_BACKEND", f"{label} 必须是字符串{suffix}")
    stripped = raw_backend.strip() if isinstance(raw_backend, str) else ""
    if not stripped:
        return None
    resolved = backend_name(stripped)
    if resolved is None:
        raise ToolError("E_BAD_BACKEND", f"未知执行者 {stripped!r}{suffix}")
    return resolved


def path_within_scoped(path, cwd, allowed_paths) -> bool:
    roots = [cwd, *(anchor_path(root, cwd) for root in allowed_paths or [] if root)]
    return within(anchor_path(path, cwd), roots)


def norm_expected_artifacts(exp) -> list:
    out = []
    for ea in exp or []:
        if (
            isinstance(ea, dict)
            and ea.get("contains") is None
            and isinstance(ea.get("mustContain"), str)
            and ea["mustContain"]
        ):
            copy = dict(ea)
            copy["contains"] = copy["mustContain"]
            out.append(copy)
        else:
            out.append(ea)
    return out


def new_run_id() -> str:
    return "w-butler-" + uuid.uuid4().hex


def build_order(
    route_id: str | None,
    goal: str,
    task_dir: Path,
    nl: str = "",
    tag: str = "",
    *,
    mode: str | None = None,
    include_none_backend: bool = False,
    run_id: str | None = None,
) -> dict:
    from . import dispatch_contract as contract

    rid = new_run_id() if run_id is None else run_id
    if not parent_chain.RUN_ID_RE.fullmatch(rid):
        raise ValueError(f"E_BAD_RUN_ID: {rid!r}")
    resolved_dir = Path(canonical_display(task_dir) or Path(task_dir).resolve())
    root = runs_root()
    order: dict = {
        "runId": rid,
        "turnId": f"turn-{rid}",
        "requestId": f"req-{rid}",
        "round": 1,
        "cwd": str(resolved_dir),
        "promptFile": str(root / rid / f"order-prompt-{rid}.md"),
        "childReportsFile": parent_chain.child_reports_path(resolved_dir, rid),
    }
    if route_id is not None:
        backend = backend_name(route_id)
        order["backend"] = backend
        if REGISTRY[backend].reply_only:
            order["goal"] = goal
    elif include_none_backend:
        order["backend"] = None
    else:
        order["goal"] = goal
    order["butler"] = {
        "nl": nl or goal,
        "goal": goal,
        "mode": mode or ("default_auto" if route_id is not None else "queue_auto"),
        "model": None,
        "permission": contract.DEFAULT_PERMISSION,
        "sessions": 1,
        "review_requested": False,
        "tag": tag,
    }
    return order


def validate_input_fields(fields: dict) -> None:
    for key in ("allowedPaths", "attachments"):
        values = fields.get(key)
        if values is None:
            continue
        code = "E_BAD_ALLOWED_PATHS" if key == "allowedPaths" else "E_BAD_ATTACHMENTS"
        if not isinstance(values, list):
            raise ToolError(code, f"{key} 必须是字符串数组")
        for i, value in enumerate(values):
            if not isinstance(value, str) or not value.strip():
                raise ToolError(code, f"{key}[{i}] 必须是非空路径字符串")
            if key == "attachments" and not os.path.isabs(value):
                raise ToolError(code, f"{key}[{i}] 必须是已授权材料的绝对路径：{value!r}")
    if fields.get("projectContext") is not None and not isinstance(fields["projectContext"], str):
        raise ToolError("E_BAD_PROJECT_CONTEXT", "projectContext 必须是字符串")
    for key, code in (("readOnly", "E_BAD_READ_ONLY"), ("reportChildren", "E_BAD_CHILD_REPORT_MODE")):
        if key in fields and type(fields[key]) is not bool:
            raise ToolError(code, f"{key} 必须为布尔值")


def managed_session(fields: dict, backend: str | None) -> bool:
    default = backend is None or REGISTRY[backend].supports_managed_session
    managed = fields.get("managedSession", default)
    if type(managed) is not bool:
        raise ToolError("E_BAD_MANAGED_MODE", "managedSession 必须为布尔值")
    return managed


def build_and_validate_order(fields: dict, cwd: Path, *, backend: str | None,
                             pinned_backend: str | None = None, mode=None, run_id=None, tag="") -> dict:
    cwd = Path(canonical_display(cwd) or Path(cwd).resolve())
    goal = fields.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        raise ToolError("E_BAD_GOAL", "任务目标必须是非空文字")
    order = build_order(backend, goal, cwd, tag=tag, mode=mode,
                        include_none_backend=backend is None, run_id=run_id)
    order.update(goal=goal, readOnly=fields.get("readOnly", False))
    if pinned_backend is not None:
        order["pinnedBackend"] = pinned_backend
    for key in ("taskId", "allowedPaths", "attachments", "expectedArtifacts", "expectedReply",
                "acceptance", "projectContext", "model", "effort", "explicitModel", "explicitEffort",
                "contextWindow", "access", "account", "conversationId", "targetId", "parentRunId",
                "reportChildren", "managedSession", "sessionScope", "ownerSessionId", "continueFrom",
                "originalGoal", "sessionHandoff", "managedPreviousRunId"):
        if fields.get(key) is not None:
            val = fields[key]
            order[key] = val.strip() if key in ("model", "effort") and isinstance(val, str) else val
    valid, errors = validate_order_contract(order)
    if not valid:
        first = errors[0]
        raise ToolError(first["code"], first["detail"])
    return order


def validate_order(order: dict) -> tuple[bool, list[str]]:
    if not isinstance(order, dict):
        return False, ["order_not_dict"]
    missing = [k for k in ORDER_REQUIRED if k not in order]
    if missing:
        return False, [f"missing:{k}" for k in missing]
    if backend_name(order["backend"]) is None:
        return False, [f"unknown_backend:{order['backend']}"]
    if not isinstance(order["runId"], str) or not re.fullmatch(r"[A-Za-z0-9_-]+", order["runId"]):
        return False, ["invalid_run_id"]
    parent = order.get("parentRunId")
    if parent is not None and (not isinstance(parent, str) or not parent_chain.RUN_ID_RE.fullmatch(parent)):
        return False, ["invalid_parent_run_id"]
    return True, []


def _absolute_token(tok: str) -> bool:
    return bool(re.match(r"^[A-Za-z]:", tok)) or tok.startswith(("/", "\\")) or os.path.isabs(tok)


def _script_token_error(tok: str, cwd, allowed_paths) -> str | None:
    if _absolute_token(tok) or tok.startswith("-"):
        return f"脚本须为 cwd 内相对路径（禁绝对路径、盘符或选项）: {tok}"
    if cwd is not None and not path_within_scoped(tok, cwd, allowed_paths):
        return f"脚本路径超出范围（不在 cwd/allowedPaths 内）: {tok}"
    return None


def _node_exe() -> str:
    return NODE.value() or "node"


def _python_exe(token: str, cwd=None) -> tuple[str, str]:
    import sys

    found = shutil.which(token)
    if not found:
        return sys.executable, ""
    resolved = Path(found).resolve()
    if cwd is not None:
        try:
            if resolved.is_relative_to(Path(cwd).resolve()):
                return "", f"解释器不得位于 cwd 内（PATH 劫持风险）: {resolved}"
        except (OSError, ValueError):
            pass
    return str(resolved), ""


def _has_parent_segment(tok: str) -> bool:
    return ".." in re.split(r"[\\/]+", tok.strip())


def script_argv(cmd, cwd=None, allowed_paths=None) -> tuple[list[str] | None, str]:
    import sys

    if isinstance(cmd, list):
        if not cmd or not all(isinstance(tok, str) and tok.strip() for tok in cmd):
            return None, "cmd 数组必须由非空字符串组成"
        tokens = [tok.strip() for tok in cmd]
    elif isinstance(cmd, str) and cmd.strip():
        try:
            tokens = shlex.split(cmd.strip(), posix=False)
        except ValueError as exc:
            return None, f"命令引号不完整：{exc}"
        args = []
        for token in tokens:
            if token[0] in ('"', "'") and token[-1] == token[0]:
                token = token[1:-1]
            elif '"' in token or "'" in token:
                return None, "带引号的参数须完整引用，选项与值之间须留空格"
            args.append(token)
        tokens = args
    else:
        return None, "cmd 必须是非空字符串或非空字符串数组"
    if any(_has_parent_segment(tok) for tok in tokens):
        return None, "路径逃逸（..）"
    head = tokens[0].lower()
    arg_tokens: list[str] = []
    if head in _PY_INTERPRETERS:
        if len(tokens) < 2:
            return None, f"{tokens[0]} 后须给 -m <module> 或 <.py 脚本>"
        if tokens[1] == "-m":
            if len(tokens) < 3:
                return None, "-m 后须给模块名"
            module = tokens[2]
            if not _MODULE_NAME_RE.fullmatch(module) or module.split(".", 1)[0] not in _ALLOWED_PY_MODULES:
                return None, f"模块不在允许白名单内（仅支持 {', '.join(sorted(_ALLOWED_PY_MODULES))}）: {module}"
            arg_tokens = tokens[3:]
            interpreter, error = _python_exe(tokens[0], cwd)
            if error:
                return None, error
            argv = [interpreter, "-m", module, *arg_tokens]
        else:
            script_tok = tokens[1]
            if not script_tok.endswith(".py"):
                return None, f"{tokens[0]} 的解释对象须为 -m <module> 或 <相对 .py 脚本>: {script_tok}"
            if reason := _script_token_error(script_tok, cwd, allowed_paths):
                return None, reason
            arg_tokens = tokens[2:]
            argv = [sys.executable, script_tok, *arg_tokens]
    elif head == "node":
        if len(tokens) >= 2 and tokens[1] == "--test":
            for script_tok in tokens[2:]:
                if not script_tok.endswith(_NODE_SCRIPT_SUFFIXES):
                    return None, f"node --test 脚本须为 .js/.mjs/.cjs: {script_tok}"
                if reason := _script_token_error(script_tok, cwd, allowed_paths):
                    return None, reason
            argv = [_node_exe(), *tokens[1:]]
        else:
            if len(tokens) >= 2 and tokens[1] == "--check":
                if len(tokens) != 3:
                    return None, "node --check 须恰好跟一个相对脚本"
                script_tok = tokens[2]
            else:
                if len(tokens) != 2:
                    return None, "node 仅支持 --test [脚本...]、--check <脚本> 或 <脚本>"
                script_tok = tokens[1]
            if not script_tok.endswith(_NODE_SCRIPT_SUFFIXES):
                return None, f"node 脚本须为 .js/.mjs/.cjs: {script_tok}"
            if reason := _script_token_error(script_tok, cwd, allowed_paths):
                return None, reason
            argv = [_node_exe(), *tokens[1:]]
    else:
        if not tokens[0].endswith(".py"):
            return None, "首位须为 python/python3/py、node 或 cwd 内 .py 脚本"
        if reason := _script_token_error(tokens[0], cwd, allowed_paths):
            return None, reason
        arg_tokens = tokens[1:]
        argv = [sys.executable, *tokens]
    for tok in arg_tokens:
        if _absolute_token(tok):
            return None, f"参数不得为绝对路径: {tok}"
    return argv, ""


def _reply_only_violations(order: dict, exp: list, acc: list, expected_reply) -> list[str]:
    from .acceptance import RULES

    fields = []
    goal = order.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        fields.append("goal（不能为空）")
    if order.get("managedSession") is True:
        fields.append("managedSession（网页执行者无原生会话）")
    if exp:
        fields.append(f"expectedArtifacts（{len(exp)} 项，网页执行者不写文件）")
    if expected_reply is not None:
        fields.append("expectedReply（仅管理型原生会话可用）")
    for i, ac in enumerate(acc):
        kind = ac.get("type") if isinstance(ac, dict) else None
        rule = RULES.get(kind) if isinstance(kind, str) else None
        if rule is not None and not rule.web:
            fields.append(f"acceptance[{i}].type={kind}（需要文件）")
    return fields


def validate_order_contract(order: dict) -> tuple[bool, list[dict]]:
    from .acceptance import validate_checks

    errors: list[dict] = []
    try:
        validate_input_fields(order)
    except ToolError as exc:
        return False, [{"code": exc.code, "detail": exc.detail}]
    cwd = str(order.get("cwd") or "")
    allowed_paths = order.get("allowedPaths") or []
    exp = order.get("expectedArtifacts", [])
    acc = order.get("acceptance", [])
    if not isinstance(exp, list):
        return False, [{"code": "E_BAD_EXPECTED_ARTIFACTS", "detail": "expectedArtifacts 必须是数组"}]
    if not isinstance(acc, list):
        return False, [{"code": "E_BAD_ACCEPTANCE", "detail": "acceptance 必须是数组"}]
    if order.get("parentRunId") is not None and not isinstance(order["parentRunId"], str):
        errors.append({"code": "E_BAD_PARENT_RUN_ID", "detail": "parentRunId 必须是父 run 的 runId 字符串"})

    expected_reply = order.get("expectedReply")
    backend = backend_name(order.get("backend"))
    if backend and REGISTRY[backend].reply_only:
        violations = _reply_only_violations(order, exp, acc, expected_reply)
        if violations:
            errors.append({
                "code": "E_REPLY_ONLY_EXECUTOR",
                "detail": (
                    f"此执行者为网页执行者，仅支持独立的文本咨询。违规字段：{'；'.join(violations)}。"
                    "下一步：删除这些字段后重派；需要文件交付请改用 CLI 执行者，"
                    "网页回复可用 acceptance.reply_non_empty / reply_contains 验收。"
                ),
            })
        else:
            errors.extend(validate_checks(acc, cwd, allowed_paths, web=True))
        return (not errors), errors

    valid_reply = (
        order.get("managedSession") is True
        and isinstance(expected_reply, str)
        and bool(expected_reply.strip())
    )
    if expected_reply is not None and not valid_reply:
        errors.append({
            "code": "E_BAD_EXPECTED_REPLY",
            "detail": "expectedReply 只用于管理型原生会话（需 managedSession=true 且为非空文字）；网页执行者的回复验收请改用 acceptance 的 reply_contains / reply_non_empty。",
        })

    for i, ea in enumerate(exp):
        p = ea.get("path") if isinstance(ea, dict) else None
        if not isinstance(p, str) or not p or not path_within_scoped(p, cwd, allowed_paths):
            errors.append({
                "code": "E_PATH_ESCAPES",
                "detail": f"expectedArtifacts[{i}].path 越界（不在 cwd/allowedPaths 内）: {p}；当前写入边界=cwd；如需写 cwd 之外，请派工时传 allowedPaths",
            })
            continue
        if "minBytes" in ea and (type(ea["minBytes"]) is not int or ea["minBytes"] < 1):
            errors.append({"code": "E_BAD_EXPECTED_ARTIFACTS", "detail": f"expectedArtifacts[{i}].minBytes 必须是正整数"})
    errors.extend(validate_checks(acc, cwd, allowed_paths, web=False))
    return (not errors), errors


MODEL_OVERRIDE_REQUIRES_BACKEND_CODE = "E_MODEL_OVERRIDE_REQUIRES_BACKEND"
MODEL_OVERRIDE_REQUIRES_BACKEND_DETAIL = (
    "显式指定 model 或 effort 时必须同时指定 backend；平时请省略以由管家面板统一管理。"
)
PANEL_MODEL_SETTINGS_CODE = "E_QUEUE_MODEL_EFFORT_FORBIDDEN"
PANEL_MODEL_SETTINGS_DETAIL = "模型与思考档由管家面板统一配置，派工入口禁止指定 model 或 effort。"


def has_model_settings(options: dict) -> bool:
    return any(options.get(key) is not None for key in ("model", "effort"))


def validate_model_override(fields: dict, backend: str | None) -> tuple[str, str] | None:
    """Validate rare explicit model/effort overrides; requires an explicit CLI backend."""
    if not has_model_settings(fields):
        return None
    for key in ("model", "effort"):
        if key in fields and fields[key] is not None:
            if not isinstance(fields[key], str) or not fields[key].strip():
                return f"E_BAD_{key.upper()}", f"{key} 必须为非空字符串"
    if backend is None:
        return MODEL_OVERRIDE_REQUIRES_BACKEND_CODE, MODEL_OVERRIDE_REQUIRES_BACKEND_DETAIL
    adapter = REGISTRY[backend]
    if adapter.reply_only:
        return "E_WEB_DEFAULT_ONLY", "网页执行者不支持自定义 model 或 effort"
    effort = fields.get("effort")
    if effort is not None:
        cleaned = effort.strip()
        if cleaned not in ("product_default", *adapter.managed_efforts):
            supported = ", ".join(adapter.managed_efforts) or "product_default"
            return "E_EFFORT_UNSUPPORTED", f"{backend} 不支持思考档 {cleaned!r}（支持：{supported}）"
    return None


def validate_options(options: dict, backend: str) -> str | None:
    for key in ("model", "effort", "access", "account"):
        if key in options and (not isinstance(options[key], str) or not options[key].strip()):
            return f"E_BAD_{key.upper()}"
    if "access" in options and options["access"] not in executor_policy.ACCESS_MODES:
        return "E_BAD_ACCESS"
    try:
        policy = executor_policy.read(backend)
        executor_policy.execution_access(policy, options.get("access"))
        adapter = REGISTRY[backend]
        if "contextWindow" in options and (
            not adapter.can_set_context or type(options["contextWindow"]) is not int or options["contextWindow"] <= 0
        ):
            return "E_CONTEXT_WINDOW_UNSUPPORTED"
        if not adapter.managed_account_selection and options.get("account") and options["account"] != adapter.default_account:
            return "E_ACCOUNT_SELECTION_UNSUPPORTED"
        if adapter.reply_only:
            if options.get("model") not in (None, adapter.default_model) or options.get("effort") not in (None, "product_default"):
                return "E_WEB_DEFAULT_ONLY"
            return "E_EXECUTOR_DISABLED" if policy.get("enabled") is False else None
        if (effort := options.get("effort")) is not None and effort.strip() not in ("product_default", *adapter.managed_efforts):
            return "E_EFFORT_UNSUPPORTED"
        if options.get("explicitModel") is True and options.get("model") is not None:
            return "E_EXECUTOR_DISABLED" if policy.get("enabled") is False else None
        requested = (options.get("model") if options.get("nativeSessionId") else None) or policy.get("defaultModel")
        return executor_policy.denies(policy, adapter.parse_model(requested)[0] if requested else None)
    except (OSError, ValueError):
        return "E_EXECUTOR_POLICY_INVALID"


def check_duplicate_request(order: dict, *, conn=None) -> tuple[bool, dict | None]:
    row = runs_store.find_request(order["requestId"], conn=conn)
    return (True, None) if row is None else (False, runs_store.order_of(row))


def goal_summary(goal, limit: int = 160) -> str:
    return " ".join(str(goal).split())[:limit]


def record_dispatch(conn, order: dict, root: Path) -> None:
    runs_store.insert_run(conn, root, order)
