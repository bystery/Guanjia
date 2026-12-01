# -*- coding: utf-8 -*-
"""Run a submitted order in a detached process with watchdog & queue failover."""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from pathlib import Path

from butler_lib.executor_contract import (
    ALL_CATEGORIES,
    CATEGORY_ACCOUNT_UNAVAILABLE,
    CATEGORY_MODEL_UNAVAILABLE,
    CATEGORY_OK,
    CATEGORY_RATE_LIMITED,
    CATEGORY_TASK_FAILED,
)
from .storage import read_native_reply
from . import accounts, catalog, dispatch_queue, executor_policy, session_access
from .backends import REGISTRY, account_pool, run_order
from butler_lib.runner_common import claim_terminal

WATCH_INTERVAL_S = 30
DEFAULT_MAX_RUNTIME_S = 21600
DEFAULT_IDLE_TIMEOUT_S = 900
MAX_RUNTIME_ENV = "GUANJIA_RUN_MAX_RUNTIME_S"
IDLE_TIMEOUT_ENV = "GUANJIA_RUN_IDLE_TIMEOUT_S"
IDLE_ERROR_CODE = "E_RUNNER_IDLE_TIMEOUT"
MAX_ERROR_CODE = "E_RUNNER_TIMEOUT"
ACTIVITY_FILES = ("native-frame.json", "native-io.log")

_TIMEOUT_ERRORS = {
    "idle": (
        IDLE_ERROR_CODE,
        "执行进程被本地看门狗收尾，非执行者失败；已有产物可验收"
        "（空闲超时，勿整单重派，可继续查询同一 runId）",
    ),
    "max": (
        MAX_ERROR_CODE,
        "执行进程被本地看门狗收尾，非执行者失败；已有产物可验收"
        "（超出绝对运行上限，勿整单重派，可继续查询同一 runId）",
    ),
}

_POLL_INTERVAL_S = 2.0
_CONTINUE_ERROR_CODE = "E_CONTINUE_ACCOUNT_UNAVAILABLE"
_CONTINUE_ERROR = "原续聊账号当前不可用（冷却/跳过中），请新开非续聊任务由队列重新分配"
_CANCEL_ERROR = "任务在派工队列等待期间被取消，未发送任何执行者"

def _env_seconds(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, ""))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def decide_timeout(
    now: float,
    started: float,
    last_activity: float | None,
    idle_s: int,
    max_s: int,
) -> str | None:
    if now - started >= max_s:
        return "max"
    if last_activity is not None and now - last_activity >= idle_s:
        return "idle"
    return None


def activity_epoch(run_dir: Path) -> float | None:
    for name in ACTIVITY_FILES:
        try:
            return (Path(run_dir) / name).stat().st_mtime
        except OSError:
            continue
    return None


def build_timeout_chain(order: dict, run_dir: Path, kind: str, elapsed_s: float) -> dict:
    error_code, message = _TIMEOUT_ERRORS[kind]
    text = read_native_reply(run_dir)
    receipt = {
        "accepted": False,
        "dispatchState": "unknown",
        "error_code": error_code,
        "error": message,
        "reply": text,
        "replySource": "stream" if text else "none",
        "partialReply": bool(text),
        "replyComplete": False,
        "streamChars": len(text),
    }
    return {
        "runId": order.get("runId"),
        "requestId": order.get("requestId"),
        "backend": order.get("backend"),
        "order": order,
        "accepted": False,
        "error": error_code,
        "receipt": receipt,
        "timeout": {"kind": kind, "elapsedSeconds": int(max(0.0, elapsed_s))},
        "processCleanup": {"by": "watchdog", "kind": kind},
    }


def write_timeout_result(
    run_dir: Path,
    order: dict,
    out_path: Path,
    kind: str,
    elapsed_s: float,
) -> bool:
    return claim_terminal(out_path, build_timeout_chain(order, run_dir, kind, elapsed_s))


def _kill_self_tree() -> None:
    pid = os.getpid()
    try:
        if os.name == "nt":
            outcome = subprocess.run(
                ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                timeout=15,
            )
            if outcome.returncode == 0:
                return
        else:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
            return
    except (OSError, subprocess.TimeoutExpired):
        pass
    os._exit(3)


