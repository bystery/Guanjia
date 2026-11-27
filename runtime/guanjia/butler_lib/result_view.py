"""Return one native reply and the evidence needed for ordinary task readback."""
from __future__ import annotations

import os
from pathlib import Path

# 默认档（summary/compact）保留的回执键：原生回复、失败原因、验收结论、
# 账号/会话身份与取消证据。内部遥测（usage/effectiveConfig/quota*/retryAt/
# attempts/notification 等）只在 detail=full 暴露——默认档省上下文，但绝不
# 因此丢 reply 正文：正文原样保留，全文另给 replyFile 供回读。
_SUMMARY_RECEIPT_KEYS = (
    "accepted", "ok", "dispatchState", "error_code", "error", "detail", "reply",
    "replySource", "replyComplete", "partialReply", "streamChars",
    "warnings", "elapsed_ms",
    "backend", "account", "native_session_id", "projectPath", "cwdSource",
    "projectVerified", "modelVerified", "verification", "timeoutPhase",
    "effectiveModel", "effectiveEffort",
    "managedResume", "cancelForwarded", "cancelReason", "nativeStop",
    "replyEvidence", "stopReason", "credentialStatus",
  # 已发送但本地观察未证实：用户需要知道"不是失败、不要重派"
    "deliveryUncertain", "deliveryUncertainty", "readOnlyRecovery", "originalErrorCode",
  # 取消定态的证据（recovery.repair_cancelled_terminal 补写）随回执展示
    "cancelledUnconfirmed", "stopRequestedAt", "repairedAt",
  # 权威三事实与配置符合性随回执展示，不被压缩丢弃
    "facts", "configCompliant",
)
# chain 精简掉 notification（宿主通知回执与用户无关），保留 acceptance 验收证据。
_SUMMARY_CHAIN_KEYS = (
    "runId", "accepted", "error", "errors", "acceptance",
    "parentRunId", "needs_review", "one_line_report", "deliveryUncertain",
)
# full-only 顶层诊断块：_tool_result 只在 detail=full 构造，默认档再兜一层。
_FULL_ONLY_TOP_KEYS = ("runner", "monitor", "steerJournal")

# 网页假完成强信号：deliveryUncertain + 检出证据藏在 receipt
# 深处，宿主（上下文压缩后）只扫顶层终态字段，容易把罐头提示当任务产出验收。
# compact() 是 summary（默认档）与 compact-detail（preview() 经 compact() 复用）
# 两档的唯一组装点，在此对配额假完成回执覆盖顶层 headline——宿主不点进
# receipt，扫一眼顶层就能看到"疑似配额假完成"。措辞与 dispatch_contract.
# QUOTA_PROMPT_REPLY_WARNING 同向（核对/换账号重派，不当成功验收），但压成
# 一句话供摘要顶部。仅覆盖配额假完成（deliveryUncertainty.matchedPattern 在
# 案）：其余 deliveryUncertain（只读补证等"已发送未证实"态）的措辞由既有
# one_line_report/userAction 承担，此处不越权改写。detail=full 不压缩，
# receipt 全量证据（deliveryUncertainty/warnings）原样在，无需覆盖。
QUOTA_FAKE_COMPLETION_HEADLINE = (
    "疑似配额假完成：回复疑似配额/订阅提示而非任务产出，不要当成功验收；"
    "核对 reply 全文，确属配额问题请换账号/执行者重派")

PREVIEW_CHARS = 4000
PREVIEW_CHARS_ENV = "GUANJIA_REPLY_PREVIEW_CHARS"
PREVIEW_CHARS_MIN = 200
PREVIEW_CHARS_MAX = 200000


def preview_chars() -> int:
    """预览宽度：环境变量覆盖默认档（多路并行省上下文），越界钳到 200..200000。"""
    try:
        value = int(os.environ.get(PREVIEW_CHARS_ENV, ""))
    except (TypeError, ValueError):
        return PREVIEW_CHARS
    return max(PREVIEW_CHARS_MIN, min(PREVIEW_CHARS_MAX, value))


def _trimmed(source, keys) -> dict:
    return {key: source[key] for key in keys if key in source}


