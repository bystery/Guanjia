"""Antigravity ACP transport for managed native turns."""
from __future__ import annotations

import json
import logging
import queue
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from .backend_runtime import (LOCAL_WAIT_MESSAGE, LOCAL_WAIT_UNCONFIRMED, NO_WINDOW,
                              native_path, redact, same_path)
from .dispatch_contract import (COMPLETED, NOT_SENT, QUOTA_EXHAUSTED, QUOTA_PROMPT_REPLY_WARNING,
                                RATE_LIMITED, UNKNOWN,
                                detect_quota_prompt_reply, normalize_model_id)
from .runtime_config import data_dir as _data_dir
from .session_gate import DEFAULT_GATE_TIMEOUT_S, acquire as _acquire_setup_slot
from .storage import write_json

CANCEL_GRACE_SECONDS = 5
# 会话建立/模型/权限配置等元数据 RPC 的本地等待预算；session/prompt 仍由
# 订单的 timeout_s 或完成事件驱动，不受此值影响。
SESSION_RPC_TIMEOUT_S = 90
# 回读会话项目/模型状态；AGY 刚完成一轮后可能仍在收尾，短窗口拿不到状态，预算需放宽。
READBACK_TIMEOUT_S = 30
E_SESSION_SETUP_TIMEOUT = "E_SESSION_SETUP_TIMEOUT"
E_ACCOUNT_AUTH_REQUIRED = "E_ACCOUNT_AUTH_REQUIRED"
E_ACCOUNT_MODEL_UNAVAILABLE = "E_ACCOUNT_MODEL_UNAVAILABLE"
LOGGER = logging.getLogger(__name__)

# 单模型限额/该模型未开通只认上游错误结构体的显式标记，不读自由文本、无全局正则层。
_MODEL_SCOPE_FLAGS = ("modelScopedLimit", "modelScoped", "perModelLimit")
_MODEL_SCOPE_CODES = frozenset({"model_rate_limited", "model_quota_exceeded",
                                "model_not_available", "e_model_not_allowed",
                                "e_account_model_unavailable"})


def _model_scoped_only(data: dict) -> bool:
    return (any(data.get(key) is True for key in _MODEL_SCOPE_FLAGS)
            or any(str(data.get(key) or "").casefold() in _MODEL_SCOPE_CODES
                   for key in ("code", "providerCode", "providerBusinessCode", "reason")))


class AcpError(RuntimeError):
    def __init__(self, message: str, data=None):
        super().__init__(message)
        self.data = data if isinstance(data, dict) else {}


class AcpWaitTimeout(AcpError):
    """单次本地等待预算耗尽：本次观察未确认，不是远端失败/停止的证据。"""

    def __init__(self, message: str, method: str | None = None):
        super().__init__(message)
        self.method = method


def _auth_refused(exc: AcpError) -> bool:
    text = str(exc).casefold()
    return "authentication" in text or "unauthorized" in text


def quota_fields(data: dict, *, before_send: bool = False, native_active: bool = False) -> dict:
    status = data.get("status")
    code = data.get("error_code", data.get("code"))
    if status != "RESOURCE_EXHAUSTED" or code not in (429, "429"):
        return {}
    unsent = not native_active and (before_send or data.get("requestAccepted") is False)
    rate_limited = data.get("reason") == "RATE_LIMIT_EXCEEDED"
    fields = {"dispatchState": NOT_SENT if unsent else UNKNOWN,
              "error_code": RATE_LIMITED if rate_limited else QUOTA_EXHAUSTED,
              "quotaObserved": True,
              "quotaKind": "rate_limit" if rate_limited else "exhausted"}
    if type(data.get("retryAfterSeconds")) in (int, float):
        fields["retryAfterSeconds"] = data["retryAfterSeconds"]
    if isinstance(data.get("retryAt"), str):
        fields["retryAt"] = data["retryAt"]
  # 单模型限额/该模型未开通：折叠成统一契约标准错误码（归类 model_unavailable），
  # 不再用全局正则文本层改写自由文本；上游给出的 retryAt 已在上方原样透传。
    if _model_scoped_only(data):
        fields.update(error_code=E_ACCOUNT_MODEL_UNAVAILABLE, quotaKind="exhausted",
                      modelScopedLimit=True)
    return fields


