# -*- coding: utf-8 -*-
"""Single source of truth for MCP initialize instructions, guide resources, and workflow prompts."""
from __future__ import annotations

import os
from collections.abc import Iterable

from butler_lib.dispatch_contract import DIRECT_WEB_BACKENDS as _WEB_DIRECT_BACKENDS

STRATEGY_URI = "guanjia://guide/strategy"
TOOLS_URI = "guanjia://guide/tools"

_NO_MUTATION_RULE = "1. 不得改动任何文件，也不得在仓库内遗留临时脚本或未跟踪产物（含子任务）。"

_RESOURCE_SPECS = (
    (STRATEGY_URI, "管家派工策略", "中大型任务的拆分、派发、监控与真实代码验收准则"),
    (TOOLS_URI, "管家工具速查", "公开 MCP 工具清单与运行态可用执行者"),
)

_PROMPT_SPECS = (
    {
        "name": "guanjia_delegate",
        "description": "按管家策略拆分、派发并验收指定任务目标",
        "arguments": [
            {"name": "goal", "description": "要推进或派发的任务目标", "required": True},
            {"name": "cwd", "description": "目标工作目录（绝对路径，可选）", "required": False},
        ],
    },
    {
        "name": "guanjia_investigate",
        "description": "派发只读源码调研或 Bug 定位任务，返回带文件行号的结论与调用链",
        "arguments": [
            {"name": "goal", "description": "要调研的问题或待定位的 Bug 目标", "required": True},
            {"name": "cwd", "description": "目标工作目录（绝对路径，可选）", "required": False},
        ],
    },
    {
        "name": "guanjia_review",
        "description": "派发独立只读代码审查任务，核查改动边界与异常路径",
        "arguments": [
            {"name": "goal", "description": "原始需求或待审查目标", "required": True},
            {"name": "changed_files", "description": "改动文件清单（可选）", "required": False},
            {"name": "cwd", "description": "目标工作目录（绝对路径，可选）", "required": False},
        ],
    },
)

_PROMPTS_BY_NAME = {item["name"]: item for item in _PROMPT_SPECS}

_INITIALIZE_INSTRUCTIONS = "\n".join(
    (
        "管家（Guanjia）本地多执行者调度约定：",
        "1. 派前调用 `guanjia_status` 查空闲槽位与可用执行者；无可用账号时调 `guanjia_panel` 配置。通常省略 `backend` 由队列自动分配。",
        "2. 独立任务用 `guanjia_dispatch`，有先后依赖用 `guanjia_workflow`；派发后挂起回执中的 `completionMonitor`，按完成顺序用 `guanjia_result` 验收。",
        "3. 停滞或重派前先 `guanjia_stop` 确认已停止；验收以 `git diff`、按需抽查源码与真实测试输出为准（大改动交 `guanjia_review`），不凭回复自述判定。",
        f"完整策略与工具清单见 `{STRATEGY_URI}`、`{TOOLS_URI}`，或调用模板 `guanjia_delegate` / `guanjia_investigate` / `guanjia_review`。",
    )
)

_STRATEGY_GUIDE = "\n".join(
    (
        "# 管家策略",
        "",
        "主队上下文是最高优先级稀缺资源，任何冗余输出与无效读取均视为违规。"
        "派发后必须挂 completionMonitor 等通知，严禁高频 `guanjia_result` 轮询。",
        "",
        "## 1. 需求对齐与拆分",
        "- 能通过读代码确认的事实不提问；存在边界歧义时，用通俗推荐选项一次问清。",
        "- 极小改动直接处理；大范围读改与并行任务派发执行，主对话聚焦目标推进与核验。",
        "",
        "## 2. 质量与收口",
        "- 主队只读回执摘要与产物路径拍板；需要细节时按 `replyFile`/产物路径单独取，绝不把大源码、大日志吞进上下文。",
        "- 只读调研或定位 Bug 时使用 `guanjia_investigate`；大范围或高风险改动后使用 `guanjia_review` 做独立审查（仅传原始需求与改动文件清单）。",
        "- 向用户汇报结论与变更事实，避免裸露内部状态码。",
    )
)


def is_worker_role() -> bool:
    return os.environ.get("GUANJIA_HOOK_ROLE", "").strip().casefold() == "worker"


def initialize_instructions(*, worker_role: bool = False) -> str | None:
    return None if worker_role else _INITIALIZE_INSTRUCTIONS


def is_guide_uri(uri: str) -> bool:
    return uri in (STRATEGY_URI, TOOLS_URI)


def list_resources(*, worker_role: bool = False) -> list[dict]:
    if worker_role:
        return []
    return [
        {
            "uri": uri,
            "name": name,
            "description": description,
            "mimeType": "text/markdown",
        }
        for uri, name, description in _RESOURCE_SPECS
    ]


def render_strategy_guide() -> str:
    return _STRATEGY_GUIDE


