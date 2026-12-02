"""Qoder CN, QoderWork CN and international Qoder SDK driver profiles."""
from __future__ import annotations

import json
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

from . import dispatch_contract as contract
from . import qoder_login, qoder_session
from .account_login import BrowserLogin, profile_directory
from .dispatch_contract import DispatchReceipt, ExecutionProfile, not_sent_refusal
from .backend_runtime import (Backend, BRIDGES_DIR, CatalogPolicy, DRIVERS_DIR, ModelDiscovery, NODE,
                              NO_WINDOW, ProfileSpec, merge_attachments, redact, run_driver)

from .install_paths import InstallPath, windows_product_path

_QW_REL = "resources/bin/qoderclicn.exe"
QW_CLI = windows_product_path("GUANJIA_QW_CLI", "QoderWork CN", _QW_REL)
_QCN_REL = ("resources/app.asar.unpacked/node_modules/@qoder-ai/"
            "qoder-cn-agent-sdk/dist/_worker/qoder-worker-runtime.obf.mjs")
QCN_RUNTIME = windows_product_path("GUANJIA_QCN_RUNTIME", "Qoder CN", _QCN_REL)
_Q_REL = ("resources/app.asar.unpacked/node_modules/@qoder-ai/"
          "qoder-agent-sdk/dist/_worker/qoder-worker-runtime.obf.mjs")
Q_RUNTIME = windows_product_path("GUANJIA_Q_RUNTIME", "Qoder", _Q_REL)
_PERMISSION = "bypass_permissions"
_PERMISSIONS = (("full", _PERMISSION), ("accept-edits", "accept_edits"))
_EFFORTS = ("disabled", "low", "medium", "high", "xhigh", "max")
# 冷启动实测约 19s（getDataPolicy 阶段 httpdns 挂起），12s 硬窗必然超时，把健康
# 账号误判为 identity_unknown 并触发上层鉴权冷却。身份窗口取 35s（≈1.8 倍冷启动
# + 握手余量）；CLI 真未登录时仍如实返回失败，仅不再把慢启动误判为未登录。
_IDENTITY_TIMEOUT_S = 35
# 模型目录驱动内部期限：initialize 握手 60s + get_models 缓存/实时各 8s；外层窗口
# 须覆盖冷启动（≈19s）与驱动自身期限，让失败以驱动精确原因呈现而非外层截断。
_CATALOG_TIMEOUT_S = 80
_TURN_DRIVER = "qoder_turn.mjs"
_TURN_CONFIG = "qoder-turn-cfg.json"


def _native_profile(product: str, entry: dict) -> Path | None:
    # 仅网页 OAuth 隔离登录的原生档案目录；桌面快照入口已剥离。
    reference = entry.get("nativeProfile")
    return profile_directory(product, reference) if reference else None


def _login_identity(command: tuple[InstallPath, ...], directory: Path, product: str) -> dict | None:
    proc = subprocess.run([*(part.require() for part in command), "status", "--output", "json"],
                          cwd=directory, env=qoder_login.metadata_env(directory, product=product),
                          stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                          errors="replace", timeout=_IDENTITY_TIMEOUT_S, check=True,
                          creationflags=NO_WINDOW)
    status = json.loads(proc.stdout)
    if not isinstance(status, dict) or type(status.get("logged_in")) is not bool:
        raise ValueError(f"Qoder status returned an invalid login result: {redact(proc.stdout)}")
    if not status["logged_in"]:
        return None
    if not qoder_login.identity_values(status):
        raise ValueError("Qoder status reported logged_in without an account identifier")
    return status


def _process_failure(exc: Exception, *, stage: str) -> dict:
    stderr = getattr(exc, "stderr", None)
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    return {"stage": stage, "error": redact(str(exc)), "exception": type(exc).__name__,
            "exit_code": getattr(exc, "returncode", None), "stderr_tail": redact(stderr[-8192:]) if stderr else None}