class Acp:
    def __init__(self, command: list, cwd: Path, env: dict):
        self.child = subprocess.Popen(
            command, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
            creationflags=NO_WINDOW,
        )
        self.pending = queue.Queue()
        self.seq = 0
        # accept-edits 档被自动拒绝的权限请求留痕：end_turn 空回复的根因证据，
        # 没有它"命令被拒后 CLI 静默收轮"会被误诊成回复提取失败。
        self.denied_permissions: list = []
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        try:
            for line in self.child.stdout:
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    self.pending.put(msg)
        finally:
            self.pending.put(None)

    def _send(self, message):
        self.child.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.child.stdin.flush()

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
                msg = self.pending.get(timeout=0.25 if remaining is None else min(0.25, remaining))
            except queue.Empty:
                continue
            if msg is None:
                raise AcpError("ACP 连接已断开")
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
                    raise AcpError(f"{method}: {redact(error.get('message'))}", error.get("data"))
                raise AcpError(f"{method}: failed")
            result = msg.get("result")
            if not isinstance(result, dict):
                raise AcpError(f"{method}: 缺少结构化回执")
            return result

    def cancel(self, session_id):
        self._send({"method": "session/cancel", "params": {"sessionId": session_id}})

    def close(self):
        try:
            self.child.stdin.close()
        except OSError:
            pass
        try:
            self.child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.child.kill()  # Only the ACP process this runner spawned.
            self.child.wait()
        self.reader.join(timeout=1)
        self.child.stdout.close()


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


def _verification(receipt: dict, requested_model: str, cwd: Path) -> dict:
    project = receipt.get("projectPath")
    if project is None:
        project_status = "unverified"
    elif same_path(project, cwd):
        project_status = "match"
    else:
        project_status = "mismatch"
    observed_model = (receipt.get("effectiveConfig") or {}).get("modelId")
    if not isinstance(observed_model, str) or not observed_model.strip():
        model_status = "unverified"
    elif normalize_model_id(observed_model) == normalize_model_id(requested_model):
        model_status = "match"
    else:
        model_status = "mismatch"
    return {"project": project_status, "model": model_status}


def _thought_level(session: dict) -> str | None:
    return next((option.get("currentValue") for option in session.get("configOptions", [])
                 if isinstance(option, dict) and option.get("id") == "thought_level"), None)


EFFORTS = ("low", "medium", "high", "xhigh", "max")


def split_model(model: str) -> tuple[str, str | None]:
    base, _, level = model.rpartition("-")
    return (base, level) if base and level in EFFORTS else (model, None)


