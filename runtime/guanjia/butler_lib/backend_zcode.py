"""ZCode app-server adapter and isolated data root."""
from __future__ import annotations

import base64
import binascii
import ctypes
import hashlib
import json
import re
import os
import secrets
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime
from functools import partial
from pathlib import Path

from .account_login import BrowserLogin, LoginFailure, profile_directory
from .dispatch_contract import AccountBinding, DispatchReceipt, ExecutionProfile
from .backend_runtime import (Backend, CatalogPolicy, DRIVERS_DIR, ModelDiscovery, NODE, NO_WINDOW,
                              attach_facts, merge_attachments, run_driver,
                              same_path)
from .dispatch_contract import (NOT_SENT, QUOTA_EXHAUSTED, RATE_LIMITED, UNKNOWN, derive_facts,
                                merge_config_facts, model_config_fact, normalize_model_id,
                                not_sent_refusal)
from .zcode_guard import guarded_run_driver

from .install_paths import windows_file_version, windows_product_path

_ZCODE_CLI_REL = "resources/glm/zcode.cjs"
ZCODE_CJS = windows_product_path("GUANJIA_ZCODE_CJS", "ZCode", _ZCODE_CLI_REL)
ZCODE_ELECTRON = windows_product_path("GUANJIA_ZCODE_ELECTRON", "ZCode", "ZCode.exe",
                                      aliases=("ZCODE_ELECTRON_BIN",))
# 仅一次性迁移脚本读取本机旧档使用；运行时绝不回落到此路径。
ZCODE_LEGACY_HOME = os.environ.get("GUANJIA_ZCODE_SEED_DIR") or str(Path.home() / ".zcode/v2")
ZCODE_SECRET_FILE = ".credential-secret"
ZCODE_SECRET_ENV = "ZCODE_CREDENTIAL_SECRET"
ZCODE_KEYRING_SERVICE = "ZCode Credential Encryption"
ZCODE_SEED_FILES = ("provider_config.json", "config.json", "credentials.json", "onboarding-record.json")
ZCODE_LOGIN_FILES = ("provider_config.json", "credentials.json")
ZCODE_DEFAULT_MODEL = "GLM-5.2-sophnet"
_PERMISSION = "yolo"
_QUOTA_CODES = frozenset({"insufficient_quota", "credit_balance_exhausted", "organization_spend_limit_exceeded",
                          "project_spend_limit_exceeded", "organization_usage_limit_exceeded",
                          "exceeded_current_quota_error", "2056", "20097", "1316", "1317", "1318",
                          "1319", "1320", "1321"})
_RATE_CODES = frozenset({"1310", "rate_limit_error", "rate_limit_reached_error", "model_rate_limited"})
# 单模型限额/该模型未开通只认上游错误结构体的显式标记，不读自由文本、无全局正则层。
_MODEL_SCOPE_FLAGS = ("modelScopedLimit", "modelScoped", "perModelLimit")
_MODEL_SCOPE_CODES = frozenset({"model_rate_limited", "model_quota_exceeded",
                                "model_not_available", "e_model_not_allowed",
                                "e_account_model_unavailable"})


def _model_scoped_only(fields: dict) -> bool:
    return (any(fields.get(key) is True for key in _MODEL_SCOPE_FLAGS)
            or any(str(fields.get(key) or "").casefold() in _MODEL_SCOPE_CODES
                   for key in ("code", "providerCode", "providerBusinessCode", "reason")))


_START_PLAN_PROVIDERS = frozenset(f"account:{family}-start-plan" for family in ("bigmodel", "zai"))
_SUBSCRIPTION_PROVIDER = re.compile(r"account:(?:bigmodel|zai)-(?:individual|team)-coding-plan")
# zcode.cjs 内部把 builtin:* 规范化为 account:*/api provider id；两侧都要识别。
_BUILTIN_PROVIDER_ALIASES = {
    "builtin:bigmodel": "bigmodel-api",
    "builtin:zai": "zai-api",
    "builtin:bigmodel-start-plan": "account:bigmodel-start-plan",
    "builtin:zai-start-plan": "account:zai-start-plan",
    "builtin:bigmodel-coding-plan": "account:bigmodel-individual-coding-plan",
    "builtin:zai-coding-plan": "account:zai-individual-coding-plan",
}
_LOGIN_ENDPOINTS = {"bigmodel": ("bigmodel.cn", "/login"), "zai": ("chat.z.ai", "/api/oauth/authorize")}


def canonical_provider(provider: str | None) -> str | None:
    if not isinstance(provider, str):
        return None
    return _BUILTIN_PROVIDER_ALIASES.get(provider, provider)


def canonical_family(family: str | None) -> str | None:
    # zai_cn 是 zai 的国内凭据域，套餐路由与 builtin:zai-* 同等对待。
    return "zai" if family == "zai_cn" else family


def _native_home(entry: dict) -> Path | None:
    reference = entry.get("nativeProfile")
    return profile_directory("zcode", reference) if reference else None


def _profile_file(home: Path, name: str) -> Path:
    return home / ".zcode" / "v2" / name


def _usable_profile(home: Path) -> bool:
    return all(path.is_file() and path.resolve() == path and path.stat().st_size > 0
               for path in (_profile_file(home, name) for name in ZCODE_LOGIN_FILES))


def _secret_file(home: Path) -> Path:
    return _profile_file(home, ZCODE_SECRET_FILE)


def ensure_credential_secret(home: Path) -> str:
    """每个隔离账号独享 >=32 字节随机 secret（0o600），enc:v1: 凭据统一用它。"""
    path = _secret_file(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        existing = path.read_text(encoding="utf-8").strip()
    except OSError:
        existing = ""
    if len(existing) >= 32 and re.fullmatch(r"[A-Za-z0-9]+", existing):
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return existing
    value = secrets.token_hex(32)
    temporary = path.with_name(path.name + ".tmp." + str(os.getpid()))
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(value + "\n")
    os.replace(temporary, path)
    return value


def credential_secret_env(home: Path) -> dict:
    return {ZCODE_SECRET_ENV: ensure_credential_secret(home)}


def ensure_isolated_telemetry(home: Path) -> Path:
    """隔离账号自持设备态，绝不从 ~/.zcode/v2 复制。"""
    path = _profile_file(home, "telemetry-state.json")
    if path.is_file() and path.stat().st_size > 0:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"deviceMid": secrets.token_hex(16)}, ensure_ascii=False)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(payload)
    return path


