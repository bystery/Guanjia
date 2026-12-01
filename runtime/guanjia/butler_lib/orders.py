# -*- coding: utf-8 -*-
"""Unified order construction, validation, script-argv safety, and dispatch journal."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import uuid
from pathlib import Path

from . import executor_policy, parent_chain
from .backend_runtime import NODE
from .backends import REGISTRY, backend_name
from .path_security import anchor_path, within
from .runtime_config import runs_root
from .storage import file_lock, journal_path, now_iso, read_journal

ORDER_REQUIRED = ("runId", "turnId", "requestId", "round", "cwd", "promptFile", "backend")

_PY_INTERPRETERS = frozenset({"python", "python3", "py"})
_NODE_SCRIPT_SUFFIXES = (".js", ".mjs", ".cjs")
_MODULE_NAME_RE = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)*$")
_SCRIPT_FORMS = (
    "python|python3|py -m <module> [args]（module 如 pytest/unittest.case）；"
    "python|python3|py <.py 脚本> [args]；"
    "node --check <.js/.mjs/.cjs 脚本>；node <.js/.mjs/.cjs 脚本>"
)
_REPLY_ONLY_FILE_ACCEPTANCE = ("file_contains", "file_not_empty", "script")
_REPLY_ONLY_ACCEPTANCE = ("reply_non_empty", "reply_contains")

JOURNAL_TRIM_THRESHOLD = 1200
JOURNAL_TRIM_KEEP = 600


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


def build_order(
    route_id: str | None,
    goal: str,
    task_dir: Path,
    nl: str = "",
    tag: str = "",
    *,
    mode: str | None = None,
    include_none_backend: bool = False,
) -> dict:
    from . import dispatch_contract as contract

    rid = "w-butler-" + uuid.uuid4().hex
    resolved_dir = Path(task_dir).resolve()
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
    if _absolute_token(tok):
        return f"脚本须为 cwd 内相对路径（禁绝对路径/盘符）: {tok}"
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


def script_argv(cmd, cwd=None, allowed_paths=None) -> tuple[list[str] | None, str]:
    import sys

    c = str(cmd or "").strip()
    if not c:
        return None, "cmd 为空"
    if ".." in c:
        return None, "路径逃逸（..）"
    tokens = c.split()
    head = tokens[0].lower()
    arg_tokens: list[str] = []
    if head in _PY_INTERPRETERS:
        if len(tokens) < 2:
            return None, f"{tokens[0]} 后须给 -m <module> 或 <.py 脚本>"
        if tokens[1] == "-m":
            if len(tokens) < 3:
                return None, "-m 后须给模块名"
            module = tokens[2]
            if not _MODULE_NAME_RE.fullmatch(module):
                return None, f"模块名非法（须形如 pytest 或 unittest.case）: {module}"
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
        if len(tokens) >= 2 and tokens[1] == "--check":
            if len(tokens) != 3:
                return None, "node --check 须恰好跟一个相对脚本"
            script_tok = tokens[2]
        else:
            if len(tokens) != 2:
                return None, "node 仅支持 --check <脚本> 或 <脚本>（不接受额外参数）"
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


def is_unsafe_script_cmd(cmd, cwd=None, allowed_paths=None) -> bool:
    argv, _ = script_argv(cmd, cwd, allowed_paths)
    return argv is None


def _reply_only_violations(order: dict, exp: list, acc: list, expected_reply) -> list[str]:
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
        if kind in _REPLY_ONLY_FILE_ACCEPTANCE:
            fields.append(f"acceptance[{i}].type={kind}（需要文件）")
    return fields


def _reply_only_acceptance_errors(acc: list) -> list[dict]:
    errors = []
    for i, ac in enumerate(acc):
        if not isinstance(ac, dict):
            errors.append({"code": "E_BAD_ACCEPTANCE", "detail": f"acceptance[{i}] 必须是对象"})
            continue
        kind = ac.get("type")
        if kind not in _REPLY_ONLY_ACCEPTANCE:
            errors.append({
                "code": "E_BAD_ACCEPTANCE",
                "detail": f"acceptance[{i}].type={kind} 不受网页执行者支持；仅支持 reply_non_empty / reply_contains",
            })
        elif kind == "reply_contains" and (not isinstance(ac.get("value"), str) or not ac.get("value")):
            errors.append({"code": "E_BAD_ACCEPTANCE", "detail": f"acceptance[{i}].value 必须是非空文本"})
    return errors


def _artifact_path_errors(order: dict, cwd: str, allowed_paths: list) -> list[dict]:
    errors = []
    for i, a in enumerate(order.get("artifacts") or []):
        p = a.get("path") if isinstance(a, dict) else a
        if p and not path_within_scoped(p, cwd, allowed_paths):
            errors.append({
                "code": "E_PATH_ESCAPES",
                "detail": f"artifacts[{i}] 越界（不在 cwd/allowedPaths 内）: {p}；当前写入边界=cwd；如需写 cwd 之外，请派工时传 allowedPaths",
            })
    p_art = order.get("artifactPath")
    if p_art and not path_within_scoped(p_art, cwd, allowed_paths):
        errors.append({
            "code": "E_PATH_ESCAPES",
            "detail": f"artifactPath 越界（不在 cwd/allowedPaths 内）: {p_art}；当前写入边界=cwd；如需写 cwd 之外，请派工时传 allowedPaths",
        })
    return errors


def validate_order_contract(order: dict) -> tuple[bool, list[dict]]:
    errors: list[dict] = []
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
            errors.extend(_reply_only_acceptance_errors(acc))
        errors.extend(_artifact_path_errors(order, cwd, allowed_paths))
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
    errors.extend(_artifact_path_errors(order, cwd, allowed_paths))
    for i, ac in enumerate(acc):
        if not isinstance(ac, dict):
            errors.append({"code": "E_BAD_ACCEPTANCE", "detail": f"acceptance[{i}] 必须是对象"})
            continue
        kind = ac.get("type")
        if kind not in ("file_contains", "file_not_empty", "script", "reply_non_empty", "reply_contains"):
            errors.append({"code": "E_BAD_ACCEPTANCE", "detail": f"acceptance[{i}].type 不受支持"})
            continue
        p = ac.get("path")
        if kind in ("file_contains", "file_not_empty"):
            if not isinstance(p, str) or not p.strip():
                errors.append({"code": "E_BAD_ACCEPTANCE", "detail": f"acceptance[{i}].path 必须是非空路径"})
            elif not path_within_scoped(p, cwd, allowed_paths):
                errors.append({
                    "code": "E_PATH_ESCAPES",
                    "detail": f"acceptance[{i}].path 越界（不在 cwd/allowedPaths 内）: {p}；当前写入边界=cwd；如需写 cwd 之外，请派工时传 allowedPaths",
                })
        elif kind == "script" and p and not path_within_scoped(p, cwd, allowed_paths):
            errors.append({
                "code": "E_PATH_ESCAPES",
                "detail": f"acceptance[{i}].path 越界（不在 cwd/allowedPaths 内）: {p}；当前写入边界=cwd；如需写 cwd 之外，请派工时传 allowedPaths",
            })
        if kind == "file_contains" and not isinstance(ac.get("value"), str):
            errors.append({"code": "E_BAD_ACCEPTANCE", "detail": f"acceptance[{i}].value 必须是文本"})
        if kind == "reply_contains" and (not isinstance(ac.get("value"), str) or not ac.get("value")):
            errors.append({"code": "E_BAD_ACCEPTANCE", "detail": f"acceptance[{i}].value 必须是非空文本"})
        if kind == "script":
            argv, why = script_argv(ac.get("cmd"), cwd, allowed_paths)
            if argv is None:
                errors.append({
                    "code": "E_UNSAFE_SCRIPT",
                    "detail": f"acceptance[{i}].cmd 非法：{why}；允许形式：{_SCRIPT_FORMS}；脚本/模块参数限制在 cwd/allowedPaths 内",
                })
    return (not errors), errors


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
        requested = options.get("model") or policy.get("defaultModel")
        if requested:
            return executor_policy.denies(policy, adapter.parse_model(requested)[0])
        if policy.get("enabled") is False:
            return "E_EXECUTOR_DISABLED"
        if policy.get("allowedModels") == []:
            return "E_MODEL_NOT_ALLOWED"
        return None
    except (OSError, ValueError):
        return "E_EXECUTOR_POLICY_INVALID"


def check_duplicate_request(order: dict, runs_root: Path) -> tuple[bool, dict | None]:
    root = Path(runs_root)
    for entry in read_journal(root):
        if (entry.get("requestId"), entry.get("backend")) == (order.get("requestId"), order.get("backend")):
            if (root / str(entry.get("runId") or "") / "receipt.json").exists():
                return False, entry
    return True, None


def goal_summary(goal, limit: int = 160) -> str:
    return " ".join(str(goal).split())[:limit]


def goal_sha256(goal: str) -> str:
    return hashlib.sha256(" ".join(str(goal).split()).encode("utf-8")).hexdigest()


def record_dispatch(order: dict, runs_root: Path) -> Path:
    root = Path(runs_root)
    path = journal_path(root)
    entry = {
        "requestId": order.get("requestId"),
        "backend": order.get("backend"),
        "runId": order.get("runId"),
        "recorded_at": now_iso(),
    }
    goal = order.get("goal")
    if isinstance(goal, str):
        entry["goalSummary"] = goal_summary(goal)
        entry["goalChars"] = len(goal)
        entry["goalSha256"] = goal_sha256(goal)
    for key in ("parentRunId", "cwd", "ownerSessionId"):
        if order.get(key):
            entry[key] = order[key]
    with file_lock(path.with_suffix(".lock")), path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
    _trim_journal(path)
    return path


def _trim_journal(path: Path) -> None:
    try:
        with file_lock(path.with_suffix(".lock")):
            with path.open("r", encoding="utf-8") as fh:
                lines = fh.readlines()
            if len(lines) <= JOURNAL_TRIM_THRESHOLD:
                return
            keep = lines[-JOURNAL_TRIM_KEEP:]
            tmp = path.with_suffix(".jsonl.tmp")
            tmp.write_text("".join(keep), encoding="utf-8")
            os.replace(tmp, path)
    except OSError:
        pass
