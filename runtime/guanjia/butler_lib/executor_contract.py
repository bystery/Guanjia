"""将原生回执归一为执行结局，保留上游恢复时间和原始证据。"""
from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from .dispatch_contract import (
    COMPLETED,
    NOT_SENT,
    QUOTA_EXHAUSTED,
    RATE_LIMITED,
    QuotaDenial,
    dispatch_state,
)

CATEGORY_OK = "ok"
CATEGORY_MODEL_UNAVAILABLE = "model_unavailable"
CATEGORY_RATE_LIMITED = "rate_limited"
CATEGORY_ACCOUNT_UNAVAILABLE = "account_unavailable"
CATEGORY_EXECUTOR_UNAVAILABLE = "executor_unavailable"
CATEGORY_TASK_FAILED = "task_failed"
CATEGORY_QUEUED = "queued"
CATEGORY_TRANSIENT = "transient"

_MODEL_SCOPE_FLAGS = ("modelScopedLimit", "modelScoped", "perModelLimit")
_MODEL_SCOPE_CODES = frozenset({
    "model_rate_limited", "model_quota_exceeded", "model_not_available",
    "e_model_not_allowed", "e_account_model_unavailable",
})


def model_scoped_only(fields: dict) -> bool:
    """Classify explicit model-scoped evidence from the native error object."""
    return (
        any(fields.get(key) is True for key in _MODEL_SCOPE_FLAGS)
        or any(str(fields.get(key) or "").casefold() in _MODEL_SCOPE_CODES
               for key in ("error_code", "code", "providerCode", "providerBusinessCode", "reason"))
    )

ALL_CATEGORIES = frozenset({
    CATEGORY_OK,
    CATEGORY_MODEL_UNAVAILABLE,
    CATEGORY_RATE_LIMITED,
    CATEGORY_ACCOUNT_UNAVAILABLE,
    CATEGORY_EXECUTOR_UNAVAILABLE,
    CATEGORY_TASK_FAILED,
    CATEGORY_QUEUED,
    CATEGORY_TRANSIENT,
})

# 明确判为"模型不可用"的原生错误码（额度/模型级拒绝，硬失败）。
_MODEL_UNAVAILABLE_CODES = frozenset({
    QUOTA_EXHAUSTED,
    "E_ACCOUNT_MODEL_UNAVAILABLE",
    "E_MODEL_NOT_ALLOWED",
})

# 登录凭据/身份已确认失效：不累计，首次即进入 12h 跳过。
_ACCOUNT_AUTH_INVALID_CODES = frozenset({
    "E_ACCOUNT_AUTH_REQUIRED",
    "E_ACCOUNT_UNAVAILABLE",
    "E_ACCOUNT_IDENTITY_UNVERIFIED",
    "E_MANAGED_ACCOUNT_CHANGED",
    "E_MANAGED_ACCOUNT_CONFIG_REQUIRED",
})

# 明确判为"账号不可用"的原生错误码（各后端特有码由 Backend.account_unavailable_codes 注入）。
# E_AUTO_REFRESH_DISABLED 属于策略拒绝（不记 auth_invalid 12h 跳过）。
_ACCOUNT_UNAVAILABLE_CODES = _ACCOUNT_AUTH_INVALID_CODES | frozenset({
    "E_AUTO_REFRESH_DISABLED",
})

# 本轮未送达，执行者的能力或环境无法承接，不计入账号失败。
_EXECUTOR_REFUSAL_CODES = frozenset({
    "E_PROMPT_TRANSPORT_LIMIT",
    "E_BACKEND_UNAVAILABLE",
    "E_EXECUTOR_DISABLED",
    "E_CONTEXT_WINDOW_UNSUPPORTED",
    "E_EFFORT_UNSUPPORTED",
    "E_SESSION_EXECUTOR_NOT_ALLOWED",
    "E_SESSION_SETUP_TIMEOUT",
    "E_EXECUTOR_POLICY_INVALID",
    "E_NATIVE_SESSION_UNSUPPORTED",
    "E_WEB_DEFAULT_ONLY",
    "E_ATTACHMENT_UNSUPPORTED",
    "E_MIAOSHOU_AGENT_ERROR",
    "E_PREFLIGHT_FAILED",
})

