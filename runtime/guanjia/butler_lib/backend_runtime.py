"""Shared subprocess and adapter contracts for external executors."""
from __future__ import annotations

import json
import hashlib
import logging
import os
import queue
import re
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, NotRequired, TypedDict
from urllib.parse import unquote, urlsplit

from . import executor_contract, runs_store
from .account_login import BrowserLogin
from .dispatch_contract import (AccountBinding, DispatchReceipt, ExecutionProfile, NOT_SENT,
                                derive_facts, merge_config_facts, normalize_model_id)
from .fs_safety import read_json_dict
from .install_paths import InstallPath, command_on_path, windows_install_candidates
from .process_identity import end_process
from .run_control import popen
from .storage import write_json

try:
    from urllib.request import HTTPRedirectHandler
except ImportError:  # pragma: no cover
    HTTPRedirectHandler = object


class NoRedirect(HTTPRedirectHandler):
    """登录/配额探测用：禁跟随重定向（30x 一律原样返回，由调用方判定登录态）。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

ROOT = Path(__file__).resolve().parent.parent
ASSETS_ROOT = ROOT if (ROOT / "drivers").is_dir() else ROOT / "runtime" / "guanjia"
DRIVERS_DIR = ASSETS_ROOT / "drivers"
BRIDGES_DIR = ASSETS_ROOT / "bridges"
NODE = InstallPath("GUANJIA_NODE", command_on_path("node") or "node",
                   windows_install_candidates("nodejs", "node.exe"), ("node",))
NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def hidden_console_kwargs() -> dict:
    """Return subprocess kwargs keeping Windows console grandchildren hidden.

    `CREATE_NO_WINDOW` gives the child no console, so un-hidden grandchildren
    allocate visible black console windows. `CREATE_NEW_CONSOLE` + `SW_HIDE`
    gives the tree one hidden console to inherit instead.
    """
    if os.name != "nt":
        return {}
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    return {"creationflags": subprocess.CREATE_NEW_CONSOLE, "startupinfo": info}


def node_preload_args() -> tuple[str, ...]:
    """Return Node `--require` args enforcing `windowsHide` on Windows."""
    return ("--require", str(BRIDGES_DIR / "hide_windows_preload.cjs")) if os.name == "nt" else ()
REDACTED = "[REDACTED]"
_SECRET_NAME = (
    r"authorization|auth|(?:set[_-]?)?cookie|(?:x[_-]?)?api[_-]?key|"
    r"(?:(?:access|refresh|id|auth|oauth|security_oauth)[_-]?)?token|"
    r"(?:(?:client|credential|zcode_credential)[_-]?)?secret|"
    r"password|passwd|pwd|credentials?|(?:access|private)[_-]?key|bearer"
)
_SECRET_FIELD_RE = re.compile(
    rf"""(?i)(\b(?:{_SECRET_NAME})\b["']?[ \t]*[:=][ \t]*)"""
    r"""(?:"(?:\\[^\r\n]|[^"\\\r\n])*"|'(?:\\[^\r\n]|[^'\\\r\n])*'|"""
    r"""\[REDACTED\]|(?:bearer|basic)[ \t]+[^\s"',;&}\]]+|(?!\\["'])[^\s"',;&}\]]+)"""
)
_ESCAPED_SECRET_FIELD_RE = re.compile(
    rf"""(?i)(\b(?:{_SECRET_NAME})\b(?:\\["']|["'])?[ \t]*[:=][ \t]*)(\\(["']))(?:(?!\\\3)[^\r\n])*\\\3"""
)
_SECRET_HEADER_RE = re.compile(
    r"""(?im)(^[ \t]*(?:proxy-authorization|authorization|(?:set-)?cookie)[ \t]*:[ \t]*)[^\r\n]+"""
    r"""|(\b(?:proxy-authorization|authorization|(?:set-)?cookie)[ \t]*:[ \t]*)[^\s"'\\][^"'\r\n\\]*"""
)
_SECRET_QUERY_RE = re.compile(
    rf"""(?i)([?&](?:{_SECRET_NAME}|key)=)([^&#\s"'\\]+)"""
)
_SECRET_TOKEN_RE = re.compile(
    r"eyJ[A-Za-z0-9_-]{10,}[.=A-Za-z0-9_-]*|\bsk-[A-Za-z0-9_-]{12,}|"
    r"(?i:\bbearer[ \t]+[A-Za-z0-9._~+/=-]+)"
)

Run = Callable[[str, Path, Path, ExecutionProfile, int | None], DispatchReceipt]

class ModelOffer(TypedDict):
    account: str
    evidence: str
    creditMultiplier: NotRequired[float | None]
    selectable: NotRequired[bool]
    dispatchReason: NotRequired[str]
    nativeId: NotRequired[str]
    isDefault: NotRequired[bool]
    efforts: NotRequired[list[str] | tuple[str, ...]]
    contextWindows: NotRequired[list[int]]
    validUntil: NotRequired[float | None]

class ModelRecord(TypedDict):
    id: str
    offers: list[ModelOffer]
    name: NotRequired[str]
    selectable: NotRequired[bool]

class ModelDiscovery(NamedTuple):
    rows: list[ModelRecord]
    unknown_accounts: int
    source: str
    diagnostics: list

Discover = Callable[[list[AccountBinding]], tuple[list[ModelRecord], int, str] | ModelDiscovery]

def discover_models(pool: list, discover: Callable, source: str, *, offer_flags=("selectable",)) -> ModelDiscovery:
    """Collect account observations and combine their offers by model ID."""
    rows, diagnostics = {}, []
    unknown = 0
    with ThreadPoolExecutor(max_workers=4) as executor:
        for offers, unverified, diagnostic in executor.map(discover, pool):
            unknown += int(unverified)
            if diagnostic is not None:
                diagnostics.append(diagnostic)
            for model, name, offer in offers:
                row = rows.setdefault(model, {"id": model, "name": name, "offers": []})
                row["offers"].append(offer)
    for row in rows.values():
        for flag in offer_flags:
            row[flag] = any(offer[flag] for offer in row["offers"])
    return ModelDiscovery(list(rows.values()), unknown, source, diagnostics)


def merge_project_verification(config: dict, receipt: dict) -> dict:
    status = (receipt.get("verification") or {}).get("project")
    if status not in ("unverified", "mismatch"):
        return config
    detail = ("原生项目路径与订单 cwd 不一致，续聊身份核验会拒绝" if status == "mismatch"
              else "原生项目路径未回读，项目身份未确认")
    return merge_config_facts(config, {"status": status, "detail": detail})


@dataclass(frozen=True)
class CatalogPolicy:
    cache_tag: str = "models-v2"
    offer_evidence: str | None = None
    cache_first: bool = False
    entitlements: bool = False
    account_revision: Callable[[AccountBinding], object] | None = None

    def panel_options(self) -> dict:
        return {"cacheFirst": self.cache_first, "entitlements": self.entitlements}

# 统一结局的结构化特例：只认上游错误结构体里的显式字段，绝不做自由文本正则猜测。
# 单模型限额/该模型未开通 → E_ACCOUNT_MODEL_UNAVAILABLE（契约归类 model_unavailable）；
# 401/凭据失效 → E_ACCOUNT_AUTH_REQUIRED（契约归类 account_unavailable）。
_AUTH_STATES = frozenset({"authentication_required", "credential_invalid", "unauthorized",
                          "identity_unknown"})
_AUTH_STATUS_KEYS = ("httpStatus", "statusCode", "httpStatusCode")


def _special_outcome_code(receipt: dict) -> str | None:
    """回执显式结构化字段 → 统一契约标准错误码；无明确证据返回 None。

    只读识别，不改写原回执；其余分类一律交 executor_contract.outcome_from_receipt。
    """
    is_rate_limit = (
        receipt.get("error_code") == executor_contract.RATE_LIMITED
        or executor_contract._has_429_marker(receipt)
    ) and receipt.get("quotaKind") != "exhausted" and receipt.get("error_code") != executor_contract.QUOTA_EXHAUSTED
    if not is_rate_limit:
        if executor_contract.model_scoped_only(receipt):
            return "E_ACCOUNT_MODEL_UNAVAILABLE"
        native = receipt.get("nativeError")
        if isinstance(native, dict):
            data = native.get("data")
            if executor_contract.model_scoped_only(native) or (
                isinstance(data, dict) and executor_contract.model_scoped_only(data)
            ):
                return "E_ACCOUNT_MODEL_UNAVAILABLE"
    if any(receipt.get(key) in (401, "401") for key in _AUTH_STATUS_KEYS):
        return "E_ACCOUNT_AUTH_REQUIRED"
    if receipt.get("credentialStatus") in _AUTH_STATES:
        return "E_ACCOUNT_AUTH_REQUIRED"
    return None


def reply_fields(reply, source: str, complete: bool, *, partial=None, stream_chars=None) -> dict:
    """Build the common reply fields from the caller's native completion evidence."""
    text = reply if isinstance(reply, str) else ""
    return {
        "reply": text,
        "replySource": source if text else "none",
        "replyComplete": bool(complete),
        "partialReply": bool(text) and not complete if partial is None else bool(partial),
        "streamChars": stream_chars if type(stream_chars) is int and stream_chars >= 0 else len(text),
    }


@dataclass(frozen=True)
class ProfileSpec:
    process_markers: tuple[str, ...]
    credential_names: tuple[str, ...]
    cleanup_folders: tuple[tuple[str, str], ...] = ()
    session_layout: str | None = None


@dataclass(frozen=True)
class Backend:
    run: Run
    discover: Discover
    required_paths: tuple[str, ...]
    default_model: str | None
    permission_mode: str
    default_account: str = "default"
    account_defaults: tuple[tuple[str, str], ...] = ()
    stall_seconds: int = 180
    install_paths: tuple[InstallPath, ...] = ()
    managed_run: Run | None = None
    managed_account_selection: bool = False
    managed_efforts: tuple[str, ...] = ()
    quota: Callable[[dict], dict] | None = None
    browser_login: BrowserLogin | None = None
    native_accounts_only: bool = False
    browser_login_choices: tuple[tuple[str, str, BrowserLogin], ...] = ()
    model_selection: Callable[[str], tuple[str, str | None]] | None = None
    can_set_context: bool = False
    catalog_policy: CatalogPolicy = CatalogPolicy()
    permission_options: tuple[tuple[str, str], ...] = ()
    display_name: str = ""
    availability_probe: Callable[[], dict] | None = None
    reply_only: bool = False
    account_unavailable_codes: tuple[str, ...] = ()
    temp_dir_prefixes: tuple[str, ...] = ()
    temp_log_prefixes: tuple[str, ...] = ()
    profile_spec: ProfileSpec | None = None
    quota_layout: str | None = None

    def panel_permissions(self) -> list[dict]:
        return [{"id": mode, "label": label} for mode, label in self.permission_options]

    def classify_outcome(self, receipt: dict, *, has_side_effect: bool = False) -> executor_contract.TurnOutcome:
        """单轮回执 → 统一结局分类：结构化特例折叠成统一错误码后交统一契约裁定。"""
        code = _special_outcome_code(receipt)
        folded = {**receipt, "error_code": code} if code else receipt
        return executor_contract.outcome_from_receipt(
            folded,
            has_side_effect=has_side_effect,
            extra_account_codes=self.account_unavailable_codes,
        )

    def parse_model(self, model: str) -> tuple[str, str | None]:
        return self.model_selection(model) if self.model_selection else (model, None)

    def select_browser_login(self, provider: str | None) -> tuple[BrowserLogin | None, str | None]:
        if self.browser_login_choices and provider is None:
            provider = self.browser_login_choices[0][0]
        if provider is None:
            return self.browser_login, None
        for choice, _, login in self.browser_login_choices:
            if choice == provider:
                return login, choice
        raise ValueError("请选择当前脚手架支持的登录平台")

    def installed(self) -> bool:
        if self.availability_probe:
            return self.availability()["available"]
        product_paths = [setting for setting in self.install_paths if setting is not NODE]
        return bool(product_paths) and all(Path(setting.value()).is_file() for setting in product_paths)

    def availability(self) -> dict:
        missing = [path for path in self.required_paths if not Path(path).exists()]
        paths = (setting.value() for setting in self.install_paths)
        missing.extend(path for path in paths if not Path(path).is_file())
        if not missing and self.availability_probe:
            return self.availability_probe()
        return {"available": not missing,
                "reason": "missing: " + "; ".join(missing) if missing else "本机依赖在位（只读检查）"}

    def default_pool(self) -> list:
        if self.native_accounts_only:
            return []
        return [{"account": self.default_account, **dict(self.account_defaults)}]

    def runtime_fingerprint(self) -> str:
        paths = (*self.required_paths, *(setting.value() for setting in self.install_paths))
        evidence = []
        for value in paths:
            path = Path(value)
            try:
                path = path.resolve()
                info = path.stat()
                evidence.append((str(path), info.st_size, info.st_mtime_ns))
            except OSError:
                evidence.append((value, None, None))
        return hashlib.sha256(json.dumps(evidence).encode()).hexdigest()

def tail_text(value, limit: int) -> str:
    """Keep the trailing error/output context when truncating to ``limit`` chars."""
    text = str(value or "")
    if limit <= 0 or len(text) <= limit:
        return text
    return ("…" + text[-(limit - 1):]) if limit > 1 else text[-limit:]


def redact(value):
    """Redact free text. Use sanitize_obj for parsed protocol payloads."""
    if not value:
        return value

    def replace_field(match: re.Match) -> str:
        original = match[0][len(match[1]):]
        quote = original[0] if original[0] in ("'", '"') else ""
        return f"{match[1]}{quote}{REDACTED}{quote}"

    text = _ESCAPED_SECRET_FIELD_RE.sub(lambda match: match[1] + match[2] + REDACTED + match[2], str(value))
    text = _SECRET_HEADER_RE.sub(lambda match: (match[1] or match[2]) + REDACTED, text)
    text = _SECRET_QUERY_RE.sub(rf"\g<1>{REDACTED}", text)
    text = _SECRET_FIELD_RE.sub(replace_field, text)
    return _SECRET_TOKEN_RE.sub(REDACTED, text)


_SENSITIVE_KEY_PARTS = (
    "token", "cookie", "password", "passwd", "secret", "credential",
    "authorization", "api_key", "apikey", "access_key", "private_key",
)


def sanitize_obj(obj):
    """Redact structured diagnostics while retaining their JSON shape."""
    if isinstance(obj, dict):
        cleaned = {}
        for key, value in obj.items():
            name = str(key).casefold().replace("-", "_")
            sensitive = name in ("auth", "bearer", "pwd") or any(part in name for part in _SENSITIVE_KEY_PARTS)
            cleaned[key] = REDACTED if sensitive else sanitize_obj(value)
        return cleaned
    if isinstance(obj, (list, tuple)):
        return [sanitize_obj(value) for value in obj]
    return redact(obj) if isinstance(obj, str) else obj


class NativeTurnFiles:
    """Observe stop requests and persist progress for one native turn."""

    def __init__(self, run_dir: Path):
        self.run_id = run_dir.name
        self.progress_path = run_dir / "native-turn.json"
        self._progress_error = None

    def cancel_requested(self) -> bool:
        return runs_store.cancel_requested(self.run_id)

    def read_progress(self) -> dict:
        return read_json_dict(self.progress_path)

    def write_progress(self, **fields) -> None:
        try:
            write_json(self.progress_path, {"updatedAt": time.time(), **fields})
        except OSError as exc:
            detail = redact(str(exc))
            if detail != self._progress_error:
                logging.getLogger(__name__).warning("Native progress unavailable at %s: %s: %s",
                                                    self.progress_path, type(exc).__name__, detail)
            self._progress_error = detail


def extract_message_text(message: dict) -> str:
    """Extract user-visible text blocks from a native assistant message payload."""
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


class StreamReplyAccumulator:
    """Deduplicate streamed assistant deltas against authoritative messages across tool turns."""

    def __init__(self) -> None:
        self._order: list[str] = []
        self._texts: dict[str, str] = {}
        self._superseded: set[str] = set()
        self._after_tool: dict[str, bool] = {}
        self._generation = 0
        self._anonymous = 0

    def add(self, key: str | None, text: str, *, append: bool,
            authoritative: bool = False) -> bool:
        if not text:
            return False
        if authoritative:
            self._superseded.add(f"__stream__-{self._generation}")
            if not key or key == "__stream__":
                self._anonymous += 1
                key = f"authoritative-{self._anonymous}"
        elif not key or key == "__stream__":
            key = f"__stream__-{self._generation}"
        self._texts[key] = self._texts.get(key, "") + text if append else text
        self._after_tool.pop(key, None)
        self._after_tool[key] = authoritative
        if key not in self._order:
            self._order.append(key)
        if authoritative:
            self._generation += 1
        return True

    def tool_boundary(self) -> None:
        self._after_tool.clear()
        self._generation += 1

    def text(self) -> str:
        return "\n".join(self._texts[key] for key in self._order if key not in self._superseded)

    def final_message(self) -> tuple[str, bool]:
        for key in reversed(self._after_tool):
            if key not in self._superseded:
                return self._texts[key], self._after_tool[key]
        return "", False


class JsonLineSession:
    """Own a child's NDJSON frame queue, stdio logs and process shutdown."""

    def __init__(self, proc: subprocess.Popen, io_log: Path | None = None):
        self.proc = proc
        self._frames = queue.SimpleQueue()
        self._eof = False
        self._stderr = deque(maxlen=64)
        self._log_lock = threading.Lock()
        self._io_log = io_log
        self._readers = (
            threading.Thread(target=self._read_stdout, daemon=True),
            threading.Thread(target=self._read_stderr, daemon=True),
        )
        for reader in self._readers:
            reader.start()

    @staticmethod
    def _line(raw: bytes | str) -> str:
        return (raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw).rstrip("\r\n")

    def _log(self, direction: str, line: str) -> None:
        with self._log_lock:
            if self._io_log is None:
                return
            try:
                with self._io_log.open("a", encoding="utf-8") as handle:
                    handle.write(f"{direction} {line}\n")
            except OSError as exc:
                logging.getLogger(__name__).warning("Native I/O log unavailable at %s: %s: %s",
                                                    self._io_log, type(exc).__name__, redact(str(exc)))
                self._io_log = None

    def _read_stdout(self) -> None:
        try:
            for raw in self.proc.stdout:
                line = self._line(raw)
                if not line.strip():
                    continue
                try:
                    frame = json.loads(line)
                except json.JSONDecodeError:
                    self._log("<", redact(line))
                    continue
                if self._io_log is not None:
                    self._log("<", json.dumps(sanitize_obj(frame), ensure_ascii=False))
                if isinstance(frame, dict):
                    self._frames.put(frame)
        except (OSError, ValueError) as exc:
            self._frames.put(exc)
        finally:
            self._frames.put(None)

    def _read_stderr(self) -> None:
        try:
            for raw in self.proc.stderr:
                line = self._line(raw)
                if line.strip():
                    cleaned = redact(line)
                    self._stderr.append(cleaned)
                    self._log("!", cleaned)
        except (OSError, ValueError) as exc:
            self._stderr.append(f"{type(exc).__name__}: {redact(str(exc))}")

    def receive(self, timeout: float | None = None) -> dict | None:
        if self._eof:
            return None
        frame = self._frames.get(timeout=timeout)
        if isinstance(frame, Exception):
            raise OSError(f"Native stdout read failed: {type(frame).__name__}: {redact(str(frame))}") from frame
        self._eof = frame is None
        return frame

    def send(self, payload: dict) -> None:
        line = json.dumps(payload, ensure_ascii=False)
        data = line + "\n"
        self.proc.stdin.write(data.encode("utf-8") if getattr(self.proc.stdin, "encoding", None) is None else data)
        self.proc.stdin.flush()
        if self._io_log is not None:
            self._log(">", json.dumps(sanitize_obj(payload), ensure_ascii=False))

    def stderr_preview(self) -> str:
        return "\n".join(self._stderr.copy()).strip()

    def close(self, *, grace: float) -> str:
        try:
            try:
                if self.proc.stdin is not None:
                    self.proc.stdin.close()
            except OSError:
                pass  # Child may already have closed stdin (BrokenPipeError / Windows EINVAL).
            try:
                self.proc.wait(timeout=grace)
                return "exited"
            except subprocess.TimeoutExpired:
                return end_process(self.proc)
        finally:
            for reader in self._readers:
                reader.join(timeout=1)
            if any(reader.is_alive() for reader in self._readers):
                # A grandchild inherited stdout/stderr after the direct child exited;
                # terminate the process tree so pipe write-ends close before closing BufferedReaders.
                try:
                    end_process(self.proc)
                except (OSError, subprocess.TimeoutExpired):
                    pass
                for reader in self._readers:
                    reader.join(timeout=1)
            for reader, pipe in zip(self._readers, (self.proc.stdout, self.proc.stderr)):
                if pipe is not None and not reader.is_alive():
                    try:
                        pipe.close()
                    except OSError:
                        pass


def native_path(raw) -> Path | None:
    """原生回读路径归一：Windows 绝对路径、/D:/ URI 路径、file:// URI、百分号转义。
    解析不出绝对路径返回 None；各适配器的原生路径比对统一走这里。"""
    if isinstance(raw, Path):
        raw = str(raw)
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    parsed = urlsplit(text)
    if parsed.scheme.casefold() == "file":
        path_text = unquote(parsed.path)
        if parsed.netloc and parsed.netloc.casefold() != "localhost":
            path_text = f"//{parsed.netloc}{path_text}"
        if os.name == "nt" and re.match(r"^/[A-Za-z]:", path_text):
            path_text = path_text[1:]
        text = path_text
    elif os.name == "nt" and re.match(r"^/[A-Za-z]:[/\\]", text):
        text = unquote(text[1:])
    elif "%" in text:
        text = unquote(text)
    path = Path(text)
    if not path.is_absolute():
        return None
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return None

def same_path(left, right) -> bool:
    """原生路径与订单路径是否指向同一位置（Windows 大小写不敏感）。"""
    a, b = native_path(left), native_path(right)
    if a is None or b is None:
        return False
    if os.name == "nt":
        return os.path.normcase(str(a)) == os.path.normcase(str(b))
    return a == b

# Windows CreateProcess 命令行上限 32767 字符：经 -p argv 传 Prompt 的执行者
# 须先做长度预检，超限明确报错，绝不静默裁剪后继续。
WIN_CMDLINE_LIMIT = 32767

def cmdline_transport_error(args) -> dict | None:
    """命令行长度预检：超限返回 not_sent + E_PROMPT_TRANSPORT_LIMIT（未发送、未裁剪）；
    非 Windows 或长度安全返回 None。优先改用支持 stdin/文件输入的执行者。"""
    if os.name != "nt":
        return None
    command_line = subprocess.list2cmdline(args)
    length = len(command_line.encode("utf-16-le", errors="surrogatepass")) // 2 + 1
    if length <= WIN_CMDLINE_LIMIT:
        return None
    return {"accepted": False, "dispatchState": NOT_SENT,
            "error_code": "E_PROMPT_TRANSPORT_LIMIT",
            "error": (f"Prompt 经命令行 -p 传递超出 Windows 命令行上限（{length} > "
                      f"{WIN_CMDLINE_LIMIT} 个 UTF-16 代码单元，含终止符）；未发送、未裁剪。请改用支持 stdin/文件输入的"
                      "执行者，或在本轮目标中精简后重试。")}

def verify_project(receipt: dict, requested, observed) -> bool:
    match = same_path(observed, requested)
    receipt["projectVerified"] = match
    receipt.setdefault("verification", {})["project"] = "match" if match else "mismatch" if observed else "unverified"
    return match


def attach_facts(receipt: dict, *, requested_model: str | None = None, acceptance: dict | None = None,
                 requested_permission: str | None = None, require_permission: bool = False,
                 requested_provider: str | None = None, model_aliases: tuple[str, ...] = (),
                 execution: dict | None = None, credential_fingerprint: str | None = None) -> dict:
    """Finish an adapter receipt with centrally derived configuration and execution facts."""
    if credential_fingerprint is not None:
        receipt["managedCredentialFingerprint"] = credential_fingerprint
    effective = receipt.get("effectiveConfig") or {}
    enriched = {**receipt, "requestedModel": requested_model or receipt.get("requestedModel")}
    facts = derive_facts(enriched, acceptance)
    observed_model = effective.get("modelId")
    if facts["config"]["status"] == "mismatch" and model_aliases:
        if normalize_model_id(observed_model) in map(normalize_model_id, model_aliases):
            facts["config"] = {"status": "match",
                              "detail": f"模型回读与请求一致（请求 {requested_model}，回读 {observed_model}，思考档变体）"}
    config = facts["config"]
    observed_provider = effective.get("providerId")
    if (config["status"] == "match" and requested_provider and isinstance(observed_provider, str)
            and observed_provider and normalize_model_id(observed_provider) != normalize_model_id(requested_provider)):
        config = {"status": "mismatch",
                  "detail": f"配置不符合要求：请求提供商 {requested_provider}，回读 {observed_provider}"}
    config = merge_project_verification(config, receipt)
    if requested_permission:
        observed = effective.get("permissionMode") or receipt.get("effectivePermissionMode")
        if observed and observed != requested_permission:
            config = merge_config_facts(config, {"status": "mismatch",
                "detail": f"配置不符合要求：请求权限档 {requested_permission}，回读 {observed}"})
        elif require_permission and not observed:
            config = merge_config_facts(config, {"status": "unverified", "detail": "权限档未回读，无法确认配置符合"})
    facts["config"] = config
    if execution is not None:
        facts["execution"] = execution
    receipt["facts"] = facts
    return receipt


LOCAL_WAIT_UNCONFIRMED = "E_LOCAL_WAIT_UNCONFIRMED"
LOCAL_WAIT_MESSAGE = "本次本地观察未确认，远端可能仍在执行，继续查询同一 runId"

def timeout_receipt(started: float, timeout_s: int | None) -> dict:
    # 局部等待预算耗尽只说明本次观察未确认，不是远端失败/停止的证据；
    # 终态保持 unknown，产物仍由 accept_order 独立核验。
    return {"accepted": False,
            "error_code": LOCAL_WAIT_UNCONFIRMED,
            "dispatchState": "unknown",
            "error": (f"local wait unconfirmed after {timeout_s}s：{LOCAL_WAIT_MESSAGE}"
                      "（不视为远端失败或停止；已交付产物仍由 accept_order 独立核验）"),
            "elapsed_ms": int((time.monotonic() - started) * 1000)}

def parse_json_object(text: str) -> dict | None:
    """统一 JSON 解析入口：整体 json.loads → NDJSON 逐行取最后一个合法对象 →
    json.JSONDecoder().raw_decode 从首个 { 严格解析多行（含前导日志噪声）。
    顶层必须是 dict；不做正则猜测，解析不出返回 None。"""
    text = (text or "").strip()
    if not text:
        return None
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else None
    except ValueError:
        pass
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            rows.append(value)
    if rows:
        return rows[-1]
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            value, _ = decoder.raw_decode(text, start)
        except ValueError:
            start = text.find("{", start + 1)
            continue
        return value if isinstance(value, dict) else None
    return None

def _receipt_shape_ok(value) -> bool:
    if not isinstance(value, dict) or not isinstance(value.get("accepted"), bool):
        return False
    return all(value.get(key) is None or isinstance(value.get(key), str)
               for key in ("dispatchState", "reply", "error"))

def parse_driver_output(stdout: str) -> dict | None:
    """驱动回执解析：统一入口 + 必需字段类型校验（accepted 必须是 bool）。"""
    value = parse_json_object(stdout)
    return value if value is not None and _receipt_shape_ok(value) else None

def write_io_logs(base: Path, stdout: str, stderr: str) -> dict:
    """完整 stdout/stderr 脱敏后落盘（<base>.stdout.log / <base>.stderr.log），
    回执只带摘要+日志路径。落盘失败不阻断派工，如实置 None。"""
    paths = {}
    try:
        base.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return {"stdout_log": None, "stderr_log": None}
    for key, suffix, text in (("stdout_log", "stdout", stdout), ("stderr_log", "stderr", stderr)):
        path = base.with_name(f"{base.name}.{suffix}.log")
        try:
            path.write_text(redact(text or ""), encoding="utf-8")
            paths[key] = str(path)
        except OSError:
            paths[key] = None
    return paths

def timeout_logs(base: Path, exc: subprocess.TimeoutExpired) -> dict:
    out, err = exc.stdout or b"", exc.stderr or b""
    if isinstance(out, bytes):
        out = out.decode("utf-8", "replace")
    if isinstance(err, bytes):
        err = err.decode("utf-8", "replace")
    return write_io_logs(base, out, err)

def driver_result_receipt(result: dict | None, *, stdout: str, stderr: str, exit_code: int,
                          elapsed_ms: int, log_base: Path) -> dict:
    """驱动回执统一收尾：完整日志落盘 + 退出码交叉保留 + 预览附日志路径。
    解析失败/类型错 → E_DRIVER_OUTPUT_INVALID（执行终态未知，不伪造 not_sent）。"""
    logs = write_io_logs(log_base, stdout, stderr)
    if result is None:
        return {"accepted": False, "error_code": "E_DRIVER_OUTPUT_INVALID",
                "error": (f"driver output invalid; stdout_tail={redact(stdout)[-400:]}; "
                          f"stderr_tail={redact(stderr)[-400:]}; stdout_log={logs['stdout_log']}"),
                "elapsed_ms": elapsed_ms, "exit_code": exit_code, **logs}
    result["elapsed_ms"] = result.get("elapsed_ms") or elapsed_ms
    result["exit_code"] = exit_code
    result["stderr_tail"] = redact(stderr)[-600:] or None
    result.update(logs)
    # 退出码与结构化回执交叉校验：驱动声称 accepted 却非零退出
    # （打印结果后崩溃等）→ 终态降级 unknown，不伪造 completed。
    if result.get("accepted") is True and exit_code != 0:
        result["accepted"] = False
        result["dispatchState"] = "unknown"
        result["error_code"] = result.get("error_code") or "E_DRIVER_EXIT_MISMATCH"
        result["error"] = ((result.get("error") or "")
                           + f"（驱动回执 accepted 但退出码 {exit_code} 非零，终态降级 unknown，继续查询同一 runId）").strip()
    return result

def _wait_driver(proc, timeout_s, cancel_requested, cancel_pipe):
    if cancel_requested is None:
        return proc.communicate(timeout=timeout_s)
    deadline = None if timeout_s is None else time.monotonic() + timeout_s
    while True:
        if not cancel_pipe.closed and cancel_requested():
            try:
                cancel_pipe.write(b"cancel\n")
            except BrokenPipeError:
                logging.getLogger(__name__).warning("Driver %s closed its cancellation pipe", proc.pid)
            finally:
                cancel_pipe.close()
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout_s)
        try:
            return proc.communicate(timeout=0.25 if remaining is None else min(0.25, remaining))
        except subprocess.TimeoutExpired:
            continue