def _reply_pointer(result: dict, chain_file: str = "chain-result.json"):
    """(完整 reply, 承载它的文件名)。回执可能来自 chain 内嵌 receipt，其全文
    物理上落在 chain 文件（旧逐轮 chain-result-<n>.json 亦是）——指错文件会让
    按 replyFile 回读扑空，故来源文件名由调用方传入。"""
    chain = result.get("chain_result")
    chain = chain if isinstance(chain, dict) else {}
    for holder, name in ((result.get("receipt"), "receipt.json"),
                         (chain, chain_file),
                         (chain.get("receipt"), chain_file)):
        if not isinstance(holder, dict):
            continue
        reply = holder.get("reply")
        if isinstance(reply, str) and reply:
            return reply, name
    return None, None


def compact(result: dict, run_dir=None, *, chain_file: str = "chain-result.json") -> dict:
    """默认档：保留完整 reply（不截断）+ replyFile/replyChars，删内部遥测。
    顶层 facts/headline/userAction 等调用方键原样透传——唯一例外：配额假完成
    （deliveryUncertain + deliveryUncertainty.matchedPattern 在案）回执的顶层
    headline 改写为强信号 QUOTA_FAKE_COMPLETION_HEADLINE（调用方的"已完成"
    措辞在假完成场景是误导，见其上注释）。"""
    out = {key: value for key, value in result.items()
           if value is not None and key not in _FULL_ONLY_TOP_KEYS}
    chain = result.get("chain_result")
    chain = chain if isinstance(chain, dict) else {}
    receipt = result.get("receipt")
    receipt = receipt if isinstance(receipt, dict) else chain.get("receipt")
    if isinstance(receipt, dict):
        trimmed = _trimmed(receipt, _SUMMARY_RECEIPT_KEYS)
        if trimmed:
            out["receipt"] = trimmed
        else:
            out.pop("receipt", None)
        uncertainty = receipt.get("deliveryUncertainty")
        if receipt.get("deliveryUncertain") is True and isinstance(uncertainty, dict) \
                and uncertainty.get("matchedPattern"):
            out["headline"] = QUOTA_FAKE_COMPLETION_HEADLINE
    if chain:
        trimmed_chain = _trimmed(chain, _SUMMARY_CHAIN_KEYS)
      # receipt 与 chain_result.receipt 是同一份回执的复读——默认档
      # 顶层已有 receipt 时，chain 内嵌副本整个去掉（acceptance/runId 仍保留）。
        if isinstance(receipt, dict) and receipt:
            trimmed_chain.pop("receipt", None)
  # compact 的 receipt 可能取自 chain 内嵌回执：正文/会话标识顺着带出来，
  # 用户仍能在默认档直接读到回复与续聊句柄。
        if not (isinstance(receipt, dict) and receipt.get("reply")) and chain.get("reply"):
            trimmed_chain["reply"] = chain["reply"]
        if not (isinstance(receipt, dict) and receipt.get("native_session_id")) \
                and chain.get("native_session_id"):
            trimmed_chain["native_session_id"] = chain["native_session_id"]
        if trimmed_chain:
            out["chain_result"] = trimmed_chain
        else:
            out.pop("chain_result", None)
    reply, source = _reply_pointer(result, chain_file)
    if reply:
        out["replyChars"] = len(reply)
        if run_dir is not None:
            out["replyFile"] = str(Path(run_dir) / source)
    return out


def preview(result: dict, *, run_dir, chars: int | None = None,
            chain_file: str = "chain-result.json") -> dict:
    """多路并行时回复只留预览（唯一允许截断的档），全文按 replyFile 回读。"""
    limit = preview_chars() if chars is None else chars
    out = compact(result, run_dir=run_dir, chain_file=chain_file)
    receipt = out.get("receipt")
    chain = out.get("chain_result")
    if isinstance(receipt, dict):
        receipt.pop("reply", None)
        if not receipt:
            out.pop("receipt", None)
    if isinstance(chain, dict):
        chain.pop("reply", None)
        if not chain:
            out.pop("chain_result", None)
    reply, source = _reply_pointer(result, chain_file)
    if reply:
        out["replyPreview"] = reply[:limit] + ("…" if len(reply) > limit else "")
        out["replyChars"] = len(reply)
        out["replyTruncated"] = len(reply) > limit
        out["replyOmittedChars"] = max(0, len(reply) - limit)
        out["replyFile"] = str(Path(run_dir) / source)
    else:
        out.pop("replyChars", None)
        out.pop("replyTruncated", None)
        out.pop("replyOmittedChars", None)
        out.pop("replyFile", None)
    return out