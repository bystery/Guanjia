"""Adapter receipts and the conditions under which a request may be retried."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, NotRequired, TypedDict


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
  # 网页假完成检出（backend_browser._receipt 的 completed 分支标注）。
  # completed 回执上的 deliveryUncertain 语义="回复疑似配额/订阅提示而非任务
  # 产出"：送达与站点终态事实成立，不改 dispatchState，交主控核对后处置。
    deliveryUncertain: NotRequired[bool]
    deliveryUncertainty: NotRequired[dict]
    usage: NotRequired[dict]
    quotaObserved: NotRequired[bool]
    quotaKind: NotRequired[Literal["exhausted", "rate_limit"]]
    retryAt: NotRequired[str]
    retryAfterSeconds: NotRequired[float]
  # 三事实分离：execution 原生终态 / artifact 产物验收 / config 模型与权限配置符合性。
    facts: NotRequired[dict]

QUOTA_EXHAUSTED = "E_QUOTA_EXHAUSTED"
# 平台 429/高频限流：Class B（鉴权/风控）语义，走防风控阶梯，严禁记模型额度耗尽。
RATE_LIMITED = "E_RATE_LIMITED"
MODEL_COOLING = "E_MODEL_COOLING"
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
_FALLBACK_ERRORS = (QUOTA_EXHAUSTED, MODEL_COOLING, BACKEND_UNAVAILABLE)

# 各驱动上报的原生额度拒绝错误码拼写（workbuddy 侧已归一，见 backend_workbuddy._parse_result）。
PROVIDER_QUOTA_CODES = frozenset({"quota_exhausted", "insufficient_quota"})
# Qoder CN/QoderWork CN CLI 额度门拒绝时返回 error_code 118。
QUOTA_GATE_CODES = frozenset({118, "118"})

# 看门狗超时后迟到正常结果后缀与超时留档后缀（runner/observation/recovery 同源）。
LATE_RESULT_SUFFIX = ".normal"
TIMEOUT_BACKUP_SUFFIX = ".timeout.bak"
# 看门狗超时终态错误码集合：E_WATCHDOG_* 与 runner 实际 E_RUNNER_* 兼容。
WATCHDOG_TIMEOUT_CODES = frozenset({
    "E_WATCHDOG_IDLE_TIMEOUT", "E_WATCHDOG_MAX_TIMEOUT",
    "E_RUNNER_IDLE_TIMEOUT", "E_RUNNER_TIMEOUT",
})
# 原生会话身份未核实错误码集合（不再只认单个字面量）。
NATIVE_UNVERIFIED_CODES = frozenset({
    "E_NATIVE_RESULT_UNVERIFIED", "E_NATIVE_IDENTITY_UNVERIFIED",
    "E_NATIVE_SESSION_MISMATCH",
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
    facts = receipt.get("facts")
    execution = facts.get("execution") if isinstance(facts, dict) else None
    status = execution.get("status") if isinstance(execution, dict) else None
    if status in (FAILED, NOT_SENT, COMPLETED):
        return status
    return UNKNOWN


def settlement_state(receipt) -> str | None:
    """已定态唯一判定（在飞/GC/reap 共用）：无法定态 → None。

    failed 与真正未发送的 not_sent 都是终态证据（"not_sent 但已接单"由
    dispatch_state 折叠成 unknown，不在此定态）；新消费方必须用本函数而非
    TERMINAL_DISPATCH_STATES——后者保持派工原始词表不变。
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


# ---------------------------------------------------------------------------
# 网页假完成检出：网页执行者的"回复"可能是配额/订阅提示文案而非任务
# 产出（站点把提示当正常回复返回，回执 acceptance 照常 pass:true）。纯函数：
# 文本进 → 结果出，供 backend_browser 回执组装处调用，CLI 侧未来复用。
# ---------------------------------------------------------------------------