def _builtin_config() -> Path | None:
    cli = Path(ZCODE_CJS.require())
    candidates = (cli.parent.parent / "config/provider/zcode-builtin.json",
                  cli.parent / "provider/zcode-builtin.json")
    return next((path for path in candidates if path.is_file()), None)


def _login_launch(home: Path, *, family: str = "bigmodel") -> tuple[list[str], dict]:
    if family not in _LOGIN_ENDPOINTS:
        raise ValueError("ZCode 登录平台无效")
    cli = Path(ZCODE_CJS.require())
    builtin = _builtin_config()
    if not builtin:
        raise ValueError("本机 ZCode 缺少内置提供商配置")
    personal = _profile_file(home, "provider_config.json")
    personal.parent.mkdir(parents=True, exist_ok=True)
    # 空覆盖层阻止 ZCode 导入桌面用户旧配置；secret 与设备态全部隔离自持。
    personal.write_text(json.dumps({"schemaVersion": 1, "config": {
        "providerConfigRules": {"providerRules": []},
        "modelConfigRules": {"providerModelRules": [], "manualProviderModelRules": []},
    }}), encoding="utf-8")
    ensure_isolated_telemetry(home)
    env = {**os.environ, **credential_secret_env(home),
           "ELECTRON_RUN_AS_NODE": "1", "ZCODE_DATA_BASE_DIR": str(home),
           "ZCODE_BUILTIN_PROVIDER_CONFIG_FILE": str(builtin),
           "ZCODE_PERSONAL_PROVIDER_CONFIG_FILE": str(personal)}
    electron = ZCODE_ELECTRON.require()
    if family == "zai":
        version = windows_file_version(electron)
        if not version:
            raise LoginFailure("incompatible_version", "无法读取本机 ZCode 版本")
        return [NODE.require(), str(DRIVERS_DIR / "zcode_zai_login.mjs"), str(personal.parent), version], env
    return [electron, str(cli), "login", family, "--no-browser", "--json"], env


def _confirm_login(home: Path, output: str, *, family: str = "bigmodel") -> dict | None:
  # The official CLI prints the URL first and ends with a machine-readable receipt.
    if not _usable_profile(home):
        return None
    decoder = json.JSONDecoder()
    for match in reversed(list(re.finditer(r"(?m)^[ \t]*\{", output))):
        try:
            result, _ = decoder.raw_decode(output, match.end() - 1)
            if family == "zai" and result.get("status") == "authorized" and result.get("provider") == family:
                digest = result.get("identityDigest")
                if isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest):
                    binding = {"nativeAuthFamily": family, "identityDigest": digest}
                    try:
                        config = json.loads(_profile_file(home, "config.json").read_text(encoding="utf-8"))
                    except (OSError, ValueError, AttributeError):
                        return binding
                    provider = canonical_provider(config.get("nativeProvider") or result.get("nativeProvider"))
                    model = config.get("nativeModel") or result.get("nativeModel")
                    if isinstance(provider, str) and isinstance(model, str) and model:
                        binding.update(nativeProvider=provider, nativeModel=model)
                    return binding
            provider, model = result["model"].split("/", 1)
            identity = result["user"]["user_id"]
            if (result["status"] != "ready" or result["provider"] != family
                    or not all(isinstance(item, str) and item for item in (provider, model, identity))
                    or Path(result["credentialsPath"]).resolve() != _profile_file(home, "credentials.json")
                    or Path(result["configPath"]).resolve() != _profile_file(home, "provider_config.json")):
                continue
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        return {"nativeProvider": provider, "nativeModel": model,
                "identityDigest": hashlib.sha256(identity.encode("utf-8")).hexdigest()}
    return None


def _attach_native_profile(cfg: dict, home: Path, entry: dict) -> None:
    cfg.update(seedFiles=list(ZCODE_LOGIN_FILES if entry.get("nativeProvider") or entry.get("nativeAuthFamily")
                             else ZCODE_SEED_FILES),
               personalProviderConfigFile=str(_profile_file(home, "provider_config.json")),
               requireNativeRoute=bool(entry.get("nativeAuthFamily")),
               identityDigest=entry.get("identityDigest"))


def _login_url(url, *, family: str = "bigmodel") -> bool:
    return (url.netloc, url.path) == _LOGIN_ENDPOINTS[family]


