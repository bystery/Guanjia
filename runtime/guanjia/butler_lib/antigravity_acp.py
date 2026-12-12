"""Antigravity ACP transport for managed native turns."""
from __future__ import annotations

import queue
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .backend_runtime import (JsonLineSession, LOCAL_WAIT_MESSAGE, LOCAL_WAIT_UNCONFIRMED,
                              NativeTurnFiles, hidden_console_kwargs, native_path, redact,
                              reply_fields, same_path, verify_project)
from .executor_contract import model_scoped_only
from .dispatch_contract import (COMPLETED, NOT_SENT, QUOTA_EXHAUSTED, RATE_LIMITED, UNKNOWN,
                                normalize_model_id)
from .run_control import popen
from .runtime_config import data_dir as _data_dir
from .session_gate import DEFAULT_GATE_TIMEOUT_S, acquire as _acquire_setup_slot

CANCEL_GRACE_SECONDS = 5
# 会话建立/模型/权限配置等元数据 RPC 的本地等待预算；session/prompt 仍由
# 订单的 timeout_s 或完成事件驱动，不受此值影响。
SESSION_RPC_TIMEOUT_S = 90
# 回读会话项目/模型状态；AGY 刚完成一轮后可能仍在收尾，短窗口拿不到状态，预算需放宽。
READBACK_TIMEOUT_S = 30
E_SESSION_SETUP_TIMEOUT = "E_SESSION_SETUP_TIMEOUT"
E_ACCOUNT_AUTH_REQUIRED = "E_ACCOUNT_AUTH_REQUIRED"
E_ACCOUNT_MODEL_UNAVAILABLE = "E_ACCOUNT_MODEL_UNAVAILABLE"
ACP_AUTH_REQUIRED = -32000
_VERIFICATION_REQUIRED_RE = re.compile(
    r"^(?:⚠\s*)?Verification Required(?:\s*[:：\-\n].{0,240})?$",
    re.IGNORECASE | re.DOTALL,
)

# 单模型限额/该模型未开通只认上游错误结构体的显式标记，不读自由文本、无全局正则层。

class AcpError(RuntimeError):
    def __init__(self, message: str, data=None, *, code=None):
        super().__init__(message)
        self.data = data if isinstance(data, dict) else {}
        self.code = code


class AcpWaitTimeout(AcpError):
    """单次本地等待预算耗尽：本次观察未确认，不是远端失败/停止的证据。"""

    def __init__(self, message: str, method: str | None = None):
        super().__init__(message)
        self.method = method


def _error_records(data: dict):
    yield data
    for name in ("error", "data", "details", "metadata"):
        children = data.get(name)
        for child in children if isinstance(children, list) else (children,):
            if isinstance(child, dict):
                yield from _error_records(child)


def _delay_seconds(raw) -> float | None:
    if type(raw) in (float, int):
        return raw if 0 < raw < float("inf") else None
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    unit_seconds = {"h": 3600, "m": 60, "s": 1, "ms": 0.001}
    parts = re.findall(r"(\d+(?:\.\d+)?)(ms|[hms])", text)
    if not parts or "".join(value + unit for value, unit in parts) != text:
        return None
    seconds = sum(float(value) * unit_seconds[unit] for value, unit in parts)
    return seconds if 0 < seconds < float("inf") else None


def account_restriction(data: dict) -> dict:
    records = list(_error_records(data))
    markers = {str(record.get(key) or "").casefold() for record in records
               for key in ("reason", "code", "error_code", "status")}
    if "validation_required" in markers or any(
            key in record for record in records for key in ("validation_url", "validationUrl")):
        fields = {"credentialStatus": "validation_required", "error_code": E_ACCOUNT_AUTH_REQUIRED,
                  "error": "Antigravity 要求完成账号验证"}
        for record in records:
            url = record.get("validation_url") or record.get("validationUrl")
            if isinstance(url, str):
                parsed = urlsplit(url)
                if parsed.scheme == "https" and parsed.hostname and not parsed.username:
                    fields["validationUrl"] = url
                    break
        return fields
    if markers & {"banned", "account_banned", "tos_violation", "account_disabled"}:
        return {"credentialStatus": "banned", "error_code": E_ACCOUNT_AUTH_REQUIRED,
                "error": "Antigravity 账号已被封禁"}
    if markers & {"unauthenticated", "unauthorized", "auth_required", "authentication_required"}:
        return {"credentialStatus": "authentication_required", "error_code": E_ACCOUNT_AUTH_REQUIRED}
    return {}