# 配额/订阅类提示模式（中英）。命中只是第一道保险；后三道保险见
# QUOTA_PROMPT_MIN_SHARE（占比门）、QUOTA_PROMPT_SHORT_REPLY_CHARS（短回复
# 兜底）与 _quota_trailing_canned（结尾罐头规则）——命中 ∧ 任一门才判"疑似"，
# 模型正常回复里"提到"配额一词绝不触发。matchedPattern 取表内首个命中的稳定
# 名（表序即优先级）。
_QUOTA_PROMPT_PATTERNS: tuple[tuple[str, "re.Pattern[str]"], ...] = (
  # 明确额度终态（最强信号）
    ("quota_reached",
     re.compile(r"quota\s*(?:has\s+been\s+)?(?:reached|exhausted|exceeded|used\s*up)"
                r"|quota\s+(?:is\s+)?(?:over|exhausted|used\s+up|has\s+run\s+out|run\s+out)", re.I)),
    ("individual_quota", re.compile(r"individual\s+quota", re.I)),
    ("out_of_quota", re.compile(r"out\s+of\s+(?:quota|credits?|tokens?|requests?|messages?)", re.I)),
    ("limit_reached",
     re.compile(r"(?:reached|hit|exceeded)\s+(?:your|the|a|an)\s+(?:free\s+|daily\s+|monthly\s+)?"
                r"(?:usage|quota|message|token|rate|request)\s*(?:limit|cap)?", re.I)),
    ("usage_limit", re.compile(r"\b(?:usage|quota|rate)\s+limit\b", re.I)),
    ("upgrade_prompt",
     re.compile(r"upgrade\s+to\s+(?:a\s+|the\s+)?(?:paid|pro|plus|premium|super|business|team|enterprise)\b"
                r"|upgrade\s+to\s+continue", re.I)),
    ("subscription_prompt", re.compile(r"\bsubscri(?:ption|be|bed)\b", re.I)),
  # 中文
    ("cn_quota_exhausted",
     re.compile(r"(?:额度|配额|用量|使用量|使用次数|次数)(?:已经?)?"
                r"(?:耗尽|用完|用尽|用光|超限|超标|不足|告罄|已?达到?上?限|已满|满了)")),
  # 前置语序变体："已达到[今日/本月/免费]用量上限"——名词在宾语位而非主语位，
  # cn_quota_exhausted 的"名词在前"结构覆盖不到（生产漏报：该语序常与升级引导
  # 混排在同一罐头行，如"您已达到今日用量上限，请升级会员后继续"）。名词必须
  # 出现（裸"已达到上限"太泛，"并发已达到上限"类技术叙述会误伤）；仅允许日期/
  # 范围限定词插在动词与名词之间，不放开任意插入语。
    ("cn_limit_reached",
     re.compile(r"(?:您|你)?(?:已经?)?达到?"
                r"(?:今日|今天|本月|当月|本日|当日|每[日天月]|免费)?"
                r"(?:用量|使用量|使用次数|使用|额度|配额|次数)的?上?限")),
    ("cn_rate_limit", re.compile(r"限流|请求过于频繁|频率限制|速率限制|触发限速|访问过于频繁")),
    ("cn_upgrade_prompt",
     re.compile(r"(?:升级|开通|订阅)(?:到|至)?[^。！？!?\n]{0,16}"
                r"(?:会员|套餐|计划|专业版|高级版|高级功能|付费|pro|plus|premium|订阅|继续使用|解锁)", re.I)),
  # 站点告示符（最弱信号，放表尾；仍受占比门约束）
    ("warning_notice", re.compile(r"⚠")),
)

# 弱信号模式：单独出现不触发短回复兜底门。正常任务产出里这些词远比配额
# 字样常见（构建告警 "⚠ 有 2 个 warning，详见日志"、发布说明"建议升级到
# 最新版本以继续使用"），<400 字符命中即判会误伤（实际样例）；它们仍受
# 占比门约束（配额文案占回复主体 >40% 才判）。强信号（quota/limit/额度/限流
# 字样）单独出现即可走短回复门——派工语境下短文本带强配额字样几乎必是罐头提示。
_QUOTA_PROMPT_WEAK_PATTERNS = frozenset(
    {"upgrade_prompt", "subscription_prompt", "cn_upgrade_prompt", "warning_notice"})