def _login_failure(output: str) -> LoginFailure | None:
    stages = {"init": "授权初始化", "poll": "授权回执", "exchange": "授权兑换",
              "identity": "账号身份核验", "profile": "账号档案保存"}
    reasons = {"network": "网络连接失败", "format": "响应格式已变化", "failed": "厂商拒绝授权",
               "expired": "授权已超时", "save_failed": "无法写入本地凭据",
               "model_unavailable": "CLI 未声明可用的原生模型"}
    if match := re.search(r"(?m)^ZCODE_ZAI_LOGIN=(init|poll|exchange|identity|profile):"
                          r"(network|format|failed|expired|save_failed|model_unavailable|http_\d{3}|business_-?\d{1,16})\s*$", output):
        stage, reason = match.groups()
        code = {"init": "link_unavailable", "identity": "identity_unverified",
                "profile": "profile_save_failed"}.get(stage, "authorization_failed")
        code = {"failed": "authorization_denied", "expired": "expired"}.get(reason, code)
        return LoginFailure(code, f"Z.ai {stages[stage]}：{reasons.get(reason, reason.replace('_', ' '))}")
    messages = {
        "@napi-rs/keyring": ("credential_storage_unavailable", "ZCode 4.0.0 缺少 @napi-rs/keyring：请确认已注入独立 ZCODE_CREDENTIAL_SECRET 绕开系统凭据库"),
        "System credential storage is unavailable": ("credential_storage_unavailable", "ZCode 4.0.0 系统凭据存储不可用：请确认已为隔离账号注入独立 ZCODE_CREDENTIAL_SECRET"),
        "CREDENTIAL_SECURE_STORAGE_UNAVAILABLE": ("credential_storage_unavailable", "ZCode 4.0.0 凭据安全存储不可用：请确认已注入独立 ZCODE_CREDENTIAL_SECRET"),
        "Login succeeded but updating ZCode config failed.": ("profile_save_failed", "ZCode 已授权，保存模型配置失败"),
        "Login succeeded but writing credentials failed.": ("profile_save_failed", "ZCode 已授权，保存账号凭据失败"),
        "Invalid OAuth ready response data": ("identity_unverified", "ZCode 授权回执缺少账号或凭据信息"),
        "Invalid OAuth init response data": ("authorization_failed", "ZCode 授权初始化响应无效"),
        "Invalid OAuth poll response data": ("authorization_failed", "ZCode 授权轮询响应无效"),
        "Authorization failed. Please retry login.": ("authorization_failed", "ZCode 上游拒绝本次授权，请重试登录"),
        "project_token_project_unavailable": ("identity_unverified", "ZCode 已授权，但账号没有可用的 Coding Plan 项目"),
        "project_token_request_failed": ("authorization_failed", "ZCode 无法读取 Coding Plan 项目令牌"),
        "project_token_disabled": ("identity_unverified", "ZCode 的 Coding Plan 项目令牌已停用"),
        "project_token_invalid_response": ("identity_unverified", "ZCode Coding Plan 项目令牌响应无效"),
        "Authorization timed out. Please retry login.": ("expired", "ZCode 授权超时，请重试登录"),
    }
    for line in reversed(output.splitlines()):
        for key, message in messages.items():
            if key in line:
                return LoginFailure(*message)
        if match := re.search(r"OAuth (HTTP|business) error (-?\d{1,12})\b", line):
            return LoginFailure("authorization_failed", "ZCode 授权接口错误 " + " ".join(match.groups()))
    for line in reversed(output.splitlines()):
        if "声明唯一 Individual Coding Plan Provider" in line:
            return LoginFailure("incompatible_version", "ZCode 内置提供商配置不含此登录平台的唯一套餐供应商")
    return None


def _account_models(entry: dict) -> dict:
    if not entry.get("nativeProfile"):
        return {}
    provider, model = canonical_provider(entry.get("nativeProvider")), entry.get("nativeModel")
    models = _providers(_native_home(entry) / ".zcode/v2")
    if model and _official_kind(provider):
        bound = models.setdefault(provider, {})
        bound.setdefault(model, {"name": model})
        for native_id, meta in _builtin_models(provider).items():
            bound.setdefault(native_id, meta)
        return {provider: bound}
    return models


def _builtin_models(provider: str, *, include_family_models: bool = False) -> dict:
    try:
        builtin = json.loads(_builtin_config().read_text(encoding="utf-8"))
        rules = builtin["config"]["providerConfigRules"]["providerRules"]
        own = next(rule["config"] for rule in rules if rule["providerId"] == provider)
        ids = list(own.get("builtinModelIds", []))
        if include_family_models and _official_kind(provider) == "daily_card":
            family = own["access"]["accountType"]
            ids.extend(model for rule in rules if _official_kind(rule["providerId"]) == "subscription"
                       and rule["config"].get("access", {}).get("accountType") == family
                       and rule["config"]["access"].get("type") == "zhipu-account"
                       for model in rule["config"].get("builtinModelIds", []))
        return {name: {"name": name} for name in ids if isinstance(name, str) and name}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration):
        return {}


def _account_plan_routes(entry: dict, plans: dict, providers: dict) -> dict:
    for (_, kind), (_, _, family) in plans.items():
        family = canonical_family(family)
        if kind == "daily_card" and entry.get("nativeProfile") and entry.get("identityDigest"):
            provider = f"account:{family}-start-plan"
            if provider in _START_PLAN_PROVIDERS:
                # app-server 需要账号快照与已装模型声明；driver 在 session/create 前加载。
                providers = {**providers, provider: _builtin_models(provider, include_family_models=True)}
    return {(name, kind): _plan_route(providers, name, kind, canonical_family(family))
            for (name, kind), (_, _, family) in plans.items()}


def _official_kind(provider: str | None) -> str | None:
    canonical = canonical_provider(provider)
    if canonical in _START_PLAN_PROVIDERS:
        return "daily_card"
    return "subscription" if canonical and _SUBSCRIPTION_PROVIDER.fullmatch(canonical) else None


def _plan_route(providers: dict, model: str, kind: str, family: str | None) -> tuple[str, str, dict] | None:
    matching = []
    family = canonical_family(family)
    for provider, models in providers.items():
        canonical = canonical_provider(provider)
        if (family not in ("bigmodel", "zai") or not canonical
                or not canonical.startswith(f"account:{family}-") or _official_kind(canonical) != kind):
            continue
        for native_id, meta in models.items():
            if native_id.casefold() == model.casefold() and isinstance(meta, dict) and meta.get("disabled") is not True:
                matching.append((canonical, native_id, meta))
    return matching[0] if len(matching) == 1 else None


def _official_models(entry: dict) -> tuple[str, dict] | None:
    """官方套餐 provider 的 CLI 内置模型目录：团队套餐没有 JWT/plan 观测时同样可列。
    只在隔离档案登录文件齐全时生效，避免把凭据残缺的账号列成可派工。"""
    provider = canonical_provider(entry.get("nativeProvider"))
    home = _native_home(entry)
    if not _official_kind(provider) or home is None or not _usable_profile(home):
        return None
    models = _builtin_models(provider)
    return (provider, models) if models else None


