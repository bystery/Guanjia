# -*- coding: utf-8 -*-
"""Result status classification, web reconciliation, and slim response projection."""
from __future__ import annotations

import re
import time
from pathlib import Path

from butler_lib import readiness as executor_readiness

from butler_lib import (
    managed_cli,
    parent_chain,
    recovery,
    run_outcome,
)
from butler_lib import runs_store
from butler_lib.secrets import tail_text
from butler_lib.backends import REGISTRY, backend_name

from butler_lib.storage import NATIVE_REPLY_FILENAME, read_native_reply_preview

PARTIAL_PREVIEW_CHARS = 2000
REPLY_PREVIEW_CHARS = 8000
REPLY_PREVIEW_CHARS_ENV = "GUANJIA_REPLY_PREVIEW_CHARS"
SILENCE_WORDING_SECONDS = 60
PARTIAL_REPLY_ACTION = "已有过程文本，核对已有产物，勿整单重派。"
_PENDING_ACTION = "查询同一 runId 或等待完成通知，勿重派。"

_FAILURE_ACTIONS = {
    "E_QUOTA_EXHAUSTED": ("额度已耗尽", "等待额度恢复、换用其他已授权执行者，或打开管家设置刷新额度后重派"),
    "E_RATE_LIMITED": ("触发限流", "稍后重试，或降低并发 / 换用其他已授权执行者"),
    "E_BACKEND_UNAVAILABLE": ("执行者不可用", "安装并登录该执行者，或换用其他已授权执行者"),
    "E_SESSION_ACCESS_REQUIRED": ("当前对话尚未获准使用执行者", "打开管家设置勾选允许的执行者"),
    "E_SESSION_EXECUTOR_NOT_ALLOWED": ("当前对话未获准使用该执行者", "打开管家设置调整授权，或换用已授权执行者"),
    "E_CWD_OUTSIDE_ALLOWED_ROOTS": ("工作目录超出已授权范围", "改用已授权工作区内的目录"),
    "E_PROMPT_TRANSPORT_LIMIT": ("Prompt 超出命令行长度上限", "改用支持文件输入的执行者"),
    "E_ATTACHMENT_UNSUPPORTED": ("该站点不支持附件上传", "换用支持附件的站点或 CLI 执行者"),
    "E_ATTACHMENT_INLINE_LIMIT": ("附件超出网页内联限额", "合并或精简材料后重派"),
    "E_ATTACHMENT_DROPPED": ("站点未接收附件", "确认文件类型后重试，或改用 CLI 执行者"),
    "E_BROWSER_TIMEOUT": ("页面加载超时", "重试一次；持续失败请重启专用浏览器"),
    "E_BROWSER_SESSION_CLOSED": ("浏览器会话已断开", "从管家设置重启专用浏览器后重试"),
    "E_SITE_BUSY": ("站点正处理另一轮任务", "稍后重试"),
    "E_CONVERSATION_BUSY": ("同一会话已有派工正在执行", "等待该轮结束后重试"),
    "E_SESSION_SETUP_TIMEOUT": ("会话建立超时", "稍后重试；高并发时可降低并发或分批派工"),
    "E_BROWSER_BLOCKED": ("页面阻挡：未登录/弹窗/验证/页面未就绪", "在浏览器完成登录或处理弹窗后重试"),
    "E_ACCEPTANCE_FAILED": ("执行已完成，验收未通过", "核对验收错误与已有产物，修正未通过项"),
    "E_WORKCOPY_CONFLICT": ("代码集成遇到冲突", "查看 workspace 下的双方补丁和 conflictDiffFile 后处理"),
    "E_SITE_FAILED": ("站点报告本轮失败", "重试一次；持续失败请查看运行日志或换用其他执行者"),
    "E_DELIVERY_UNCERTAIN": ("已发送，结果待本地证实", "继续查询同一 runId 对账，勿重派"),
    "E_EVIDENCE_INTEGRITY": ("回复证据校验失败", "重试一次；持续出现请查看运行日志"),
    "E_RUN_STALLED": ("任务长时间无响应，已按失联收口", "核对同一 runId 的投递证据"),
    "E_RUNNER_IDLE_TIMEOUT": ("本地看门狗空闲超时，执行进程已中止", "核对 task.diff 与已有部分回复后决定是否重新派工"),
    "E_RUNNER_TIMEOUT": ("超出绝对运行上限，执行进程已中止", "核对 task.diff 与已有部分回复后决定是否重新派工"),
}
_INTERNAL_CODES = {
    "E_INTERNAL",
    "E_TOOL_EXCEPTION",
    "E_BROWSER_INTERNAL",
    "E_RUNNER_EXCEPTION",
    "E_RUNNER_BAD_CHAIN",
}


