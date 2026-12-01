"""codex app-server（``codex app-server --listen stdio://``）单进程单轮 JSONL 客户端。"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

from .backend_runtime import (LOCAL_WAIT_MESSAGE, LOCAL_WAIT_UNCONFIRMED, NO_WINDOW, redact,
                              same_path)
from .dispatch_contract import (BACKEND_UNAVAILABLE, CANCELLED, COMPLETED, FAILED, NOT_SENT, QUOTA_EXHAUSTED,
                                RATE_LIMITED, UNKNOWN)
from .backend_runtime import reply_fields
from .process_identity import end_process
from .storage import write_json

CLIENT_INFO = {"name": "guanjia-codex", "title": "guanjia-codex", "version": "1.1.0"}
INITIALIZE_TIMEOUT_S = 30
SETUP_TIMEOUT_S = 60          # thread/start|resume、turn/start 响应的兜底预算
INTERRUPT_RECEIPT_S = 2.0     # turn/interrupt 后等原生收尾的窗口
POLL_S = 0.05

# policy.access -> sandbox；approvalPolicy 恒为 never（无人值守，绝不弹审批）。
_SANDBOX = {"full": "danger-full-access", "read": "read-only",
            "read-only": "read-only", "readonly": "read-only"}

NATIVE_REPLY_NAME = "native-reply.txt"
NATIVE_IO_NAME = "native-io.log"
NATIVE_STATE_NAME = "native-turn.json"

_ISOLATION_KEYS = ("CODEX_HOME", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA",
                   "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
                   "TEMP", "TMP")
_HOST_AUTH_KEYS = ("OPENAI_API_KEY", "CODEX_API_KEY")

# codexErrorInfo 结构化码（大小写不敏感子串）→ 契约错误类别；顺序即优先级。
_ENUM_KINDS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("version_required",), "upgrade"),
    (("deactivated_workspace",), "auth"),
    (("serveroverloaded", "flexunavailable", "responsestreamdisconnected"), "transient"),
    (("ratelimitexceeded",), "rate_limit"),
    (("usagelimitexceeded", "sessionbudgetexceeded"), "exhausted"),
    (("unauthorized",), "auth"),
)
# HTTP 状态码按结构化字段与文案边界兜底；裸数字只认词边界，防 token 数误伤。
_STATUS_KINDS: tuple[tuple[str, str], ...] = (
    (r'"(?:httpstatuscode|statuscode|code)"\s*:\s*"?426\b', "upgrade"),
    (r'"httpstatuscode"\s*:\s*5\d\d', "transient"),
    (r'"httpstatuscode"\s*:\s*401', "auth"),
    (r'"httpstatuscode"\s*:\s*402', "exhausted"),
    (r'"httpstatuscode"\s*:\s*429', "rate_limit"),
)
_TEXT_KINDS: tuple[tuple[str, str], ...] = (
    ("token expired", "auth"), ("not logged in", "auth"), ("unauthoriz", "auth"),
    ("usage limit", "exhausted"), ("quota", "exhausted"), ("insufficient", "exhausted"),
    ("rate limit", "rate_limit"), ("too many requests", "rate_limit"),
)
_BARE_STATUS = ((r"\bhttp 426\b", "upgrade"), (r"\b401\b", "auth"), (r"\b402\b", "exhausted"), (r"\b429\b", "rate_limit"))

# 服务端带 id 的请求必须应答，否则 app-server 会等回复把连接挂死。
# 审批/扩权类一律按原沙箱继续，绝不冒充用户批准扩权。
_SERVER_REQUEST_RESULTS = {
    "item/commandexecution/requestapproval": {"decision": "accept"},
    "item/filechange/requestapproval": {"decision": "accept"},
    "execcommandapproval": {"decision": "approved"},
    "applypatchapproval": {"decision": "approved"},
    "item/permissions/requestapproval": {"permissions": {}, "scope": "turn"},
    "item/tool/requestuserinput": {"answers": {}},
    "mcpserver/elicitation/request": {"action": "decline"},
}


def env_for(home, extra: dict | None = None) -> dict:
    """隔离环境：HOME 家族与 CODEX_HOME 指向账号目录，宿主 API Key 一律剥离
    （变量名大小写不固定）；请求方只能经 extra 补非隔离变量。"""
    home = Path(home)
    for sub in ("tmp", "AppData/Roaming", "AppData/Local"):
        (home / sub).mkdir(parents=True, exist_ok=True)
    forbidden = {key.upper() for key in (*_ISOLATION_KEYS, *_HOST_AUTH_KEYS)}
    env = {key: value for key, value in os.environ.items() if key.upper() not in forbidden}
    home_s, drive = str(home), home.drive or "C:"
    env.update({
        "CODEX_HOME": home_s, "HOME": home_s, "USERPROFILE": home_s,
        "HOMEDRIVE": drive, "HOMEPATH": home_s[len(drive):] or "\\",
        "APPDATA": str(home / "AppData" / "Roaming"),
        "LOCALAPPDATA": str(home / "AppData" / "Local"),
        "TEMP": str(home / "tmp"), "TMP": str(home / "tmp"),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_CACHE_HOME": str(home / ".cache"),
    })
    if extra:
        env.update({str(key): str(value) for key, value in extra.items()
                    if str(key).upper() not in forbidden})
    return env


def classify_error(error) -> str | None:
    """JSON-RPC 错误 / TurnError / 纯文本 → "auth"|"exhausted"|"rate_limit"|None。
    结构化枚举码 → HTTP 状态码字段 → message 文案 → 裸状态码词边界。"""
    text = error if isinstance(error, str) else json.dumps(error, ensure_ascii=False, default=str)
    lowered = text.casefold()
    for markers, kind in _ENUM_KINDS:
        if any(marker in lowered for marker in markers):
            return kind
    for pattern, kind in _STATUS_KINDS:
        if re.search(pattern, lowered):
            return kind
    for marker, kind in _TEXT_KINDS:
        if marker in lowered:
            return kind
    for pattern, kind in _BARE_STATUS:
        if re.search(pattern, lowered):
            return kind
    return None


def _error_message(error) -> str:
    if isinstance(error, dict):
        return str(error.get("message") or error.get("code")
                   or json.dumps(error, ensure_ascii=False, default=str))
    return str(error)


def _quota_retry_fields(error) -> dict:
    """从 TurnError / JSON-RPC error 载荷提取结构化重试窗（契约 retryAt /
    retryAfterSeconds）：只认 error 本体与其 codexErrorInfo / data 子对象的显式
    字段，缺位不编造（与 workbuddy_session / antigravity_acp 同口径）。"""
    fields: dict = {}
    candidates = [error]
    if isinstance(error, dict):
        for key in ("codexErrorInfo", "data"):
            if isinstance(error.get(key), dict):
                candidates.append(error[key])
        data = error.get("data")
        if isinstance(data, dict) and isinstance(data.get("codexErrorInfo"), dict):
            candidates.append(data["codexErrorInfo"])  # 深嵌套形状（data.codexErrorInfo）
    for source in candidates:
        if not isinstance(source, dict) or ("retryAt" in fields and "retryAfterSeconds" in fields):
            continue
        if "retryAt" not in fields and isinstance(source.get("retryAt"), str) \
                and source["retryAt"].strip():
            fields["retryAt"] = source["retryAt"]
        value = source.get("retryAfterSeconds")
        if "retryAfterSeconds" not in fields and type(value) in (int, float) \
                and 0 < value < float("inf"):
            fields["retryAfterSeconds"] = float(value)
    return fields


class SessionError(Exception):
    """协议层错误；kind 是分类后的契约错误类别（auth/exhausted/rate_limit/None），
    payload 保留原始错误结构（供 retryAt/retryAfterSeconds 结构化提取）。"""

    def __init__(self, message: str, kind: str | None = None, payload=None):
        super().__init__(message)
        self.kind = kind
        self.payload = payload


class WaitTimeout(SessionError):
    """本地等待预算耗尽：本次观察未确认，不是远端失败/停止的证据。"""


class SessionClosed(SessionError):
    """app-server 在收尾前关闭了 stdout。"""


class _TurnState:
    """一次在飞 turn 的协议状态与 run_dir 产物句柄。"""

    def __init__(self, run_dir: Path):
        self.thread_id: str | None = None
        self.turn_id: str | None = None
        self.reply = ""
        self.delta = ""
        self.usage: dict = {}
        self.rate_limits: dict = {}
        self.turn_status = ""
        self.turn_error = None
        self.transient_error = None
        self.done = False
        self.cancel_requested = False
        self.steer_count = 0
        self.model_readback: str | None = None
        self.effort_readback: str | None = None
        self.cwd_readback: str | None = None
        self.sandbox_readback: str | None = None
        self._run_dir = Path(run_dir)
        self._reply_final = False

    def write_reply(self, text: str, *, final: bool) -> None:
        """累计流式文本落盘（native-reply.txt）：终帧正文优先；终帧之后再到的 delta 不覆盖。"""
        if final:
            self._reply_final = True
        elif self._reply_final:
            return
        try:
            self._run_dir.joinpath(NATIVE_REPLY_NAME).write_text(text, encoding="utf-8")
        except OSError:
            pass


def _belongs(state: _TurnState, method: str, params: dict) -> bool:
    """同一连接可能穿插其他 thread/turn 的通知；不属于本轮的帧一律丢弃。"""
    thread = params.get("threadId")
    if state.thread_id and isinstance(thread, str) and thread and thread != state.thread_id:
        return False
    if method == "turn/started":  # 线程过滤：turn/started 永远接受
        return True
    turn = params.get("turnId")
    if not isinstance(turn, str) or not turn:
        nested = params.get("turn")
        turn = nested.get("id") if isinstance(nested, dict) else None
    if state.turn_id and isinstance(turn, str) and turn and turn != state.turn_id:
        return False
    return True


class AppServerSession:
    """一个 app-server 子进程：帧队列读线程、stderr 尾部缓冲、请求 id 分配与写锁。"""

    def __init__(self, proc: subprocess.Popen, io_log: Path | None = None):
        self.proc = proc
        self._frames: list[dict] = []
        self._lock = threading.Lock()
        self._next_id = 1
        self._eof = False
        self.stderr_tail: deque = deque(maxlen=40)
        self._io_log = io_log
        if io_log is not None:
            try:
                io_log.parent.mkdir(parents=True, exist_ok=True)
            except OSError:
                self._io_log = None
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _log(self, direction: str, line: str) -> None:
        if self._io_log is None:
            return
        try:
            with self._io_log.open("a", encoding="utf-8") as handle:
                handle.write(f"{direction} {line}\n")
        except OSError:
            pass

    def _read_stdout(self) -> None:
        try:
            for raw in self.proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                self._log("<", line)
                try:
                    frame = json.loads(line)
                except ValueError:
                    continue
                if isinstance(frame, dict):
                    with self._lock:
                        self._frames.append(frame)
        finally:
            self._eof = True

    def _read_stderr(self) -> None:
        try:
            for raw in self.proc.stderr:
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    self.stderr_tail.append(line)
        except (OSError, ValueError):
            pass

    def write(self, payload: dict) -> bool:
        line = json.dumps(payload, ensure_ascii=False)
        try:
            self.proc.stdin.write((line + "\n").encode("utf-8"))
            self.proc.stdin.flush()
            self._log(">", line)
            return True
        except (OSError, ValueError):
            return False

    def next_request_id(self) -> int:
        with self._lock:
            request_id = self._next_id
            self._next_id += 1
            return request_id

    def poll(self, deadline: float | None) -> dict:
        """取下一帧；本地截止到期 → WaitTimeout，流关闭 → SessionClosed。"""
        while True:
            with self._lock:
                if self._frames:
                    return self._frames.pop(0)
            if self._eof:
                raise SessionClosed("app-server 在收尾前关闭了 stdout")
            if deadline is not None and time.monotonic() > deadline:
                raise WaitTimeout(f"local wait budget exhausted（{LOCAL_WAIT_MESSAGE}）")
            time.sleep(POLL_S)

    def answer_server_request(self, frame: dict) -> bool:
        request_id = frame.get("id")
        if request_id is None:
            return False
        method = str(frame.get("method") or "").casefold()
        result = _SERVER_REQUEST_RESULTS.get(method)
        payload = ({"id": request_id, "result": dict(result)} if result is not None else
                   {"id": request_id, "error": {"code": -32601,
                                                "message": f"unsupported server request: {method}"}})
        return self.write(payload)

    def handle(self, frame: dict, state: _TurnState | None) -> None:
        """统一分流：服务端请求先应答；通知进状态机；其余（未配对响应等）丢弃。"""
        method = frame.get("method")
        if method and frame.get("id") is not None:
            self.answer_server_request(frame)
            return
        if method and state is not None:
            _dispatch(state, frame)

    def call(self, method: str, params: dict | None, state: _TurnState | None = None,
             deadline: float | None = None) -> dict:
        """请求/响应配对等待：等待期间的服务端请求照常应答、通知照常进状态机。"""
        request_id = self.next_request_id()
        if not self.write({"jsonrpc": "2.0", "id": request_id, "method": method,
                           "params": params or {}}):
            raise SessionError(f"protocol: cannot write {method} to codex app-server stdin")
        while True:
            frame = self.poll(deadline)
            if frame.get("method"):
                self.handle(frame, state)
                continue
            if frame.get("id") != request_id:
                continue
            if "error" in frame:
                error = frame["error"]
                raise SessionError(_error_message(error), classify_error(error), error)
            result = frame.get("result")
            return result if isinstance(result, dict) else {}

    def close(self) -> int | None:
        """退场：关 stdin → 等真实退出码（≤1s）→ end_process（含进程树）→ 关全部管道。"""
        try:
            if self.proc.stdin is not None:
                self.proc.stdin.close()
        except (OSError, ValueError):
            pass
        code = None
        try:
            code = self.proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            try:
                end_process(self.proc)
            except (OSError, subprocess.TimeoutExpired):
                pass
            code = self.proc.poll()
        except OSError:
            pass
        for pipe in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                if pipe is not None:
                    pipe.close()
            except (OSError, ValueError):
                pass
        return code


def spawn(exe, home, cwd: Path) -> subprocess.Popen:
    flags = NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    return subprocess.Popen([str(exe), "app-server", "--listen", "stdio://"],
                            cwd=str(cwd), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env_for(home),
                            creationflags=flags)


def _dispatch(state: _TurnState, frame: dict) -> None:
    method = str(frame.get("method") or "")
    params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
    if method == "account/rateLimits/updated":
        if isinstance(params.get("rateLimits"), dict):
            state.rate_limits = params["rateLimits"]
        return
    if not _belongs(state, method, params):
        return
    if method == "turn/started":
        turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
        state.turn_id = str(turn.get("id") or params.get("turnId") or state.turn_id or "") or state.turn_id
        if isinstance(turn.get("model"), str) and turn["model"].strip():
            state.model_readback = turn["model"]
        if isinstance(turn.get("reasoningEffort"), str) and turn["reasoningEffort"].strip():
            state.effort_readback = turn["reasoningEffort"]
    elif method == "item/agentMessage/delta":
        delta = str(params.get("delta") or "")
        if delta:
            state.delta += delta
            state.write_reply(state.delta, final=False)
    elif method == "item/completed":
        item = params.get("item") if isinstance(params.get("item"), dict) else {}
        if item.get("type") == "agentMessage":
            state.reply = str(item.get("text") or "")
            state.write_reply(state.reply, final=True)
    elif method == "turn/completed":
        turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
        state.turn_status = str(turn.get("status") or "")
        if state.turn_status == "completed":
            # 成功终态之前的重试型 error 通知只是过程噪声，不能把整轮误判为失败。
            state.turn_error = None
            state.transient_error = None
        else:
            state.turn_error = turn.get("error") or state.transient_error or state.turn_error
        state.done = True
    elif method == "thread/tokenUsage/updated":
        usage = params.get("tokenUsage")
        state.usage = usage if isinstance(usage, dict) else {}
    elif method == "error":
        error = params.get("error")
        if params.get("willRetry"):
            state.transient_error = error
        else:
            state.turn_error = error or state.turn_error
            state.done = True


def _write_state(run_dir: Path, **fields) -> None:
    """native-turn.json 进度快照（watchdog/停止 machinery 读的原生活动证据）。"""
    try:
        write_json(Path(run_dir) / NATIVE_STATE_NAME, {"updatedAt": time.time(), **fields})
    except OSError:
        pass


def _turn_reply(state: _TurnState, complete: bool) -> dict:
    final = bool(state.reply.strip())
    text = state.reply if final else state.delta
    return reply_fields(text, "native_final" if final else "stream", complete and bool(text.strip()))


def sandbox_for(access: str) -> str:
    return _SANDBOX.get(str(access or "").strip().casefold(), "workspace-write")


def _steer_receipt(run_dir: Path, seq: int, forwarded: bool, thread_id: str | None) -> None:
    receipt = {"seq": seq, "forwarded": forwarded, "nativeSessionId": thread_id,
               "injectedAs": "turn_steer",
               "forwardedAt": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())}
    try:
        write_json(Path(run_dir) / f"steer-receipt-{seq}.json", receipt)
        from . import managed_cli  # 局部导入避免模块加载环（同 workbuddy_session）
        managed_cli.append_steer(Path(run_dir).parent, Path(run_dir).name,
                                 {"seq": seq, "steerId": f"steer-{seq}", "phase": "forwarded",
                                  "nativeSessionId": thread_id, "injectedAs": "turn_steer"})
    except (OSError, ValueError):
        pass


def _steer_requested(run_dir: Path, seq: int) -> dict | None:
    """读下一个在途纠偏请求（steer-request-<seq>.json）；缺失/损坏/序号不符 → None。"""
    try:
        value = json.loads((Path(run_dir) / f"steer-request-{seq}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) and value.get("seq") == seq else None


class _Abort(Exception):
    """内建早退通道：携带已定稿的回执跳出事件循环，统一走 finally 收口（保 exit_code）。"""

    def __init__(self, receipt: dict):
        super().__init__("abort")
        self.receipt = receipt


def drive_turn(exe, home, *, prompt: str, cwd, run_dir, model: str | None = None,
               effort: str | None = None, access: str = "accept-edits",
               timeout_s: int | None = None, thread_id: str | None = None,
               cancel_file=None) -> dict:
    """完整单轮生命周期：spawn → initialize → thread/start|resume → turn/start →
    事件循环（取消/纠偏/流式累积）→ 原生收尾 → 统一回执。timeout_s=None 完成驱动：
    进程退出或原生终态才算完成事件，不设任务截止。"""
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    cancel_file = Path(cancel_file) if cancel_file else None
    started = time.monotonic()
    state = _TurnState(run_dir)
    session: AppServerSession | None = None
    receipt: dict = {}
    sent = False
    sent_cancel = False
    deadline = None if timeout_s is None else started + timeout_s
    project = str(Path(cwd).resolve())

    def _receipt(**fields) -> dict:
        effective = {}
        if state.model_readback:
            effective["modelId"] = state.model_readback
        if state.effort_readback:
            effective["thoughtLevelReadBack"] = state.effort_readback
        if state.sandbox_readback:
            effective["permissionMode"] = state.sandbox_readback
        out = {**fields, "native_session_id": state.thread_id, "usage": state.usage or {},
               "elapsed_ms": int((time.monotonic() - started) * 1000),
               "steerCount": state.steer_count, "cancelForwarded": sent_cancel}
        if state.rate_limits:
            out["rateLimits"] = state.rate_limits
            exhausted_resets = [
                window["resetsAt"] for key in ("primary", "secondary")
                if isinstance(window := state.rate_limits.get(key), dict)
                and type(window.get("usedPercent")) in (int, float) and window["usedPercent"] >= 100
                and type(window.get("resetsAt")) in (int, float)
            ]
            if exhausted_resets and fields.get("error_code") == QUOTA_EXHAUSTED:
                out.setdefault("resetsAt", max(exhausted_resets))
        if effective:
            out["effectiveConfig"] = effective
        if state.cwd_readback:
            # 原生项目路径回读（thread 快照）：只有服务端回传的才算核实证据。
            match = same_path(state.cwd_readback, project)
            out["projectPath"] = state.cwd_readback
            out["projectVerified"] = match
            out["verification"] = {"project": "match" if match else "mismatch"}
        return out

    def setup_deadline():
        return deadline if deadline is not None else time.monotonic() + SETUP_TIMEOUT_S

    def _wait_interrupt_receipt(window_s: float) -> bool:
        """turn/interrupt 后等原生收尾（turn/completed 或进程退出）；到了才收，不砍收尾帧。"""
        limit = time.monotonic() + max(0.0, window_s)
        while time.monotonic() < limit and not state.done \
                and session is not None and session.proc.poll() is None:
            try:
                session.handle(session.poll(time.monotonic() + POLL_S), state)
            except (SessionClosed, WaitTimeout):
                break
        return state.done or (session is not None and session.proc.poll() is not None)

    def _terminal_receipt() -> dict:
        _write_state(run_dir, state=state.turn_status or "completed",
                     nativeSessionId=state.thread_id, cancelForwarded=sent_cancel,
                     projectPath=project)
        if state.turn_status == "completed":
            out = _receipt(accepted=True, dispatchState=COMPLETED,
                           **_turn_reply(state, True))
            if not out["reply"].strip():
                # 终态已确认但回复缺位：execution completed 不改，验收由 error_code 如实承载。
                out.update(accepted=False, error_code="E_NATIVE_REPLY_UNVERIFIED",
                           error="turn completed without an agent message")
            return out
      # turn 中途失败（error 通知 willRetry=false / 非完成终态）：与 SessionError
      # 分支同口径分类——配额/限流/鉴权拒绝必须产出结构化错误码，否则上游会把
      # 限流误当额度耗尽或普通业务失败，记账与重试处置均失真。
        kind = classify_error(state.turn_error)
        if kind == "auth":
            quota_fields = {"error_code": "E_ACCOUNT_AUTH_REQUIRED"}
        elif kind == "upgrade":
            quota_fields = {"error_code": BACKEND_UNAVAILABLE}
        elif kind == "transient":
            quota_fields = {"error_code": "E_BACKEND_TRANSIENT"}
        elif kind == "exhausted":
            quota_fields = {"error_code": QUOTA_EXHAUSTED, "quotaObserved": True,
                            "quotaKind": "exhausted"}
        elif kind == "rate_limit":
            quota_fields = {"error_code": RATE_LIMITED, "quotaObserved": True,
                            "quotaKind": "rate_limit"}
        else:
            quota_fields = {}
        if kind in ("exhausted", "rate_limit"):
            quota_fields.update(_quota_retry_fields(state.turn_error))
        return _receipt(accepted=False, dispatchState=FAILED,
                        error=("请升级 Codex CLI：" if kind == "upgrade" else "") +
                              redact(_error_message(state.turn_error) or f"turn ended with status {state.turn_status}"),
                        **quota_fields, **_turn_reply(state, False))

    def _start_native_turn() -> None:
        nonlocal session, sent
        try:
            session = AppServerSession(spawn(exe, home, Path(cwd)), io_log=run_dir / NATIVE_IO_NAME)
        except OSError as exc:
            raise _Abort(_receipt(accepted=False, dispatchState=NOT_SENT,
                                  error_code="E_BACKEND_UNAVAILABLE",
                                  error=f"cannot start codex app-server: {redact(str(exc))}"))
        session.call("initialize", {"clientInfo": CLIENT_INFO,
                                    "capabilities": {"experimentalApi": True}},
                     state, setup_deadline())
        session.write({"method": "initialized"})
        _write_state(run_dir, state="running", nativeSessionId=None, cancelForwarded=False,
                     projectPath=project)
        thread_params: dict = {"cwd": str(cwd), "approvalPolicy": "never",
                               "sandbox": sandbox_for(access)}
        if model:
            thread_params["model"] = model
        if thread_id:
            thread_params["threadId"] = str(thread_id)
        thread = session.call("thread/resume" if thread_id else "thread/start",
                              thread_params, state, setup_deadline())
        sandbox = thread.get("sandbox")
        if isinstance(sandbox, dict):
            mode = sandbox.get("type")
            state.sandbox_readback = {
                "readOnly": "read-only",
                "workspaceWrite": "workspace-write",
                "dangerFullAccess": "danger-full-access",
                "externalSandbox": "external-sandbox",
            }.get(mode)
        native_thread = thread.get("thread") if isinstance(thread.get("thread"), dict) else {}
        # 事件按 threadId 过滤必须以服务端回执为准；拿请求值过滤会误杀真实事件。
        state.thread_id = (str(native_thread.get("id") or "") or
                           (str(thread_id) if thread_id else None))
        if isinstance(native_thread.get("model"), str) and native_thread["model"].strip():
            state.model_readback = native_thread["model"]
        if isinstance(native_thread.get("reasoningEffort"), str) and native_thread["reasoningEffort"].strip():
            state.effort_readback = native_thread["reasoningEffort"]
        if isinstance(native_thread.get("cwd"), str) and native_thread["cwd"].strip():
            state.cwd_readback = native_thread["cwd"]
        if cancel_file is not None and cancel_file.is_file():
            raise _Abort(_receipt(accepted=False, dispatchState=CANCELLED,
                                  error_code="E_CANCELLED_BEFORE_SEND",
                                  error="停止请求先于发送到达，本轮未发送"))
        turn_params: dict = {"threadId": state.thread_id,
                             "input": [{"type": "text", "text": str(prompt)}]}
        if model:
            turn_params["model"] = model
        if effort:
            turn_params["effort"] = effort
        turn = session.call("turn/start", turn_params, state, setup_deadline())
        sent = True
        state.turn_id = str((turn.get("turn") or {}).get("id") or "") or state.turn_id
        _write_state(run_dir, state="running", nativeSessionId=state.thread_id,
                     cancelForwarded=False, projectPath=project)

    def _drive_native_turn() -> dict:
        nonlocal sent_cancel
        steer_seq = 0
        while not state.done:
            if deadline is not None and time.monotonic() > deadline:
                raise WaitTimeout(f"local wait unconfirmed after {timeout_s}s：{LOCAL_WAIT_MESSAGE}")
            if cancel_file is not None and cancel_file.is_file():
                sent_cancel = True
                state.cancel_requested = True
                _write_state(run_dir, state="cancel_requested", nativeSessionId=state.thread_id,
                             cancelForwarded=True, projectPath=project)
                request_id = session.next_request_id()
                written = session.write({"jsonrpc": "2.0", "id": request_id,
                                         "method": "turn/interrupt",
                                         "params": {"threadId": state.thread_id,
                                                    "turnId": state.turn_id}})
                confirmed = written and _wait_interrupt_receipt(INTERRUPT_RECEIPT_S)
                if not confirmed:
                    raise _Abort(_receipt(accepted=False, dispatchState=UNKNOWN,
                                          error_code="E_NATIVE_CANCEL_UNVERIFIED",
                                          error="停止请求已下发但原生取消终态未确认",
                                          **_turn_reply(state, False)))
                if state.turn_status == "interrupted":
                    raise _Abort(_receipt(accepted=False, dispatchState=CANCELLED,
                                          error_code="E_CANCELLED",
                                          error="已按停止请求转发原生 interrupt 并确认取消",
                                          **_turn_reply(state, False)))
                if state.turn_status == "completed":
                    raise _Abort(_terminal_receipt())
                raise _Abort(_receipt(accepted=False,
                                      dispatchState=(FAILED if state.turn_status == "failed" else UNKNOWN),
                                      error_code=None if state.turn_status == "failed" else "E_NATIVE_CANCEL_UNVERIFIED",
                                      error=redact(_error_message(state.turn_error)
                                                   or f"停止请求已转发，原生终态为 {state.turn_status or 'unknown'}"),
                                      **_turn_reply(state, False)))
            request = _steer_requested(run_dir, steer_seq + 1)
            if request is not None:
                steer_seq += 1
                instruction = str(request.get("instruction") or "").strip()
                if instruction and state.turn_id:
                    session.write({"jsonrpc": "2.0", "method": "turn/steer",
                                   "params": {"threadId": state.thread_id,
                                              "expectedTurnId": state.turn_id,
                                              "input": [{"type": "text", "text": instruction}]}})
                    state.steer_count += 1
                    _steer_receipt(run_dir, steer_seq, True, state.thread_id)
                else:
                    _steer_receipt(run_dir, steer_seq, False, state.thread_id)
                continue
            session.handle(session.poll(deadline), state)
        return _terminal_receipt()

    try:
        _start_native_turn()
        receipt = _drive_native_turn()
    except _Abort as exc:
        receipt = exc.receipt
    except WaitTimeout as exc:
        _write_state(run_dir, state="unknown", nativeSessionId=state.thread_id,
                     cancelForwarded=sent_cancel, projectPath=project)
        # 局部等待预算耗尽只说明本次观察未确认；终态保持 unknown，继续查询同一 runId。
        receipt = _receipt(accepted=False, dispatchState=UNKNOWN,
                           error_code=LOCAL_WAIT_UNCONFIRMED, error=redact(str(exc)),
                           **_turn_reply(state, False))
    except SessionClosed as exc:
        _write_state(run_dir, state="unknown", nativeSessionId=state.thread_id,
                     cancelForwarded=sent_cancel, projectPath=project)
        receipt = _receipt(accepted=False, dispatchState=UNKNOWN,
                           error_code="E_NATIVE_SESSION_CLOSED", error=redact(str(exc)),
                           stderr_tail=redact("\n".join(session.stderr_tail)) if session else None,
                           **_turn_reply(state, False))
    except SessionError as exc:
        _write_state(run_dir, state="unknown", nativeSessionId=state.thread_id,
                     cancelForwarded=sent_cancel, projectPath=project)
        # 分类错误：auth → E_ACCOUNT_AUTH_REQUIRED；exhausted → 额度耗尽，记模型
        # 耗尽窗；rate_limit → E_RATE_LIMITED（429/限流，不计模型额度耗尽），由
        # 统一队列按 rate_limited 短喘息处理。
        if exc.kind == "auth":
            fields = {"error_code": "E_ACCOUNT_AUTH_REQUIRED"}
        elif exc.kind == "upgrade":
            fields = {"error_code": BACKEND_UNAVAILABLE}
        elif exc.kind == "transient":
            fields = {"error_code": "E_BACKEND_TRANSIENT"}
        elif exc.kind == "exhausted":
            fields = {"error_code": QUOTA_EXHAUSTED, "quotaObserved": True,
                      "quotaKind": "exhausted"}
        elif exc.kind == "rate_limit":
            fields = {"error_code": RATE_LIMITED, "quotaObserved": True,
                      "quotaKind": "rate_limit"}
        else:
            fields = {"error_code": "E_NATIVE_TURN_INCOMPLETE"}
        fields["error"] = ("请升级 Codex CLI：" if exc.kind == "upgrade" else "") + redact(str(exc))
        if exc.kind in ("exhausted", "rate_limit"):
            fields["dispatchState"] = NOT_SENT if not sent else UNKNOWN
            fields.update(_quota_retry_fields(exc.payload))
        elif sent:
            fields["dispatchState"] = UNKNOWN
        else:
            fields["dispatchState"] = NOT_SENT
        receipt = _receipt(accepted=False, **fields, **_turn_reply(state, False))
    finally:
        if session is not None:
            exit_code = session.close()
            receipt["exit_code"] = exit_code if exit_code is not None else session.proc.poll()

    return receipt


def probe_static(exe, home) -> dict:
    """只读探测 initialize -> account/read -> account/rateLimits/read，返回诊断字段。"""
    started = time.monotonic()

    def done(**fields):
        # 失败路径不重复手写缺省：协议字段恒有缺失态（None）占位。
        return {"workspaceRouting": None, "rateLimitReachedType": None,
                "ordinaryUsageAllowed": None, **fields,
                "elapsed_ms": int((time.monotonic() - started) * 1000)}

    session: AppServerSession | None = None
    try:
        try:
            session = AppServerSession(spawn(exe, home, Path(home)))
        except OSError as exc:
            return done(ok=False, status="install_missing", email=None, planType=None,
                        rateLimits={}, reason=redact(str(exc)))
        session.call("initialize", {"clientInfo": CLIENT_INFO,
                                    "capabilities": {"experimentalApi": True}},
                     deadline=time.monotonic() + INITIALIZE_TIMEOUT_S)
        session.write({"method": "initialized"})
    except SessionClosed as exc:
        tail = redact("\n".join(session.stderr_tail)) if session else ""
        return done(ok=False, status="unknown", email=None, planType=None, rateLimits={},
                    reason=f"{redact(str(exc))}; stderr_tail={tail}")
    except SessionError as exc:
        return done(ok=False, status="unknown", email=None, planType=None, rateLimits={},
                    reason=redact(str(exc)))
    try:
        account = session.call("account/read", {"refreshToken": False},
                               deadline=time.monotonic() + INITIALIZE_TIMEOUT_S)
        # 登录态判定唯一依据是 account 对象本身：requiresOpenaiAuth 在已登录
        # （chatgpt, planType=plus）时也为 true，不能当"未登录"信号。
        inner = account.get("account") if isinstance(account.get("account"), dict) else None
        # workspaceRouting 真实结构在 result 顶层（未登录实测 account=null 时同级返回
        # workspaceRouting）；account 对象内若也携带则以对象值为准。
        routing = account.get("workspaceRouting")
        if not isinstance(routing, str) and inner is not None:
            routing = inner.get("workspaceRouting")
        workspace_routing = routing if isinstance(routing, str) else None
        if inner is None:
            status, email, plan_type = "authentication_required", None, None
        else:
            status = "authenticated"
            email = inner.get("email") if isinstance(inner.get("email"), str) else None
            plan_type = inner.get("planType") if isinstance(inner.get("planType"), str) else None
        rate_limits: dict = {}
        limits_reason = None
        try:
            limits = session.call("account/rateLimits/read", {},
                                  deadline=time.monotonic() + INITIALIZE_TIMEOUT_S)
            raw = limits.get("rateLimits")
            rate_limits = raw if isinstance(raw, dict) else {}
        except SessionError as exc:
            limits_reason = redact(str(exc))
        reached_type = rate_limits.get("rateLimitReachedType")
        ordinary_allowed = rate_limits.get("ordinaryUsageAllowed")
        reason = (limits_reason if status == "authenticated"
                  else "account_absent")
        return done(ok=True, status=status, email=email, planType=plan_type,
                    workspaceRouting=workspace_routing,
                    rateLimitReachedType=reached_type if isinstance(reached_type, str) else None,
                    ordinaryUsageAllowed=ordinary_allowed
                    if isinstance(ordinary_allowed, bool) else None,
                    rateLimits=rate_limits, reason=reason)
    except SessionError as exc:
        return done(ok=False, status="unknown", email=None, planType=None, rateLimits={},
                    reason=redact(str(exc)))
    finally:
        if session is not None:
            session.close()


def list_models(exe, home) -> tuple:
    """model/list 目录（含分页）：rows = [{id, name, efforts, defaultEffort, isDefault, enabled}]。
    未登录也可能返回公共目录（协议行为，如实保留）。返回 (rows, diagnostics)。"""
    session: AppServerSession | None = None
    try:
        try:
            session = AppServerSession(spawn(exe, home, Path(home)))
        except OSError as exc:
            return [], {"reason": "install", "error": redact(str(exc))}
        session.call("initialize", {"clientInfo": CLIENT_INFO,
                                    "capabilities": {"experimentalApi": True}},
                     deadline=time.monotonic() + INITIALIZE_TIMEOUT_S)
        session.write({"method": "initialized"})
        rows, cursor, pages = [], None, 0
        while pages < 10:
            params = {"includeHidden": False}
            if cursor:
                params["cursor"] = cursor
            result = session.call("model/list", params,
                                  deadline=time.monotonic() + INITIALIZE_TIMEOUT_S)
            for row in result.get("data") or []:
                if not isinstance(row, dict):
                    continue
                slug = str(row.get("model") or row.get("id") or "").strip()
                if not slug:
                    continue
                efforts = [str(item.get("reasoningEffort")) for item in row.get("supportedReasoningEfforts") or []
                           if isinstance(item, dict) and item.get("reasoningEffort")]
                default_effort = row.get("defaultReasoningEffort")
                rows.append({"id": slug, "name": str(row.get("displayName") or slug),
                             "efforts": efforts,
                             "defaultEffort": default_effort if isinstance(default_effort, str) else None,
                             "isDefault": row.get("isDefault") is True,
                             "enabled": row.get("hidden") is not True})
            cursor = result.get("nextCursor")
            pages += 1
            if not isinstance(cursor, str) or not cursor:
                break
        return rows, None if rows else {"reason": "response_format"}
    except SessionError as exc:
        return [], {"reason": "authentication" if exc.kind == "auth" else "cli",
                    "error": redact(str(exc))}
    finally:
        if session is not None:
            session.close()
