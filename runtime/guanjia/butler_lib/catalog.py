"""本机模型目录及管家全局默认选择。"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from time import time

from . import accounts, executor_policy, recipes
from .backends import get_backend
from .backend_runtime import ModelDiscovery
from .storage import file_lock, write_json


def selection_path() -> Path:
    return accounts.data_dir() / "model-selection.json"


def read_selection() -> dict:
    try:
        value = json.loads(selection_path().read_text(encoding="utf-8"))
        if (isinstance(value, dict) and isinstance(value.get("backend"), str)
                and isinstance(value.get("model"), str) and value["model"].strip()):
            model, effort = get_backend(value["backend"]).parse_model(value["model"])
            return {"backend": value["backend"], "model": model, **({"effort": effort} if effort else {})}
    except (OSError, ValueError, KeyError):
        pass
    return {}


def read(backend: str) -> dict:
    adapter = get_backend(backend)
    pool = recipes.account_pool(backend)
    result = adapter.discover(pool)
    rows, unknown, source = result[:3]
    diagnostics = result.diagnostics if isinstance(result, ModelDiscovery) else []
    for row in rows:
        _model_capabilities(adapter, row)
    return {"backend": backend, "models": rows, "unknownAccounts": unknown, "source": source,
            "emptyVerified": not rows and not unknown and bool(pool),
            "diagnostics": diagnostics,
            "observedAt": datetime.now().astimezone().isoformat(timespec="seconds")}


def _model_capabilities(adapter, row: dict) -> None:
    offers = [offer for offer in row.get("offers", []) if offer.get("selectable") is not False]
    observed_efforts = list(dict.fromkeys(level for offer in offers
                                          for level in offer.get("efforts", ())
                                          if isinstance(level, str) and level))
    row["efforts"] = (observed_efforts if adapter.reply_only else
                      [level for level in adapter.managed_efforts if level in observed_efforts])
    if adapter.can_set_context:
        row["contextWindows"] = sorted({size for offer in offers for size in offer.get("contextWindows", ())
                                       if type(size) is int and size > 0})
    for key in ("contextWindow", "inputTokenLimit"):
        values = sorted({offer[key] for offer in offers if type(offer.get(key)) is int and offer[key] > 0})
        if values:
            row[key] = values[0] if len(values) == 1 else values
        else:
            row.pop(key, None)


def _cache_read(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) and isinstance(value.get("models"), list) else {}
    except (OSError, ValueError):
        return {}


def _stale(value: dict) -> bool:
    saved_at = value.get("savedAt")
    return (value.get("refreshFailed") is True or not isinstance(saved_at, (int, float))
            or time() - saved_at >= 900)


def _cache_path(backend: str) -> Path:
    name = backend.removesuffix("_cli")
    tag = get_backend(backend).catalog_policy.cache_tag
    return accounts.data_dir() / "model-catalog" / f"{name}-{tag}.json"


def _catalog_fingerprint(adapter, pool: list) -> str:
    runtime = adapter.runtime_fingerprint()
    revision = adapter.catalog_policy.account_revision
    if revision is None:
        return runtime
    ordered = sorted(pool, key=lambda entry: entry["account"])
    observed = [(entry["account"], entry.get("nativeProfile"), entry.get("identityDigest"),
                 revision(entry)) for entry in ordered]
    return hashlib.sha256(json.dumps([runtime, observed]).encode()).hexdigest()


def account_model_offers(backend: str, model: str) -> dict[str, dict]:
    """Use only a fresh, account-bound catalogue to make a dispatch decision."""
    adapter = get_backend(backend)
    evidence = adapter.catalog_policy.offer_evidence
    if not evidence:
        return {}
    cached = _cache_read(_cache_path(backend))
    try:
        pool = recipes.account_pool(backend) if adapter.catalog_policy.account_revision else []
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
            if not isinstance(offer, dict) or offer.get("evidence") != evidence or not isinstance(offer.get("account"), str):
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


def snapshot(backend: str, *, refresh: bool = False, fresh_required: bool = False,
             cache_only: bool = False) -> dict:
    path = _cache_path(backend)
    adapter = get_backend(backend)
    pool = recipes.account_pool(backend)
    fingerprint = _catalog_fingerprint(adapter, pool)
    cached = _cache_read(path)
    needs_probe = not cached or cached.get("checkedFingerprint") != fingerprint
    stale = _stale(cached) or needs_probe
    if cache_only and not cached:
        return {"backend": backend, "models": [], "stale": True, "needsProbe": True}
    if not cache_only and (needs_probe or refresh or (fresh_required and stale)):
        with file_lock(path.with_suffix(".lock")):
            latest = _cache_read(path)
            if latest and not refresh and not _stale(latest) and latest.get("checkedFingerprint") == fingerprint:
                cached, stale = latest, False
            else:
                current = {**read(backend), "checkedFingerprint": fingerprint}
                if current.get("models") or current.get("emptyVerified"):
                    cached = {**current, "savedAt": time(), "verifiedFingerprint": fingerprint}
                    write_json(path, cached)
                    stale = False
                else:
                    if latest:
                        cached = {**latest, "refreshFailed": True, "checkedFingerprint": fingerprint,
                                  "diagnostics": current.get("diagnostics", [])}
                        write_json(path, cached)
                    if not latest or fresh_required:
                        return {**current, "stale": True, "refreshFailed": True, "modelCompatibility": "degraded"}
                    stale = True
    enabled = {str(entry["account"]) for entry in pool}
    try:
        ledger = accounts.load_ledger()
    except accounts.AccountLedgerInvalid:
        ledger = None
    models = []
    for row in cached["models"]:
        if isinstance(row.get("offers"), list):
            row["offers"] = [offer for offer in row["offers"] if isinstance(offer, dict)
                             and (not offer.get("account") or str(offer["account"]) in enabled)
                             and (offer.get("validUntil") is None or offer["validUntil"] > time())]
            if "selectable" in row:
                if not row["offers"]:
                    continue
                row["selectable"] = any(offer.get("selectable") is True for offer in row["offers"])
            _model_capabilities(adapter, row)
        if cached.get("verifiedFingerprint") != fingerprint:
            row["selectable"] = False
        scope = accounts.quota_scope(row["id"], pool)
        if ledger is not None:
            row["coolingUntil"] = accounts.format_time(accounts.pool_cooling_until(ledger, backend, scope, pool))
            row["retryAt"] = accounts.exhausted_retry_at(ledger, backend, scope, pool)
        models.append(row)
    return {**cached, "models": models, "stale": stale,
            **({"needsProbe": True} if cache_only and needs_probe else {}),
            "modelCompatibility": ("site_default_unverified" if adapter.reply_only else
                                   "unchecked" if needs_probe and cache_only else
                                   "degraded" if cached.get("refreshFailed") else "catalog_verified"),
            **({"quotaLedgerError": "E_ACCOUNT_LEDGER_INVALID"} if ledger is None else {})}


def save_selection(backend: str, model: str) -> dict:
    canonical, _ = get_backend(backend).parse_model(model)
    if executor_policy.denies(executor_policy.read(backend), canonical):
        raise ValueError("该执行者或模型已被禁用")
    current = snapshot(backend, fresh_required=True)
    for row in current["models"]:
        if row["id"] == canonical and row.get("selectable") is not False and not row.get("coolingUntil"):
            selection = set_selection(backend, model)
            return {**current, "selection": selection}
    raise ValueError("模型不在当前目录中、当前不可选，或处于额度冷却")


def set_selection(backend: str, model: str | None) -> dict:
    path = selection_path()
    with file_lock(path.with_suffix(".lock")):
        if model:
            selection = {"backend": backend, "model": model}
            write_json(path, selection)
            return selection
        if read_selection().get("backend") == backend:
            write_json(path, {})
        return read_selection()
