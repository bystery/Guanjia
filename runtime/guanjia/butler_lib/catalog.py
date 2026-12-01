# -*- coding: utf-8 -*-
"""Model catalog cache and global default model selection backed by SQLite."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from time import time

from . import db, executor_policy
from .backends import account_pool, get_backend
from .backend_runtime import ModelDiscovery


def read_selection() -> dict:
    try:
        value = db.get_kv("catalog.selection")
        if (
            isinstance(value, dict)
            and isinstance(value.get("backend"), str)
            and isinstance(value.get("model"), str)
            and value["model"].strip()
        ):
            model, effort = get_backend(value["backend"]).parse_model(value["model"])
            return {"backend": value["backend"], "model": model, **({"effort": effort} if effort else {})}
    except (OSError, ValueError, KeyError):
        pass
    return {}


def read(backend: str) -> dict:
    adapter = get_backend(backend)
    pool = account_pool(backend)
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
    try:
        value = json.loads(row["payload_json"])
        return value if isinstance(value, dict) and isinstance(value.get("models"), list) else {}
    except ValueError:
        return {}


def _cache_write(cache_key: str, payload: dict) -> None:
    saved_at = payload.get("savedAt")
    stamp = float(saved_at) if isinstance(saved_at, (int, float)) else time()
    encoded = json.dumps(payload, ensure_ascii=False)
    with db.transaction() as conn:
        conn.execute(
            """INSERT INTO model_catalogs (cache_key, payload_json, saved_at) VALUES (?, ?, ?)
               ON CONFLICT(cache_key) DO UPDATE SET payload_json = excluded.payload_json,
                                                    saved_at = excluded.saved_at""",
            (cache_key, encoded, stamp),
        )


def _stale(value: dict) -> bool:
    saved_at = value.get("savedAt")
    return (
        value.get("refreshFailed") is True
        or not isinstance(saved_at, (int, float))
        or time() - saved_at >= 900
    )


def _catalog_fingerprint(adapter, pool: list) -> str:
    runtime = adapter.runtime_fingerprint()
    revision = adapter.catalog_policy.account_revision
    if revision is None:
        return runtime
    ordered = sorted(pool, key=lambda entry: entry["account"])
    observed = [
        (entry["account"], entry.get("nativeProfile"), entry.get("identityDigest"), revision(entry))
        for entry in ordered
    ]
    return hashlib.sha256(json.dumps([runtime, observed]).encode()).hexdigest()


def account_model_offers(backend: str, model: str) -> dict[str, dict]:
    adapter = get_backend(backend)
    evidence = adapter.catalog_policy.offer_evidence
    if not evidence:
        return {}
    cached = _cache_read(_cache_key(backend))
    try:
        pool = account_pool(backend) if adapter.catalog_policy.account_revision else []
    except (OSError, ValueError):
        return {}
    if _stale(cached) or cached.get("verifiedFingerprint") != _catalog_fingerprint(adapter, pool):
        return {}
    matching: dict[str, list[dict]] = {}
    now = time()
    for row in cached["models"]:
        if not isinstance(row, dict) or row.get("id") != model or not isinstance(row.get("offers"), list):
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


def cached_model_multiplier(backend: str, model: str) -> float | None:
    cached = _cache_read(_cache_key(backend))
    for row in cached.get("models") or []:
        if not isinstance(row, dict) or row.get("id") != model:
            continue
        for offer in row.get("offers") or []:
            if isinstance(offer, dict) and type(offer.get("creditMultiplier")) in (int, float):
                return offer["creditMultiplier"]
    return None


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
    fingerprint = _catalog_fingerprint(adapter, pool)
    cached = _cache_read(key)
    needs_probe = not cached or cached.get("checkedFingerprint") != fingerprint
    stale = _stale(cached) or needs_probe
    if cache_only and not cached:
        return {"backend": backend, "models": [], "stale": True, "needsProbe": True}
    if not cache_only and (needs_probe or refresh or (fresh_required and stale)):
        latest = _cache_read(key)
        if latest and not refresh and not _stale(latest) and latest.get("checkedFingerprint") == fingerprint:
            cached, stale = latest, False
        else:
            current = {**read(backend), "checkedFingerprint": fingerprint}
            if current.get("models") or current.get("emptyVerified"):
                cached = {**current, "savedAt": time(), "verifiedFingerprint": fingerprint}
                _cache_write(key, cached)
                stale = False
            else:
                if latest:
                    cached = {
                        **latest,
                        "refreshFailed": True,
                        "checkedFingerprint": fingerprint,
                        "diagnostics": current.get("diagnostics", []),
                    }
                    _cache_write(key, cached)
                if not latest or fresh_required:
                    return {**current, "stale": True, "refreshFailed": True, "modelCompatibility": "degraded"}
                stale = True
    enabled = {str(entry["account"]) for entry in pool}
    models = []
    now = time()
    for row in cached["models"]:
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
        if cached.get("verifiedFingerprint") != fingerprint and not cached.get("refreshFailed"):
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
    directory = snapshot(backend, cache_only=cache_only, fresh_required=not cache_only)
    selected = read_selection()
    selected_model = (
        selected.get("model", "").casefold()
        if selected.get("backend") == backend and isinstance(selected.get("model"), str)
        else None
    )
    candidates = []
    for row in directory["models"]:
        if row.get("selectable") is not True:
            continue
        offers = [
            offer for offer in row.get("offers", ())
            if offer.get("selectable") is True and (account is None or offer.get("account") == account)
        ]
        if offers or (account is None and not row.get("offers")):
            is_selected = selected_model is not None and row["id"].casefold() == selected_model
            is_default = any(offer.get("isDefault") is True for offer in offers)
            candidates.append((is_selected, is_default, row["id"]))
    if candidates:
        candidates.sort(key=lambda candidate: (not candidate[0], not candidate[1]))
        return tuple(model for _, _, model in candidates)
    return (adapter.default_model,) if adapter.default_model else ()


def save_selection(backend: str, model: str) -> dict:
    canonical, _ = get_backend(backend).parse_model(model)
    if executor_policy.denies(executor_policy.read(backend), canonical):
        raise ValueError("该执行者或模型已被禁用")
    current = snapshot(backend, fresh_required=True)
    for row in current["models"]:
        if row["id"] == canonical and row.get("selectable") is not False:
            selection = set_selection(backend, model)
            return {**current, "selection": selection}
    raise ValueError("模型不在当前目录中、当前不可选")


def set_selection(backend: str, model: str | None) -> dict:
    if model:
        selection = {"backend": backend, "model": model}
        db.set_kv("catalog.selection", selection)
        return selection
    current = read_selection()
    if current.get("backend") == backend:
        db.set_kv("catalog.selection", {})
        return {}
    return current