def watchdog(
    run_dir: Path,
    order: dict,
    out_path: Path,
    started: float,
    stop: threading.Event,
    *,
    clock=None,
    terminate=None,
    interval=None,
) -> None:
    clock = time.time if clock is None else clock
    terminate = _kill_self_tree if terminate is None else terminate
    interval = WATCH_INTERVAL_S if interval is None else interval
    max_s = _env_seconds(MAX_RUNTIME_ENV, DEFAULT_MAX_RUNTIME_S)
    idle_s = _env_seconds(IDLE_TIMEOUT_ENV, DEFAULT_IDLE_TIMEOUT_S)
    while not stop.wait(interval):
        now = clock()
        kind = decide_timeout(now, started, activity_epoch(run_dir), idle_s, max_s)
        if kind is None:
            continue
        if stop.is_set():
            return
        try:
            won = write_timeout_result(run_dir, order, out_path, kind, now - started)
        except Exception:
            won = True
        if not won:
            return
        try:
            terminate()
        except Exception:
            pass
        return


def _category_of(outcome) -> str:
    category = getattr(outcome, "category", None)
    if category not in ALL_CATEGORIES:
        raise ValueError(f"E_BAD_TURN_OUTCOME: classify_outcome 返回非法 category: {category!r}")
    return category


def _outcome_reason(outcome, receipt: dict) -> str:
    reason = getattr(outcome, "reason", "") or ""
    return str(reason or receipt.get("error") or receipt.get("error_code") or "执行失败")[:300]


def _has_side_effect(receipt: dict) -> bool:
    if receipt.get("accepted") is True or receipt.get("hasSideEffect") is True:
        return True
    if isinstance(receipt.get("reply"), str) and receipt["reply"].strip():
        return True
    facts = receipt.get("facts")
    return isinstance(facts, dict) and facts.get("sideEffect") is True


def _poll_wait(run_dir: Path, seconds: float) -> bool:
    deadline = time.time() + max(0.0, seconds)
    while True:
        if (Path(run_dir) / "cancel-request.json").is_file():
            return False
        remaining = deadline - time.time()
        if remaining <= 0:
            return True
        time.sleep(min(_POLL_INTERVAL_S, remaining))


def _execution_profile(adapter, options: dict, account) -> dict:
    model = options["model"]
    entry = account if isinstance(account, dict) else {"account": "default"}
    profile = {"account": str(entry.get("account") or "default"),
               "accountEntry": entry, "model": model,
               "effort": options.get("effort", "product_default"),
               "access": options["access"]}
    if options.get("contextWindow"):
        profile["contextWindow"] = options["contextWindow"]
    if options.get("managedSession"):
        profile.update(managedSession=True, nativeSessionId=options.get("nativeSessionId"),
                       managedSessionId=options.get("managedSessionId"),
                       managedCredentialFingerprint=options.get("managedCredentialFingerprint"),
                       managedPreviousRunId=options.get("managedPreviousRunId"),
                       round=options.get("round"))
    elif adapter.reply_only:
  # 网页继续对话不是 managed CLI 会话（reply_only 无 managed_run，
  # continueFrom/managedSession 不适用）：order 携带 conversationId/targetId
  # 直接透传。conversationId 即已记录的会话 URL（nativeSessionId 语义）。
        conversation = options.get("conversationId") or options.get("nativeSessionId")
        if conversation:
            profile["nativeSessionId"] = conversation
        if options.get("targetId"):
            profile["targetId"] = options["targetId"]
        if options.get("managedPreviousRunId"):
            profile["managedPreviousRunId"] = options["managedPreviousRunId"]
    return profile


_MODEL_SELECTION_MESSAGE = "未发现可派工模型，请在管家面板刷新目录并选择模型。"


def _model_skipped(skipped: dict, model: str) -> bool:
    from butler_lib.dispatch_contract import normalize_model_id

    until = skipped.get(model, skipped.get(normalize_model_id(model)))
    return float(until or 0) > time.time()


