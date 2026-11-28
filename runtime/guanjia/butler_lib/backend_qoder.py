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
from .backend_runtime import (Backend, CatalogPolicy, DRIVERS_DIR, ModelDiscovery, NODE, NO_WINDOW,
                              ROOT, merge_attachments, run_driver)

from .install_paths import InstallPath, windows_product_path
from .storage import file_lock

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
_SNAPSHOT = "desktop_snapshot"
# CLI 冷启动观测基线：国际版 qoder-worker-runtime.obf.mjs（1.1.79-hotfix.18）
# 冷启动实测约 19s（getDataPolicy 阶段 httpdns 挂起），12s 硬窗必然超时，把健康
# 账号误判为 identity_unknown 并触发上层鉴权冷却。身份窗口取 35s（≈1.8 倍冷启动
# + 握手余量）；CLI 真未登录时仍如实返回失败，仅不再把慢启动误判为未登录。
_IDENTITY_TIMEOUT_S = 35
# 模型目录驱动内部期限：initialize 握手 60s + get_models 缓存/实时各 8s；外层窗口
# 须覆盖冷启动（≈19s）与驱动自身期限，让失败以驱动精确原因呈现而非外层截断。
_CATALOG_TIMEOUT_S = 60


def _native_profile(product: str, entry: dict) -> Path | None:
    reference = entry.get("nativeProfile")
    return profile_directory(product, reference) if reference and entry.get("authSource") != _SNAPSHOT else None


def _snapshot(product: str, entry: dict) -> tuple[dict, dict | None]:
    if entry.get("authSource") != _SNAPSHOT:
        return {}, None
    digest = entry.get("identityDigest")
    reference = entry.get("nativeProfile")
    if not digest or not reference:
        return {}, {"status": "identity_unknown", "reason": "identity_mismatch"}
    directory = profile_directory(product, reference)
    if not directory.is_dir():
        return {}, {"status": "authentication_required", "reason": "credential_missing"}
    config = {"authDir": str(directory), "desktopIdentityDigest": digest}
    try:
        with file_lock(directory / "desktop-auth.lock"):
            result = _quota_driver({"product": product, **config, "desktopSnapshotCheck": True,
                                    "refreshSnapshot": True}, timeout=18)
    except OSError:
        result = {"status": "unknown", "reason": "credential_refresh_failed"}
    return (config, None) if result.get("status") == "authenticated" else ({}, result)


def _snapshot_refusal(error: dict, profile: dict) -> dict:
    if error.get("reason") == "identity_mismatch" and profile.get("nativeSessionId"):
        code = "E_MANAGED_ACCOUNT_CHANGED"
    elif error.get("status") in ("authentication_required", "identity_unknown"):
        code = "E_ACCOUNT_AUTH_REQUIRED"
    else:
        code = "E_ACCOUNT_IDENTITY_UNVERIFIED"
    return not_sent_refusal(code)


