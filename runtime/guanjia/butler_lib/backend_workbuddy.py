"""WorkBuddy CLI adapter with independent CN and AI account pools."""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
from functools import partial
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from . import workbuddy_account, workbuddy_login, workbuddy_session
from .dispatch_contract import DispatchReceipt, ExecutionProfile, not_sent_refusal
from .backend_runtime import (Backend, CatalogPolicy, DRIVERS_DIR, NODE, NO_WINDOW, ProfileSpec,
                              ModelDiscovery, attach_facts, node_preload_args, redact)
from .install_paths import InstallPath, windows_product_path

_WB_CLI_REL = "resources/app.asar.unpacked/cli/bin/codebuddy"
WB_CLI = windows_product_path("GUANJIA_WB_CLI", "WorkBuddy", _WB_CLI_REL)
WB_AI_CLI = windows_product_path("GUANJIA_WB_AI_CLI", "WorkBuddy AI", _WB_CLI_REL)
WB_PRODUCT_CONFIG_SRC = os.environ.get("GUANJIA_WORKBUDDY_PRODUCT_CONFIG")
WB_AI_PRODUCT_CONFIG_SRC = os.environ.get("GUANJIA_WORKBUDDY_AI_PRODUCT_CONFIG")
_PERMISSION = "bypassPermissions"
_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")


def _credential_env() -> dict:
    overrides = {"ACC_PRODUCT_CONFIG_PATH", "ACC_PRODUCT_CONFIG_V2", "ACC_PRODUCT_CONFIG_V3",
                 "CODEBUDDY_AUTH_TOKEN", "CODEBUDDY_API_KEY", "CODEBUDDY_CODE_API_KEY",
                 "CODEBUDDY_BASE_URL", "CODEBUDDY_CUSTOM_HEADERS"}
    return {key: value for key, value in os.environ.items() if key.upper() not in overrides}


def _optional_live_models(region: str, pool: list) -> list:
    if os.environ.get("GUANJIA_DSH_WORKBUDDY_CATALOG") != "1":
        return []
    config_paths = [entry.get("configSrc") for entry in pool]
    request = {"region": region,
               "configPaths": config_paths}
    proc = subprocess.run([NODE.require(), str(DRIVERS_DIR / "workbuddy_models.mjs")],
                          input=json.dumps(request), capture_output=True, encoding="utf-8",
                          timeout=15, check=True, creationflags=NO_WINDOW)
    payload = json.loads(proc.stdout)
    entries = payload.get("entries") if isinstance(payload, dict) else None
    if not isinstance(entries, list) or len(entries) != len(pool) or not all(isinstance(row, dict) for row in entries):
        raise ValueError(f"WorkBuddy DSH 目录响应必须与 {len(pool)} 个账号一一对应")
    return entries


def _cached_catalog(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"WorkBuddy 账号配置 JSON 损坏：{path}（{exc}）") from exc
    if not isinstance(value, dict):
        raise ValueError(f"WorkBuddy 账号配置必须是 JSON 对象：{path}")
    for key in ("models", "agents"):
        if value.get(key) is not None and not isinstance(value[key], list):
            raise ValueError(f"WorkBuddy 账号配置的 {key} 必须是数组：{path}")
    return value


def _multiplier(value) -> float | None:
    if isinstance(value, bool):
        return None
    raw = str(value).strip()
    match = re.search(r"[x×]\s*(\d*\.?\d+)", raw, re.I)
    if not match and not re.fullmatch(r"\d*\.?\d+\s*[x×]?", raw, re.I):
        return None
    number = float(match[1] if match else raw.rstrip("xX×"))
    return number if math.isfinite(number) and number >= 0 else None


def _cli_models(document: dict) -> list:
    by_id = {}
    for row in document.get("models") or []:
        if not isinstance(row, dict):
            continue
        model = row.get("id")
        if (not isinstance(model, str) or not model or model in ("auto", "default-model")
                or row.get("disabled") is True
                or not all(type(row.get(key)) in (int, float) and row[key] > 0
                           for key in ("maxInputTokens", "maxOutputTokens"))):
            continue
        by_id[model] = row
    roster = next((agent["models"] for agent in document.get("agents") or []
                   if isinstance(agent, dict) and agent.get("name") == "cli"
                   and isinstance(agent.get("models"), list) and agent["models"]), by_id)
    return [by_id[model] for model in dict.fromkeys(model for model in roster if isinstance(model, str))
            if model in by_id]


