"""CatPaw native HTTP/SSE server session runner for Miaoshou."""
from __future__ import annotations

from collections import deque
import http.client
import json
import logging
import os
from pathlib import Path
import queue
import re
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid

from .backend_runtime import (
    NO_WINDOW,
    NativeTurnFiles,
    attach_facts,
    redact,
    reply_fields,
    same_path,
    timeout_receipt,
    verify_project,
)
from .dispatch_contract import QUOTA_EXHAUSTED, RATE_LIMITED, UNKNOWN, not_sent_refusal
from .miaoshou_account import resolve_account_token
from .miaoshou_login import AGENT_BASE, identity_digest
from .process_identity import end_process
from .run_control import popen
from .storage import write_atomic_text, write_json

_STARTUP_TIMEOUT_S = 20.0
_CANCEL_RESULT_TIMEOUT_S = 20.0
_SHUTDOWN_GRACE_S = 4.0
_CANCEL_REASONS = frozenset(("aborted", "stopped", "cancelled", "canceled"))
_STRIP_ENV_KEYS = frozenset({
    "CATPAW_API_KEY",
    "CATPAW_AUTH_TOKEN",
    "CATPAW_BASE_URL",
    "CATPAW_CONFIG_CONTENT",
    "CATPAW_COOKIE",
    "CATPAW_CUSTOM_HEADERS",
    "CATPAW_DATA_HOME",
    "CATPAW_DIR",
    "CATPAW_DONT_INHERIT_ENV",
    "CATPAW_ENV_FILE",
    "CATPAW_HOME",
    "CATPAW_MODEL",
    "CATPAW_OAUTH_TOKEN",
    "CATPAW_REQUEST_HEADERS",
    "CATPAW_SERVER_URL",
    "CATPAW_TOKEN",
    "CATPAW_USER_ID",
})
_AUTH_CODES = frozenset({"2003010001", "2003010002", "2003020001", "401", "403", "30002"})
_MODEL_MISSING_CODES = frozenset({"2004020003"})
_RATE_LIMIT_CODES = frozenset({"2004020002", "429"})
_QUOTA_CODES = frozenset({QUOTA_EXHAUSTED, "quota_exhausted", "insufficient_quota"})


def permission_mode_for(access: str) -> str:
    """Map Guanjia access tier to native catpaw-cli permissionMode."""
    return "unsafeBypassPermissions" if access == "full" else "acceptEdits"


def _isolated_env(profile_dir: Path, temp_home: Path, logs_dir: Path, token: str) -> dict[str, str]:
    base = {key: value for key, value in os.environ.items() if key.upper() not in _STRIP_ENV_KEYS}
    config = {
        "cookie": f"X-Passport-Token={token}",
        "authTokens": {"x-passport-token": token},
        "baseURL": AGENT_BASE,
        "env": "prod",
        "mode": "external",
        "source": "catpaw-app",
        "dataFolderName": ".meituan-catpaw",
        "enableAskQuestion": False,
        "enableLogReport": False,
        "enableMetricsReport": False,
        "logger": {"logDir": str(logs_dir), "fileLevel": "info"},
    }
    return {
        **base,
        "HOME": str(profile_dir),
        "USERPROFILE": str(profile_dir),
        "CATPAW_HOME": str(temp_home),
        "CATPAW_DIR": ".meituan-catpaw",
        "CATPAW_DATA_HOME": str(profile_dir / ".meituan-catpaw" / "data"),
        "CATPAW_LOG_DIR": str(logs_dir),
        "CATPAW_CONFIG_CONTENT": json.dumps(config, ensure_ascii=False),
        "CATPAW_MANAGED_PARENT_LIFELINE": "stdin",
        "CATPAW_ENABLE_LOG_REPORT": "0",
        "CATPAW_ENABLE_METRICS_REPORT": "0",
        "CATPAW_LOG_REPORT_LEVEL": "silent",
    }