def _profile_error(command: tuple[InstallPath, ...], directory: Path, entry: dict,
                   product: str) -> dict | None:
    if not qoder_login.has_profile(directory):
        return not_sent_refusal("E_ACCOUNT_AUTH_REQUIRED")
    try:
        status = _login_identity(command, directory, product)
    except FileNotFoundError as exc:
        return not_sent_refusal("E_BACKEND_UNAVAILABLE", **_process_failure(exc, stage="status"))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return not_sent_refusal("E_BACKEND_TRANSIENT", **_process_failure(exc, stage="status"))
    if status is None:
        return not_sent_refusal("E_ACCOUNT_AUTH_REQUIRED")
    if not qoder_login.identity_digest_matches(entry.get("identityDigest"), status):
        return not_sent_refusal("E_MANAGED_ACCOUNT_CHANGED")
    return None


def _effort_allowed(profile: dict) -> dict | None:
    """_run/_managed_run 共用的思考档闸：product_default 与本产品已核实档位之外拒发。"""
    if profile.get("effort", "product_default") not in ("product_default", *_EFFORTS):
        return not_sent_refusal("E_EFFORT_UNSUPPORTED")
    return None


def _bound_profile(product: str, entry: dict, command: tuple[InstallPath, ...]) -> tuple:
    """_run/_managed_run 共用的原生档案解析与预检：返回 (native_profile, error)。"""
    native_profile = _native_profile(product, entry)
    if native_profile:
        return native_profile, _profile_error(command, native_profile, entry, product)
    return None, not_sent_refusal("E_ACCOUNT_AUTH_REQUIRED")


def _turn_cfg(cwd: Path, run_dir: Path, profile: dict, effort: str, timeout_s: int | None,
              command: tuple[InstallPath, ...], product: str, native_profile: Path) -> dict:
    return {"cwd": str(cwd), "runDir": str(run_dir), "model": profile["model"],
           "product": product, "nativeConfigDir": str(native_profile),
           "contextWindow": profile.get("contextWindow"),
           "rawLogPath": str(run_dir / "native-io.log"),
           "turnTimeoutMs": None if timeout_s is None else timeout_s * 1000,
           "cliCommand": [part.require() for part in command],
           "permissionMode": _PERMISSION if profile.get("access") == "full" else "accept_edits",
           "effortLevel": None if effort == "product_default" else effort}


def _qoder_receipt(result: dict, requested_model: str) -> dict:
    """_run/_managed_run 共用的回执收尾：结构化额度证据归一 + 三事实重推。
    额度归一可能改终态：按最终回执重推三事实（Qoder 驱动未回读模型 → config 如实 unverified）。"""
    result = contract.normalize_quota_denial(result)
    result["facts"] = contract.derive_facts({**result, "requestedModel": requested_model})
    return result


def _browser_login(command: tuple[InstallPath, ...], product: str) -> BrowserLogin:
    def launch(directory):
        return ([*(part.require() for part in command), "login"],
                {**qoder_login.profile_env(directory, product=product), "CI": "1",
                 "BROWSER": "www-browser", "NO_COLOR": "1"})

    def confirm(directory, _output):
        if qoder_login.has_profile(directory) and (status := _login_identity(command, directory, product)):
            stable = qoder_login.identity_values(status)[0]
            username = status.get("username")
            label = username if isinstance(username, str) and username.strip() else stable
            return {"identityDigest": qoder_login.identity_digest(stable),
                    "identityLabel": label[:2] + "…" + label[-2:] if len(label) > 4 else "已验证账号"}
        return None

    return BrowserLogin(launch, partial(qoder_login.accept_url, product=product), confirm,
                        verify_profile_on_exit=True)


