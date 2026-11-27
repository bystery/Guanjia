"""Read a configured WorkBuddy account's balance without exposing credentials."""
from __future__ import annotations

import json
import math
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from .workbuddy_credentials import (NoRedirect as _NoRedirect, claims as _claims,
                                   authentication_required, ensure, identity, token_from_config)

_CATALOG_TTL_S = 600
_catalog_cache: dict[tuple, tuple[float, dict]] = {}
_catalog_lock = threading.Lock()


def _catalog_key(region: str, entry: dict, token: str) -> tuple:
    return (region, str(Path(entry["configSrc"]).resolve()), identity(token))


def model_catalog(region: str, entry: dict, *, refresh: bool = False) -> dict:
    """账号绑定的在线模型目录。成功结果按账号缓存；单次网络波动复用上次成功
    目录，避免 contextWindow 不可配或据此无端拒发。无隔离账号/无在线证据返回空。"""
    config = entry.get("configSrc")
    if not config:
        return {}
    try:
        token = token_from_config(Path(config).read_bytes())
    except (OSError, ValueError, TypeError):
        return {}
    if not token or (entry.get("identityDigest") and entry["identityDigest"] != identity(token)):
        return {}
    key = _catalog_key(region, entry, token)
    now = time.monotonic()
    with _catalog_lock:
        cached = _catalog_cache.get(key)
    if cached and not refresh and cached[0] > now:
        return cached[1]
    data = _fetch_catalog(region, entry, token)
    if data:
        with _catalog_lock:
            _catalog_cache[key] = (now + _CATALOG_TTL_S, data)
        return data
    return cached[1] if cached else {}


def catalog_verified(region: str, entry: dict) -> bool:
    """最近一次 model_catalog 是否拿到了账号绑定的在线目录证据。"""
    config = entry.get("configSrc")
    if not config:
        return False
    try:
        token = token_from_config(Path(config).read_bytes())
    except (OSError, ValueError, TypeError):
        return False
    if not token:
        return False
    with _catalog_lock:
        cached = _catalog_cache.get(_catalog_key(region, entry, token))
    return bool(cached and cached[1])


def _fetch_catalog(region: str, entry: dict, token: str) -> dict:
    try:
        global_region = region == "global"
        origin = "https://www.workbuddy.ai" if global_region else "https://www.codebuddy.cn"
        host = origin if global_region else "https://copilot.tencent.com"
        headers = {"Authorization": "Bearer " + token, "Accept": "application/json",
                   "User-Agent": "WorkBuddy/5.8.3 WorkBuddy/5.8.3 CLI/2.161.0"}
        if global_region:
            headers.update({"X-Domain": "www.workbuddy.ai", "X-Product": "SaaS",
                            "X-Requested-With": "XMLHttpRequest"})
            uid = entry.get("uid") or _claims(token).get("sub")
            if isinstance(uid, str) and uid.isascii() and uid.isprintable():
                headers["X-User-Id"] = uid
        else:
            headers.update(Origin=origin, Referer=origin + "/")
        for path in (("/v3/config",) if global_region else ("/v3/config", "/v2/enterprises/personal/models")):
            try:
                with build_opener(_NoRedirect()).open(Request(host + path, headers=headers), timeout=5) as response:
                    envelope = json.loads(response.read(4_000_001))
                data = envelope.get("data")
                if envelope.get("code") == 0 and isinstance(data, dict) and data.get("models"):
                    return data
            except (OSError, ValueError, AttributeError):
                continue
    except (OSError, ValueError, AttributeError):
        pass
    return {}


def quota(region: str, entry: dict, *, refresh_on_auth: bool = True) -> dict:
    if not entry.get("configSrc"):
        return {"status": "identity_unknown"}
    credential_status = ensure(entry, region)
    if credential_status["status"] != "ready":
        return credential_status
    try:
        token = token_from_config(Path(entry["configSrc"]).read_bytes())
    except (OSError, TypeError):
        return {"status": "identity_unknown"}
    if not token:
        return {"status": "identity_unknown"}
    uid = entry.get("uid") or _claims(token).get("sub")
    if not isinstance(uid, str) or not uid or not uid.isascii() or not uid.isprintable():
        return {"status": "identity_unknown"}
    host = "https://www.workbuddy.ai" if region == "global" else "https://www.codebuddy.cn"
    request = Request(host + "/billing/meter/get-user-resource-summary", data=b"{}", headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json",
        "User-Agent": "WorkBuddy/5.8.3", "X-Requested-With": "XMLHttpRequest",
        "X-CodeBuddy-Request": "1", "Accept-Language": "zh-CN", "Origin": host,
        "Referer": host + "/", "X-User-Id": uid,
    })
    try:
        with build_opener(_NoRedirect()).open(request, timeout=5) as response:
            payload = json.loads(response.read(1_000_001))
        packages = payload["data"]["Packages"]
        if not isinstance(packages, list):
            return {"status": "unknown"}
        remaining = []
        for item in packages:
            if str(item.get("CapacityUnit")).lower() in ("credit", "credits"):
                value = float(item["CycleRemainCapacity"])
                if math.isfinite(value) and value >= 0:
                    remaining.append(value)
        if not remaining:
            return {"status": "unknown"}
        return {"status": "observed", "remainingCredits": round(sum(remaining), 6),
                "observedAt": datetime.now().astimezone().isoformat(timespec="seconds")}
    except HTTPError as exc:
        if exc.code in (401, 403) and refresh_on_auth and entry.get("authSource"):
            refreshed = ensure(entry, region, force=True)
            if refreshed.get("refreshed"):
                return quota(region, entry, refresh_on_auth=False)
        return authentication_required(entry) if exc.code in (401, 403) else {"status": "unknown"}
    except (OSError, URLError, ValueError, KeyError, TypeError, AttributeError):
        return {"status": "unknown"}