# 第二道保险：命中片段（含命中的整句/整行）须构成回复主体——占比 >40% 才判
# 疑似。选占比门而非固定长度门的理由：占比直接度量"回复主体被配额文案占据"
# 这一语义，与绝对长度无关——32 字单行与 500 字长配额文案都能命中（固定长度
# 门在 >400 字的配额长文案上必然漏报）。片段按句子/行切分（命中片段=含命中
# 模式的整句/整行），避免关键词跨句拼占比。
# 第三道保险（短回复兜底，QUOTA_PROMPT_SHORT_REPLY_CHARS）：可见文本 <400 字符
# 且命中**强信号** → 不限占比直接判疑似。WHY：派工语境下短文本带 quota/limit/
# 额度/限流字样几乎不可能是正常产出，而站点罐头提示（单行/两行 quota 文案）恰
# 是短文本，且三段式升级引导、120 字三句话里只带一句配额提示等漏报场景
# 占比都 <40%，占比门救不回来（生产回放：32 小时会话的假完成回执
# 全部是 <400 字符的罐头提示或短叙述混排，罐头文案本就是短文本；其中低占比混排
# 一旦出现即为漏报）。弱信号（⚠/升级引导/订阅词）不触发兜底——它们在
# 正常任务产出里很常见（"⚠ 有 2 个 deprecation warning"、"建议升级到最新版本
# 以继续使用"），误伤会诱导宿主重派正常完成的任务；弱信号仍受占比门约束。
# 代价是极小概率把"短正常回复里提到配额"标为疑似——后果只是 warning 不改终态，
# 可接受；>400 字符的长回复仍走占比门防误伤（长报告里顺带一句配额占比必然很低）。
QUOTA_PROMPT_MIN_SHARE = 0.4
QUOTA_PROMPT_SHORT_REPLY_CHARS = 400
QUOTA_PROMPT_SNIPPET_CHARS = 200
_SEGMENT_SPLIT_RE = re.compile(r"[。！？!?\n\r]+")

# 第四道保险（结尾罐头规则）的末行长度上限。WHY：站点罐头提示本就是短文本
# （站点罐头提示本就是短文本），与短回复门同源取 400；超过此
# 长度的"末行"是叙述段落而非罐头行（长报告收尾引用配额词属叙述，归占比门
# 管辖），不得触发。
QUOTA_PROMPT_TRAILING_CANNED_MAX_CHARS = QUOTA_PROMPT_SHORT_REPLY_CHARS

QUOTA_PROMPT_REPLY_WARNING = (
    "回复疑似配额/订阅提示而非任务产出：核对回复全文，确属配额问题请换账号/执行者重派，不要当成功验收")


def _quota_trailing_canned(last_seg):
    """结尾罐头规则：回复最后一个非空行本身是罐头配额/订阅提示 → (模式名, 末行)。

    这类漏报的形态是「>400 字符进度叙述 + 末尾短配额行」：罐头行占比低，占比门（>40%）够不着；全文又 ≥400 字符，
    短回复门也够不着——组合盲区。罐头行的判定语义不是"占回复主体"而是"以受限
    提示收尾"，故不受占比门限制。触发三要素：
    ① 末行命中强信号模式（额度终态陈述）；
    ② 同行并存第二类提示要素（升级/订阅/⚠ 等）——罐头的标准结构是"额度终态
      陈述 + 补救引导"，叙述正文引用配额词（如"虚假限流"）只有陈述无引导；
    ③ 末行是短文本（≤ QUOTA_PROMPT_TRAILING_CANNED_MAX_CHARS）。
    末行仅弱信号不触发（与短回复门同一红线）。任何输入不抛异常。
    """
    if len(last_seg) > QUOTA_PROMPT_TRAILING_CANNED_MAX_CHARS:
        return None
    names = [name for name, pattern in _QUOTA_PROMPT_PATTERNS if pattern.search(last_seg)]
    strong = [name for name in names if name not in _QUOTA_PROMPT_WEAK_PATTERNS]
    if strong and len(names) >= 2:
        return strong[0], last_seg
    return None


