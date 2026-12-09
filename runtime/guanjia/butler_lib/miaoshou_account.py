"""Account credentials, model catalog discovery, and credit quota for Miaoshou."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import math
import threading
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, build_opener

from .backend_runtime import ModelDiscovery, discover_models, redact
from .dispatch_contract import not_sent_refusal
from .miaoshou_login import (
    AGENT_BASE,
    NoRedirect,
    credentials,
    gateway_get,
    home,
    identity_digest,
    token_from_credentials,
    uid_from_credentials,
)

_CATALOG_TTL_S = 600
_catalog_cache: dict[tuple[str, str], tuple[float, list[dict]]] = {}
_catalog_lock = threading.Lock()
_USER_AGENT = "CatPaw/1.2.0-beta.79"
_AUTH_UNIFY_CODES = frozenset({1003010001, 1003020001})


def _diagnostic(exc: Exception, *, stage: str) -> dict:
    return {"stage": stage, "reason": type(exc).__name__, "error": redact(str(exc))}


def _auth_diagnostic(payload: dict, stage: str) -> dict | None:
    for key in ("status", "code"):
        val = payload.get(key)
        if type(val) is int and val in (401, 403):
            return {"stage": stage, "reason": "authentication", "httpStatus": val}
    if payload.get("unifyCode") in _AUTH_UNIFY_CODES:
        return {"stage": stage, "reason": "authentication", "httpStatus": 401}
    data = payload.get("data")
    if isinstance(data, dict) and data.get("code") == 30002:
        return {"stage": stage, "reason": "authentication", "httpStatus": 401}
    return None


def resolve_account_token(entry: dict) -> tuple[str | None, Path | None, str | None, dict | None]:
    """Validate isolated auth.json & identityDigest; fail fast on missing/changed credentials."""
    profile_dir = home(entry)
    if profile_dir is None:
        return None, None, None, not_sent_refusal(
            "E_ACCOUNT_AUTH_REQUIRED", error="妙手账号缺少隔离档案，请先完成网页登录"
        )
    cred = credentials(profile_dir)
    token = token_from_credentials(cred)
    uid = uid_from_credentials(cred)
    if not token:
        return None, profile_dir, uid, not_sent_refusal(
            "E_ACCOUNT_AUTH_REQUIRED", error="妙手账号凭据缺失或格式无效，请重新登录"
        )
    digest = identity_digest(token)
    expected = entry.get("identityDigest")
    if expected and expected != digest:
        return None, profile_dir, uid, not_sent_refusal(
            "E_MANAGED_ACCOUNT_CHANGED", error="妙手登录凭据与隔离档案绑定不一致"
        )
    return token, profile_dir, uid, None


def _agent_headers(token: str) -> dict[str, str]:
    return {
        "Cookie": f"X-Passport-Token={token}",
        "X-Passport-Token": token,
        "X-Auth-Token": token,
        "Accept": "application/json",
        "User-Agent": _USER_AGENT,
        "gray-set": "new-agent-sdk",
    }


def _fetch_model_types(token: str) -> tuple[list[dict], dict[str, dict], dict | None]:
    """Fetch model catalog and display/rate metadata from /api/agent/maas/model-types."""
    stage = "/api/agent/maas/model-types"
    body = json.dumps({"tenant": "CatDesk", "scene": "CATX_APP", "env": "EXTERNAL"}).encode("utf-8")
    req = Request(
        f"{AGENT_BASE}{stage}",
        data=body,
        method="POST",
        headers={**_agent_headers(token), "Content-Type": "application/json"},
    )
    try:
        with build_opener(NoRedirect()).open(req, timeout=5.0) as resp:
            payload = json.loads(resp.read(2_000_000))
    except HTTPError as exc:
        reason = "authentication" if exc.code in (401, 403) else "http"
        return [], {}, {"stage": stage, "reason": reason, "httpStatus": exc.code}
    except (OSError, ValueError) as exc:
        return [], {}, _diagnostic(exc, stage=stage)
    if not isinstance(payload, dict):
        return [], {}, {"stage": stage, "reason": "response_format"}
    if auth_diag := _auth_diagnostic(payload, stage):
        return [], {}, auth_diag
    if payload.get("code") != 0 or not isinstance(payload.get("data"), list):
        return [], {}, {"stage": stage, "reason": "response_format"}
    rows = [row for row in payload["data"] if isinstance(row, dict)]
    meta: dict[str, dict] = {}
    for row in rows:
        key = str(row.get("modelTypeName") or "").strip().casefold()
        if key:
            meta[key] = row
    return rows, meta, None


def _multiplier(raw) -> float | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)) and math.isfinite(float(raw)) and float(raw) >= 0:
        return float(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            value = float(raw.strip())
        except ValueError:
            return None
        if math.isfinite(value) and value >= 0:
            return value
    return None


def _parse_int_id(raw) -> int | None:
    if type(raw) is int:
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return None


def _display_name(model_name: str, meta: dict) -> str:
    ext = meta.get("extendedInfo") if isinstance(meta.get("extendedInfo"), dict) else {}
    return str(meta.get("description") or ext.get("shortName") or "").strip() or model_name


def _supports_thinking(row: dict) -> bool:
    if row.get("supportThinking") is True:
        return True
    params = row.get("parameterDefinitions")
    return isinstance(params, list) and any(
        isinstance(param, dict) and param.get("id") in ("thinking", "effort")
        for param in params
    )


def _model_record(
    model_name: str,
    model_type: int,
    *,
    meta: dict,
    selectable: bool,
    support_image: bool,
    support_thinking: bool,
) -> dict:
    ext = meta.get("extendedInfo") if isinstance(meta.get("extendedInfo"), dict) else {}
    return {
        "id": model_name,
        "name": _display_name(model_name, meta),
        "modelType": model_type,
        "selectable": selectable,
        "supportImage": support_image,
        "supportThinking": support_thinking,
        "creditMultiplier": _multiplier(ext.get("rateMultiplier")),
    }


def _fetch_models(token: str) -> tuple[list[dict], list[dict]]:
    stage = "/api/agent/models"
    req = Request(f"{AGENT_BASE}{stage}?mode=CLI", headers=_agent_headers(token))
    try:
        with build_opener(NoRedirect()).open(req, timeout=8.0) as resp:
            payload = json.loads(resp.read(2_000_000))
    except HTTPError as exc:
        reason = "authentication" if exc.code in (401, 403) else "http"
        return [], [{"stage": stage, "reason": reason, "httpStatus": exc.code}]
    except (OSError, ValueError) as exc:
        return [], [_diagnostic(exc, stage=stage)]

    if not isinstance(payload, dict):
        return [], [{"stage": stage, "reason": "response_format"}]
    if auth_diag := _auth_diagnostic(payload, stage):
        return [], [auth_diag]
    rows = payload.get("data")
    if not isinstance(rows, list):
        return [], [{"stage": stage, "reason": "response_format"}]

    type_rows, meta_by_name, meta_diag = _fetch_model_types(token)
    diagnostics = [meta_diag] if meta_diag is not None else []
    models = []
    if rows:
        for item in rows:
            if not isinstance(item, dict):
                continue
            model_name = str(item.get("modelTypeName") or "").strip()
            model_type = item.get("modelType")
            if not model_name or type(model_type) is not int:
                continue
            models.append(_model_record(
                model_name,
                model_type,
                meta=meta_by_name.get(model_name.casefold()) or {},
                selectable=item.get("supportAgent") is not False,
                support_image=bool(item.get("supportImage")),
                support_thinking=bool(item.get("supportThinking")),
            ))
        if not models:
            return [], [{"stage": stage, "reason": "empty"}, *diagnostics]
        return models, diagnostics

    if meta_diag is not None and not type_rows:
        return [], [meta_diag]
    for item in type_rows:
        model_name = str(item.get("modelTypeName") or "").strip()
        model_type = _parse_int_id(item.get("catPawModelType"))
        if model_type is None:
            model_type = _parse_int_id(item.get("modelTypeId"))
        if not model_name or model_type is None:
            continue
        models.append(_model_record(
            model_name,
            model_type,
            meta=item,
            selectable=item.get("supportAgent") is not False,
            support_image=bool(item.get("supportImage")),
            support_thinking=_supports_thinking(item),
        ))
    if not models:
        return [], [{"stage": "/api/agent/maas/model-types", "reason": "empty"}, *diagnostics]
    return models, diagnostics


def model_catalog(entry: dict) -> tuple[list[dict], list[dict]]:
    """Return cached or live CatPaw CLI models for one isolated Miaoshou account."""
    token, profile_dir, _, refusal = resolve_account_token(entry)
    if refusal or not token or profile_dir is None:
        code = (refusal or {}).get("error_code", "E_ACCOUNT_AUTH_REQUIRED")
        reason = "identity_mismatch" if code == "E_MANAGED_ACCOUNT_CHANGED" else "credential_missing"
        return [], [{"stage": "local_credentials", "reason": reason, "error_code": code}]

    cache_key = (str(profile_dir.resolve()), identity_digest(token))
    now = time.monotonic()
    with _catalog_lock:
        cached = _catalog_cache.get(cache_key)
    if cached and cached[0] > now:
        return cached[1], []

    models, diagnostics = _fetch_models(token)
    if models:
        with _catalog_lock:
            _catalog_cache[cache_key] = (now + _CATALOG_TTL_S, models)
        return models, diagnostics
    return (cached[1] if cached else []), diagnostics


def discover_models_for_pool(pool: list) -> ModelDiscovery:
    """Discover per-account live CatPaw models across the Miaoshou account pool."""
    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(model_catalog, pool))
    by_entry = {entry["account"]: res for entry, res in zip(pool, results, strict=True)}

    def discover(entry: dict):
        models, diagnostics = by_entry[entry["account"]]
        offers = [
            (
                item["id"],
                item["name"],
                {
                    "account": entry["account"],
                    "creditMultiplier": item["creditMultiplier"],
                    "modelType": item["modelType"],
                    "supportImage": item["supportImage"],
                    "supportThinking": item["supportThinking"],
                    "evidence": "native_models",
                    "selectable": item["selectable"],
                },
            )
            for item in models
        ]
        return offers, not models, (diagnostics[0] if diagnostics else None)

    return discover_models(pool, discover, "妙手 CLI 目录")


def quota(entry: dict) -> dict:
    """Query CatPaw personal credit balance without touching desktop client storage."""
    token, _, _, refusal = resolve_account_token(entry)
    if refusal or not token:
        code = (refusal or {}).get("error_code", "")
        if code == "E_MANAGED_ACCOUNT_CHANGED":
            return {"status": "identity_unknown", "reason": "identity_mismatch"}
        return {"status": "authentication_required", "reason": "credential_missing"}

    try:
        payload = gateway_get("/api/gateway/credit/balance", token=token, timeout=8.0)
    except HTTPError as exc:
        if exc.code in (401, 403):
            return {"status": "authentication_required", "reason": "token_expired", "httpStatus": exc.code}
        return {"status": "unknown", **_diagnostic(exc, stage="quota"), "httpStatus": exc.code}
    except (OSError, ValueError, TypeError) as exc:
        return {"status": "unknown", **_diagnostic(exc, stage="quota")}

    code = payload.get("code")
    if code in (4010, 4011):
        return {"status": "authentication_required", "reason": "token_expired", "providerCode": code}
    if code != 0 or not isinstance(payload.get("data"), dict):
        return {"status": "unknown", "reason": "response_format", "stage": "quota"}

    data = payload["data"]
    credits_val = _multiplier(data.get("availableCredits"))
    if credits_val is None:
        return {"status": "unknown", "reason": "response_format", "stage": "quota"}

    result: dict = {
        "status": "observed",
        "remainingCredits": round(credits_val, 6),
        "observedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    user_plan = data.get("userPlan")
    if isinstance(user_plan, dict):
        plan_name = str(user_plan.get("planName") or user_plan.get("planId") or "").strip()
        if plan_name:
            result["plan"] = plan_name
        if user_plan.get("expireTime") is not None:
            result["expiresAt"] = user_plan["expireTime"]
    return result