def _dispatch_plan_route(entry: dict, model: str) -> tuple[str, str, dict | None] | None:
    if not entry.get("nativeProfile"):
        return None
    home = _native_home(entry)
    plans, _ = _plan_models(entry)
    providers = _account_models(entry)
    matches = {route[:2]: plans[name, kind][0] for (name, kind), route in
               _account_plan_routes(entry, plans, providers).items()
               if route and name.casefold() == model.casefold()}
    if len(matches) == 1:
        (provider, model), expires = next(iter(matches.items()))
        start_plan = None
        if provider in _START_PLAN_PROVIDERS and entry.get("identityDigest"):
            version = windows_file_version(ZCODE_ELECTRON.value())
            if not version or (expires is not None and expires <= time.time()):
                return None
            start_plan = {
                "version": version,
                "expiresAt": int((expires or (time.time() + 300)) * 1000),
                "deviceStatePath": str(ensure_isolated_telemetry(home)),
            }
        return provider, model, start_plan
    native_provider, native_model = canonical_provider(entry.get("nativeProvider")), entry.get("nativeModel")
    if _official_kind(native_provider) and isinstance(native_model, str) and native_model.casefold() == model.casefold():
        return native_provider, native_model, None
  # 团队/个人套餐 provider 只依赖 CLI 内置定义：无 plan/JWT 也要能命中原生模型路由。
    if _official_kind(native_provider) == "subscription" and _usable_profile(home):
        hit = next((native_id for native_id in _builtin_models(native_provider)
                    if native_id.casefold() == model.casefold()), None)
        if hit:
            return native_provider, hit, None
    if entry.get("nativeAuthFamily") or matches:
        return None
    matching = [(canonical_provider(provider), native_id) for provider, models in providers.items()
                if _official_kind(provider)
                for native_id, meta in models.items() if native_id.casefold() == model.casefold()
                and isinstance(meta, dict) and meta.get("disabled") is not True]
    return (*matching[0], None) if len(matching) == 1 else None


def _quota_receipt(result: dict) -> dict:
    native = result.get("nativeError")
    if result.get("accepted") or result.get("dispatchState") == "cancelled" or not isinstance(native, dict):
        return result
    data = native.get("data")
    data = data if isinstance(data, dict) else {}
    codes = {str(fields[key]).lower() for fields in (native, data)
             for key in ("code", "providerCode", "providerBusinessCode") if key in fields}
    exhausted, limited = bool(codes & _QUOTA_CODES), bool(codes & _RATE_CODES)
    if not exhausted and not limited:
        return result
    receipt = {**result, "quotaObserved": True,
               "error_code": QUOTA_EXHAUSTED if exhausted else RATE_LIMITED,
               "quotaKind": "exhausted" if exhausted else "rate_limit",
               "dispatchState": NOT_SENT if result.get("requestAccepted") is False else UNKNOWN}
  # 单模型限额/该模型未开通：折叠成统一契约标准错误码（归类 model_unavailable），
  # 不再用全局正则文本层改写自由文本。
    if _model_scoped_only(native) or _model_scoped_only(data):
        receipt.update(error_code="E_ACCOUNT_MODEL_UNAVAILABLE", quotaKind="exhausted",
                       modelScopedLimit=True)
    return receipt


def _providers(seed: Path) -> dict:
    try:
        providers = json.loads((seed / "config.json").read_text(encoding="utf-8"))["provider"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    if not isinstance(providers, dict):
        return {}
    explicit = canonical_provider(os.environ.get("GUANJIA_ZCODE_PROVIDER"))
    result = {}
    for key, row in providers.items():
        canonical = canonical_provider(key)
        if not (_official_kind(canonical) and isinstance(row, dict) and isinstance(row.get("models"), dict)
                and row.get("enabled") is not False and not row.get("systemDisabledReason")
                and (not explicit or canonical == explicit)):
            continue
        result.setdefault(canonical, row["models"])
    return result


def _cred_read(target: str) -> tuple[bytes, str] | None:
    """Windows CredReadW 读通用凭据；返回 (CredentialBlob, UserName)。"""
    if os.name != "nt":
        return None

    class _Credential(ctypes.Structure):
        _fields_ = [
            ("Flags", ctypes.c_ulong),
            ("Type", ctypes.c_ulong),
            ("TargetName", ctypes.c_wchar_p),
            ("Comment", ctypes.c_wchar_p),
            ("LastWritten", ctypes.c_ulong * 2),
            ("CredentialBlobSize", ctypes.c_ulong),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)),
            ("Persist", ctypes.c_ulong),
            ("AttributeCount", ctypes.c_ulong),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", ctypes.c_wchar_p),
            ("UserName", ctypes.c_wchar_p),
        ]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.CredReadW.argtypes = [ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong,
                                   ctypes.POINTER(ctypes.POINTER(_Credential))]
    advapi32.CredReadW.restype = ctypes.c_int
    advapi32.CredFree.argtypes = [ctypes.POINTER(_Credential)]
    pointer = ctypes.POINTER(_Credential)()
    if not advapi32.CredReadW(target, 1, 0, ctypes.byref(pointer)):
        return None
    try:
        credential = pointer.contents
        blob = ctypes.string_at(credential.CredentialBlob, credential.CredentialBlobSize)
        return blob, credential.UserName or ""
    finally:
        advapi32.CredFree(pointer)


def legacy_credential_key(credentials_path: Path) -> bytes | None:
    """取 ZCode 4.0.0 旧 OS keyring 的 32 字节 AES 密钥（账号=凭据路径 sha256 十六进制）。"""
    expected = hashlib.sha256(str(Path(credentials_path).resolve()).encode("utf-8")).hexdigest()
    for target in (expected + "." + ZCODE_KEYRING_SERVICE,
                   ZCODE_KEYRING_SERVICE + ":" + expected, ZCODE_KEYRING_SERVICE):
        record = _cred_read(target)
        if record is None:
            continue
        blob, account = record
        if account and account.casefold() not in (expected.casefold(), ""):
            continue
      # keyring _blob 在 Windows 上是 UTF-16LE 的 base64url 文本；先还原再解码。
        raw = blob.decode("utf-16-le", "replace").strip().encode("utf-8") if b"\x00" in blob else blob
        try:
            key = base64.urlsafe_b64decode(raw + b"=" * (-len(raw) % 4))
        except (ValueError, binascii.Error):
            continue
        if len(key) == 32:
            return key
    return None


