"""Read quota for the isolated Antigravity native profile only."""
from __future__ import annotations

import json
import re
import ssl
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

from . import accounts, antigravity_acp, antigravity_login, antigravity_network, process_usage
from . import antigravity_profile as profiles
from .backend_core import NoRedirect as _NoRedirect, same_path
from .secrets import redact
from .storage import file_lock

E_ACCOUNT_AUTH_REQUIRED = "E_ACCOUNT_AUTH_REQUIRED"
REFRESH_SKEW_SECONDS = 120
_TOKEN_URL = "https://oauth2.googleapis.com/token"
# 周期只认上游 summary 的 window 字段（weekly|5h）：retrieveUserQuota 每模型只给
# 一个 bucket，命中哪个窗口是服务端选的，无法反推周期。
_SUMMARY_URL = "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary"
PERIODS = ("5h", "weekly")


class InvalidRefreshGrant(ValueError):
    """The provider rejected the refresh token twice."""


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


class AutoRefreshDisabled(ValueError):
    """Auto-refresh switch was disabled before token exchange."""


def _live_auto_refresh_allowed(account: str | None) -> bool:
    if isinstance(account, str) and account.strip():
        try:
            pool = accounts.load_pool("antigravity", include_disabled=True)
        except Exception:
            return False
        if pool:
            live = next((row for row in pool if row.get("account") == account), None)
            if live is None or live.get("enabled") is False:
                return False
            return accounts.http_refresh_allowed(live, backend="antigravity")
    return accounts.http_refresh_allowed({}, backend="antigravity")


def refresh_credential(credential: dict, home: Path, *, force: bool = False,
                       account: str | None = None) -> dict:
    """用 refresh_token 换取新 access_token 并写回隔离档案；失败即抛错，不回退旧 token。"""
    if message := antigravity_network.proxy_error():
        raise ValueError(message)
    expected_id = profiles.identity(credential)
    with file_lock(home / ".refresh.lock", timeout_s=12.0):
        if not force and not _live_auto_refresh_allowed(account):
            raise AutoRefreshDisabled("已关闭 Antigravity 自动刷新")
        latest = profiles.credentials(home)
        latest_id = profiles.identity(latest)
        if expected_id and latest_id != expected_id:
            raise ValueError("Antigravity 隔离档案身份已变更，中止刷新")
        if latest_id == expected_id:
            if not force and not needs_refresh(latest.get("token") or {}):
                return latest
            credential = latest
        token = credential.get("token") or {}
        refresh = token.get("refresh_token")
        if not isinstance(refresh, str) or not refresh:
            raise ValueError("Antigravity 凭据缺少 refresh_token")
        client, pairing = antigravity_login.client_material(Path(antigravity_network.AGY_EXE.require()))
        handlers = [_NoRedirect()]
        if proxy := antigravity_network.proxy():
            handlers.append(ProxyHandler({"https": proxy}))
        opener = build_opener(*handlers)
        for attempt in range(2):
            request = Request(_TOKEN_URL, data=urlencode({
                "grant_type": "refresh_token", "refresh_token": refresh,
                "client_id": client, "client_secret": pairing,
            }).encode("ascii"), headers={"Content-Type": "application/x-www-form-urlencoded"})
            try:
                with opener.open(request, timeout=10) as response:
                    issued = json.loads(response.read(65_537))
                break
            except HTTPError as exc:
                with exc:
                    body = exc.read().decode("utf-8", "replace")
                if exc.code != 400 or not re.search(r'"error"\s*:\s*"invalid_grant"', body):
                    raise
                if attempt == 1:
                    raise InvalidRefreshGrant("Antigravity 刷新令牌经两次确认无效（invalid_grant）") from exc
                time.sleep(0.5)
                latest = profiles.credentials(home)
                latest_id = profiles.identity(latest)
                if expected_id and latest_id != expected_id:
                    raise ValueError("Antigravity 隔离档案身份已变更，中止刷新") from exc
                if latest_id == expected_id:
                    latest_token = latest["token"]
                    if not force and not needs_refresh(latest_token):
                        return latest
                    credential, token, refresh = latest, latest_token, latest_token["refresh_token"]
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
        payload = json.loads(response.read(limit))
    if not isinstance(payload, dict):
        raise ValueError(f"{url} quota response must be an object")
    return payload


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