def render_tools_guide(
    tools: Iterable[dict],
    *,
    dispatchable_backends: Iterable[str] | None = None,
    panel_url: str | None = None,
) -> str:
    tool_list = list(tools)
    ready = list(dispatchable_backends) if dispatchable_backends is not None else None
    lines = [
        f"# 管家工具速查（共 {len(tool_list)} 个公开工具）",
        "",
        "## 1. 公开工具清单（与当前 MCP Schema 同步）",
    ]
    for tool in tool_list:
        lines.append(f"- `{tool['name']}`：{tool.get('description', '').strip()}")

    lines.extend(
        [
            "",
            "## 2. 当前运行态提示",
        ]
    )
    if panel_url:
        lines.append(f"- 本机配置面板：`{panel_url}`（可通过 `guanjia_panel` 自动打开）。")
    if ready is None:
        lines.append("- 执行者就绪态请以 `guanjia_status` 返回的 `dispatchableBackends` 为准。")
    elif ready:
        lines.append(f"- 当前可直接派工执行者：{', '.join(f'`{name}`' for name in ready)}。")
        web_ready = [name for name in _WEB_DIRECT_BACKENDS if name in ready]
        if web_ready:
            lines.append(f"- 网页直连当前可用：{', '.join(f'`{name}`' for name in web_ready)}（可显式传 `backend`）。")
        else:
            lines.append("- 网页直连（`deepseek_web` / `gemini_web`）当前未就绪，无需指定网页后端。")
    else:
        lines.append("- 当前暂无可直接派工的执行者，请先调用 `guanjia_panel` 登录账号或检查 CLI / 调试浏览器状态。")

    return "\n".join(lines)


def read_resource(
    uri: str,
    *,
    worker_role: bool = False,
    tools: Iterable[dict] = (),
    dispatchable_backends: Iterable[str] | None = None,
    panel_url: str | None = None,
) -> dict | None:
    if worker_role:
        return None
    if uri == STRATEGY_URI:
        return {"uri": STRATEGY_URI, "mimeType": "text/markdown", "text": render_strategy_guide()}
    if uri == TOOLS_URI:
        return {
            "uri": TOOLS_URI,
            "mimeType": "text/markdown",
            "text": render_tools_guide(tools, dispatchable_backends=dispatchable_backends, panel_url=panel_url),
        }
    return None


def list_prompts(*, worker_role: bool = False) -> list[dict]:
    if worker_role:
        return []
    return [
        {
            "name": spec["name"],
            "description": spec["description"],
            "arguments": [dict(arg) for arg in spec["arguments"]],
        }
        for spec in _PROMPT_SPECS
    ]


def _require_arg(arguments: dict, key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"缺少必填参数 {key}")
    return value.strip()


def get_prompt(name: str, arguments: dict | None = None, *, worker_role: bool = False) -> dict:
    if worker_role:
        raise ValueError("worker 子进程禁止读取管家工作流模板")
    spec = _PROMPTS_BY_NAME.get(name)
    if spec is None:
        raise ValueError(f"未知的 prompt: {name or '(empty)'}")
    args = arguments if isinstance(arguments, dict) else {}
    goal = _require_arg(args, "goal")
    cwd = args.get("cwd")
    cwd_line = f"工作目录：{cwd.strip()}" if isinstance(cwd, str) and cwd.strip() else "工作目录：使用当前项目绝对路径"

    if name == "guanjia_delegate":
        text = "\n".join(
            (
                "请按管家（Guanjia）派工策略推进以下目标：",
                cwd_line,
                f"任务目标：{goal}",
            )
        )
    elif name == "guanjia_investigate":
        parts = [
            _NO_MUTATION_RULE,
            "2. 直接基于真实源码回答目标问题，只输出客观事实：",
            "   - 独占一行的结论与根因（先说结论）。",
            "   - 关键调用链与证据（必须带 `文件:行号`）。",
            "   - 发现的关联边界或不确定点（没有就不写）。",
            "",
            goal,
        ]
        if isinstance(cwd, str) and cwd.strip():
            parts.append(f"工作目录：{cwd.strip()}")
        text = "\n".join(parts)
    else:
        changed = args.get("changed_files")
        parts = [
            _NO_MUTATION_RULE,
            "2. 重点核查边界漏洞、异常路径与逻辑缺陷，寻找可复现的反例；仅将真实缺陷列为阻塞项，避免主观或非阻塞建议。",
            "3. 最终报告必须以独占一行的 `VERDICT: PASS` 或 `VERDICT: FIX_REQUIRED` 开头：",
            "   - 若为 `VERDICT: PASS`：后面只写实跑的校验命令及结果，其他不写。",
            "   - 若为 `VERDICT: FIX_REQUIRED`：后面只用编号列表逐条列出阻塞项（每条必须包含 `文件:行号`、可直接执行的最小复现命令或代码片段、碰到的是什么经典问题的变体以及有什么解法）及实跑的校验结果。",
            "",
            goal,
        ]
        if isinstance(changed, str) and changed.strip():
            parts.append(f"改动文件清单：{changed.strip()}")
        if isinstance(cwd, str) and cwd.strip():
            parts.append(f"工作目录：{cwd.strip()}")
        text = "\n".join(parts)
    return {
        "description": spec["description"],
        "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
    }


def probe_summary(tools: Iterable[dict], *, worker_role: bool = False) -> dict:
    instructions = initialize_instructions(worker_role=worker_role)
    exposed_tools = [] if worker_role else [tool["name"] for tool in tools]
    return {
        "workerRole": worker_role,
        "instructionsEnabled": instructions is not None,
        "instructionsChars": len(instructions) if instructions else 0,
        "tools": exposed_tools,
        "resources": [item["uri"] for item in list_resources(worker_role=worker_role)],
        "prompts": [item["name"] for item in list_prompts(worker_role=worker_role)],
    }