class _ReplyAccumulator:
    """Track chunked SSE deltas alongside authoritative model_end messages."""

    def __init__(self) -> None:
        self._order: list[str] = []
        self._segments: dict[str, str] = {}
        self._superseded: set[str] = set()
        self._authoritative: dict[str, bool] = {}
        self._generation = 0
        self._anonymous = 0

    def add(self, key: str | None, text: str, *, append: bool, authoritative: bool = False) -> bool:
        if not text:
            return False
        if authoritative:
            self._superseded.add(f"__stream__-{self._generation}")
            if not key or key == "__stream__":
                self._anonymous += 1
                key = f"authoritative-{self._anonymous}"
        elif not key or key == "__stream__":
            key = f"__stream__-{self._generation}"
        self._segments[key] = self._segments.get(key, "") + text if append else text
        self._authoritative.pop(key, None)
        self._authoritative[key] = authoritative
        if key not in self._order:
            self._order.append(key)
        if authoritative:
            self._generation += 1
        return True

    def tool_boundary(self) -> None:
        self._authoritative.clear()
        self._generation += 1

    def text(self) -> str:
        return "\n".join(self._segments[k] for k in self._order if k not in self._superseded)

    def final_message(self) -> tuple[str, bool]:
        for key in reversed(self._authoritative):
            if key not in self._superseded:
                return self._segments[key], self._authoritative[key]
        return "", False