def detect_quota_prompt_reply(text) -> dict | None:
    """网页假完成检出（纯函数）：None=未命中；dict=疑似配额/订阅提示。

    判定（命中 ∧ 四门任一）：① 文本命中配额/订阅类模式；其二——命中片段
    （含命中的句子/行）占可见文本主体 >40%（长回复的主保险）；其三——可见
    文本 <400 字符且命中**强信号**（quota/limit/额度/限流字样）即判疑似（短
    回复兜底，不限占比：派工语境下短文本带强配额字样几乎必是罐头提示）；其
    四——回复最后一个非空行本身是罐头提示（强信号 ∧ 同行含第二类提示要素 ∧
    末行短文本，见 _quota_trailing_canned）：站点常把配额提示追加在长任务叙述
    之后，罐头行占比低但"以受限提示收尾"即是信号。⚠/升级引导/订阅词等弱信号
    不触发后两门（防误伤正常的构建告警/升级说明）。
    只读不改文本；任何输入都不抛异常（None/非串/空 → None）。
    """
    if not isinstance(text, str):
        return None
    segments = [seg.strip() for seg in _SEGMENT_SPLIT_RE.split(text) if seg.strip()]
    if not segments:
        return None
    total = sum(len(seg) for seg in segments)
    if total <= 0:
        return None
    matched_len = 0
    first = None
    first_strong = None
    for seg in segments:
        for name, pattern in _QUOTA_PROMPT_PATTERNS:
            if pattern.search(seg):
                matched_len += len(seg)
                if first is None:
                    first = (name, seg)
                if first_strong is None and name not in _QUOTA_PROMPT_WEAK_PATTERNS:
                    first_strong = (name, seg)
                break
    if first is None:
        return None
  # 双门：长回复走占比门（防误伤长报告里偶发的配额提及）；短回复兜底只认
  # 强信号命中（低占比短混排是占比门的结构性漏报；弱信号不触发兜底，见
  # _QUOTA_PROMPT_WEAK_PATTERNS 注）。
    short_reply = total < QUOTA_PROMPT_SHORT_REPLY_CHARS and first_strong is not None
    dominant = matched_len / total > QUOTA_PROMPT_MIN_SHARE
  # 弱信号独占命中且文本 <400 字符 → 占比不可信：一句 ⚠/升级引导就能占满短
  # 回复（"构建完成。⚠ 有 2 个 warning"、"建议升级到最新版本以继续
  # 使用"），不判疑似；弱信号的占比门只在长文本上有意义（≥400 字符的报告里
  # 配额文案占主体才是真信号）。强信号独占/共现不受此限。
    if dominant and first_strong is None and total < QUOTA_PROMPT_SHORT_REPLY_CHARS:
        return None
  # 结尾罐头门：末行罐头（组合盲区）不受占比门/短回复门限制，见
  # _quota_trailing_canned。
    trailing = _quota_trailing_canned(segments[-1])
    if not (dominant or short_reply or trailing):
        return None
    if trailing is not None and not (dominant or short_reply):
      # 结尾罐头是唯一触发门：证据指向末行罐头本身，而非叙述里的首个命中。
        name, snippet = trailing
        reason = ("回复以罐头配额/订阅提示行收尾（额度终态陈述与升级/订阅等引导并存）："
                  "疑似站点在任务叙述后追加的受限提示而非任务产出")
    else:
        name, snippet = first_strong or first
        if dominant:
            reason = "回复主体（>40%）为配额/订阅类提示文本，疑似站点配额/订阅受限提示而非任务产出"
        else:
            reason = ("短回复（可见文本 <400 字符）命中配额/限流类强信号：派工语境下短文本"
                      "几乎不可能是恰好提到配额的正常产出，疑似站点罐头提示而非任务产出")
    return {"matchedPattern": name,
            "snippet": snippet[:QUOTA_PROMPT_SNIPPET_CHARS],
            "reason": reason}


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
    """三事实权威推导：旧 receipt 无 facts 时的兼容路径，不抛异常。

    execution 由 dispatch_state 派生（cancelled 是已确认终态 → failed 并注明用户停止）；
    config 用 normalize_model_id 比对请求与回读。artifact 复用既有 accept_order 验收：
    派工发生在 accept_order 之前，backend 无产物证据、不预判，故未提供 acceptance 时
    省略 artifact，从 chain.acceptance 权威派生；仅当调用方已持有 accept_order
    结果时才填 artifact（不新造核验）。
    """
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


def allows_fallback(receipt: dict) -> bool:
    return dispatch_state(receipt) == NOT_SENT and receipt.get("error_code") in _FALLBACK_ERRORS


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
    """把明确因额度拒绝的驱动回执统一归一为 E_QUOTA_EXHAUSTED。

    只认结构化额度证据：原生 provider 额度错误码（quota_exhausted /
    insufficient_quota）或 Qoder CLI 额度门 error_code 118；不对自由文本猜额度
    （自由文本如 "429 quota exceeded" 无接单证据，保持 unknown 不改派）。
    归一不改变 dispatchState 的 not_sent 门与冷却规则语义；原文保留在 rawError。
    """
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