from .mcp_context import McpContext, owner_mismatch as check_owner_mismatch, require, resolve_run_id


def _partial_reply_fields(run_dir: Path) -> dict:
    text, read_error = read_native_reply_preview(run_dir)
    return _preview_fields(Path(run_dir) / NATIVE_REPLY_FILENAME, text, read_error)


def _preview_fields(path: Path, text: str, read_error: dict | None) -> dict:
    out = {"partialReplyReadError": read_error} if read_error is not None else {}
    stripped = text.strip()
    chars = len(stripped)
    if chars <= 0:
        return out
    try:
        age = int(max(0.0, time.time() - path.stat().st_mtime))
    except OSError:
        age = None
    preview = stripped[:PARTIAL_PREVIEW_CHARS]
    out.update({
        "partialReply": True,
        "partialReplyChars": chars,
        "partialReplyPreview": preview + ("…" if chars > PARTIAL_PREVIEW_CHARS else ""),
        "partialReplyTruncated": chars > PARTIAL_PREVIEW_CHARS,
        "partialReplyFile": str(path),
    })
    if age is not None:
        out["partialReplyAgeSeconds"] = age
    return out


def _failure_view(code, native_error) -> tuple[str, str]:
    code = str(code or "")
    if code in _FAILURE_ACTIONS:
        return _FAILURE_ACTIONS[code]
    if code in _INTERNAL_CODES:
        return ("执行器内部异常", "重试一次；若仍失败，请查看 run 目录日志并切换其他已授权执行者")
    text = native_error if isinstance(native_error, str) and native_error.strip() else code
    text = str(text or "").strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    last = lines[-1] if lines else ""
    if not last or last.startswith(("Traceback ", 'File "')):
        reason = "执行未通过验收"
    else:
        cleaned = re.sub(r";\s*full stderr log:.*$", "", last).strip() or last
        reason = tail_text(cleaned, 120)
    return (reason, "重试一次；若仍失败，切换其他已授权执行者重派")


def _headline(status: str, summary: dict, chain: dict | None, obs: dict | None = None) -> str:
    backend = summary.get("backend") or "执行者"
    report = (chain or {}).get("one_line_report")
    if status == "ok":
        return report or f"{backend} 已完成任务。"
    if status == "cancelled":
        return f"{backend} 的任务已取消。"
    if status == "observation_unknown":
        bname = backend_name(summary.get("backend"))
        is_web = bool(bname and REGISTRY[bname].reply_only)
        if summary.get("error") == recovery.E_CANCEL_UNCONFIRMED:
            return f"已请求停止 {backend}，但退出前未写回执，请核实后决定是否重派。"
        age = (obs or {}).get("nativeTurnAgeSeconds")
        if isinstance(age, (int, float)) and age > SILENCE_WORDING_SECONDS:
            text = f"{backend} 已 {age} 秒无进展，可能已中断"
            if (obs or {}).get("artifactsPresent"):
                text += "；已有产物落盘，可验收或补跑"
            return text + ("。请查询同一 runId 核实，勿重派。" if is_web else "。请核对工作区与日志后决定是否重派。")
        if is_web:
            return f"{backend} 网页端终态未确认，请继续查询同一 runId 等待对账，勿重派。"
        return f"{backend} 派工进程已退出且无后台补证，请核对工作区改动与日志后决定是否重派。"
    if status == "failed":
        reason, action = _failure_view(summary.get("error"), (chain or {}).get("error"))
        return f"{backend} 未完成：{reason}。下一步：{action}"
    return report or f"{backend}：{status}"


def _pending_headline(status: str, backend, obs: dict | None) -> str:
    backend = backend or "执行者"
    if status == "queued":
        return f"{backend} 已接单，等待执行。"
    if status == "running":
        return f"{backend} 正在执行。"
    if status == "cancel_requested":
        return f"{backend} 已收到停止请求，等待取消回执。"
    if status == "cancel_requested_alive":
        return f"{backend} 停止请求已超时，进程仍在运行或状态待确认。"
    return _headline(status, {"backend": backend}, None, obs)


