"""Single-pass dispatch prompt renderer across CLI, workcopy, web, resume, and handoff."""
from __future__ import annotations

from .acceptance import RULES

_WRITE_L1 = (
    "按任务目标推进，不要在仓库内遗留临时脚本、调试产物或未跟踪文件（含子任务）。"
    "最终回复只保留客观事实 ≤ 20 行：改动文件清单、最后一次修改后实跑的校验命令及关键真实输出；"
    "未完成或失败时直报阻塞原因。"
)
_READONLY_L1 = "只读任务，严禁修改任何文件或遗留临时产物。"
_WORKCOPY_RESET_NOTICE = "注意：工作区已重置/同步最新基线（上轮未合回改动见 task.diff）。"
_HANDOFF_NOTICE = "原会话异常/失效，由你新开会话接力。请先核查当前工作区变更再继续，勿推倒重来。"


def _artifact_lines(artifacts: list) -> list[str]:
    lines = []
    for item in artifacts:
        fields = [item["path"]]
        contains = item.get("contains")
        if contains is None:
            contains = item.get("mustContain")
        if contains is not None:
            fields.append(f"须包含 {contains!r}")
        if item.get("minBytes"):
            fields.append(f"至少 {item['minBytes']} 字节")
        lines.append("- " + "，".join(fields))
    return lines


def _is_reply_only(order: dict, reply_only: bool | None) -> bool:
    if reply_only is not None:
        return bool(reply_only)
    from .backends import REGISTRY, backend_name

    bname = backend_name(order.get("backend") or order.get("pinnedBackend"))
    return bool(bname and REGISTRY[bname].reply_only)


def _l1_header(order: dict) -> str:
    if order.get("readOnly") is True:
        return _READONLY_L1
    lines = [_WRITE_L1]
    if original := order.get("originalCwd"):
        lines.append(f"当前目录为 {original} 的隔离副本，改动仅限此目录，勿改原项目、勿 push。")
    return "\n".join(lines)


def _extras_blocks(order: dict, *, include_context: bool) -> list[str]:
    blocks: list[str] = []
    if include_context:
        context = order.get("projectContext")
        if isinstance(context, str) and context.strip():
            blocks.append(f"背景资料：\n{context.strip()}")
    if extra := order.get("allowedPaths") or []:
        blocks.append("额外可写路径：" + "、".join(extra))
    if attachments := order.get("attachments"):
        blocks.append("\n".join(["随单附带文件：", *(f"- {p}" for p in attachments)]))
    if artifacts := order.get("expectedArtifacts"):
        blocks.append("\n".join(["预期产物：", *_artifact_lines(artifacts)]))
    checks = [
        check for check in (order.get("acceptance") or [])
        if isinstance(check, dict) and check.get("type") != "reply_non_empty"
    ]
    if checks:
        blocks.append("\n".join(["验收条件：", *(f"- {RULES[check['type']].describe(check)}" for check in checks)]))
    if order.get("managedSession") and order.get("expectedReply"):
        blocks.append("只回复要求的内容，勿附标题、解释或前后缀（按全文精确验收）。")
    if order.get("reportChildren") and (path := order.get("childReportsFile")):
        blocks.append(
            f"如有子任务，逐行写入 {path}，每行一个 JSON 对象，含 childTaskId、"
            f"parentRunId（{order['runId']}）、status（completed/failed）和 summary。"
            "经管家派工的子任务填写其 runId；原生子代理填写 kind=native、nativeChildSessionId、nativeToolCallId。"
        )
    return blocks


def render_dispatch_prompt(order: dict, *, reply_only: bool | None = None) -> str | None:
    if not isinstance(order, dict):
        return None
    goal = order.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        return None

    if _is_reply_only(order, reply_only):
        is_web_resume = bool(order.get("conversationId") or order.get("nativeSessionId"))
        if is_web_resume:
            return goal
        context = order.get("projectContext")
        if isinstance(context, str) and context.strip():
            return f"{goal.rstrip()}\n\n【项目上下文】\n{context.strip()}"
        return goal

    is_handoff = bool(order.get("sessionHandoff"))
    is_resume = bool(not is_handoff and (order.get("continueFrom") or order.get("nativeSessionId")))

    if is_resume:
        goal_block = (
            f"{_WORKCOPY_RESET_NOTICE}\n{goal}"
            if order.get("workcopyBaselineChanged") and order.get("originalCwd")
            else goal
        )
        return "\n\n".join([goal_block, *_extras_blocks(order, include_context=False)])

    if is_handoff:
        sections = [_l1_header(order)]
        original_goal = order.get("originalGoal")
        if isinstance(original_goal, str) and original_goal.strip():
            sections.append(original_goal.strip())
        sections.extend([_HANDOFF_NOTICE, goal, *_extras_blocks(order, include_context=True)])
        return "\n\n".join(sections)

    return "\n\n".join([_l1_header(order), goal, *_extras_blocks(order, include_context=True)])