def _run(command: tuple[InstallPath, ...], product: str,
         prompt: str, cwd: Path, run_dir: Path, profile: ExecutionProfile, timeout_s: int | None,
         *, attachments=None) -> DispatchReceipt:
    prompt, attachment_error = merge_attachments(prompt, attachments)
    if attachment_error:
        return attachment_error
    run_dir.mkdir(parents=True, exist_ok=True)
    if error := _effort_allowed(profile):
        return error
    model = profile["model"]
    native_profile, error = _bound_profile(product, profile["accountEntry"], command)
    if error:
        return error
    cfg = _turn_cfg(cwd, run_dir, profile, profile.get("effort", "product_default"),
                    timeout_s, command, product, native_profile)
    cfg["prompt"] = prompt
  # 驱动等待：None=完成驱动（协议桥 等原生 result 事件，无任务截止）；
  # 显式预算仅作为本地观察窗口，保留收尾宽限。
    result = run_driver(_TURN_DRIVER, run_dir / _TURN_CONFIG, cfg,
                        None if timeout_s is None else timeout_s + 60)
    result = _qoder_receipt(result, model)
    result["argv_flags"] = {"permissionMode": cfg["permissionMode"], "model": model,
                            "reusedConversation": False, "adapter": product}
    return result


def _managed_run(command: tuple[InstallPath, ...], product: str, prompt: str, cwd: Path, run_dir: Path,
                 profile: ExecutionProfile, timeout_s: int | None, *, attachments=None) -> DispatchReceipt:
    """原生会话恢复；每会话使用隔离存储，凭据保持所选账号绑定。"""
    prompt, attachment_error = merge_attachments(prompt, attachments)
    if attachment_error:
        return attachment_error
    if error := _effort_allowed(profile):
        return error
    entry = profile["accountEntry"]
    native_profile, error = _bound_profile(product, entry, command)
    if error:
        return error
    cfg = _turn_cfg(cwd, run_dir, profile, profile.get("effort", "product_default"),
                    timeout_s, command, product, native_profile)
    result = qoder_session.run(_TURN_DRIVER, _TURN_CONFIG, cfg, native_profile,
                               prompt, Path(cwd), run_dir, profile, timeout_s)
    return _qoder_receipt(result, profile["model"])


def _sdk_catalog(product: str, command: tuple[InstallPath, ...], directory: Path):
    try:
        with tempfile.TemporaryDirectory(prefix="guanjia-qoder-catalog-", ignore_cleanup_errors=True) as cwd:
            request = {"product": product, "command": [part.require() for part in command],
                       "cwd": cwd, "profile": str(directory)}
            proc = subprocess.run([NODE.require(), str(DRIVERS_DIR / "qoder_models.mjs")],
                                  input=json.dumps(request), capture_output=True, encoding="utf-8",
                                  timeout=_CATALOG_TIMEOUT_S, check=True, creationflags=NO_WINDOW,
                                  env=qoder_login.metadata_env(directory, product=product))
            result = json.loads(proc.stdout)
        return result["models"], {**result, "exit_code": proc.returncode,
                                  "stderr_tail": redact(proc.stderr)} if not result["models"] else None
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        return [], {"reason": "catalog_error", **_process_failure(exc, stage="models")}


def _models(product: str, command: tuple[InstallPath, ...], pool: list) -> tuple:
    def discover(entry):
        directory = _native_profile(product, entry)
        if directory is None:
            return [], {"reason": "E_ACCOUNT_AUTH_REQUIRED"}
        if error := _profile_error(command, directory, entry, product):
            return [], {**error, "reason": error["error_code"]}
        return _sdk_catalog(product, command, directory)

    rows, diagnostics = {}, []
    with ThreadPoolExecutor(max_workers=4) as executor:
        native = list(executor.map(discover, pool))
    for entry, (models, error) in zip(pool, native):
        if error:
            diagnostics.append(error)
        # 目录聚合口径：上游真实模型全部入选（含 isEnabled=false 的 0 额度模型），
        # selectable 恒 True 保证下拉完整、校验放行；enabled 仅作展示层微弱状态提示。
        for model in models:
            row = rows.setdefault(model["id"], {"id": model["id"], "name": model["name"], "offers": []})
            row["offers"].append({"account": entry["account"], "creditMultiplier": model["creditMultiplier"],
                                  "nativeId": model["nativeId"], "selectable": model.get("selectable", True),
                                  "enabled": model.get("enabled", True),
                                  "efforts": model.get("efforts", []), "contextWindows": model.get("contextWindows", []),
                                  **({"contextWindow": model["contextWindow"]} if "contextWindow" in model else {}),
                                  "evidence": "native_sdk_catalog"})
    for row in rows.values():
        row["selectable"] = any(offer["selectable"] for offer in row["offers"])
        row["enabled"] = any(offer["enabled"] for offer in row["offers"])
    return ModelDiscovery(list(rows.values()), sum(not models for models, _ in native),
                          "Qoder 原生 SDK 账号目录", diagnostics)