def _with_owner(out: dict, order: dict, owner_mismatch) -> dict:
    if order.get("ownerSessionId"):
        out["ownerSessionId"] = order["ownerSessionId"]
    if owner_mismatch:
        out["ownerMismatch"] = owner_mismatch
    return out


def result_payload(ctx: McpContext, args: dict, *, auto_ack: bool = False) -> dict:
    raw = require(args, "runId")
    root = ctx.runs_root()
    run_id, order, bad = resolve_run_id(root, raw)
    if bad is not None:
        return bad
    return result_for_run(ctx, args, root, run_id, order, auto_ack=auto_ack)


def result_for_run(
    ctx: McpContext, args: dict, root: Path, run_id: str, order: dict | None, *, auto_ack: bool = False,
) -> dict:
    row = runs_store.get(run_id)
    if row is None:
        return {"runId": run_id, "error": "E_RUN_NOT_FOUND", "found": False, "isError": True}
    order = order or runs_store.order_of(row)
    run_dir = runs_store.directory(row)
    owner_mismatch = check_owner_mismatch(order, args)
    scope = ctx.session_scope(args)
    receipt = runs_store.decode(row["receipt_json"])
    chain = runs_store.result_of(row)
    runner_state = row["state"]
    if chain is None:
        obs = runs_store.observation(row)
        cancel_info = ({"requestedAt": row["cancel_requested_at"], "source": "guanjia_stop"}
                       if row["cancel_state"] else None)
        status = runner_state
        if cancel_info:
            status = ("cancel_requested" if time.time() - row["cancel_requested_at"] < recovery.CANCEL_GRACE_SECONDS
                      else "cancel_requested_alive")
        partial = _partial_reply_fields(run_dir)
        if partial.get("partialReply"):
            pending_action = PARTIAL_REPLY_ACTION
        elif status == "cancel_requested":
            pending_action = "停止请求已收到；继续查询同一 runId，勿重派。"
        elif status == "cancel_requested_alive":
            pending_action = "停止请求已超时，进程仍在运行或状态待确认；请继续查询同一 runId。"
        else:
            pending_action = obs.get("guidance") or _PENDING_ACTION
        progress = runs_store.decode(row["progress_json"]) or {}
        position = progress.get("queuePosition") if status == "queued" else None
        out = _with_owner(
            {
                "runId": run_id,
                "found": True,
                "status": status,
                "summary": {"backend": order.get("backend"), "dispatchState": None, "accepted": None, "verified": None},
                "observation": obs,
                "headline": _pending_headline(status, (row["backend"] or order.get("backend")), obs),
                "userAction": pending_action,
                **partial,
                **({"queuePosition": position} if position is not None else {}),
                **({"cancelRequest": cancel_info} if cancel_info else {}),
            },
            order,
            owner_mismatch,
        )
    else:
        completion = chain
        native = receipt or {}
        error = completion.get("error")
        view = run_outcome.project_result(native, completion, order)
        state = view["status"]
        status = {"completed": "ok", "unknown": "observation_unknown", "not_sent": "failed"}.get(state, state)
        dialogs = native.get("dialogHandling")
        artifact_status = view["facts"]["artifact"]["status"]
        verified = {"passed": True, "failed": False}.get(artifact_status)
        out = _with_owner(
            {
                "runId": run_id,
                "found": True,
                "status": status,
                "summary": {
                    "ok": native.get("ok"),
                    "accepted": view["accepted"],
                    "error": None if view["accepted"] else (error or native.get("error_code") or native.get("error")),
                    "elapsed_ms": native.get("elapsed_ms"),
                    "backend": native.get("backend") or order.get("backend") or order.get("pinnedBackend"),
                    "dialog_handling_steps": len(dialogs) if isinstance(dialogs, list) else None,
                    "dispatchState": view["dispatchState"] if native else None,
                    "verified": verified,
                },
                "receipt": receipt,
                "chain_result": chain,
            },
            order,
            owner_mismatch,
        )
        out.update(facts=view["facts"], configCompliant=view["configCompliant"])
        if completion.get("workspace"):
            out["workspace"] = completion["workspace"]
        reply = view["reply"]
        out["reply"] = reply
        if reply:
            reply_file = _resolve_reply_file(run_dir, reply)
            if reply_file:
                out["replyFile"] = reply_file
        out["artifacts"] = view["artifacts"]
        uncertain = bool(native.get("deliveryUncertain") or completion.get("deliveryUncertain"))
        if uncertain:
            out["deliveryUncertain"] = True
        warnings = native.get("warnings") or completion.get("warnings")
        if isinstance(warnings, list) and warnings:
            out["warnings"] = warnings
        if native.get("failureContext"):
            out["failureContext"] = native["failureContext"]
        if status == "failed":
            out["reason"], _ = _failure_view(out["summary"].get("error"), error)
        out["headline"] = _headline(status, out["summary"], completion)
        if status in ("failed", "observation_unknown"):
            runner_log = run_dir / "dispatch-runner.log"
            if runner_log.is_file():
                out["runnerLog"] = str(runner_log)
            attempts = native.get("attempts") or []
            if attempts:
                fields = ("backend", "account", "model", "dispatchState", "error_code", "error")
                out["attempts"] = [{key: attempt[key] for key in fields if key in attempt} for attempt in attempts]
        if status == "failed":
            action = _failure_view(out["summary"].get("error"), error)[1]
            if "日志" in action:
                action = f"{action}（本任务目录：{run_dir}）"
            out["userAction"] = action
        elif status == "observation_unknown":
            bname_unk = backend_name(out["summary"].get("backend"))
            if bname_unk and REGISTRY[bname_unk].reply_only:
                out["userAction"] = "网页端可能仍在生成，稍后继续查询同一 runId 等待自动对账"
            else:
                out["userAction"] = f"本地 CLI 孤儿不会自动补证；请核对工作区改动与日志（{run_dir}），确认后可重新派工"
        if read_error := native.get("partialReplyReadError"):
            partial = _preview_fields(run_dir / NATIVE_REPLY_FILENAME, reply or "", read_error)
        else:
            partial = _partial_reply_fields(run_dir) if not reply else {}
        out.update(partial)
        if partial.get("partialReply"):
            out["userAction"] = PARTIAL_REPLY_ACTION + (f" {out['userAction']}" if out.get("userAction") else "")
        bname = backend_name(out["summary"].get("backend"))
        if bname and REGISTRY[bname].reply_only:
            html = run_dir / "browser" / "reply.html"
            if html.is_file():
                out["replyHtmlFile"] = str(html)
            tier = executor_readiness.web_dispatch_tier(native)
            if tier:
                out["cdpTier"] = tier

    if ctx.run_visible(root, order.get("parentRunId"), scope):
        out["parentRunId"] = order["parentRunId"]
    if runs_store.children(run_id):
        summary = parent_chain.children_summary(root, run_id)
        out["childrenSummary"] = summary
        out["childrenIncomplete"] = summary["childrenIncomplete"]
    if (auto_ack and chain is not None and order.get("managedSession")
            and not owner_mismatch and out.get("status") in ("ok", "failed", "cancelled")):
        managed_cli.acknowledge_run(run_id)
    return out


