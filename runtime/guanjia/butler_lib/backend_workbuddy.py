"""WorkBuddy CLI adapter with independent CN and AI account pools."""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from functools import partial
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from . import workbuddy_account, workbuddy_context, workbuddy_login, workbuddy_session
from .dispatch_contract import NOT_SENT, QUOTA_EXHAUSTED, not_sent_refusal
from .dispatch_contract import DispatchReceipt, ExecutionProfile, model_config_fact
from .backend_runtime import (Backend, CatalogPolicy, DRIVERS_DIR, NODE, NO_WINDOW, ROOT, redact,
                              attach_facts, cmdline_transport_error,
                              merge_attachments, timeout_logs, timeout_receipt, write_io_logs)
from .install_paths import InstallPath, windows_product_path

# 优先内置 Node 与显式配置，避免隐式依赖宿主安装的 Node 版本。
_BUNDLED_NODE = ROOT.parent / "node" / ("node.exe" if os.name == "nt" else "node")
WB_NODE = InstallPath("GUANJIA_WB_NODE",
                      os.environ.get("GUANJIA_BUNDLED_NODE")
                      or (str(_BUNDLED_NODE) if _BUNDLED_NODE.is_file() else NODE.default),
                      commands=("node",))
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


def dispatch_workbuddy_cli(prompt: str, cwd: Path, config_dir: Path, model: str,
                           timeout_s: int | None = None, product_config_src: str | None = None,
                           cli: InstallPath = WB_CLI, *, access: str = "accept-edits",
                           effort: str = "product_default", context_window: int | None = None,
                           attachments=None) -> dict:
    """单次真实发送（CLI env/参数/解析按既有调用语义，未改行为）。
    product_config_src：.cn 默认；workbuddy_ai 传 .ai gateway 配置（分 account/endpoint）。
    timeout_s=None 完成驱动：CLI 进程退出即完成事件，不设任务截止。"""
    if not product_config_src or not Path(product_config_src).is_file():
        return not_sent_refusal("E_ACCOUNT_AUTH_REQUIRED",
                                error="WorkBuddy 缺少隔离账号 configSrc，拒绝派工（不读取本机凭据/配置）")
    prompt, attachment_error = merge_attachments(prompt, attachments)
    if attachment_error:
        return attachment_error
    cwd = Path(cwd)
    config_dir = Path(config_dir)
    config_dir.mkdir(parents=True, exist_ok=True)
    copied_config = config_dir / "acc-product-config.json"
    if context_window is not None and not workbuddy_context.supported(cli.value()):
        return not_sent_refusal("E_CONTEXT_WINDOW_UNSUPPORTED")
    env = {
        "CODEBUDDY_FORCE_LITE_WB_BUNDLE": "1",
        "CODEBUDDY_IS_SANDBOX": "1",
    }
    copied_config.write_bytes(Path(product_config_src).read_bytes())
    env.update(CODEBUDDY_CONFIG_DIR=str(config_dir), ACC_PRODUCT_CONFIG_PATH=str(copied_config))
    full_env = _credential_env()
    full_env.update(env)

    node = WB_NODE.value()
    mode, permission_args = workbuddy_session.permission_arguments(access)
    args = [node if Path(node).is_file() else NODE.require(), cli.require(),
            "-p", prompt, *permission_args, "--output-format", "json", "--model", model]
    if effort != "product_default":
        args.extend(("--effort", effort))
    args.extend(workbuddy_context.arguments(context_window))
    if error := cmdline_transport_error(args):
        return error
    t0 = time.time()
    started = time.monotonic()
    log_base = config_dir / "workbuddy-cli"
    try:
        proc = subprocess.run(args, cwd=str(cwd), env=full_env, capture_output=True, creationflags=NO_WINDOW,
                              timeout=timeout_s, shell=False)
        code, out, err = proc.returncode, proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace")
    except subprocess.TimeoutExpired as exc:
        return attach_facts({**timeout_receipt(started, timeout_s), **timeout_logs(log_base, exc)},
                            requested_model=model)
    finally:
        copied_config.unlink(missing_ok=True)
    elapsed = int((time.time() - t0) * 1000)

    parsed = _parse_result(out, err, code, requested_model=model)
    parsed["elapsed_ms"] = elapsed
    parsed["exit_code"] = code
    parsed["stderr_tail"] = redact(err[-800:]) or None
    parsed.update(write_io_logs(log_base, out, err))
    parsed["argv_flags"] = {"permissionMode": mode, "autoApprove": access == "full",
                            "model": model, "reusedConversation": False}
    if context_window is not None:
        parsed["requestedContextWindow"] = context_window
    if parsed.get("accepted") and product_config_src and not parsed.get("native_session_id"):
        parsed["native_session_id"] = _latest_session_id(config_dir, t0)
    return parsed