def _assistant_text_from_message(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(
        block["text"]
        for block in content
        if isinstance(block, dict) and block.get("type") in ("text", "output_text")
        and isinstance(block.get("text"), str)
    )


class _CatpawServerProcess:
    """Own the local catpaw-cli.exe server lifecycle, stdio log scrubbing, and HTTP helpers."""

    def __init__(self, executable: str, cwd: Path, env: dict[str, str], io_log: Path) -> None:
        self.io_log = io_log
        self._log_lock = threading.Lock()
        self._stderr: deque[str] = deque(maxlen=64)
        self._port: int | None = None
        self._port_ready = threading.Event()
        self.proc = popen(
            [executable, "server", "--host", "127.0.0.1", "-p", "0", "--env", "prod"],
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=NO_WINDOW,
            start_new_session=os.name != "nt",
        )
        self._threads = (
            threading.Thread(target=self._pump_stdout, daemon=True),
            threading.Thread(target=self._pump_stderr, daemon=True),
        )
        for thread in self._threads:
            thread.start()

    def _log(self, tag: str, line: str) -> None:
        cleaned = redact(line.rstrip("\r\n"))
        if not cleaned:
            return
        with self._log_lock:
            with self.io_log.open("a", encoding="utf-8") as handle:
                handle.write(f"[{tag}] {cleaned}\n")

    def log_event(self, payload: dict) -> None:
        with self._log_lock:
            with self.io_log.open("a", encoding="utf-8") as handle:
                handle.write("[SSE] " + redact(json.dumps(payload, ensure_ascii=False)) + "\n")

    def _pump_stdout(self) -> None:
        assert self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                self._log("OUT", line)
                if self._port is None:
                    match = re.search(r"https?://(?:127\.0\.0\.1|localhost):(\d+)", line)
                    if match:
                        self._port = int(match.group(1))
                        self._port_ready.set()
        finally:
            self._port_ready.set()

    def _pump_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            self._stderr.append(line[:2000])
            self._log("ERR", line)

    def stderr_preview(self) -> str:
        return redact("".join(self._stderr))

    def wait_port(self, timeout_s: float, cancel_check) -> int | None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._port is not None:
                return self._port
            if self.proc.poll() is not None or cancel_check():
                return self._port
            self._port_ready.wait(timeout=min(0.2, max(0.01, deadline - time.monotonic())))
        return self._port

    def request_json(self, method: str, path: str, body: dict | None = None, *, timeout: float = 10.0) -> dict:
        if self._port is None:
            raise OSError("CatPaw local server port unavailable")
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(f"http://127.0.0.1:{self._port}{path}", data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(2_000_000).decode("utf-8", "replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read(4096).decode("utf-8", "replace")
            raise OSError(f"{method} {path} HTTP {exc.code}: {redact(err_body)}") from exc

    def close(self, *, graceful: bool) -> str | None:
        try:
            if graceful and self.proc.stdin and not self.proc.stdin.closed:
                frame = json.dumps({"type": "catpaw_shutdown_request", "source": "guanjia"}) + "\n"
                self.proc.stdin.write(frame)
                self.proc.stdin.flush()
                self.proc.stdin.close()
                deadline = time.monotonic() + _SHUTDOWN_GRACE_S
                while time.monotonic() < deadline:
                    if self.proc.poll() is not None:
                        return None
                    time.sleep(0.05)
        except OSError:
            pass
        return end_process(self.proc)


class _SseStream:
    """Dedicated daemon reader pumping /v2/conversation/:id/events into a queue."""

    def __init__(self, port: int, conv_id: str, server: _CatpawServerProcess) -> None:
        self.events: queue.SimpleQueue[dict | None] = queue.SimpleQueue()
        self.ready = threading.Event()
        self.connect_error: str | None = None
        self._closed = threading.Event()
        self._sock: socket.socket | None = None
        self._conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10.0)
        self._thread = threading.Thread(target=self._run, args=(conv_id, server), daemon=True)
        self._thread.start()

    def _run(self, conv_id: str, server: _CatpawServerProcess) -> None:
        try:
            self._conn.request("GET", f"/v2/conversation/{conv_id}/events", headers={"Accept": "text/event-stream"})
            self._sock = self._conn.sock
            resp = self._conn.getresponse()
            if resp.status >= 400:
                self.connect_error = f"SSE HTTP {resp.status}"
                self.ready.set()
                return
            raw_sock = getattr(getattr(resp.fp, "raw", None), "_sock", None)
            if raw_sock is not None:
                self._sock = raw_sock
            if self._sock is not None:
                self._sock.settimeout(None)
            while not self._closed.is_set():
                raw = resp.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data: "):
                    continue
                try:
                    event = json.loads(line[6:])
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                server.log_event(event)
                if event.get("type") == "ready":
                    self.ready.set()
                    continue
                self.events.put(event)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            if not self._closed.is_set():
                self.connect_error = redact(str(exc))
        finally:
            self.ready.set()
            self.events.put(None)

    def close(self) -> None:
        self._closed.set()
        sock = self._sock or self._conn.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        try:
            self._conn.close()
        except OSError:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=1.5)


def _format_provider_model_alias(name: str) -> str | None:
    low = name.strip().casefold()
    if low in ("haiku", "sonnet", "opus"):
        return low
    match = re.fullmatch(r"claude-(opus|haiku|sonnet)-(\d+)-(\d+)", low)
    if match:
        family, major, minor = match.groups()
        return f"claude-{family}-{major}.{minor}"
    return None


def _resolve_model_type(server: _CatpawServerProcess, requested_model: str, offer: dict) -> tuple[int | None, str | None]:
    offer_type = offer.get("modelType")
    if type(offer_type) is int:
        return offer_type, None
    cleaned = requested_model.strip()
    if cleaned.isdigit():
        return int(cleaned), None
    if cleaned.casefold() == "auto":
        return 0, None
    try:
        rpc = server.request_json("POST", "/api", {
            "jsonrpc": "2.0", "method": "agent.getAvailableModels", "id": "models"
        }, timeout=10.0)
    except OSError:
        return None, "未能从 Miaoshou CLI 读取模型映射，请先在面板刷新模型目录"
    rows = rpc.get("result")
    if not isinstance(rows, list):
        return None, "Miaoshou CLI 返回了无效的模型列表"
    low = cleaned.casefold()
    alias = _format_provider_model_alias(cleaned)
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("modelTypeName") or "").strip().casefold()
        model_type = row.get("modelType")
        if type(model_type) is not int:
            continue
        if name == low or (alias and alias in name):
            return model_type, None
    return None, f"Miaoshou 账号当前无权使用或未发现模型：{requested_model}"


