"""Antigravity CLI project binding and native catalogue."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from . import antigravity_acp, antigravity_network, antigravity_profile, antigravity_quota
from .dispatch_contract import DispatchReceipt, ExecutionProfile, not_sent_refusal
from .backend_core import (Backend, CatalogPolicy, ProfileSpec, attach_facts, discover_models)
from .driver_exec import hidden_console_kwargs
from .secrets import redact
from .antigravity_network import AGY_EXE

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


def _run(prompt: str, cwd: Path, run_dir: Path, profile: ExecutionProfile, timeout_s: int | None) -> DispatchReceipt:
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
                               quota=antigravity_quota.quota,
                               managed_account_selection=True, native_accounts_only=True,
                               profile_spec=ProfileSpec(
                                   ("agy", "antigravity", "gemini"),
                                   ("oauth_token.json", "installation_id", "antigravity-keyring-unavailable"),
                                   session_layout="antigravity",
                                   session_rel_paths=(
                                       Path(".gemini/antigravity-cli/conversations"),
                                       Path(".gemini/antigravity-cli/brain"),
                                       Path(".gemini/config/projects"),
                                   ),
                               ),
                               quota_layout="grouped",
                               managed_efforts=antigravity_acp.EFFORTS,
                               model_selection=antigravity_acp.split_model,
                               catalog_policy=CatalogPolicy(cache_tag="models-v3"),
                               browser_login=antigravity_profile.browser_login(AGY_EXE, _agy_env),
                               temp_log_prefixes=("antigravity-cli",)),
}
