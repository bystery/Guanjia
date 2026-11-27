"""Antigravity CLI project binding and native catalogue."""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import antigravity_acp, antigravity_network, antigravity_profile, antigravity_quota
from .dispatch_contract import (NOT_SENT, QUOTA_PROMPT_REPLY_WARNING, DispatchReceipt,
                                ExecutionProfile, detect_quota_prompt_reply,
                                derive_facts, merge_config_facts, model_config_fact,
                                normalize_model_id, not_sent_refusal)
from .backend_runtime import (Backend, ModelDiscovery, NO_WINDOW, merge_attachments, native_path,
                              parse_json_object, redact, same_path, cmdline_transport_error,
                              timeout_logs, timeout_receipt, write_io_logs)
from .antigravity_network import AGY_EXE

AGY_MODEL = "gemini-3.8-flash-low"
AGY_NO_PROXY = "localhost,127.0.0.1,::1,192.168.*,10.*,172.16.*"
_PERMISSION = "skip-permissions(auto)"


def _agy_env() -> dict:
    env = dict(os.environ)
  # socks 代理原样保留：OAuth 子进程据此给出清晰提示，不能被改写成无效的 http 代理。
    if antigravity_network.proxy_error():
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
        env.setdefault("NO_PROXY", AGY_NO_PROXY)
        return env
  # agy（Go 二进制）不读 WinINet 代理（实测：直连 googleapis connectex 超时挂起）
    if proxy := antigravity_network.proxy():
        env = {key: value for key, value in env.items() if key.upper() not in (
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")}
        env.update(HTTP_PROXY=proxy, HTTPS_PROXY=proxy, ALL_PROXY=proxy)
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    env.setdefault("NO_PROXY", AGY_NO_PROXY)
    return env


def _reply_contract(reply: str, source: str, complete: bool) -> dict:
    """统一回复完整性四字段；无正文时 source 归 none，partialReply 恒为 bool。"""
    text = reply if isinstance(reply, str) else ""
    full = bool(complete and text.strip())
    return {"reply": text, "replyComplete": full,
            "replySource": source if text else "none",
            "partialReply": bool(text) and not full, "streamChars": len(text)}


def _parse_agy_receipt(stdout: str) -> dict:
    value = parse_json_object(stdout)
    if value is not None:
        return value
    return {"_unparsed": (stdout or "").strip()[:2000]}


class _ProfileHomeRequired(LookupError):
    """直调未提供隔离 home：禁止回落到本机 ~/.gemini。"""


def _agy_find_owned_project(cwd: Path, home: Path | None = None) -> str | None:
    """只复用真实目录相同的项目，避免同名目录误派。"""
    if home is None:
        raise _ProfileHomeRequired
    base = Path(home) / ".gemini" / "config" / "projects"
    for path in sorted(base.glob("*.json")):
        try:
            project = json.loads(path.read_text(encoding="utf-8"))
            folder = native_path(project.get("folderUri"))
            if folder is not None and same_path(folder, cwd):
                return path.stem
        except (AttributeError, OSError, TypeError, ValueError):
            continue
    return None


def dispatch_antigravity_cli(prompt: str, cwd: Path, run_dir: Path, model: str = AGY_MODEL,
                             timeout_s: int | None = None, effort: str = "product_default",
                             *, access: str = "accept-edits", profile_home: Path | None = None,
                             attachments=None) -> dict:
    """沿用项目启动参数，把真实任务作为唯一发送。
    timeout_s=None 完成驱动：CLI 进程退出即完成事件，不设任务截止。"""
    prompt, attachment_error = merge_attachments(prompt, attachments)
    if attachment_error:
        return {**attachment_error, **_reply_contract("", "result", False)}
    cwd = Path(cwd).resolve()
    try:
        project_id = _agy_find_owned_project(cwd, profile_home)
    except _ProfileHomeRequired:
        return {**not_sent_refusal(antigravity_quota.E_ACCOUNT_AUTH_REQUIRED),
                **_reply_contract("", "result", False)}
    project = ["--project", project_id] if project_id else ["--new-project", "--add-dir", str(cwd)]
    mode = "auto" if access == "full" else "accept-edits"
    args = [AGY_EXE.require(), *project, "-p", prompt, "--model", model, "--output-format", "json",
            "--print-timeout", "0", "--mode", mode]
    if access == "full":
        args.append("--dangerously-skip-permissions")
    base, legacy_effort = antigravity_acp.split_model(model)
    sent_model = model
    if effort != "product_default":
        args[args.index("--model") + 1] = base
        args.extend(["--effort", effort])
        sent_model = base
    elif legacy_effort:
        effort = legacy_effort
    if error := cmdline_transport_error(args):
        return {**error, **_reply_contract("", "result", False)}
    t0 = time.monotonic()
    log_base = Path(run_dir) / "antigravity-cli"
    try:
        env = _agy_env()
        if profile_home:
            env = antigravity_profile.profile_env(env, profile_home)
        proc = subprocess.run(args, cwd=str(cwd), env=env, capture_output=True, creationflags=NO_WINDOW,
                              timeout=timeout_s, shell=False)
    except subprocess.TimeoutExpired as exc:
        return {**timeout_receipt(t0, timeout_s), **timeout_logs(log_base, exc),
                **_reply_contract("", "result", False),
                "facts": {"execution": {"status": "unknown",
                                        "detail": "本地观察未确认，远端可能仍在执行（不视为失败）"},
                          "config": model_config_fact(sent_model, None)}}
    out = proc.stdout.decode("utf-8", "replace")
    err = proc.stderr.decode("utf-8", "replace")
    response = _parse_agy_receipt(out)
    if not isinstance(response, dict) or not response.get("status"):
        stderr_response = _parse_agy_receipt(err)
        if isinstance(stderr_response, dict) and stderr_response.get("status"):
            response = stderr_response
    if not isinstance(response, dict):
        response = {}
    status = str(response.get("status") or "").upper()
    accepted = proc.returncode == 0 and status == "SUCCESS"
    result = {"accepted": accepted,
              "error": None if accepted else redact(response.get("short_error")
                       or response.get("message") or response.get("_unparsed") or status or "unknown result"),
              **_reply_contract(redact(response.get("response") or response.get("result") or ""),
                                "result", accepted),
              "usage": response.get("usage") or {},
              "native_session_id": response.get("conversation_id") or response.get("conversationId"),
              "project_id": response.get("projectId") or project_id,
              "elapsed_ms": round((time.monotonic() - t0) * 1000),
              "exit_code": proc.returncode,
              "argv_flags": {"permissionMode": _PERMISSION if access == "full" else mode, "model": model,
                             "effort": effort}}
  # 状态码只能说明额度。只有原生回执另外明确拒绝接受请求，才可改派。
    if not accepted:
        result.update(antigravity_acp.quota_fields({**response, "status": status}))
    else:
  # 配额假完成检出（与 backend_browser._receipt 的 completed 分支同构）：
  # 退出码 0 且原生 status=SUCCESS 即 completed，送达是事实——accepted 不改、
  # 不新增 dispatchState；仅当回复是配额/订阅罐头提示时，标注 deliveryUncertain
  # + deliveryUncertainty 并在 warnings 追加中文指引，交主控核对 reply 全文后
  # 处置，不当成功验收。非 accepted 回执零额外开销（不进此分支）。
        uncertainty = detect_quota_prompt_reply(result["reply"])
        if uncertainty is not None:
            result["deliveryUncertain"] = True
            result["deliveryUncertainty"] = uncertainty
            result["warnings"] = [*(result.get("warnings") or []),
                                  QUOTA_PROMPT_REPLY_WARNING]
    result.update(write_io_logs(log_base, out, err))
    readback = response.get("model") or response.get("modelId")
    if isinstance(readback, str) and readback.strip():
        result["effectiveConfig"] = {"modelId": readback}
    if accepted:
        execution = {"status": "completed", "detail": "退出码 0 且原生 status=SUCCESS，回复已接收"}
    elif result.get("dispatchState") == NOT_SENT:
        execution = {"status": "not_sent", "detail": str(result.get("error_code") or "请求未被接受")}
    elif status and status != "SUCCESS":
        execution = {"status": "failed", "detail": f"原生失败终态 status={status}"}
    else:
        execution = {"status": "unknown", "detail": str(result.get("error") or "执行终态未确认")}
    result["facts"] = {"execution": execution,
                       "config": model_config_fact(sent_model, readback)}
    return result


def _models(pool: list) -> tuple:
    env = _agy_env()
    def discover(entry):
        home = antigravity_profile.home(entry)
        if home is None:
            return [], {"reason": "account_auth_required", "error_code": "E_ACCOUNT_AUTH_REQUIRED"}
        if antigravity_profile.identity(antigravity_profile.credentials(home)) != entry.get("identityDigest"):
            return [], {"reason": "identity_mismatch"}
        try:
            proc = subprocess.run([AGY_EXE.require(), "models"],
                                  env=antigravity_profile.profile_env(env, home) if home else env,
                                  stdin=subprocess.DEVNULL, capture_output=True,
                                  encoding="utf-8", errors="replace",
                                  timeout=15, creationflags=NO_WINDOW)
        except subprocess.TimeoutExpired:
            return [], {"reason": "timeout"}
        except OSError:
            return [], {"reason": "install"}
        if proc.returncode:
            output = proc.stderr.casefold()
            reason = ("network" if any(key in output for key in ("connectex", "proxy", "dial tcp", "timed out"))
                      else "authentication" if any(key in output for key in ("not logged in", "unauthenticated"))
                      else "cli")
            return [], {"reason": reason, "exitCode": proc.returncode}
        rows = []
        for line in proc.stdout.splitlines():
            model, sep, name = line.partition("\t")
            if sep and re.fullmatch(r"[a-zA-Z0-9_.:/-]+", model.strip()) and name.strip():
                rows.append({"id": model.strip(), "name": name.strip()})
        return rows, None if rows else {"reason": "response_format"}

    rows, diagnostics = {}, []
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(discover, pool))
    for entry, (models, error) in zip(pool, results):
        if error:
            diagnostics.append({**error, "proxy": bool(env.get("HTTPS_PROXY"))})
        for model in models:
            base, effort = antigravity_acp.split_model(model["id"])
            name = re.sub(r"\s+\(" + effort + r"\)$", "", model["name"], flags=re.I) if effort else model["name"]
            row = rows.setdefault(base, {"id": base, "name": name, "offers": []})
            offer = next((offer for offer in row["offers"] if offer["account"] == entry["account"]), None)
            if offer is None:
                offer = {"account": entry["account"], "creditMultiplier": None, "evidence": "cli", "efforts": []}
                row["offers"].append(offer)
            if effort and effort not in offer["efforts"]:
                offer["efforts"].append(effort)
    return ModelDiscovery(list(rows.values()), len(diagnostics), "agy models", diagnostics)


def _run(prompt: str, cwd: Path, run_dir: Path, profile: ExecutionProfile, timeout_s: int | None,
         *, attachments=None) -> DispatchReceipt:
    home = antigravity_profile.home(profile["accountEntry"])
    if home is None:
        return not_sent_refusal(antigravity_quota.E_ACCOUNT_AUTH_REQUIRED)
    _, error = _check_profile(profile, home)
    if error:
        return error
    return dispatch_antigravity_cli(prompt, cwd, run_dir, model=profile["model"],
                                    effort=profile["effort"], timeout_s=timeout_s,
                                    access=profile.get("access", "accept-edits"), profile_home=home,
                                    attachments=attachments)


def _check_profile(profile: dict, home: Path | None) -> tuple[str | None, dict | None]:
    entry = profile["accountEntry"]
    if home is None:
        return None, not_sent_refusal(antigravity_quota.E_ACCOUNT_AUTH_REQUIRED)
    try:
        fingerprint = antigravity_profile.identity(antigravity_profile.credentials(home))
    except (OSError, ValueError, TypeError):
        fingerprint = None
    code = None
    if not fingerprint:
        code = antigravity_quota.E_ACCOUNT_AUTH_REQUIRED
    elif fingerprint != entry.get("identityDigest"):
        code = "E_MANAGED_ACCOUNT_CHANGED"
    elif profile.get("nativeSessionId"):
        previous = profile.get("managedCredentialFingerprint")
        if not previous or fingerprint != previous:
            code = "E_MANAGED_ACCOUNT_CHANGED"
    return fingerprint, (not_sent_refusal(code) if code else None)


def _managed_run(prompt: str, cwd: Path, run_dir: Path, profile: ExecutionProfile, timeout_s: int | None,
                 *, attachments=None) -> DispatchReceipt:
    prompt, attachment_error = merge_attachments(prompt, attachments)
    if attachment_error:
        return attachment_error
    home = antigravity_profile.home(profile["accountEntry"])
    if home is None:
        return not_sent_refusal(antigravity_quota.E_ACCOUNT_AUTH_REQUIRED)
    fingerprint, error = _check_profile(profile, home)
    if error:
        return error
    command = [AGY_EXE.require(), "acp", "--stdio"]
    if profile.get("access") == "full":
        command.append("--dangerously-skip-permissions")
    env = _agy_env()
    if home:
        env = antigravity_profile.profile_env(env, home)
    result = antigravity_acp.run(command, env, prompt, cwd, run_dir, profile, timeout_s)
    result = {**result, "managedCredentialFingerprint": fingerprint}
    result["facts"] = _managed_facts(result, profile)
    return result


def _managed_facts(result: dict, profile: dict) -> dict:
    effective = result.get("effectiveConfig") or {}
    observed = effective.get("modelId")
    base, legacy = antigravity_acp.split_model(profile["model"])
    effort = profile.get("effort", "product_default")
    wanted = effort if effort != "product_default" else legacy
  # 原生目录按思考档分变体（如 gemini-3.8-flash-low）：请求基名+档位也是合法别名。
    candidates = [profile["model"]] + ([f"{base}-{wanted}"] if wanted else [])
    config = model_config_fact(candidates[0], observed)
    if (config["status"] == "mismatch" and isinstance(observed, str)
            and any(normalize_model_id(observed) == normalize_model_id(c) for c in candidates[1:])):
        config = {"status": "match",
                  "detail": f"模型回读与请求一致（请求 {candidates[0]}，回读 {observed}，思考档变体）"}
    verification = result.get("verification") or {}
    project_status = verification.get("project")
    if project_status in ("unverified", "mismatch"):
        config = merge_config_facts(config, {
            "status": project_status,
            "detail": ("原生项目路径与订单 cwd 不一致（续聊身份核验会拒绝）"
                       if project_status == "mismatch"
                       else "原生项目路径未回读（执行已完成，项目身份未确认）"),
        })
    requested_mode = result.get("requestedPermissionMode")
    observed_mode = result.get("effectivePermissionMode")
    if requested_mode:
        if not observed_mode:
            config = merge_config_facts(config, {
                "status": "unverified", "detail": "权限档未回读，无法确认配置符合"})
        elif observed_mode != requested_mode:
            config = merge_config_facts(config, {
                "status": "mismatch",
                "detail": f"配置不符合要求：请求权限档 {requested_mode}，回读 {observed_mode}"})
    return {**derive_facts({**result, "requestedModel": candidates[0]}), "config": config}


BACKENDS = {
    "antigravity_cli": Backend(_run, _models, (), AGY_MODEL, _PERMISSION,
                               permission_options=(("full", "--dangerously-skip-permissions"),
                                                   ("accept-edits", "--mode accept-edits")),
                               display_name="Antigravity", aliases=(r"antigravity", r"(?-i:\bAG\b)"),
                               automatic_order=40, quota_window_hours=5, install_paths=(AGY_EXE,),
                               stall_seconds=300,
                               managed_run=_managed_run, quota=antigravity_quota.quota,
                               managed_account_selection=True, native_accounts_only=True,
                               managed_efforts=antigravity_acp.EFFORTS,
                               model_selection=antigravity_acp.split_model,
                               browser_login=antigravity_profile.browser_login(AGY_EXE, _agy_env)),
}