def _classify_agent_error(err_data: dict, *, work_started: bool) -> dict:
    code = str(err_data.get("code") or err_data.get("unifyCode") or "").strip()
    error_code = str(err_data.get("error_code") or "").strip()
    message = redact(str(err_data.get("error") or err_data.get("message") or "CatPaw 执行失败"))
    raw_status = err_data.get("httpStatus") if err_data.get("httpStatus") is not None else err_data.get("status")
    http_status = (
        int(str(raw_status).strip())
        if isinstance(raw_status, (int, str)) and not isinstance(raw_status, bool) and str(raw_status).strip().isdigit()
        else None
    )
    state_fields = {} if work_started else {"dispatchState": "not_sent", "requestAccepted": False}

    if code in _AUTH_CODES or http_status in (401, 403):
        return {**state_fields, "error_code": "E_ACCOUNT_AUTH_REQUIRED", "error": message,
                "httpStatus": http_status if http_status in (401, 403) else 401}
    if code in _MODEL_MISSING_CODES:
        return {**state_fields, "error_code": "E_ACCOUNT_MODEL_UNAVAILABLE", "error": message}
    if code in _RATE_LIMIT_CODES or http_status == 429:
        return {**state_fields, "error_code": RATE_LIMITED, "httpStatus": 429,
                "quotaObserved": True, "quotaKind": "rate_limit", "error": message}
    if code in _QUOTA_CODES or error_code in _QUOTA_CODES or err_data.get("quotaKind") == "exhausted":
        return {**state_fields, "error_code": QUOTA_EXHAUSTED,
                "quotaObserved": True, "quotaKind": "exhausted", "error": message}
    return {**state_fields, "error_code": "E_MIAOSHOU_AGENT_ERROR", "providerErrorCode": code or None, "error": message}


def _extract_usage(context_info: dict | None) -> dict:
    if not isinstance(context_info, dict):
        return {}
    usage = context_info.get("usage") if isinstance(context_info.get("usage"), dict) else {}
    out = {}
    for src, dst in (("promptTokens", "input_tokens"), ("completionTokens", "output_tokens"),
                     ("cacheReadTokens", "cache_read_tokens"), ("cacheWriteTokens", "cache_write_tokens")):
        if type(usage.get(src)) in (int, float):
            out[dst] = usage[src]
    if type(context_info.get("totalUsageTokens")) in (int, float):
        out["total_tokens"] = context_info["totalUsageTokens"]
    return out


def _read_observed_project(server: _CatpawServerProcess, conv_id: str) -> str | None:
    try:
        info = server.request_json("GET", f"/v2/conversation/{conv_id}/directories", timeout=5.0)
    except OSError:
        return None
    if isinstance(info, dict):
        for key in ("currentDirectory", "primaryDirectory", "workingDirectory", "directory"):
            val = info.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _interruption_detail(interrupt: dict) -> str:
    tools = []
    for item in interrupt.get("pendingConfirmTools") or ():
        if isinstance(item, dict) and item.get("toolName"):
            tools.append(str(item["toolName"]))
    reason = str(interrupt.get("reason") or "confirmation_required")
    if tools:
        return f"acceptEdits 模式等待工具确认（{', '.join(tools)}），无法自动继续"
    return f"妙手会话进入交互中断（{reason}），无人工交互通道"


class _TurnOutcome:
    """Mutable SSE observation state for a single CatPaw server turn."""

    def __init__(self, started: float, deadline: float | None, run_dir: Path) -> None:
        self.started = started
        self.deadline = deadline
        self.run_dir = run_dir
        self.stream = _ReplyAccumulator()
        self.seen_model: str | None = None
        self.model_type: int | None = None
        self.observed_project: str | None = None
        self.active = False
        self.work_started = False
        self.tool_used = False
        self.end_event: dict | None = None
        self.error_event: dict | None = None
        self.interrupt_event: dict | None = None
        self.cancel_at: float | None = None
        self.cancel_forwarded = False
        self.cancel_stopped = False
        self.timed_out = False
        self.context_info: dict | None = None
        self.local_stop: str | None = None
        self._write_errors: set[str] = set()

    def persist_reply(self) -> None:
        try:
            write_atomic_text(self.run_dir / "native-reply.txt", redact(self.stream.text()))
        except OSError as exc:
            if "reply" not in self._write_errors:
                self._write_errors.add("reply")
                logging.getLogger(__name__).warning("Miaoshou partial reply write error: %s", redact(str(exc)))


