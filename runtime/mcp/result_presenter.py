# -*- coding: utf-8 -*-
"""Result status classification, web reconciliation, and slim response projection."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from butler_lib import readiness as executor_readiness

from butler_lib import (
    dispatch_contract,
    managed_cli,
    observation,
    parent_chain,
    recovery,
    run_results,
)
from butler_lib import runs_store
from butler_lib.backends import REGISTRY, backend_name
from butler_lib.dispatch_contract import (
    NATIVE_UNVERIFIED_CODES as _NATIVE_UNVERIFIED_CODES,
)

from butler_lib.storage import NATIVE_REPLY_FILENAME, read_native_reply

PARTIAL_PREVIEW_CHARS = 2000
REPLY_PREVIEW_CHARS = 8000
REPLY_PREVIEW_CHARS_ENV = "GUANJIA_REPLY_PREVIEW_CHARS"
PARTIAL_REPLY_ACTION = "已有过程文本，核对已有产物，勿整单重派。"
_PENDING_ACTION = (
    "继续查询同一 runId（guanjia_wait 或 guanjia_result）或等待完成通知；"
    "run 已存在，不要重新派工。"
)

_FAILURE_ACTIONS = {
    "E_QUOTA_EXHAUSTED": ("额度已耗尽", "等待额度恢复，或改用其他已授权执行者，或打开管家设置刷新额度后重派"),
    "E_RATE_LIMITED": ("触发限流（请求过于频繁）", "稍等片刻后重试同一任务；频繁限流请降低并发或改用其他已授权执行者"),
    "E_BACKEND_UNAVAILABLE": ("执行者不可用（未安装/未连接）", "安装并登录该执行者，或改用其他已授权执行者"),
    "E_SESSION_ACCESS_REQUIRED": ("当前对话尚未获准使用执行者", "打开管家设置，为当前对话勾选允许的执行者"),
    "E_SESSION_EXECUTOR_NOT_ALLOWED": ("当前对话未获准使用该执行者", "打开管家设置调整授权，或改用已授权执行者"),
    "E_CWD_OUTSIDE_ALLOWED_ROOTS": ("工作目录超出已授权范围", "请用户选择已授权工作区内的目录"),
    "E_PROMPT_TRANSPORT_LIMIT": ("Prompt 超出命令行长度上限（未发送、未裁剪）", "改用支持文件输入的执行者"),
    "E_ATTACHMENT_UNSUPPORTED": ("该站点不支持附件上传", "改用支持附件的站点或 CLI 执行者"),
    "E_ATTACHMENT_INLINE_LIMIT": ("附件超出网页执行者内联限额（未发送）", "按错误原因中的具体数值合并或精简材料后重派"),
    "E_ATTACHMENT_DROPPED": ("站点收到文件但始终未展示附件卡（未发送）", "确认文件类型为该站点可接受后重试，或改用 CLI 执行者"),
    "E_BROWSER_TIMEOUT": ("页面加载超时（未发送）", "重试一次；若持续失败，重启专用浏览器再派"),
    "E_BROWSER_SESSION_CLOSED": ("浏览器会话已断开（未发送）", "重启专用浏览器（用管家设置里的浏览器入口）后重试"),
    "E_SITE_BUSY": ("页面阻挡：站点正在生成", "等待当前生成结束后重试"),
    "E_SESSION_SETUP_TIMEOUT": ("执行者会话建立超时（未开始执行）", "稍后重试；并发大量派工时请降低并发或分批派工"),
    "E_BROWSER_BLOCKED": ("页面阻挡：未登录/弹窗/验证/页面未就绪", "在该浏览器登录对应站点或处理弹窗后重试"),
    "E_SITE_FAILED": ("站点明确报告本轮失败（终态，不会继续执行）", "重试一次；若持续失败请查看 run 目录日志或改用其他执行者"),
    "E_DELIVERY_UNCERTAIN": ("已确认发送，但结果未被本地观察证实（远端未取消）", "继续查询同一 runId 只读补证；不要重新派工"),
    "E_EVIDENCE_INTEGRITY": ("回复证据校验失败（内容与回执不符）", "重试一次；若持续出现请反馈 run 目录日志"),
    "E_RUN_STALLED": ("任务长时间无心跳且无进程证据，已按失联收口（unconfirmed）", "请核对同一 runId 的投递证据"),
}
_INTERNAL_CODES = {
    "E_INTERNAL",
    "E_TOOL_EXCEPTION",
    "E_BROWSER_INTERNAL",
    "E_RUNNER_EXCEPTION",
    "E_RUNNER_BAD_CHAIN",
}


from .mcp_context import McpContext, owner_mismatch as check_owner_mismatch, require, resolve_run_id


def read_result_record(path: Path, kind: str) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("结果必须是 JSON 对象")
        return value
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        return {"needs_review": True, "error": f"E_BAD_{kind}: {exc}"}


def _partial_reply_fields(run_dir: Path) -> dict:
    path = Path(run_dir) / NATIVE_REPLY_FILENAME
    stripped = read_native_reply(run_dir).strip()
    chars = len(stripped)
    if chars <= 0:
        return {}
    try:
        age = int(max(0.0, time.time() - path.stat().st_mtime))
    except OSError:
        age = None
    preview = stripped[:PARTIAL_PREVIEW_CHARS]
    out = {
        "partialReply": True,
        "partialReplyChars": chars,
        "partialReplyPreview": preview + ("…" if chars > PARTIAL_PREVIEW_CHARS else ""),
        "partialReplyTruncated": chars > PARTIAL_PREVIEW_CHARS,
        "partialReplyFile": str(path),
    }
    if age is not None:
        out["partialReplyAgeSeconds"] = age
    return out


def _effective_reply(native: dict, chain: dict) -> str:
    for holder in (native, chain):
        reply = holder.get("reply") if isinstance(holder, dict) else None
        if isinstance(reply, str) and reply.strip():
            return reply
    return ""


def _native_unverified_produced(native: dict, completion: dict, runner_state: str | None) -> bool:
    if not isinstance(native, dict) or not isinstance(completion, dict):
        return False
    if completion.get("needs_review") or completion.get("error") in ("E_RUNNER_EXCEPTION", "E_RUNNER_BAD_CHAIN"):
        return False
    if runner_state is not None and runner_state != "finished":
        return False
    if runner_state is None and not completion:
        return False
    if dispatch_contract.dispatch_state(native) != dispatch_contract.UNKNOWN:
        return False
    codes = {
        native.get("error_code"),
        completion.get("error"),
        (completion.get("receipt") or {}).get("error_code")
        if isinstance(completion.get("receipt"), dict)
        else None,
    }
    if not any(code in _NATIVE_UNVERIFIED_CODES for code in codes):
        return False
    reply = native.get("reply") or completion.get("reply")
    if not isinstance(reply, str) or not reply.strip():
        return False
    integrity = native.get("replyIntegrity") or completion.get("replyIntegrity")
    if not (
        native.get("replyComplete") is True
        or completion.get("replyComplete") is True
        or (completion.get("receipt") or {}).get("replyComplete") is True
        or integrity == "complete"
    ):
        return False
    acceptance = completion.get("acceptance") or native.get("acceptance")
    if isinstance(acceptance, dict):
        basis = acceptance.get("pass_basis")
        if (basis in ("criteria_verified", "artifact_scan") or acceptance.get("checks")) and acceptance.get("pass") is not True:
            return False
    verification = native.get("verification") or (completion.get("receipt") or {}).get("verification")
    return (
        native.get("projectVerified") is True
        or (completion.get("receipt") or {}).get("projectVerified") is True
        or (isinstance(verification, dict) and verification.get("project") == "match")
    )


def _public_view(receipt: dict | None, chain: dict | None, order: dict | None) -> dict:
    return run_results.derive_public_result(receipt or {}, chain or {}, order)


def _public_facts(receipt: dict | None, chain: dict | None, order: dict | None) -> dict:
    view = _public_view(receipt, chain, order)
    return {k: view[k] for k in ("facts", "configCompliant") if k in view}


def _result_status(native: dict, completion: dict, *, awaiting_chain: bool, runner_state: str | None) -> str:
    if _native_unverified_produced(native, completion, runner_state):
        return "awaiting_acceptance"
    dispatch_state = dispatch_contract.dispatch_state(native) if native else None
    if (
        (dispatch_state == dispatch_contract.UNKNOWN and not dispatch_contract.site_terminal_failure(native))
        or completion.get("needs_review")
        or completion.get("error") in ("E_RUNNER_EXCEPTION", "E_RUNNER_BAD_CHAIN")
        or runner_state == "observation_unknown"
    ):
        return "observation_unknown"
    if awaiting_chain:
        return "awaiting_acceptance"
    if dispatch_state == dispatch_contract.CANCELLED:
        return "cancelled"
    if native:
        view = _public_view(native, completion, None)
        if view is not None:
            status = view.get("status")
            if status == dispatch_contract.COMPLETED:
                return "ok"
            if status == dispatch_contract.UNKNOWN:
                return "observation_unknown"
            if status in ("failed", dispatch_contract.NOT_SENT, dispatch_contract.CANCELLED):
                return "cancelled" if status == dispatch_contract.CANCELLED else "failed"
    if completion.get("accepted") is False or native.get("accepted") is False:
        return "failed"
    return "ok"


def _failure_view(code, native_error) -> tuple[str, str]:
    code = str(code or "")
    if code in _FAILURE_ACTIONS:
        return _FAILURE_ACTIONS[code]
    if code in _INTERNAL_CODES:
        return ("管家内部错误（非用户操作问题）", "重试一次；若仍失败，切换其他已授权执行者重派，并反馈 run 目录日志")
    text = native_error if isinstance(native_error, str) and native_error.strip() else code
    text = str(text or "").strip()
    first = text.splitlines()[0].strip() if text else ""
    if not first or first.startswith(("Traceback ", 'File "')):
        reason = "执行未通过验收"
    else:
        reason = first if len(first) <= 120 else first[:117] + "…"
    return (reason, "重试一次；若仍失败，切换其他已授权执行者重派")


def _headline(status: str, summary: dict, chain: dict | None, obs: dict | None = None, unverified: dict | None = None) -> str:
    backend = summary.get("backend") or "执行者"
    report = (chain or {}).get("one_line_report")
    if status == "ok":
        return report or f"{backend} 已完成任务，结果见本回执（reply/产物路径）。"
    if status == "cancelled":
        return f"{backend} 的任务已取消。"
    if status == "observation_unknown":
        if summary.get("error") == recovery.E_CANCEL_UNCONFIRMED:
            return f"已请求停止 {backend}，但派工进程退出前未写回执，无法确认原生任务是否已停止。请继续核对同一 runId。"
        age = (obs or {}).get("nativeTurnAgeSeconds")
        if isinstance(age, (int, float)) and age > observation.SILENCE_WORDING_SECONDS:
            text = f"{backend} 已 {age} 秒无原生进展，可能已中断"
            if (obs or {}).get("artifactsPresent"):
                text += "；已有产物落盘，可直接验收或补跑缺失部分"
            return text + "。继续查询同一 runId 核实，不要重新派工。"
        return f"{backend} 的执行终态未确认（任务可能仍在执行）：继续查询同一 runId，不要重新派工。"
    if status == "awaiting_acceptance":
        if unverified and unverified.get("nativeUnverified"):
            return f"{backend} 产物已验收、回复完整，但原生执行身份未核实（执行状态未确认）：不要重派，继续查询同一 runId 核对。"
        return f"{backend} 已执行，等待产物验收。"
    if status == "failed":
        reason, action = _failure_view(summary.get("error"), (chain or {}).get("error"))
        return f"{backend} 未完成：{reason}。下一步：{action}"
    return report or f"{backend}：{status}"


def _pending_headline(status: str, backend, obs: dict | None) -> str:
    backend = backend or "执行者"
    if status == "queued":
        return f"{backend} 已接单，执行尚未开始（尚无回执）。"
    if status == "running":
        return f"{backend} 正在执行，尚无回执。"
    if status == "cancel_requested":
        return f"{backend} 已收到停止请求（15 秒宽限内），等待执行者写回取消回执；不会强杀。"
    if status == "cancel_requested_alive":
        return f"{backend} 的停止请求已过宽限，但执行进程仍存活或无法探活；这是非终态，插件不会伪造取消。"
    return _headline(status, {"backend": backend}, None, obs)


def _with_owner(out: dict, order: dict, owner_mismatch) -> dict:
    if order.get("ownerSessionId"):
        out["ownerSessionId"] = order["ownerSessionId"]
    if owner_mismatch:
        out["ownerMismatch"] = owner_mismatch
    return out


def result_payload(ctx: McpContext, args: dict, *, auto_ack: bool = False) -> dict:
    raw = str(require(args, "runId"))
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
    awaiting_chain = False
    runner_state = row["state"]
    if chain is None:
        obs = observation.snapshot(row)
        cancel_info = ({"requestedAt": row["cancel_requested_at"], "source": "guanjia_stop"}
                       if row["cancel_state"] else None)
        status = runner_state
        if cancel_info:
            status = ("cancel_requested" if time.time() - row["cancel_requested_at"] < recovery.CANCEL_GRACE_SECONDS
                      else "cancel_requested_alive")
        partial = _partial_reply_fields(run_dir)
        if partial:
            pending_action = PARTIAL_REPLY_ACTION
        elif status == "cancel_requested":
            pending_action = "停止请求已收到；继续查询同一 runId 等执行者回执，不要重派。"
        elif status == "cancel_requested_alive":
            pending_action = "停止请求已过宽限，但执行进程仍存活或无法探活；插件不会强杀或伪造终态，继续查询同一 runId 并核对进程证据。"
        else:
            pending_action = obs.get("guidance") or _PENDING_ACTION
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
                **({"cancelRequest": cancel_info} if cancel_info else {}),
            },
            order,
            owner_mismatch,
        )
    else:
        completion = chain or {}
        native = receipt or completion.get("receipt") or {}
        dispatch_state = dispatch_contract.dispatch_state(native) if native else None
        error = completion.get("error")
        native_unverified = _native_unverified_produced(native, completion, runner_state)
        status = _result_status(native, completion, awaiting_chain=awaiting_chain, runner_state=runner_state)
        dialogs = native.get("dialogHandling")
        view = _public_view(native, completion, order)
        if view is not None:
            pub = {k: view[k] for k in ("facts", "configCompliant") if k in view}
            accepted = view.get("accepted")
        else:
            pub = _public_facts(native, completion, order)
            accepted = native.get("accepted")
        artifact_status = ((pub.get("facts") or {}).get("artifact") or {}).get("status")
        verified = {"passed": True, "failed": False}.get(artifact_status) if view is not None else dispatch_contract.verification_status(completion)
        out = _with_owner(
            {
                "runId": run_id,
                "found": True,
                "status": status,
                "summary": {
                    "ok": native.get("ok"),
                    "accepted": accepted,
                    "error": None if status == "ok" else (native.get("error_code") or error or native.get("error")),
                    "elapsed_ms": native.get("elapsed_ms"),
                    "backend": native.get("backend") or order.get("backend"),
                    "dialog_handling_steps": len(dialogs) if isinstance(dialogs, list) else None,
                    "dispatchState": dispatch_state,
                    "verified": verified,
                },
                "receipt": receipt,
                "chain_result": chain,
            },
            order,
            owner_mismatch,
        )
        out.update(pub)
        reply = _effective_reply(native, completion)
        out["reply"] = reply
        if reply:
            reply_file = _resolve_reply_file(run_dir, reply)
            if reply_file:
                out["replyFile"] = reply_file
        out["artifacts"] = (view.get("artifacts") or []) if view is not None else []
        uncertain = bool(native.get("deliveryUncertain") or completion.get("deliveryUncertain"))
        if uncertain:
            out["deliveryUncertain"] = True
            warnings = native.get("warnings") or completion.get("warnings")
            if isinstance(warnings, list) and warnings:
                out["warnings"] = warnings
        if status == "failed":
            out["reason"], _ = _failure_view(out["summary"].get("error"), error)
        unverified = (
            {"nativeUnverified": True, "executionUnverified": True}
            if status == "awaiting_acceptance" and native_unverified
            else None
        )
        if unverified:
            out.update(unverified)
            out["userAction"] = "产物已验收、回复完整，但原生执行身份未核实；继续查询同一 runId 核对，不要重派。"
        out["headline"] = _headline(status, out["summary"], completion, None, unverified=unverified)
        uncertainty = native.get("deliveryUncertainty") or completion.get("deliveryUncertainty")
        if uncertain and isinstance(uncertainty, dict) and uncertainty.get("matchedPattern"):
            out["headline"] = (
                "疑似配额假完成：回复疑似配额/订阅提示而非任务产出，不要当成功验收；"
                "核对同一轮的完整回复与实际交付结果"
            )
        if status == "failed":
            action = _failure_view(out["summary"].get("error"), error)[1]
            if "日志" in action:
                action = f"{action}（本任务目录：{run_dir}）"
            out["userAction"] = action
        partial = _partial_reply_fields(run_dir) if not reply else {}
        if partial:
            out.update(partial)
            out["userAction"] = PARTIAL_REPLY_ACTION + (f" {out['userAction']}" if out.get("userAction") else "")
        bname = backend_name(out["summary"].get("backend"))
        if bname and REGISTRY[bname].reply_only:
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
    from butler_lib.backend_runtime import redact

    for candidate in (run_dir / "browser" / "reply.md", run_dir / NATIVE_REPLY_FILENAME):
        try:
            if not candidate.is_file():
                continue
            raw_text = candidate.read_text(encoding="utf-8-sig")
            if raw_text == reply or redact(raw_text) == reply:
                return str(candidate)
        except OSError:
            continue
    return None


def slim_result(payload: dict) -> dict:
    status = payload.get("status")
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
            if payload.get("warnings"):
                out["warnings"] = payload["warnings"]
        if payload.get("childrenSummary"):
            out["childrenSummary"] = payload["childrenSummary"]
        return out
    if status == "failed" or payload.get("needs_review") is True:
        out = {
            "status": status or "failed",
            "error": payload.get("headline") or payload.get("error") or "执行失败，请重试",
        }
        if payload.get("reason"):
            out["reason"] = payload["reason"]
        if payload.get("userAction"):
            out["userAction"] = payload["userAction"]
        if payload.get("childrenSummary"):
            out["childrenSummary"] = payload["childrenSummary"]
        return out
    out = {"status": status or "observation_unknown"}
    if payload.get("headline"):
        out["headline"] = payload["headline"]
    if payload.get("userAction"):
        out["userAction"] = payload["userAction"]
    if payload.get("deliveryUncertain") is True:
        out["deliveryUncertain"] = True
    if payload.get("partialReply"):
        for key in ("partialReply", "partialReplyPreview", "partialReplyTruncated", "partialReplyFile"):
            if key in payload:
                out[key] = payload[key]
    return out
