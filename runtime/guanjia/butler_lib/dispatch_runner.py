# -*- coding: utf-8 -*-
"""Run a submitted order in a detached process with watchdog & queue failover."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

from butler_lib.executor_contract import (
    ALL_CATEGORIES,
    CATEGORY_ACCOUNT_UNAVAILABLE,
    CATEGORY_EXECUTOR_UNAVAILABLE,
    CATEGORY_MODEL_UNAVAILABLE,
    CATEGORY_OK,
    CATEGORY_QUEUED,
    CATEGORY_RATE_LIMITED,
    CATEGORY_TASK_FAILED,
    CATEGORY_TRANSIENT,
    model_scoped_only,
    outcome_from_receipt,
)
from .process_usage import runner_tree_cpu_times
from .storage import read_native_reply_preview
from . import accounts, catalog, dispatch_queue, executor_policy, run_control, runs_store, session_access
from .backend_runtime import sanitize_obj, tail_text
from .backends import REGISTRY, account_pool, run_order

WATCH_INTERVAL_S = 30
BUSY_CPU_SECONDS = 0.05
DEFAULT_MAX_RUNTIME_S = 21600
DEFAULT_IDLE_TIMEOUT_S = 900
MAX_RUNTIME_ENV = "GUANJIA_RUN_MAX_RUNTIME_S"
IDLE_TIMEOUT_ENV = "GUANJIA_RUN_IDLE_TIMEOUT_S"
IDLE_ERROR_CODE = "E_RUNNER_IDLE_TIMEOUT"
MAX_ERROR_CODE = "E_RUNNER_TIMEOUT"
ACTIVITY_FILES = (
    "native-frame.json",
    "native-io.log",
    "native-turn.json",
    "native-reply.txt",
    "browser/journal.json",
    "browser/diagnostics.log",
)

_TIMEOUT_ERRORS = {
    "idle": (
        IDLE_ERROR_CODE,
        "本地看门狗检测到空闲超时并已中止执行进程（不会自动恢复）；"
        "如有改动已保存至 task.diff，请核对已有改动与部分回复后决定是否重新派工",
    ),
    "max": (
        MAX_ERROR_CODE,
        "本地看门狗检测到超出绝对运行上限并已中止执行进程（不会自动恢复）；"
        "如有改动已保存至 task.diff，请核对已有改动与部分回复后决定是否重新派工",
    ),
}
_WEB_TIMEOUT_ERRORS = {
    "idle": (
        IDLE_ERROR_CODE,
        "执行进程被本地看门狗收尾（空闲超时），网页端可能仍在生成；"
        "勿整单重派，可继续查询同一 runId 等待自动对账",
    ),
    "max": (
        MAX_ERROR_CODE,
        "执行进程被本地看门狗收尾（超出绝对运行上限），网页端可能仍在生成；"
        "勿整单重派，可继续查询同一 runId 等待自动对账",
    ),
}

_POLL_INTERVAL_S = 2.0
_SOFT_ATTEMPTS_PER_ACCOUNT = {CATEGORY_TRANSIENT: 2, CATEGORY_RATE_LIMITED: 3}
_MAX_QUEUE_DEFERS = 20
_MAX_TOTAL_SOFT_RETRIES = 10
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
    activity = []
    for name in ACTIVITY_FILES:
        try:
            activity.append((Path(run_dir) / name).stat().st_mtime)
        except FileNotFoundError:
            continue
    return max(activity, default=None)


def build_timeout_chain(
    order: dict,
    run_dir: Path,
    kind: str,
    elapsed_s: float,
    *,
    backend: str | None = None,
    reconcilable: bool | None = None,
    delivery_uncertain: bool = True,
) -> dict:
    effective_backend = backend or order.get("backend") or order.get("pinnedBackend")
    if reconcilable is None:
        reconcilable = effective_backend in dispatch_queue.DIRECT_WEB_BACKENDS
    error_code, message = (_WEB_TIMEOUT_ERRORS if reconcilable else _TIMEOUT_ERRORS)[kind]
    text, read_error = read_native_reply_preview(run_dir)
    receipt = {
        "accepted": False,
        "backend": effective_backend,
        "dispatchState": "unknown" if reconcilable else "failed",
        "error_code": error_code,
        "error": message,
        "reply": text,
        "replySource": "stream" if text else "none",
        "partialReply": bool(text),
        "replyComplete": False,
        "streamChars": len(text),
    }
    if delivery_uncertain:
        receipt["deliveryUncertain"] = True
    if read_error is not None:
        receipt["partialReplyReadError"] = read_error
    return {
        "runId": order.get("runId"),
        "requestId": order.get("requestId"),
        "backend": effective_backend,
        "order": order,
        "accepted": False,
        "error": error_code,
        "deliveryUncertain": delivery_uncertain,
        "receipt": receipt,
        "timeout": {"kind": kind, "elapsedSeconds": int(max(0.0, elapsed_s))},
        "processCleanup": {"by": "watchdog", "kind": kind},
    }


def write_timeout_result(run_dir: Path, order: dict, timeout: run_control.RunTimedOut) -> dict:
    run_id = order["runId"]
    with runs_store.db.transaction() as conn:
        row = runs_store.get(run_id, conn=conn)
        latest = runs_store.latest_attempt(run_id, conn=conn)
        attempt_id = latest["attempt_id"] if latest is not None else None
        effective_order = runs_store.order_of(row) if row is not None else order
        effective_backend = ((row["backend"] if row is not None else None)
                             or effective_order.get("backend")
                             or effective_order.get("pinnedBackend"))
        reconcilable = effective_backend in dispatch_queue.DIRECT_WEB_BACKENDS
        uncertain = latest is not None and latest["delivery"] in ("maybe_sent", "confirmed")
        chain = build_timeout_chain(
            effective_order,
            run_dir,
            timeout.kind,
            timeout.elapsed_s,
            backend=effective_backend,
            reconcilable=reconcilable,
            delivery_uncertain=uncertain,
        )
        if timeout.workspace is not None:
            chain["workspace"] = timeout.workspace
        if runs_store.finish(conn, run_id, chain, attempt_id=attempt_id, provisional=reconcilable):
            runs_store.add_event(conn, run_id, "watchdog", chain["timeout"])
            return chain
        previous = runs_store.result_of(runs_store.get(run_id, conn=conn))
        if previous is None:
            raise RuntimeError(f"Failed to settle timed-out run {run_id}")
        return previous


def watchdog(
    run_dir: Path,
    run_id: str,
    started: float,
    stop: threading.Event,
    *,
    on_timeout,
    clock=None,
    interval=None,
) -> None:
    clock = time.time if clock is None else clock
    interval = WATCH_INTERVAL_S if interval is None else interval
    max_s = _env_seconds(MAX_RUNTIME_ENV, DEFAULT_MAX_RUNTIME_S)
    idle_s = _env_seconds(IDLE_TIMEOUT_ENV, DEFAULT_IDLE_TIMEOUT_S)
    interval = min(interval, max_s, idle_s)
    pid = os.getpid()
    previous_cpu = runner_tree_cpu_times(pid)
    last_busy_at = started
    last_file_activity = activity_epoch(run_dir)
    while not stop.wait(interval):
        now = clock()
        cpu_active = False
        cpu = runner_tree_cpu_times(pid)
        if cpu is not None and previous_cpu is not None:
            # Exited children cannot cancel out CPU gained by still-running children.
            if sum(max(0.0, used - previous_cpu.get(identity, 0.0))
                   for identity, used in cpu.items()) >= BUSY_CPU_SECONDS:
                last_busy_at = now
                cpu_active = True
        previous_cpu = cpu
        if dispatch_queue.is_pending(run_id):
            # 排队等冷却/空槽期间不消耗活跃执行空闲预算；出槽瞬间保有完整 idle_s 窗口。
            last_busy_at = now
            if decide_timeout(now, started, last_busy_at, idle_s, max_s) != "max":
                continue
            kind = "max"
        else:
            file_activity = activity_epoch(run_dir)
            file_advanced = file_activity is not None and (
                last_file_activity is None or file_activity > last_file_activity
            )
            if file_activity is not None:
                last_file_activity = file_activity
            if cpu_active or file_advanced:
                runs_store.touch_heartbeat(run_id, at=now)
            activity = max((value for value in (file_activity, last_busy_at) if value is not None),
                           default=None)
            kind = decide_timeout(now, started, activity, idle_s, max_s)
            if kind is None:
                continue
        if stop.is_set():
            return
        on_timeout(kind, now - started)
        return


def _category_of(outcome) -> str:
    category = getattr(outcome, "category", None)
    if category not in ALL_CATEGORIES:
        raise ValueError(f"E_BAD_TURN_OUTCOME: classify_outcome 返回非法 category: {category!r}")
    return category


def _outcome_reason(outcome, receipt: dict) -> str:
    reason = getattr(outcome, "reason", "") or ""
    return tail_text(reason or receipt.get("error") or receipt.get("error_code") or "执行失败", 300)


def _has_side_effect(receipt: dict) -> bool:
    if receipt.get("accepted") is True or receipt.get("hasSideEffect") is True:
        return True
    if receipt.get("reply") or receipt.get("requestAccepted") is True:
        return True
    facts = receipt.get("facts")
    return isinstance(facts, dict) and facts.get("sideEffect") is True


def _poll_wait(run_dir: Path, seconds: float) -> bool:
    deadline = time.time() + max(0.0, seconds)
    while True:
        if runs_store.cancel_requested(Path(run_dir).name):
            return False
        remaining = deadline - time.time()
        if remaining <= 0:
            return True
        run_control.wait(min(_POLL_INTERVAL_S, remaining))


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
_LOCAL_MODEL_REFUSAL_CODES = frozenset({"E_MODEL_NOT_ALLOWED"})
_BACKEND_WIDE_REFUSAL_CODES = frozenset({
    "E_BACKEND_UNAVAILABLE",
    "E_SESSION_SETUP_TIMEOUT",
    "E_EXECUTOR_POLICY_INVALID",
})


def _model_until(cooldowns: dict, model: str) -> float:
    from butler_lib.dispatch_contract import normalize_model_id

    until = cooldowns.get(model, cooldowns.get(normalize_model_id(model)))
    return float(until or 0)


def _model_skipped(skipped: dict, model: str) -> bool:
    return _model_until(skipped, model) > time.time()


def _attachment_error(attachments) -> dict | None:
    from .dispatch_contract import not_sent_refusal

    if attachments is None:
        return None
    if not isinstance(attachments, (list, tuple)):
        return not_sent_refusal("E_ATTACHMENT_INVALID", error="attachments 必须是绝对路径数组")
    for raw in attachments:
        if not isinstance(raw, str) or not raw.strip() or not Path(raw).is_absolute():
            return not_sent_refusal("E_ATTACHMENT_INVALID", error=f"授权材料必须是绝对路径: {raw!r}")
        path = Path(raw)
        try:
            if not path.is_file():
                raise OSError("不是可读文件")
            with path.open("rb") as handle:
                handle.read(1)
        except OSError as exc:
            return not_sent_refusal("E_ATTACHMENT_UNREADABLE", error=f"授权材料不可读: {path}（{exc}）")
    return None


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
            effort = options.get("effort") if options.get("nativeSessionId") else None
            if effort is None:
                effort = ("product_default" if options.get("nativeSessionId")
                          else preferences.get("effort") or legacy_effort)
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
        offer = catalog.account_model_offers(backend, resolved_model).get(account, {})
        if not options.get("nativeSessionId") and offer.get("selectable") is False:
            return {**base, "error_code": "E_ACCOUNT_MODEL_UNAVAILABLE", "localModelRefusal": True,
                    "error": str(offer.get("dispatchReason") or "该账号不支持此模型")}
    profile_options = {
        **options,
        "model": resolved_model,
        "access": access,
        **({"effort": effort} if effort else {}),
        **({"contextWindow": context} if context else {}),
    }
    profile = _execution_profile(adapter, profile_options, entry)
    if offer:
        profile["modelOffer"] = offer
    if offer.get("nativeId"):
        profile["model"] = offer["nativeId"]
    attachments = options.get("attachments")
    if error := _attachment_error(attachments):
        return {**base, **error}
    run_control.check()
    attempt_id = runs_store.prepare_attempt(run_dir.name, backend, account, resolved_model)
    if attempt_id is None or not runs_store.mark_maybe_sent(attempt_id):
        return {**base, "dispatchState": contract.CANCELLED, "error_code": "E_CANCELLED_BEFORE_SEND"}
    receipt = run_order(
        backend,
        prompt,
        Path(cwd),
        Path(run_dir),
        profile,
        timeout_s,
        **({"attachments": attachments} if adapter.reply_only and attachments else {}),
    )
    run_control.check()
    if not isinstance(receipt, dict):
        raise TypeError(f"Adapter {backend} returned {type(receipt).__name__} instead of a receipt")
    receipt = {
        **base, **receipt, "requestedModel": resolved_model,
        **({"requestedEffort": effort} if effort else {}),
        "dispatchState": contract.dispatch_state(receipt), "ok": receipt.get("accepted") is True,
    }
    if not receipt["accepted"]:
        receipt["failureContext"] = {
            "stage": receipt.get("stage", "dispatch"),
            **{key: receipt[key] for key in ("exit_code", "stderr_tail", "httpStatus", "exception",
                                             "upstream_error", "nativeError") if key in receipt},
        }
    state = receipt["dispatchState"]
    explicit_unsent = (
        (state == contract.NOT_SENT or (state == contract.CANCELLED
                                        and receipt.get("error_code") == "E_CANCELLED_BEFORE_SEND"))
        and not _has_side_effect(receipt)
        and not any(receipt.get(key) for key in ("reply", "partialReply", "thread_id", "threadId",
                                                  "turn_id", "turnId", "nativeTurnId"))
    )
    retry = runs_store.record_attempt_return(attempt_id, receipt, proved_unsent=explicit_unsent)
    if not retry and state == contract.NOT_SENT:
        receipt.update(dispatchState=contract.UNKNOWN, deliveryUncertain=True,
                       error_code=contract.DELIVERY_UNCERTAIN)
        facts = receipt.get("facts")
        if isinstance(facts, dict) and isinstance(facts.get("execution"), dict):
            receipt["facts"] = {**facts, "execution": {**facts["execution"], "status": contract.UNKNOWN}}
    run_control.check()
    return receipt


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
    prepare=None,
    on_wait=None,
) -> dict:
    """Dispatch one model per acquired slot and reclaim capacity between attempts."""
    from butler_lib import dispatch_contract as contract

    run_dir = Path(run_dir)
    backend = str(order.get("backend") or "")
    requested_backend = order.get("pinnedBackend") or backend
    adapter = REGISTRY[backend] if backend else None
    cwd = Path(order.get("cwd") or ".")
    active_prompt = prompt
    prepared = False

    def _prepare_execution() -> None:
        nonlocal order, cwd, active_prompt, prepared
        if prepare is not None:
            order, active_prompt = prepare(order)
            cwd = Path(order["cwd"])
        prepared = True
    attempts: list = []
    missing_models: set[str] = set()

    def _final(receipt: dict, *, accepted: bool | None = None) -> dict:
        merged = dict(receipt)
        merged.setdefault("backend", backend)
        merged["requestedBackend"] = requested_backend
        merged["attempts"] = list(attempts)
        if accepted is not None:
            merged["accepted"] = bool(accepted)
            merged["ok"] = bool(accepted)
        return merged

    def _terminal(code, error, *, account=None, state=contract.NOT_SENT) -> dict:
        terminal = {
            "accepted": False,
            "ok": False,
            "dispatchState": state,
            "error_code": code or "E_TASK_FAILED",
            "error": str(error),
        }
        if account:
            terminal["account"] = account
        return _final(terminal, accepted=False)

    def _cancel_terminal() -> dict:
        return _terminal("E_CANCELLED_BEFORE_SEND", _CANCEL_ERROR, state=contract.CANCELLED)

    exhausted_models: dict[tuple[str, str], set[str]] = {}

    def _run_model(account: str, entry: dict, *, bound: bool = False):
        hard_skipped, soft_busy = dispatch_queue.model_cooldowns(backend, account)
        rejected = exhausted_models.setdefault((backend, account), set())
        inherited = order.get("model") if order.get("managedSession") and order.get("nativeSessionId") else None
        policy = None if inherited else executor_policy.read(backend)
        models = ([inherited] if inherited else
                  catalog.dispatch_models(backend, policy, account=account, cache_only=True))
        if not models:
            missing_models.add(backend)
            if not inherited and not catalog.dispatch_models(backend, policy, cache_only=True):
                return ("transfer", CATEGORY_EXECUTOR_UNAVAILABLE)
        non_hard = [model for model in models
                    if not _model_skipped(hard_skipped, model) and contract.normalize_model_id(model) not in rejected]
        if not non_hard:
            return ("transfer", CATEGORY_MODEL_UNAVAILABLE)
        available = [model for model in non_hard if not _model_skipped(soft_busy, model)]
        if not available:
            earliest = min(_model_until(soft_busy, model) for model in non_hard)
            wait_s = max(1.0, min(120.0, earliest - time.time()))
            if bound:
                return ("defer", wait_s)
            return ("transfer", CATEGORY_RATE_LIMITED)
        if runs_store.cancel_requested(run_dir.name):
            return _cancel_terminal()

        if not prepared:
            _prepare_execution()
        model = available[0]
        receipt = _dispatch_once(backend, active_prompt, cwd, run_dir, order, entry, model, timeout_s)
        attempts.append({**receipt, "account": account, "model": model})
        outcome = adapter.classify_outcome(receipt, has_side_effect=_has_side_effect(receipt))
        category = _category_of(outcome)
        if category == CATEGORY_OK:
            dispatch_queue.record_outcome(backend, account, category=category, model=model)
            return _final(receipt, accepted=True)
        state = contract.dispatch_state(receipt)
        model_limited = category == CATEGORY_RATE_LIMITED and model_scoped_only(receipt)
        local_model_refusal = (
            category == CATEGORY_MODEL_UNAVAILABLE
            and (
                receipt.get("error_code") in _LOCAL_MODEL_REFUSAL_CODES
                or receipt.get("localModelRefusal") is True
            )
        )
        if (category in (CATEGORY_ACCOUNT_UNAVAILABLE, CATEGORY_MODEL_UNAVAILABLE,
                         CATEGORY_RATE_LIMITED, CATEGORY_TRANSIENT)
                and not local_model_refusal):
            dispatch_queue.record_outcome(
                backend, account, category=category, model=model, retry_after_s=outcome.retry_after_s,
                reset_at=outcome.reset_at, reason=_outcome_reason(outcome, receipt), model_scoped=model_limited,
                auth_invalid=outcome.auth_invalid,
            )
        elif (category == CATEGORY_EXECUTOR_UNAVAILABLE
              and receipt.get("error_code") in _BACKEND_WIDE_REFUSAL_CODES):
            dispatch_queue.record_outcome(
                backend, account, category=category, model=model,
                reason=_outcome_reason(outcome, receipt), backend_wide=True,
            )
        if (
            state == contract.NOT_SENT
            and receipt.get("error_code") in ("E_NATIVE_SESSION_NOT_FOUND", "E_NATIVE_SESSION_NOT_RESUMABLE")
            and order.get("nativeSessionId")
            and not order.get("sessionHandoff")
        ):
            return ("handoff", receipt.get("error_code"))
        if outcome.has_side_effect or category == CATEGORY_TASK_FAILED or state != contract.NOT_SENT:
            receipt.setdefault("error_code", "E_TASK_FAILED")
            return _final(receipt, accepted=False)
        if category == CATEGORY_QUEUED:
            delay = outcome.retry_after_s if outcome.retry_after_s is not None else 15.0
            return ("defer", min(delay, 120.0))
        if category == CATEGORY_MODEL_UNAVAILABLE:
            rejected.add(contract.normalize_model_id(model))
            if len(available) > 1:
                return ("next_model", None)
            return ("transfer", CATEGORY_MODEL_UNAVAILABLE)
        if model_limited:
            if len(available) > 1:
                return ("next_model_soft", None)
            return ("transfer", CATEGORY_RATE_LIMITED)
        return ("transfer", category)

    def _run_web() -> dict:
        if runs_store.cancel_requested(order["runId"]):
            return _cancel_terminal()
        runs_store.set_queue_state(order["runId"], "running", backend=backend)
        _prepare_execution()
        receipt = _dispatch_once(
            backend,
            active_prompt,
            cwd,
            run_dir,
            order,
            {"account": adapter.default_account},
            None,
            timeout_s,
        )
        attempts.append(dict(receipt))
        return _final(receipt, accepted=receipt.get("accepted") is True)

    def _sync_order_for_backend(new_backend: str, account: str) -> str | None:
        from . import orders

        candidate = {**order, "backend": new_backend, "account": account}
        if err := orders.validate_options(candidate, new_backend):
            return err
        if order.get("backend") == new_backend and order.get("account") == account:
            return None
        order.update(candidate)
        if runs_store.get(order["runId"]) is not None:
            runs_store.update_order(order)
        return None

    def _run_queue(*, pinned_backend: str | None, bound: str | None = None) -> dict:
        nonlocal adapter, backend, active_prompt
        run_id = order["runId"]
        excluded = set()
        excluded_backends = set()
        account_soft_fails: dict[tuple[str, str], dict[str, int]] = {}
        queue_defers = 0
        total_soft_retries = 0
        next_model_account = None
        poll = dispatch_queue.AdmissionPoll()
        prepared_backends: set[str] = set()
        last_wait = None

        def queue_event(event: str, **fields) -> None:
            print(json.dumps({"at": time.time(), "event": event, "runId": run_id, **fields}, ensure_ascii=False),
                  file=sys.stderr, flush=True)

        try:
            while not runs_store.cancel_requested(run_id):
                run_control.check()
                decision = dispatch_queue.repick_slot(
                    run_id, excluded_accounts=excluded, excluded_backends=excluded_backends, acquire_if_absent=True,
                    pinned_backend=pinned_backend, pinned_account=bound, preferred_account=next_model_account,
                    poll=poll, prepared_backends=prepared_backends,
                )
                state = decision["state"]
                if state == "prepare":
                    candidate = decision["backend"]
                    if runs_store.cancel_requested(run_id):
                        return _cancel_terminal()
                    inherited = order.get("model") if order.get("nativeSessionId") else None
                    try:
                        directory = catalog.prepare_dispatch(candidate, inherited_model=inherited)
                    except Exception as exc:
                        detail = f"{type(exc).__name__}: {redact(str(exc))}"
                        queue_event("catalog_prepare_failed", backend=candidate, error=detail)
                        if bound:
                            return _terminal("E_BACKEND_UNAVAILABLE", f"执行者 {candidate} 目录准备失败：{detail}", account=bound)
                        excluded_backends.add(candidate)
                        poll.snapshot = None
                        poll.refresh_at = 0
                        dispatch_queue.resume_prepared(run_id)
                        continue
                    if directory and directory.get("refreshFailed"):
                        queue_event("catalog_refresh_failed", backend=candidate,
                                    diagnostics=sanitize_obj(directory["diagnostics"]))
                    prepared_backends.add(candidate)
                    poll.snapshot = None
                    poll.refresh_at = 0
                    dispatch_queue.resume_prepared(run_id)
                    continue
                if state == "evicted":
                    queue_event("evicted", errorCode=decision["error_code"],
                                error=decision.get("error"),
                                diagnostics=decision.get("diagnostics"),
                                excludedAccounts=sorted(excluded), excludedBackends=sorted(excluded_backends))
                    if attempts:
                        return _final(attempts[-1], accepted=False)
                    if missing_models:
                        return _terminal("E_MODEL_SELECTION_REQUIRED", _MODEL_SELECTION_MESSAGE, account=bound)
                    return _terminal(decision["error_code"], decision["error"], account=bound)
                if state == "queued":
                    runs_store.set_queue_state(run_id, "queued", position=decision.get("position"))
                    if on_wait is not None:
                        on_wait(decision["position"])
                    wait_until = decision["waitUntil"]
                    wait_key = (decision["position"], wait_until)
                    if wait_key != last_wait:
                        queue_event("queued", position=decision["position"], waitUntil=wait_until,
                                    pinnedBackend=pinned_backend, pinnedAccount=bound)
                        last_wait = wait_key
                    delay = (min(max(0.0, wait_until - time.time()), dispatch_queue.ADMISSION_REFRESH_S)
                             if wait_until else _POLL_INTERVAL_S)
                    if not _poll_wait(run_dir, delay):
                        return _cancel_terminal()
                    continue
                if state == "cancelled":
                    return _cancel_terminal()
                if state != "launch":
                    raise ValueError(f"E_BAD_REPICK_STATE: repick_slot 返回非法 state: {state!r}")
                new_backend, account = decision["backend"], decision["account"]
                next_model_account = last_wait = None
                if opt_err := _sync_order_for_backend(new_backend, account):
                    queue_event("options_refused", backend=new_backend, account=account, errorCode=opt_err)
                    if bound:
                        return _terminal(opt_err, "原续聊配置当前不可用", account=bound)
                    refusal = {"backend": new_backend, "account": account, "accepted": False,
                               "dispatchState": contract.NOT_SENT, "error_code": opt_err,
                               "error": f"执行者策略拒绝本轮配置（{opt_err}）"}
                    attempts.append(refusal)
                    if outcome_from_receipt(refusal).category == CATEGORY_EXECUTOR_UNAVAILABLE:
                        excluded_backends.add(new_backend)
                    else:
                        excluded.add((new_backend, account))
                    continue
                backend, adapter = new_backend, REGISTRY[new_backend]
                runs_store.set_queue_state(run_id, "running", backend=backend, account=account)
                entry = _pool_entry(backend, account)
                state = dispatch_queue.account_skip_state(backend, account)
                remaining = state["busyUntil"] - time.time()
                if entry is None or state["status"] in ("SKIPPED_12H", "DISABLED"):
                    kind, value = "transfer", CATEGORY_ACCOUNT_UNAVAILABLE
                elif remaining > 0:
                    queue_event("busy_yield", backend=backend, account=account, waitUntil=state["busyUntil"])
                    continue
                else:
                    before_attempts = len(attempts)
                    result = _run_model(account, entry, bound=bool(bound))
                    if isinstance(result, dict):
                        return result
                    kind, value = result
                    if (
                        kind == "transfer"
                        and value == CATEGORY_RATE_LIMITED
                        and not bound
                        and len(attempts) == before_attempts
                        and exhausted_models.get((backend, account))
                    ):
                        excluded.add((backend, account))

                queue_event(kind, backend=backend, account=account, outcome=value,
                            errorCode=attempts[-1].get("error_code") if attempts else None)
                if kind == "handoff":
                    order.pop("nativeSessionId", None)
                    order["sessionHandoff"] = True
                    order.setdefault("originalGoal", order.get("originalGoal") or order.get("goal"))
                    if order.get("promptFile"):
                        from .runner_common import write_run_prompt

                        active_prompt = write_run_prompt(order)
                    next_model_account = (backend, account)
                    continue
                if kind == "next_model":
                    next_model_account = (backend, account)
                    continue
                if kind == "next_model_soft":
                    total_soft_retries += 1
                    if total_soft_retries >= _MAX_TOTAL_SOFT_RETRIES:
                        return _final(attempts[-1], accepted=False)
                    next_model_account = (backend, account)
                    continue
                if kind == "defer":
                    queue_defers += 1
                    if queue_defers > _MAX_QUEUE_DEFERS:
                        return _final(attempts[-1], accepted=False) if attempts else _terminal(
                            "E_QUEUE_DEFER_LIMIT", "队列连续重排等待次数超限，已停止重试", account=account
                        )
                    dispatch_queue.defer_slot(run_id, value, pinned_backend=pinned_backend, pinned_account=bound,
                                              excluded_accounts=excluded, excluded_backends=excluded_backends)
                    continue
                if cap := _SOFT_ATTEMPTS_PER_ACCOUNT.get(value):
                    total_soft_retries += 1
                    counts = account_soft_fails.setdefault((backend, account), {})
                    counts[value] = counts.get(value, 0) + 1
                    if total_soft_retries >= _MAX_TOTAL_SOFT_RETRIES or (bound and counts[value] >= cap):
                        return _final(attempts[-1], accepted=False) if attempts else _terminal(
                            contract.RATE_LIMITED, "账号模型处于临时限流冷却中", account=account
                        )
                    if bound:
                        busy_until = dispatch_queue.account_skip_state(backend, account)["busyUntil"]
                        if attempts and attempts[-1].get("model"):
                            norm_model = contract.normalize_model_id(attempts[-1]["model"])
                            busy_until = max(busy_until, dispatch_queue.skipped_models(backend, account).get(norm_model, 0.0))
                        wait_s = max(1.0, min(120.0, busy_until - time.time()))
                        queue_event("retry_wait", backend=backend, account=account, delay=wait_s)
                        dispatch_queue.defer_slot(run_id, wait_s, pinned_backend=pinned_backend, pinned_account=bound,
                                                  excluded_accounts=excluded, excluded_backends=excluded_backends)
                    elif counts[value] >= cap:
                        excluded.add((backend, account))
                    continue
                if bound:
                    if attempts:
                        return _final(attempts[-1], accepted=False)
                    if backend in missing_models:
                        return _terminal("E_MODEL_SELECTION_REQUIRED", _MODEL_SELECTION_MESSAGE, account=bound)
                    if value == CATEGORY_MODEL_UNAVAILABLE:
                        return _terminal("E_ACCOUNT_MODEL_UNAVAILABLE", "原续聊模型当前不可用", account=bound)
                    return _terminal("E_ACCOUNT_UNAVAILABLE", f"原续聊账号当前状态为 {state['status']}", account=bound)
                if value == CATEGORY_EXECUTOR_UNAVAILABLE:
                    excluded_backends.add(backend)
                elif value in (CATEGORY_ACCOUNT_UNAVAILABLE, CATEGORY_MODEL_UNAVAILABLE):
                    excluded.add((backend, account))
            return _cancel_terminal()
        finally:
            dispatch_queue.release_run(run_id)

    if adapter is not None and adapter.reply_only:
        return _run_web()
    pinned_account = str(order.get("pinnedAccount") or order.get("managedAccount") or "")
    if (order.get("continueFrom") and not order.get("sessionHandoff")) or pinned_account:
        bound = pinned_account or str(order.get("account") or "")
        if not bound:
            return _terminal("E_MANAGED_IDENTITY_UNVERIFIED", "续聊订单缺少可绑定的原账号，无法继续会话")
        return _run_queue(pinned_backend=order.get("pinnedBackend") or backend, bound=bound)
    return _run_queue(pinned_backend=order.get("pinnedBackend"))