def _reply_contract(receipt: dict) -> dict:
    """流式累计回复统一四字段；仅 completed 且正文非空算完整回复。"""
    reply = receipt.get("reply") or ""
    complete = receipt.get("dispatchState") == COMPLETED and bool(reply.strip())
    return {**receipt, "replyComplete": complete,
            "replySource": "stream" if reply else "none",
            "partialReply": bool(reply) and not complete, "streamChars": len(reply)}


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
    observed_update = None
    observed_mode = None
    last_heartbeat = 0.0
    progress_write_failed = False

    def state(phase: str):
        nonlocal progress_write_failed
        try:
            write_json(run_dir / "native-turn.json", {
                "state": phase, "nativeSessionId": native, "cancelForwarded": sent_cancel,
                "projectPath": receipt["projectPath"], "lastNativeUpdate": observed_update,
                "observedAt": datetime.now(timezone.utc).isoformat(),
            })
        except OSError as exc:
            if not progress_write_failed:
                LOGGER.warning("AGY progress snapshot unavailable: %s", redact(str(exc)))
                progress_write_failed = True

    def request_cancel():
  # 只有用户停止请求才转发原生取消；本地等待预算耗尽不取消远端任务。
        nonlocal sent_cancel, cancel_reason, last_heartbeat
        if not (run_dir / "cancel-request.json").is_file():
            return False
        client.cancel(native)
        sent_cancel = True
        cancel_reason = "requested"
        state("cancel_requested")
        last_heartbeat = time.monotonic()
        return True

    def observe(message):
        nonlocal native_active, observed_update, observed_mode, last_heartbeat
        if message and message.get("method") == "session/update":
            params = message.get("params", {})
            if params.get("sessionId") == native:
                update = params.get("update", {})
                observed_update = update.get("sessionUpdate")
                if observed_update in ("agent_message_chunk", "agent_thought_chunk", "tool_call", "tool_call_update"):
                    native_active = True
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
        receipt.update(reply=redact("".join(chunks)), stopReason=reason,
                       usage={k: usage[k] for k in token_fields if isinstance(usage, dict)
                              and isinstance(usage.get(k), int)},
                       requestedPermissionMode=mode, cancelForwarded=sent_cancel,
                       effectivePermissionMode=observed_mode)
        if reason == "cancelled":
            receipt.update(dispatchState="cancelled", error_code="E_CANCELLED")
        elif reason == "end_turn":
            receipt.update(accepted=True, dispatchState="completed")
        else:
            receipt["error_code"] = "E_NATIVE_TURN_INCOMPLETE"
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
        except (AcpError, OSError, ValueError):
            if effective:
                receipt["effectiveConfig"] = effective
        if receipt["accepted"] and not receipt["reply"].strip():
            receipt.update(accepted=False, error_code="E_NATIVE_REPLY_UNVERIFIED")
            if client.denied_permissions:
                receipt.update(error_code="E_NATIVE_PERMISSION_DENIED",
                               deniedPermissions=list(client.denied_permissions))
  # 三事实分离：end_turn 是执行完成的事实，dispatchState 保持 completed
  # （unknown 会把 accepted=False+completed 的轮次误判成"终态未确认"，
  # 卡死续聊链）；空回复的根因（如 accept-edits 档自动拒绝权限请求后
  # CLI 不带文本收轮）由 deniedPermissions 证据与 error_code 如实承载。
        verification = _verification(receipt, model, cwd)
        receipt["verification"] = verification
        receipt["projectVerified"] = verification["project"] == "match"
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
      # 会话建立并发闸：多路并发派工同时进入 spawn→initialize→session/new 握手
      # 会集体撞 E_SESSION_SETUP_TIMEOUT；跨进程 2 槽位把
      # 同时建会话的进程数压到上限、其余排队递补。只包建立阶段（秒级），绝不包
      # prompt 执行。闸等待超时转 AcpWaitTimeout(method="session-gate")——裸
      # TimeoutError 是 OSError 子类，不转会被下方 except 误标成本地等待类错误，
      # 且 dispatchState 仍是 not_sent，正好落入 E_SESSION_SETUP_TIMEOUT 语义。
        try:
          # 闸目录放 data_dir()/locks（不放 runs_root——inflight 扫描与 GC
          # 的保留名单只认 runs 根下的已知非 run 目录，锁文件混进去是跨模块污染）。
          # GUANJIA_DATA_DIR 由 launch_mcp/_runner_extra_env 统一注入，跨进程同根。
            gate = _acquire_setup_slot(
                Path(_data_dir()) / "locks",
                timeout_s=DEFAULT_GATE_TIMEOUT_S)
        except TimeoutError as exc:
            raise AcpWaitTimeout("会话建立并发闸等待超时（槽位全忙）：%s" % exc,
                                 method="session-gate") from exc
        client = Acp(command, cwd, env)
        client.permission_access = profile.get("access")
        args, model, mode, verified_effort, effective = _prepare_native_session()
        if (run_dir / "cancel-request.json").is_file():
            receipt.update(dispatchState="cancelled", error_code="E_CANCELLED_BEFORE_SEND")
            state("cancelled")
            return _reply_contract(receipt)
        gate.release()
        gate = None
        receipt["dispatchState"] = "unknown"
        result = client.call("session/prompt", {"sessionId": native, "prompt": [{"type": "text", "text": prompt}]},
                             timeout=timeout_s, observe=observe, request_cancel=request_cancel)
        _archive_native_turn(result, args, model, mode, verified_effort, effective)
    except (AcpError, OSError, ValueError) as exc:
        receipt.update(error=redact(str(exc)), reply=redact("".join(chunks)))
        if isinstance(exc, AcpWaitTimeout):
            phase = getattr(exc, "method", None)
            if phase:
                receipt["timeoutPhase"] = phase
            if receipt["dispatchState"] == NOT_SENT:
  # 发送前（initialize/session-new/resume/set-model 等）超时：本轮未发送，
  # 远端不会产生本轮执行，正确动作是重新派工而不是“继续查询同一 runId”。
                receipt["error_code"] = E_SESSION_SETUP_TIMEOUT
                receipt["error"] = (f"会话建立阶段超时（{redact(str(exc))}）；本轮未发送，"
                                    "远端不会执行，可重新派工。")
            else:
                receipt.setdefault("error_code", LOCAL_WAIT_UNCONFIRMED)
                receipt["error"] = f"{LOCAL_WAIT_MESSAGE}（{redact(str(exc))}）"
        elif isinstance(exc, AcpError) and not sent_cancel:
            receipt.update(quota_fields(exc.data, before_send=receipt["dispatchState"] == NOT_SENT,
                                        native_active=native_active))
            if receipt["dispatchState"] == NOT_SENT and _auth_refused(exc):
              # 服务端在会话建立期拒绝本账号凭据（本机凭据文件与摘要可能完好）：
              # 不标 error_code 时 rotation 的账号拒绝名单（_ACCOUNT_REFUSALS）
              # 接不住，坏账号会吃满整轮而不会换号重试。
                receipt["error_code"] = E_ACCOUNT_AUTH_REQUIRED
        if sent_cancel and receipt["dispatchState"] == UNKNOWN:
            receipt.setdefault("error_code", "E_NATIVE_CANCEL_UNCONFIRMED")
        state(receipt["dispatchState"])
    finally:
      # release 与 close 各自隔离——release 若抛 OSError 不能跳过
      # client.close()，否则刚拉起的 ACP 子进程泄漏成孤儿。
        try:
            if gate is not None:
                gate.release()  # 建立中途异常/取消早退：闸必释放（持锁进程退出 OS 兜底，幂等双保险）
        finally:
            if client:
                client.close()
    if sent_cancel:
        receipt.update(cancelForwarded=True, cancelReason=cancel_reason)
  # 配额假完成检出（与 backend_browser._receipt 的 completed 分支同构）：
  # end_turn 已是送达+执行完成的事实——accepted/dispatchState 一律不改；仅当
  # completed 回执的 reply 是配额/订阅罐头提示时，标注 deliveryUncertain +
  # deliveryUncertainty 并在 warnings 追加中文指引，交主控核对 reply 全文后
  # 处置，不当成功验收。放在唯一出口（try/except 之后）：completed 后回读
  # 失败等异常路径不漏检；verification warnings（上方整体覆盖写）之后追加不丢失。
    if receipt.get("dispatchState") == COMPLETED:
        uncertainty = detect_quota_prompt_reply(receipt.get("reply"))
        if uncertainty is not None:
            receipt["deliveryUncertain"] = True
            receipt["deliveryUncertainty"] = uncertainty
            receipt["warnings"] = [*(receipt.get("warnings") or []),
                                   QUOTA_PROMPT_REPLY_WARNING]
    return _reply_contract(receipt)
