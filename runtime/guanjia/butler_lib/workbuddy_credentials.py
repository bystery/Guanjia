"""Refresh an authorized local account while preserving its stable identity."""
from __future__ import annotations

import base64
import hashlib
import json
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from .storage import file_lock, write_json
from .runtime_config import data_dir

def token_from_config(raw: bytes) -> str | None:
    try:
        token = json.loads(raw).get("authentication", {}).get("attributes", {}).get("token")
    except (ValueError, AttributeError):
        return None
    return token if isinstance(token, str) and token and token.isascii() and not any(
        char.isspace() for char in token) else None

def claims(token: str) -> dict:
    try:
        _, payload, _ = token.split(".")
        value = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}

def identity(token: str) -> str:
    row = claims(token)
    subject, issuer = row.get("sub"), row.get("iss")
    value = (json.dumps([issuer, subject]) if isinstance(subject, str) and subject
             and isinstance(issuer, str) and issuer else token)
    return hashlib.sha256(value.encode()).hexdigest()

from .backend_runtime import NoRedirect

def _expired(token: str) -> bool:
    expires = claims(token).get("exp")
    return isinstance(expires, (int, float)) and expires <= time.time() + 60

def _status_path(entry: dict) -> Path:
    key = hashlib.sha256(str(Path(entry["configSrc"]).resolve()).encode()).hexdigest()
    return data_dir() / "account-auth-status" / (key + ".json")

def _source_path(entry: dict) -> Path | None:
    """账号条目的 authSource 路径；空串/空白一律按"没有来源"处理——Path("")
    是当前目录，会把"未配置"误报成读取失败，且绝不该对它做任何写操作。"""
    raw = entry.get("authSource")
    if isinstance(raw, str):
        raw = raw.strip()
    if not raw:
        return None
    try:
        return Path(raw)
    except TypeError:
        return None

def _source_signature(entry: dict) -> str:
    digest = hashlib.sha256(Path(entry["configSrc"]).read_bytes())
    source = _source_path(entry)
    if source is not None:
        digest.update(source.read_bytes())
    return digest.hexdigest()

# 联网刷新开关（账号条目里既有布尔也有字符串写法）：externalRefreshOnly 表示
# token 轮转由外部登录器独占，autoRefresh:false 是同一语义的旧写法。两者都只
# 禁 HTTP，不阻止从 authSource 只读同步。
_TRUE_FLAGS = frozenset({"true", "1", "yes", "on"})
_FALSE_FLAGS = frozenset({"false", "0", "no", "off"})

