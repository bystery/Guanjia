"""Adapter receipts and the conditions under which a request may be retried."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, NotRequired, TypedDict

DEFAULT_PERMISSION = "fullAccess"
DIRECT_WEB_BACKENDS = ("deepseek_web", "gemini_web")


class AccountBinding(TypedDict):
    """Pool identity plus optional adapter-owned configuration references."""

    account: str
    nativeProfile: NotRequired[str]
    identityDigest: NotRequired[str]
    configSrc: NotRequired[str]
    authSource: NotRequired[str]
    seedSrc: NotRequired[str]


class ExecutionProfile(TypedDict):
    """Resolved adapter input. Product-specific auth data stays in accountEntry."""

    account: str
    accountEntry: AccountBinding
    model: str
    effort: str
    access: Literal["full", "accept-edits"]
    contextWindow: NotRequired[int]
    modelOffer: NotRequired[dict]
    managedSession: NotRequired[bool]
    nativeSessionId: NotRequired[str | None]
    # Web (reply_only) conversation continuation: order-carried conversationId
    # maps to nativeSessionId (the recorded conversation URL); targetId is the
    # recorded browser tab. NOT a managed CLI session (managedSession stays off).
    targetId: NotRequired[str | None]
    managedSessionId: NotRequired[str | None]
    managedCredentialFingerprint: NotRequired[str | None]
    managedPreviousRunId: NotRequired[str | None]
    round: NotRequired[int | None]


class EffectiveConfig(TypedDict, total=False):
    modelId: str | None
    permissionMode: str | None
    thoughtLevelReadBack: str | None
    reasoningInjected: str | None
    contextWindow: int | None


class DispatchReceipt(TypedDict):
    """Native outcome. Use not_sent only when the request is known unsent."""

    accepted: bool
    dispatchState: NotRequired[Literal["completed", "not_sent", "cancelled", "unknown", "failed"]]
    requestAccepted: NotRequired[bool]
    native_session_id: NotRequired[str | None]
    projectPath: NotRequired[str | None]
    reply: NotRequired[str]
    # 回复完整性统一契约（partialReply 严格 bool，禁字符串）
    replyComplete: NotRequired[bool]
    replySource: NotRequired[str]
    partialReply: NotRequired[bool]
    streamChars: NotRequired[int]
    error_code: NotRequired[str | int | None]
    error: NotRequired[str | None]
    effectiveConfig: NotRequired[EffectiveConfig]
    projectVerified: NotRequired[bool]
    modelVerified: NotRequired[bool]
    verification: NotRequired[dict]
    warnings: NotRequired[list[str]]
    # 已发送但本地未能证实终态，由调用方继续查询同一 runId。
    deliveryUncertain: NotRequired[bool]
    usage: NotRequired[dict]
    quotaObserved: NotRequired[bool]
    quotaKind: NotRequired[Literal["exhausted", "rate_limit"]]
    retryAt: NotRequired[str | float]
    nextResetAt: NotRequired[str | float]
    resetsAt: NotRequired[str | float]
    rateLimits: NotRequired[dict]
    validationUrl: NotRequired[str]
    retryAfterSeconds: NotRequired[float]
    # 三事实分离：execution 原生终态 / artifact 产物验收 / config 模型与权限配置符合性。
    facts: NotRequired[dict]

QUOTA_EXHAUSTED = "E_QUOTA_EXHAUSTED"
# 平台 429/高频限流标记：由统一队列按 rate_limited 短喘息处理，不计模型额度耗尽。
RATE_LIMITED = "E_RATE_LIMITED"
BACKEND_UNAVAILABLE = "E_BACKEND_UNAVAILABLE"
# 已发送但终态未在本地观察窗内证实；不是站点失败，禁止自动重发。
DELIVERY_UNCERTAIN = "E_DELIVERY_UNCERTAIN"
NOT_SENT = "not_sent"
COMPLETED = "completed"
CANCELLED = "cancelled"
UNKNOWN = "unknown"
FAILED = "failed"
# "已定态"的统一词表（单一事实源）：在飞判定/GC/查询视图共用，防三处漂移。
TERMINAL_DISPATCH_STATES = frozenset({COMPLETED, FAILED, CANCELLED})

# 各驱动上报的原生额度拒绝错误码拼写（workbuddy 侧已归一，见 backend_workbuddy._parse_result）。
PROVIDER_QUOTA_CODES = frozenset({"quota_exhausted", "insufficient_quota"})
# Qoder CN/QoderWork CN CLI 额度门拒绝时返回 error_code 118。
QUOTA_GATE_CODES = frozenset({118, "118"})

# 看门狗超时后迟到正常结果后缀与超时留档后缀（runner/observation/recovery 同源）。
WATCHDOG_TIMEOUT_CODES = frozenset({
    "E_WATCHDOG_IDLE_TIMEOUT", "E_WATCHDOG_MAX_TIMEOUT",
    "E_RUNNER_IDLE_TIMEOUT", "E_RUNNER_TIMEOUT",
})

def not_sent_refusal(code: str, **extra) -> DispatchReceipt:
    """前置拒绝的标准回执：未发出、无执行、原因在 error_code。各 backend 预检
    拒发共用一份字面量，防十处手抄各自漂移；补充字段（error/指纹等）经 kwargs 透传。"""
    return {"accepted": False, "dispatchState": NOT_SENT, "error_code": code, **extra}


def dispatch_state(receipt: DispatchReceipt) -> str:
    if receipt.get("accepted") is True:
        return COMPLETED
    state = receipt.get("dispatchState")
    if state == NOT_SENT and receipt.get("requestAccepted") is True:
        return UNKNOWN
    if state in (COMPLETED, FAILED, CANCELLED):
        # 原始终态原样采信：accepted=False + completed 是"执行终态已确认、验收
        # 未通过"（降成 unknown 会让续聊链被 E_MANAGED_RUN_NOT_RESUMABLE 卡死）；
        # failed 是驱动/收口写入的明确失败终态。
        return state
    if state == NOT_SENT:
        return NOT_SENT
    # 其余（unknown/缺失）才看 facts.execution.status：看门狗/收口补账写入的
    # 原生执行终态必须在该层生效，否则僵尸 run 永远无法定态。
    # 但已被投递边界降级为 deliveryUncertain=True 的回执绝不得被旧 facts.not_sent 还原成 not_sent。
    facts = receipt.get("facts")
    execution = facts.get("execution") if isinstance(facts, dict) else None
    status = execution.get("status") if isinstance(execution, dict) else None
    if status in (FAILED, COMPLETED):
        return status
    if status == NOT_SENT and receipt.get("deliveryUncertain") is not True:
        return status
    return UNKNOWN


def settlement_state(receipt) -> str | None:
    """已定态唯一判定（在飞/GC/reap 共用）：无法定态 → None。

    failed 与真正未发送的 not_sent 都是终态证据（"not_sent 但已接单"由
    dispatch_state 折叠成 unknown，不在此定态）；状态判稳统一调用本函数，
    TERMINAL_DISPATCH_STATES 仅保留派工原始终态词表。
    """
    if not isinstance(receipt, dict):
        return None
    state = dispatch_state(receipt)
    if state in TERMINAL_DISPATCH_STATES:
        return state
    if state == NOT_SENT and receipt.get("requestAccepted") is not True:
        return NOT_SENT
    return None


# 派工词表无 failed 态：站点终态失败落 unknown + 终态错误码（backend_browser._receipt）。
# 呈现/派生层据此与"观察失联的 unknown"分流——终态失败不得再说"任务可能仍在执行"。
SITE_TERMINAL_FAILURE_CODES = frozenset({"E_SITE_FAILED", "E_EVIDENCE_INTEGRITY"})


def site_terminal_failure(receipt) -> bool:
    return (isinstance(receipt, dict) and receipt.get("accepted") is not True
            and receipt.get("dispatchState") == UNKNOWN
            and receipt.get("error_code") in SITE_TERMINAL_FAILURE_CODES)


def delivery_uncertain(receipt) -> bool:
    """Receipt explicitly marks "sent but not locally confirmed"."""
    return (isinstance(receipt, dict)
            and receipt.get("deliveryUncertain") is True)


def verification_status(chain: dict) -> bool | None:
    """Separate independent checks from receipt of a native reply, including older runs."""
    acceptance = chain.get("acceptance") or {}
    if "verified" in acceptance:
        return acceptance["verified"]
    if acceptance.get("kind") == "native_reply_received":
        return None
    return chain.get("accepted")


def effective_model_and_effort(receipt: DispatchReceipt) -> tuple[str | None, str | None]:
    effective = receipt.get("effectiveConfig") or {}
    return effective.get("modelId"), effective.get("thoughtLevelReadBack", effective.get("reasoningInjected"))


# 已知别名登记（归一后 key → 规范归一 ID）。大小写/连字符/下划线/空白归一已覆盖
# hy4free≡hy4-free≡HY4_FREE 这类拼写差异；跨词别名仅在有目录证据时登记。
MODEL_ALIASES = {
    "defaultmodel": "auto",  # WorkBuddy 目录把 auto/default-model 同列为默认占位
}


def normalize_model_id(raw) -> str:
    """模型 ID 归一唯一权威：大小写/连字符/下划线/空白 + 已知别名映射。

    hy4free≡hy4-free；非字符串/空 → ""。配置比对与各 backend 回读比对必须用它，
    不得任意字符串相等。
    """
    if not isinstance(raw, str):
        return ""
    key = re.sub(r"[-_\s]+", "", raw.strip().casefold())
    return MODEL_ALIASES.get(key, key)


def model_config_fact(requested, observed) -> dict:
    """模型回读比对 → config 事实；未确认时给出具体缺失条件，不吞成笼统错误。"""
    if not isinstance(observed, str) or not observed.strip():
        return {"status": "unverified",
                "detail": "执行者未回读模型（effectiveConfig.modelId 缺失），无法确认模型配置是否符合要求"}
    if not isinstance(requested, str) or not requested.strip():
        return {"status": "unverified", "detail": "缺少本轮请求模型记录，无法比对模型配置是否符合要求"}
    if normalize_model_id(requested) == normalize_model_id(observed):
        return {"status": "match", "detail": f"模型回读与请求一致（请求 {requested}，回读 {observed}）"}
    return {"status": "mismatch",
            "detail": f"配置不符合要求：请求模型 {requested}，执行者回读 {observed}（归一后仍不一致）"}


def merge_config_facts(*facts: dict) -> dict:
    """合并多条配置事实：任一 mismatch 即 mismatch；否则任一 unverified 即
    unverified；全部 match 才 match。detail 去空后串联，供三事实分离展示。"""
    rows = [row for row in facts if isinstance(row, dict)]
    statuses = {row.get("status") for row in rows}
    status = ("mismatch" if "mismatch" in statuses
              else "unverified" if "unverified" in statuses else "match")
    detail = "；".join(str(row["detail"]) for row in rows if row.get("detail"))
    return {"status": status, "detail": detail}


def artifact_fact(acceptance: dict | None) -> dict:
    """适配既有 accept_order 验收结果（不另造产物核验）；未验收 → skipped。"""
    if not isinstance(acceptance, dict):
        return {"status": "skipped", "detail": "产物验收未执行（由独立验收流程核验，回执不预判）"}
    verified = acceptance.get("verified")
    if verified is True:
        count = len(acceptance.get("artifacts") or [])
        return {"status": "passed", "detail": f"产物验收通过（{count} 个产物绑定本轮）"}
    if verified is False:
        errors = acceptance.get("errors") or []
        return {"status": "failed", "detail": str(errors[0]) if errors else "产物验收未通过"}
    return {"status": "skipped", "detail": "未声明独立产物验收（仅原生回复接收）"}


def derive_facts(receipt: dict, acceptance: dict | None = None) -> dict:
    """按回执与可选验收结果推导三事实（execution / config / artifact）。"""
    state = dispatch_state(receipt)
    reply = receipt.get("reply")
    has_reply = isinstance(reply, str) and bool(reply.strip())
    if state == COMPLETED:
        # 残缺回复不能报成"完整回复已接收"：终帧正文与流式累计兜底是两种回复来源。
        partial = has_reply and (bool(receipt.get("partialReply"))
                                 or receipt.get("replyComplete") is False)
        detail = "原生终态已确认" + (
            "，回复为流式累计残缺文本（partialReply），非完整终帧正文" if partial
            else "，完整回复已接收" if has_reply else "")
        execution = {"status": "completed", "detail": detail}
    elif state == NOT_SENT:
        execution = {"status": "not_sent",
                     "detail": str(receipt.get("error_code") or receipt.get("error") or "有明确未发送证据")}
    elif state == CANCELLED:
        execution = {"status": "failed", "detail": "原生取消终态已确认（用户停止），任务未完成"}
    elif state == FAILED:
        execution = {"status": FAILED,
                     "detail": str(receipt.get("error") or receipt.get("error_code")
                                   or "原生失败终态已确认")}
    else:
        execution = {"status": "unknown",
                     "detail": str(receipt.get("error") or receipt.get("error_code")
                                   or "执行终态未确认（不视为失败，继续查询同一 runId）")}
    effective = receipt.get("effectiveConfig") or {}
    facts = {"execution": execution,
             "config": model_config_fact(receipt.get("requestedModel"), effective.get("modelId"))}
    if acceptance is not None:
        facts["artifact"] = artifact_fact(acceptance)
    return facts


@dataclass(frozen=True)
class QuotaDenial:
    retry_at: str | None = None
    retry_after_seconds: float | None = None
    error_code: str | int | None = None
    raw_error: str | None = None
    kind: str = "exhausted"

    @classmethod
    def from_receipt(cls, receipt: dict, *, include_observed: bool = False) -> QuotaDenial | None:
        if receipt.get("accepted") is True:
            return None
        if dispatch_state(receipt) != NOT_SENT and not (
                include_observed and receipt.get("quotaObserved") is True):
            return None
        code = receipt.get("error_code")
        provider = isinstance(code, str) and code.lower() in PROVIDER_QUOTA_CODES
        if code != QUOTA_EXHAUSTED and not provider:
            return None
        retry_at = receipt.get("retryAt")
        seconds = receipt.get("retryAfterSeconds")
        raw = receipt.get("error") or receipt.get("rawError")
        return cls(retry_at if isinstance(retry_at, str) else None,
                   seconds if type(seconds) in (int, float) else None,
                   code if code == QUOTA_EXHAUSTED or not provider else QUOTA_EXHAUSTED,
                   raw if isinstance(raw, str) else None,
                   "rate_limit" if receipt.get("quotaKind") == "rate_limit" else "exhausted")


def normalize_quota_denial(receipt: dict) -> dict:
    """将结构化额度拒绝回执统一归一为 E_QUOTA_EXHAUSTED（不猜自由文本）。"""
    if receipt.get("accepted") is True or receipt.get("error_code") == QUOTA_EXHAUSTED:
        return receipt
    code = receipt.get("error_code")
    text = receipt.get("error")
    gate = type(code) in (str, int) and code in QUOTA_GATE_CODES
    provider = isinstance(code, str) and code.lower() in PROVIDER_QUOTA_CODES
    if not (gate or provider):
        return receipt
    state = receipt.get("dispatchState")
    if (state in (UNKNOWN, COMPLETED, CANCELLED) or receipt.get("requestAccepted") is True
            or (not gate and state != NOT_SENT and receipt.get("requestAccepted") is not False)):
        return {**receipt, "dispatchState": state if state in (COMPLETED, CANCELLED) else UNKNOWN,
                "error_code": QUOTA_EXHAUSTED, "quotaObserved": True}
    return {**receipt, "dispatchState": NOT_SENT, "error_code": QUOTA_EXHAUSTED,
            "rawError": text if isinstance(text, str) and text else None}
