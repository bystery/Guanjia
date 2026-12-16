"""Core executor adapter contracts, model discovery, and receipt fact attachment."""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, NotRequired, TypedDict
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler

from . import executor_contract
from .account_login import BrowserLogin
from .dispatch_contract import (AccountBinding, DispatchReceipt, ExecutionProfile,
                                derive_facts, merge_config_facts, normalize_model_id)
from .driver_exec import NODE
from .install_paths import InstallPath


class NoRedirect(HTTPRedirectHandler):
    """登录/配额探测用：禁跟随重定向（30x 不自动跳转，由调用方判定登录态）。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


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


_AUTH_STATES = frozenset({"authentication_required", "credential_invalid", "unauthorized",
                          "identity_unknown"})
_AUTH_STATUS_KEYS = ("httpStatus", "statusCode", "httpStatusCode")


def _special_outcome_code(receipt: dict) -> str | None:
    """回执显式结构化字段 → 统一契约标准错误码；无明确证据返回 None。"""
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
    session_rel_paths: tuple[Path, ...] = ()
    profile_env_keys: tuple[str, ...] = ()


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
    refusal_codes: tuple[str, ...] = ()
    site_url: str = ""
    temp_dir_prefixes: tuple[str, ...] = ()
    temp_log_prefixes: tuple[str, ...] = ()
    profile_spec: ProfileSpec | None = None
    quota_layout: str | None = None

    def panel_permissions(self) -> list[dict]:
        return [{"id": mode, "label": label} for mode, label in self.permission_options]

    @property
    def supports_managed_session(self) -> bool:
        return not self.reply_only

    def classify_outcome(self, receipt: dict, *, has_side_effect: bool = False) -> executor_contract.TurnOutcome:
        """单轮回执 → 统一结局分类：结构化特例折叠成统一错误码后交统一契约裁定。"""
        code = _special_outcome_code(receipt)
        folded = {**receipt, "error_code": code} if code else receipt
        return executor_contract.outcome_from_receipt(
            folded,
            has_side_effect=has_side_effect,
            extra_account_codes=self.account_unavailable_codes,
            extra_refusal_codes=self.refusal_codes,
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
                "missing": missing,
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
