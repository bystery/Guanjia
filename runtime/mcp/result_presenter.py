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
    monitor,
    observation,
    parent_chain,
    process_identity,
    recovery,
    run_results,
)
from butler_lib.backends import REGISTRY, backend_name
from butler_lib.dispatch_contract import (
    NATIVE_UNVERIFIED_CODES as _NATIVE_UNVERIFIED_CODES,
)

from butler_lib.storage import NATIVE_REPLY_FILENAME, read_native_reply, write_atomic_text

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
    "E_RUN_STALLED": ("任务长时间无心跳且无进程证据，已按失联收口（unconfirmed）", "如需继续请重派"),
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
        if summary.get("error") == recovery.E_CANCEL_UNCONFIRMED:
            return f"{backend} 的停止请求已生效，但执行进程未写回执：按取消定态处理（已产出内容保留）。"
        return f"{backend} 的任务已取消。"
    if status == "observation_unknown":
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


def _pending_status(run_dir: Path, runner_state: str | None, cancel_info: dict | None = None) -> str:
    if cancel_info is None:
        cancel_info = recovery.cancel_request_info(run_dir)
    if cancel_info:
        age = cancel_info.get("ageSeconds")
        if age is not None and age < recovery.CANCEL_GRACE_SECONDS:
            return "cancel_requested"
        if cancel_info.get("processAlive") is False and cancel_info.get("pid") is not None:
            return "observation_unknown"
        return "cancel_requested_alive"
    if runner_state == "observation_unknown":
        return "observation_unknown"
    if runner_state in (None, "not_started", "queued"):
        return "queued"
    pid, create_time = process_identity.read_runner_identity(run_dir / recovery.RUNNER_PID_FILENAME)
    if pid is None:
        return "observation_unknown"
    if recovery.guard_frozen(run_dir, quiet_minutes=0, pid=pid, pid_create_time=create_time).get("pid_alive") is False:
        return "observation_unknown"
    return "running"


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


def _auto_ack_receipt(root: Path, run_id: str) -> None:
    order = managed_cli.read_order(root, run_id)
    if order.get("runId") != run_id:
        return
    if order.get("managedSession") and order.get("turnId"):
        try:
            managed_cli.acknowledge(root, order, order["turnId"], order.get("ownerSessionId"))
        except (OSError, ValueError):
            pass
        return
    backend = order.get("backend")
    reply_only = bool(
        backend and backend in REGISTRY and REGISTRY[backend].reply_only
    )
    if reply_only:
        run_dir = root / run_id
        path = run_dir / "notification-ack.json"
        ack = {"runId": run_id, "eventId": order.get("turnId"), "acknowledged": True, "mode": "native_reply"}
        try:
            with managed_cli.file_lock(run_dir / "notification-ack.lock"):
                if not path.is_file():
                    managed_cli.write_json(path, ack)
        except (OSError, ValueError):
            pass


def _recover_web_unknown(run_dir: Path, args: dict, current: dict) -> dict | None:
    if not (run_dir / "browser" / "journal.json").is_file():
        return None
    status = current.get("status")
    unknown = status == "observation_unknown"
    no_record = (
        current.get("found") is True
        and current.get("receipt") is None
        and current.get("chain_result") is None
        and status in ("queued", "observation_unknown")
    )
    stalled_running = False
    if status == "running":
        try:
            quiet = max(1, min(int(args.get("quietMinutes") or recovery.DEFAULT_QUIET_MINUTES), 24 * 60))
        except (TypeError, ValueError):
            quiet = recovery.DEFAULT_QUIET_MINUTES
        try:
            age = time.time() - (run_dir / "dispatch-runner.log").stat().st_mtime
            stalled_running = age > quiet * 60
        except OSError:
            stalled_running = True
    if not (unknown or no_record or stalled_running):
        return None
    from butler_lib import backend_browser

    try:
        receipt = backend_browser.recover_run(run_dir, reconcile=True)
    except Exception as exc:
        return {
            "attempted": True,
            "error": getattr(exc, "error_code", None) or "E_WEB_RECOVERY",
            "detail": f"{type(exc).__name__}: {exc}",
        }
    if not isinstance(receipt, dict) or not receipt.get("dispatchState"):
        return {
            "attempted": True,
            "error": "E_WEB_RECOVERY_CONTRACT",
            "detail": f"recover_run 未返回有效 DispatchReceipt: {receipt!r}",
        }
    return {
        "attempted": True,
        "dispatchState": receipt.get("dispatchState"),
        "accepted": receipt.get("accepted"),
        "receipt": receipt,
        "persisted": True,
    }