def quota_fields(data: dict, *, before_send: bool = False, native_active: bool = False) -> dict:
    records = list(_error_records(data))
    if not any(record.get("status") == "RESOURCE_EXHAUSTED"
               and record.get("error_code", record.get("code")) in (429, "429") for record in records):
        return {}
    unsent = not native_active and (before_send or data.get("requestAccepted") is False)
    rate_limited = any(record.get("reason") in ("RATE_LIMIT_EXCEEDED", "CONCURRENCY_LIMIT_EXCEEDED")
                       for record in records)
    fields = {"dispatchState": NOT_SENT if unsent else UNKNOWN, "httpStatus": 429,
              "error_code": RATE_LIMITED if rate_limited else QUOTA_EXHAUSTED,
              "quotaObserved": True, "quotaKind": "rate_limit" if rate_limited else "exhausted"}
    delays = []
    for record in records:
        for key in ("retryAt", "quotaResetTimeStamp", "nextResetAt", "resetsAt"):
            value = record.get(key)
            if type(value) in (str, int, float) and value:
                fields.setdefault("retryAt" if key == "quotaResetTimeStamp" else key, value)
        for key in ("retryAfterSeconds", "quotaResetDelay", "retryDelay"):
            if (delay := _delay_seconds(record.get(key))) is not None:
                delays.append(delay)
    if delays:
        fields["retryAfterSeconds"] = max(delays)
    if any(model_scoped_only(record) for record in records):
        fields["modelScopedLimit"] = True
        if not rate_limited:
            fields["error_code"] = E_ACCOUNT_MODEL_UNAVAILABLE
    return fields


class Acp:
    def __init__(self, command: list, cwd: Path, env: dict, io_log: Path):
        child = popen(
            command, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            **hidden_console_kwargs(),
        )
        self.transport = JsonLineSession(child, io_log)
        self.seq = 0
        self.denied_permissions: list = []

    def stderr_tail(self) -> str:
        return self.transport.stderr_preview()

    def _send(self, message):
        self.transport.send({"jsonrpc": "2.0", **message})

    def call(self, method, params, *, timeout: int | None = SESSION_RPC_TIMEOUT_S,
             observe=None, request_cancel=None):
        """单次 JSON-RPC 传输等待。timeout=None 无截止（完成驱动，等原生终态）；
        用户取消经 request_cancel 转发，取消后只留 CANCEL_GRACE_SECONDS 收尾窗口。"""
        self.seq += 1
        request_id = self.seq
        self._send({"id": request_id, "method": method, "params": params})
        deadline = None if timeout is None else time.monotonic() + timeout
        cancelling = False
        while True:
            if observe:
                observe(None)
            remaining = None if deadline is None else deadline - time.monotonic()
            if request_cancel and not cancelling and request_cancel():
                cancelling = True
                deadline = time.monotonic() + CANCEL_GRACE_SECONDS
                remaining = CANCEL_GRACE_SECONDS
            if remaining is not None and remaining <= 0:
                if cancelling:
                    raise AcpError("ACP 取消终态未确认")
                raise AcpWaitTimeout(f"{method} 响应超时", method)
            try:
                msg = self.transport.receive(timeout=0.25 if remaining is None else min(0.25, remaining))
            except queue.Empty:
                continue
            if msg is None:
                tail = self.stderr_tail()
                raise AcpError(f"ACP 连接已断开（stderr={tail[-300:]}）" if tail else "ACP 连接已断开")
            if "method" in msg:
                if "id" in msg:
                    if msg["method"] == "session/request_permission":
                        params = msg.get("params") or {}
                        options = params.get("options") or []
                        allowed = next((option.get("optionId") for option in options
                                        if isinstance(option, dict) and option.get("kind") == "allow_once"
                                        and option.get("optionId")), None)
                        outcome = ({"outcome": "selected", "optionId": allowed}
                                   if getattr(self, "permission_access", None) == "full" and allowed
                                   else {"outcome": "cancelled"})
                        if outcome == {"outcome": "cancelled"}:
                            tool_call = params.get("toolCall") or {}
                            self.denied_permissions.append(
                                {key: tool_call[key] for key in ("name", "title")
                                 if tool_call.get(key)})
                        self._send({"id": msg["id"], "result": {"outcome": outcome}})
                    else:
                        self._send({"id": msg["id"], "error": {"code": -32601, "message": "Unsupported by Butler"}})
                elif observe:
                    observe(msg)
                continue
            if msg.get("id") != request_id:
                continue
            if "error" in msg:
                error = msg["error"]
                if isinstance(error, dict):
                    raise AcpError(f"{method}: {redact(error.get('message'))}",
                                   error.get("data"), code=error.get("code"))
                raise AcpError(f"{method}: failed")
            result = msg.get("result")
            if not isinstance(result, dict):
                raise AcpError(f"{method}: 缺少结构化回执")
            return result

    def cancel(self, session_id):
        self._send({"method": "session/cancel", "params": {"sessionId": session_id}})

    def close(self):
        self.transport.close(grace=5)