def decode_os_credential(value: str, os_key: bytes) -> str | None:
    """解 enc:v2:os:[<sha256(key)[:24]>:]<iv>.<tag>.<ciphertext>（AES-256-GCM）。
    旧 OS keyring 格式带密钥指纹前缀（hex，冒号分隔）；纯 iv.tag.ct 亦兼容。失败返回 None。"""
    prefix = "enc:v2:os:"
    if not isinstance(value, str) or not value.startswith(prefix) or len(os_key) != 32:
        return None
    body = value[len(prefix):]
    keyid, sep, payload = body.partition(":")
    if sep:
        if keyid != hashlib.sha256(os_key).hexdigest()[:24]:
            return None
        body = payload
    parts = body.split(".")
    if len(parts) != 3 or any(not re.fullmatch(r"[A-Za-z0-9_-]+", part) for part in parts):
        return None
    try:
        iv, tag, ciphertext = (base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)) for part in parts)
    except (ValueError, binascii.Error):
        return None
    if len(iv) != 12 or len(tag) != 16:
        return None
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    try:
        return AESGCM(os_key).decrypt(iv, ciphertext + tag, None).decode("utf-8")
    except (InvalidTag, ValueError, UnicodeDecodeError):
        return None


def encode_isolated_credential(value: str, secret: str) -> str:
    """与 bridges/zcode_credentials.mjs:encodeCredential 同构：sha256(secret)+aes-256-gcm。"""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    iv = secrets.token_bytes(12)
    key = hashlib.sha256(secret.encode("utf-8")).digest()
    sealed = AESGCM(key).encrypt(iv, value.encode("utf-8"), None)
    return "enc:v1:" + ".".join(
        base64.urlsafe_b64encode(part).rstrip(b"=").decode("ascii")
        for part in (iv, sealed[-16:], sealed[:-16])
    )


def migrate_legacy_credential_store(legacy_dir: Path, isolated_home: Path,
                                    *, os_key: bytes | None = None) -> dict:
    """一次性迁移能力：enc:v2:os: 解密后用隔离 secret 重加密为 enc:v1:。
    主控迁移脚本调用；运行时绝不调用，也不写本机旧档。"""
    source = Path(legacy_dir) / "credentials.json"
    store = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(store, dict):
        raise ValueError("旧版 ZCode 凭据格式无效")
    key = os_key if os_key is not None else legacy_credential_key(source)
    if key is None:
        raise ValueError("无法读取旧版 ZCode OS 凭据密钥")
    secret = ensure_credential_secret(isolated_home)
    target = _profile_file(isolated_home, "credentials.json")
    migrated = {}
    for name, value in store.items():
        if not isinstance(value, str):
            raise ValueError(f"旧版凭据 {name} 格式无效")
        if value.startswith("enc:v2:os:"):
            plain = decode_os_credential(value, key)
            if plain is None:
                raise ValueError(f"旧版凭据 {name} 解密失败")
            migrated[name] = encode_isolated_credential(plain, secret)
        else:
            migrated[name] = value
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(migrated, handle, ensure_ascii=False)
    os.chmod(target, 0o600)
    return {"credentials": str(target), "count": len(migrated)}


def _restore_model_mismatch(result: dict) -> dict:
  # zcode_turn.mjs 仅因模型/提供商原始字符串不等就把已 accepted 的轮降级 unknown
  # （E_NATIVE_MODEL_MISMATCH+unknown 只出现在该降级路径；发送前拒发是 not_sent）。
  # 执行完成是原生事实，恢复之；配置符合性由 config 事实单独报告。
    if (result.get("error_code") == "E_NATIVE_MODEL_MISMATCH"
            and result.get("dispatchState") == "unknown"
            and isinstance(result.get("reply"), str) and result["reply"].strip()):
        result.update(accepted=True, dispatchState="completed", error_code=None, error=None)
    return result


def _finalize_facts(result: dict, requested_model: str, provider: str) -> dict:
    effective = result.get("effectiveConfig") or {}
    config = model_config_fact(requested_model, effective.get("modelId"))
    observed_provider = effective.get("providerId")
    if (config["status"] == "match" and isinstance(observed_provider, str) and observed_provider
            and normalize_model_id(observed_provider) != normalize_model_id(provider)):
        config = {"status": "mismatch",
                  "detail": f"配置不符合要求：请求提供商 {provider}，回读 {observed_provider}"}
    verification = result.get("verification") or {}
    project_status = verification.get("project")
    if project_status in ("unverified", "mismatch"):
        config = merge_config_facts(config, {
            "status": project_status,
            "detail": ("原生项目路径与订单 cwd 不一致（续聊身份核验会拒绝）"
                       if project_status == "mismatch"
                       else "原生项目路径未回读（执行已完成，项目身份未确认）"),
        })
    facts = derive_facts({**result, "requestedModel": requested_model})
  # sendTurn 被原生拒绝（rejected）或 turn-failed 终态事件 = 已确认失败，不是 unknown。
    terminal_failed = any(isinstance(event, dict) and (event.get("params") or {}).get("kind") == "turn-failed"
                          for event in result.get("nativeTerminalEvents") or [])
    if facts["execution"]["status"] == "unknown" and (result.get("rejected") or terminal_failed):
        facts["execution"] = {"status": "failed",
                              "detail": str(result.get("rejected") or result.get("error") or "原生 turn-failed 终态")}
    result["facts"] = {**facts, "config": config}
    return result


def _plan_preflight(profile: dict) -> tuple:
    """_run/_managed_run 共用的账号预检：原生凭据可用性 + 官方套餐路由解析。
    返回 (error, native_home, provider, model, start_plan)——error 非 None 即拒发，
    此时其余返回值为 None；model 已是路由解析后的原生模型。"""
    entry = profile["accountEntry"]
    native_home = _native_home(entry)
    if native_home is None or not _usable_profile(native_home):
        return not_sent_refusal("E_ACCOUNT_AUTH_REQUIRED"), None, None, None, None
    route = _dispatch_plan_route(entry, profile["model"])
    if not route:
        return (not_sent_refusal("E_ACCOUNT_MODEL_UNAVAILABLE",
                                 error="账号未确认此模型的官方套餐和 CLI 路由"),
                None, None, None, None)
    provider, model, start_plan = route
    return None, native_home, provider, model, start_plan


