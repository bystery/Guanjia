# -*- coding: utf-8 -*-
"""Model catalog cache backed by SQLite."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from time import time

from . import db, executor_policy
from .backends import account_pool, get_backend
from .backend_core import ModelDiscovery
from .dispatch_contract import normalize_model_id
from .runtime_config import data_dir
from .storage import site_lock

# 900s TTL 只服务于派工 prepare（使用过程中的目录更新）。
# 普通读取纯惰性消费已缓存的目录，不因时间流逝或指纹变化自动探测账号/模型可用性。
_CATALOG_TTL_S = 900
_FAILED_REFRESH_RETRY_S = 30


def read(backend: str) -> dict:
    adapter = get_backend(backend)
    pool = account_pool(backend)
    if adapter.native_accounts_only and not pool:
        return {
            "backend": backend,
            "models": [],
            "unknownAccounts": 0,
            "source": adapter.display_name,
            "emptyVerified": False,
            "noAccounts": True,
            "diagnostics": [],
            "observedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
    result = adapter.discover(pool)
    rows, unknown, source = result[:3]
    diagnostics = result.diagnostics if isinstance(result, ModelDiscovery) else []
    for row in rows:
        _model_capabilities(adapter, row)
    return {
        "backend": backend,
        "models": rows,
        "unknownAccounts": unknown,
        "source": source,
        "emptyVerified": not rows and not unknown and bool(pool),
        "diagnostics": diagnostics,
        "observedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def _model_capabilities(adapter, row: dict) -> None:
    offers = [offer for offer in row.get("offers", []) if offer.get("selectable") is not False]
    observed_efforts = list(
        dict.fromkeys(
            level
            for offer in offers
            for level in offer.get("efforts", ())
            if isinstance(level, str) and level
        )
    )
    row["efforts"] = (
        observed_efforts
        if adapter.reply_only
        else [level for level in adapter.managed_efforts if level in observed_efforts]
    )
    if adapter.can_set_context:
        row["contextWindows"] = sorted(
            {
                size
                for offer in offers
                for size in offer.get("contextWindows", ())
                if type(size) is int and size > 0
            }
        )
    for key in ("contextWindow", "inputTokenLimit"):
        values = sorted({offer[key] for offer in offers if type(offer.get(key)) is int and offer[key] > 0})
        if values:
            row[key] = values[0] if len(values) == 1 else values
        else:
            row.pop(key, None)


def _cache_key(backend: str) -> str:
    tag = get_backend(backend).catalog_policy.cache_tag
    return f"{backend}-{tag}"


def _cache_read(cache_key: str) -> dict:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT payload_json FROM model_catalogs WHERE cache_key = ?", (cache_key,)
        ).fetchone()
    if row is None:
        return {}
    value = json.loads(row["payload_json"])
    if not isinstance(value, dict) or not isinstance(value.get("models"), list):
        raise ValueError(f"Corrupt model_catalogs payload for {cache_key}")
    return value


def _cache_write(cache_key: str, payload: dict, probed_at: float) -> None:
    """Publish one result while the caller owns the catalog refresh."""
    with db.transaction() as conn:
        conn.execute(
            """INSERT INTO model_catalogs (cache_key, payload_json, saved_at) VALUES (?, ?, ?)
               ON CONFLICT(cache_key) DO UPDATE SET payload_json = excluded.payload_json,
                                                    saved_at = excluded.saved_at""",
            (cache_key, json.dumps(payload, ensure_ascii=False), probed_at),
        )


def _stale(value: dict) -> bool:
    saved_at = value.get("savedAt")
    return (
        value.get("refreshFailed") is True
        or not isinstance(saved_at, (int, float))
        or time() - saved_at >= _CATALOG_TTL_S
    )


def _catalog_fingerprint(adapter, pool: list) -> str:
    runtime = adapter.runtime_fingerprint()
    revision = adapter.catalog_policy.account_revision
    ordered = sorted(pool, key=lambda entry: entry["account"])
    observed = [
        (entry["account"], entry.get("nativeProfile"), entry.get("identityDigest"),
         revision(entry) if revision is not None else None)
        for entry in ordered
    ]
    return hashlib.sha256(json.dumps([runtime, observed]).encode()).hexdigest()


def account_model_offers(backend: str, model: str) -> dict[str, dict]:
    adapter = get_backend(backend)
    evidence = adapter.catalog_policy.offer_evidence
    if not evidence:
        return {}
    cached = _cache_read(_cache_key(backend))
    pool = account_pool(backend)
    if _stale(cached) or cached.get("verifiedFingerprint") != _catalog_fingerprint(adapter, pool):
        return {}
    matching: dict[str, list[dict]] = {}
    now = time()
    target_key = normalize_model_id(model) if isinstance(model, str) else model
    for row in cached.get("models") or ():
        row_id = row.get("id") if isinstance(row, dict) else None
        if not isinstance(row_id, str) or normalize_model_id(row_id) != target_key or not isinstance(row.get("offers"), list):
            continue
        for offer in row["offers"]:
            if (
                not isinstance(offer, dict)
                or offer.get("evidence") != evidence
                or not isinstance(offer.get("account"), str)
            ):
                continue
            expiry = offer.get("validUntil")
            if expiry is None or (type(expiry) in (int, float) and expiry > now):
                matching.setdefault(offer["account"], []).append(offer)
    result = {}
    for account, offers in matching.items():
        enabled = [offer for offer in offers if offer.get("selectable") is not False]
        if len(enabled) == 1:
            result[account] = enabled[0]
        elif not enabled:
            result[account] = offers[0]
    return result


def _refresh_due(cached: dict, fingerprint: str, *, fresh_required: bool,
                 requested_at: float | None) -> bool:
    """Only an explicit user probe or dispatch prepare may refresh the catalog.

    requested_at 来自用户在面板手动点击「刷新」的显式探测；
    fresh_required 只来自派工 prepare（使用过程中的目录更新）；
    其余调用一律惰性读取缓存，TTL 与指纹变化都不再触发自动探测。
    """
    last_probe = cached.get("lastProbeAt")
    if requested_at is not None:
        return last_probe is None or last_probe < requested_at
    if not fresh_required:
        return False
    if cached.get("checkedFingerprint") != fingerprint:
        return True
    if cached.get("refreshFailed"):
        return last_probe is None or time() - last_probe >= _FAILED_REFRESH_RETRY_S
    return _stale(cached)


def prepare_dispatch(backend: str, *, inherited_model: str | None = None) -> dict | None:
    """派工使用过程中的目录更新：只在真实派工需要模型选择/权益证据时刷新。"""
    adapter = get_backend(backend)
    policy = executor_policy.read(backend)
    if policy.get("enabled") is False or policy.get("allowedModels") == []:
        return None
    configured = inherited_model or executor_policy.configured_models(policy)
    if configured and not adapter.catalog_policy.entitlements:
        return None
    return snapshot(backend, fresh_required=True)


def snapshot(
    backend: str,
    *,
    refresh: bool = False,
    fresh_required: bool = False,
    cache_only: bool = False,
) -> dict:
    key = _cache_key(backend)
    adapter = get_backend(backend)
    pool = account_pool(backend)
    if adapter.native_accounts_only and not pool:
        # 没有账号时目录完全由本地账号池决定：惰性返回，不触发任何上游探测。
        return {
            "backend": backend,
            "models": [],
            "unknownAccounts": 0,
            "source": adapter.display_name,
            "emptyVerified": False,
            "noAccounts": True,
            "diagnostics": [],
            "observedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
            "checkedFingerprint": _catalog_fingerprint(adapter, pool),
            "stale": False,
            "modelCompatibility": "no_accounts",
        }
    fingerprint = _catalog_fingerprint(adapter, pool)
    cached = _cache_read(key)
    if not cached and (cache_only or (not refresh and not fresh_required)):
        return {"backend": backend, "models": [], "stale": True, "needsProbe": True}
    requested_at = time() if refresh else None
    if not cache_only and _refresh_due(cached, fingerprint, fresh_required=fresh_required,
                                       requested_at=requested_at):
        with site_lock(data_dir() / "locks" / f"model-catalog-{backend}.lock", poll_s=0.1):
            pool = account_pool(backend)
            fingerprint = _catalog_fingerprint(adapter, pool)
            cached = _cache_read(key)
            if _refresh_due(cached, fingerprint, fresh_required=fresh_required,
                            requested_at=requested_at):
                current = read(backend)
                observed_at = time()
                checked = {"checkedFingerprint": fingerprint, "lastProbeAt": observed_at}
                if current["models"] or current["emptyVerified"] or current.get("noAccounts"):
                    cached = {**current, **checked, "savedAt": observed_at, "verifiedFingerprint": fingerprint}
                else:
                    stale_base = dict(cached) if cached else dict(current)
                    stale_base.pop("noAccounts", None)
                    stale_base["emptyVerified"] = False
                    cached = {
                        **stale_base,
                        **checked,
                        "refreshFailed": True,
                        "unknownAccounts": current["unknownAccounts"],
                        "diagnostics": current["diagnostics"],
                    }
                _cache_write(key, cached, observed_at)
    needs_probe = cached.get("checkedFingerprint") != fingerprint
    stale = _stale(cached) or needs_probe
    enabled = {str(entry["account"]) for entry in pool}
    models = []
    now = time()
    for row in cached.get("models") or ():
        row = dict(row)
        if isinstance(row.get("offers"), list):
            row["offers"] = [
                offer
                for offer in row["offers"]
                if isinstance(offer, dict)
                and (not offer.get("account") or str(offer["account"]) in enabled)
                and (offer.get("validUntil") is None or offer["validUntil"] > now)
            ]
            if "selectable" in row:
                if not row["offers"]:
                    continue
                row["selectable"] = any(offer.get("selectable") is True for offer in row["offers"])
            _model_capabilities(adapter, row)
        if cached.get("verifiedFingerprint") != fingerprint:
            row["selectable"] = False
        models.append(row)
    return {
        **cached,
        "models": models,
        "stale": stale,
        **({"needsProbe": True} if cache_only and needs_probe else {}),
        "modelCompatibility": (
            "site_default_unverified"
            if adapter.reply_only
            else "no_accounts"
            if cached.get("noAccounts") and not models
            else "unchecked"
            if needs_probe and cache_only
            else "degraded"
            if cached.get("refreshFailed")
            else "catalog_verified"
        ),
    }


def dispatch_models(
    backend: str, policy: dict, *, account: str | None = None, cache_only: bool = False,
) -> tuple[str, ...]:
    if policy.get("enabled") is False:
        return ()
    configured = executor_policy.configured_models(policy)
    if configured or policy.get("allowedModels") is not None:
        return configured
    adapter = get_backend(backend)
    if adapter.reply_only:
        return (adapter.default_model,)
    # 模型选择一律惰性读取目录；不会以 TTL/指纹变化为由自动探测。
    directory = snapshot(backend, cache_only=cache_only)
    candidates = []
    for row in directory["models"]:
        if row.get("selectable") is not True:
            continue
        offers = [
            offer for offer in row.get("offers", ())
            if offer.get("selectable") is True and (account is None or offer.get("account") == account)
        ]
        if offers or (account is None and not row.get("offers")):
            is_default = any(offer.get("isDefault") is True for offer in offers)
            candidates.append((not is_default, row["id"]))
    if candidates:
        candidates.sort(key=lambda candidate: candidate[0])
        return tuple(model for _, model in candidates)
    return (adapter.default_model,) if adapter.default_model else ()