def _reply_preview_chars() -> int:
    import os

    try:
        value = int(os.environ.get(REPLY_PREVIEW_CHARS_ENV, ""))
    except (TypeError, ValueError):
        return REPLY_PREVIEW_CHARS
    return max(200, min(200_000, value))


def _resolve_reply_file(run_dir: Path, reply: str) -> str | None:
    if not run_dir.is_dir():
        return None
    from butler_lib.secrets import redact

    for candidate in (run_dir / "browser" / "reply.md", run_dir / NATIVE_REPLY_FILENAME):
        try:
            if not candidate.is_file():
                continue
            raw_text = candidate.read_text(encoding="utf-8-sig")
            if raw_text == reply or redact(raw_text) == reply:
                return str(candidate)
        except (OSError, UnicodeDecodeError):
            continue
    return None


def _dedupe_full_payload(payload: dict) -> dict:
    """Avoid repeating multi-kilobyte reply/receipt bodies across top-level, receipt, and chain_result."""
    out = dict(payload)
    top_reply = out.get("reply")
    receipt = out.get("receipt")
    if isinstance(receipt, dict):
        slim_rcpt = dict(receipt)
        if top_reply and slim_rcpt.get("reply") == top_reply:
            slim_rcpt.pop("reply", None)
        attempts = slim_rcpt.get("attempts")
        if isinstance(attempts, list) and top_reply:
            slim_rcpt["attempts"] = [
                ({k: v for k, v in att.items() if k != "reply"}
                 if isinstance(att, dict) and att.get("reply") == top_reply else att)
                for att in attempts
            ]
        out["receipt"] = slim_rcpt
    chain = out.get("chain_result")
    if isinstance(chain, dict):
        slim_chain = {k: v for k, v in chain.items() if k != "receipt"}
        if top_reply and slim_chain.get("reply") == top_reply:
            slim_chain.pop("reply", None)
        out["chain_result"] = slim_chain
    return out


