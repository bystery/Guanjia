"""Refresh an authorized local account while preserving its stable identity."""
from __future__ import annotations

import base64
import hashlib
import json
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from .accounts import flag_enabled, http_refresh_allowed, load_pool
from .storage import site_lock, write_json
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

from .backend_core import NoRedirect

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


def _read_json_dict(path: Path) -> dict | None:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _sync_config_from_source(config_path: Path, current: str, source_path: Path, budget_s: float) -> dict:
    try:
        auth_lock = site_lock(config_path.with_suffix(".guanjia-auth.lock"),
                              timeout_s=min(5.0, budget_s), poll_s=0.1)
        with auth_lock:
            config = _read_json_dict(config_path)
            if config is None:
                return {"status": "authentication_required"}
            latest = token_from_config(json.dumps(config).encode())
            source = _read_json_dict(source_path)
            auth = source.get("auth") if source is not None else None
            token = auth.get("accessToken") if isinstance(auth, dict) else None
            if not isinstance(token, str) or not token:
                return {"status": "authentication_required"}
            if not latest or identity(latest) != identity(current) or identity(token) != identity(current):
                return {"status": "identity_mismatch"}
            if _expired(token):
                return {"status": "authentication_required"}
            config.setdefault("authentication", {}).setdefault("attributes", {})["token"] = token
            write_json(config_path, config)
    except TimeoutError:
        return {"status": "unavailable", "reason": "auth_write_busy", "stage": "credential_refresh"}
    return {"status": "ready"}


def authentication_required(entry: dict) -> dict:
    """Remember an upstream auth denial until credentials change or retry time."""
    try:
        write_json(_status_path(entry), {"signature": _source_signature(entry),
                   "retryAt": time.time() + 300, "status": "authentication_required"})
    except (OSError, KeyError, TypeError):
        pass
    return {"status": "authentication_required"}

def _live_auto_refresh_allowed(entry: dict, backend_key: str) -> bool:
    """Re-read live policy and pool entry from SQLite so stale snapshots cannot bypass switches."""
    acct = entry.get("account")
    target = entry
    if isinstance(acct, str) and acct.strip():
        try:
            pool = load_pool(backend_key, include_disabled=True)
        except Exception:
            return False
        if pool:
            live = next((row for row in pool if row.get("account") == acct), None)
            if live is None or live.get("enabled") is False:
                return False
            target = live
    return http_refresh_allowed(target, backend=backend_key)