# 本地 ZCode 保持窗按账号生效，沿用限流退避与换账号语义。
_ACCOUNT_HOLD_CODES = frozenset({
    "E_ZCODE_405_COOLDOWN",
    "E_ZCODE_PREVIOUS_TURN_UNVERIFIED",
})

# 回执中明确的 429 限流标记值（HTTP 态码/错误码字面量）。
_429_VALUES = (429, "429", "HTTP 429")
_429_STATUS_KEYS = ("httpStatus", "statusCode", "httpStatusCode", "status")
_429_FLAG_KEYS = ("rateLimited", "isRateLimited", "rate_limited")
# retry_after_s 提取顺序（首个可转 float 且 >0 者胜出）。retryAfterSeconds 是
# DispatchReceipt 契约字段（codex/antigravity/workbuddy/zcode_guard 全部按此名
# 透出），必须排在最前，避免真实后端退避窗被整体漏读。
_RETRY_AFTER_KEYS = ("retryAfterSeconds", "retry_after_s", "retryAfterS",
                     "retryAfter", "retry_after")
# reason 取值优先级（人类可读优先）。
_REASON_KEYS = ("error", "detail", "error_code")
_REASON_MAX_CHARS = 300


@dataclass(frozen=True)
class TurnOutcome:
    """后端单轮执行结局；frozen 防止下游改写污染分类结果。"""

    category: str
    retry_after_s: float | None = None
    has_side_effect: bool = False
    reason: str = ""
    reset_at: float | None = None
    # 登录凭据/身份已确认失效，账号状态不累计直接跳过。
    auth_invalid: bool = False

    def __post_init__(self) -> None:
        if self.category not in ALL_CATEGORIES:
            raise ValueError(f"unknown category: {self.category!r}")
        for name in ("retry_after_s", "reset_at"):
            value = getattr(self, name)
            if value is not None and (type(value) not in (int, float)
                                      or not math.isfinite(value) or value <= 0):
                raise ValueError(f"{name} must be None or a finite positive number, got {value!r}")


def _has_429_marker(receipt: dict) -> bool:
    """回执是否携带明确的 429/限流标记（结构化字段，非自由文本猜测）。"""
    if receipt.get("error_code") in _429_VALUES:
        return True
    if any(receipt.get(key) in _429_VALUES for key in _429_STATUS_KEYS):
        return True
    if receipt.get("quotaKind") == "rate_limit":
        return True
    return any(receipt.get(key) is True for key in _429_FLAG_KEYS)


