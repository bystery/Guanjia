# -*- coding: utf-8 -*-
"""外部派工共用的订单、账本与验收。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

from butler_lib import accounts, decider, executor_policy, parent_chain, recipes, rotation
from butler_lib.backends import REGISTRY
from butler_lib.backend_runtime import NO_WINDOW, NODE
from butler_lib import dispatch_contract as contract
from butler_lib.path_security import anchor_path, scoped_file, within
from butler_lib.storage import (file_lock, journal_path, now_iso, read_journal,
                                sha256_file, write_json)

WS = Path(__file__).resolve().parent
RUNS = WS / "runs"
BACKENDS = {name.removesuffix("_cli"): name for name in REGISTRY}

def backend_name(name) -> str | None:
    """新订单使用产品名，兼容已有执行路线 ID。"""
    if not isinstance(name, str):
        return None
    name = name.removesuffix("_cli")
    return name if name in BACKENDS else None

def backend_scope(name=None) -> list:
    """面板刷新作用域：省略即全部执行者；未知执行者拒绝而非静默回落到全量。"""
    if name is None:
        return sorted(BACKENDS)
    key = backend_name(name)
    if key is None:
        raise ValueError("未知执行者")
    return [key]

def runs_root() -> Path:
    return Path(os.environ.get("GUANJIA_RUNS_ROOT", "").strip() or RUNS).resolve()

def _now_iso() -> str:
    return now_iso()

ORDER_REQUIRED = ("runId", "turnId", "requestId", "round", "cwd", "promptFile", "backend")

def build_order(route_id: str, goal: str, task_dir: Path, nl: str = "", tag: str = "") -> dict:
    backend = backend_name(route_id)
    route = BACKENDS[backend]
    info = decider.ROUTES[route]
    rid = "w-butler-" + uuid.uuid4().hex
    return {
        "runId": rid,
        "turnId": f"turn-{rid}",
        "requestId": f"req-{rid}",
        "round": 1,
        "cwd": str(Path(task_dir).resolve()),
        "promptFile": str(runs_root() / rid / f"order-prompt-{rid}.md"),
        "childReportsFile": parent_chain.child_reports_path(task_dir, rid),
        "backend": backend,
        **({"goal": goal} if REGISTRY[route].reply_only else {}),
        "butler": {"nl": nl or goal, "goal": goal, "mode": "default_auto",
                   "model": info["free_model"], "free_evidence": info["free_evidence"],
                   "permission": decider.DEFAULT_PERMISSION, "sessions": 1,
                   "review_requested": False, "tag": tag},
    }

def validate_order(order: dict) -> tuple:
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
    if parent is not None and (not isinstance(parent, str)
                               or not parent_chain.RUN_ID_RE.fullmatch(parent)):
        return False, ["invalid_parent_run_id"]
    return True, []

def _path_within_scoped(path, cwd, allowed_paths) -> bool:
    roots = [cwd, *(anchor_path(root, cwd) for root in allowed_paths or [] if root)]
    return within(anchor_path(path, cwd), roots)

def _norm_expected_artifacts(exp) -> list:
    """expectedArtifacts 字段归一化：条目含 mustContain 且无 contains 时，
    在副本上补 contains=mustContain（不改调用方原 dict）；两者都无则原样返回。"""
    out = []
    for ea in (exp or []):
        if isinstance(ea, dict) and ea.get("contains") is None \
                and isinstance(ea.get("mustContain"), str) and ea["mustContain"]:
            e2 = dict(ea)
            e2["contains"] = e2["mustContain"]
            out.append(e2)
        else:
            out.append(ea)
    return out

_PY_INTERPRETERS = frozenset({"python", "python3", "py"})
_NODE_SCRIPT_SUFFIXES = (".js", ".mjs", ".cjs")
_MODULE_NAME_RE = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)*$")
_SCRIPT_FORMS = ("python|python3|py -m <module> [args]（module 如 pytest/unittest.case）；"
                 "python|python3|py <.py 脚本> [args]；"
                 "node --check <.js/.mjs/.cjs 脚本>；node <.js/.mjs/.cjs 脚本>")


def _absolute_token(tok: str) -> bool:
    # 盘符（含 C:relative 这种盘符相对形式）、根路径、UNC 都按绝对路径处理。
    return bool(re.match(r"^[A-Za-z]:", tok)) or tok.startswith(("/", "\\")) or os.path.isabs(tok)


def _script_token_error(tok: str, cwd, allowed_paths) -> str | None:
    if _absolute_token(tok):
        return "脚本须为 cwd 内相对路径（禁绝对路径/盘符）: %s" % tok
    if cwd is not None and not _path_within_scoped(tok, cwd, allowed_paths):
        return "脚本路径超出范围（不在 cwd/allowedPaths 内）: %s" % tok
    return None


def _node_exe() -> str:
    # 优先随包 node（MCP 启动时经 GUANJIA_BUNDLED_NODE 声明）；未探测到才回退 PATH。
    return NODE.value() or "node"


def _python_exe(token: str, cwd=None) -> tuple[str, str]:
    """`python -m` 用的解释器：优先 PATH 上同名的真实解释器（项目依赖装在那里），
    找不到才回退随包解释器。解析结果落在 cwd 内视为劫持（PATH 含工作区时）
    并拒绝；返回 (exe, 拒绝原因)，成功时原因为空。"""
    found = shutil.which(token)
    if not found:
        return sys.executable, ""
    resolved = Path(found).resolve()
    if cwd is not None:
        try:
            if resolved.is_relative_to(Path(cwd).resolve()):
                return "", "解释器不得位于 cwd 内（PATH 劫持风险）: %s" % resolved
        except (OSError, ValueError):
            pass
    return str(resolved), ""


def _script_argv(cmd, cwd=None, allowed_paths=None) -> tuple:
    """acceptance.type=='script' 的 cmd 解析为 argv 并做路径逃逸校验。
    返回 (argv, "") 或 (None, 拒绝原因)；订单校验闸与执行层共用本解析
    （单一口径，绝不允许"校验过的串"与"实际执行的 argv"分叉）。

    执行层是 argv 列表 + shell=False（无 cmd.exe 参与）：cmd 元字符
    （|;&`$()<>^% 等）全部失去 shell 注入语义，只作为字面 token 原样
    透传，故不再维护为 shell=True 时代服务的元字符黑名单；保留的校验
    全部针对路径逃逸：
    - 允许形式：python|python3|py -m <模块名> [args]、python|python3|py
      <.py 脚本> [args]、node --check <脚本>、node <脚本>（.js/.mjs/.cjs）；
    - 禁 ".." 上跳出；脚本 token 禁绝对路径/盘符；脚本路径经
      _path_within_scoped 校验须落在 cwd/allowedPaths 内（文件可尚不存在，
      先校验范围）；
    - 模块名须形如 pytest / unittest.case；其余参数 token 不得形如绝对路径
      （盘符 [A-Za-z]: 或以 / \\ 开头）。
    cmd 按空白切分为 token、不做引号解析（shell=False 下引号是字面字符，
    含空格参数不受支持——有意比旧 shell=True 整串语义更收窄）。`-m` 形式优先
    使用 PATH 上同名解释器（pytest 等依赖通常装在那里），缺失才回退随包解释器；
    `python <.py>` 与裸 .py 使用随包解释器，保证可执行且确定。"""
    c = str(cmd or "").strip()
    if not c:
        return None, "cmd 为空"
    if ".." in c:
        return None, "路径逃逸（..）"
    tokens = c.split()
    head = tokens[0].lower()
    arg_tokens = []
    if head in _PY_INTERPRETERS:
        if len(tokens) < 2:
            return None, "%s 后须给 -m <module> 或 <.py 脚本>" % tokens[0]
        if tokens[1] == "-m":
            if len(tokens) < 3:
                return None, "-m 后须给模块名"
            module = tokens[2]
            if not _MODULE_NAME_RE.fullmatch(module):
                return None, "模块名非法（须形如 pytest 或 unittest.case）: %s" % module
            arg_tokens = tokens[3:]
            interpreter, error = _python_exe(tokens[0], cwd)
            if error:
                return None, error
            argv = [interpreter, "-m", module, *arg_tokens]
        else:
            script_tok = tokens[1]
            if not script_tok.endswith(".py"):
                return None, "%s 的解释对象须为 -m <module> 或 <相对 .py 脚本>: %s" % (tokens[0], script_tok)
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
            return None, "node 脚本须为 .js/.mjs/.cjs: %s" % script_tok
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
            return None, "参数不得为绝对路径: %s" % tok
    return argv, ""


def _is_unsafe_script_cmd(cmd, cwd=None, allowed_paths=None) -> bool:
    """acceptance.type=='script' 的 cmd 安全闸（布尔兼容包装）：
    unsafe ⇔ _script_argv 拒绝解析（路径逃逸/越界脚本或参数）。执行层已
    改 argv + shell=False，cmd 元字符不再有注入面，故本闸只管路径逃逸。"""
    argv, _reason = _script_argv(cmd, cwd, allowed_paths)
    return argv is None

# 网页执行者只收一条文本消息，因此只能验收"回复"；需要文件的验收类型必须拒绝。
_REPLY_ONLY_FILE_ACCEPTANCE = ("file_contains", "file_not_empty", "script")
_REPLY_ONLY_ACCEPTANCE = ("reply_non_empty", "reply_contains")


def _reply_only_violations(order: dict, exp: list, acc: list, expected_reply) -> list:
    """逐字段列出与网页执行者能力冲突的订单字段（供 detail 直接指名）。"""
    fields = []
    goal = order.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        fields.append("goal（不能为空）")
    if order.get("managedSession") is True:
        fields.append("managedSession（网页执行者无原生会话）")
    if exp:
        fields.append("expectedArtifacts（%d 项，网页执行者不写文件）" % len(exp))
    if expected_reply is not None:
        fields.append("expectedReply（仅管理型原生会话可用）")
    for i, ac in enumerate(acc):
        kind = ac.get("type") if isinstance(ac, dict) else None
        if kind in _REPLY_ONLY_FILE_ACCEPTANCE:
            fields.append("acceptance[%d].type=%s（需要文件）" % (i, kind))
    return fields


def _reply_only_acceptance_errors(acc: list) -> list:
    """网页执行者的验收只支持回复类：reply_non_empty / reply_contains。"""
    errors = []
    for i, ac in enumerate(acc):
        if not isinstance(ac, dict):
            errors.append({"code": "E_BAD_ACCEPTANCE", "detail": f"acceptance[{i}] 必须是对象"})
            continue
        kind = ac.get("type")
        if kind not in _REPLY_ONLY_ACCEPTANCE:
            errors.append({"code": "E_BAD_ACCEPTANCE",
                           "detail": (f"acceptance[{i}].type={kind} 不受网页执行者支持；"
                                      "仅支持 reply_non_empty / reply_contains")})
        elif kind == "reply_contains" and (not isinstance(ac.get("value"), str) or not ac.get("value")):
            errors.append({"code": "E_BAD_ACCEPTANCE",
                           "detail": f"acceptance[{i}].value 必须是非空文本"})
    return errors


def _artifact_path_errors(order: dict, cwd: str, allowed_paths: list) -> list:
    """artifacts/artifactPath 的越界检查（与执行者能力无关，两类执行者共用）。"""
    errors = []
    for i, a in enumerate(order.get("artifacts") or []):
        p = a.get("path") if isinstance(a, dict) else a
        if p and not _path_within_scoped(p, cwd, allowed_paths):
            errors.append({"code": "E_PATH_ESCAPES",
                           "detail": f"artifacts[{i}] 越界（不在 cwd/allowedPaths 内）: {p}；"
                                     "当前写入边界=cwd；如需写 cwd 之外，请派工时传 allowedPaths"})
    p_art = order.get("artifactPath")
    if p_art and not _path_within_scoped(p_art, cwd, allowed_paths):
        errors.append({"code": "E_PATH_ESCAPES",
                       "detail": f"artifactPath 越界（不在 cwd/allowedPaths 内）: {p_art}；"
                                 "当前写入边界=cwd；如需写 cwd 之外，请派工时传 allowedPaths"})
    return errors


def validate_order_contract(order: dict) -> tuple:
    """Validate executor capabilities and optional acceptance checks."""
    errors = []
    cwd = str(order.get("cwd") or "")
    allowed_paths = order.get("allowedPaths") or []
    exp = order.get("expectedArtifacts", [])
    acc = order.get("acceptance", [])
    if not isinstance(exp, list):
        return False, [{"code": "E_BAD_EXPECTED_ARTIFACTS", "detail": "expectedArtifacts 必须是数组"}]
    if not isinstance(acc, list):
        return False, [{"code": "E_BAD_ACCEPTANCE", "detail": "acceptance 必须是数组"}]
    if order.get("parentRunId") is not None and not isinstance(order["parentRunId"], str):
        errors.append({"code": "E_BAD_PARENT_RUN_ID",
                       "detail": "parentRunId 必须是父 run 的 runId 字符串"})

    expected_reply = order.get("expectedReply")
    backend = backend_name(order.get("backend"))
    if backend and REGISTRY[BACKENDS[backend]].reply_only:
  # 网页执行者只拒"做不到"的字段：空 goal、原生会话、产物、精确回话、需文件的验收；
  # access/attachments 不在此拒（dispatch 侧忽略 access、附件按站点能力送达）。
        violations = _reply_only_violations(order, exp, acc, expected_reply)
        if violations:
            errors.append({"code": "E_REPLY_ONLY_EXECUTOR",
                           "detail": ("此执行者为网页执行者，仅支持独立的文本咨询。违规字段：%s。"
                                      "下一步：删除这些字段后重派；需要文件交付请改用 CLI 执行者，"
                                      "网页回复可用 acceptance.reply_non_empty / reply_contains 验收。"
                                      % "；".join(violations))})
        else:
            errors.extend(_reply_only_acceptance_errors(acc))
        errors.extend(_artifact_path_errors(order, cwd, allowed_paths))
      # cwd 存在性已由 dispatch 入口的 E_CWD_MISSING 统一前置（CLI/网页同门），
      # 这里不再重复判——错误码分裂（网页 E_BAD_CWD / CLI E_CWD_MISSING）是
      # 这里的冲突。
        return (not errors), errors
  # expectedReply 是精确回复验收字段，非主派工 Prompt。消费链无协议/存储长度
  # 限制：MCP schema 无 maxLength（guanjia_dispatch.expectedReply 仅 type:string）；
  # order.json 经 storage.write_json 原子落盘无尺寸上限；验收为全文 strip 精确比对
  # （accept_order 的 native_reply_exact）；各 backend 回执 reply 全文收集不截断。
  # 故只校验类型 + 非空 + managedSession 语义，不设字符上限、不裁剪、不静默截断。
    valid_reply = (order.get("managedSession") is True and isinstance(expected_reply, str)
                   and bool(expected_reply.strip()))
    if expected_reply is not None and not valid_reply:
        errors.append({"code": "E_BAD_EXPECTED_REPLY",
                       "detail": ("expectedReply 只用于管理型原生会话（需 managedSession=true "
                                  "且为非空文字）；网页执行者的回复验收请改用 acceptance 的 "
                                  "reply_contains / reply_non_empty。")})

    for i, ea in enumerate(exp):
        p = ea.get("path") if isinstance(ea, dict) else None
        if not isinstance(p, str) or not p or not _path_within_scoped(p, cwd, allowed_paths):
            errors.append({"code": "E_PATH_ESCAPES",
                           "detail": f"expectedArtifacts[{i}].path 越界（不在 cwd/allowedPaths 内）: {p}；"
                                     "当前写入边界=cwd；如需写 cwd 之外，请派工时传 allowedPaths"})
            continue
        if "minBytes" in ea and (type(ea["minBytes"]) is not int or ea["minBytes"] < 1):
            errors.append({"code": "E_BAD_EXPECTED_ARTIFACTS",
                           "detail": f"expectedArtifacts[{i}].minBytes 必须是正整数"})
    errors.extend(_artifact_path_errors(order, cwd, allowed_paths))
    for i, ac in enumerate(acc):
        if not isinstance(ac, dict):
            errors.append({"code": "E_BAD_ACCEPTANCE", "detail": f"acceptance[{i}] 必须是对象"})
            continue
        kind = ac.get("type")
        if kind not in ("file_contains", "file_not_empty", "script",
                        "reply_non_empty", "reply_contains"):
            errors.append({"code": "E_BAD_ACCEPTANCE", "detail": f"acceptance[{i}].type 不受支持"})
            continue
        p = ac.get("path")
        if kind in ("file_contains", "file_not_empty"):
            if not isinstance(p, str) or not p.strip():
                errors.append({"code": "E_BAD_ACCEPTANCE",
                               "detail": f"acceptance[{i}].path 必须是非空路径"})
            elif not _path_within_scoped(p, cwd, allowed_paths):
                errors.append({"code": "E_PATH_ESCAPES",
                               "detail": f"acceptance[{i}].path 越界（不在 cwd/allowedPaths 内）: {p}；"
                                         "当前写入边界=cwd；如需写 cwd 之外，请派工时传 allowedPaths"})
        elif kind == "script" and p and not _path_within_scoped(p, cwd, allowed_paths):
            errors.append({"code": "E_PATH_ESCAPES",
                           "detail": f"acceptance[{i}].path 越界（不在 cwd/allowedPaths 内）: {p}；"
                                     "当前写入边界=cwd；如需写 cwd 之外，请派工时传 allowedPaths"})
        if kind == "file_contains" and not isinstance(ac.get("value"), str):
            errors.append({"code": "E_BAD_ACCEPTANCE", "detail": f"acceptance[{i}].value 必须是文本"})
        if kind == "reply_contains" and (not isinstance(ac.get("value"), str) or not ac.get("value")):
            errors.append({"code": "E_BAD_ACCEPTANCE",
                           "detail": f"acceptance[{i}].value 必须是非空文本"})
        if kind == "script":
            argv, why = _script_argv(ac.get("cmd"), cwd, allowed_paths)
            if argv is None:
                errors.append({"code": "E_UNSAFE_SCRIPT",
                               "detail": f"acceptance[{i}].cmd 非法：{why}；"
                                         f"允许形式：{_SCRIPT_FORMS}；"
                                         "脚本/模块参数限制在 cwd/allowedPaths 内"})
    return (not errors), errors

def _dispatch_journal(root=None) -> Path:
    return journal_path(Path(root) if root else runs_root())

def check_duplicate_request(order: dict, runs_root=None) -> tuple:
    """已有同一 requestId 和 backend 的回执时拒绝重派。"""
    root = Path(runs_root) if runs_root else _dispatch_journal().parent
    for entry in read_journal(root):
        if (entry.get("requestId"), entry.get("backend")) == (order.get("requestId"), order.get("backend")):
            if (root / str(entry.get("runId") or "") / "receipt.json").exists():
                return False, entry
    return True, None

def _goal_summary(goal, limit: int = 160) -> str:
    """空白折叠后的前 limit 字：仅用于 journal 概览，不参与派工/验收。"""
    return " ".join(str(goal).split())[:limit]


def goal_sha256(goal: str) -> str:
    """轻量归一化后完整 goal 的 sha256（重复派工检测指纹）：去首尾空白、
    连续空白折叠为单空格（与 _goal_summary 同一折叠口径）再哈希——首尾
    空格/换行差异不再产生不同指纹。journal 落账与检测两侧同源调用本函数
    防哈希口径漂移；归一化只作用于指纹，订单原文不裁剪（goalChars 仍按
    原文计），也不用 goalSummary（折叠截断，仅展示）。"""
    return hashlib.sha256(" ".join(str(goal).split()).encode("utf-8")).hexdigest()


def record_dispatch(order: dict, runs_root=None) -> Path:
    root = Path(runs_root) if runs_root else _dispatch_journal().parent
    path = journal_path(root)
    entry = {"requestId": order.get("requestId"), "backend": order.get("backend"),
             "runId": order.get("runId"), "recorded_at": _now_iso()}
  # 概览字段与 goal 同源只读：保留完整 goal 不裁剪，journal 只记折叠摘要与总字数。
    goal = order.get("goal")
    if isinstance(goal, str):
        entry["goalSummary"] = _goal_summary(goal)
        entry["goalChars"] = len(goal)
        entry["goalSha256"] = goal_sha256(goal)
    for key in ("parentRunId", "cwd", "ownerSessionId"):
        if order.get(key):
            entry[key] = order[key]
    with file_lock(path.with_suffix(".lock")), path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
    _trim_journal(path)
    return path


# journal 是热路径（status/events/dispatch 查重每次全量读）的文件：只追加会
# 无限膨胀（read_journal 每次工具调用都全文件 json.loads）。
# 追加后超阈值就地截断保留最新段——回执/run 目录才是权威账本，journal 只是
# 概览索引，旧条目被截掉只影响"很久以前的重复派工指纹提示"，可接受。
JOURNAL_TRIM_THRESHOLD = 1200
JOURNAL_TRIM_KEEP = 600


def _trim_journal(path: Path) -> None:
    try:
      # 全程持锁（与 record_dispatch 的追加同一把锁）：读在锁外会让并发追加的
      # 新条目被旧快照的 os.replace 覆盖丢失。
        with file_lock(path.with_suffix(".lock")):
            with path.open("r", encoding="utf-8") as fh:
                lines = fh.readlines()
            if len(lines) <= JOURNAL_TRIM_THRESHOLD:
                return
            keep = lines[-JOURNAL_TRIM_KEEP:]
          # 原子替换：截断瞬间进程被杀不能把 journal 截空——先写
          # .tmp 再 os.replace，Windows 上 replace 同目录原子生效。
            tmp = path.with_suffix(".jsonl.tmp")
            tmp.write_text("".join(keep), encoding="utf-8")
            os.replace(tmp, path)
    except OSError:
        pass  # 截断失败不影响派发：journal 只是概览索引，下一轮派发再试

def _notify(chain: dict, task_dir: Path, accepted: bool) -> dict:
  # 通知产物落 runs/notifications（运行时区），不写仓库根 WS/notifications（防仓库污染）；
  # 不读取/合并旧仓库根 notifications 目录。
    ndir = runs_root() / "notifications"
    ndir.mkdir(parents=True, exist_ok=True)
    j = ndir / "journal.jsonl"
    with file_lock(j.with_suffix(".lock")):
      # seq 取保留区最大 seq + 1，而非旧行为"行数+1"：runs_gc 会把本 journal 截到
      # 保尾 300 行（runs_gc._gc_notifications 与本函数持同一把 .lock），截尾后
      # 行数回落，"行数+1"会重新发出早已用过的 seq。截尾只淘汰最旧行，max(seq) 随追加单调不减、截尾不回退；
      # 并发分配由本锁串行化。坏行按 read_journal 同口径跳过（journal 行完整性
      # 由锁内整行追加/原子替换保证，max 计算对残行降级不误报）。
        seq = 0
        if j.exists():
            for line in j.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and isinstance(entry.get("seq"), int):
                    seq = max(seq, entry["seq"])
        seq += 1
        nid = f"notif-{seq}-{chain['order']['runId']}"
  # 观察失联≠失败：unknown 终态未确认，通知不得冒充 turn_failed；
  # 但站点终态失败（终态错误码在案）是明确失败，不得冒充 turn_unknown。
        state = contract.dispatch_state(chain.get("receipt") or {})
        site_failed = contract.site_terminal_failure(chain.get("receipt") or {})
        notif = {
            "notificationId": nid,
            "eventId": chain["order"]["turnId"],
            "type": ("turn_completed" if accepted else
                     "turn_cancelled" if state == contract.CANCELLED else
                     "turn_failed" if site_failed else
                     "turn_unknown" if state == contract.UNKNOWN else "turn_failed"),
            "seq": seq,
            "createdAt": _now_iso(),
            "consumed": False,
            "source": "butler-entry",
            "cwd": str(task_dir),
            "payload": {"backend": (chain.get("receipt") or {}).get("backend", (chain.get("order") or {}).get("backend")),
                        "model": (chain.get("receipt") or {}).get("requestedModel",
                                   (chain.get("order") or {}).get("butler", {}).get("model"))},
        }
        write_json(ndir / f"{nid}.json", notif)
        with j.open("a", encoding="utf-8") as f:
            f.write(json.dumps(notif, ensure_ascii=False) + "\n")
    return notif

def has_declared_acceptance(order: dict) -> bool:
    """用户是否声明了验收条件（accept_order 与 execute 共用的单一权威判定）：
    expectedArtifacts / acceptance / expectedReply 任一在案。expectedReply 以
    is not None 判定——空串也是显式声明（精确回复验收），不得与未声明混同。"""
    return bool(order.get("expectedArtifacts") or order.get("acceptance")
                or order.get("expectedReply") is not None)


def _reply_integrity(receipt: dict | None) -> str:
    """回执回复完整性单一口径：complete=终帧正文，partial=流式累计残缺，
    empty=确认无正文，unknown=旧回执未带回复来源字段。只分类不改终态与验收结论。"""
    if not isinstance(receipt, dict):
        return "unknown"
    reply = receipt.get("reply")
    if not (isinstance(reply, str) and reply.strip()):
        return "empty" if "replySource" in receipt else "unknown"
    if receipt.get("replyComplete") is True and not receipt.get("partialReply"):
        return "complete"
    if receipt.get("replyComplete") is False or receipt.get("partialReply"):
        return "partial"
    return "unknown"


def accept_order(order: dict, run_dir, before: dict | None = None, *, receipt: dict | None = None) -> dict:
    """独立核验订单声明的产物/验收条件，与执行回执解耦。

    回执 unknown（本地观察未确认）不阻断核验：产物证据自身说话。
    完整诊断落 run_dir/acceptance-diagnostics.json，展示层 checks.detail
    仅保留 300 字符预览，唯一失败原因不得丢失（errors 全文 + 诊断文件）。"""
    if receipt is None:
        try:
            receipt = json.loads((run_dir / "receipt.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            receipt = None
    receipt = receipt if isinstance(receipt, dict) else None
    reply = receipt.get("reply") if receipt else None
    delivered_reply = isinstance(reply, str) and bool(reply.strip())
    if not has_declared_acceptance(order):
        state = contract.dispatch_state(receipt) if receipt else None
      # 无显式验收条件时，仅原生会话身份未核实（回复完整、项目已验证）
      # 不再因 dispatchState=unknown 被判 pass=False 挡在 awaiting_acceptance 门外。
      # 其余 unknown 维持"回复未收到"口径，绝不因这条改动伪造完成。
        unverified = (
            state == contract.UNKNOWN
            and (receipt or {}).get("error_code") in contract.NATIVE_UNVERIFIED_CODES
            and _reply_integrity(receipt) == "complete"
            and ((receipt or {}).get("projectVerified") is True
                 or (isinstance((receipt or {}).get("verification"), dict)
                     and receipt["verification"].get("project") == "match")))
        received = delivered_reply and (state == contract.COMPLETED or unverified)
  # pass 的依据显式化：未设验收标准时 pass 仅代表原生回复已收到，不等于产物核验通过。
        return {"submitted": received, "verified": None, "pass": received, "artifacts": [],
                "pass_basis": "reply_received_only",
                "replyIntegrity": _reply_integrity(receipt)}

    cwd = str(order.get("cwd") or ".")
    run_dir = Path(run_dir)
    checks, full_checks, artifacts, errors = [], [], [], []

    def add(name, cond, detail=""):
        detail = str(detail)
        full_checks.append({"name": name, "pass": bool(cond), "detail": detail})
        checks.append({"name": name, "pass": bool(cond), "detail": detail[:300]})
        if not cond:
            errors.append(f"{name}: {detail}")

    def _file(p_raw: str) -> Path:
        return scoped_file(p_raw, cwd)

    def _text(fp: Path) -> str:
        try:
            return fp.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return ""

    if order.get("expectedReply") is not None:
        actual = receipt.get("reply") if receipt else None
        add("native_reply_exact", isinstance(actual, str) and actual.strip() == order["expectedReply"].strip(),
            "对照本轮原生文字回执")
    allowed = order.get("allowedPaths") or []
    for i, ea in enumerate(_norm_expected_artifacts(order.get("expectedArtifacts") or [])):
        ea = ea or {}
        raw = str(ea.get("path") or "")
        fp = _file(raw)
        label = f"expected_artifacts[{i}]"
        if not raw or not fp.is_file():
            add(f"{label}:exists", False, f"missing: {fp}")
            continue
        if not _path_within_scoped(raw, cwd, allowed):
            add(f"{label}:scoped", False, f"outside workspace: {raw}")
            continue
        st = fp.stat()
        digest = sha256_file(fp)
        fresh = before is None or before.get(raw) != (st.st_mtime_ns, digest)
        min_bytes = int(ea.get("minBytes") or 1)
        cond_size = st.st_size >= min_bytes
        content = _text(fp) if ea.get("contains") is not None else None
        cond_contains = True if content is None else str(ea["contains"]) in content
  # 验收对象是"文件当前内容是否满足声明"：声明了内容标准（contains/minBytes>1）
  # 且当前内容达标时，文件未变化同样通过（幂等重做——工作副本种子可能已含
  # 上一轮交付的正确产物，执行者如实确认不算失败）；未声明任何内容标准时，
  # changed 仍是防"零产出谎报完成"的硬门。
        raw_min = ea.get("minBytes")
        content_gate = ea.get("contains") is not None or (
            isinstance(raw_min, int) and not isinstance(raw_min, bool) and raw_min > 1)
        idempotent = content_gate and cond_size and cond_contains
        if before is not None:
            detail = ("本轮产物有变化" if fresh else
                      "本轮产物未变化（当前内容已满足声明标准，按幂等交付通过）"
                      if idempotent else "本轮产物未变化")
            add(f"{label}:changed", fresh or idempotent, detail)
        add(f"{label}:minBytes>={min_bytes}", cond_size, f"bytes={st.st_size}")
        if content is not None:
            add(f"{label}:contains", cond_contains, f"contains={ea['contains']!r}")
        if cond_size and cond_contains and (fresh or idempotent):
  # 本轮绑定：sha256/mtime 记录于验收时点
            artifacts.append({"path": str(fp), "sha256": digest,
                              "bytes": st.st_size, "mtime": st.st_mtime})

    for i, ac in enumerate(order.get("acceptance") or []):
        ac = ac or {}
        t = ac.get("type")
        label = f"acceptance[{i}]"
        if t == "file_contains":
            fp = _file(str(ac.get("path") or ""))
            value = str(ac.get("value") or "")
            add(f"{label}:file_contains", _path_within_scoped(ac.get("path"), cwd, allowed)
                and fp.is_file() and value in _text(fp),
                f"path={ac.get('path')} value={value!r}")
        elif t == "file_not_empty":
            fp = _file(str(ac.get("path") or ""))
            add(f"{label}:file_not_empty", _path_within_scoped(ac.get("path"), cwd, allowed)
                and fp.is_file() and fp.stat().st_size > 0,
                f"path={ac.get('path')}")
        elif t == "reply_non_empty":
            actual = receipt.get("reply") if receipt else None
            add(f"{label}:reply_non_empty",
                isinstance(actual, str) and bool(actual.strip()),
                "对照本轮原生文字回执")
        elif t == "reply_contains":
            actual = receipt.get("reply") if receipt else None
            value = str(ac.get("value") or "")
            add(f"{label}:reply_contains",
                isinstance(actual, str) and bool(value) and value in actual,
                f"contains={value!r}")
        elif t == "script":
            cmd = str(ac.get("cmd") or "")
            argv, why = _script_argv(cmd, cwd, allowed)
            if argv is None:
                add(f"{label}:script", False, why or "脚本路径超出范围")
                continue
            try:
  # argv 列表 + shell=False：无 cmd.exe 参与，cmd 元字符/环境变量展开
  # （^、%VAR% 等）全部失去注入语义；脚本路径与参数已由 _script_argv
  # 做过路径逃逸校验（与订单校验闸同一解析口径）。
                proc = subprocess.run(argv, shell=False, cwd=cwd, capture_output=True,
                                      timeout=120, creationflags=NO_WINDOW)
                okc, detail = proc.returncode == 0, f"exit={proc.returncode}"
            except Exception as e:
                okc, detail = False, f"script_error:{e}"
            add(f"{label}:script", okc, f"cmd={cmd!r} {detail}")
        else:
            add(f"{label}:type", False, f"unknown acceptance type: {t}")

    verified = all(check["pass"] for check in checks)
    diagnostics_path = run_dir / "acceptance-diagnostics.json"
    write_json(diagnostics_path, {
        "schema": "butler-acceptance-diagnostics/1",
        "runId": order.get("runId"),
        "recordedAt": _now_iso(),
        "dispatchState": contract.dispatch_state(receipt) if receipt else None,
        "receiptAccepted": receipt.get("accepted") if receipt else None,
        "checks": full_checks,
        "errors": errors,
        "artifacts": artifacts,
    })
    return {"submitted": bool(artifacts) or delivered_reply, "verified": verified, "pass": verified,
            "checks": checks, "artifacts": artifacts, "errors": errors,
            "diagnosticsFile": str(diagnostics_path), "pass_basis": "criteria_verified",
            "replyIntegrity": _reply_integrity(receipt)}

def validate_options(options: dict, backend: str) -> str | None:
    backup = options.get("fallbackBackend")
    if backup is not None and (backend_name(backup) is None or backend_name(backup) == backend):
        return "E_BAD_FALLBACK_BACKEND"
    if backup and (REGISTRY[BACKENDS[backend]].reply_only or REGISTRY[BACKENDS[backend_name(backup)]].reply_only):
        return "E_BAD_FALLBACK_BACKEND"
    for key in ("model", "effort", "access", "account"):
        if key in options and (not isinstance(options[key], str) or not options[key].strip()):
            return f"E_BAD_{key.upper()}"
    if "access" in options and options["access"] not in executor_policy.ACCESS_MODES:
        return "E_BAD_ACCESS"
    try:
        policy = executor_policy.read(backend)
        executor_policy.execution_access(policy, options.get("access"))
        adapter = REGISTRY[BACKENDS[backend]]
        if "contextWindow" in options and (not adapter.can_set_context or type(options["contextWindow"]) is not int
                                            or options["contextWindow"] <= 0):
            return "E_CONTEXT_WINDOW_UNSUPPORTED"
        if (not adapter.managed_account_selection and options.get("account")
                and options["account"] != adapter.default_account):
            return "E_ACCOUNT_SELECTION_UNSUPPORTED"
        if adapter.reply_only:
            if (options.get("model") not in (None, adapter.default_model) or
                    options.get("effort") not in (None, "product_default")):
                return "E_WEB_DEFAULT_ONLY"
            return "E_EXECUTOR_DISABLED" if policy.get("enabled") is False else None
        model, _ = adapter.parse_model(options.get("model") or policy.get("defaultModel") or adapter.default_model)
        return executor_policy.denies(policy, model)
    except (OSError, ValueError):
        return "E_EXECUTOR_POLICY_INVALID"

def backend_status(backend: str) -> dict:
    info = decider.ROUTES[BACKENDS[backend]]
    availability = recipes.check_availability(BACKENDS[backend])
    ledger_error = None
    try:
        ledger = accounts.load_ledger()
    except accounts.AccountLedgerInvalid as exc:
        ledger, ledger_error = {}, str(exc)
    try:
        pool = recipes.account_pool(backend)
        pool_error = None
    except (OSError, ValueError):
        pool = []
        pool_error = "E_ACCOUNT_POOL_INVALID"
    try:
        policy = executor_policy.read(backend)
    except (OSError, ValueError):
        policy = {"enabled": False}
    adapter = REGISTRY[BACKENDS[backend]]
    model = (adapter.default_model if adapter.reply_only else
             policy.get("defaultModel") or recipes.execution_profile(backend, {})["model"])
    scope = accounts.quota_scope(model, pool)
    cooling = accounts.pool_cooling_until(ledger, backend, scope, pool)
    return {"wired": True, "installed": availability.get("available", False),
            "candidateModel": info["free_model"], "defaultModel": model,
            "dispatchable": bool(availability.get("available")) and not cooling
            and ledger_error is None
            and (policy.get("enabled") is not False if adapter.reply_only
                 else not executor_policy.denies(policy, model))
            and bool(accounts.available_accounts(pool, ledger, backend, scope)),
            "managedSession": REGISTRY[BACKENDS[backend]].managed_run is not None,
            "replyOnlyExecutor": REGISTRY[BACKENDS[backend]].reply_only,
            "accountSelection": REGISTRY[BACKENDS[backend]].managed_account_selection,
            "steerSupported": bool(getattr(REGISTRY[BACKENDS[backend]], "steer_supported", False)),
            "managedEfforts": REGISTRY[BACKENDS[backend]].managed_efforts,
            "accountPoolError": pool_error,
            "accountLedgerError": ledger_error,
            "accounts": accounts.status_summary(ledger, backend, scope, pool),
            "coolingUntil": accounts.format_time(cooling)}

# CDP 分级：端口连通≠已登录可收发。四档提示各有真实证据来源——未连接/未登录
# 来自本机只读检查；页面阻挡/可收发来自真实派工回执，绝不拿端口连通冒充已登录。
CDP_NOT_CONNECTED = "browser_not_connected"
CDP_NOT_LOGGED_IN = "site_not_logged_in"
CDP_UNVERIFIED = "connected_unverified"
CDP_BLOCKED = "page_blocked"
CDP_READY = "send_receive_ready"

def browser_setup_command() -> str | None:
    """Resolve real Chrome/Edge from saved and system paths. Never hardcode a username."""
    from butler_lib.setup_probe import BROWSER_EXE
    from butler_lib.install_paths import _saved
    info = BROWSER_EXE.inspect(_saved())
    if not info.get('verified'):
        return None
    value = Path(info['value'])
    if value.name.lower() not in ('chrome.exe','msedge.exe'):
        return None
    try:
        from butler_lib.web_browser.transport import debug_port
        port = debug_port()
    except (OSError, ValueError):
        port = 9333
    return '"%s" --remote-debugging-port=%s --user-data-dir="%s"' % (value, port, Path.home()/'.guanjia-browser')


def cdp_readiness(installed: bool, account_rows: list) -> dict:
    if not installed:
        command = browser_setup_command()
        if command:
            return {"tier": CDP_NOT_CONNECTED,
                    "reason": "浏览器未连接：本机 CDP 调试端口不可达",
                    "userAction": "可在管家设置点击「打开浏览器」；或复制以下命令手动运行：%s" % command}
        return {"tier": CDP_NOT_CONNECTED,
                "reason": "浏览器未连接：本机 CDP 调试端口不可达",
                "userAction": "用 --remote-debugging-port=9333 --user-data-dir=<独立档案目录> "
                              "启动 Chrome/Edge，登录目标站点后重试"}
    if any(isinstance(a, dict) and a.get("loginStatus") == "authentication_required"
           for a in account_rows or []):
        return {"tier": CDP_NOT_LOGGED_IN, "reason": "目标网页未登录",
                "userAction": "在该调试浏览器中登录对应站点后重试"}
    return {"tier": CDP_UNVERIFIED,
            "reason": "调试端口已连接，收发能力尚未用真实派工验证",
            "userAction": "如尚未登录，先在该浏览器登录对应站点，再派工一次以验证收发"}

def web_dispatch_tier(receipt: dict) -> str | None:
    """真实派工回执 → CDP 档位（仅网页执行者）：完成且已接受=可收发；
    站点繁忙/页面阻挡=page_blocked；其余不猜测（未登录无独立证据时不冒充）。"""
    if not isinstance(receipt, dict):
        return None
    state = contract.dispatch_state(receipt)
    if state == contract.COMPLETED and receipt.get("accepted") is True:
        return CDP_READY
    if receipt.get("error_code") in ("E_SITE_BUSY", "E_BROWSER_BLOCKED"):
        return CDP_BLOCKED
    return None

def latest_web_tier(backend: str) -> str | None:
    """该网页执行者最近一次真实回执的 CDP 档位（只读）：journal 倒序找该
    backend 最近一条可读 receipt.json，经 web_dispatch_tier 定档。无记录/读盘
    失败 → None，绝不抛错拖垮面板；端口连通不在此列（只有真实回执才算证据）。"""
    try:
        root = _dispatch_journal().parent
        for entry in reversed(read_journal(root)):
            if entry.get("backend") != backend:
                continue
            run_id = entry.get("runId")
            if not isinstance(run_id, str) or not run_id:
                continue
            try:
                receipt = json.loads((root / run_id / "receipt.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue  # 该 run 无回执或损坏（含在途未落盘），继续找更早的真实回执
            return web_dispatch_tier(receipt)
        return None
    except Exception:
        return None

def backend_readiness(name: str, status: dict, *, session_denial: str | None = None) -> dict:
    """首次使用/状态检查的可用性结论（只读，复用 backend_status 数据，不另做探测）：
    可用路线立即可派工；不可用给真实具体原因 + 用户唯一动作。
    session_denial 传 session_access.denial 的原始结论（全局执行者授权收窄，0.7.6
    起不再产生身份/损坏类错误码，只剩"未收窄即允许"一种判定）。"""
    display = BACKENDS[name]
    reply_only = REGISTRY[display].reply_only
    if session_denial is not None:
        return {"state": "blocked", "reason": "未获准使用该执行者（全局授权清单未包含）",
                "userAction": "打开管家设置，勾选该执行者并保存全局授权"}
    rows = status.get("accounts") or []
    if not status.get("installed"):
        if reply_only:
            return {"state": "blocked", **cdp_readiness(False, rows)}
        return {"state": "blocked", "reason": f"未检测到 {name} 客户端安装",
                "userAction": f"安装并登录 {name} 后重试"}
    if reply_only:
  # 端口连通 ≠ 已登录可收发——最近一次真实派工回执是收发能力的唯一证据：
  # READY → ready；BLOCKED → 如实阻挡；其余回落端口/登录态检查（unverified/blocked）。
        latest = latest_web_tier(name)
        if latest == CDP_READY:
            return {"state": "ready", "tier": CDP_READY,
                    "reason": "真实派工已验证收发（最近一次回执 completed 且 accepted）",
                    "userAction": None}
        if latest == CDP_BLOCKED:
            return {"state": "blocked", "tier": CDP_BLOCKED,
                    "reason": "最近一次真实派工被站点阻挡（站点繁忙或页面拦截）",
                    "userAction": "在调试浏览器中打开目标站点，确认无验证码/风控拦截后重试派工"}
        tier = cdp_readiness(True, rows)
        state = "unverified" if tier["tier"] == CDP_UNVERIFIED else "blocked"
        return {"state": state, **tier}
    if status.get("dispatchable"):
        return {"state": "ready", "reason": "已安装，可直接派工", "userAction": None}
    if status.get("accountLedgerError"):
        return {"state": "blocked", "reason": "额度账本无法读取",
                "userAction": "请重试；若持续出现，请查看管家数据目录中的日志并反馈"}
    if status.get("coolingUntil"):
        return {"state": "blocked", "reason": "额度冷却中（恢复时间 %s）" % status["coolingUntil"],
                "userAction": "等待冷却结束，或改用其他已授权执行者"}
    if rows and all(isinstance(a, dict) and a.get("loginStatus") == "authentication_required"
                    for a in rows):
        return {"state": "blocked", "reason": f"{name} 未登录",
                "userAction": f"登录 {name} 后重试"}
    if rows and all(isinstance(a, dict) and a.get("enabled") is False for a in rows):
        return {"state": "blocked", "reason": "账号已全部停用",
                "userAction": "在管家设置启用或添加账号"}
    return {"state": "blocked", "reason": "暂无可用账号或默认模型被停用",
            "userAction": "在管家设置登录/启用账号，或调整默认模型"}

def _run_backend(backend: str, order: dict, prompt: str, run_dir: Path, options: dict,
                 timeout_s: int | None = None) -> dict:
    if REGISTRY[BACKENDS[backend]].reply_only:
        prompt = order["goal"]
    return rotation.run(backend, BACKENDS[backend], prompt, Path(order["cwd"]), run_dir, options, timeout_s)

def _snapshot_expected(order: dict) -> dict:
    snapshot = {}
    cwd = order["cwd"]
    allowed = order.get("allowedPaths") or []
    for expected in _norm_expected_artifacts(order.get("expectedArtifacts")):
        raw = expected["path"]
        path = Path(cwd) / raw
        if _path_within_scoped(raw, cwd, allowed) and path.is_file():
            snapshot[raw] = (path.stat().st_mtime_ns, sha256_file(path))
    return snapshot

def _reject(code: str, errors: list | None = None) -> dict:
    return {"accepted": False, "error": code, "errors": errors or [],
            "one_line_report": f"派工未执行（{code}）。"}

def execute(order: dict, timeout_s: int | None = None) -> dict:
    """同一份订单最多启动一次，只有明确未接单的额度失败才尝试备用。

    timeout_s=None 表示完成驱动：不设任务级截止，执行终态由真实完成事件决定；
    本地观察未确认时回执保持 unknown，已声明的产物仍独立验收。"""
    ok, errors = validate_order(order)
    if not ok:
        return _reject("order_invalid", errors)
    backend = backend_name(order["backend"])
    if error := validate_options(order, backend):
        return _reject(error)
    ok, errors = validate_order_contract(order)
    if not ok:
        return _reject(errors[0]["code"], errors)
    if order.get("parentRunId"):
  # 父子回执链：归属校验先于任何落盘/执行，防伪造归属。
        try:
            parent_chain.validate_parent(runs_root(), order["parentRunId"], order)
        except ValueError as exc:
            return _reject("E_PARENT_RUN_INVALID", [{"code": str(exc)}])

  # cwd 存在性门（execute 是 MCP 之外的第二个入口——工作流子任务/直接
  # 调用可绕过 dispatch 的 E_CWD_MISSING 前置门，这里不静默 mkdir，fail-fast）。
  # 不变量（修复后）：除同 runId 已启动闸外，一切拒单零落盘。同 runId 闸改为
  # 读探测（不建目录），保持既有优先级与 same_run=True 响应语义；journal 同
  # requestId 查重只读 journal 与旧回执、不依赖 run 目录，同样前置于 mkdir——
  # 否则查重拒单会先落 run 目录 + .dispatch-started，把该 runId 永久烧成
  # E_DUPLICATE_REQUEST，留下永不回收的无回执目录。
    if not Path(order["cwd"]).is_dir():
        return _reject("E_CWD_MISSING", [{"code": "E_CWD_MISSING",
                                          "detail": "工作目录不存在（execute 不自动创建目录）: %s"
                                                    % order["cwd"]}])
    run_dir = runs_root() / order["runId"]
    if (run_dir / ".dispatch-started").exists():
        return {**_reject("E_DUPLICATE_REQUEST"), "same_run": True}
    unique, prior = check_duplicate_request(order)
    if not unique:
        return _reject("E_DUPLICATE_REQUEST", [{"prior": prior}])
    run_dir.mkdir(parents=True, exist_ok=True)
    try:
        (run_dir / ".dispatch-started").touch(exist_ok=False)
    except FileExistsError:
        return {**_reject("E_DUPLICATE_REQUEST"), "same_run": True}

    prompt = Path(order["promptFile"]).read_text(encoding="utf-8")
    before = _snapshot_expected(order)
    started = time.time()
    if order.get("parentRunId"):
  # 子 run 派工即登记进父订单 children（幂等），失败/unknown 也如实留痕。
        parent_chain.register_child(runs_root(), order["parentRunId"], order["runId"])
    record_dispatch(order)

    receipt = _run_backend(backend, order, prompt, run_dir, order, timeout_s)
    attempts = [receipt]
    backup = backend_name(order.get("fallbackBackend"))
    if backup and not order.get("managedSession") and contract.allows_fallback(receipt):
  # 额度耗尽/冷却/不可用的首选（均未接单）。备用使用自己的模型，并继续遵守本轮思考档和权限。
        backup_options = {k: order[k] for k in ("effort", "access", "sessionScope", "attachments") if k in order}
        receipt = _run_backend(backup, order, prompt, run_dir, backup_options, timeout_s)
        attempts.append(receipt)

    receipt = {**receipt, "requestedBackend": backend, "attempts": attempts}
    write_json(run_dir / "receipt.json", receipt)
    state = contract.dispatch_state(receipt)
    declared = has_declared_acceptance(order)
    if declared:
  # 产物独立验收：回执非 accepted（含 unknown）也核验用户声明的交付条件，
  # 执行回执与产物验收分离，receipt_ok 不覆盖真实产物检查结果。
        acceptance = accept_order(order, run_dir, before, receipt=receipt)
    elif receipt["accepted"] and order.get("goal"):
        acceptance = accept_order(order, run_dir, before, receipt=receipt)
    elif receipt["accepted"]:
  # 一句话开发入口：未声明产物时收本轮新写的产物，不要求用户手填文件名。
        acceptance = _accept(Path(order["cwd"]), order["butler"], started)
        acceptance["submitted"] = True
    else:
        acceptance = {"pass": False, "submitted": False, "artifacts": [], "pass_basis": "not_accepted"}

  # 产物通过且执行终态未知 → 业务验收可成立，但如实标注终态未确认；
  # not_sent/cancelled 有明确证据，产物不能归属本轮，不据此判 accepted。
    accepted = bool(acceptance["pass"]) and state in (contract.COMPLETED, contract.UNKNOWN)
    uncertain = contract.delivery_uncertain(receipt)
    error = None
    if not accepted:
        if state == contract.UNKNOWN and uncertain:
            error = contract.DELIVERY_UNCERTAIN
        elif state == contract.UNKNOWN:
            error = "E_EXECUTION_UNKNOWN"
        else:
            error = receipt.get("error_code") or "E_ACCEPTANCE_FAILED"
    usage = {"cost_usd": "unknown", "credits": "unknown", **(receipt.get("usage") or {})}
    if accepted and uncertain:
        report = f"{receipt['backend']}：产物已验证，但原生回复未被本地证实（可继续查询同一 runId 只读补证，不要重新派工）。"
    elif accepted and state == contract.UNKNOWN:
        report = f"{receipt['backend']}：产物已验证，执行终态未确认（可继续查询同一 runId）。"
    elif accepted and acceptance.get("verified", True) is None:
        report = f"{receipt['backend']}：原生回复已收到。"
    elif accepted:
        report = f"{receipt['backend']}：验收通过。"
    elif uncertain:
        report = f"{receipt['backend']}：已确认发送，结果未被本地证实（{error}）；继续查询同一 runId 只读补证，不要重新派工。"
    else:
        report = f"{receipt['backend']}：未验收通过（{error}）。"
  # 残缺回复与完整成功同为 accepted，但交付证据不同：前者只有流式累计文本，
  # 一句话结论必须点名，不能让宿主把骨架/半成品回复当完整终帧正文验收。
    integrity = _reply_integrity(receipt)
    if accepted and integrity == "partial":
        report += "；原生回复为流式累计残缺文本（replyComplete=false），回复须人工核对"
    elif accepted and integrity == "empty":
        report += "；原生无文本回复，回复完整性未证实"
    report += f" 费用 cost_usd={usage['cost_usd']}，credits={usage['credits']}。"
    chain = {"schema": "butler-entry-execution/1", "order": order, "receipt": receipt,
             "reply": receipt.get("reply"), "usage": usage,
             "native_session_id": receipt.get("nativeSessionId") or receipt.get("native_session_id"),
             "accepted": accepted, "acceptance": acceptance, "error": error,
             "deliveryUncertain": uncertain,
             "one_line_report": report, "finished_at": _now_iso(),
             **({"parentRunId": order["parentRunId"]} if order.get("parentRunId") else {})}
    chain["notification"] = _notify(chain, Path(order["cwd"]), accepted)
    return chain

def _accept(project_dir: Path, analysis: dict, t0: float) -> dict:
    """journal 式验收：产物存在 + sha256 + 内容核对（目标关键词命中）+ 防旧取现（mtime ≥ 派工起点）。"""
    skip = {"agents.md", "order.json", "order-prompt.md", "butler-report.md"}
    artifacts = []
    for p in sorted(project_dir.rglob("*")):
        if not p.is_file() or p.name.lower() in skip or not _path_within_scoped(p, project_dir, []):
            continue
        st = p.stat()
        artifacts.append({"path": str(p), "sha256": sha256_file(p), "bytes": st.st_size,
                          "fresh_mtime": st.st_mtime >= t0})
    goal = analysis.get("goal") or ""
    kws = [w for w in re.findall(r"[A-Za-z]{2,}|[\u4e00-\u9fff]{2,6}", goal)
           if w.lower() not in ("做", "一个", "小脚本", "把", "输出")]
    kws = list(dict.fromkeys(kws))[:8]
    checked = []
    for a in artifacts:
        try:
            text = Path(a["path"]).read_text(encoding="utf-8", errors="replace").lower()
        except Exception:
            text = ""
        hits = [k for k in kws if k.lower() in text]
        checked.append({"path": a["path"], "keyword_hits": hits})
    fresh = [a for a in artifacts if a["fresh_mtime"]]
    ok = bool(fresh) and all(a["bytes"] > 0 for a in fresh)
    return {"pass": ok, "artifacts": artifacts, "goal_keywords": kws,
            "content_check": checked, "anti_stale": "artifact mtime >= dispatch t0（防旧取现）",
  # 依据是本轮新落盘产物的扫描结果，不是用户声明条件的逐条核验。
            "pass_basis": "artifact_scan"}