def ensure(entry: dict, region: str, *, force: bool = False, deadline: float | None = None,
           allow_manual_refresh: bool = False) -> dict:
    """Return only credential status; tokens never leave this component.

    authSource is an existing, authorized JSON record with auth.accessToken and
    auth.refreshToken. Config and source retain all unrelated user fields.
    """
    def _budget(default: float) -> float:
        if deadline is None:
            return default
        return min(default, max(0.5, deadline - time.monotonic()))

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
                cached = _read_json_dict(_status_path(entry))
                if cached and cached.get("signature") == _source_signature(entry) and cached.get("retryAt", 0) > time.time():
                    return {"status": "authentication_required", "retryAt": cached["retryAt"]}
            except (OSError, ValueError, TypeError):
                pass
        source_path = _source_path(entry)
        backend_key = "workbuddy_ai" if region == "global" else "workbuddy"
        external_only = flag_enabled(entry.get("externalRefreshOnly"), False)
        allow_refresh = (not external_only) if allow_manual_refresh else _live_auto_refresh_allowed(entry, backend_key)
        if not allow_refresh:
            disabled_reason = {} if external_only else {"reason": "auto_refresh_disabled"}
            if source_path is None:
                return ({"status": "ready", "refreshSupported": False}
                        if not force and not _expired(current)
                        else {"status": "authentication_required", "refreshSupported": False, **disabled_reason})
            source = _read_json_dict(source_path)
            auth = source.get("auth") if source is not None else None
            if not isinstance(auth, dict) or not isinstance(auth.get("accessToken"), str):
                return {"status": "authentication_required", "refreshSupported": False, **disabled_reason}
            token = auth["accessToken"]
            if identity(current) != identity(token):
                return {"status": "identity_mismatch"}
            needs_sync = _expired(current) or force or (
                token != current and not _expired(token)
                and (claims(token).get("iat") or 0) >= (claims(current).get("iat") or 0)
            )
            if not needs_sync:
                return {"status": "ready", "refreshSupported": not external_only}
            if _expired(token):
                return {"status": "authentication_required", "refreshSupported": not external_only, **disabled_reason}
            if token == current:
                return {"status": "ready", "refreshed": False, "refreshSupported": not external_only, "syncedFromSource": False}
            synced = _sync_config_from_source(config_path, current, source_path, _budget(5.0))
            if synced["status"] != "ready":
                return synced
            return {"status": "ready", "refreshed": False, "refreshSupported": not external_only, "syncedFromSource": True}
        if not force and not _expired(current):
            return {"status": "ready", "refreshSupported": source_path is not None}
        if source_path is None:
            return {"status": "authentication_required", "refreshSupported": False}
        if deadline is not None and time.monotonic() >= deadline:
            return {"status": "unavailable", "reason": "timeout", "stage": "credential_refresh"}
        try:
            refresh_lock = site_lock(source_path.with_suffix(".guanjia-refresh.lock"),
                                     timeout_s=min(8.0, _budget(8.0)), poll_s=0.1)
            with refresh_lock:
                source = _read_json_dict(source_path)
                auth = source.get("auth") if source is not None else None
                if not isinstance(auth, dict) or not isinstance(auth.get("accessToken"), str):
                    return {"status": "authentication_required"}
                token = auth["accessToken"]
                if identity(current) != identity(token):
                    return {"status": "identity_mismatch"}
                refreshed = False
                if _expired(token) or (force and token == current):
                    if not allow_manual_refresh and not _live_auto_refresh_allowed(entry, backend_key):
                        return {"status": "authentication_required", "refreshSupported": True, "reason": "auto_refresh_disabled"}
                    refresh = auth.get("refreshToken")
                    if not isinstance(refresh, str) or not refresh or not refresh.isascii() or any(
                            char.isspace() for char in refresh):
                        return {"status": "authentication_required"}
                    if deadline is not None and time.monotonic() >= deadline:
                        return {"status": "unavailable", "reason": "timeout", "stage": "credential_refresh"}
                    host = "https://www.workbuddy.ai" if region == "global" else "https://copilot.tencent.com"
                    origin = "https://www.workbuddy.ai" if region == "global" else "https://www.codebuddy.cn"
                    request = Request(host + "/v2/plugin/auth/token/refresh", data=b"", method="POST", headers={
                        "X-Refresh-Token": refresh, "X-Auth-Refresh-Source": "workbuddy",
                        "User-Agent": "CLI/2.63.2 CodeBuddy/2.63.2", "Content-Type": "application/json",
                        "Accept": "application/json, text/plain, */*", "X-Requested-With": "XMLHttpRequest",
                        "Origin": origin, "Referer": origin + "/"})
                    with build_opener(NoRedirect()).open(request, timeout=_budget(8.0)) as response:
                        envelope = json.loads(response.read(1_000_001))
                    if not isinstance(envelope, dict):
                        return {"status": "authentication_required"}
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
        except TimeoutError:
            return {"status": "unavailable", "reason": "refresh_in_progress", "stage": "credential_refresh"}
        synced = _sync_config_from_source(config_path, current, source_path, _budget(5.0))
        if synced["status"] != "ready":
            return synced
        return {"status": "ready", "refreshed": refreshed, "refreshSupported": True,
                **({} if refreshed else {"syncedFromSource": True})}
    except HTTPError as exc:
        result = authentication_required(entry) if exc.code in (400, 401, 403) else {"status": "unavailable"}
        return {**result, "httpStatus": exc.code, "error": str(exc), "stage": "credential_refresh"}
    except TimeoutError as exc:
        return {"status": "unavailable", "reason": "timeout", "stage": "credential_refresh",
                "exception": type(exc).__name__, "error": str(exc)}
    except (OSError, URLError, KeyError, ValueError) as exc:
        return {"status": "unavailable", "reason": "network" if isinstance(exc, URLError) else type(exc).__name__,
                "stage": "credential_refresh", "exception": type(exc).__name__, "error": str(exc)}