def _positive_number(raw) -> float | None:
    if type(raw) not in (int, float, str):
        return None
    try:
        value = float(raw)
    except (ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def _retry_after_seconds(receipt: dict) -> float | None:
    for key in (*_RETRY_AFTER_KEYS, "waitTime"):
        if (value := _positive_number(receipt.get(key))) is not None:
            return value
    return None


def valid_reset_epoch(value: float | None, now: float) -> bool:
    return type(value) in (float, int) and now < value <= now + 366 * 86400


def _reset_epoch(receipt: dict, now: float | None = None) -> float | None:
    now = time.time() if now is None else now
    for key in ("retryAt", "nextResetAt", "resetsAt"):
        raw = receipt.get(key)
        if raw is None or raw == "":
            continue
        moment = _positive_number(raw)
        if moment is not None:
            if moment > 1e12:
                moment /= 1000
        elif isinstance(raw, str):
            try:
                stamp = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
                moment = (stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).timestamp()
            except (ValueError, OverflowError, OSError):
                continue
        if valid_reset_epoch(moment, now):
            return moment
    delay = _retry_after_seconds(receipt)
    moment = now + delay if delay is not None else None
    return moment if valid_reset_epoch(moment, now) else None


def _reason(receipt: dict) -> str:
    """从 error/detail/error_code 取一句可读原因，剥离堆栈帧并压成单行限长 300。"""
    for key in _REASON_KEYS:
        value = receipt.get(key)
        if value is None:
            continue
        raw = str(value).strip()
        if not raw:
            continue
        first_line = raw.splitlines()[0].strip()
        cleaned = re.split(r"\s+at\s+\S+|\s+Qoder stderr:", first_line, maxsplit=1)[0].strip()
        cleaned = re.sub(r"^Error:\s*", "", cleaned)
        text = " ".join(cleaned.split())
        if text:
            return text[:_REASON_MAX_CHARS]
    return ""


def outcome_from_receipt(
    receipt: dict,
    *,
    has_side_effect: bool = False,
    extra_account_codes: tuple[str, ...] | frozenset[str] = (),
    extra_refusal_codes: tuple[str, ...] | frozenset[str] = (),
) -> TurnOutcome:
    """把派工回执分类成 TurnOutcome；只读分类，绝不改写或吞掉原回执。"""
    state = dispatch_state(receipt)
    code = receipt.get("error_code")
    provider_codes = {str(receipt.get(key)) for key in
                      ("error_code", "providerCode", "providerBusinessCode")}
    reason = _reason(receipt)
    rate_limited = code == RATE_LIMITED or _has_429_marker(receipt)
    model_unavailable = code in _MODEL_UNAVAILABLE_CODES or (
        state == NOT_SENT and QuotaDenial.from_receipt(receipt) is not None
    )
    # Structured exhausted or model-scoped evidence survives a generic HTTP 429.
    confirmed_model_limit = model_unavailable and (
        receipt.get("quotaKind") == "exhausted" or model_scoped_only(receipt)
    )
    status = next((str(receipt[key]).removeprefix("HTTP ") for key in _429_STATUS_KEYS
                   if key in receipt and str(receipt[key]).removeprefix("HTTP ").isdigit()), "")
    transient = (code in ("E_BACKEND_TRANSIENT", "E_NATIVE_SESSION_CLOSED", "E_NETWORK_ERROR",
                          "E_TRANSPORT_ERROR", "E_STREAM_INTERRUPTED", "E_ZCODE_GUARD_IO")
                 or (len(status) == 3 and status.startswith("5")))
    now = time.time()
    retry = _retry_after_seconds(receipt)
    reset = _reset_epoch(receipt, now)
    if retry is None and reset is not None:
        retry = reset - now

    if receipt.get("serviceAvailable") is False and receipt.get("queueCount") == 0:
        category = CATEGORY_TRANSIENT
    elif (receipt.get("isQueued") is True or "10605" in provider_codes
          or code == "E_BACKEND_QUEUED"):
        category = CATEGORY_QUEUED
    elif (rate_limited and not confirmed_model_limit) or (state == NOT_SENT and code in _ACCOUNT_HOLD_CODES):
        category = CATEGORY_RATE_LIMITED
    elif model_unavailable:
        category = CATEGORY_MODEL_UNAVAILABLE
    elif state == NOT_SENT and (code in _EXECUTOR_REFUSAL_CODES or code in extra_refusal_codes):
        category = CATEGORY_EXECUTOR_UNAVAILABLE
    elif code in _ACCOUNT_UNAVAILABLE_CODES or code in extra_account_codes:
        category = CATEGORY_ACCOUNT_UNAVAILABLE
    elif transient:
        category = CATEGORY_TRANSIENT
    elif not code and receipt.get("accepted") is not False and (
            state == COMPLETED or receipt.get("accepted") is True):
        category = CATEGORY_OK
    else:
        category = CATEGORY_TASK_FAILED
    return TurnOutcome(
        category,
        retry_after_s=retry if category in (CATEGORY_QUEUED, CATEGORY_RATE_LIMITED) else None,
        has_side_effect=has_side_effect,
        reason=reason,
        reset_at=reset if category == CATEGORY_MODEL_UNAVAILABLE else None,
        auth_invalid=code in _ACCOUNT_AUTH_INVALID_CODES,
    )
