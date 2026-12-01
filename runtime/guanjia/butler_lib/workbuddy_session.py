"""WorkBuddy's native stream-json protocol for project-bound turns.

The protocol usage follows dsh-connect-workbuddy's MIT CLI bridge. Its
in-memory session mapping is replaced by Butler's existing durable mapping.
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

from .backend_runtime import NO_WINDOW, redact, same_path
from .executor_contract import model_scoped_only
from .dispatch_contract import QUOTA_EXHAUSTED, RATE_LIMITED, model_config_fact
from .process_identity import end_process
from .storage import write_atomic_text, write_json
from .workbuddy_account import identity, token_from_config
from . import db, queue_store, workbuddy_context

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
        if code not in ("6000", "6004", "12153"):
            continue
        fields = {"accepted": False, "providerCode": code,
                  "error": redact(str(source.get("message") or f"WorkBuddy 拒绝请求（{code}）"))}
        if not work_started and result.get("requestAccepted") is not True:
            fields.update(dispatchState="not_sent", requestAccepted=False)
        if code == "12153":
            return {**fields, "error_code": "E_WORKBUDDY_SESSION_EXPIRED"}
        quota = code == "6000"
        return {**fields, "error_code": QUOTA_EXHAUSTED if quota else RATE_LIMITED,
                "quotaObserved": True, "quotaKind": "exhausted" if quota else "rate_limit",
                "modelScopedLimit": not quota,
                **{key: source[key] for key in ("retryAt", "nextResetAt", "resetsAt", "retryAfterSeconds")
                   if source.get(key) is not None}}
    return {}


def confirm_session_status(receipt: dict, backend: str, account: str) -> dict:
    expired = receipt.get("error_code") == "E_WORKBUDDY_SESSION_EXPIRED"
    key = queue_store.workbuddy_session_failure_key(backend, account)
    with db.transaction() as conn:
        count = db.read_kv(conn, key, 0)
        if expired:
            count += 1
            db.write_kv(conn, key, count)
            return {**receipt, "error_code": "E_ACCOUNT_AUTH_REQUIRED" if count >= 3 else "E_BACKEND_TRANSIENT",
                    "sessionExpiryStreak": count}
        if count:
            conn.execute("DELETE FROM kv_settings WHERE key = ?", (key,))
    return receipt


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


def steer_message(seq: int, instruction: str, session_id: str | None) -> dict:
    """纠偏注入帧：stream-json 双向协议里轮次中补发一条 user 消息（不 interrupt、
    不新开 run——同一原生会话轮次继续）。"""
    return {"type": "user", "message": {"role": "user", "content": instruction},
            "parent_tool_use_id": None, "session_id": session_id or ""}


def next_steer_request(run_dir: Path, last_seq: int) -> dict | None:
    """读下一个在途纠偏请求（steer-request-<last+1>.json）；缺失/损坏/序号不符
    → None（如实返回，不重放旧请求）。"""
    path = run_dir / f"steer-request-{last_seq + 1}.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(value, dict) and value.get("seq") == last_seq + 1:
        return value
    return None


def record_steer_forwarded(run_dir: Path, seq: int, native: str | None) -> dict:
    """纠偏已注入原生 stdin 的回执：写 steer-receipt-<seq>.json 并追加
    steer-journal.jsonl phase=forwarded 条目（与提交方共用同一账本）。"""
    receipt = {"seq": seq, "forwarded": True, "nativeSessionId": native,
               "injectedAs": "user_message", "runId": run_dir.name,
               "forwardedAt": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())}
    write_json(run_dir / f"steer-receipt-{seq}.json", receipt)
    from . import managed_cli  # 局部导入避免模块加载环
    managed_cli.append_steer(run_dir.parent, run_dir.name, {
        "seq": seq, "steerId": f"steer-{seq}", "phase": "forwarded",
        "nativeSessionId": native, "injectedAs": "user_message"})
    return receipt


def _read_frames(stream, frames) -> None:
    try:
        for line in stream:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                frames.put(event)
    finally:
        frames.put(None)


def _message_text(message: dict) -> str:
  # thinking/tool_use 块不是用户可见回复，只累计 text 块。
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(block["text"] for block in content
                   if isinstance(block, dict) and block.get("type") == "text"
                   and isinstance(block.get("text"), str))


class _StreamReply:
    """按 message id 去重累计 assistant 文本，并用 generation 隔离匿名 stream delta。"""

    def __init__(self):
        self._order: list[str] = []
        self._texts: dict[str, str] = {}
        self._anonymous = 0
        self._generation = 0
        self._authoritative_generations: set[int] = set()

    def add(self, key: str | None, text: str, *, append: bool,
            authoritative: bool = False) -> bool:
        if not text:
            return False
        if authoritative:
            self._authoritative_generations.add(self._generation)
            if not key or key == "__stream__":
                self._anonymous += 1
                key = f"authoritative-{self._anonymous}"
        elif not key or key == "__stream__":
            self._anonymous += 1
            # 匿名增量独立成段：新权威正文到达后开启新 generation，互不覆盖。
            key = f"__stream__-{self._generation}"
        self._texts[key] = self._texts.get(key, "") + text if append else text
        if key not in self._order:
            self._order.append(key)
        if authoritative:
            self._generation += 1
        return True

    def text(self) -> str:
        # 仅有权威正文落定的段落才丢弃其匿名流式槽；其余匿名增量一律保留。
        suppressed = {f"__stream__-{generation}" for generation in self._authoritative_generations}
        return "\n".join(self._texts[key] for key in self._order
                         if self._texts.get(key) and key not in suppressed)


def permission_arguments(access: str) -> tuple[str, list[str]]:
    mode = "bypassPermissions" if access == "full" else "acceptEdits"
    return mode, ["--permission-mode", mode, *(["-y"] if access == "full" else [])]


def run(command: list, env: dict, prompt: str, cwd: Path, run_dir: Path,
        profile: dict, timeout_s: int | None) -> dict:
    resume = profile.get("nativeSessionId")
    account = profile["account"]
    source = profile["accountEntry"].get("configSrc")
    if not source:
        return {"accepted": False, "dispatchState": "not_sent",
                "error_code": "E_MANAGED_ACCOUNT_CONFIG_REQUIRED"}
    raw = Path(source).read_bytes()
    token = token_from_config(raw)
    if not token:
        return {"accepted": False, "dispatchState": "not_sent",
                "error_code": "E_MANAGED_ACCOUNT_CONFIG_REQUIRED"}
    fingerprint = identity(token)
    if resume and profile.get("managedCredentialFingerprint") != fingerprint:
        return {"accepted": False, "dispatchState": "not_sent",
                "error_code": "E_MANAGED_ACCOUNT_CHANGED"}
    namespace = hashlib.sha256(account.encode()).hexdigest()[:16]
    home = run_dir.parent / "managed-sessions" / profile["managedSessionId"] / namespace
    if resume and (not re.fullmatch(r"[0-9a-fA-F-]{36}", resume)
                   or not any((home / "projects").glob(f"*/{resume}.jsonl"))):
        return {"accepted": False, "dispatchState": "not_sent",
                "error_code": "E_NATIVE_SESSION_NOT_FOUND"}
    home.mkdir(parents=True, exist_ok=True)
    config = run_dir / "workbuddy-session-config.json"
    mode, permission_args = permission_arguments(profile["access"])
    model = profile["model"]
    args = [*command, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
            "--verbose", *permission_args, "--model", model]
    if resume:
        args.extend(("--session-id", resume))
    if profile["effort"] != "product_default":
        args.extend(("--effort", profile["effort"]))
    args.extend(workbuddy_context.arguments(profile.get("contextWindow")))
    child = None
    frames = queue.SimpleQueue()
    stderr_lines: deque[str] = deque(maxlen=64)
    init, result, native, active = {}, None, resume, False
    cancel_at = None
    cancel_ack = False
    cancel_ack_subtype = None
    cancel_result_subtype = None
    state = "not_sent"
    error = None
    started = time.monotonic()
    last_report = 0
    seen_model = None
    steer_seq = 0
    local_stop = None
    stream = _StreamReply()
    tool_used = False

    def report():
        write_json(run_dir / "native-turn.json", {
            "state": ("cancel_requested" if cancel_at and state not in ("completed", "cancelled", "unknown")
                      else state), "nativeSessionId": native,
            "cancelForwarded": cancel_at is not None, "cancelAcknowledged": bool(cancel_ack),
            "cancelResultSubtype": cancel_result_subtype,
            "projectPath": init.get("cwd"),
            "steerCount": steer_seq,
            "updatedAt": time.time()})

    def send(message):
        child.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        child.stdin.flush()

    def persist_frame(kind):
      # 判活证据：WorkBuddy 的 native-turn.json 是 2 秒心跳，不能证明轮次有产出。
        try:
            write_json(run_dir / "native-frame.json",
                       {"at": time.time(), "eventType": str(kind or "")})
        except OSError:
            pass

    def persist_reply():
      # 过程中文本先落盘，终态缺失/进程被截断时仍可回读，写失败不打断轮次。
        try:
            write_atomic_text(run_dir / "native-reply.txt", redact(stream.text()))
        except OSError:
            pass

    def _drive_messages() -> None:
        nonlocal init, result, native, active, seen_model, last_report, steer_seq, error
        nonlocal cancel_at, cancel_ack, cancel_ack_subtype, cancel_result_subtype, tool_used
  # None=完成驱动：只由 result 终态事件/进程退出/用户停止收尾，不设任务截止。
        while timeout_s is None or time.monotonic() - started < timeout_s:
            now = time.monotonic()
            if active and not cancel_at and (run_dir / "cancel-request.json").is_file():
                cancel_at = now
                send({"type": "control_request", "request_id": INTERRUPT_REQUEST_ID,
                      "request": {"subtype": "interrupt"}})
            if active and not cancel_at:  # 轮次中原生纠偏注入
                steer_req = next_steer_request(run_dir, steer_seq)
                if steer_req and isinstance(steer_req.get("instruction"), str) \
                        and steer_req["instruction"].strip():
                    steer_seq = int(steer_req["seq"])
                    send(steer_message(steer_seq, steer_req["instruction"], native))
                    record_steer_forwarded(run_dir, steer_seq, native)
            if cancel_at and now - cancel_at > CANCEL_RESULT_TIMEOUT_S:
                error = "E_NATIVE_CANCEL_UNVERIFIED"
                break
            if now - last_report >= 2:
                report()
                last_report = now
            try:
                event = frames.get(timeout=0.25)
            except queue.Empty:
                continue
            if event is None:
                break
            kind = event.get("type")
            tool_used = tool_used or tool_event(event)
            persist_frame(kind)
            if kind == "system" and event.get("subtype") == "init":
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
                    if stream.add(message.get("id"), _message_text(message),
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
            elif kind == "control_request":
                request = event.get("request") or {}
                response = {"allowed": False, "reason": "此权限需由主会话另行授权"}
                if request.get("tool_name") == "ExitPlanMode":
                    response["interrupt"] = True
                send({"type": "control_response", "response": {
                    "subtype": "success", "request_id": event.get("request_id"), "response": response}})
            elif kind == "result":
                result = event
                if cancel_at:
                    cancel_result_subtype = event.get("subtype")
                break

    def _archive_turn() -> dict:
        nonlocal result, state, error
        result = result or {}
        project = init.get("cwd")
        result_reply = result.get("result")
        result_reply = result_reply if isinstance(result_reply, str) and result_reply.strip() else ""
        stream_text = stream.text()
        has_result = bool(result)
        same_project = isinstance(project, str) and same_path(project, cwd)
        verified = bool(native and (not resume or resume == native)
                        and native == result.get("session_id") and same_project)
      # 三事实分离：执行完成只认原生终态证据；模型/权限符合性单独报 config，
      # 不用 seen_model == model 原始字符串相等否定已完成（hy4free≡hy4-free 归一比对）。
      # success 终态自带空正文但过程有文本时仍算完成：回复由流式累计兜底。
        accepted = bool(verified and result.get("subtype") == "success" and result.get("is_error") is not True
                        and (result_reply or stream_text))
        config_fact = model_config_fact(model, seen_model)
        observed_mode = init.get("permissionMode")
        if observed_mode is None:
            perm_note, perm_status = "权限档未回读（init 缺失）", "unverified"
        elif observed_mode != mode:
            perm_note, perm_status = f"权限档不符合要求：请求 {mode}，回读 {observed_mode}", "mismatch"
        else:
            perm_note = None
        if perm_note:
            statuses = (config_fact["status"], perm_status)
            merged = "mismatch" if "mismatch" in statuses else "unverified" if "unverified" in statuses else "match"
            config_fact = {"status": merged, "detail": config_fact["detail"] + "；" + perm_note}
        # 取消终态仅认明确取消类 subtype，或 interrupt 被受理后返回的非 success 终态
        result_session = result.get("session_id")
        session_ok = bool(native and same_project and result_session in (None, native))
        stop_receipt = bool(cancel_at and cancel_ack and result.get("subtype")
                            and result.get("subtype") != "success")
        cancelled = bool(session_ok and (_cancel_terminal(result.get("subtype")) or stop_receipt))
        state = "completed" if accepted else "cancelled" if cancelled else "unknown" if child else "not_sent"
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
                elif not result_reply:
                    missing.append("原生 success 终态但回复文本为空")
                error = "；".join(missing) or None
        if result_reply:
            reply, reply_source, reply_complete, partial_reply = result_reply, "result", True, False
        elif stream_text:
            reply, reply_source, reply_complete, partial_reply = stream_text, "stream", False, True
        else:
            reply, reply_source, reply_complete, partial_reply = "", "none", False, False
        receipt = {"accepted": accepted, "dispatchState": state, "native_session_id": native,
                "projectPath": str(cwd.resolve()) if same_project else None,
                "projectVerified": same_project,
                "verification": {"project": "match" if same_project else
                                 ("unverified" if not project else "mismatch")},
                "reply": redact(reply),
                "replySource": reply_source,
                "replyComplete": reply_complete,
                "partialReply": partial_reply,
                "streamChars": len(stream_text),
                "effectiveConfig": {"modelId": seen_model, "permissionMode": init.get("permissionMode")},
                "usage": result.get("usage") or {}, "cancelForwarded": bool(cancel_at),
                "cancelAcknowledged": bool(cancel_ack),
                "cancelAckSubtype": cancel_ack_subtype,
                "cancelResultSubtype": cancel_result_subtype,
                "steerCount": steer_seq,
                "localStopEvidence": local_stop if cancel_at else None,
                "managedCredentialFingerprint": fingerprint,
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
      # 单模型限额/该模型未开通：折叠成统一契约标准错误码（归类 model_unavailable），
      # 不再用全局正则文本层改写自由文本；上游给出的 retryAt 已在上方原样透传。
            if model_scoped_only(structured):
                receipt.update(error_code="E_ACCOUNT_MODEL_UNAVAILABLE", quotaKind="exhausted",
                               modelScopedLimit=True)
      # Only the provider's explicit refusal can establish that no work was accepted.
            if result.get("requestAccepted") is False:
                receipt["dispatchState"] = "not_sent"
        if not accepted and not cancelled:
            tail = "\n".join(stderr_lines).strip()
            if tail:
                receipt["stderrTail"] = tail[-600:]
        if not cancelled:
            business = terminal_business_fields(result, work_started=tool_used or bool(stream_text))
            if business:
                receipt.update(business)
                accepted = False
            if tool_used:
                receipt["hasSideEffect"] = True
        state = receipt["dispatchState"]
      # 非 success 且非取消的 result subtype 是已确认的原生失败终态，不是 unknown。
        native_failed = bool(result.get("subtype") and result.get("subtype") != "success"
                             and not _cancel_terminal(result.get("subtype")))
        execution_status = ("completed" if accepted else "not_sent" if state == "not_sent"
                            else "failed" if (cancelled or native_failed or state == "failed") else "unknown")
        execution_detail = ("原生 result.subtype=success，完整回复已接收" if accepted and reply_complete
                            else "原生 result.subtype=success，回复以流式累计文本兜底" if accepted
                            else "原生取消终态已确认（用户停止），任务未完成" if cancelled
                            else str(receipt.get("error") or receipt.get("error_code") or "执行终态未确认"))
        receipt["facts"] = {"execution": {"status": execution_status, "detail": execution_detail},
                            "config": config_fact}
        report()
        return receipt

    try:
        config.write_bytes(raw)
        if (run_dir / "cancel-request.json").is_file():
            return {"accepted": False, "dispatchState": "cancelled",
                    "error_code": "E_CANCELLED_BEFORE_SEND"}
        # CLI 会话鉴权优先读 CODEBUDDY_AUTH_TOKEN；不注入会回退到全局登录态，
        # 可能串成最近登录的别的账号（d51f 恢复 3159 旧会话即此因）。
        child = subprocess.Popen(args, cwd=cwd, env={**env, "CODEBUDDY_CONFIG_DIR": str(home),
                                                   "ACC_PRODUCT_CONFIG_PATH": str(config),
                                                   "CODEBUDDY_AUTH_TOKEN": token},
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, encoding="utf-8", errors="replace",
                                 creationflags=NO_WINDOW, start_new_session=os.name != "nt")

        def _read_stderr():
            if child.stderr is None:
                return
            try:
                for line in child.stderr:
                    stderr_lines.append(redact(line.rstrip("\r\n")))
            except (OSError, ValueError):
                pass

        threading.Thread(target=_read_frames, args=(child.stdout, frames), daemon=True).start()
        threading.Thread(target=_read_stderr, daemon=True).start()
        state = "unknown"
        send({"type": "user", "message": {"role": "user", "content": prompt},
              "parent_tool_use_id": None, "session_id": resume or ""})
        state = "running"
        _drive_messages()
    except (OSError, ValueError) as exc:
        error = redact(str(exc))
    finally:
        try:
            if child is not None:
                try:
                    if child.stdin is not None:
                        child.stdin.close()
                except (OSError, ValueError):
                    pass
                if result is not None:
                    try:
                        child.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        pass
                local_stop = end_process(child)
        finally:
            config.unlink(missing_ok=True)

    return _archive_turn()
