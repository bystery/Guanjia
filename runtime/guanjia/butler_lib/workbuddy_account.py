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

from .secrets import redact
from .workbuddy_credentials import (NoRedirect as _NoRedirect, claims as _claims,
                                   authentication_required, ensure, identity, token_from_config)

_CATALOG_TTL_S = 600
_catalog_cache: dict[tuple, tuple[float, dict]] = {}
_catalog_lock = threading.Lock()


def _catalog_key(region: str, entry: dict, token: str) -> tuple:
    return (region, str(Path(entry["configSrc"]).resolve()), identity(token))


def _diagnostic(exc: Exception, *, stage: str) -> dict:
    if isinstance(exc, HTTPError):
        reason = "http"
    elif isinstance(exc, TimeoutError) or (isinstance(exc, URLError) and isinstance(exc.reason, TimeoutError)):
        reason = "timeout"
    elif isinstance(exc, URLError):
        reason = "network"
    else:
        reason = type(exc).__name__
    return {"stage": stage, "reason": reason, "error": redact(str(exc))}


def model_catalog(region: str, entry: dict) -> tuple[dict, list[dict]]:
    """Return the account's live or cached catalog and the reasons a live read failed."""
    config = entry.get("configSrc")
    if not config:
        return {}, []
    try:
        token = token_from_config(Path(config).read_bytes())
    except (OSError, ValueError) as exc:
        return {}, [_diagnostic(exc, stage="local_credentials")]
    if not token or (entry.get("identityDigest") and entry["identityDigest"] != identity(token)):
        return {}, [{"stage": "local_credentials", "reason": "identity_unknown"}]
    key = _catalog_key(region, entry, token)
    now = time.monotonic()
    with _catalog_lock:
        cached = _catalog_cache.get(key)
    if cached and cached[0] > now:
        return cached[1], []
    data, diagnostics = _fetch_catalog(region, entry, token)
    if data:
        with _catalog_lock:
            _catalog_cache[key] = (now + _CATALOG_TTL_S, data)
        return data, diagnostics
    return (cached[1] if cached else {}), diagnostics


def _fetch_catalog(region: str, entry: dict, token: str) -> tuple[dict, list[dict]]:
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
    diagnostics = []
    for path in (("/v3/config",) if global_region else ("/v3/config", "/v2/enterprises/personal/models")):
        try:
            with build_opener(_NoRedirect()).open(Request(host + path, headers=headers), timeout=5) as response:
                envelope = json.loads(response.read(4_000_001))
        except (OSError, ValueError) as exc:
            diagnostics.append(_diagnostic(exc, stage=path))
            continue
        data = envelope.get("data") if isinstance(envelope, dict) else None
        if isinstance(data, dict) and envelope.get("code") == 0 and data.get("models"):
            return data, diagnostics
        code = envelope.get("code") if isinstance(envelope, dict) else None
        diagnostics.append({"stage": path, "reason": "response_format",
                            "error": "Model catalog response did not contain usable models",
                            **({"providerCode": code} if type(code) is int else {})})
    return {}, diagnostics


def quota(region: str, entry: dict, *, refresh_on_auth: bool = True, deadline: float | None = None) -> dict:
    if deadline is None:
        deadline = time.monotonic() + 18.0
    if not entry.get("configSrc"):
        return {"status": "identity_unknown"}
    credential_status = ensure(entry, region, deadline=deadline)
    if credential_status["status"] != "ready":
        return credential_status
    try:
        token = token_from_config(Path(entry["configSrc"]).read_bytes())
    except (OSError, ValueError) as exc:
        return {"status": "identity_unknown", **_diagnostic(exc, stage="local_credentials")}
    if not token:
        return {"status": "identity_unknown"}
    uid = entry.get("uid") or _claims(token).get("sub")
    if not isinstance(uid, str) or not uid or not uid.isascii() or not uid.isprintable():
        return {"status": "identity_unknown"}
    remaining_s = deadline - time.monotonic()
    if remaining_s < 0.5:
        return {"status": "unknown", "reason": "timeout", "stage": "quota"}
    host = "https://www.workbuddy.ai" if region == "global" else "https://www.codebuddy.cn"
    x_domain = "www.workbuddy.ai" if region == "global" else "www.workbuddy.cn"
    auth_src = entry.get("authSource")
    if isinstance(auth_src, str) and auth_src.strip():
        try:
            src_doc = json.loads(Path(auth_src).read_text(encoding="utf-8-sig"))
            dom = (src_doc.get("auth") or {}).get("domain") if isinstance(src_doc, dict) else None
            if isinstance(dom, str) and dom.strip() and dom.isascii() and dom.isprintable():
                x_domain = dom.strip()
        except (OSError, ValueError):
            pass
    request = Request(host + "/billing/meter/get-user-resource-summary", data=b"{}", headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json",
        "User-Agent": "WorkBuddy/5.8.3", "X-Requested-With": "XMLHttpRequest",
        "X-CodeBuddy-Request": "1", "Accept-Language": "zh-CN", "Origin": host,
        "Referer": host + "/", "X-User-Id": uid, "X-Domain": x_domain,
    })
    try:
        with build_opener(_NoRedirect()).open(request, timeout=min(5.0, remaining_s)) as response:
            payload = json.loads(response.read(1_000_001))
        packages = payload["data"]["Packages"]
        if not isinstance(packages, list):
            raise ValueError("WorkBuddy quota Packages must be an array")
        remaining = []
        for item in packages:
            if str(item.get("CapacityUnit")).lower() in ("credit", "credits"):
                value = float(item["CycleRemainCapacity"])
                if math.isfinite(value) and value >= 0:
                    remaining.append(value)
        if not remaining:
            return {"status": "unknown", "reason": "no_credit_balance"}
        return {"status": "observed", "remainingCredits": round(sum(remaining), 6),
                "observedAt": datetime.now().astimezone().isoformat(timespec="seconds")}
    except HTTPError as exc:
        if exc.code in (401, 403) and refresh_on_auth and entry.get("authSource") and (deadline - time.monotonic()) >= 3.0:
            refreshed = ensure(entry, region, force=True, deadline=deadline)
            if refreshed.get("refreshed") or refreshed.get("syncedFromSource"):
                return quota(region, entry, refresh_on_auth=False, deadline=deadline)
            if refreshed.get("status") == "unavailable":
                return {"status": "unknown", **_diagnostic(exc, stage="quota"), "httpStatus": exc.code,
                        "reason": refreshed.get("reason") or "refresh_unavailable"}
            if refreshed.get("reason") == "auto_refresh_disabled":
                return {"status": "authentication_required", **_diagnostic(exc, stage="quota"),
                        "httpStatus": exc.code, "reason": "auto_refresh_disabled", "refreshSupported": True}
        status = authentication_required(entry) if exc.code in (401, 403) else {"status": "unknown"}
        return {**status, **_diagnostic(exc, stage="quota"), "httpStatus": exc.code}
    except TimeoutError as exc:
        return {"status": "unknown", **_diagnostic(exc, stage="quota")}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"status": "unknown", **_diagnostic(exc, stage="quota")}