def _drive_sse_turn(
    server: _CatpawServerProcess,
    sse: _SseStream,
    files: NativeTurnFiles,
    conv_id: str,
    state: _TurnOutcome,
) -> None:
    last_progress = time.monotonic()
    while True:
        now = time.monotonic()
        if state.deadline is not None and now >= state.deadline and state.cancel_at is None:
            state.timed_out = True
            return
        if state.cancel_at is None and files.cancel_requested():
            state.cancel_at = now
            try:
                server.request_json("POST", f"/v2/conversation/{conv_id}/stop", {}, timeout=5.0)
                state.cancel_forwarded = True
            except OSError:
                state.cancel_forwarded = False
            files.write_progress(
                state="cancel_requested", nativeSessionId=conv_id,
                cancelForwarded=state.cancel_forwarded, projectPath=state.observed_project,
            )
        if state.cancel_at is not None and now - state.cancel_at > _CANCEL_RESULT_TIMEOUT_S:
            return
        if now - last_progress >= 2.0:
            files.write_progress(
                state="cancel_requested" if state.cancel_at else "running",
                nativeSessionId=conv_id, cancelForwarded=state.cancel_forwarded,
                projectPath=state.observed_project,
            )
            last_progress = now
        try:
            event = sse.events.get(timeout=0.25)
        except queue.Empty:
            if server.proc.poll() is not None:
                return
            continue
        if event is None:
            return
        kind = event.get("type")
        data = event.get("data") if isinstance(event.get("data"), dict) else event
        parent_conv = event.get("parentConversationId") or data.get("parentConversationId")
        if parent_conv and parent_conv != conv_id:
            continue
        if kind == "agent_start":
            state.active = True
            if data.get("model") is not None:
                state.seen_model = str(data["model"])
        elif kind == "turn_start":
            state.work_started = True
        elif kind == "retry" and not state.work_started and data.get("scope") == "auth_refresh":
            err = data.get("error") if isinstance(data.get("error"), dict) else {}
            if err.get("name") == "AuthError" or str(err.get("unifyCode") or "") in _AUTH_CODES:
                try:
                    server.request_json("POST", f"/v2/conversation/{conv_id}/stop", {}, timeout=3.0)
                except OSError:
                    pass
                state.error_event = {
                    "code": str(err.get("unifyCode") or err.get("code") or "2003010001"),
                    "error": err.get("message") or "妙手登录凭据无效或已过期，请重新登录",
                    "httpStatus": 401,
                }
                return
        elif kind == "model_chunk":
            state.active = True
            state.work_started = True
            delta = data.get("content")
            if isinstance(delta, str) and delta:
                msg_id = data.get("messageId")
                if state.stream.add(str(msg_id) if msg_id else None, delta, append=True):
                    state.persist_reply()
            if isinstance(data.get("contextInfo"), dict):
                state.context_info = data["contextInfo"]
        elif kind == "model_end":
            state.active = True
            state.work_started = True
            msg = data.get("message")
            if isinstance(msg, dict):
                msg_id = data.get("messageId") or msg.get("messageId")
                text = _assistant_text_from_message(msg)
                if text and state.stream.add(str(msg_id) if msg_id else None, text,
                                             append=False, authoritative=True):
                    state.persist_reply()
            if isinstance(data.get("contextInfo"), dict):
                state.context_info = data["contextInfo"]
        elif kind in ("tool_execution_start", "tool_execution_result", "tool_execution_error"):
            state.active = True
            state.work_started = True
            state.tool_used = True
            state.stream.tool_boundary()
        elif kind == "interaction_interrupt":
            state.active = True
            state.interrupt_event = data
            return
        elif kind == "agent_stopped":
            state.cancel_stopped = True
            if state.cancel_at is not None and not state.end_event:
                continue
            return
        elif kind == "agent_error":
            state.error_event = data
            return
        elif kind == "agent_end":
            state.end_event = data
            if isinstance(data.get("contextInfo"), dict):
                state.context_info = data["contextInfo"]
            return