def _turn_cfg(prompt: str, cwd: Path, run_dir: Path, home: Path, native_home: Path | None,
              entry: dict, provider: str, model: str, start_plan, profile: dict,
              timeout_s: int | None, permission: str, *, resume=None, progress=False) -> dict:
    """_run/_managed_run 共用的驱动 cfg 组装（唯一事实源）；managed 追加续聊与进度键。"""
    cfg = {"cwd": str(cwd), "prompt": prompt, "model": model, "providerId": provider,
           "dataBaseDir": str(home), "runDir": str(run_dir), "reasoningLevel": profile.get("effort"),
           "turnTimeoutMs": None if timeout_s is None else timeout_s * 1000,
           "zcodePath": ZCODE_CJS.require(), "electronBin": ZCODE_ELECTRON.require(),
           "credentialSecret": ensure_credential_secret(home),
           "seedFiles": list(ZCODE_SEED_FILES), "permissionMode": permission,
           "permissionAccess": profile.get("access", "accept-edits"), "startPlan": start_plan,
           "cancelRequestFile": str(run_dir / "cancel-request.json")}
    if resume:
        cfg["resumeSessionId"] = resume
    if progress:
        cfg["nativeProgressPath"] = str(run_dir / "native-turn.json")
    if native_home:
        _attach_native_profile(cfg, home, entry)
    return cfg


def _drive_turn(run_dir: Path, cfg: dict, timeout_s: int | None, account: str) -> dict:
    """_run/_managed_run 共用的驱动执行：套餐路由校正 + 按账号守护运行。"""
    return _restore_model_mismatch(guarded_run_driver(
        lambda: run_driver("zcode_turn.mjs", run_dir / "zcode-turn-cfg.json", cfg,
                           None if timeout_s is None else timeout_s + 90),
        timeout_s=timeout_s,
        cancel_file=Path(cfg["cancelRequestFile"]),
        account=account,
    ))


def _reply_contract(result: dict) -> dict:
    """统一回复完整性契约；partialReply 严格布尔，缺字段按原生证据补正。"""
    reply = result.get("reply")
    text = reply if isinstance(reply, str) else ""
    complete = bool(result.get("replyComplete", result.get("accepted") is True and bool(text.strip())))
    result["replyComplete"] = complete
    result["partialReply"] = bool(result.get("partialReply", not complete and bool(text.strip())))
    source = result.get("replySource")
    result["replySource"] = source if source in ("result", "stream", "dom", "none") else (
        "result" if complete else "none")
    chars = result.get("streamChars")
    result["streamChars"] = chars if (isinstance(chars, int) and not isinstance(chars, bool)
                                      and chars >= 0) else len(text)
    return result


def _zcode_receipt(result: dict, profile: dict, provider: str) -> DispatchReceipt:
    """_run/_managed_run 共用的回执收尾：app-server 不外揭成本时如实标注 + 三事实分离。"""
    if result.get("accepted") and not result.get("usage"):
        result["usage"] = {"cost_usd": "unknown_not_exposed_by_app_server", "credits": "unknown"}
    return _finalize_facts(_quota_receipt(_reply_contract(result)), profile["model"], provider)


def _run(prompt: str, cwd: Path, run_dir: Path, profile: ExecutionProfile, timeout_s: int | None,
         *, attachments=None) -> DispatchReceipt:
    """ZCode CLI 单次真实发送（zcode.cjs app-server --stdio，bridges/zcode_app_server.mjs 适配器原文复用）。
    隔离数据根 owned；发送一次不重发；收尾 stdin.end()，不 taskkill。
    timeout_s=None 完成驱动：等原生 turn 终态事件，不设任务截止。"""
    prompt, attachment_error = merge_attachments(prompt, attachments)
    if attachment_error:
        return attach_facts(attachment_error, requested_model=profile["model"])
    error, native_home, provider, model, start_plan = _plan_preflight(profile)
    if error:
        return error
    entry = profile["accountEntry"]
    access = profile.get("access", "accept-edits")
    permission = _PERMISSION if access == "full" else "build"
    cwd, run_dir = Path(cwd), Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    home = native_home
    ensure_isolated_telemetry(home)
    seed_info = {"nativeProfile": True, "dataBaseDir": str(home)}
    cfg = _turn_cfg(prompt, cwd, run_dir, home, native_home, entry, provider, model,
                    start_plan, profile, timeout_s, permission)
    result = _drive_turn(run_dir, cfg, timeout_s, str(profile["account"]))
    result["isolation"] = seed_info
    result["argv_flags"] = {"permissionMode": permission, "model": model, "reusedConversation": False,
                            "adapter": "zcode_app_server.mjs",
                            "reasoning": "Flash 新会话未指定时使用 high，显式档优先"}
    return _zcode_receipt(result, profile, provider)


