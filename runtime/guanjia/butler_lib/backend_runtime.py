"""Shared subprocess and adapter contracts for external executors."""
from __future__ import annotations

import json
import hashlib
import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, NotRequired, Protocol, TypedDict
from urllib.parse import unquote, urlsplit

from . import executor_contract
from .account_login import BrowserLogin
from .dispatch_contract import (AccountBinding, DispatchReceipt, ExecutionProfile, NOT_SENT,
                                derive_facts)
from .install_paths import InstallPath, command_on_path, windows_install_candidates
from .process_identity import end_process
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
_TOKEN_RE = re.compile(r"eyJ[A-Za-z0-9_-]{10,}[.=A-Za-z0-9_-]*")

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


class ExecutorAdapter(Protocol):
    """Formal adapter contract satisfied by all registered executors."""

    default_model: str | None
    default_account: str
    reply_only: bool
    native_accounts_only: bool
    managed_account_selection: bool
    managed_efforts: tuple[str, ...]
    can_set_context: bool
    display_name: str

    def installed(self) -> bool: ...
    def availability(self) -> dict: ...
    def default_pool(self) -> list: ...
    def parse_model(self, model: str) -> tuple[str, str | None]: ...
    def classify_outcome(self, receipt: dict, *, has_side_effect: bool = False) -> executor_contract.TurnOutcome: ...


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
  # 运行中纠偏：原生通道存在才为 True（如 stream-json 双向 stdin 可
  # 中途注入 user 消息）。缺省 False=如实上报不支持，绝不以 stop→resume 冒充。
    quota: Callable[[dict], dict] | None = None
    browser_login: BrowserLogin | None = None
    native_accounts_only: bool = False
    browser_login_choices: tuple[tuple[str, str, BrowserLogin], ...] = ()
    model_selection: Callable[[str], tuple[str, str | None]] | None = None
    can_set_context: bool = False
    catalog_policy: CatalogPolicy = CatalogPolicy()
    project_rule_files: tuple[str, ...] = ("AGENTS.md",)
    permission_options: tuple[tuple[str, str], ...] = ()
    display_name: str = ""
    aliases: tuple[str, ...] = ()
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

def redact(value):
    return _TOKEN_RE.sub("eyJ<redacted>", str(value)) if value else value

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

def merge_attachments(prompt: str, attachments) -> tuple[str, dict | None]:
    """CLI 侧：附带文件绝对路径以「随单附带文件」清单完整并入 prompt（不截断不摘要）。

    文件不可读/非绝对路径 → not_sent 明确报错，绝不缺材料静默发送。
    """
    if not attachments:
        return prompt, None
    if not isinstance(attachments, (list, tuple)):
        return "", {"accepted": False, "dispatchState": NOT_SENT, "error_code": "E_ATTACHMENT_INVALID",
                    "error": "attachments 必须是绝对路径数组"}
    lines = []
    for raw in attachments:
        path = Path(raw) if isinstance(raw, str) and raw.strip() else None
        if path is None or not path.is_absolute():
            return "", {"accepted": False, "dispatchState": NOT_SENT, "error_code": "E_ATTACHMENT_INVALID",
                        "error": f"授权材料必须是绝对路径: {raw!r}"}
        try:
            if not path.is_file():
                raise OSError("不是可读文件")
            with path.open("rb") as handle:
                handle.read(1)
        except OSError as exc:
            return "", {"accepted": False, "dispatchState": NOT_SENT, "error_code": "E_ATTACHMENT_UNREADABLE",
                        "error": f"授权材料不可读: {path}（{exc}）"}
        lines.append(f"- {path}")
    merged = (f"{prompt}\n\n【随单附带文件】\n以下附带文件已随本任务一并给出（完整清单共 "
              f"{len(lines)} 项），请一并查看；同时可按需查阅工作目录内其他相关文件：\n" + "\n".join(lines))
    return merged, None

def attach_facts(receipt: dict, *, requested_model: str | None = None,
                 acceptance: dict | None = None) -> dict:
    """缺 facts 时按权威推导补齐；已有更丰富原生证据的 facts 不覆盖。"""
    if "facts" not in receipt:
        enriched = {**receipt, "requestedModel": requested_model or receipt.get("requestedModel")}
        receipt["facts"] = derive_facts(enriched, acceptance)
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
                "error": (f"driver output invalid; stdout_tail={redact(stdout[-400:])}; "
                          f"stderr_tail={redact(stderr[-400:])}; stdout_log={logs['stdout_log']}"),
                "elapsed_ms": elapsed_ms, "exit_code": exit_code, **logs}
    result["elapsed_ms"] = result.get("elapsed_ms") or elapsed_ms
    result["exit_code"] = exit_code
    result["stderr_tail"] = redact(stderr[-600:]) or None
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

def run_driver(driver: str, cfg_path: Path, cfg: dict, timeout_s: int | None = None, *, on_spawn=None) -> dict:
    """派工给 drivers/*.mjs 薄驱动。驱动 stdout 只输出机器结果 JSON，stderr 诊断。
    timeout_s=None 完成驱动：subprocess 等待不带截止，进程退出即完成事件。"""
    write_json(cfg_path, cfg)
    t0 = time.monotonic()
    try:
        with subprocess.Popen([NODE.require(), str(DRIVERS_DIR / driver), str(cfg_path)],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NO_WINDOW) as proc:
            try:
                if on_spawn is not None:
                    on_spawn(proc.pid)
                stdout, stderr = proc.communicate(timeout=timeout_s)
            except subprocess.TimeoutExpired as exc:
                end_process(proc)
                exc.stdout, exc.stderr = proc.communicate()
                raise
            except BaseException:
                end_process(proc)
                proc.communicate()
                raise
    except subprocess.TimeoutExpired as exc:
        return attach_facts({**timeout_receipt(t0, timeout_s), **timeout_logs(cfg_path, exc)},
                            requested_model=cfg.get("model"))
    out = stdout.decode("utf-8", "replace")
    err = stderr.decode("utf-8", "replace")
    elapsed = int((time.monotonic() - t0) * 1000)
    return attach_facts(driver_result_receipt(parse_driver_output(out), stdout=out, stderr=err,
                                              exit_code=proc.returncode, elapsed_ms=elapsed, log_base=cfg_path),
                        requested_model=cfg.get("model"))
