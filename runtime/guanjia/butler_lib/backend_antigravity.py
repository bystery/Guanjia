"""Antigravity CLI project binding and native catalogue."""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import time
from pathlib import Path

from . import antigravity_acp, antigravity_network, antigravity_profile, antigravity_quota
from .dispatch_contract import (NOT_SENT, DispatchReceipt,
                                ExecutionProfile,
                                not_sent_refusal)
from .backend_runtime import (Backend, CatalogPolicy, JsonLineSession, NativeTurnFiles,
                              ProfileSpec, attach_facts, cmdline_transport_error, discover_models,
                              hidden_console_kwargs, native_path, redact, reply_fields, same_path,
                              timeout_receipt, verify_project)
from .antigravity_network import AGY_EXE
from .run_control import popen

AGY_NO_PROXY = "localhost,127.0.0.1,::1,192.168.*,10.*,172.16.*"
_PERMISSION = "skip-permissions(auto)"


def _agy_env() -> dict:
    env = dict(os.environ)
    # socks 代理原样保留：OAuth 子进程据此给出清晰提示，不能被改写成无效的 http 代理。
    if antigravity_network.proxy_error():
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
        env.setdefault("NO_PROXY", AGY_NO_PROXY)
        return env
    # agy 为 Go 二进制，不读取 WinINet 代理，需显式注入代理环境变量。
    if proxy := antigravity_network.proxy():
        env = {key: value for key, value in env.items() if key.upper() not in (
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")}
        env.update(HTTP_PROXY=proxy, HTTPS_PROXY=proxy, ALL_PROXY=proxy)
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    env.setdefault("NO_PROXY", AGY_NO_PROXY)
    return env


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


def dispatch_antigravity_cli(prompt: str, cwd: Path, run_dir: Path, model: str,
                             timeout_s: int | None = None, effort: str = "product_default",
                             *, access: str = "accept-edits", profile_home: Path | None = None) -> dict:
    """Run one prompt and observe the native stream until its result and process exit."""
    cwd = Path(cwd).resolve()
    try:
        project_id = _agy_find_owned_project(cwd, profile_home)
    except _ProfileHomeRequired:
        return {**not_sent_refusal(antigravity_quota.E_ACCOUNT_AUTH_REQUIRED),
                **reply_fields("", "result", False)}
    project = ["--project", project_id] if project_id else ["--new-project", "--add-dir", str(cwd)]
    mode = "auto" if access == "full" else "accept-edits"
    args = [AGY_EXE.require(), *project, "-p", prompt, "--model", model, "--output-format", "stream-json",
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
        return {**error, **reply_fields("", "result", False)}
    started = time.monotonic()
    deadline = None if timeout_s is None else started + timeout_s
    env = antigravity_profile.profile_env(_agy_env(), profile_home)
    directory = Path(run_dir)
    directory.mkdir(parents=True, exist_ok=True)
    io_log = directory / "native-io.log"
    files = NativeTurnFiles(directory)
    with popen(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
               stderr=subprocess.PIPE, **hidden_console_kwargs()) as child:
        transport = JsonLineSession(child, io_log)
        init, response, conversation_id = {}, None, None
        chunks = []
        timeout = False
        cancelled_local = False
        try:
            while True:
                if files.cancel_requested():
                    cancelled_local = True
                    break
                remaining = None if deadline is None else max(0, deadline - time.monotonic())
                if remaining is not None and remaining <= 0:
                    timeout = True
                    break
                step = 0.25 if remaining is None else min(0.25, remaining)
                try:
                    frame = transport.receive(step)
                except queue.Empty:
                    continue
                if frame is None:
                    break
                event = frame.get("event")
                if event == "init":
                    init = frame["init"]
                    conversation_id = frame.get("conversation_id")
                    files.write_progress(state="running", nativeSessionId=conversation_id, projectPath=init.get("cwd"))
                elif event == "step_update":
                    update = frame["step_update"]
                    if update.get("step_type") == "agent_response" and isinstance(update.get("text_delta"), str):
                        chunks.append(update["text_delta"])
                elif event == "result":
                    if response is not None:
                        raise ValueError("Antigravity returned multiple terminal results for one prompt")
                    response = frame["result"]
                    if not isinstance(response, dict):
                        raise ValueError("Antigravity terminal result must be an object")
            if not timeout and not cancelled_local:
                child.wait(timeout=None if deadline is None else max(0, deadline - time.monotonic()))
        except (queue.Empty, subprocess.TimeoutExpired):
            timeout = True
        finally:
            transport.close(grace=0 if (child.returncode is None or cancelled_local) else 1)

    response = response or {}
    status = str(response.get("status") or "").upper()
    accepted = not timeout and not cancelled_local and child.returncode == 0 and status == "SUCCESS"
    final_reply = response.get("response")
    stream_reply = redact("".join(chunks))
    reply = redact(final_reply) if isinstance(final_reply, str) else stream_reply
    result = {
        "accepted": accepted,
        **reply_fields(reply, "result" if isinstance(final_reply, str) else "stream",
                       accepted and isinstance(final_reply, str) and bool(reply.strip()),
                       stream_chars=len(stream_reply)),
        "usage": response.get("usage") or {},
        "native_session_id": response.get("conversation_id") or conversation_id,
        "project_id": response.get("projectId") or project_id,
        "elapsed_ms": round((time.monotonic() - started) * 1000),
        "exit_code": child.returncode,
        "nativeIoLog": str(io_log) if io_log.is_file() else None,
        "stderr_tail": transport.stderr_preview()[-600:] or None,
        "argv_flags": {"permissionMode": _PERMISSION if access == "full" else mode, "model": model,
                       "effort": effort},
        "effectiveConfig": {"modelId": init.get("model"), "permissionMode": init.get("permission_mode")},
    }
    if init:
        result["projectPath"] = init.get("cwd")
        verify_project(result, cwd, result["projectPath"])
    execution = None
    if timeout:
        result.update(timeout_receipt(started, timeout_s))
    elif not accepted:
        result.update(antigravity_acp.quota_fields({**response, "status": status}))
        result["error"] = redact(response.get("short_error") or response.get("message") or status
                                 or result["stderr_tail"] or "缺少 Antigravity 原生终态帧")
        if status and status != "SUCCESS" and result.get("dispatchState") != NOT_SENT:
            execution = {"status": "failed", "detail": f"原生失败终态 status={status}"}
    files.write_progress(state="completed" if accepted else result.get("dispatchState", "unknown"),
                         nativeSessionId=result["native_session_id"], projectPath=result.get("projectPath"))
    return attach_facts(result, requested_model=sent_model,
                        requested_permission="request-review" if mode == "accept-edits" else None,
                        execution=execution)


def _models(pool: list) -> tuple:
    env = _agy_env()
    def native_models(entry):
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
                                  timeout=15, **hidden_console_kwargs())
        except subprocess.TimeoutExpired:
            return [], {"reason": "timeout"}
        except OSError:
            return [], {"reason": "install"}
        if proc.returncode:
            return [], {"reason": "cli", "exitCode": proc.returncode, "stderr": redact(proc.stderr)}
        rows = []
        for line in proc.stdout.splitlines():
            model, sep, name = line.partition("\t")
            if sep and re.fullmatch(r"[a-zA-Z0-9_.:/-]+", model.strip()) and name.strip():
                rows.append({"id": model.strip(), "name": name.strip()})
        return rows, None if rows else {"reason": "response_format"}

    def discover(entry):
        models, diagnostic = native_models(entry)
        by_model = {}
        for model in models:
            base, effort = antigravity_acp.split_model(model["id"])
            name = re.sub(r"\s+\(" + re.escape(effort) + r"\)$", "", model["name"], flags=re.I) if effort else model["name"]
            _, offer = by_model.setdefault(base, (name, {"account": entry["account"], "creditMultiplier": None,
                                                        "evidence": "cli", "selectable": True, "efforts": []}))
            if effort and effort not in offer["efforts"]:
                offer["efforts"].append(effort)
        if diagnostic is not None:
            diagnostic = {**diagnostic, "proxy": bool(env.get("HTTPS_PROXY"))}
        return [(model, name, offer) for model, (name, offer) in by_model.items()], not models, diagnostic

    return discover_models(pool, discover, "agy models")


def _run(prompt: str, cwd: Path, run_dir: Path, profile: ExecutionProfile, timeout_s: int | None) -> DispatchReceipt:
    home = antigravity_profile.home(profile["accountEntry"])
    if home is None:
        return not_sent_refusal(antigravity_quota.E_ACCOUNT_AUTH_REQUIRED)
    _, error = _check_profile(profile, home)
    if error:
        return error
    return dispatch_antigravity_cli(prompt, cwd, run_dir, model=profile["model"],
                                    effort=profile["effort"], timeout_s=timeout_s,
                                    access=profile.get("access", "accept-edits"), profile_home=home)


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


def _managed_run(prompt: str, cwd: Path, run_dir: Path, profile: ExecutionProfile, timeout_s: int | None) -> DispatchReceipt:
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
    selected_model = result.get("selectedNativeModel")
    return attach_facts(result, requested_model=profile["model"],
                        model_aliases=(selected_model,) if selected_model else (),
                        requested_permission=result.get("requestedPermissionMode"), require_permission=True,
                        credential_fingerprint=fingerprint)


BACKENDS = {
    "antigravity": Backend(_run, _models, (), None, _PERMISSION,
                               permission_options=(("full", "--dangerously-skip-permissions"),
                                                   ("accept-edits", "--mode accept-edits")),
                               display_name="Antigravity",
                               install_paths=(AGY_EXE,),
                               stall_seconds=300,
                               managed_run=_managed_run, quota=antigravity_quota.quota,
                               managed_account_selection=True, native_accounts_only=True,
                               profile_spec=ProfileSpec(
                                   ("agy", "antigravity", "gemini"),
                                   ("oauth_token.json", "installation_id", "antigravity-keyring-unavailable"),
                                   session_layout="antigravity",
                               ),
                               quota_layout="grouped",
                               managed_efforts=antigravity_acp.EFFORTS,
                               model_selection=antigravity_acp.split_model,
                               catalog_policy=CatalogPolicy(cache_tag="models-v3"),
                               browser_login=antigravity_profile.browser_login(AGY_EXE, _agy_env),
                               temp_log_prefixes=("antigravity-cli",)),
}