def _loopback_limits(home: Path, email: str) -> list:
    """GetUserStatus is read-only and can only report on the requested isolated identity."""
    if not isinstance(email, str) or not email.strip():
        raise ValueError("Antigravity 隔离凭据缺少邮箱，无法核对本机额度的账号身份")
    for process in process_usage.scan_processes() or ():
        if not re.fullmatch(r"language_server(?:_windows_x64)?\.exe", process["name"], re.IGNORECASE):
            continue
        if not any(same_path(process["env"].get(key), home) for key in ("HOME", "USERPROFILE")):
            continue
        cmd = process["cmdline"]
        port = re.search(r"(?<!\S)--(?:https_server_port|connect_port)(?:=|\s+)(\d+)\b", cmd)
        csrf = re.search(r'(?<!\S)--csrf_token(?:=|\s+)"?([^"\s]+)', cmd)
        if not port or not 0 < int(port[1]) <= 65535 or not csrf:
            continue
        # The app's local Connect channel uses a self-signed cert.
        opener = build_opener(ProxyHandler({}), _NoRedirect(),
                              HTTPSHandler(context=ssl._create_unverified_context()))
        request = Request(
            f"https://127.0.0.1:{port[1]}/exa.language_server_pb.LanguageServerService/GetUserStatus",
            data=b'{"metadata":{"ideName":"antigravity","extensionName":"antigravity","locale":"en"}}',
            headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1",
                     "X-Codeium-Csrf-Token": csrf[1]},
        )
        with opener.open(request, timeout=3) as response:
            user = json.load(response)["userStatus"]
        if str(user.get("email") or "").strip().casefold() != email.strip().casefold():
            raise ValueError("本机 Antigravity language_server 的账号与隔离档案不一致")
        limits = []
        for config in user["cascadeModelConfigData"]["clientModelConfigs"]:
            quota = config.get("quotaInfo") or {}
            fraction = quota.get("remainingFraction")
            if type(fraction) in (float, int) and 0 <= fraction <= 1:
                limits.append({"label": config["label"], "remainingPercent": round(fraction * 100, 2),
                               "nextResetAt": quota.get("resetTime")})
        return limits
    return []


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
        if accounts.http_refresh_allowed(entry, backend="antigravity"):
            try:
                credential = refresh_credential(credential, home, account=entry.get("account"))
            except AutoRefreshDisabled:
                expiry = _expiry(credential.get("token") or {})
                access_now = (credential.get("token") or {}).get("access_token")
                if not isinstance(access_now, str) or not access_now or (
                    expiry is not None and expiry <= datetime.now(timezone.utc)
                ):
                    return {"status": "authentication_required", "reason": "auto_refresh_disabled",
                            "refreshSupported": True, "proxy": bool(proxy)}
            except InvalidRefreshGrant as exc:
                return {"status": "authentication_required", "reason": "invalid_grant",
                        "error": str(exc), "proxy": bool(proxy)}
            except (OSError, ValueError) as exc:
                return {"status": "unknown", "reason": "refresh_failed",
                        "error": redact(str(exc)), "proxy": bool(proxy)}
        else:
            expiry = _expiry(credential.get("token") or {})
            access_now = (credential.get("token") or {}).get("access_token")
            if not isinstance(access_now, str) or not access_now or (
                expiry is not None and expiry <= datetime.now(timezone.utc)
            ):
                return {"status": "authentication_required", "reason": "auto_refresh_disabled",
                        "refreshSupported": True, "proxy": bool(proxy)}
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
        with exc:
            raw = exc.read().decode("utf-8", "replace")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {}
        fields = antigravity_acp.account_restriction(data) if exc.code == 403 and isinstance(data, dict) else {}
        return {"status": fields.get("credentialStatus", "authentication_required" if exc.code == 401 else "unknown"),
                "reason": "http", "httpStatus": exc.code, "proxy": bool(proxy), **fields}
    except (URLError, TimeoutError) as exc:
        if not isinstance(getattr(exc, "reason", exc), TimeoutError):
            return {"status": "unknown", "reason": "network", "error": redact(str(exc)), "proxy": bool(proxy)}
        try:
            limits = _loopback_limits(home, credential.get("id_token_email") or "")
        except (OSError, ValueError, KeyError) as local:
            return {"status": "unknown", "reason": "timeout", "error": redact(str(local)),
                    "proxy": bool(proxy)}
        if limits:
            return {"status": "observed", "source": "language_server", "limits": limits,
                    "observedAt": datetime.now(timezone.utc).isoformat()}
        return {"status": "unknown", "reason": "timeout",
                "error": "未找到同一隔离账号的本机 language_server 额度接口", "proxy": bool(proxy)}
    except ValueError as exc:
        return {"status": "unknown", "reason": "response_format", "exception": type(exc).__name__,
                "error": redact(str(exc)), "proxy": bool(proxy)}
    except OSError as exc:
        return {"status": "unknown", "reason": "network", "exception": type(exc).__name__,
                "error": redact(str(exc)), "proxy": bool(proxy)}
    return {"status": "unknown", "reason": "no_supported_quota_windows", "proxy": bool(proxy)}