def _managed_run(prompt: str, cwd: Path, run_dir: Path, profile: ExecutionProfile, timeout_s: int | None,
                 *, attachments=None) -> DispatchReceipt:
    """ZCode 托管型单轮：同原生会话跨进程续聊（session/resume）+ 原生停止（session/stop）。
    协议证据（静态核对 zcode.cjs 内建 schema）：session/resume 参数
    {sessionId 必填, workspace{workspacePath,workspaceKey}}，返回快照含 .session/.settings；
    会话库持久于 ZCODE_DATA_BASE_DIR（.zcode/v2 + sessions），故各轮共用同一隔离数据根。"""
    prompt, attachment_error = merge_attachments(prompt, attachments)
    if attachment_error:
        return attach_facts(attachment_error, requested_model=profile["model"])
    error, native_home, provider, model, start_plan = _plan_preflight(profile)
    if error:
        return error
    entry = profile["accountEntry"]
    fingerprint = "zcode-profile:" + native_home.name
    resume = profile.get("nativeSessionId")
    if resume and profile.get("managedCredentialFingerprint") != fingerprint:
        return not_sent_refusal("E_MANAGED_ACCOUNT_CHANGED",
                                managedCredentialFingerprint=fingerprint,
                                error="续接轮次的播种凭据与上一轮指纹不一致，拒绝在换号的原生会话上续聊。")
    if not resume and not isinstance(profile.get("managedSessionId"), str):
        return not_sent_refusal("E_MANAGED_SESSION_ID_REQUIRED",
                                error="托管模式缺少 managedSessionId，无法绑定稳定隔离数据根。")
    cwd, run_dir = Path(cwd), Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    if (run_dir / "cancel-request.json").is_file():
        return {"accepted": False, "dispatchState": "cancelled",
                "error_code": "E_CANCELLED_BEFORE_SEND", "native_session_id": resume,
                "managedCredentialFingerprint": fingerprint}
    home = native_home
    ensure_isolated_telemetry(home)
    seed_info = {"nativeProfile": True, "dataBaseDir": str(home)}
    permission = _PERMISSION if profile.get("access") == "full" else "build"
    cfg = _turn_cfg(prompt, cwd, run_dir, home, native_home, entry, provider, model,
                    start_plan, profile, timeout_s, permission,
                    resume=resume or None, progress=True)
    result = _drive_turn(run_dir, cfg, timeout_s, str(profile["account"]))
    result["isolation"] = seed_info
    result["account"] = profile["account"]
    result["managedCredentialFingerprint"] = fingerprint
    result["requestedProjectPath"] = str(cwd)
    project_path = result.get("projectPath")
    project_ok = same_path(project_path, cwd)
    result["projectVerified"] = project_ok
    result["verification"] = {
        "project": "match" if project_ok else ("mismatch" if project_path else "unverified")}
    result["cwdSource"] = ("native_message" if project_ok
                           else "native_message_mismatch" if project_path else "unverified")
    result["argv_flags"] = {"permissionMode": permission, "model": model,
                            "reusedConversation": bool(resume),
                            "resumeRequested": resume or None,
                            "adapter": "zcode_app_server.mjs（支持 session/resume 续聊）",
                            "reasoning": "续聊默认保留原生档位，Flash 新会话未指定时使用 high"}
    native = result.get("native_session_id") or result.get("nativeSessionId")
    result["native_session_id"] = native
    if result.get("accepted") and resume and native != resume:
        result.update(accepted=False, dispatchState="unknown", error_code="E_NATIVE_SESSION_MISMATCH",
                      error=f"原生回执会话 {native} 与续接声明 {resume} 不一致。")
    elif (not result.get("accepted") and result.get("dispatchState") in (None, "not_sent")
          and resume and "session_not_found" in str(result.get("error") or result.get("stderr_tail") or "")):
        result.update(dispatchState="not_sent", error_code="E_NATIVE_SESSION_NOT_FOUND",
                      error="原生会话不存在（server 返回 session_not_found），无可续接会话。")
    elif (not result.get("accepted") and result.get("dispatchState") in (None, "not_sent")
          and "E_NATIVE_SESSION_RESUME_FAILED" in str(result.get("error") or result.get("stderr_tail") or "")):
        result.update(dispatchState="not_sent", error_code="E_NATIVE_SESSION_NOT_RESUMABLE",
                      error="原生续接被 server 拒绝（E_NATIVE_SESSION_RESUME_FAILED），未进入本轮执行。")
    elif (not result.get("accepted") and result.get("dispatchState") not in ("not_sent", "cancelled")
          and result.get("cancelForwarded")):
        stop = result.get("nativeStop") or {}
        if result.get("stoppedByStop") is True and stop.get("stopped") is True:
            result.update(dispatchState="cancelled", error_code=None,
                          error=result.get("error") or "原生停止已确认（session/stop stopped=true，本轮已结束）。")
        else:
  # 停止转发未获原生确认（或确认后轮仍未终结）——终态未知，如实报，不猜。
            result.update(dispatchState="unknown", error_code="E_NATIVE_CANCEL_UNVERIFIED",
                          error="停止请求已转发但未获完整原生确认（stopped 证据或轮结束证据缺失），终态未知。")
  # 三事实分离：原生 turn 已完成是执行事实；项目路径不符只进 config 事实，
  # 不把已完成轮次打成 unknown（续聊身份仍由 managed_cli/qoder_session fail-closed）。
    return _zcode_receipt(result, profile, provider)


def _plan_rows(entry: dict, plan: dict, by_id: dict) -> None:
    """plan 观测到的权益写入模型目录（每条目一个 active_plan 证据）。"""
    providers = _account_models(entry)
    matches = _account_plan_routes(entry, plan, providers)
    for (model, kind), (valid_until, efforts, _) in plan.items():
        route = matches[model, kind]
        same_model = {match[:2] for (name, _), match in matches.items()
                      if name.casefold() == model.casefold() and match}
        selectable = route is not None and len(same_model) == 1
        native_id, data = (route[1], route[2]) if route else (model, {})
        row = by_id.setdefault(model.casefold(), {"id": model.casefold(), "name": native_id, "offers": []})
        offer = {"account": entry["account"], "creditMultiplier": None, "evidence": "active_plan",
                 "planKind": kind, "validUntil": valid_until, "selectable": selectable}
        if selectable:
            row["name"] = native_id
            offer["efforts"] = efforts
            limit = data.get("limit")
            if isinstance(limit, dict) and type(limit.get("context")) is int and limit["context"] > 0:
                offer["contextWindow"] = limit["context"]
        else:
            offer["dispatchReason"] = ("已获权益，当前 CLI 未加载 Start Plan 模型"
                                       if kind == "daily_card" and not route else "官方 CLI 路由未核实")
        row["offers"].append(offer)


def _models(pool: list) -> tuple:
    by_id = {}
    unknown = 0
    with ThreadPoolExecutor(max_workers=4) as executor:
        plans = list(executor.map(_plan_models, pool))
    diagnostics = []
    for entry, (plan, diagnostic) in zip(pool, plans):
        if plan:
            _plan_rows(entry, plan, by_id)
            continue
        official = _official_models(entry)
        if official:
            provider, models = official
            for native_id in models:
                row = by_id.setdefault(native_id.casefold(), {"id": native_id.casefold(),
                                                              "name": native_id, "offers": []})
                row["offers"].append({"account": entry["account"], "creditMultiplier": None,
                                      "evidence": "official_route", "provider": provider,
                                      "selectable": True})
            unknown += 1
            diagnostics.append({"scope": "plan", "status": "pending", "reason": "plan_unobserved",
                                "account": entry["account"], "provider": provider,
                                "detail": "JWT/plan 权益未观测（待补），按官方 CLI 内置 provider 列出模型"})
            continue
        if diagnostic:
            diagnostics.append(diagnostic)
            if diagnostic["status"] != "no_plan":
                unknown += 1
    for row in by_id.values():
        row["selectable"] = any(offer["selectable"] for offer in row["offers"])
    return ModelDiscovery(list(by_id.values()), unknown, "ZCode 官方账号权益", diagnostics)


