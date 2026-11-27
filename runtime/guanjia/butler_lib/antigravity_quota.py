"""Read quota for the isolated Antigravity native profile only."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from . import antigravity_login, antigravity_network
from . import antigravity_profile as profiles
from .backend_runtime import NoRedirect as _NoRedirect, redact

E_ACCOUNT_AUTH_REQUIRED = "E_ACCOUNT_AUTH_REQUIRED"
REFRESH_SKEW_SECONDS = 120
_TOKEN_URL = "https://oauth2.googleapis.com/token"
# 周期只认上游 summary 的 window 字段（weekly|5h）：retrieveUserQuota 每模型只给
# 一个 bucket，命中哪个窗口是服务端选的，无法反推周期。
_SUMMARY_URL = "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary"
PERIODS = ("5h", "weekly")


def _expiry(token: dict) -> datetime | None:
    raw = token.get("expiry")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def needs_refresh(token: dict, now: datetime | None = None) -> bool:
    """临期/过期（或缺失 access_token）且有 refresh_token 时必须先刷新。"""
    if not isinstance(token, dict):
        return False
    refresh = token.get("refresh_token")
    if not isinstance(refresh, str) or not refresh:
        return False
    expiry = _expiry(token)
    if expiry is None:
        return not isinstance(token.get("access_token"), str) or not token["access_token"]
    return expiry <= (now or datetime.now(timezone.utc)) + timedelta(seconds=REFRESH_SKEW_SECONDS)


def refresh_credential(credential: dict, home: Path) -> dict:
    """用 refresh_token 换取新 access_token 并写回隔离档案；失败即抛错，不回退旧 token。"""
    if message := antigravity_network.proxy_error():
        raise ValueError(message)
    token = credential.get("token") or {}
    refresh = token.get("refresh_token")
    if not isinstance(refresh, str) or not refresh:
        raise ValueError("Antigravity 凭据缺少 refresh_token")
    client, pairing = antigravity_login.client_material(Path(antigravity_network.AGY_EXE.require()))
    request = Request(_TOKEN_URL, data=urlencode({
        "grant_type": "refresh_token", "refresh_token": refresh,
        "client_id": client, "client_secret": pairing,
    }).encode("ascii"), headers={"Content-Type": "application/x-www-form-urlencoded"})
    handlers = [_NoRedirect()]
    if proxy := antigravity_network.proxy():
        handlers.append(ProxyHandler({"https": proxy}))
    with build_opener(*handlers).open(request, timeout=10) as response:
        issued = json.loads(response.read(65_537))
    access, seconds = issued.get("access_token"), issued.get("expires_in")
    if not isinstance(access, str) or not access or type(seconds) is not int or seconds <= 0:
        raise ValueError("Antigravity 刷新响应缺少可用 access_token")
    expiry = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")
    updated = {**credential, "token": {**token, "access_token": access, "expiry": expiry,
                                        "refresh_token": issued.get("refresh_token") or refresh}}
    profiles.save_credentials(home, updated)
    return updated


def _payload(url: str, token: str, proxy: str | None, limit: int) -> dict:
    handlers = [_NoRedirect()]
    if proxy:
        handlers.append(ProxyHandler({"https": proxy}))
    request = Request(url, data=b"{}",
                      headers={"Authorization": "Bearer " + token, "Content-Type": "application/json",
                               "User-Agent": "antigravity/1.0 windows/amd64"})
    with build_opener(*handlers).open(request, timeout=6) as response:
        return json.loads(response.read(limit))


def _summary_limits(payload: dict) -> list:
    """按上游 summary 的 groups[].displayName 与 buckets[].window 原样出行。

    只认 window 为 5h/weekly 的桶；组内缺哪个窗口就不出该行（面板据此显示未返回），
    不用剩余比例或重置时间去反推模型归属。
    """
    groups = payload.get("groups")
    if not isinstance(groups, list):
        return []
    limits = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        name = group.get("displayName")
        if not isinstance(name, str) or not name.strip():
            continue
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            continue
        seen = set()
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            window = bucket.get("window")
            fraction = bucket.get("remainingFraction")
            if window not in PERIODS or window in seen:
                continue
            if type(fraction) not in (int, float) or not 0 <= fraction <= 1:
                continue
            seen.add(window)
            reset = bucket.get("resetTime")
            row = {"label": name, "group": name, "period": window,
                   "remainingPercent": round(fraction * 100, 2),
                   "nextResetAt": reset if isinstance(reset, str) and reset else None}
            if bucket.get("disabled") is True:
                row["notApplicable"] = True
            limits.append(row)
    return limits


def quota(entry: dict) -> dict:
    """一次 summary 请求产出“组 × 窗口”额度行；令牌刷新请求另计，不追加基础额度请求。"""
    proxy = antigravity_network.proxy()
    home = profiles.home(entry)
    if home is None:
        return {"status": "identity_unknown", "reason": "account_auth_required",
                "error_code": E_ACCOUNT_AUTH_REQUIRED, "proxy": bool(proxy)}
    credential = profiles.credentials(home)
    fingerprint = profiles.identity(credential)
    if not fingerprint or fingerprint != entry.get("identityDigest"):
        return {"status": "identity_unknown", "reason": "identity_mismatch", "proxy": bool(proxy)}
    if needs_refresh(credential.get("token") or {}):
        try:
            credential = refresh_credential(credential, home)
        except (OSError, ValueError) as exc:
            return {"status": "authentication_required", "reason": "refresh_failed",
                    "error": redact(str(exc)), "proxy": bool(proxy)}
    token = (credential.get("token") or {}).get("access_token")
    if not isinstance(token, str) or not token:
        return {"status": "identity_unknown", "reason": "credential_missing", "proxy": bool(proxy)}
    if message := antigravity_network.proxy_error():
        return {"status": "unknown", "reason": "proxy_unsupported", "error": message, "proxy": True}
    try:
        limits = _summary_limits(_payload(_SUMMARY_URL, token, proxy, 1_000_000))
        if limits:
            return {"status": "observed", "limits": limits,
                    "observedAt": datetime.now(timezone.utc).isoformat()}
    except HTTPError as exc:
        return {"status": "authentication_required" if exc.code in (401, 403) else "unknown",
                "reason": "http", "httpStatus": exc.code, "proxy": bool(proxy)}
    except (URLError, TimeoutError) as exc:
        cause = getattr(exc, "reason", exc)
        return {"status": "unknown", "reason": "timeout" if isinstance(cause, TimeoutError) else "network",
                "proxy": bool(proxy)}
    except (OSError, ValueError, TypeError, AttributeError):
        return {"status": "unknown", "reason": "response_format", "proxy": bool(proxy)}
    return {"status": "unknown", "reason": "response_format", "proxy": bool(proxy)}