def _login_identity(command: tuple[InstallPath, ...], directory: Path, product: str) -> dict | None:
    try:
        proc = subprocess.run([*(part.require() for part in command), "status", "--output", "json"],
                              cwd=directory, env=qoder_login.metadata_env(directory, product=product),
                              stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                              errors="replace", timeout=_IDENTITY_TIMEOUT_S, check=True,
                              creationflags=NO_WINDOW)
        status = json.loads(proc.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if not isinstance(status, dict) or status.get("logged_in") is not True:
        return None
    return status if qoder_login.identity_values(status) else None


def _profile_error(command: tuple[InstallPath, ...], directory: Path, entry: dict,
                   product: str) -> dict | None:
    code = None
    if not qoder_login.has_profile(directory):
        code = "E_ACCOUNT_AUTH_REQUIRED"
    elif not (status := _login_identity(command, directory, product)):
        code = "E_ACCOUNT_IDENTITY_UNVERIFIED"
    elif not qoder_login.identity_digest_matches(entry.get("identityDigest"), status):
        code = "E_MANAGED_ACCOUNT_CHANGED"
    if code:
        return not_sent_refusal(code)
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
    return None, None


def _turn_cfg(cwd: Path, run_dir: Path, profile: dict, effort: str, timeout_s: int | None,
              command: tuple[InstallPath, ...], *, prompt: str | None = None,
              auth_dir: str | None = None) -> dict:
    """_run/_managed_run 共用的驱动 cfg 基座（单一事实源）；一次性派工补 prompt，
    托管派工与档案派发补 authDir。"""
    cfg = {"cwd": str(cwd), "runDir": str(run_dir), "model": profile["model"],
           "contextWindow": profile.get("contextWindow"),
           "rawLogPath": str(run_dir / "native-io.log"),
           "turnTimeoutMs": None if timeout_s is None else timeout_s * 1000,
           "cliCommand": [part.require() for part in command],
           "permissionMode": _PERMISSION if profile.get("access") == "full" else "accept_edits",
           "effortLevel": None if effort == "product_default" else effort}
    if prompt is not None:
        cfg["prompt"] = prompt
    if auth_dir is not None:
        cfg["authDir"] = str(auth_dir)
    return cfg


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


def _run(driver: str, config_name: str, command: tuple[InstallPath, ...], label: str,
         prompt: str, cwd: Path, run_dir: Path, profile: ExecutionProfile, timeout_s: int | None,
         *, product: str = "qoder_cn", attachments=None) -> DispatchReceipt:
    prompt, attachment_error = merge_attachments(prompt, attachments)
    if attachment_error:
        return attachment_error
    run_dir.mkdir(parents=True, exist_ok=True)
    if error := _effort_allowed(profile):
        return error
    model = profile["model"]
    auth_dir = profile["accountEntry"].get("authDir")
    native_profile, error = _bound_profile(product, profile["accountEntry"], command)
    if error:
        return error
    cfg = _turn_cfg(cwd, run_dir, profile, profile.get("effort", "product_default"),
                    timeout_s, command, prompt=prompt, auth_dir=auth_dir or None)
    if native_profile:
        cfg.update(nativeProfile=True, nativeConfigDir=str(native_profile))
    snapshot, error = _snapshot(product, profile["accountEntry"])
    if error:
        return _snapshot_refusal(error, profile)
    if snapshot:
        cfg.update(snapshot, nativeConfigDir=str(run_dir / "qoder-home"))
        Path(cfg["nativeConfigDir"]).mkdir(exist_ok=True)
  # 驱动等待：None=完成驱动（vendor SDK 等原生 result 事件，无任务截止）；
  # 显式预算仅作为本地观察窗口，保留收尾宽限。
    result = run_driver(driver, run_dir / config_name, cfg,
                        None if timeout_s is None else timeout_s + 60)
    result = _qoder_receipt(result, model)
    result["argv_flags"] = {"permissionMode": cfg["permissionMode"], "model": model,
                            "reusedConversation": False, "adapter": label}
    return result


def _managed_run(driver: str, config_name: str, command: tuple[InstallPath, ...], adapter: str,
                 product: str, prompt: str, cwd: Path, run_dir: Path,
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
    auth_dir = entry.get("authDir")
    snapshot, error = _snapshot(product, entry)
    if error:
        return _snapshot_refusal(error, profile)
    if not native_profile and not auth_dir and not snapshot.get("authDir"):
        return not_sent_refusal("E_ACCOUNT_AUTH_REQUIRED")
    cfg = _turn_cfg(cwd, run_dir, profile, profile.get("effort", "product_default"),
                    timeout_s, command, auth_dir=auth_dir)
    cfg.update(snapshot)
    auth_dir = cfg.get("authDir") or str(native_profile)
    result = qoder_session.run(driver, config_name, cfg, adapter, auth_dir, product,
                               prompt, Path(cwd), run_dir, profile, timeout_s, native_profile=native_profile)
    return _qoder_receipt(result, profile["model"])


def _sdk_catalog(product: str, command: tuple[InstallPath, ...], entry: dict, directory: Path | None):
    snapshot, error = _snapshot(product, entry)
    if error:
        return [], error
    try:
        with tempfile.TemporaryDirectory(prefix="guanjia-qoder-catalog-", ignore_cleanup_errors=True) as cwd:
            request = {"product": product, "command": [part.require() for part in command],
                       "cwd": cwd, "profile": str(directory) if directory else None,
                       "authDir": entry.get("authDir"), **snapshot}
            proc = subprocess.run([NODE.require(), str(DRIVERS_DIR / "qoder_models.mjs")],
                                  input=json.dumps(request), capture_output=True, encoding="utf-8",
                                  timeout=_CATALOG_TIMEOUT_S, creationflags=NO_WINDOW,
                                  env=qoder_login.metadata_env(directory, product=product))
            result = json.loads(proc.stdout)
        return result["models"], {"reason": result.get("reason")} if not result["models"] else None
    except subprocess.TimeoutExpired:
        return [], {"reason": "timeout"}
    except (OSError, ValueError, KeyError, TypeError):
        return [], {"reason": "cli"}


def _models(product: str, command: tuple[InstallPath, ...], pool: list) -> tuple:
    def discover(entry):
        directory = _native_profile(product, entry)
        if directory:
            if error := _profile_error(command, directory, entry, product):
                return [], {"reason": {"E_ACCOUNT_AUTH_REQUIRED": "credential_missing",
                                       "E_MANAGED_ACCOUNT_CHANGED": "identity_mismatch"}.get(
                                           error["error_code"], "authentication")}
        return _sdk_catalog(product, command, entry, directory)

    rows, diagnostics = {}, []
    with ThreadPoolExecutor(max_workers=4) as executor:
        native = list(executor.map(discover, pool))
    for entry, (models, error) in zip(pool, native):
        if error:
            diagnostics.append(error)
        for model in models:
            row = rows.setdefault(model["id"], {"id": model["id"], "name": model["name"], "offers": []})
            row["offers"].append({"account": entry["account"], "creditMultiplier": model["creditMultiplier"],
                                  "nativeId": model["nativeId"], "selectable": model["enabled"],
                                  "efforts": model.get("efforts", []), "contextWindows": model.get("contextWindows", []),
                                  **({"contextWindow": model["contextWindow"]} if "contextWindow" in model else {}),
                                  "evidence": "native_sdk_catalog"})
    for row in rows.values():
        row["selectable"] = any(offer["selectable"] for offer in row["offers"])
    return ModelDiscovery(list(rows.values()), sum(not models for models, _ in native),
                          "Qoder 原生 SDK 账号目录", diagnostics)


def _quota(product: str, command: tuple[InstallPath, ...], entry: dict) -> dict:
    request = {"product": product, "authDir": entry.get("authDir")}
    snapshot, error = _snapshot(product, entry)
    if error:
        return error
    request.update(snapshot)
    if directory := _native_profile(product, entry):
        error = _profile_error(command, directory, entry, product)
        if error:
            return {"status": ("authentication_required" if error["error_code"] == "E_ACCOUNT_AUTH_REQUIRED"
                               else "identity_unknown"),
                    "reason": "credential_missing" if error["error_code"] == "E_ACCOUNT_AUTH_REQUIRED"
                    else "identity_mismatch" if error["error_code"] == "E_MANAGED_ACCOUNT_CHANGED"
                    else "authentication"}
        request["nativeProfile"] = str(directory)
        if product in ("qoder_cn", "qoder"):
            request["cliRuntime"] = command[-1].value()
        else:
            request["wasmPath"] = str(Path(command[-1].value()).parents[1]
                                      / "qoder-auth-wasm" / "qoder_auth_wasm_bg.wasm")
    return _quota_driver(request)


def _quota_driver(request: dict, *, timeout: int = 13) -> dict:
    try:
        proc = subprocess.run([NODE.require(), str(DRIVERS_DIR / "qoder_quota.mjs")],
                              input=json.dumps(request), capture_output=True, encoding="utf-8",
                              timeout=timeout, check=True, creationflags=NO_WINDOW)
        result = json.loads(proc.stdout)
        return result if isinstance(result, dict) else {"status": "unknown", "reason": "response_format"}
    except subprocess.TimeoutExpired:
        return {"status": "unknown", "reason": "timeout"}
    except FileNotFoundError:
        return {"status": "unknown", "reason": "install"}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"status": "unknown", "reason": "cli"}


def _backend(driver: str, config_name: str, command: tuple[InstallPath, ...], adapter: str,
             model: str, order: int | None = None, extra: tuple[str, ...] = (),
             product: str = "qoder_cn") -> Backend:
    required = (str(ROOT / "vendor" / adapter), *extra)
    display = {"qoder_cn": "Qoder CN", "qoder": "Qoder"}.get(product, "QoderWork CN")
    alias = {"qoder_cn": (r"qoder\s*cn",), "qoder": (r"qoder(?!\s*cn)",)}.get(
        product, (r"qoderwork(?:\s*cn)?",))
    return Backend(partial(_run, driver, config_name, command, adapter, product=product),
                   partial(_models, product, command), required, model, _PERMISSION,
                   permission_options=_PERMISSIONS,
                   display_name=display,
                   aliases=alias,
                   automatic_order=order, install_paths=tuple(dict.fromkeys((NODE, *command))),
                   managed_run=partial(_managed_run, driver, config_name, command, adapter, product),
                   managed_account_selection=True, managed_efforts=_EFFORTS,
                   can_set_context=True, stall_seconds=120, native_accounts_only=True,
                   catalog_policy=CatalogPolicy(cache_tag="sdk-v2", offer_evidence="native_sdk_catalog",
                                                cache_first=True),
                   quota=partial(_quota, product, command),
                   browser_login=_browser_login(command, product))


BACKENDS = {
    "qoderwork_cn_cli": _backend("qwcn_turn.mjs", "qwcn-turn-cfg.json", (QW_CLI,),
                                 "qoder_sdk_workcn.mjs", "Qwen3.8-Flash", 30,
                                 product="qoderwork_cn"),
    "qoder_cn_cli": _backend("qoder_cn_turn.mjs", "qcn-turn-cfg.json", (NODE, QCN_RUNTIME),
                             "qoder_sdk_qodercn.mjs", "Auto", None,
                             product="qoder_cn"),
    "qoder_cli": _backend("qoder_turn.mjs", "q-turn-cfg.json", (NODE, Q_RUNTIME),
                          "qoder_sdk_qoder.mjs", "Auto", None,
                          product="qoder"),
}