def _project_path(client: Acp, native: str, cwd: Path) -> str | None:
    """按原生会话身份回读项目路径；file:// URI、/D:/ URI 与百分号转义统一归一。"""
    listed = client.call("session/list", {"cwd": str(cwd)}, timeout=READBACK_TIMEOUT_S)
    for item in listed.get("sessions", []):
        if item.get("sessionId") != native:
            continue
        path = native_path(item.get("cwd"))
        if path is not None:
            return str(path)
    return None


def _model_id(payload) -> str | None:
    """兼容 session 快照与 set_model 回执的模型回读形状。"""
    if not isinstance(payload, dict):
        return None
    models = payload.get("models")
    if isinstance(models, dict) and isinstance(models.get("currentModelId"), str):
        return models["currentModelId"]
    if isinstance(payload.get("currentModelId"), str):
        return payload["currentModelId"]
    return None


def _thought_level(session: dict) -> str | None:
    return next((option.get("currentValue") for option in session.get("configOptions", [])
                 if isinstance(option, dict) and option.get("id") == "thought_level"), None)


EFFORTS = ("low", "medium", "high", "xhigh", "max")


def split_model(model: str) -> tuple[str, str | None]:
    base, _, level = model.rpartition("-")
    return (base, level) if base and level in EFFORTS else (model, None)


def _with_stream_reply(receipt: dict) -> dict:
    reply = receipt.get("reply") or ""
    complete = receipt["dispatchState"] == COMPLETED and bool(reply.strip())
    return {**receipt, **reply_fields(reply, "stream", complete)}


def _native_model(session: dict, requested: str, effort: str) -> str | None:
    models = session.get("models", {})
    base, legacy = split_model(requested)
    variants = {}
    for row in models.get("availableModels", []):
        native = row.get("modelId")
        if isinstance(native, str):
            family, level = split_model(native)
            if family == base:
                variants[level] = native
    wanted = effort if effort != "product_default" else legacy
    if wanted and any(variants.keys() - {None}):
        return variants.get(wanted)
    if models.get("currentModelId") in variants.values():
        return models["currentModelId"]
    return variants.get(None) or variants.get("medium") or next(
        (variants[level] for level in EFFORTS if level in variants), None)