def _promotions(document: dict) -> dict:
    by_model = {}
    for row in document.get("modelPromotions") or []:
        if not isinstance(row, dict) or row.get("enabled") is False:
            continue
        discount, schedule, ids = row.get("discount"), row.get("schedule"), row.get("modelIds")
        if not isinstance(discount, dict) or not isinstance(ids, list):
            continue
        rate = _multiplier(discount.get("discountedCredits"))
        mode = discount.get("displayMode")
        if rate is None or mode not in ("replace", "strikethrough"):
            continue
        if schedule is not None and not isinstance(schedule, dict):
            continue
        schedule = schedule or {}
        clock = {key: schedule[key] for key in ("timezone", "validFrom", "validUntil")
                 if isinstance(schedule.get(key), str)}
        if "daily" in schedule:
            daily = schedule["daily"]
            if not isinstance(daily, list):
                continue
            clock["daily"] = [{key: window[key] for key in ("start", "end")}
                              for window in daily if isinstance(window, dict)
                              and all(isinstance(window.get(key), str) for key in ("start", "end"))]
        promo = {"discount": {"multiplier": rate, "displayMode": mode}, "schedule": clock,
                 "priority": row["priority"] if type(row.get("priority")) in (int, float) else 0}
        for model in ids:
            if isinstance(model, str):
                by_model.setdefault(model, []).append(promo)
    return by_model


def _context_choices(model: dict) -> list[int]:
    window = model.get("contextWindow")
    sizes = window.get("supportedLengths") if isinstance(window, dict) else None
    maximum = model.get("maxInputTokens")
    if not isinstance(sizes, list) or type(maximum) not in (int, float):
        return []
    allowed = sorted({size for size in sizes if type(size) is int and 0 < size <= maximum})
    return allowed if len(allowed) > 1 else []


def _models(region: str, pool: list) -> tuple:
    with ThreadPoolExecutor(max_workers=8) as executor:
        fetched = list(executor.map(partial(workbuddy_account.model_catalog, region), pool))
    live = [data for data, _ in fetched]
    by_id = {}
    unknown = 0
    diagnostics = [{"account": entry["account"], **detail}
                   for entry, (_, issues) in zip(pool, fetched, strict=True) for detail in issues]
    entries = []
    if not all(live):
        try:
            entries = _optional_live_models(region, pool)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            detail = getattr(exc, "stderr", None) or str(exc)
            diagnostics.append({"scope": "catalog", "stage": "dsh", "reason": type(exc).__name__,
                                "detail": redact(detail)})
    for index, entry in enumerate(pool):
        result = entries[index] if entries else {}
        if result.get("status") == "catalog_unavailable":
            diagnostics.append({"account": entry["account"], "reason": "catalog_unavailable",
                                "detail": redact(result["error"])})
        config = entry.get("configSrc")
        models = _cli_models(live[index])
        verified = bool(models) or result.get("status") == "verified"
        native = bool(models)
        promotions = _promotions(live[index]) if native else {}
        if not models and verified:
            models = result.get("models") or []
        if not verified:
            unknown += 1
            # 目录证据只取账号自有隔离 configSrc，不混入宿主安装缓存。
            if not isinstance(config, str) or not config.strip():
                diagnostics.append({"account": entry["account"], "stage": "local_config",
                                    "reason": "E_MANAGED_ACCOUNT_CONFIG_REQUIRED",
                                    "detail": "configSrc 必须是非空路径字符串"})
                continue
            try:
                models = _cli_models(_cached_catalog(Path(config)))
            except (OSError, ValueError) as exc:
                diagnostics.append({"account": entry["account"], "stage": "local_config",
                                    "reason": type(exc).__name__, "path": str(config), "detail": redact(str(exc))})
                continue
        for model in models:
            if not isinstance(model, dict) or not isinstance(model.get("id"), str):
                continue
            model_id = model["id"]
            record = by_id.setdefault(model_id, {
                "id": model_id, "name": model.get("name") or model_id, "selectable": True, "offers": [],
            })
            record["offers"].append({
                "account": str(entry["account"]),
                "creditMultiplier": _multiplier(model.get("creditMultiplier" if verified and not native else "credits")),
                "reasoning": model.get("reasoning"),
                "efforts": _EFFORTS if model.get("reasoning") is not False else (),
                "inputTokenLimit": model.get("maxInputTokens"),
                **({"contextWindows": _context_choices(model)} if native else {}),
                "promotions": promotions.get(model_id) or model.get("promotions") or [],
                "evidence": "live" if verified else "local_config",
                "selectable": True,
            })
    return ModelDiscovery(list(by_id.values()), unknown, "WorkBuddy CLI 目录", diagnostics)