def _build_receipt(
    *,
    state: _TurnOutcome,
    profile: dict,
    cwd: Path,
    io_log: Path,
    files: NativeTurnFiles,
    server: _CatpawServerProcess | None,
    conv_id: str,
    mode: str,
    resume: str | None,
    timeout_s: int | None,
    fingerprint: str,
) -> dict:
    stream_text = redact(state.stream.text())
    final_text, final_authoritative = state.stream.final_message()
    project_match = bool(state.observed_project and same_path(state.observed_project, cwd))
    aliases = tuple(dict.fromkeys([
        profile["model"],
        *((str(state.model_type),) if state.model_type is not None else ()),
    ]))

    if state.timed_out:
        receipt = {
            **timeout_receipt(state.started, timeout_s),
            "native_session_id": conv_id,
            "projectPath": str(cwd) if project_match else None,
            "localStopEvidence": state.local_stop,
            "nativeIoLog": str(io_log) if io_log.is_file() else None,
            "argv_flags": {
                "permissionMode": mode, "model": profile["model"],
                "modelType": state.model_type, "reusedConversation": bool(resume), "adapter": "miaoshou",
            },
            "effectiveConfig": {
                "modelId": state.seen_model,
                "permissionMode": mode if state.observed_project else None,
            },
            **reply_fields(stream_text, "stream" if stream_text else "none", False, stream_chars=len(stream_text)),
        }
        verify_project(receipt, cwd, state.observed_project)
        return attach_facts(
            receipt, requested_model=profile["model"], model_aliases=aliases,
            requested_permission=mode, require_permission=True, credential_fingerprint=fingerprint,
        )

    end_reason = str((state.end_event or {}).get("reason") or "").strip().casefold()
    cancelled = bool(state.cancel_at and (end_reason in _CANCEL_REASONS or state.cancel_stopped))
    accepted = bool(state.end_event and end_reason == "completed" and project_match
                    and not state.error_event and not state.interrupt_event)

    if accepted and final_text.strip():
        reply, reply_source, complete = (
            redact(final_text), "assistant" if final_authoritative else "stream", final_authoritative
        )
    else:
        reply, reply_source, complete = stream_text, "stream" if stream_text else "none", False

    dispatch_state = "completed" if accepted else "cancelled" if cancelled else "unknown"
    receipt: dict = {
        "accepted": accepted,
        "dispatchState": dispatch_state,
        "native_session_id": conv_id,
        "projectPath": str(cwd) if project_match else None,
        **reply_fields(reply, reply_source, complete, stream_chars=len(stream_text)),
        "usage": _extract_usage(state.context_info),
        "elapsed_ms": round((time.monotonic() - state.started) * 1000),
        "exit_code": server.proc.returncode if server else None,
        "nativeIoLog": str(io_log) if io_log.is_file() else None,
        "cancelForwarded": state.cancel_forwarded,
        "cancelAcknowledged": bool(end_reason in _CANCEL_REASONS or state.cancel_stopped),
        "localStopEvidence": state.local_stop if (state.cancel_at or not accepted) else None,
        "argv_flags": {
            "permissionMode": mode, "model": profile["model"],
            "modelType": state.model_type, "reusedConversation": bool(resume), "adapter": "miaoshou",
        },
        "effectiveConfig": {
            "modelId": state.seen_model or (str(state.model_type) if state.model_type is not None else None),
            "permissionMode": mode,
        },
        "stopCapability": {"nativeInterrupt": True, "processTreeKill": True},
        "hasSideEffect": state.tool_used,
    }
    if tail := (server.stderr_preview() if server else ""):
        if not accepted and not cancelled:
            receipt["stderrTail"] = tail[-600:]

    execution_status = "completed" if accepted else "failed" if (
        cancelled or state.error_event or state.interrupt_event
    ) else "unknown"
    execution_detail = "原生 agent_end completed"
    if cancelled:
        receipt.update(error_code="E_CANCELLED", error="已按停止请求中止妙手执行")
        execution_detail = "原生停止回执已确认，任务未完成"
    elif state.cancel_at is not None and not accepted:
        receipt.update(error_code="E_NATIVE_CANCEL_UNVERIFIED", error="停止请求已转发但未获妙手终态确认")
        execution_status, execution_detail = "unknown", "停止终态未获确认"
    elif state.interrupt_event is not None:
        detail = _interruption_detail(state.interrupt_event)
        receipt.update(dispatchState="failed", error_code="E_PERMISSION_REQUIRED", error=detail)
        execution_detail = detail
    elif state.error_event is not None:
        classified = _classify_agent_error(
            state.error_event, work_started=state.work_started or state.tool_used or bool(stream_text)
        )
        receipt.update(classified)
        if receipt.get("dispatchState") == "not_sent":
            execution_status = "not_sent"
        execution_detail = str(receipt.get("error") or receipt.get("error_code") or "agent_error")
    elif state.end_event and not project_match and end_reason == "completed":
        receipt.update(error_code="E_NATIVE_IDENTITY_UNVERIFIED", error="妙手会话工作目录未核实或与请求 cwd 不一致")
        execution_status, execution_detail = "failed", "原生会话工作目录未核实"
    elif not accepted:
        receipt.update(error_code="E_NATIVE_RESULT_UNVERIFIED", error="妙手未返回 agent_end 终态事件")
        execution_detail = "未返回 agent_end 终态"

    verify_project(receipt, cwd, state.observed_project)
    files.write_progress(
        state=receipt["dispatchState"], nativeSessionId=conv_id, cancelForwarded=state.cancel_forwarded,
        localStopEvidence=state.local_stop, projectPath=receipt.get("projectPath"),
    )
    return attach_facts(
        receipt, requested_model=profile["model"], model_aliases=aliases, requested_permission=mode,
        require_permission=True, execution={"status": execution_status, "detail": execution_detail},
        credential_fingerprint=fingerprint,
    )