def _dispatch_once(
    backend: str,
    prompt: str,
    cwd: Path,
    run_dir: Path,
    options: dict,
    entry: dict | None,
    model: str | None,
    timeout_s: int | None,
) -> dict:
    from butler_lib import dispatch_contract as contract
    from butler_lib.storage import now_iso, write_json

    adapter = REGISTRY[backend]
    account = str((entry or {}).get("account") or "default")
    base = {
        "backend": backend,
        "account": account,
        "requestedModel": model,
        "accepted": False,
        "ok": False,
        "dispatchState": contract.NOT_SENT,
    }
    if denial := session_access.denial(backend):
        return {**base, "error_code": denial, "error": f"该执行者已在管家面板全局关闭（{denial}）"}
    try:
        policy = executor_policy.read(backend)
        access = executor_policy.execution_access(policy, options.get("access"))
        if adapter.reply_only:
            resolved_model, effort, context = adapter.default_model, None, None
            policy_error = "E_EXECUTOR_DISABLED" if policy.get("enabled") is False else None
        else:
            resolved_model, legacy_effort = adapter.parse_model(
                model
            )
            resolved_model = executor_policy.canonical_model(policy, resolved_model)
            preferences = executor_policy.model_options(policy, resolved_model)
            effort = options.get("effort")
            if effort is None:
                effort = legacy_effort or preferences.get("effort")
            context = options.get("contextWindow")
            if context is None:
                context = preferences.get("contextWindow")
            policy_error = executor_policy.denies(policy, resolved_model)
        if not policy_error and effort not in (None, "product_default", *adapter.managed_efforts):
            policy_error = "E_EFFORT_UNSUPPORTED"
        if not policy_error and context is not None and (
            not adapter.can_set_context or type(context) is not int or context <= 0
        ):
            policy_error = "E_CONTEXT_WINDOW_UNSUPPORTED"
    except (OSError, ValueError) as exc:
        return {**base, "error_code": "E_EXECUTOR_POLICY_INVALID", "error": f"执行者设置无效：{exc}"}
    if policy_error:
        return {**base, "error_code": policy_error, "error": f"执行者策略拒绝该模型（{policy_error}）"}
    availability = adapter.availability()
    if not availability.get("available"):
        return {**base, "error_code": contract.BACKEND_UNAVAILABLE, "error": str(availability.get("reason") or "执行者不可用")}
    if not adapter.reply_only and accounts.native_pool_gate(backend, account_pool(backend)):
        return {**base, "error_code": "E_ACCOUNT_AUTH_REQUIRED", "error": "未配置有效隔离账号，请先完成网页登录"}
    offer = {}
    if not adapter.reply_only:
        try:
            offer = catalog.account_model_offers(backend, resolved_model).get(account, {})
        except (OSError, ValueError):
            offer = {}
        if not options.get("nativeSessionId") and offer.get("selectable") is False:
            return {**base, "error_code": "E_ACCOUNT_MODEL_UNAVAILABLE", "error": str(offer.get("dispatchReason") or "该账号不支持此模型")}
    profile_options = {
        **options,
        "model": resolved_model,
        "access": access,
        **({"effort": effort} if effort else {}),
        **({"contextWindow": context} if context else {}),
    }
    profile = _execution_profile(adapter, profile_options, entry)
    if offer.get("nativeId"):
        profile["model"] = offer["nativeId"]
    write_json(
        Path(run_dir) / "selected-account.json",
        {"backend": backend, "account": account, "selectedAt": now_iso()},
    )
    attachments = options.get("attachments")
    receipt = run_order(
        backend,
        prompt,
        Path(cwd),
        Path(run_dir),
        profile,
        timeout_s,
        **({"attachments": attachments} if attachments else {}),
    )
    return {
        **base,
        **receipt,
        "requestedModel": resolved_model,
        "dispatchState": contract.dispatch_state(receipt),
        "ok": receipt.get("accepted") is True,
    }


def _pool_entry(backend: str, account: str) -> dict | None:
    for entry in account_pool(backend):
        if str(entry.get("account")) == account:
            return dict(entry)
    return None