def _quota(product: str, command: tuple[InstallPath, ...], entry: dict) -> dict:
    request = {"product": product}
    if directory := _native_profile(product, entry):
        error = _profile_error(command, directory, entry, product)
        if error:
            code = error["error_code"]
            status = {"E_ACCOUNT_AUTH_REQUIRED": "authentication_required",
                      "E_MANAGED_ACCOUNT_CHANGED": "identity_unknown"}.get(code, "unknown")
            return {**error, "status": status, "reason": code}
        request["nativeProfile"] = str(directory)
        if product in ("qoder_cn", "qoder"):
            request["cliRuntime"] = command[-1].value()
        else:
            request["wasmPath"] = str(Path(command[-1].value()).parents[1]
                                      / "qoder-auth-wasm" / "qoder_auth_wasm_bg.wasm")
        return _quota_driver(request)
    return {"status": "authentication_required", "reason": "credential_missing"}


def _quota_driver(request: dict, *, timeout: int = 13) -> dict:
    try:
        proc = subprocess.run([NODE.require(), str(DRIVERS_DIR / "qoder_quota.mjs")],
                              input=json.dumps(request), capture_output=True, encoding="utf-8",
                              timeout=timeout, check=True, creationflags=NO_WINDOW)
        result = json.loads(proc.stdout)
        return result if isinstance(result, dict) else {"status": "unknown", "reason": "response_format"}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"status": "unknown", "reason": type(exc).__name__, **_process_failure(exc, stage="quota")}


def _backend(product: str, command: tuple[InstallPath, ...], model: str | None) -> Backend:
    display = {"qoder_cn": "Qoder CN", "qoder": "Qoder"}.get(product, "QoderWork CN")
    alias = {"qoder_cn": (r"qoder\s*cn",), "qoder": (r"qoder(?!\s*cn)",)}.get(
        product, (r"qoderwork(?:\s*cn)?",))
    return Backend(partial(_run, command, product), partial(_models, product, command),
                   (str(BRIDGES_DIR / "qoder_sdk_core.mjs"), str(DRIVERS_DIR / _TURN_DRIVER)), model, _PERMISSION,
                   permission_options=_PERMISSIONS,
                   display_name=display,
                   aliases=alias,
                   install_paths=tuple(dict.fromkeys((NODE, *command))),
                   managed_run=partial(_managed_run, command, product),
                   managed_account_selection=True, managed_efforts=_EFFORTS,
                   can_set_context=True, stall_seconds=120, native_accounts_only=True,
                   # sdk-v3：qoder_models.mjs 改为全量收目录、selectable 恒 true，
                   # selectable:false 在派工前置门把已配模型全部误杀。
                   catalog_policy=CatalogPolicy(cache_tag="sdk-v3", offer_evidence="native_sdk_catalog",
                                                cache_first=True),
                   quota=partial(_quota, product, command),
                   browser_login=_browser_login(command, product),
                   profile_spec=ProfileSpec(
                       ("qoder",), ("user", "machine_id", "auth.v1.dat", "auth-v2.dat", "local state"),
                       cleanup_folders=(("logs", "log"), (".cache", "cache")),
                   ))


BACKENDS = {
    "qoderwork_cn": _backend("qoderwork_cn", (QW_CLI,), None),
    "qoder_cn": _backend("qoder_cn", (NODE, QCN_RUNTIME), "Auto"),
    "qoder": _backend("qoder", (NODE, Q_RUNTIME), "Auto"),
}