def _run(default_config: str | None, cli: InstallPath, prompt: str, cwd: Path, run_dir: Path,
         profile: ExecutionProfile, timeout_s: int | None, *, backend: str, region: str) -> DispatchReceipt:
    entry = profile["accountEntry"]
    if default_config and not entry.get("configSrc"):
        entry = {**entry, "configSrc": default_config}
        profile = {**profile, "accountEntry": entry}
    status = workbuddy_account.ensure(entry, region)
    if status["status"] != "ready":
        return attach_facts(_credential_refusal(status), requested_model=profile["model"])
    command = [NODE.require(), *node_preload_args(), cli.require()]
    env = dict(_credential_env(), CODEBUDDY_FORCE_LITE_WB_BUNDLE="1", CODEBUDDY_IS_SANDBOX="1",
               CODEBUDDY_CODE_DISABLE_BACKGROUND_TASKS="1")
    receipt = workbuddy_session.run(command, env, prompt, cwd, run_dir, profile, timeout_s)
    return workbuddy_session.confirm_session_status(receipt, backend, profile["account"])


def _credential_refusal(status: dict) -> dict:
    code = "E_BACKEND_TRANSIENT" if status["status"] == "unavailable" else "E_ACCOUNT_AUTH_REQUIRED"
    return not_sent_refusal(code, credentialStatus=status["status"], credentialDetails=status,
                            **{key: status[key] for key in ("stage", "error", "exception", "httpStatus") if key in status})


def _backend(name: str, region: str, account: str, config: str | None, cli: InstallPath) -> Backend:
    run = partial(_run, config, cli, backend=name, region=region)
    return Backend(run, partial(_models, region),
                   (config,) if config else (), None, _PERMISSION,
                   permission_options=(("full", "bypassPermissions · -y"), ("accept-edits", "acceptEdits")),
                   display_name="WorkBuddy AI" if region == "global" else "WorkBuddy 国内版",
                   aliases=(r"workbuddy[\s.·\-]*ai",) if region == "global" else (r"workbuddy",),
                   default_account=account,
                   account_defaults=(("configSrc", config),) if config else (), install_paths=(NODE, cli),
                   managed_run=run, managed_account_selection=True,
                   stall_seconds=120, native_accounts_only=True,
                   profile_spec=ProfileSpec(("workbuddy", "codebuddy"),
                                            ("product.json", "acc-product-config.json", "auth.json"),
                                            session_layout="workbuddy"),
                   quota=partial(workbuddy_account.quota, region),
                   browser_login=workbuddy_login.browser_login(region, cli),
                   catalog_policy=CatalogPolicy(cache_tag="cli-v7", offer_evidence="live"), can_set_context=True,
                   project_rule_files=("CODEBUDDY.md", "AGENTS.md"),
                   managed_efforts=_EFFORTS,
                   temp_dir_prefixes=("wb-attempt-",),
                   temp_log_prefixes=("workbuddy-cli",))


BACKENDS = {
    "workbuddy": _backend("workbuddy", "cn", "cn", WB_PRODUCT_CONFIG_SRC, WB_CLI),
    "workbuddy_ai": _backend("workbuddy_ai", "global", "ai", WB_AI_PRODUCT_CONFIG_SRC, WB_AI_CLI),
}
