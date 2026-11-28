# -*- coding: utf-8 -*-
"""Expose Butler's dispatch, result, and configuration operations over MCP stdio.

薄注册入口 + 共享助手。工具实现按职责分四个模块（同目录）：
- mcp_tools_dispatch：派工与在途控制（dispatch/stop/steer）
- mcp_tools_query：结果查询与观察确认（status/result/wait/children/events/
  monitor/observe_lost/ack，含网页 UNKNOWN run 恢复对账入口）
- mcp_tools_account：账号、模型选择与配置面板（models/set_selection/
  executor_settings/model_picker/picker_models/picker_action/probe/prepare_project）
- mcp_tools_workflow：多任务工作流（workflow/workflow_resume）

本模块保留：bootstrap、TOOLS 注册表、JSON-RPC stdio 帧，以及跨工具共享助手
（会话归属/run 定位与可见性/允许根/分离启动）；另内联注册嵌入面板队列三工具
（guanjia_queue_config / guanjia_queue_overview / guanjia_queue_clear_cooldown，
实现直连 picker_actions，主对话不可见）。工具模块在调用时
`import mcp_server` 晚绑定共享助手——无循环导入。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

PROTOCOL_VERSION = "2024-11-05"
def _server_version() -> str:
    configured = os.environ.get("GUANJIA_PLUGIN_VERSION")
    if configured:
        return configured
    manifest = Path(__file__).resolve().parents[2] / ".qoder-plugin" / "plugin.json"
    try:
        return json.loads(manifest.read_text(encoding="utf-8"))["version"]
    except (OSError, ValueError, KeyError):
        return "dev"


SERVER_INFO = {"name": "guanjia", "version": _server_version()}
PICKER_URI = "ui://guanjia/model-picker.html"
PICKER_MIME = "text/html;profile=mcp-app"
PICKER_PAGE = Path(__file__).with_name("model_picker.html")
_local_pickers: dict[str, LocalPicker] = {}
_connection_scope = "connection:" + uuid.uuid4().hex
RUN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

# workflow 定位索引（同一 cwd 下 workflow 状态目录的指针表，非账本——
# 编排状态源仍是各 stateDir 的 orchestrator-state.json，索引丢失可按目录名重建）
WORKFLOW_INDEX_NAME = ".butler-workflow-index.json"
WORKFLOW_INDEX_SCHEMA = "butler-workflow-index/1"
WORKFLOW_INDEX_MAX = 20

# 运行时来源（独立性断言用）：plugin_layout=GUANJIA_RUNTIME_ROOT（或兼容的
# ZCODE_PLUGIN_ROOT）下的 guanjia 插件自洽副本；repo_fallback=文件上溯命中仓库
# 布局。guanjia_status 如实上报，不推测。
BOOTSTRAP_SOURCE = "repo_fallback"


def _log(*args) -> None:
    print("[guanjia-mcp]", *args, file=sys.stderr, flush=True)


def _bootstrap_paths() -> Path | None:
    """sys.path 装配：优先插件布局（GUANJIA_RUNTIME_ROOT 或 ZCODE_PLUGIN_ROOT
    下的 guanjia），回退仓库布局（自本文件逐级上溯找 routes.py，兼容
    <root>/guanjia/ 双层）。命中来源记入 BOOTSTRAP_SOURCE
    （guanjia_status.runtime_source 上报）。"""
    global BOOTSTRAP_SOURCE
    cands: list[Path] = []
    zroot = os.environ.get("GUANJIA_RUNTIME_ROOT") or os.environ.get("ZCODE_PLUGIN_ROOT")
    if zroot:
        cands.append(Path(zroot) / "guanjia")
    else:
        here = Path(__file__).resolve().parent
        for d in [here, *here.parents]:
            cands.extend([d / "guanjia", d])
    for c in cands:
        if (c / "routes.py").is_file():
            BOOTSTRAP_SOURCE = ("plugin_layout"
                                if zroot and c == Path(zroot) / "guanjia"
                                else "repo_fallback")
            s = str(c)
            if s not in sys.path:
                sys.path.insert(0, s)
            return c
    return None


BASE_DIR = _bootstrap_paths()
if BASE_DIR is None:
    _log("FATAL: 找不到 routes.py（GUANJIA_RUNTIME_ROOT/ZCODE_PLUGIN_ROOT 下的 guanjia 与逐级上溯均未命中）。"
         "请把 GUANJIA_RUNTIME_ROOT 指向插件运行时目录后重启 MCP 服务。")
    sys.exit(1)

import routes  # noqa: E402
from butler_lib import accounts, executor_policy, managed_cli, runtime_config, session_access, setup_probe  # noqa: E402
from butler_lib.tool_errors import ToolError as _ToolError
from butler_lib.jsonrpc import response as _resp, serve  # noqa: E402
from butler_lib.picker_http import LocalPicker  # noqa: E402
from butler_lib.path_security import realpath as _realpath, within as _within  # noqa: E402
from butler_lib.storage import STATE_FILENAME  # noqa: E402


def _find_runner_py(filename: str = "mcp_dispatch_runner.py") -> Path | None:
    """butler_lib 分离执行体定位（filename 参数化：mcp_dispatch_runner.py 单任务 /
    mcp_workflow_runner.py 多任务工作流）。优先 BASE_DIR/butler_lib（插件/已装副本
    布局），回退自 BASE_DIR 逐级上溯找 butler_lib/（仓库布局）。找不到 → None
    （对应工具如实报错，绝不静默伪造提交成功）。"""
    for d in [BASE_DIR, *BASE_DIR.parents]:
        c = d / "butler_lib" / filename
        if c.is_file():
            return c
    return None


RUNNER_PY = _find_runner_py()
WORKFLOW_RUNNER_PY = _find_runner_py("mcp_workflow_runner.py")


# ---------------------------------------------------------------------------
# 共享助手（会话归属 / run 定位与可见性 / 允许根 / 分离启动）
# ---------------------------------------------------------------------------

def _runs_root() -> Path:
    return routes.runs_root()

def _norm(p) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(p))))


def _allowed_roots() -> tuple[list, str]:
    """读取允许根，返回 (roots, source)。均未配置 → ([], "none")：放行（cwd 由
    主对话决定）；配置了才按根校验。"""
    # 只在数据根已由宿主/启动器配置时读边界文件：data_dir() 已统一，ZCODE_PLUGIN_DATA
    # 不再代表数据根，继续拿它当开关会读错树。
    if (os.environ.get("GUANJIA_DATA_DIR", "").strip()
            or os.environ.get("GUANJIA_QODER_DATA_DIR", "").strip()):
        cfg = runtime_config.data_dir() / "mcp-allowed-roots.json"
        if cfg.is_file():
            try:
                raw = json.loads(cfg.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError) as exc:
                raise _ToolError("E_ALLOWED_ROOTS_CONFIG",
                                 "工作区边界配置读不出来：请检查数据目录下的 mcp-allowed-roots.json，"
                                 "修好格式或删掉该文件后重试") from exc
            items = raw.get("allowedRoots") if isinstance(raw, dict) else raw
            if not isinstance(items, list) or not all(isinstance(item, str) and item.strip() for item in items):
                raise _ToolError("E_ALLOWED_ROOTS_CONFIG",
                                 "工作区边界配置格式不对：mcp-allowed-roots.json 需为路径字符串数组"
                                 "（或 {\"allowedRoots\": [...]}），每项非空；请修正后重试")
            if items:
                return items, str(cfg)
    env = os.environ.get("GUANJIA_ALLOWED_ROOTS")
    if env and env.strip():
        parts = [p for p in re.split(r"[;,]", env) if p.strip()]
        if parts:
            return parts, "env:GUANJIA_ALLOWED_ROOTS"
    return [], "none"



def _require(args: dict, key: str):
    v = args.get(key)
    if v is None or (isinstance(v, str) and not v.strip()):
        if key == "cwd":
  # 无宿主授权工作区可自动填充时，只请用户选择工作区，绝不猜测/扩权。
            raise _ToolError("E_MISSING_PARAM",
                             "缺少工作目录 cwd：宿主未提供已授权工作区。请让用户选择一个工作区"
                             "（绝对路径）后重试，不要代为猜测目录。")
        raise _ToolError("E_MISSING_PARAM", "缺少必填参数: %s" % key)
    return v


def _bad_run_id(run_id: str, **extra) -> dict:
    """runId 非法的统一回执（各工具按需附 stoppable/accepted 等标志）。"""
    return {"runId": run_id, "error": "E_BAD_RUN_ID",
            "detail": "runId 含非法字符：只允许字母、数字、点、下划线、连字符，且以字母或数字开头；"
                      "请原样使用派工回执里的 runId", "isError": True, **extra}


def _detached_popen_kwargs(extra_env: dict | None = None) -> dict:
    """分离启动 runner 的 Popen 参数（dispatch/workflow/resume 三处同款）。
    Windows 下 0x01000000 CREATE_BREAKAWAY_FROM_JOB：脱离宿主 job 对象——宿主
    会话退出会连坐 detached 子进程，runner 必须能 breakaway 才能在会话结束后继续收账。

    extra_env：在 os.environ 基础上显式注入的环境变量。workflow/
    resume spawn 时未配置 GUANJIA_RUNS_ROOT 就显式传 _runs_root()——保证子进程的
    runs 账本根与 MCP 服务器同源，runner 侧 Orchestrator 的 runs_root 绝不因
    "环境变量未配置→None"而关闭防重复派工证据门（chain-result accepted /
    receipt 补账 / 在途不重派）。"""
    env = os.environ.copy()
    # 派工 runner 拉起的执行者会话是"worker"，不是用户主对话：宿主 hook
    # （first_run）据此对 worker prompt 完全静默——onboarding/待验收提示
    # 不进 worker 上下文，once-ever 引导只留给用户本人。
    env.setdefault("GUANJIA_HOOK_ROLE", "worker")
    if extra_env:
        env.update(extra_env)
    kwargs: dict = {
        "cwd": str(BASE_DIR),
        "stdin": subprocess.DEVNULL,
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (subprocess.DETACHED_PROCESS
                                   | subprocess.CREATE_NEW_PROCESS_GROUP
                                   | subprocess.CREATE_NO_WINDOW
                                   | 0x01000000)
    else:
        kwargs["start_new_session"] = True
    return kwargs


def _spawn_runner_detached(cmd: list, log_path,
                           extra_env: dict | None = None) -> tuple[subprocess.Popen, bool]:
    """分离启动 runner（dispatch/workflow/resume 三处同款），日志追加进 log_path；
    extra_env 透传 _detached_popen_kwargs（见其 docstring：账本根同源注入）。
    Windows 下 CREATE_BREAKAWAY_FROM_JOB 要求父进程所在 job 允许 breakaway——
    受限 job（如 CI runner）里带该标志 CreateProcess 直接 WinError 5
    （PermissionError: Access is denied），此时降级去掉 breakaway 重试：丢失
    "会话退出不被连坐"的保障，但派工本身可用。
    返回 (进程, 是否成功脱离宿主 job)：detached=False 表示受限 job 降级，
    宿主退出可能连坐 runner，调用方如实上报。"""
    log_fh = log_path.open("ab")
    try:
        try:
            return subprocess.Popen(cmd, stdout=log_fh, stderr=subprocess.STDOUT,
                                    **_detached_popen_kwargs(extra_env)), True
        except PermissionError:
            if os.name != "nt":
                raise
            kwargs = _detached_popen_kwargs(extra_env)
            kwargs["creationflags"] = int(kwargs.get("creationflags") or 0) & ~0x01000000
            return subprocess.Popen(cmd, stdout=log_fh, stderr=subprocess.STDOUT,
                                    **kwargs), False
    finally:
        log_fh.close()


def _runner_extra_env() -> dict | None:
    """让 runner 换工作目录后仍使用宿主解析过的路径。"""
    paths = {}
    root = os.environ.get("GUANJIA_RUNS_ROOT", "").strip()
    if not root or not Path(root).is_absolute():
        paths["GUANJIA_RUNS_ROOT"] = str(_runs_root())
    # 未配置或配了相对路径时显式注入 MCP 已解析的数据根：runner 换了工作目录，
    # 相对路径会解析到别处，数据根一分叉回执就写丢。
    configured = os.environ.get("GUANJIA_DATA_DIR", "").strip()
    if not configured or not Path(configured).expanduser().is_absolute():
        paths["GUANJIA_DATA_DIR"] = str(runtime_config.data_dir())
    return paths or None


def _session_scope(args: dict, *, picker=False) -> str | None:
    owner = args.get("ownerSessionId")
    if owner is not None:
        if not isinstance(owner, str) or not owner.strip() or len(owner) > 200:
            raise _ToolError("E_BAD_MANAGED_OWNER",
                             "ownerSessionId 必须是 1–200 字符的非空字符串；请沿用派工回执里的原值")
        return "owner:" + owner
    if picker:
        # 执行者授权已全局化（0.7.6），面板不再需要绑定会话级授权；无 owner 时
        # 退回 connection scope（仅面板连接标识），账号偏好仍按 owner 会话读写。
        return _connection_scope
    if _connection_scope in _local_pickers:
        return _connection_scope
    return None


# 这些工具用"本轮会话身份"做事（派工记账、工作区级视图、执行者授权面板）。
# 其余工具按 runId 能力访问：把 hook 注入的 owner 填进 ownerSessionId，
# 会被误当成主对话显式传值，对历史 run（owner 跨轮会变）报无意义的 ownerMismatch。
_OWNER_AUTOFILL_TOOLS = frozenset({
    "guanjia_dispatch", "guanjia_workflow", "guanjia_workflow_resume",
    "guanjia_status", "guanjia_events", "guanjia_model_picker",
    "guanjia_picker_models", "guanjia_picker_action",
  # steer/ack 属于"已有 run"操作：按 runId 能力访问，绝不注入本轮 owner
  # （owner 跨轮会变，注入会把本人历史轮次误判成他人）。工具内部取 order 记录值。
})


def _autofill_host_context(args: dict, tool: str | None = None) -> dict:
    """省略 cwd/ownerSessionId 时用宿主明确提供的授权上下文自动填充
    （UserPromptSubmit hook 注入链落盘，runtime_config.host_context 回读）。

    每次实时读盘，不做进程级缓存：本进程可能横跨主对话多轮甚至多个会话，
    缓存住第一次读到的 owner 正是串会话的来源之一。
    显式参数永远优先；ctx 为 ambiguous（多会话并发新鲜）时 host_context 不带
    ownerSessionId，这里自然不填 owner，只在候选 cwd 唯一时复用该 cwd。
    无宿主上下文保持原样——缺参如实报错、请用户选择工作区，绝不猜测。"""
    want_owner = tool is None or tool in _OWNER_AUTOFILL_TOOLS
    if args.get("cwd") and (args.get("ownerSessionId") or not want_owner):
        return args
    try:
        hint = os.getcwd()
    except OSError:
        hint = None
    ctx = runtime_config.host_context(cwd_hint=hint) or {}
    if not ctx:
        return args
    filled = dict(args)
    if want_owner and not filled.get("ownerSessionId") and ctx.get("ownerSessionId"):
        filled["ownerSessionId"] = ctx["ownerSessionId"]
    if not filled.get("cwd") and ctx.get("cwd") and Path(ctx["cwd"]).is_dir():
        filled["cwd"] = ctx["cwd"]
    return filled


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
    """E_RUN_NOT_FOUND 的插件侧自纠线索：派工 journal 尾部（最后 ≤10 条）
    里带有效 runId 的条目，取最新 limit 条倒序（最新在前），每条只留
    {runId, goalSummary, recordedAt}。宿主拿着压缩摘要里伪造/编造的 runId
    查询时，可立刻对照 recentRuns 自纠，不必靠文档叮嘱。journal 读不出来
    → None（省略 recentRuns，绝不炸主错误回执）。"""
    try:
        tail = routes.read_journal(Path(root))[-10:]
    except Exception:
        return None  # 诊断线索只读最好别抛：journal 损坏/锁不可得就省略该字段
    out = []
    for entry in reversed(tail):
        run_id = entry.get("runId")
        if not isinstance(run_id, str) or not run_id:
            continue
        brief = {"runId": run_id}
        summary = entry.get("goalSummary")
        if isinstance(summary, str) and summary.strip():
            brief["goalSummary"] = summary
        recorded = entry.get("recorded_at")
        if isinstance(recorded, str) and recorded.strip():
            brief["recordedAt"] = recorded
        out.append(brief)
        if len(out) == limit:
            break
    return out or None


def _resolve_run_id(root: Path, raw) -> tuple[str | None, dict | None, dict | None]:
    """(run_id, order, error_payload)：按 runId 定位一轮派工。

    支持完整 runId 与唯一前缀（主对话复述长 id 时容易只给前半段）。
    命中 run 目录即视为存在；order.json 读不出/被替换时给空记录，让回执与
    产物照常可读，不让元数据损坏把整轮变成"不存在"。
    错误码只有 E_BAD_RUN_ID / E_RUN_NOT_FOUND / E_RUN_ID_AMBIGUOUS：不存在
    绝不复用 E_MANAGED_SCOPE_MISMATCH——把"没有这个 run"说成"不归当前会话"
    会让主对话换 owner 重试或重派，制造重复任务。E_RUN_NOT_FOUND 另附
    recentRuns（最近 ≤5 条派工 {runId, goalSummary, recordedAt}，倒序）：
    runId 若来自压缩摘要（宿主上下文压缩时可能被改写/编造），拿着错 id
    查询即可当场对照自纠；journal 读不出时省略，不影响主错误。"""
    text = raw.strip() if isinstance(raw, str) else ""
    if not text or not RUN_ID_RE.fullmatch(text):
        return None, None, _bad_run_id(text or str(raw))
    # 存在性看目录而不是 _run_order：后者对"目录不在、order.json 读不到"都返回 {}
    # （旧调用方据此只判归属），拿它当存在性会把任意 runId 都当成存在。
    try:
        if (Path(root) / text).is_dir() and (Path(root) / text).resolve() == Path(root).resolve() / text:
            return text, (_run_order(root, text) or {}), None
    except OSError:
        pass
    try:
        base = Path(root).resolve()
        names = []
        for child in Path(root).iterdir():
            if not child.name.startswith(text) or not RUN_ID_RE.fullmatch(child.name):
                continue
            # 与 _run_order 同款边界：目录必须是 runs 根下的实名子目录，软链不参与匹配
            if not child.is_dir() or child.resolve() != base / child.name:
                continue
            names.append(child.name)
        names.sort()
    except OSError:
        names = []
    if not names:
        error = {
            "runId": text, "error": "E_RUN_NOT_FOUND",
            "detail": ("找不到该 runId 对应的管家轮次：请核对是否原样取自派工回执"
                       "（支持唯一前缀）；刚派工的可稍后重试；确认从未派过则重新派工"),
            "isError": True}
        recent = _recent_runs_brief(root)
        if recent is not None:
            error["recentRuns"] = recent
            error["detail"] += ("；若 runId 来自压缩摘要，不可信——"
                                "请从下方 recentRuns 或派工回执原样复制")
        return None, None, error
    if len(names) > 1:
        return None, None, {
            "runId": text, "error": "E_RUN_ID_AMBIGUOUS",
            "detail": ("runId 前缀同时匹配多个管家轮次：请改用完整 runId（取自派工回执），"
                       "不要凭前缀猜目标"),
            "candidates": names[:10], "isError": True}
    resolved = names[0]
    return resolved, (_run_order(root, resolved) or {}), None


def _owner_mismatch(order: dict, args: dict) -> dict | None:
    """显式 ownerSessionId 与订单记录的 owner 不一致 → {"provided","recorded"}；
    否则 None。旧订单没有 owner 字段时无从比较，按兼容不提示。永不抛错：
    该值只用于提示，不参与准入判定。"""
    provided = args.get("ownerSessionId") if isinstance(args, dict) else None
    recorded = order.get("ownerSessionId") if isinstance(order, dict) else None
    if not isinstance(provided, str) or not provided.strip():
        return None
    if not isinstance(recorded, str) or not recorded.strip() or provided == recorded:
        return None
    return {"provided": provided, "recorded": recorded}


def _run_visible(root: Path, run_id: str, scope: str | None) -> bool:
    order = _run_order(root, run_id)
    return order is not None and _record_visible(order, scope)


def _record_visible(record: dict, scope: str | None) -> bool:
    if scope is not None:
        return session_access.owns(record, scope)
    # 授权宿主集合已废除（0.7.6 全局授权），connection scope 兜底恢复为无条件。
    return (session_access.owns(record, None)
            or session_access.owns(record, _connection_scope))


_SCOPE_MISMATCH_DETAIL = ("该 run 的归属会话与本次显式传入的 ownerSessionId 不一致。"
                          "查看结果/停止可省略 ownerSessionId，直接按 runId 访问；"
                          "续聊（continueFrom/parentRunId）必须使用该 run 派工回执里的 ownerSessionId")


def _scope_mismatch_detail(mismatch: dict) -> str:
    return ("显式传入的 ownerSessionId=%s 与该 run 记录的 ownerSessionId=%s 不一致。"
            "查看结果/停止可省略 ownerSessionId，直接按 runId 访问；"
            "续聊（continueFrom/parentRunId）必须使用该 run 派工回执里的 ownerSessionId"
            % (mismatch.get("provided"), mismatch.get("recorded")))


def _require_run_scope(root: Path, run_id: str, args: dict, *, strict_owner: bool = False) -> str:
    """run 存在性 + 归属校验（runId 即能力），返回规范化后的 runId。

    默认 strict_owner=False（result/wait/children/monitor/observe_lost/stop/ack/
    steer）：run 存在即可访问，ownerSessionId 可省略；显式传了不一致也只由
    调用方提示，不阻断——ownerSessionId 跨轮会变，拿它当准入门会误杀本人。
    strict_owner=True 只给 continueFrom：跨会话续接必须用派工回执里的 owner，
    不一致即拒，并把记录的 owner 写进 detail 供纠正。parentRunId 不经过本函数，
    由 parent_chain.validate_parent 校验父订单存在且 cwd/owner 一致。"""
    resolved, order, error = _resolve_run_id(root, run_id)
    if error is not None:
      # 附加证据（recentRuns 等）随 _ToolError.extra 透传，不能只挂 detail——
      # 否则文案指向"下方 recentRuns"而回执里没有该字段。
        raise _ToolError(error["error"], error.get("detail") or _SCOPE_MISMATCH_DETAIL,
                         extra={k: v for k, v in error.items()
                                if k not in ("error", "detail", "isError", "runId")})
    mismatch = _owner_mismatch(order, args)
    if mismatch and strict_owner:
        raise _ToolError("E_MANAGED_SCOPE_MISMATCH", _scope_mismatch_detail(mismatch))
    return resolved


def _located_run(args: dict, *, strict_owner: bool = False,
                 **bad_extra) -> tuple[Path | None, str, dict | None]:
    """run 定位统一前奏（children/monitor/observe_lost/stop 四处同款）：
    runId 必填 → _resolve_run_id（完整或唯一前缀）→ strict_owner 时的归属校验。
    成功 → (root, 规范化 runId, None)；失败 → (None, 原样 runId, 回执)，调用方
    原样返回（bad_extra 保留各工具 stoppable 等附加标志）。
    steer/result/wait/ack 不套用：各有错误优先级、order 复用、raise 风格差异
    （见各工具处注释）。"""
    raw = str(_require(args, "runId"))
    root = _runs_root()
    run_id, order, error = _resolve_run_id(root, raw)
    if error is not None:
        return None, raw, {**error, **bad_extra}
    mismatch = _owner_mismatch(order, args)
    if mismatch and strict_owner:
        return None, run_id, {"runId": run_id, "error": "E_MANAGED_SCOPE_MISMATCH",
                              "detail": _scope_mismatch_detail(mismatch),
                              "ownerMismatch": mismatch, "isError": True, **bad_extra}
    return root, run_id, None


def _workflow_scope_matches(directory: Path, scope: str | None) -> bool:
    plan_path = directory / "plan.json"
    state_path = directory / STATE_FILENAME
    for path in (plan_path, state_path):
        if path.is_symlink():
            return False
        if not path.is_file():
            continue
        data = managed_cli.read(path)
        plan = data if path == plan_path else data.get("plan", {})
        if not isinstance(plan, dict) or not _record_visible(plan, scope):
            return False
    return (plan_path.is_file() or state_path.is_file()
            or session_access.owns({}, scope))


def _visible_workflows(cwd: Path, items: list, scope: str | None) -> list:
    visible = []
    for item in items:
        path = str(item.get("stateDir") or "").strip()
        if not path or not _within(path, [str(cwd)]) or _realpath(path) == _realpath(cwd):
  # 索引条目没有可用的 stateDir（本地 CLI 工作流）：无法按目录核对归属，
  # 只在当前会话本身可见时保留，供诊断查阅。
            if session_access.owns({}, scope):
                visible.append(item)
            continue
        if _workflow_scope_matches(Path(path), scope):
            visible.append(item)
    return visible


def _check_session_access(*values) -> None:
    for value in values:
        backend = routes.backend_name(value)
        if backend and (error := session_access.denial(backend)):
            raise _ToolError(error, f"未获准使用 {backend}：请在管家 Web 配置面板"
                                    f"（http://127.0.0.1:18765/，端口可用环境变量 "
                                    f"GUANJIA_PICKER_PORT 覆盖）勾选该执行者并保存全局授权后重试")


def _session_allowed() -> list | None:
    try:
        return session_access.read_allowed()
    except (OSError, ValueError):
        return []


# ---------------------------------------------------------------------------
# 工具模块注册（实现按职责分组；此处导入即注册，名字同时 re-export 保持
# mcp_server.<工具函数> 的既有引用面）。runpy.run_path 以 __main__ 执行本文件时
# sys.modules 无 "mcp_server" 名——先登记当前模块，工具模块调用时
# `import mcp_server` 才能晚绑定到同一实例（共享 _local_pickers 等连接态）。
# runpy.run_path 也不把脚本目录加进 sys.path——显式补上，工具模块才可导入。
# ---------------------------------------------------------------------------
_MCP_DIR = str(Path(__file__).resolve().parent)
if _MCP_DIR not in sys.path:
    sys.path.insert(0, _MCP_DIR)
sys.modules.setdefault("mcp_server", sys.modules[__name__])

import mcp_tools_dispatch  # noqa: E402
import mcp_tools_query  # noqa: E402
import mcp_tools_account  # noqa: E402
import mcp_tools_workflow  # noqa: E402
from mcp_tools_dispatch import _tool_dispatch, _tool_stop, _tool_steer  # noqa: E402
from mcp_tools_query import (  # noqa: E402
    _tool_status, _tool_result, _tool_children, _tool_wait, _tool_events,
    _tool_monitor, _tool_observe_lost, _tool_ack)
from mcp_tools_account import (  # noqa: E402
    _tool_models, _tool_set_selection, _tool_executor_settings, _tool_picker_models,
    _tool_picker, _tool_picker_action, _tool_probe, _tool_prepare_project,
    picker_actions)
from mcp_tools_workflow import _tool_workflow, _tool_workflow_resume  # noqa: E402


# ---------------------------------------------------------------------------
# 嵌入面板队列工具（缺陷 M8）：model_picker.html 在嵌入宿主模式按工具名直发
# tools/call（call(action, name, args) → {name, arguments: args}），队列三个
# 动作的名字在此注册。实现与 HTTP 面板（picker_http 的 /api）同源——都调
# picker_actions 里同一批动作函数，不另起一套逻辑；scope 对这三个动作无效
# （机器全局语义），与 picker_http.main 的 picker_actions(None) 一致。
# 主对话不可见：进 _HIDDEN_TOOLS，不进 tools/list（C.1 工具面减负）。
# ---------------------------------------------------------------------------

def _panel_queue_action(name: str, values: dict) -> dict:
    if not isinstance(values, dict):
        raise _ToolError("E_PANEL_INPUT_INVALID", "无效的面板操作参数")
    try:
        return picker_actions(None)[name](values)
    except ValueError as exc:
        # 面板动作的 ValueError 都是带中文指引的用户校验，如实透传（与
        # mcp_tools_account._tool_picker_action 同语义），不落"管家内部错误"。
        raise _ToolError("E_PANEL_INPUT_INVALID", str(exc)) from exc


def _tool_queue_config(args: dict) -> dict:
    return _panel_queue_action("queue-config", args)


def _tool_queue_overview(args: dict) -> dict:
    return _panel_queue_action("queue-overview", args)


def _tool_queue_clear_cooldown(args: dict) -> dict:
    return _panel_queue_action("clear-cooldown", args)


def _schema(properties: dict, required: list) -> dict:
    return {"type": "object", "properties": properties, "required": required,
            "additionalProperties": True}


# cwd/ownerSessionId 可由宿主授权上下文自动填充，因此在 schema 里是可选参数，
# 描述中注明填充来源。
_OWNER_DESC = "可选；宿主 hook 每轮注入当前主会话标识，省略时自动采用（多会话活跃时不填充）"
_DISPATCH_OWNER_DESC = ("派工归属：取本轮宿主 hook 注入的 ownerSessionId；省略时仅在唯一活跃会话"
                        "自动填充，多会话活跃时留空并由回执的 ownerSource 标注来源。"
                        "若宿主报 unknown parameter（schema 快照过期），重启 MCP 服务/新会话后重试")
_TASK_OWNER_DESC = "可选；按 runId 访问（支持唯一前缀），显式传入仅做一致性提示"
_CWD_DESC = "托管工作目录（绝对路径）；宿主已提供授权工作区时自动填充，否则请用户选择工作区"
_QUERY_CWD_DESC = ("可选；托管工作目录（绝对路径）。省略时按 runs 根范围统计近期派工"
                   "（不按工作区收窄），journal/reconcile 视图跳过")
_RESULT_DETAIL_DESC = ("默认 summary 含完整原生回复；compact 只回预览（默认 4000 字，"
                       "含 replyFile 与 replyTruncated，可回读文件），多路并行省上下文；"
                       "full 附带诊断证据。unknown/无最终回执时可能带 partialReply"
                       "（过程文本，不是最终交付）")


TOOLS = [
    {
        "name": "guanjia_status",
        "description": ("查询统一派工队列的可用性与水位：能否派（available/reason）、并发上限、"
                        "排队长度、占用/空闲槽位、冷却账号数。派工前确认环境或排障时用。"
                        "cwd 仅兼容保留（队列是全局资源，不再按工作区收窄）；"
                        "detail=full 保留旧版全量诊断视图（执行者就绪/在飞/journal/对账）。"),
        "inputSchema": _schema(
            {"cwd": {"type": "string", "description": _QUERY_CWD_DESC},
             "ownerSessionId": {"type": "string", "description": _OWNER_DESC},
             "detail": {"type": "string", "enum": ["brief", "summary", "full"],
                        "description": ("缺省返回队列最小水位视图（available/maxConcurrency/"
                                        "queueLength/busySlots/idleSlots/queuedTasks/"
                                        "coolingAccounts/directWebBackends/reason）；"
                                        "full 返回旧版全量诊断字段，供排障")}},
            []),
    },
    {
        "name": "guanjia_dispatch",
        "description": ("委托任务给统一队列，立即返回 runId；无需选择执行者/模型/账号，"
                        "账号与模型在 Web 面板配置（http://127.0.0.1:18765/，"
                        "端口可用环境变量 GUANJIA_PICKER_PORT 覆盖）。"
                        "有 completionMonitor 时，派工后必须立即把它挂成宿主后台任务；"
                        "后台任务退出通知唤醒主会话后读 guanjia_result。"
                        "续聊传 continueFrom，并同时传回上轮回执里的 cwd 与新目标"
                        "（上一轮的执行者与账号由队列自动钉住，无需传回）。"
                        "附件纪律：除一眼可答的简单问答外，必须把相关材料以模型可读格式"
                        "（.txt/.md/.pdf 等，代码/报告先合并成纯文本）的绝对路径传入 attachments——"
                        "只给 goal 文字，执行者看不到本地文件内容；给网页执行者的材料不要用"
                        " zip/压缩包（能上传但模型读不到包内内容，只看到文件名）。"
                        "回执回显 taskId 与 ownerSessionId（后续查询/确认沿用 ownerSessionId）；"
                        "账号由队列出槽时才分配：回执的 account/backend 可能延迟"
                        "（accountSelection=pending），稍后用 guanjia_result 核对，不要据此重派。"
                        "expectedReply 仅用于控制类短回复的全文相等验收；正文任务改用 "
                        "acceptance 的 reply_contains/reply_non_empty 与 expectedArtifacts。"),
        "inputSchema": _schema(
            {
                "backend": {"type": "string",
                            "description": "可选直连旁路：留空即走统一队列自动分配；仅当显式点名网页咨询时传 deepseek_web 或 gemini_web",
                            "enum": ["deepseek_web", "gemini_web"]},
                "goal": {"type": "string", "description": "任务目标。网页咨询执行者会收到 goal；projectContext 会自动并入 goal。"},
                "contextWindow": {"type": "integer", "description": "原生产品确认支持的上下文窗口"},
                "access": {"type": "string", "enum": list(executor_policy.ACCESS_MODES), "description": "单次派工的执行权限档"},
                "expectedReply": {"type": "string", "description": ("仅用于管理型控制/短回复任务的精确原生回复验收："
                    "strip 后与执行者完整回复全文相等（不是报告类型标签，也不是包含匹配）。"
                    "正文/内容型报告改用 acceptance 的 reply_contains/reply_non_empty，"
                    "文件交付用 expectedArtifacts；失配报错带 expected/got 前 160 字。")},
                "managedSession": {"type": "boolean", "description": "支持的 CLI 默认开启，可续聊和停止"},
                "continueFrom": {"type": "string", "description": ("最新已结束的管家轮次 runId；续聊必须同时传回该轮回执里的 "
                    "cwd 与新目标——上轮的执行者与账号由统一队列自动钉住（账号冷却/停用会在"
                    "提交时明确拒绝并给出预计恢复时刻），不要传 backend/account。")},
                "conversationId": {"type": "string", "description": "网页继续对话：已记录的会话 URL/标识（仅网页执行者；CLI 续聊用 continueFrom）"},
                "targetId": {"type": "string", "description": "网页继续对话：可选，已记录标签页 targetId；省略则按 conversationId 重连原标签页"},
                "ownerSessionId": {"type": "string", "description": _DISPATCH_OWNER_DESC},
                "parentRunId": {"type": "string",
                                "description": ("可选；父 run 的 runId——本 run 作为外部执行者的"
                                                "子任务登记进父订单 children（真实父子回执链）。"
                                                "校验父订单存在且同 cwd/owner，防伪造归属。")},
                "taskId": {"type": "string", "description": ("可选任务 id；派工回执原样回显，便于外部系统对齐。"
                                                         "若宿主报 unknown parameter（schema 快照过期），"
                                                         "重启 MCP 服务/新会话后重试")},
                "detail": {"type": "string", "enum": ["summary", "full"],
                           "description": "默认 summary；full 附带诊断文件路径"},
                "reportChildren": {"type": "boolean", "description": "仅在明确需要时要求执行者写子任务回执"},
                "allowedPaths": {"type": "array", "items": {"type": "string"},
                                 "description": "cwd 之外允许写入的路径"},
                "expectedArtifacts": {"type": "array", "items": {"type": "object", "required": ["path"],
                    "properties": {"path": {"type": "string"}, "mustContain": {"type": "string"},
                                   "minBytes": {"type": "integer", "minimum": 1}}},
                    "description": "可选。只要求分析结论时省略，明确要求文件交付时填写"},
                "acceptance": {"type": "array", "description": ("可选。需要自动核验时填写；"
                    "reply_non_empty/reply_contains 核验本轮原生完整回复。"),
                    "items": {"type": "object", "required": ["type"],
                    "properties": {"type": {"enum": ["file_contains", "file_not_empty", "script",
                                                     "reply_non_empty", "reply_contains"]},
                                   "path": {"type": "string"}, "value": {"type": "string"},
                                   "cmd": {"type": "string"}}}},
                "projectContext": {"type": "string", "description": "可选背景，CLI 完整接收；网页咨询自动并入 goal 后发送。大型材料可提供已授权的文件路径"},
                "cwd": {"type": "string", "description": "工作目录；宿主已提供授权工作区时自动填充，续聊沿用已有目录"},
                "attachments": mcp_tools_dispatch.ATTACHMENTS_PROPERTY,
            },
            ["goal"]),
    },
    {
        "name": "guanjia_result",
        "description": "按 runId 查看任务状态、原生回复和验收。收到完成通知或需要结果时调用。",
        "inputSchema": _schema(
            {"runId": {"type": "string", "description": "runId（必填，取自派工回执）"},
             "ownerSessionId": {"type": "string", "description": _TASK_OWNER_DESC},
             "detail": {"type": "string", "enum": ["summary", "compact", "full"],
                        "description": _RESULT_DETAIL_DESC}},
            ["runId"]),
    },
    {
        "name": "guanjia_children",
        "description": "核对指定任务的子任务、产物和子任务回执。",
        "inputSchema": _schema(
            {"runId": {"type": "string", "description": "父任务的 runId（必填）"},
             "ownerSessionId": {"type": "string", "description": _TASK_OWNER_DESC}},
            ["runId"]),
    },
    {
        "name": "guanjia_wait",
        "description": ("对同一 runId 做一次限时查询等待并返回当前结果。terminal=false 表示尚无可确认"
                        "终态，任务可能仍在执行，稍后继续查询同一 runId，不要重新派工。"),
        "inputSchema": _schema(
            {"runId": {"type": "string"}, "ownerSessionId": {"type": "string", "description": _TASK_OWNER_DESC},
             "waitSeconds": {"type": "integer", "minimum": 0, "maximum": 25,
                             "description": "本次查询等待秒数（0-25；宿主 MCP 调用 30s 超时，留余量；不是任务执行期限）"},
             "detail": {"type": "string", "enum": ["summary", "compact", "full"],
                        "description": _RESULT_DETAIL_DESC}},
            ["runId"]),
    },
    {
        "name": "guanjia_events",
        "description": ("只读：查看该工作目录最近的派工日志条目，以及工作流状态变化计数。"
                        "cwd 可省略：省略时按 runs 根范围读取派工日志（不按工作区收窄），"
                        "journal/reconcile 视图跳过。"),
        "inputSchema": _schema(
            {"cwd": {"type": "string", "description": _QUERY_CWD_DESC},
             "ownerSessionId": {"type": "string", "description": _OWNER_DESC},
             "limit": {"type": "integer", "description": "返回条数上限（默认 20）"},
             "detail": {"type": "string", "enum": ["brief", "full"],
                        "description": ("默认 brief：待处理事件全量 + 最近少量派工日志；"
                                        "full 返回与旧版一致的完整视图")}},
            []),
    },
    {
        "name": "guanjia_stop",
        "description": ("请求停止在途任务：管理型 CLI 会话走原生停止，支持取消的网页执行者"
                        "由观察循环点击站点停止按钮。cancel_requested 只表示请求已提交；"
                        "进程仍存活时查询会显示 cancel_requested_alive（非终态），插件不会强杀或伪造取消。"
                        "须等执行者写回取消回执才算结束；不支持取消或已有终态时，如实返回 stoppable=false 与原因。"),
        "inputSchema": _schema(
            {"ownerSessionId": {"type": "string", "description": _TASK_OWNER_DESC},
             "runId": {"type": "string", "description": "runId（必填，取自派工回执）"}},
            ["runId"]),
    },
    {
        "name": "guanjia_steer",
        "description": "向支持纠偏的在途 CLI 会话发送补充要求。instruction 与 goal 任选其一。",
        "inputSchema": _schema(
            {"runId": {"type": "string", "description": "在途任务的 runId（必填）"},
             "instruction": {"type": "string",
                             "description": ("纠偏指令（非空文本）；与 goal 任选其一，"
                                             "同时给且内容不同会报 E_BAD_INSTRUCTION")},
             "goal": {"type": "string",
                      "description": ("纠偏目标的别名（非空文本）；与 instruction 任选其一，"
                                      "同时给且内容不同会报 E_BAD_INSTRUCTION")},
             "ownerSessionId": {"type": "string", "description": _TASK_OWNER_DESC}},
            ["runId"]),
    },
    {
        "name": "guanjia_workflow",
        "description": ("异步运行显式给定的多任务计划。普通任务使用 guanjia_dispatch。"
                        "提交后把 watch_workflow.py <stateDir> 挂成宿主后台任务，完成时唤醒并读 workflow-summary.json。"),
        "inputSchema": _schema(
            {
                "ownerSessionId": {"type": "string", "description": _OWNER_DESC},
                "plan": {"type": "object",
                         "description": ("工作流计划 {original_request, plan_revision, maxParallel?, "
                                         "tasks:[{id, backend?, goal, deps, stage, outputs, "
                                         "acceptance?, allowedPaths?, projectContext?}]}，"
                                         "必含非空 tasks 数组。tasks 节点无需 backend/model——"
                                         "省略 backend 即由统一队列自动分配执行者与账号；"
                                         "仅 deepseek_web/gemini_web 显式直连网页咨询。"
                                         "maxParallel 为 1–16 的整数（默认 1 串行）；"
                                         "大于 1 时各任务须有绝对工作目录且同阶段目录不重叠，"
                                         "共享目录的修改任务自动隔离到独立 workcopies 副本")},
                "cwd": {"type": "string",
                        "description": "托管工作目录（绝对路径，须在允许根内）；宿主已提供授权工作区时自动填充"},
            },
            ["plan"]),
    },
    {
        "name": "guanjia_workflow_resume",
        "description": "按工作区和 workflowId 恢复已有工作流。",
        "inputSchema": _schema(
            {
                "cwd": {"type": "string",
                        "description": "托管工作目录（绝对路径，须在允许根内；与提交 workflow 时同一目录）；"
                                       "宿主已提供授权工作区时自动填充"},
                "workflowId": {"type": "string",
                               "description": "可选；缺省取该 cwd 索引最新一条"},
                "ownerSessionId": {"type": "string", "description": _OWNER_DESC},
            },
            []),
    },
    {
        "name": "guanjia_model_picker",
        "description": "打开本机配置面板，管理执行者授权（全局默认，勾选用于收窄）、全局默认与账号。",
        "inputSchema": _schema({"ownerSessionId": {"type": "string",
                                                   "description": _OWNER_DESC}}, []),
        "_meta": {"ui": {"resourceUri": PICKER_URI}},
    },
    {
        "name": "guanjia_picker_models",
        "description": "供配置面板读取指定执行者的模型目录，或保存其中一个原生模型。",
        "inputSchema": _schema(
            {"backend": {"type": "string", "enum": sorted(routes.BACKENDS)},
             "model": {"type": "string"}},
            ["backend"]),
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "guanjia_picker_action",
        "description": "供配置面板保存执行者授权（全局）、编辑账号、发起网页登录或修改执行者设置。",
        "inputSchema": _schema(
            {"key": {"type": "string"}, "action": {"type": "string",
              "enum": ["init", "session-access", "account", "login", "settings",
                       "manual-path", "browser-start",
                       "queue-config", "queue-overview", "clear-cooldown"]}, "args": {"type": "object"}},
            ["key", "action", "args"]),
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "guanjia_queue_config",
        "description": "仅供配置面板调用：读取或写入统一队列配置（全局最大并发与各脚手架并发/防风控）。",
        "inputSchema": _schema(
            {"patch": {"type": "object", "description": "缺省读取；提供时写入（如 {maxConcurrency} 或 {scaffolds:{...}}）"}},
            []),
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "guanjia_queue_overview",
        "description": "仅供配置面板调用：读取队列总览（各账号状态/冷却/在途与全局配置）。",
        "inputSchema": _schema({}, []),
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "guanjia_queue_clear_cooldown",
        "description": "仅供配置面板调用：解除指定账号冷却并立即复探。",
        "inputSchema": _schema(
            {"backend": {"type": "string"}, "account": {"type": "string"}},
            ["backend", "account"]),
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "guanjia_models",
        "description": "只读。列出指定执行者的模型、倍率和冷却状态。",
        "inputSchema": _schema(
            {"backend": {"type": "string", "enum": sorted(routes.BACKENDS)},
             "refresh": {"type": "boolean"}, "cacheOnly": {"type": "boolean"}}, ["backend"]),
    },
    {
        "name": "guanjia_set_selection",
        "description": "仅在用户明确要求保存时使用。将指定执行者和原生模型保存为全局默认。",
        "inputSchema": _schema(
            {"backend": {"type": "string", "enum": sorted(routes.BACKENDS)},
             "model": {"type": "string"}},
            ["backend", "model"]),
    },
    {
        "name": "guanjia_executor_settings",
        "description": "查看执行者设置和账号状态。仅按用户明确指示修改允许范围、默认模型或账号偏好。",
        "inputSchema": _schema({
            "backend": {"type": "string", "enum": sorted(routes.BACKENDS)},
            "model": {"type": "string"},
            "enabled": {"type": "boolean"},
            "access": {"type": "string", "enum": list(executor_policy.ACCESS_MODES)},
            "allowedModels": {"type": ["array", "null"], "items": {"type": "string"}},
            "modelOptions": {"type": "object", "description": "每个已选模型的思考档和上下文窗口"},
            "defaultModel": {"type": ["string", "null"]},
            "rankedModels": {"type": "boolean"},
            "useAsDefault": {"type": "boolean"},
            "preferredAccount": {"type": ["string", "null"]},
            "autoRotate": {"type": "boolean"},
            "accountScope": {"type": "string", "enum": ["global", "session", "inherit"],
                             "description": "账号偏好的保存范围：global=全局，session=本会话，inherit=跟随全局"},
            "quotaAccount": {"type": "string", "description": "仅查询此账号的上游余额"},
        }, ["backend"]),
    },
    {
        "name": "guanjia_prepare_project",
        "description": "检查目标项目规则。主对话已确认项目和工作规范时，可增量写入管家负责的段落。",
        "inputSchema": _schema({
            "backend": {"type": "string", "enum": sorted(routes.BACKENDS)},
            "cwd": {"type": "string", "description": _CWD_DESC},
            "instructions": {"type": "string"},
            "expectedSha256": {"type": "string"},
        }, ["backend"]),
    },
    {
        "name": "guanjia_probe",
        "description": "识别当前宿主环境，检查执行者及其依赖的本机安装路径。apply=true 时保存已核实的替代路径。",
        "inputSchema": _schema({"apply": {"type": "boolean"}, "backend": {"type": "string", "enum": sorted(routes.BACKENDS)}}, []),
    },
    {
        "name": "guanjia_ack",
        "description": "核对结果后确认一条管理型派工通知。重复确认幂等。",
        "inputSchema": _schema({"runId": {"type": "string"}, "eventId": {"type": "string", "description": "可选，省略时使用该 runId 对应的事件"},
                                "ownerSessionId": {"type": "string", "description": _TASK_OWNER_DESC}}, ["runId"]),
    },
    {
        "name": "guanjia_monitor",
        "description": ("手动确认已启动的监视器，或消费 watchdog 提醒；action 省略时按 status 处理，"
                        "只读查看监视状态、不写确认。"),
        "inputSchema": _schema(
            {"action": {"type": "string", "enum": ["confirm", "ack-watchdog", "status"],
                        "description": ("confirm=确认监视已建立；ack-watchdog=确认已消费 watchdog 提醒；"
                                        "status（缺省）=只读查看当前监视状态")},
             "runId": {"type": "string", "description": "runId（必填，取自派工回执）"},
             "ownerSessionId": {"type": "string", "description": _TASK_OWNER_DESC}},
            ["runId"]),
    },
    {
        "name": "guanjia_observe_lost",
        "description": "核对失联任务的进程与目录证据；证据不足时如实返回未知，不猜测成败。",
        "inputSchema": _schema(
            {"runId": {"type": "string", "description": "runId（必填，取自派工回执）"},
             "ownerSessionId": {"type": "string", "description": _TASK_OWNER_DESC},
             "quietMinutes": {"type": "integer",
                              "description": "目录静默观察窗（分钟，默认 5）：产物目录最新修改时间距今超过该值才算冻结"}},
            ["runId"]),
    },
]

_TOOL_HANDLERS = {
    "guanjia_prepare_project": _tool_prepare_project,
    "guanjia_executor_settings": _tool_executor_settings,
    "guanjia_ack": _tool_ack,
    "guanjia_probe": _tool_probe,
    "guanjia_models": _tool_models,
    "guanjia_set_selection": _tool_set_selection,
    "guanjia_model_picker": _tool_picker,
    "guanjia_picker_models": _tool_picker_models,
    "guanjia_picker_action": _tool_picker_action,
    "guanjia_queue_config": _tool_queue_config,
    "guanjia_queue_overview": _tool_queue_overview,
    "guanjia_queue_clear_cooldown": _tool_queue_clear_cooldown,
    "guanjia_status": _tool_status,
    "guanjia_dispatch": _tool_dispatch,
    "guanjia_result": _tool_result,
    "guanjia_wait": _tool_wait,
    "guanjia_children": _tool_children,
    "guanjia_events": _tool_events,
    "guanjia_stop": _tool_stop,
    "guanjia_steer": _tool_steer,
    "guanjia_workflow": _tool_workflow,
    "guanjia_workflow_resume": _tool_workflow_resume,
    "guanjia_monitor": _tool_monitor,
    "guanjia_observe_lost": _tool_observe_lost,
}


# ---------------------------------------------------------------------------
# JSON-RPC 2.0 stdio 帧
# ---------------------------------------------------------------------------

def _tools_call(params) -> dict:
    params = params if isinstance(params, dict) else {}
    name = str(params.get("name") or "")
    args = params.get("arguments")
    if not isinstance(args, dict):
        args = {}
    args = _autofill_host_context(args, name)
    try:
        handler = _TOOL_HANDLERS.get(name)
        if handler is None:
            payload = {"error": "E_UNKNOWN_TOOL", "detail": name or "(empty)",
                       "known": sorted(_TOOL_HANDLERS), "isError": True}
        else:
            payload = handler(args)
    except accounts.AccountLedgerInvalid as exc:
        payload = {"error": str(exc), "detail": "额度账本读不出来，原文件已保留未改动；请检查账号账本文件后重试", "isError": True}
    except _ToolError as exc:
        payload = {"error": exc.code, "detail": exc.detail, "isError": True}
        if exc.extra:
            payload.update(exc.extra)  # 附加证据随错误回执透出（如 recentRuns 自纠清单）
    except Exception as exc:  # 工具异常不崩：返回 isError 结构化回执
        _log("tool %s crashed: %r" % (name, exc))
  # 内部异常如实标明是管家内部错误，不把排障丢给用户；细节已落服务端日志。
        payload = {"error": "E_TOOL_EXCEPTION",
                   "detail": "管家内部错误（%s），不是你的操作问题；请重试一次，若仍出现请附服务端日志反馈。"
                             % type(exc).__name__,
                   "isError": True}
    if not isinstance(payload, dict):
        payload = {"payload": payload}
    is_error = bool(payload.pop("isError", False))
    result = {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
              "isError": is_error}
    if name in ("guanjia_model_picker", "guanjia_picker_models", "guanjia_picker_action"):
        result["structuredContent"] = payload
    return result


# 主对话可见面收窄（Module C）：执行者/模型/账号的选择已整体移交统一队列与
# README 面板，这些配置类工具不再出现在 tools/list。HANDLERS 保持完整——
# 面板 HTTP 服务与内部调用仍走同一注册表。
_HIDDEN_TOOLS = frozenset({
    "guanjia_model_picker", "guanjia_picker_models", "guanjia_picker_action",
    "guanjia_executor_settings", "guanjia_probe", "guanjia_models",
    "guanjia_set_selection",
    # 嵌入面板队列工具（M8）：只供 model_picker.html 嵌入模式 tools/call
    # 调用，不进主对话 tools/list。
    "guanjia_queue_config", "guanjia_queue_overview", "guanjia_queue_clear_cooldown",
})


def _tools_for_host():
    tools = [tool for tool in TOOLS if tool["name"] not in _HIDDEN_TOOLS]
    if runtime_config.host_id() != "antigravity":
        return tools
    visible = {"guanjia_dispatch", "guanjia_result", "guanjia_wait", "guanjia_events",
               "guanjia_ack", "guanjia_stop", "guanjia_workflow"}
    fields = {"goal", "cwd", "backend", "access",
              "ownerSessionId", "continueFrom", "expectedArtifacts", "acceptance"}
    result = []
    for tool in tools:
        name = tool["name"]
        if name not in visible:
            continue
        if name == "guanjia_dispatch":
            schema = tool["inputSchema"]
            properties = {key: value for key, value in schema["properties"].items() if key in fields}
            properties["backend"] = {"type": "string",
                                     "description": "可选直连旁路：留空即走统一队列自动分配；仅当显式点名网页咨询时传 deepseek_web 或 gemini_web"}
            tool = {**tool, "description": "委托任务给统一队列，立即返回 runId；无需选择执行者/模型/账号。",
                    "inputSchema": {**schema, "properties": properties}}
        result.append(tool)
    return result


def _handle(req: dict):
    if "id" not in req:  # notification：一律无响应
        return None
    rid = req.get("id")
    method = str(req.get("method") or "")
    params = req.get("params")
    if method == "initialize":
        runtime_config.observe_client(params.get("clientInfo") if isinstance(params, dict) else None)
        client_v = params.get("protocolVersion") if isinstance(params, dict) else None
        return _resp(rid, {
            "protocolVersion": (client_v if isinstance(client_v, str) and client_v
                                else PROTOCOL_VERSION),
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": dict(SERVER_INFO),
        })
    if method == "ping":
        return _resp(rid, {})
    if method == "resources/list":
        return _resp(rid, {"resources": [{"uri": PICKER_URI, "name": "管家配置面板",
                                          "mimeType": PICKER_MIME}]})
    if method == "resources/read":
        if not isinstance(params, dict) or params.get("uri") != PICKER_URI:
            return _resp(rid, error={"code": -32602, "message": "Unknown resource"})
        text = PICKER_PAGE.read_text(encoding="utf-8-sig").replace(
            '"__GUANJIA_APP_VERSION__"', json.dumps(SERVER_INFO["version"]))
        return _resp(rid, {"contents": [{"uri": PICKER_URI, "mimeType": PICKER_MIME, "text": text}]})
    if method == "tools/list":
        return _resp(rid, {"tools": _tools_for_host()})
    if method == "tools/call":
        return _resp(rid, _tools_call(params))
    return _resp(rid, None, {"code": -32601, "message": "Method not found", "data": method})


def _start_fixed_panel():
    """MCP 启动即拉起固定端口 Web 配置台（默认 http://127.0.0.1:18765/，
    GUANJIA_PICKER_PORT 可覆盖；README 入口）。

    固定端口已被一个健康的管家面板占用 → 复用（attach_or_create 返回代理，
    close() 为 no-op，不 crash 本服务）；被无关进程占用 → 如实上报日志，
    MCP 服务照常运行（面板可用 python -m butler_lib.picker_http 独立拉起）。
    面板动作与 MCP 工具共用 picker_actions(None)（机器全局语义）。"""
    from butler_lib import picker_http
    try:
        # 端口不传固定值：attach_or_create 内部走 picker_http._panel_port
        # （显式入参 > GUANJIA_PICKER_PORT > 固定 18765），环境变量覆盖才能生效；
        # 传死 PANEL_PORT 常量会把环境变量短路（缺陷 M7）。
        picker, reused = picker_http.LocalPicker.attach_or_create(
            PICKER_PAGE, picker_actions(None))
    except (OSError, RuntimeError, ValueError) as exc:
        _log("panel startup failed:", type(exc).__name__, exc)
        return None
    _local_pickers[_connection_scope] = picker
    _log("panel at %s%s" % (picker.url, "（复用既有实例）" if reused else ""))
    return picker.url


def main() -> int:
    _log("started base=%s runs=%s pid=%s" % (BASE_DIR, _runs_root(), os.getpid()))
    try:
        try:
            setup_probe.run(apply=True)
        except OSError as exc:
            _log("installation probe:", type(exc).__name__)
        _start_fixed_panel()
        return serve(_handle, _log)
    finally:
        for picker in _local_pickers.values():
            picker.close()
        _local_pickers.clear()


if __name__ == "__main__":
    sys.exit(main())
