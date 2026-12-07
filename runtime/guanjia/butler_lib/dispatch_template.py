"""Render a delegation with only the context and checks the caller supplied."""
from __future__ import annotations

from .acceptance import RULES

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


def render_dispatch_prompt(order: dict) -> str | None:
    if not isinstance(order, dict):
        return None
    goal = order.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        return None

    lines = []
    if cwd := order.get("cwd"):
        lines.append(f"工作目录：{cwd}")
    if order.get("readOnly") is True:
        lines.append("只读任务，勿修改文件。")
    if original := order.get("originalCwd"):
        lines.append(f"原项目 {original} 仅作路径参照；所有改动在当前工作目录内进行，勿修改原项目或提交推送。")
    if rules := order.get("projectInstructionsFile"):
        lines.append(f"读取并遵守项目规则：{rules}")
    if context := order.get("projectContext"):
        lines.append(f"背景资料（仅供参考）：\n{context}\n背景结束。")
    if attachments := order.get("attachments"):
        lines.append("随单附带文件：")
        lines.extend(f"- {p}" for p in attachments)
    if not (order.get("managedSession") and order.get("expectedReply")):
        lines.append("围绕下方目标推进，自主选择实现方式。")
    lines.append(f"任务目标：\n{goal}")

    extra = order.get("allowedPaths") or []
    lines.append("修改限于工作目录及以下路径：" + "、".join(extra) if extra else "修改限于工作目录。")

    if artifacts := order.get("expectedArtifacts"):
        lines.extend(["预期产物：", *_artifact_lines(artifacts)])
    if checks := order.get("acceptance"):
        lines.extend(["验收条件：", *(f"- {RULES[check["type"]].describe(check)}" for check in checks)])

    if order.get("managedSession") and order.get("expectedReply"):
        lines.append("只回复要求的内容，勿附标题、解释或前后缀（按全文精确验收）。")
    else:
        lines.append("在会话中直接回复核心改动点与结果。")

    if order.get("reportChildren") and (path := order.get("childReportsFile")):
        lines.append(
            f"如有子任务，逐行写入 {path}，每行一个 JSON 对象，含 childTaskId、"
            f"parentRunId（{order['runId']}）、status（completed/failed）和 summary。"
            "经管家派工的子任务填写其 runId；原生子代理填写 kind=native、nativeChildSessionId、nativeToolCallId。"
        )
    return "\n".join(lines)