def _flag(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().casefold()
        if text in _TRUE_FLAGS:
            return True
        if text in _FALSE_FLAGS:
            return False
    return default

def _http_refresh_allowed(entry: dict) -> bool:
    return not (_flag(entry.get("externalRefreshOnly"), False)
                or not _flag(entry.get("autoRefresh"), True))

def authentication_required(entry: dict) -> dict:
    """Remember an upstream auth denial until credentials change or retry time."""
    try:
        write_json(_status_path(entry), {"signature": _source_signature(entry),
                   "retryAt": time.time() + 300, "status": "authentication_required"})
    except (OSError, KeyError, TypeError):
        pass
    return {"status": "authentication_required"}

def ensure(entry: dict, region: str, *, force: bool = False) -> dict:
    """Return only credential status; tokens never leave this component.

    authSource is an existing, authorized JSON record with auth.accessToken and
    auth.refreshToken. Config and source retain all unrelated user fields.
    """
    config = entry.get("configSrc")
    if not config:
        return {"status": "authentication_required"}
    try:
        config_path = Path(config)
        current = token_from_config(config_path.read_bytes())
        if not current:
            return {"status": "authentication_required"}
        if entry.get("identityDigest") and identity(current) != entry["identityDigest"]:
            return {"status": "identity_mismatch"}
        if not force:
            try:
                cached = json.loads(_status_path(entry).read_text(encoding="utf-8"))
                if cached.get("signature") == _source_signature(entry) and cached.get("retryAt", 0) > time.time():
                    return {"status": "authentication_required", "retryAt": cached["retryAt"]}
            except (OSError, ValueError, TypeError):
                pass
        source_path = _source_path(entry)
        if not force and not _expired(current):
            return {"status": "ready", "refreshSupported": source_path is not None}
        if source_path is None:
            return {"status": "authentication_required", "refreshSupported": False}
        with file_lock(source_path.with_suffix(".guanjia-refresh.lock")):
            source = json.loads(source_path.read_text(encoding="utf-8-sig"))
            auth = source.get("auth")
            if not isinstance(auth, dict) or not isinstance(auth.get("accessToken"), str):
                return {"status": "authentication_required"}
            token = auth["accessToken"]
            if identity(current) != identity(token):
                return {"status": "identity_mismatch"}
            refreshed = False
            if _expired(token) or (force and token == current):
                if not _http_refresh_allowed(entry):
                    # 外部刷新独占时只同步 authSource：两者都过期就无法产出可用
                    # token，如实要求重新登录，绝不自作主张联网。
                    if _expired(token):
                        return {"status": "authentication_required", "refreshSupported": False}
                else:
                    refresh = auth.get("refreshToken")
                    if not isinstance(refresh, str) or not refresh or not refresh.isascii() or any(
                            char.isspace() for char in refresh):
                        return {"status": "authentication_required"}
                    host = "https://www.workbuddy.ai" if region == "global" else "https://copilot.tencent.com"
                    origin = "https://www.workbuddy.ai" if region == "global" else "https://www.codebuddy.cn"
                    request = Request(host + "/v2/plugin/auth/token/refresh", data=b"", method="POST", headers={
                        "X-Refresh-Token": refresh, "X-Auth-Refresh-Source": "workbuddy",
                        "User-Agent": "CLI/2.63.2 CodeBuddy/2.63.2", "Content-Type": "application/json",
                        "Accept": "application/json, text/plain, */*", "X-Requested-With": "XMLHttpRequest",
                        "Origin": origin, "Referer": origin + "/"})
                    with build_opener(NoRedirect()).open(request, timeout=8) as response:
                        envelope = json.loads(response.read(1_000_001))
                    data = envelope.get("data")
                    if envelope.get("code") != 0 or not isinstance(data, dict):
                        return {"status": "authentication_required"}
                    refreshed_token = data.get("accessToken")
                    if not isinstance(refreshed_token, str) or identity(refreshed_token) != identity(current):
                        return {"status": "identity_mismatch"}
                    updated = {**auth, "accessToken": refreshed_token}
                    if isinstance(data.get("refreshToken"), str) and data["refreshToken"]:
                        updated["refreshToken"] = data["refreshToken"]
                    source["auth"] = updated
                    # Save the rotated refresh token first. If config persistence
                    # fails, the next call can recover from this authorized source.
                    write_json(source_path, source)
                    token = refreshed_token
                    refreshed = True
            if _expired(token):
                return {"status": "authentication_required"}
        with file_lock(config_path.with_suffix(".guanjia-auth.lock")):
            config = json.loads(config_path.read_text(encoding="utf-8"))
            latest = token_from_config(json.dumps(config).encode())
            source = json.loads(source_path.read_text(encoding="utf-8-sig"))
            token = source["auth"]["accessToken"]
            if not latest or identity(latest) != identity(current) or identity(token) != identity(current):
                return {"status": "identity_mismatch"}
            if _expired(token):
                return {"status": "authentication_required"}
            config["authentication"]["attributes"]["token"] = token
            write_json(config_path, config)
        return {"status": "ready", "refreshed": refreshed, "refreshSupported": True,
                **({} if refreshed else {"syncedFromSource": True})}
    except HTTPError as exc:
        result = authentication_required(entry) if exc.code in (400, 401, 403) else {"status": "unavailable"}
        return {**result, "httpStatus": exc.code, "error": str(exc), "stage": "credential_refresh"}
    except (OSError, URLError, KeyError, ValueError) as exc:
        return {"status": "unavailable", "stage": "credential_refresh",
                "exception": type(exc).__name__, "error": str(exc)}