def _plan_models(entry: dict) -> tuple:
    observation = _quota(entry, plan_only=True)
    if observation.get("status") != "observed":
        return {}, {"scope": "plan", "reason": observation.get("reason"), "status": observation.get("status")}
    def timestamp(value):
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() if value else None

    offset = timestamp(observation["observedAt"]) - timestamp(observation["serverAt"])
    models = {}
    for bucket in observation["planBuckets"]:
        expires = timestamp(bucket["expiresAt"])
        deadline = expires + offset if expires else None
        for model in bucket["models"]:
            key = (model, bucket.get("planKind", "unknown"))
            previous = models.get(key)
            if previous is None or (previous[0] is not None and (deadline is None or deadline > previous[0])):
                models[key] = (deadline, observation.get("modelEfforts", {}).get(model, []), observation.get("accountFamily"))
    return models, None


def _credentials_path(entry: dict) -> Path:
    home = _native_home(entry)
    if home is None:
        raise FileNotFoundError("E_ACCOUNT_AUTH_REQUIRED：缺少隔离账号档案")
    return _profile_file(home, "credentials.json")


def _catalog_account_revision(entry: AccountBinding) -> tuple | None:
    try:
        info = _credentials_path(entry).stat()
        return info.st_mtime_ns, info.st_size
    except OSError:
        return None


_PLAN_CACHE_TTL = 8.0
_PLAN_CACHE_MAX = 32
_plan_cache: dict[tuple, tuple[float, dict]] = {}
_plan_cache_lock = threading.Lock()
_clock = time.monotonic


def _plan_cache_key(entry: dict) -> tuple | None:
    """套餐缓存键=隔离档案+credentials.json 的 (mtime, size)：凭据一变立即失效。"""
    try:
        info = _credentials_path(entry).stat()
    except OSError:
        return None
    return entry.get("nativeProfile"), info.st_mtime_ns, info.st_size


def _cached_plan(entry: dict) -> dict | None:
    key = _plan_cache_key(entry)
    if key is None:
        return None
    with _plan_cache_lock:
        hit = _plan_cache.get(key)
        if hit is None:
            return None
        if hit[0] <= _clock():
            _plan_cache.pop(key, None)
            return None
        return deepcopy(hit[1])


def _remember_plan(entry: dict, value: dict) -> None:
    key = _plan_cache_key(entry)
    if key is None:
        return
    with _plan_cache_lock:
        if len(_plan_cache) >= _PLAN_CACHE_MAX:
            _plan_cache.clear()
        _plan_cache[key] = (_clock() + _PLAN_CACHE_TTL, deepcopy(value))


def _quota_provider(entry: dict) -> str | None:
    """隔离档案固定在自己的登录 provider；没有官方 provider 时按模型归属推断。"""
    official = canonical_provider(entry.get("nativeProvider"))
    if _official_kind(official):
        return official
    model = entry.get("quotaModel") or entry.get("nativeModel")
    matching = [provider for provider, models in _account_models(entry).items()
                if isinstance(models.get(model), dict) and models[model].get("disabled") is not True]
    return matching[0] if len(matching) == 1 else None


def _quota(entry: dict, *, plan_only: bool = False) -> dict:
    home = _native_home(entry)
    if home is None:
        return {"status": "unavailable", "reason": "E_ACCOUNT_AUTH_REQUIRED",
                "error_code": "E_ACCOUNT_AUTH_REQUIRED"}
  # 模型目录与单账号额度常在同一刷新窗口内先后发生：plan 观测复用同一次套餐响应。
    if plan_only and (cached := _cached_plan(entry)) is not None:
        return cached
    credentials = _credentials_path(entry)
    try:
        version = windows_file_version(ZCODE_ELECTRON.value())
        if not version:
            return {"status": "unknown", "reason": "version_unknown"}
        payload = {"credentials": str(credentials),
                   "provider": None if plan_only else _quota_provider(entry),
                   "version": version, "planOnly": plan_only,
                   "builtinConfig": str(path) if plan_only and (path := _builtin_config()) else None,
                   "identityDigest": entry.get("identityDigest"),
                   "accountUid": entry.get("uid"),
                   "deviceStatePath": str(ensure_isolated_telemetry(home))}
        if not plan_only and (plan := _cached_plan(entry)) is not None:
            payload["reusePlan"] = plan
        result = subprocess.run([NODE.require(), str(DRIVERS_DIR / "zcode_quota.mjs")],
                                input=json.dumps(payload),
                                capture_output=True, encoding="utf-8", timeout=15, check=True,
                                creationflags=NO_WINDOW,
                                env={**os.environ, **credential_secret_env(home)})
        value = json.loads(result.stdout)
        if plan_only:
            _remember_plan(entry, value)
        return value
    except subprocess.TimeoutExpired:
        return {"status": "unknown", "reason": "timeout"}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"status": "unknown", "reason": "cli"}


_LOGIN_CHOICES = tuple(
    (family, label, BrowserLogin(partial(_login_launch, family=family),
                                 partial(_login_url, family=family),
                                 partial(_confirm_login, family=family), failure_message=_login_failure))
    for family, label in (("bigmodel", "BigModel"), ("zai", "Z.ai"))
)

BACKENDS = {
    "zcode": Backend(_run, _models, (),
                         ZCODE_DEFAULT_MODEL, _PERMISSION, automatic_order=50,
                         stall_seconds=600,
                         install_paths=(NODE, ZCODE_CJS, ZCODE_ELECTRON),
                         managed_run=_managed_run, managed_account_selection=True, quota=_quota,
                         managed_efforts=("disabled", "enabled", "low", "medium", "high", "xhigh", "max"),
                         quota_model_scoped=True, native_accounts_only=True,
                         catalog_policy=CatalogPolicy(cache_tag="plans-v7", entitlements=True, cache_first=True,
                                                      offer_evidence="active_plan", account_revision=_catalog_account_revision),
                         permission_options=(("full", "完全访问 · --mode yolo"), ("accept-edits", "仅项目编辑 · --mode build")),
                         display_name="ZCode", aliases=(r"zcode",),
                         browser_login=_LOGIN_CHOICES[0][2], browser_login_choices=_LOGIN_CHOICES,
                         model_selection=lambda model: (model.casefold(), None)),
}