def run(executable: str, prompt: str, cwd: Path, run_dir: Path,
        profile: dict, timeout_s: int | None) -> dict:
    """Run one CatPaw CLI server turn (fresh or resumed managed conversation)."""
    entry = profile["accountEntry"]
    token, profile_dir, uid, refusal = resolve_account_token(entry)
    if refusal or not token or not uid or profile_dir is None:
        return attach_facts(refusal or not_sent_refusal("E_ACCOUNT_AUTH_REQUIRED"),
                            requested_model=profile["model"])

    fingerprint = identity_digest(uid)
    resume = profile.get("nativeSessionId") if profile.get("managedSession") else None
    if resume:
        if profile.get("managedCredentialFingerprint") != fingerprint:
            return attach_facts(
                not_sent_refusal("E_MANAGED_ACCOUNT_CHANGED",
                                 error="续聊凭据指纹与本轮订单不一致（凭据更新或账号轮换），fail-closed 拒绝续聊"),
                requested_model=profile["model"], credential_fingerprint=fingerprint,
            )
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", str(resume)):
            return attach_facts(
                not_sent_refusal("E_NATIVE_SESSION_NOT_FOUND", error="原生 conversationId 格式非法"),
                requested_model=profile["model"], credential_fingerprint=fingerprint,
            )

    files = NativeTurnFiles(run_dir)
    if files.cancel_requested():
        return attach_facts(
            {"accepted": False, "dispatchState": "cancelled",
             "error_code": "E_CANCELLED_BEFORE_SEND", "error": "停止请求先于发送到达，本轮未发送"},
            requested_model=profile["model"], credential_fingerprint=fingerprint,
        )

    cwd = Path(cwd).resolve()
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    io_log = run_dir / "native-io.log"
    mode = permission_mode_for(profile.get("access", "accept-edits"))
    conv_id = str(resume) if resume else str(uuid.uuid4())
    started = time.monotonic()
    deadline = None if timeout_s is None else started + timeout_s
    state = _TurnOutcome(started, deadline, run_dir)
    sse: _SseStream | None = None
    server: _CatpawServerProcess | None = None
    setup_error: dict | None = None
    start_dispatched = False

    with tempfile.TemporaryDirectory(prefix="ms-attempt-", dir=run_dir) as attempt_tmp:
        temp_home = Path(attempt_tmp) / "home"
        logs_dir = Path(attempt_tmp) / "logs"
        temp_home.mkdir()
        logs_dir.mkdir()
        env = _isolated_env(profile_dir, temp_home, logs_dir, token)
        try:
            server = _CatpawServerProcess(executable, cwd, env, io_log)
            budget = _STARTUP_TIMEOUT_S if deadline is None else min(_STARTUP_TIMEOUT_S, max(0.5, deadline - time.monotonic()))
            port = server.wait_port(budget, files.cancel_requested)
            if files.cancel_requested():
                setup_error = {"accepted": False, "dispatchState": "cancelled",
                               "error_code": "E_CANCELLED_BEFORE_SEND", "error": "停止请求先于发送到达，本轮未发送"}
            elif port is None:
                if deadline is not None and time.monotonic() >= deadline:
                    state.timed_out = True
                else:
                    setup_error = not_sent_refusal(
                        "E_BACKEND_UNAVAILABLE",
                        error=f"妙手 CLI server 启动失败（stderr={server.stderr_preview()[-300:]}）",
                    )
            else:
                state.model_type, model_err = _resolve_model_type(
                    server, profile["model"], profile.get("modelOffer") or {}
                )
                if model_err:
                    setup_error = not_sent_refusal("E_ACCOUNT_MODEL_UNAVAILABLE", error=model_err)
                else:
                    cfg_payload = {"model": state.model_type, "mode": "external", "enableAskQuestion": False}
                    server.request_json("POST", "/v2/conversation", {
                        "conversationId": conv_id, "directory": str(cwd),
                        "workspaceMode": "mono", "permissionMode": mode, "config": cfg_payload,
                    }, timeout=10.0)
                    state.observed_project = _read_observed_project(server, conv_id)
                    sse = _SseStream(port, conv_id, server)
                    if not sse.ready.wait(timeout=min(10.0, budget)) or sse.connect_error:
                        setup_error = not_sent_refusal(
                            "E_BACKEND_UNAVAILABLE",
                            error=f"妙手会话事件流连接失败：{sse.connect_error or 'timeout'}",
                        )
                    elif files.cancel_requested():
                        setup_error = {"accepted": False, "dispatchState": "cancelled",
                                       "error_code": "E_CANCELLED_BEFORE_SEND", "error": "停止请求先于发送到达，本轮未发送"}
                    else:
                        files.write_progress(
                            state="running", nativeSessionId=conv_id, cancelForwarded=False,
                            projectPath=state.observed_project,
                            resumeMode="native_resume" if resume else "fresh_managed",
                        )
                        start_dispatched = True
                        server.request_json("POST", f"/v2/conversation/{conv_id}/start", {
                            "message": prompt, "permissionMode": mode, "config": cfg_payload,
                        }, timeout=10.0)
                        _drive_sse_turn(server, sse, files, conv_id, state)
        except (OSError, ValueError) as exc:
            if setup_error is None and not state.timed_out:
                if start_dispatched:
                    setup_error = {
                        "accepted": False,
                        "dispatchState": UNKNOWN,
                        "deliveryUncertain": True,
                        "error_code": "E_BACKEND_UNAVAILABLE",
                        "error": redact(str(exc)),
                    }
                else:
                    setup_error = not_sent_refusal("E_BACKEND_UNAVAILABLE", error=redact(str(exc)))
        finally:
            if sse is not None:
                sse.close()
            if server is not None:
                try:
                    if setup_error is None:
                        server.request_json("DELETE", f"/v2/conversation/{conv_id}", timeout=2.0)
                except OSError:
                    pass
                state.local_stop = server.close(graceful=(state.end_event is not None or state.error_event is not None))

    if setup_error is not None:
        return attach_facts(
            setup_error, requested_model=profile["model"], requested_permission=mode,
            credential_fingerprint=fingerprint,
        )
    return _build_receipt(
        state=state, profile=profile, cwd=cwd, io_log=io_log, files=files,
        server=server, conv_id=conv_id, mode=mode, resume=resume,
        timeout_s=timeout_s, fingerprint=fingerprint,
    )