def orchestrate_order(
    order: dict,
    run_dir,
    prompt: str,
    *,
    timeout_s: int | None = None,
) -> dict:
    """Unified execution loop: inner model failover + outer cross-scaffold account transfer."""
    from butler_lib import dispatch_contract as contract
    from butler_lib.storage import now_iso, write_json

    run_dir = Path(run_dir)
    backend = str(order.get("backend") or "")
    adapter = REGISTRY[backend]
    cwd = Path(order.get("cwd") or ".")
    active_prompt = prompt
    attempts: list = []
    missing_models: set[str] = set()
    acquired_direct_slot = False

    def _final(receipt: dict, *, accepted: bool | None = None) -> dict:
        merged = dict(receipt)
        merged.setdefault("backend", backend)
        merged["requestedBackend"] = backend
        merged["attempts"] = list(attempts)
        merged["accountAttempts"] = list(attempts)
        if accepted is not None:
            merged["accepted"] = bool(accepted)
            merged["ok"] = bool(accepted)
        return merged

    def _terminal(code, error, *, account=None, state=contract.NOT_SENT) -> dict:
        dispatch_queue.cancel(order["runId"])
        terminal = {
            "accepted": False,
            "ok": False,
            "dispatchState": state,
            "error_code": code or "E_TASK_FAILED",
            "error": str(error)[:300],
        }
        if account:
            terminal["account"] = account
        return _final(terminal, accepted=False)

    def _cancel_terminal() -> dict:
        return _terminal("E_CANCELLED_BEFORE_SEND", _CANCEL_ERROR, state=contract.CANCELLED)

    def _run_models(account: str, entry: dict):
        skipped = dispatch_queue.skipped_models(backend, account) or {}
        models = catalog.dispatch_models(backend, executor_policy.read(backend), account=account)
        if not models:
            missing_models.add(backend)
            return ("transfer", CATEGORY_ACCOUNT_UNAVAILABLE, _MODEL_SELECTION_MESSAGE)
        for model in models:
            if _model_skipped(skipped, model):
                continue
            receipt = _dispatch_once(backend, active_prompt, cwd, run_dir, order, entry, model, timeout_s)
            attempts.append({**receipt, "account": account, "model": model})
            side = _has_side_effect(receipt)
            outcome = adapter.classify_outcome(receipt, has_side_effect=side)
            category = _category_of(outcome)
            reason = _outcome_reason(outcome, receipt)
            if category == CATEGORY_OK:
                dispatch_queue.record_outcome(backend, account, category=CATEGORY_OK, model=model, reason=reason)
                return _final(receipt, accepted=True)
            if side or category == CATEGORY_TASK_FAILED:
                return _terminal(
                    receipt.get("error_code") or "E_TASK_FAILED",
                    reason,
                    account=account,
                    state=contract.dispatch_state(receipt),
                )
            if category == CATEGORY_MODEL_UNAVAILABLE:
                dispatch_queue.record_outcome(
                    backend, account, category=CATEGORY_MODEL_UNAVAILABLE, model=model, reason=reason
                )
                continue
            dispatch_queue.record_outcome(
                backend,
                account,
                category=category,
                model=model,
                retry_after_s=getattr(outcome, "retry_after_s", None),
                reason=reason,
            )
            return ("transfer", category, reason)
        reason = "该账号全部模型不可用或处于 12 小时跳过中"
        dispatch_queue.record_outcome(backend, account, category=CATEGORY_ACCOUNT_UNAVAILABLE, reason=reason)
        return ("transfer", CATEGORY_ACCOUNT_UNAVAILABLE, reason)

    def _await_account_and_run(
        use_backend: str,
        account: str,
        entry: dict | None,
        *,
        wait_on_busy: bool,
    ) -> tuple[str, object]:
        if entry is None:
            return ("transfer", CATEGORY_ACCOUNT_UNAVAILABLE)
        state = dispatch_queue.account_skip_state(use_backend, account)
        if str(state.get("status") or "ACTIVE") in ("SKIPPED_12H", "DISABLED"):
            return ("transfer", CATEGORY_ACCOUNT_UNAVAILABLE)
        until = max(float(state.get("busyUntil") or 0) or 0.0, float(state.get("skippedUntil") or 0) or 0.0)
        if until > time.time():
            if not _poll_wait(run_dir, min(until - time.time(), 30.0)):
                return ("cancelled", None)
            return ("retry", None) if wait_on_busy else ("transfer", CATEGORY_RATE_LIMITED)
        result = _run_models(account, entry)
        if isinstance(result, dict):
            return ("done", result)
        return ("transfer", result[1])

    def _run_web() -> dict:
        web_prompt = order.get("goal") if isinstance(order.get("goal"), str) else prompt
        receipt = _dispatch_once(
            backend,
            web_prompt,
            cwd,
            run_dir,
            order,
            {"account": adapter.default_account},
            None,
            timeout_s,
        )
        attempts.append(dict(receipt))
        return _final(receipt, accepted=receipt.get("accepted") is True)

    def _run_continuation(bound: str) -> dict:
        if not bound:
            return _terminal("E_MANAGED_IDENTITY_UNVERIFIED", "续聊订单缺少可绑定的原账号，无法继续会话")
        while True:
            if (run_dir / "cancel-request.json").is_file():
                return _cancel_terminal()
            kind, payload = _await_account_and_run(
                backend, bound, _pool_entry(backend, bound), wait_on_busy=True
            )
            if kind == "done":
                return payload
            if kind == "cancelled":
                return _cancel_terminal()
            if kind == "retry":
                continue
            if backend in missing_models:
                return _terminal("E_MODEL_SELECTION_REQUIRED", _MODEL_SELECTION_MESSAGE, account=bound)
            return _terminal(_CONTINUE_ERROR_CODE, _CONTINUE_ERROR, account=bound)

    def _sync_order_for_backend(new_backend: str, account: str) -> str | None:
        nonlocal active_prompt
        from . import orders
        from .runner_common import sync_runtime_order

        if order.get("backend") == new_backend and order.get("account") == account:
            return orders.validate_options(order, new_backend)
        candidate = {**order, "backend": new_backend, "account": account}
        if err := orders.validate_options(candidate, new_backend):
            return err
        order.clear()
        order.update(candidate)
        rendered = sync_runtime_order(order, run_dir, new_backend, account)
        if rendered:
            active_prompt = rendered
        return None

    def _run_queue(reuse: str, *, pinned_backend: str | None = None) -> dict:
        nonlocal adapter, backend, acquired_direct_slot
        excluded: set = set()
        try:
            while True:
                if (run_dir / "cancel-request.json").is_file():
                    return _cancel_terminal()

                if reuse:
                    account = reuse
                    kind, payload = _await_account_and_run(
                        backend, account, _pool_entry(backend, account), wait_on_busy=True
                    )
                    if kind == "done":
                        return payload
                    if kind == "cancelled":
                        return _cancel_terminal()
                    if kind == "retry":
                        continue
                    reuse = ""
                    if payload == CATEGORY_ACCOUNT_UNAVAILABLE:
                        excluded.add((backend, account))
                    continue

                decision = dispatch_queue.repick_slot(
                    order["runId"],
                    excluded_accounts=excluded,
                    acquire_if_absent=True,
                    pinned_backend=pinned_backend,
                )
                decision_state = decision.get("state")
                if decision_state == "wait":
                    if not decision.get("retryable"):
                        if missing_models and not attempts:
                            return _terminal("E_MODEL_SELECTION_REQUIRED", _MODEL_SELECTION_MESSAGE)
                        return _terminal(
                            decision.get("error_code") or "E_NO_AVAILABLE_ACCOUNT",
                            decision.get("error") or "无可用账号（候选均被排除或不可用）",
                        )
                    wait_until = float(decision.get("waitUntil") or 0) or 0.0
                    delay = min(max(0.0, wait_until - time.time()), 60.0) if wait_until else _POLL_INTERVAL_S
                    if not _poll_wait(run_dir, delay):
                        return _cancel_terminal()
                    continue
                if decision_state != "launch":
                    raise ValueError(f"E_BAD_REPICK_STATE: repick_slot 返回非法 state: {decision_state!r}")

                acquired_direct_slot = True
                new_backend = str(decision["backend"])
                account = str(decision["account"])
                entry = _pool_entry(new_backend, account)
                if entry is None:
                    excluded.add((new_backend, account))
                    continue
                if opt_err := _sync_order_for_backend(new_backend, account):
                    attempts.append({"backend": new_backend, "account": account, "accepted": False,
                                     "dispatchState": contract.NOT_SENT, "error_code": opt_err})
                    excluded.add((new_backend, account))
                    continue
                backend = new_backend
                adapter = REGISTRY[backend]
                planned = float(decision.get("plannedLaunchAt") or 0) or 0.0
                if planned > time.time() and not _poll_wait(run_dir, planned - time.time()):
                    return _cancel_terminal()

                kind, payload = _await_account_and_run(backend, account, entry, wait_on_busy=False)
                if kind == "done":
                    return payload
                if kind == "cancelled":
                    return _cancel_terminal()
                if payload == CATEGORY_ACCOUNT_UNAVAILABLE:
                    excluded.add((backend, account))
        finally:
            if acquired_direct_slot:
                dispatch_queue.release_slot(order["runId"])

    if adapter.reply_only:
        return _run_web()
    pinned_account = str(order.get("pinnedAccount") or order.get("managedAccount") or "")
    if order.get("continueFrom") or pinned_account:
        return _run_continuation(pinned_account or str(order.get("account") or ""))
    return _run_queue(
        str(order.get("account") or ""),
        pinned_backend=str(order.get("pinnedBackend") or "") or None,
    )