def slim_result(payload: dict, *, full: bool = False) -> dict:
    if payload.get("isError") is True:
        return payload
    if full:
        return _dedupe_full_payload(payload)
    status = payload.get("status")
    if not status:
        raise ValueError(f"result_presenter.slim_result: missing status in payload: {sorted(payload)}")
    if status == "ok":
        reply = payload.get("reply") or ""
        limit = _reply_preview_chars()
        truncated = bool(payload.get("replyFile")) and isinstance(reply, str) and len(reply) > limit
        out = {
            "status": "ok",
            "reply": (reply[:limit] + "…") if truncated else reply,
            "artifacts": payload.get("artifacts") or [],
            "accepted": (payload.get("summary") or {}).get("accepted"),
        }
        if truncated:
            out["replyTruncated"] = True
            if payload.get("replyFile"):
                out["replyFile"] = payload["replyFile"]
        if payload.get("deliveryUncertain") is True:
            out["deliveryUncertain"] = True
            if payload.get("headline"):
                out["headline"] = payload["headline"]
        for key in ("warnings", "replyHtmlFile", "workspace"):
            if payload.get(key):
                out[key] = payload[key]
        if payload.get("childrenSummary"):
            out["childrenSummary"] = payload["childrenSummary"]
        return out
    if status == "failed" or payload.get("needs_review") is True:
        out = {
            "status": status or "failed",
            "error": payload.get("headline") or payload.get("error") or "执行失败，请重试",
        }
        summary = payload.get("summary") or {}
        if summary.get("error"):
            out["errorCode"] = summary["error"]
        acceptance = (payload.get("chain_result") or {}).get("acceptance") or {}
        if acceptance.get("errors"):
            out["acceptance"] = {"errors": acceptance["errors"]}
            if acceptance.get("diagnosticsFile"):
                out["acceptance"]["diagnosticsFile"] = acceptance["diagnosticsFile"]
        limit = _reply_preview_chars()
        for key in ("reply", "replyFile", "artifacts", "failureContext", "workspace", "attempts",
                    "runnerLog", "partialReplyReadError", "warnings", "diagnostics", "browserEvidenceDir"):
            if payload.get(key):
                val = payload[key]
                if key == "reply" and isinstance(val, str) and len(val) > limit:
                    out["reply"] = val[:limit] + "…"
                    out["replyTruncated"] = True
                else:
                    out[key] = val
        if payload.get("reason"):
            out["reason"] = payload["reason"]
        if payload.get("userAction"):
            out["userAction"] = payload["userAction"]
        if payload.get("childrenSummary"):
            out["childrenSummary"] = payload["childrenSummary"]
        return out
    out = {"status": status}
    err_code = payload.get("errorCode") or (payload.get("summary") or {}).get("error")
    if err_code:
        out["errorCode"] = err_code
    if payload.get("headline"):
        out["headline"] = payload["headline"]
    if payload.get("userAction"):
        out["userAction"] = payload["userAction"]
    if "queuePosition" in payload:
        out["queuePosition"] = payload["queuePosition"]
    if payload.get("deliveryUncertain") is True:
        out["deliveryUncertain"] = True
    for key in ("failureContext", "attempts", "runnerLog", "partialReplyReadError", "workspace", "warnings",
                "diagnostics", "browserEvidenceDir", "observation"):
        if payload.get(key):
            out[key] = payload[key]
    if payload.get("partialReply"):
        for key in ("partialReply", "partialReplyPreview", "partialReplyTruncated", "partialReplyFile"):
            if key in payload:
                out[key] = payload[key]
    return out