def _load_events(stdout: str):
    """WB 两区 CLI 的 -p --output-format json 实测输出是单个 JSON 数组；
    WB AI（gateway 形态）可能逐行输出 NDJSON 事件流。两种都收，都失败才报
    parse 错误（只认单文档会把 AI 路线的 NDJSON 整体误判为解析失败）。"""
    text = (stdout or "").strip()
    if not text:
        return "no result event; stdout empty"
    try:
        events = json.loads(text)
    except ValueError:
        rows = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError as exc:
                return f"json parse: {exc}"
        events = rows
    return events if isinstance(events, list) else [events]


def _message_text(event) -> str:
    """assistant 消息正文：实测形态 content 是块数组 [{type:"output_text",text}]；
    也兼容纯字符串。块数组须逐块取 text，直接当字符串会丢失正文。"""
    content = (event or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(block["text"] for block in content
                         if isinstance(block, dict) and block.get("type") in ("text", "output_text")
                         and isinstance(block.get("text"), str))
    return ""


def _parse_result(stdout: str, stderr: str, code: int, *, requested_model: str | None = None) -> dict:
    events = _load_events(stdout)
    if isinstance(events, str):
        if events.startswith("json parse"):
            events = f"{events}; stderr_tail={redact((stderr or '')[-500:])}"
        return {"accepted": False, "error": events,
                "replySource": "none", "replyComplete": False, "partialReply": False, "streamChars": 0,
                "facts": {"execution": {"status": "unknown", "detail": f"原生输出无法解析，终态未确认：{events}"},
                          "config": model_config_fact(requested_model, None)}}
    result_ev = next((e for e in events if isinstance(e, dict) and e.get("type") == "result"), None)
    msg_ev = next((e for e in events if isinstance(e, dict) and e.get("type") == "message"
                   and e.get("role") == "assistant"), None)
    tool_used = any(workbuddy_session.tool_event(event) for event in events if isinstance(event, dict))
    if result_ev:
        business = workbuddy_session.terminal_business_fields(
            result_ev, work_started=tool_used or bool(_message_text(msg_ev)))
        if business:
            return {**business, "hasSideEffect": tool_used,
                    "native_session_id": result_ev.get("session_id")}
    if code == 0 and result_ev and result_ev.get("subtype") == "success" and not result_ev.get("is_error"):
        raw_reply = result_ev.get("result")
        from_result = isinstance(raw_reply, str) and bool(raw_reply.strip())
        reply = raw_reply if from_result else _message_text(msg_ev)
        usage = result_ev.get("usage") or {}
        usage = dict(usage)
        usage["cost_usd"] = result_ev.get("total_cost_usd", "unknown")
        usage["credits"] = result_ev.get("credits", "unknown")
        readback = result_ev.get("model") or (msg_ev or {}).get("model")
        return {"accepted": True,
                "reply": redact(reply),
                "replySource": "result" if from_result else "stream",
                "replyComplete": from_result,
                "partialReply": not from_result,
                "streamChars": 0 if from_result else len(reply),
                "usage": usage,
                "native_session_id": result_ev.get("session_id"),
                "is_error": result_ev.get("is_error"),
                "duration_ms_result": result_ev.get("duration_ms"),
                "effectiveConfig": {"modelId": readback},
                "facts": {"execution": {"status": "completed",
                                        "detail": "退出码 0 且原生 result.subtype=success，完整回复已接收"},
                          "config": model_config_fact(requested_model, readback)}}
    if result_ev and result_ev.get("subtype"):
        receipt = {"accepted": False,
                   "native_session_id": result_ev.get("session_id") or None,
                   "usage": result_ev.get("usage") or {},
                   "replySource": "none", "replyComplete": False, "partialReply": False, "streamChars": 0,
                   "error": f"subtype={result_ev.get('subtype')}: {redact(result_ev.get('error') or result_ev.get('message') or '(no detail)')}"}
        execution = {"status": "failed",
                     "detail": f"原生失败终态 subtype={result_ev.get('subtype')}"}
        provider_error = result_ev.get("error")
        event = {**result_ev, **provider_error} if isinstance(provider_error, dict) else result_ev
        quota_code = event.get("error_code") or event.get("code")
        if (msg_ev is None and event.get("requestAccepted") is False
                and quota_code in ("E_QUOTA_EXHAUSTED", "quota_exhausted", "insufficient_quota")):
            receipt.update(dispatchState=NOT_SENT, error_code=QUOTA_EXHAUSTED,
                           retryAt=event.get("retryAt"),
                           retryAfterSeconds=event.get("retryAfterSeconds"))
            execution = {"status": "not_sent", "detail": "提供方明确拒绝请求（额度），本轮未发送"}
        receipt["facts"] = {"execution": execution,
                            "config": model_config_fact(requested_model, None)}
        return receipt
    if result_ev:
  # result 事件在案但缺 subtype：真实执行已完成或已中止，只是形态与
  # 预期不同。按未知处理并保留 session_id/usage 身份证据，避免误判为
  # 无终态事件而丢失定位线索。
        return {"accepted": False,
                "native_session_id": result_ev.get("session_id") or None,
                "usage": result_ev.get("usage") or {},
                "replySource": "none", "replyComplete": False, "partialReply": False, "streamChars": 0,
                "error": ("result event without subtype: "
                          + redact(json.dumps(result_ev, ensure_ascii=False)[:300])),
                "facts": {"execution": {"status": "unknown",
                                        "detail": "result 事件在案但缺 subtype，原生终态未确认"},
                          "config": model_config_fact(requested_model, None)}}
    return {"accepted": False, "error": f"no result event; stdout_head={redact(stdout[:300])}",
            "replySource": "none", "replyComplete": False, "partialReply": False, "streamChars": 0,
            "facts": {"execution": {"status": "unknown",
                                    "detail": "无 result 终态事件，执行终态未确认（不视为失败）"},
                      "config": model_config_fact(requested_model, None)}}


def _latest_session_id(config_dir: Path, since_epoch: float) -> str | None:
    """从 owned CONFIG_DIR projects/<slug>/<id>.jsonl 读回 native 会话身份（防止误取旧会话：mtime 必须 ≥ 派工起点）。"""
    base = Path(config_dir) / "projects"
    if not base.is_dir():
        return None
    best = None
    for d in base.iterdir():
        if not d.is_dir():
            continue
        for f in d.glob("*.jsonl"):
            st = f.stat()
            if st.st_mtime < since_epoch - 2:
                continue
            if not best or st.st_mtime > best[0]:
                best = (st.st_mtime, f.stem)
    return best[1] if best else None


def _optional_live_models(region: str, pool: list) -> list:
    if os.environ.get("GUANJIA_DSH_WORKBUDDY_CATALOG") != "1":
        return []
    config_paths = [entry.get("configSrc") for entry in pool]
    request = {"region": region,
               "configPaths": config_paths}
    try:
        proc = subprocess.run([NODE.require(), str(DRIVERS_DIR / "workbuddy_models.mjs")],
                              input=json.dumps(request), capture_output=True, encoding="utf-8",
                              timeout=15, check=True, creationflags=NO_WINDOW)
        return json.loads(proc.stdout).get("entries") or []
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


def _cached_catalog(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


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


def _models(region: str, pool: list, *, cli: InstallPath | None = None) -> tuple:
    editable_context = cli is not None and workbuddy_context.supported(cli.value())
    with ThreadPoolExecutor(max_workers=8) as executor:
        live = list(executor.map(partial(workbuddy_account.model_catalog, region), pool))
    entries = _optional_live_models(region, pool) if not all(live) else []
    by_id = {}
    unknown = 0
    for index, entry in enumerate(pool):
        result = entries[index] if index < len(entries) else {}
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
            models = _cli_models(_cached_catalog(Path(config))) if config else []
        for model in models:
            if not isinstance(model, dict) or not isinstance(model.get("id"), str):
                continue
            model_id = model["id"]
            record = by_id.setdefault(model_id, {"id": model_id, "name": model.get("name") or model_id,
                                                "offers": []})
            if models:
                record["offers"].append({"account": str(entry["account"]),
                                         "creditMultiplier": _multiplier(model.get(
                                             "creditMultiplier" if verified and not native else "credits")),
                                         "reasoning": model.get("reasoning"),
                                         "efforts": _EFFORTS if model.get("reasoning") is not False else (),
                                         "inputTokenLimit": model.get("maxInputTokens"),
                                         **({"contextWindows": workbuddy_context.choices(model)}
                                            if editable_context and native else {}),
                                         "promotions": promotions.get(model_id) or model.get("promotions") or [],
                                         "evidence": "live" if verified else "local_config"})
    return list(by_id.values()), unknown, "WorkBuddy CLI 目录"


def _run(default_config: str | None, cli: InstallPath, prompt: str, cwd: Path, run_dir: Path,
         profile: ExecutionProfile, timeout_s: int | None, *, backend: str, region: str,
         attachments=None) -> DispatchReceipt:
    config = profile["accountEntry"].get("configSrc") or default_config
    entry = {**profile["accountEntry"], "configSrc": config}
    status = workbuddy_account.ensure(entry, region)
    if status["status"] != "ready":
        return attach_facts(not_sent_refusal("E_ACCOUNT_AUTH_REQUIRED", credentialStatus=status),
                            requested_model=profile["model"])
    if denial := _context_denial(cli, region, profile, entry):
        return attach_facts(denial, requested_model=profile["model"])
    config_dir = Path(tempfile.mkdtemp(prefix="wb-attempt-", dir=run_dir))
    receipt = attach_facts(dispatch_workbuddy_cli(prompt, cwd, config_dir, model=profile["model"],
                                                  timeout_s=timeout_s, product_config_src=config, cli=cli,
                                                  access=profile.get("access", "accept-edits"),
                                                  effort=profile.get("effort", "product_default"),
                                                  context_window=profile.get("contextWindow"),
                                                  attachments=attachments),
                           requested_model=profile["model"])
    receipt = workbuddy_session.confirm_session_status(receipt, backend, profile["account"])
    if receipt.get("accepted") is True:
      # 正常完成即弃本轮临时 config home；异常样本留给 runs_gc 的 2 小时窗排障。
        try:
            shutil.rmtree(config_dir)
        except OSError:
            pass  # 占用/权限失败由 runs_gc 临时层兜底回收
    return receipt


def _context_denial(cli: InstallPath, region: str, profile: dict, entry: dict) -> dict | None:
    size = profile.get("contextWindow")
    if size is None:
        return None
    if not workbuddy_context.supported(cli.value()):
        error = "E_CONTEXT_WINDOW_UNSUPPORTED"
    else:
        catalog = workbuddy_account.model_catalog(region, entry)
        # 目录未核实（单次网络波动）时不得据此无端拒发，交由 CLI 运行时校验。
        if not workbuddy_account.catalog_verified(region, entry):
            return None
        models = _cli_models(catalog)
        model = next((row for row in models if row["id"] == profile["model"]), {})
        if size in workbuddy_context.choices(model):
            return None
        error = "E_ACCOUNT_MODEL_UNAVAILABLE"
    return not_sent_refusal(error,
                            error="WorkBuddy 未确认该账号和模型支持所选上下文档位")


def _managed_run(config: str | None, cli: InstallPath, prompt: str, cwd: Path, run_dir: Path,
                 profile: ExecutionProfile, timeout_s: int | None, *, backend: str, region: str,
                 attachments=None) -> DispatchReceipt:
    prompt, attachment_error = merge_attachments(prompt, attachments)
    if attachment_error:
        return attach_facts(attachment_error, requested_model=profile["model"])
    if config and not profile["accountEntry"].get("configSrc"):
        profile = {**profile, "accountEntry": {**profile["accountEntry"], "configSrc": config}}
    status = workbuddy_account.ensure(profile["accountEntry"], region)
    if status["status"] != "ready":
        return attach_facts(not_sent_refusal("E_ACCOUNT_AUTH_REQUIRED", credentialStatus=status),
                            requested_model=profile["model"])
    if denial := _context_denial(cli, region, profile, profile["accountEntry"]):
        return attach_facts(denial, requested_model=profile["model"])
    node = WB_NODE.value()
    command = [node if Path(node).is_file() else NODE.require(), cli.require()]
    env = dict(_credential_env(), CODEBUDDY_FORCE_LITE_WB_BUNDLE="1", CODEBUDDY_IS_SANDBOX="1",
               CODEBUDDY_CODE_DISABLE_BACKGROUND_TASKS="1")
    receipt = workbuddy_session.run(command, env, prompt, cwd, run_dir, profile, timeout_s)
    return workbuddy_session.confirm_session_status(receipt, backend, profile["account"])


def _backend(name: str, region: str, account: str, config: str | None, cli: InstallPath, order: int) -> Backend:
    return Backend(partial(_run, config, cli, backend=name, region=region), partial(_models, region, cli=cli),
                   (config,) if config else (), None, _PERMISSION,
                   permission_options=(("full", "bypassPermissions · -y"), ("accept-edits", "acceptEdits")),
                   display_name="WorkBuddy AI" if region == "global" else "WorkBuddy 国内版",
                   aliases=(r"workbuddy[\s.·\-]*ai",) if region == "global" else (r"workbuddy",),
                   automatic_order=order, default_account=account,
                   account_defaults=(("configSrc", config),) if config else (), install_paths=(NODE, cli),
                   managed_run=partial(_managed_run, config, cli, backend=name, region=region), managed_account_selection=True,
                   steer_supported=True,  # stream-json 双向 stdin：轮次中可注入 user 消息纠偏
                   stall_seconds=120, native_accounts_only=True,
                   quota=partial(workbuddy_account.quota, region),
                   browser_login=workbuddy_login.browser_login(region, cli),
                   catalog_policy=CatalogPolicy(cache_tag="cli-v5", offer_evidence="live"), can_set_context=True,
                   project_rule_files=("CODEBUDDY.md", "AGENTS.md"),
                   managed_efforts=_EFFORTS,
                   temp_dir_prefixes=("wb-attempt-",),
                   temp_log_prefixes=("workbuddy-cli",))


BACKENDS = {
    "workbuddy": _backend("workbuddy", "cn", "cn", WB_PRODUCT_CONFIG_SRC, WB_CLI, 10),
    "workbuddy_ai": _backend("workbuddy_ai", "global", "ai", WB_AI_PRODUCT_CONFIG_SRC, WB_AI_CLI, 20),
}