def result_payload(ctx: McpContext, args: dict, *, _web_reconcile: bool = True) -> dict:
    raw = str(require(args, "runId"))
    root = ctx.runs_root()
    run_id, order, bad = resolve_run_id(root, raw)
    if bad is not None:
        return bad
    return result_for_run(ctx, args, root, run_id, order, _web_reconcile=_web_reconcile)


def result_for_run(
    ctx: McpContext, args: dict, root: Path, run_id: str, order: dict | None, *, _web_reconcile: bool = True,
) -> dict:
    from butler_lib.tool_errors import ToolError as _ToolError

    order = order or {}
    run_dir = root / run_id
    try:
        recovery.promote_late_normal(run_dir)
    except Exception as exc:
        print(f"guanjia: promote late normal {run_id} failed: {exc!r}", file=sys.stderr)
    try:
        recovery.settle_runs(root, run_ids=[run_id])
    except Exception as exc:
        print(f"guanjia: settle run {run_id} failed: {exc!r}", file=sys.stderr)
    owner_mismatch = check_owner_mismatch(order, args)
    try:
        scope = ctx.session_scope(args)
    except _ToolError:
        scope = None
    receipt = read_result_record(run_dir / "receipt.json", "RECEIPT")
    if receipt and receipt.get("needs_review") is True and not receipt.get("dispatchState"):
        return _with_owner({"runId": run_id, "found": True, **receipt}, order, owner_mismatch)
    chain = read_result_record(run_dir / "chain-result.json", "CHAIN_RESULT")
    awaiting_chain = chain is None and (run_dir / monitor.MONITOR_FILENAME).is_file()
    no_record = receipt is None and chain is None
    runner_state = observation.runner_state(run_dir, order, chain is not None) if (awaiting_chain or no_record) else None
    if no_record:
        obs = observation.snapshot(run_dir, order, chain_present=False, result_ready=False)
        cancel_info = recovery.cancel_request_info(run_dir)
        status = _pending_status(run_dir, runner_state, cancel_info)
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
                "headline": _pending_headline(status, order.get("backend"), obs),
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
        obs = (
            observation.snapshot(
                run_dir, order, chain_present=chain is not None, result_ready=(receipt is not None or chain is not None)
            )
            if status in ("running", "observation_unknown", "awaiting_acceptance")
            else None
        )
        if obs is not None:
            out["observation"] = obs
        unverified = (
            {"nativeUnverified": True, "executionUnverified": True}
            if status == "awaiting_acceptance" and native_unverified
            else None
        )
        if unverified:
            out.update(unverified)
            if obs is not None:
                obs.update(unverified)
            out["userAction"] = "产物已验收、回复完整，但原生执行身份未核实；继续查询同一 runId 核对，不要重派。"
        out["headline"] = _headline(status, out["summary"], completion, obs, unverified=unverified)
        uncertainty = native.get("deliveryUncertainty") or completion.get("deliveryUncertainty")
        if uncertain and isinstance(uncertainty, dict) and uncertainty.get("matchedPattern"):
            out["headline"] = (
                "疑似配额假完成：回复疑似配额/订阅提示而非任务产出，不要当成功验收；"
                "核对 reply 全文，确属配额问题请换账号/执行者重派"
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

    _auto_ack_receipt(root, run_id)
    web = _recover_web_unknown(run_dir, args, current=out) if _web_reconcile else None
    if web is not None and web.get("dispatchState") and web.get("persisted"):
        return result_for_run(ctx, args, root, run_id, order, _web_reconcile=False)
    if ctx.run_visible(root, order.get("parentRunId"), scope):
        out["parentRunId"] = order["parentRunId"]
    if order.get("children") and out["found"]:
        try:
            summary = parent_chain.children_summary(root, run_id)
            out["childrenSummary"] = summary
            out["childrenIncomplete"] = summary["childrenIncomplete"]
        except ValueError:
            pass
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
    for candidate in (run_dir / "browser" / "reply.md", run_dir / NATIVE_REPLY_FILENAME):
        try:
            if candidate.is_file() and candidate.read_text(encoding="utf-8-sig") == reply:
                return str(candidate)
        except OSError:
            continue
    if len(reply) <= _reply_preview_chars():
        return None
    target = run_dir / "reply-full.txt"
    try:
        write_atomic_text(target, reply)
        return str(target)
    except OSError:
        return None


def slim_result(payload: dict) -> dict:
    status = payload.get("status")
    if status == "ok":
        reply = payload.get("reply") or ""
        limit = _reply_preview_chars()
        truncated = isinstance(reply, str) and len(reply) > limit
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
