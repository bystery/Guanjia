"""WorkBuddy's native stream-json protocol for project-bound turns."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from .session_io import JsonLineSession, NativeTurnFiles, StreamReplyAccumulator, extract_message_text
from .driver_exec import NO_WINDOW
from .backend_core import attach_facts, reply_fields, same_path, verify_project
from .secrets import redact
from .executor_contract import model_scoped_only
from .dispatch_contract import QUOTA_EXHAUSTED, RATE_LIMITED
from .run_control import popen
from .storage import write_atomic_text, write_json
from .workbuddy_account import identity, token_from_config


def context_arguments(size: int | None) -> list[str]:
    return [] if size is None else ["--settings", json.dumps({"contextWindow": size})]

# 停止回执窗口：interrupt 后等待执行者原生终态（control_response 回执 + result
# 终态事件）。窗口须留足回执时间，否则拿不到终态只能报 unknown。
CANCEL_RESULT_TIMEOUT_S = 20
INTERRUPT_REQUEST_ID = "guanjia-interrupt"
# 明确表达“已取消”的 result subtype（大小写不敏感；stream-json 各实现有
# Cancelled/canceled/interrupted 等变体）。
CANCEL_SUBTYPES = frozenset(("cancelled", "canceled", "interrupted"))

# 单模型限额/该模型未开通只认上游错误结构体的显式标记，不读自由文本、无全局正则层。

def terminal_business_fields(result: dict, *, work_started: bool) -> dict:
    nested = result.get("error")
    sources = [{**result, **nested} if isinstance(nested, dict) else result]
    errors = result.get("errors_info")
    sources += errors if isinstance(errors, list) else [errors] if isinstance(errors, dict) else []
    for source in sources:
        if not isinstance(source, dict):
            continue
        code = str(source.get("error_code") or source.get("code") or "")
        if (code in (QUOTA_EXHAUSTED, "quota_exhausted", "insufficient_quota")
                and not work_started and source.get("requestAccepted") is False):
            return {"accepted": False, "dispatchState": "not_sent", "requestAccepted": False,
                    "error_code": QUOTA_EXHAUSTED,
                    "error": redact(str(source.get("message") or "WorkBuddy 拒绝请求（额度不足）")),
                    **{key: source[key] for key in ("retryAt", "retryAfterSeconds") if key in source}}
        if code not in ("6000", "6004", "12153"):
            continue
        fields = {"accepted": False, "providerCode": code,
                  "error": redact(str(source.get("message") or f"WorkBuddy 拒绝请求（{code}）"))}
        if not work_started and result.get("requestAccepted") is not True:
            fields.update(dispatchState="not_sent", requestAccepted=False)
        if code == "12153":
            # 会话过期不代表登录失效：按上游抖动处理，不计入账号状态。
            return {**fields, "error_code": "E_BACKEND_TRANSIENT"}
        quota = code == "6000"
        return {**fields, "error_code": QUOTA_EXHAUSTED if quota else RATE_LIMITED,
                "quotaObserved": True, "quotaKind": "exhausted" if quota else "rate_limit",
                "modelScopedLimit": not quota,
                **{key: source[key] for key in ("retryAt", "nextResetAt", "resetsAt", "retryAfterSeconds")
                   if source.get(key) is not None}}
    return {}


def auth_failure_status(result: dict) -> int | None:
    """原生终态结构体里明确的登录失效 HTTP 状态；无结构化证据返回 None。"""
    errors = result.get("errors_info")
    for item in errors if isinstance(errors, list) else [errors] if isinstance(errors, dict) else []:
        if isinstance(item, dict) and item.get("status") in (401, "401"):
            return 401
    return None


def tool_event(event: dict) -> bool:
    message = event.get("message") if isinstance(event.get("message"), dict) else event
    update = event.get("event") if isinstance(event.get("event"), dict) else event
    blocks = message.get("content")
    if not isinstance(blocks, list):
        block = update.get("content_block")
        blocks = [block] if isinstance(block, dict) else []
    types = ("tool_use", "tool_result", "tool_call", "function_call")
    return event.get("type") in types or any(
        isinstance(block, dict) and block.get("type") in types for block in blocks)


def _cancel_terminal(subtype) -> bool:
    return isinstance(subtype, str) and subtype.strip().lower() in CANCEL_SUBTYPES


def permission_arguments(access: str) -> tuple[str, list[str]]:
    mode = "bypassPermissions" if access == "full" else "acceptEdits"
    return mode, ["--permission-mode", mode, *(["-y"] if access == "full" else [])]


def run(command: list, env: dict, prompt: str, cwd: Path, run_dir: Path,
        profile: dict, timeout_s: int | None) -> dict:
    source = profile["accountEntry"].get("configSrc")
    if not source:
        return {"accepted": False, "dispatchState": "not_sent",
                "error_code": "E_MANAGED_ACCOUNT_CONFIG_REQUIRED"}
    raw = Path(source).read_bytes()
    token = token_from_config(raw)
    if not token:
        return {"accepted": False, "dispatchState": "not_sent",
                "error_code": "E_MANAGED_ACCOUNT_CONFIG_REQUIRED"}
    if not profile.get("managedSession"):
        with tempfile.TemporaryDirectory(prefix="wb-attempt-", dir=run_dir) as directory:
            return _run_turn(command, env, prompt, cwd, run_dir, profile, timeout_s,
                             Path(directory), raw, token, None, None)

    resume = profile.get("nativeSessionId")
    fingerprint = identity(token)
    if resume and profile.get("managedCredentialFingerprint") != fingerprint:
        return {"accepted": False, "dispatchState": "not_sent",
                "error_code": "E_MANAGED_ACCOUNT_CHANGED"}
    namespace = hashlib.sha256(profile["account"].encode()).hexdigest()[:16]
    home = run_dir.parent / "managed-sessions" / profile["managedSessionId"] / namespace
    if resume and (not re.fullmatch(r"[0-9a-fA-F-]{36}", resume)
                   or not any((home / "projects").glob(f"*/{resume}.jsonl"))):
        return {"accepted": False, "dispatchState": "not_sent",
                "error_code": "E_NATIVE_SESSION_NOT_FOUND"}
    home.mkdir(parents=True, exist_ok=True)
    return _run_turn(command, env, prompt, cwd, run_dir, profile, timeout_s,
                     home, raw, token, resume, fingerprint)


def _run_turn(command: list, env: dict, prompt: str, cwd: Path, run_dir: Path, profile: dict,
              timeout_s: int | None, home: Path, raw: bytes, token: str,
              resume: str | None, fingerprint: str | None) -> dict:
    config = run_dir / "workbuddy-session-config.json"
    mode, permission_args = permission_arguments(profile["access"])
    model = profile["model"]
    args = [*command, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
            "--verbose", *permission_args, "--model", model]
    if resume:
        args.extend(("--session-id", resume))
    if profile["effort"] != "product_default":
        args.extend(("--effort", profile["effort"]))
    args.extend(context_arguments(profile.get("contextWindow")))
    transport = None
    files = NativeTurnFiles(run_dir)
    init, result, native, active = {}, None, resume, False
    cancel_at = None
    cancel_ack = False
    cancel_interrupted = False
    cancel_ack_subtype = None
    cancel_result_subtype = None
    state = "not_sent"
    error = None
    started = time.monotonic()
    last_report = 0
    seen_model = None
    local_stop = None
    stream = StreamReplyAccumulator()
    tool_used = False

    def report():
        phase = ("cancel_requested" if cancel_at and state not in ("completed", "cancelled", "unknown") else state)
        files.write_progress(state=phase, nativeSessionId=native, cancelForwarded=cancel_at is not None,
                             cancelAcknowledged=cancel_ack, cancelResultSubtype=cancel_result_subtype,
                             projectPath=init.get("cwd"))

    reported_write_errors = set()

    def persist_evidence(name, write, value):
        path = run_dir / name
        try:
            write(path, value)
        except OSError as exc:
            if path not in reported_write_errors:
                reported_write_errors.add(path)
                logging.getLogger(__name__).warning("WorkBuddy evidence unavailable at %s: %s: %s",
                                                    path, type(exc).__name__, redact(str(exc)))

    def persist_reply():
        persist_evidence("native-reply.txt", write_atomic_text, redact(stream.text()))

    def _drive_messages() -> None:
        nonlocal init, result, native, active, seen_model, last_report, error
        nonlocal cancel_at, cancel_ack, cancel_interrupted, cancel_ack_subtype, cancel_result_subtype, tool_used
        # None=完成驱动：只由 result 终态事件/进程退出/用户停止收尾，不设任务截止。
        while timeout_s is None or time.monotonic() - started < timeout_s:
            now = time.monotonic()
            if not cancel_at and files.cancel_requested():
                cancel_at = now
                if active:
                    transport.send({"type": "control_request", "request_id": INTERRUPT_REQUEST_ID,
                          "request": {"subtype": "interrupt"}})
                else:
                    error = "E_CANCELLED_BEFORE_SEND"
                    break
            if cancel_at and now - cancel_at > CANCEL_RESULT_TIMEOUT_S:
                error = "E_NATIVE_CANCEL_UNVERIFIED"
                break
            if now - last_report >= 2:
                report()
                last_report = now
            try:
                event = transport.receive(timeout=0.25)
            except queue.Empty:
                continue
            if event is None:
                break
            kind = event.get("type")
            used_tool = tool_event(event)
            tool_used = tool_used or used_tool
            # The heartbeat alone does not establish that the turn produced a frame.
            persist_evidence("native-frame.json", write_json, {"at": time.time(), "eventType": str(kind or "")})
            if kind == "system" and event.get("subtype") == "init":
                # 内部子代理会发出各自的 system/init；只保留主会话首帧，防止子代理覆盖主 session_id/cwd。
                if not init:
                    init, native = event, event.get("session_id")
                    active = bool(native)
                # WB AI 等执行者可能只在 init 里回读 model（assistant 事件缺
                # model 字段）；只看 assistant 会导致“已按请求模型执行”被误判
                # 为模型未验证 → incomplete。两处都采，assistant 优先。
                if not seen_model:
                    seen_model = event.get("model")
            elif kind == "assistant":
                active = True
                message = event.get("message")
                if isinstance(message, dict):
                    seen_model = message.get("model") or seen_model
                    if stream.add(message.get("id"), extract_message_text(message),
                                  append=False, authoritative=True):
                        persist_reply()
            elif kind == "stream_event":
                delta = event.get("event") if isinstance(event.get("event"), dict) else event
                piece = delta.get("delta") if isinstance(delta, dict) else None
                if isinstance(piece, dict) and piece.get("type") in (None, "text_delta") \
                        and isinstance(piece.get("text"), str):
                    # 无归属 message id 的 delta 归入同一流式槽位，连续 delta 才能拼成整段。
                    key = delta.get("message_id") or event.get("message_id") or "__stream__"
                    if stream.add(key, piece["text"], append=True):
                        persist_reply()
            elif kind == "control_response":
                # 执行者对我们 control_request 的原生应答：interrupt 被受理的
                # 回执（不等于终态，终态仍须等 result 事件证明）。
                if cancel_at:
                    response = event.get("response") or {}
                    if response.get("request_id") == INTERRUPT_REQUEST_ID:
                        cancel_ack = response.get("subtype") == "success"
                        cancel_ack_subtype = response.get("subtype")
                        inner = response.get("response")
                        if isinstance(inner, dict) and inner.get("interrupted") is True:
                            cancel_interrupted = True
            elif kind == "control_request":
                request = event.get("request") or {}
                response = {"allowed": False, "reason": "此权限需由主会话另行授权"}
                if request.get("tool_name") == "ExitPlanMode":
                    response["interrupt"] = True
                transport.send({"type": "control_response", "response": {
                    "subtype": "success", "request_id": event.get("request_id"), "response": response}})
            elif kind == "result":
                result = event
                if cancel_at:
                    cancel_result_subtype = event.get("subtype")
                break
            if used_tool:
                stream.tool_boundary()

    def _archive_turn() -> dict:
        nonlocal result, state, error
        result = result or {}
        project = init.get("cwd")
        result_reply = result.get("result")
        result_reply = result_reply if isinstance(result_reply, str) and result_reply.strip() else ""
        stream_text = stream.text()
        final_text, final_authoritative = stream.final_message()
        has_result = bool(result)
        same_project = isinstance(project, str) and same_path(project, cwd)
        verified = bool(native and (not resume or resume == native)
                        and native == result.get("session_id") and same_project)
        # 取消终态认明确取消类 subtype，或 interrupt 已被 CLI 受理/打断（即使 CLI 随后仍发回
        # subtype="success" 的 result，也属于受控取消终态，绝不能误判为已完成）。
        result_session = result.get("session_id")
        session_ok = bool(native and same_project and result_session in (None, native))
        stop_receipt = bool(
            cancel_at and (cancel_ack or cancel_interrupted)
            and (result.get("subtype") is not None or cancel_interrupted)
        )
        cancelled = bool(session_ok and (_cancel_terminal(result.get("subtype")) or stop_receipt))
        accepted = (
            verified
            and not cancelled
            and result.get("subtype") == "success"
            and result.get("is_error") is not True
        )
        state = "completed" if accepted else "cancelled" if cancelled else "unknown" if transport else "not_sent"
        if not accepted and not cancelled and error is None:
            if not has_result and stream_text:
                # 无原生终态但过程中已有产出：保留文本并明确"勿整单重派"，不许回执成空回复。
                error = (f"原生终态未回执；已保留过程中文本 {len(stream_text)} 字"
                         "（replySource=stream），可核对已有产物，勿整单重派")
            else:
                missing = []
                if not verified:
                    missing.append("原生会话身份或项目路径未核实")
                if result.get("subtype") != "success" or result.get("is_error") is True:
                    missing.append(f"原生终态非 success（subtype={result.get('subtype') or '缺失'}）")
                    if detail := result.get("error") or result.get("message"):
                        missing.append(redact(str(detail)))
                    errors = result.get("errors")
                    if isinstance(errors, list):
                        missing.extend(redact(detail) for detail in errors if isinstance(detail, str) and detail.strip())
                error = "；".join(missing) or None
        if result_reply:
            reply, source, complete = result_reply, "result", not cancelled
        elif accepted and final_text.strip():
            reply, source, complete = final_text, "assistant" if final_authoritative else "stream", final_authoritative
        else:
            reply, source, complete = "" if accepted else stream_text, "stream", False
        usage = dict(result.get("usage") or {})
        for field, key in (("total_cost_usd", "cost_usd"), ("credits", "credits")):
            if field in result:
                usage[key] = result[field]
        receipt = {"accepted": accepted, "dispatchState": state, "native_session_id": native,
                "projectPath": str(cwd.resolve()) if same_project else None,
                **reply_fields(redact(reply), source, complete, stream_chars=len(stream_text)),
                "effectiveConfig": {"modelId": seen_model, "permissionMode": init.get("permissionMode")},
                "usage": usage, "cancelForwarded": bool(cancel_at),
                "cancelAcknowledged": bool(cancel_ack),
                "cancelAckSubtype": cancel_ack_subtype,
                "cancelResultSubtype": cancel_result_subtype,
                "localStopEvidence": local_stop if cancel_at else None,
                "error_code": (None if accepted else "E_CANCELLED" if cancelled else
                               "E_NATIVE_CANCEL_UNVERIFIED" if cancel_at else "E_NATIVE_RESULT_UNVERIFIED"),
                "error": error}
        if profile.get("contextWindow") is not None:
            receipt["requestedContextWindow"] = profile["contextWindow"]
        errors = result.get("errors_info")
        errors = errors if isinstance(errors, list) else [errors] if isinstance(errors, dict) else []
        structured = next((item for item in errors if isinstance(item, dict)
                           and item.get("category") == "quota"), None)
        if not accepted and not cancelled and structured:
            rate_limited = structured.get("code") in (14003, "14003")
            receipt.update(error_code=RATE_LIMITED if rate_limited else QUOTA_EXHAUSTED,
                           quotaObserved=True,
                           quotaKind="rate_limit" if rate_limited else "exhausted",
                           providerErrorCode=structured.get("code"),
                           error=redact(structured.get("message") or "执行者返回结构化额度拒绝"))
            for key in ("retryAt", "retryAfterSeconds"):
                if key in structured:
                    receipt[key] = structured[key]
            if model_scoped_only(structured):
                if rate_limited:
                    receipt["modelScopedLimit"] = True
                else:
                    receipt.update(error_code="E_ACCOUNT_MODEL_UNAVAILABLE", quotaKind="exhausted",
                                   modelScopedLimit=True)
            # Only the provider's explicit refusal can establish that no work was accepted.
            if result.get("requestAccepted") is False:
                receipt["dispatchState"] = "not_sent"
        if not accepted and not cancelled and (status := auth_failure_status(result)) is not None:
            receipt["httpStatus"] = status
            receipt["error_code"] = "E_ACCOUNT_AUTH_REQUIRED"
            receipt["credentialStatus"] = "authentication_required"
            errors_info = result.get("errors_info")
            info_items = errors_info if isinstance(errors_info, list) else [errors_info] if isinstance(errors_info, dict) else []
            auth_detail = next(
                (redact(str(item.get("details") or item.get("message") or ""))
                 for item in info_items
                 if isinstance(item, dict) and item.get("status") in (401, "401")
                 and (item.get("details") or item.get("message"))),
                "",
            )
            if auth_detail:
                receipt["error"] = auth_detail
            elif not receipt.get("error"):
                receipt["error"] = "WorkBuddy 登录凭据已失效（HTTP 401）"
            if not tool_used and result.get("requestAccepted") is not True:
                receipt.update(
                    dispatchState="not_sent",
                    requestAccepted=False,
                    **reply_fields("", "none", False, stream_chars=0),
                )
            elif not result_reply and receipt.get("reply", "").strip().lower() in ("401 unauthorized", "unauthorized"):
                receipt.update(**reply_fields("", "none", False, stream_chars=0))
        if not accepted and not cancelled and transport and (tail := transport.stderr_preview()):
            receipt["stderr_tail"] = tail[-600:]
        if not cancelled:
            if not accepted and receipt.get("error_code") != "E_ACCOUNT_AUTH_REQUIRED":
                business = terminal_business_fields(result, work_started=tool_used or bool(stream_text))
                if business:
                    receipt.update(business)
                    accepted = False
                    if receipt.get("dispatchState") == "completed":
                        receipt["dispatchState"] = "failed"
            if tool_used:
                receipt["hasSideEffect"] = True
        state = receipt["dispatchState"]
        # 非 success 或 is_error=True 且非取消的 result 是已确认的原生失败终态，不是 unknown。
        native_failed = bool(
            (result.get("is_error") is True or (result.get("subtype") and result.get("subtype") != "success"))
            and not _cancel_terminal(result.get("subtype"))
        )
        execution_status = ("completed" if accepted else "not_sent" if state == "not_sent"
                            else "failed" if (cancelled or native_failed or state == "failed") else "unknown")
        if accepted:
            execution_detail = "原生 result.subtype=success"
            if receipt["replyComplete"]:
                execution_detail += "，完整回复已接收"
            elif receipt["partialReply"]:
                execution_detail += "，回复来自流式增量"
        elif cancelled:
            execution_detail = "原生取消终态已确认（用户停止），任务未完成"
        else:
            execution_detail = str(receipt.get("error") or receipt.get("error_code") or "执行终态未确认")
        verify_project(receipt, cwd, project)
        report()
        return attach_facts(receipt, requested_model=model, requested_permission=mode, require_permission=True,
                            execution={"status": execution_status, "detail": execution_detail},
                            credential_fingerprint=fingerprint)

    try:
        config.write_bytes(raw)
        if files.cancel_requested():
            return {"accepted": False, "dispatchState": "cancelled",
                    "error_code": "E_CANCELLED_BEFORE_SEND"}
        # 注入所选账号的 CODEBUDDY_AUTH_TOKEN，防止 CLI 回退到全局登录态并串号。
        child = popen(args, cwd=cwd, env={**env, "CODEBUDDY_CONFIG_DIR": str(home),
                                        "ACC_PRODUCT_CONFIG_PATH": str(config),
                                        "CODEBUDDY_AUTH_TOKEN": token},
                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                      text=True, encoding="utf-8", errors="replace",
                      creationflags=NO_WINDOW, start_new_session=os.name != "nt")

        transport = JsonLineSession(child, run_dir / "native-io.log")
        state = "unknown"
        transport.send({"type": "user", "message": {"role": "user", "content": prompt},
              "parent_tool_use_id": None, "session_id": resume or ""})
        state = "running"
        _drive_messages()
    except (OSError, ValueError) as exc:
        error = redact(str(exc))
    finally:
        try:
            if transport is not None:
                local_stop = transport.close(grace=4 if result is not None else 0)
        finally:
            config.unlink(missing_ok=True)

    receipt = _archive_turn()
    if (resume is None and not receipt.get("accepted")
            and (receipt.get("dispatchState") == "not_sent"
                 or receipt.get("error_code") == "E_ACCOUNT_AUTH_REQUIRED")):
        # Fast-fail on a brand-new managed session: clean up bulky marketplace/plugin
        # caches downloaded by WorkBuddy CLI before 401 so they don't bloat disk.
        for sub in ("plugins/marketplaces", "plugins/cache"):
            target = home / sub
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target, ignore_errors=True)
    return receipt