def run(command: list, env: dict, prompt: str, cwd: Path, run_dir: Path,
        profile: dict, timeout_s: int | None) -> dict:
    native = profile.get("nativeSessionId")
    receipt = {"accepted": False, "native_session_id": native,
               "dispatchState": "not_sent", "projectPath": None}
    client = None
    chunks = []
    sent_cancel = False
    cancel_reason = None
    native_active = False
    tool_or_thought_seen = False
    observed_update = None
    observed_mode = None
    last_heartbeat = 0.0
    files = NativeTurnFiles(run_dir)

    def state(phase: str):
        files.write_progress(state=phase, nativeSessionId=native, cancelForwarded=sent_cancel,
                             projectPath=receipt["projectPath"], lastNativeUpdate=observed_update,
                             observedAt=datetime.now(timezone.utc).isoformat())

    def request_cancel():
        # 只有用户停止请求才转发原生取消；本地等待预算耗尽不取消远端任务。
        nonlocal sent_cancel, cancel_reason, last_heartbeat
        if not files.cancel_requested():
            return False
        client.cancel(native)
        sent_cancel = True
        cancel_reason = "requested"
        state("cancel_requested")
        last_heartbeat = time.monotonic()
        return True

    def observe(message):
        nonlocal native_active, tool_or_thought_seen, observed_update, observed_mode, last_heartbeat
        if message and message.get("method") == "session/update":
            params = message.get("params", {})
            if params.get("sessionId") == native:
                update = params.get("update", {})
                observed_update = update.get("sessionUpdate")
                if observed_update in ("agent_message_chunk", "agent_thought_chunk", "tool_call", "tool_call_update"):
                    native_active = True
                if observed_update in ("agent_thought_chunk", "tool_call", "tool_call_update"):
                    tool_or_thought_seen = True
                if observed_update == "current_mode_update":
                    observed_mode = update.get("currentModeId")
                if observed_update == "agent_message_chunk":
                    content = update.get("content", {})
                    if content.get("type") == "text":
                        chunks.append(content.get("text") or "")
        now = time.monotonic()
        if now - last_heartbeat > 2:
            state("cancel_requested" if sent_cancel else "running")
            last_heartbeat = now

    gate = None
    def _prepare_native_session():
        nonlocal native
        initialized = client.call("initialize", {"protocolVersion": 1, "clientCapabilities": {},
                                                  "clientInfo": {"name": "guanjia", "version": "1"}})
        if initialized.get("protocolVersion") != 1:
            raise AcpError("ACP 协议版本不匹配")
        resume = bool(native)
        args = {"cwd": str(cwd), "mcpServers": []}
        if resume:
            if "resume" not in initialized.get("agentCapabilities", {}).get("sessionCapabilities", {}):
                raise AcpError("ACP 未声明原生恢复能力")
            args["sessionId"] = native
            receipt["projectPath"] = _project_path(client, native, cwd)
            if not same_path(receipt["projectPath"], cwd):
                raise AcpError("恢复前无法回读同一原生项目路径")
        session = client.call("session/resume" if resume else "session/new", args)
        if not session.get("sessionId") or (resume and session["sessionId"] != native):
            raise AcpError("原生会话身份未匹配")
        native = session["sessionId"]
        receipt["native_session_id"] = native
        effort = profile.get("effort", "product_default")
        model = _native_model(session, profile["model"], effort)
        if model is None:
            receipt["error_code"] = "E_ACCOUNT_MODEL_UNAVAILABLE"
            raise AcpError("请求模型未出现在原生目录中")
        receipt["selectedNativeModel"] = model
        effective = {}
        observed_model = _model_id(session)
        if observed_model != model:
            updated = client.call("session/set_model", {"sessionId": native, "modelId": model})
            observed_model = _model_id(updated) or observed_model
        if observed_model:
            effective["modelId"] = observed_model
        # The native session is loaded with the requested cwd. session/list
        # supplies the independent project readback once the first turn is stored.
        receipt["requestedProjectPath"] = str(cwd)
        mode = "accept-edits" if profile.get("access") != "full" else "default"
        if session.get("modes", {}).get("currentModeId") != mode:
            client.call("session/set_mode", {"sessionId": native, "modeId": mode})
        verified_effort = None
        if effort != "product_default":
            receipt["error_code"] = "E_NATIVE_EFFORT_UNVERIFIED"
            updated = client.call("session/set_config_option", {
                "sessionId": native, "configId": "thought_level", "value": effort,
            })
            verified_effort = _thought_level(updated)
            if verified_effort != effort:
                raise AcpError("Antigravity 未回读到请求的思考档，本轮未发送")
            receipt.pop("error_code")
            effective["thoughtLevelReadBack"] = verified_effort
        if effective:
            receipt["effectiveConfig"] = effective
        return args, model, mode, verified_effort, effective

    def _archive_native_turn(result, args, model, mode, verified_effort, effective):
        reason = result.get("stopReason")
        usage = result.get("usage")
        token_fields = ("inputTokens", "outputTokens", "cachedReadTokens",
                        "cachedWriteTokens", "thoughtTokens", "totalTokens")
        raw_reply = "".join(chunks)
        receipt.update(reply=redact(raw_reply), stopReason=reason,
                       usage={k: usage[k] for k in token_fields if isinstance(usage, dict)
                              and isinstance(usage.get(k), int)},
                       requestedPermissionMode=mode, cancelForwarded=sent_cancel,
                       effectivePermissionMode=observed_mode)
        if reason == "cancelled":
            receipt.update(dispatchState="cancelled", error_code="E_CANCELLED")
        elif reason == "end_turn" and not tool_or_thought_seen and _VERIFICATION_REQUIRED_RE.fullmatch(raw_reply.strip()):
            receipt.update(
                accepted=False,
                dispatchState=NOT_SENT,
                requestAccepted=False,
                credentialStatus="validation_required",
                error_code=E_ACCOUNT_AUTH_REQUIRED,
                error="Antigravity 要求完成账号验证（Verification Required）",
                reply="",
            )
        elif reason == "end_turn" and not tool_or_thought_seen and not raw_reply.strip():
            receipt.update(
                accepted=False,
                dispatchState=NOT_SENT,
                requestAccepted=False,
                error_code="E_BACKEND_TRANSIENT",
                error="Antigravity 未返回任何思考、工具调用或正文输出",
                reply="",
            )
        elif reason == "end_turn":
            receipt.update(accepted=True, dispatchState="completed")
        else:
            receipt["error_code"] = "E_NATIVE_TURN_INCOMPLETE"
        if receipt["dispatchState"] != NOT_SENT:
            try:
                # 续聊轮次发送前已核验过项目路径；完成后回读失败不得把它覆盖成 None。
                observed_path = _project_path(client, native, cwd)
                if observed_path:
                    receipt["projectPath"] = observed_path
                observed = client.call("session/resume", {**args, "sessionId": native}, timeout=READBACK_TIMEOUT_S)
                mode_readback = observed.get("modes", {}).get("currentModeId") or observed_mode
                receipt["effectivePermissionMode"] = mode_readback
                observed_model = _model_id(observed)
                if observed_model:
                    effective["modelId"] = observed_model
                thought = _thought_level(observed)
                if thought or verified_effort:
                    effective["thoughtLevelReadBack"] = thought or verified_effort
                if mode_readback:
                    effective["permissionMode"] = mode_readback
                if effective:
                    receipt["effectiveConfig"] = effective
            except (AcpError, OSError, ValueError) as exc:
                receipt["readbackError"] = {"exception": type(exc).__name__, "error": redact(str(exc))}
                if effective:
                    receipt["effectiveConfig"] = effective
        if client.denied_permissions:
            receipt["deniedPermissions"] = list(client.denied_permissions)
        verify_project(receipt, cwd, receipt["projectPath"])
        verification = receipt["verification"]
        observed_model = normalize_model_id((receipt.get("effectiveConfig") or {}).get("modelId"))
        verification["model"] = ("unverified" if not observed_model
                                 else "match" if observed_model == normalize_model_id(model) else "mismatch")
        receipt["modelVerified"] = verification["model"] == "match"
        if receipt["accepted"] and (verification["project"] != "match" or verification["model"] != "match"):
            warnings = []
            if verification["project"] != "match":
                warnings.append("原生项目路径未确认或与订单 cwd 不一致；执行已完成，续聊身份核验可能失败")
            if verification["model"] != "match":
                warnings.append("模型回读未确认或与请求不一致；配置符合性单独标注")
            receipt["warnings"] = warnings
        state(receipt["dispatchState"])

    try:
        # 会话建立闸非阻塞试探：若 2 个握手槽全忙，立即返回 E_BACKEND_QUEUED
        # 由上层队列释放 active_slots 后重排，避免占着并发槽位干等。
        try:
            gate = _acquire_setup_slot(
                Path(_data_dir()) / "locks",
                timeout_s=DEFAULT_GATE_TIMEOUT_S)
        except TimeoutError:
            receipt.update(
                accepted=False,
                dispatchState=NOT_SENT,
                error_code="E_BACKEND_QUEUED",
                isQueued=True,
                retryAfterSeconds=2,
                error="Antigravity 会话建立并发槽位已满，释放槽位等待重排",
            )
            state(NOT_SENT)
            return _with_stream_reply(receipt)
        client = Acp(command, cwd, env, run_dir / "native-io.log")
        client.permission_access = profile.get("access")
        args, model, mode, verified_effort, effective = _prepare_native_session()
        if files.cancel_requested():
            receipt.update(dispatchState="cancelled", error_code="E_CANCELLED_BEFORE_SEND")
            state("cancelled")
            return _with_stream_reply(receipt)
        gate.release()
        gate = None
        receipt["dispatchState"] = "unknown"
        result = client.call("session/prompt", {"sessionId": native, "prompt": [{"type": "text", "text": prompt}]},
                             timeout=timeout_s, observe=observe, request_cancel=request_cancel)
        _archive_native_turn(result, args, model, mode, verified_effort, effective)
    except (AcpError, OSError, ValueError) as exc:
        receipt.update(error=redact(str(exc)), reply=redact("".join(chunks)))
        if client and (tail := client.stderr_tail()):
            receipt["stderrTail"] = tail[-600:]
        if isinstance(exc, AcpWaitTimeout):
            phase = getattr(exc, "method", None)
            if phase:
                receipt["timeoutPhase"] = phase
            if receipt["dispatchState"] == NOT_SENT:
                receipt["error_code"] = E_SESSION_SETUP_TIMEOUT
                receipt["error"] = (f"会话建立阶段超时（{redact(str(exc))}）；本轮未发送，"
                                    "远端不会执行，可重新派工。")
            else:
                receipt.setdefault("error_code", LOCAL_WAIT_UNCONFIRMED)
                receipt["error"] = f"{LOCAL_WAIT_MESSAGE}（{redact(str(exc))}）"
        elif isinstance(exc, AcpError) and not sent_cancel:
            if exc.code is not None:
                receipt["nativeError"] = {"code": exc.code, "message": redact(str(exc))}
            receipt.update(quota_fields(exc.data, before_send=receipt["dispatchState"] == NOT_SENT,
                                        native_active=native_active))
            restriction = account_restriction(exc.data)
            if restriction:
                receipt.update(restriction)
            elif exc.code == ACP_AUTH_REQUIRED:
                receipt["error_code"] = E_ACCOUNT_AUTH_REQUIRED
        if sent_cancel and receipt["dispatchState"] == UNKNOWN:
            receipt.setdefault("error_code", "E_NATIVE_CANCEL_UNCONFIRMED")
        state(receipt["dispatchState"])
    finally:
        # 隔离 release 与 close，避免释放锁抛错导致 ACP 子进程泄漏
        try:
            if gate is not None:
                gate.release()
        finally:
            if client:
                client.close()
    if sent_cancel:
        receipt.update(cancelForwarded=True, cancelReason=cancel_reason)
    return _with_stream_reply(receipt)