def run_driver(driver: str, cfg_path: Path, cfg: dict, timeout_s: int | None = None, *,
               on_spawn=None, cancel_requested: Callable[[], bool] | None = None) -> dict:
    """派工给 drivers/*.mjs 薄驱动。驱动 stdout 只输出机器结果 JSON，stderr 诊断。
    timeout_s=None 完成驱动：subprocess 等待不带截止，进程退出即完成事件。"""
    write_json(cfg_path, cfg)
    t0 = time.monotonic()
    try:
        with ExitStack() as stack:
            driver_input = cancel_pipe = None
            if cancel_requested is not None:
                read_fd, write_fd = os.pipe()
                driver_input = stack.enter_context(os.fdopen(read_fd, "rb"))
                cancel_pipe = stack.enter_context(os.fdopen(write_fd, "wb", buffering=0))
            spawn_kwargs = hidden_console_kwargs() if driver == "qoder_turn.mjs" else {"creationflags": NO_WINDOW}
            proc = stack.enter_context(popen([NODE.require(), str(DRIVERS_DIR / driver), str(cfg_path)],
                                            stdin=driver_input, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                            **spawn_kwargs))
            if driver_input is not None:
                driver_input.close()
            try:
                if on_spawn is not None:
                    on_spawn(proc.pid)
                stdout, stderr = _wait_driver(proc, timeout_s, cancel_requested, cancel_pipe)
            except subprocess.TimeoutExpired as exc:
                end_process(proc)
                exc.stdout, exc.stderr = proc.communicate()
                raise
            except BaseException:
                end_process(proc)
                proc.communicate()
                raise
    except subprocess.TimeoutExpired as exc:
        return {**timeout_receipt(t0, timeout_s), **timeout_logs(cfg_path, exc)}
    out = stdout.decode("utf-8", "replace")
    err = stderr.decode("utf-8", "replace")
    elapsed = int((time.monotonic() - t0) * 1000)
    return driver_result_receipt(parse_driver_output(out), stdout=out, stderr=err,
                                 exit_code=proc.returncode, elapsed_ms=elapsed, log_base=cfg_path)
