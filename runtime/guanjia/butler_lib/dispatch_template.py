"""Render a delegation with only the context and checks the caller supplied."""
from __future__ import annotations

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


def _acceptance_line(check: dict) -> str:
    kind = check["type"]
    if kind == "file_contains":
        return f"{check['path']} 须包含 {check.get('value', '')!r}"
    if kind == "file_not_empty":
        return f"{check['path']} 须存在且非空"
    if kind == "reply_non_empty":
        return "完整原生回复须非空"
    if kind == "reply_contains":
        return f"完整原生回复须包含 {check.get('value', '')!r}"
    return f"脚本须通过：{check['cmd']}"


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
        lines.append("这是只读任务，请勿修改文件。")
    if original := order.get("originalCwd"):
        lines.append(f"原项目目录 {original} 仅用于定位。原目录中的路径请换算至上述副本，勿修改原项目、提交至其分支或推送。")
    if rules := order.get("projectInstructionsFile"):
        lines.append(f"读取并遵守项目规则：{rules}")
    if context := order.get("projectContext"):
        lines.append(f"背景资料（仅供参考，任务以下方目标为准）：\n{context}\n背景结束。")
    if attachments := order.get("attachments"):
        lines.append("随单附带文件（完整路径清单，请一并查看；同时可按需查阅工作目录内其他相关文件）：")
        lines.extend(f"- {p}" for p in attachments)
    if not (order.get("managedSession") and order.get("expectedReply")):
        lines.append("不要吝啬思考，自主选择最佳实现方式；只围绕下方目标推进。")
    lines.append(f"任务目标：\n{goal}")

    extra = order.get("allowedPaths") or []
    lines.append("修改限于工作目录及以下路径：" + "、".join(extra) if extra else "修改限于工作目录。")

    if artifacts := order.get("expectedArtifacts"):
        lines.extend(["预期产物：", *_artifact_lines(artifacts)])
      # 不在模板里说教"先写 3 分钟骨架再逐节填充"：普通写码任务会被教成写一半
      # 空壳就停，且每单烧一笔固定 token；中断可恢复由产物验收与续聊机制兜底，
      # 不靠模板说教。
    if checks := order.get("acceptance"):
        lines.extend(["验收条件：", *(f"- {_acceptance_line(check)}" for check in checks)])

    if order.get("managedSession") and order.get("expectedReply"):
        lines.append("最终只回复任务要求的内容；验收按全文精确比对，不要附加标题、解释或前后缀。")
    else:
        lines.append("在会话中直接回复核心改动点与结果。")

    if order.get("reportChildren") and (path := order.get("childReportsFile")):
        lines.append(
            f"如有子任务，逐行写入 {path}，每行一个 JSON 对象，含 childTaskId、"
            f"parentRunId（{order['runId']}）、status（completed/failed）和 summary。"
            "经管家派工的子任务填写其 runId；原生子代理填写 kind=native、nativeChildSessionId、nativeToolCallId。"
        )
    return "\n".join(lines)
