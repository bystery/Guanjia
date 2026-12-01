"""统一执行结局数据契约：后端回执归一为五类 TurnOutcome（只分类，不改写回执）。
ok=执行成功完成；model_unavailable=模型额度耗尽/不可用（硬失败）。
rate_limited=429 限流，可带 retry_after_s 短喘息；account_unavailable=账号鉴权失效或不可用。
task_failed=其余普通失败/取消/超时/路径错误。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime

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
CATEGORY_TASK_FAILED = "task_failed"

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
    CATEGORY_TASK_FAILED,
})

# 明确判为"模型不可用"的原生错误码（额度/模型级拒绝，硬失败）。
_MODEL_UNAVAILABLE_CODES = frozenset({
    QUOTA_EXHAUSTED,             # E_QUOTA_EXHAUSTED
    "E_ACCOUNT_MODEL_UNAVAILABLE",
    "E_MODEL_NOT_ALLOWED",
})

# 明确判为"账号不可用"的原生错误码（各后端特有码由 Backend.account_unavailable_codes 注入）。
_ACCOUNT_UNAVAILABLE_CODES = frozenset({
    "E_ACCOUNT_AUTH_REQUIRED",
    "E_ACCOUNT_UNAVAILABLE",
    "E_ACCOUNT_IDENTITY_UNVERIFIED",
    "E_MANAGED_ACCOUNT_CHANGED",
})

# 回执中明确的 429 限流标记值（HTTP 态码/错误码字面量）。
_429_VALUES = frozenset({429, "429", "HTTP 429"})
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

    def __post_init__(self) -> None:
        if self.category not in ALL_CATEGORIES:
            raise ValueError(f"unknown category: {self.category!r}")
        value = self.retry_after_s
        if value is not None and (isinstance(value, bool)
                                  or not isinstance(value, (int, float)) or value <= 0):
            raise ValueError(f"retry_after_s must be None or a positive number, got {value!r}")


def _has_429_marker(receipt: dict) -> bool:
    """回执是否携带明确的 429/限流标记（结构化字段，非自由文本猜测）。"""
    if receipt.get("error_code") in _429_VALUES:
        return True
    if any(receipt.get(key) in _429_VALUES for key in _429_STATUS_KEYS):
        return True
    if receipt.get("quotaKind") == "rate_limit":
        return True
    return any(receipt.get(key) is True for key in _429_FLAG_KEYS)


def _retry_after_seconds(receipt: dict) -> float | None:
    """按约定顺序取首个可转 float 且 >0 的重试秒数；无秒数字段时回落解析
    ISO 时间戳 retryAt（真实后端只透出 retryAt 时的唯一可用退避证据）。"""
    for key in _RETRY_AFTER_KEYS:
        if key not in receipt:
            continue
        try:
            value = float(receipt[key])
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    retry_at = receipt.get("retryAt")
    if not isinstance(retry_at, str) or not retry_at.strip():
        return None
    try:
        moment = datetime.fromisoformat(retry_at.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None  # 与数值键同口径：不可解析的退避证据按缺失处理，不编造
    remaining = moment - time.time()
    return remaining if remaining > 0 else None


def _reason(receipt: dict) -> str:
    """从 error/detail/error_code 取一句可读原因，压成单行并限长 300。"""
    for key in _REASON_KEYS:
        value = receipt.get(key)
        if value is None:
            continue
        text = " ".join(str(value).strip().split())
        if text:
            return text[:_REASON_MAX_CHARS]
    return ""


def outcome_from_receipt(
    receipt: dict,
    *,
    has_side_effect: bool = False,
    extra_account_codes: tuple[str, ...] | frozenset[str] = (),
) -> TurnOutcome:
    """把派工回执分类成 TurnOutcome；只读分类，绝不改写或吞掉原回执。"""
    state = dispatch_state(receipt)
    code = receipt.get("error_code")

    # 1) 成功：无错误码、无 429 标记、未显式拒收，且终态 completed 或已接单。
    if (not code and not _has_429_marker(receipt)
            and receipt.get("accepted") is not False
            and (state == COMPLETED or receipt.get("accepted") is True)):
        return TurnOutcome(CATEGORY_OK, has_side_effect=has_side_effect, reason=_reason(receipt))

    # 2) 模型不可用：模型/额度级硬拒绝码，或未发送且被 QuotaDenial 证实为额度拒绝。
    if code in _MODEL_UNAVAILABLE_CODES or (
            state == NOT_SENT and QuotaDenial.from_receipt(receipt)):
        return TurnOutcome(CATEGORY_MODEL_UNAVAILABLE, has_side_effect=has_side_effect,
                           reason=_reason(receipt))

    # 3) 限流：E_RATE_LIMITED 码或明确 429 标记；提取可用重试秒数供短喘息。
    if code == RATE_LIMITED or _has_429_marker(receipt):
        return TurnOutcome(CATEGORY_RATE_LIMITED, retry_after_s=_retry_after_seconds(receipt),
                           has_side_effect=has_side_effect, reason=_reason(receipt))

    # 4) 账号不可用：鉴权失效/账号不可用。
    if code in _ACCOUNT_UNAVAILABLE_CODES or (extra_account_codes and code in extra_account_codes):
        return TurnOutcome(CATEGORY_ACCOUNT_UNAVAILABLE, has_side_effect=has_side_effect,
                           reason=_reason(receipt))

    # 5) 其余（普通失败/取消/超时/路径错误/E_CANCELLED_*）统一落 task_failed。
    return TurnOutcome(CATEGORY_TASK_FAILED, has_side_effect=has_side_effect,
                       reason=_reason(receipt))
