"""Register browser consultation executors against the common dispatch contract.

Delegates orchestration to ``web_browser.lifecycle.ChatLifecycle``, owns tab
resolution, evidence persistence, DispatchReceipt mapping, and ``recover_run``.
"""

from __future__ import annotations

import asyncio
import re
import traceback
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from functools import partial
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlsplit

from . import runs_store
from .runtime_config import data_dir as _data_dir
from .backend_runtime import (LOCAL_WAIT_MESSAGE, LOCAL_WAIT_UNCONFIRMED, NODE,
                              Backend, CatalogPolicy, ModelDiscovery)
from .dispatch_contract import (BACKEND_UNAVAILABLE, CANCELLED, COMPLETED, NOT_SENT, UNKNOWN,
                                QUOTA_PROMPT_REPLY_WARNING, DispatchReceipt, ExecutionProfile,
                                detect_quota_prompt_reply)
from .web_browser import deepseek, gemini, transport
from .web_browser.cdp_stream import (CdpError, CommandTimeout, ConditionContractError,
                                     SessionClosed)
from .web_browser.evidence import EvidenceStore, build_evidence_payload, sanitize_text
from .web_browser.identity import sha256_text
from .web_browser.journal import RECONCILABLE_STATES, SCHEMA_JOURNAL, SendJournal
from .web_browser.lifecycle import (STATUS_BLOCKED, STATUS_FAILED, STATUS_FINISHED,
                                    STATUS_INTERRUPTED, STATUS_OBSERVATION_UNKNOWN,
                                    ChatLifecycle, LifecycleResult)
from .storage import site_lock

_MODEL = "product-default"

# Journal states whose outcome is already final on disk: recovery needs ZERO
# browser operations (cached reply / recorded terminal failure or interruption).
_NO_TAB_STATES = ("observed", "failed", "interrupted")

# site_id (journal) -> adapter class, for reconnecting the ORIGINAL tab on recovery.
# Public contract: the MCP layer (guanjia_stop) reads adapter capabilities here.
SITE_ADAPTERS = {"deepseek": deepseek.DeepSeekAdapter,
                 "gemini": gemini.GeminiAdapter}


def inline_attachment_contract_text() -> str:
    """网页执行者附件契约文案（单一事实源：数值与通路取自各适配器
    upload_capability 声明与 ChatLifecycle 公开内联预算常量，接口层不复写
    数值、防漂移）。供 MCP schema 的 attachments description 与使用文档引用；
    未声明任何附件通路的站点不出现在文案里。"""
    clauses: list[str] = []
    for site, adapter_cls in SITE_ADAPTERS.items():
        cap = getattr(adapter_cls, "upload_capability", None)
        cap = cap if isinstance(cap, dict) else {}
        parts: list[str] = []
        if cap.get("native_upload") is True:
            native = "材料经站点原生上传（类型以页面活体 accept 清单为准）"
            if cap.get("inline_text") is True:
                native += "；上传入口未挂载时自动回退内联"
            parts.append(native)
        if cap.get("inline_text") is not True:
            if parts:
                clauses.append("%s：%s" % (site, "；".join(parts)))
            continue
        limit = int(cap.get("inline_text_max_total_bytes")
                    or ChatLifecycle.INLINE_TEXT_MAX_TOTAL_BYTES)
        parts.append("回退/纯内联通路：文本材料随正文内联送达，≤%d 个文件、"
                     "总量 ≤%dKB、后缀须在纯文本白名单内（该预算属粘贴通路，"
                     "非站点限制）"
                     % (ChatLifecycle.INLINE_TEXT_MAX_FILES, limit // 1024))
        clauses.append("%s：%s" % (site, "；".join(parts)))
    return "；".join(clauses)

# CDP target ids are opaque [A-Za-z0-9_-] tokens; anything else is rejected before
# it can reach a /json/ URL or a devtools WS path (order-carried value = untrusted).
_TARGET_ID_RE = re.compile(r"[a-zA-Z0-9_-]+")


class RecoverError(RuntimeError):
    """recover_run precondition failure — an explicit error, never a fabricated
    receipt (no journal / not a web run / unknown site)."""

    def __init__(self, error_code: str, message: str):
        super().__init__(message)
        self.error_code = error_code


def _availability() -> dict:
    # 两家网页执行者共用同一调试端口；去重由 transport 的短 TTL 单飞探测统一负责。
    ready = transport.browser_ready()
    return {"available": ready, "reason": "本机浏览器调试端口已连接" if ready else "未连接本机浏览器调试端口"}


def _discover_web(_pool: list) -> ModelDiscovery:
    """Expose one routing sentinel; never inspect the site's model menus.

    This is an internal dispatch selector, not evidence of a site model.
    Model choice and thinking settings stay entirely under the user's web UI.
    """
    return ModelDiscovery([{"id": _MODEL, "name": "网页当前设置", "selectable": True,
                            "offers": [{"account": "default", "nativeId": _MODEL,
                                        "evidence": "routing_default", "selectable": True}]}],
                          0, "web_routing_default", [])


# ---------------------------------------------------------------------------
# diagnostics helpers (⑧: accurate type + stage + sanitized cause + file path)
# ---------------------------------------------------------------------------

def _classify(exc: Exception) -> str:
    """Stable error_code for a transport/lifecycle exception (never a bare pass)."""
    if isinstance(exc, TimeoutError):
  # builtin TimeoutError subclasses OSError (PEP 3151) — asyncio.timeout raises
  # it, so this branch must precede the OSError branch to stay reachable;
  # otherwise a page-load timeout is misreported as "executor unavailable".
        return "E_BROWSER_TIMEOUT"
    if isinstance(exc, (OSError, HTTPException, ValueError)):
  # transport debug_port/open_tab raise ValueError for an invalid port/target
        return BACKEND_UNAVAILABLE
    if isinstance(exc, SessionClosed):
        return "E_BROWSER_SESSION_CLOSED"
    if isinstance(exc, CommandTimeout):
        return "E_BROWSER_COMMAND_TIMEOUT"
    if isinstance(exc, ConditionContractError):
        return "E_BROWSER_CONTRACT"
    if isinstance(exc, CdpError):
        return "E_BROWSER_CDP"
    return "E_BROWSER_INTERNAL"


def _write_diag(evidence: EvidenceStore, stage: str, exc: Exception) -> str:
    """Append the FULL sanitized cause to diagnostics.log; return its path."""
    evidence.log(f"stage={stage}\n{''.join(traceback.format_exception(exc)).rstrip()}")
    return str(evidence.path("diagnostics.log"))


def _safe_error(stage: str, exc: Exception) -> str:
    """Receipt-facing cause: error type + stage + sanitized, length-bounded text.

    Sensitive page content is never dumped verbatim into the receipt; the full
    sanitized detail lives in diagnostics.log (local controlled directory).
    """
    raw = "%s: %s" % (type(exc).__name__, exc)
    return "stage=%s %s" % (stage, sanitize_text(raw)[:400])


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


# ---------------------------------------------------------------------------
# tab resolution + lifecycle consultation (①②⑦)
# ---------------------------------------------------------------------------

async def _tab_alive(port: int, target_id: str, origin: str, evidence: EvidenceStore) -> bool:
    """Liveness probe for a RECORDED tab (resume/continue). A dead tab is not an
    error to swallow silently — it is logged, and the caller falls back to
    opening the recorded conversation URL fresh."""
    tab = transport.BrowserTab(port, target_id, origin)
    try:
        async with tab:
            await tab.wait_for_origin()
        return True
    except Exception as exc:  # probe only: logged, then fall back to a fresh tab
        evidence.log("recorded tab %s unreachable (%s: %s); reopening conversation URL"
                     % (target_id, type(exc).__name__, exc))
        return False


async def _consult(adapter_class, port: int, conversation_url: str, recorded_target_id,
                   prompt: str, request_id: str, evidence: EvidenceStore,
                   timeout_s, resume: bool, tab_info: dict, *, attachments=None):
    """Resolve the tab (reuse recorded when alive, else open the conversation),
    then drive ChatLifecycle. ``tab_info`` is updated in place so the caller's
    cleanup knows exactly which tab we opened (①: only temporary tabs close)."""
    with ExitStack() as interaction, ExitStack() as conversation:
        chat_id = adapter_class.chat_id_from_url(conversation_url)
        if chat_id:
            _lock_conversation(conversation, adapter_class.site_id, chat_id, evidence)
        if not resume:
            interaction.enter_context(_site_dispatch_lock(adapter_class.site_id, evidence))
        return await _consult_tab(
            adapter_class, port, conversation_url, recorded_target_id, prompt, request_id,
            evidence, timeout_s, resume, tab_info, interaction, conversation, chat_id, attachments=attachments,
        )


async def _consult_tab(adapter_class, port: int, conversation_url: str, recorded_target_id,
                       prompt: str, request_id: str, evidence: EvidenceStore,
                       timeout_s, resume: bool, tab_info: dict, interaction: ExitStack,
                       conversation: ExitStack, chat_id: str | None, *, attachments=None):
    origin = _origin(conversation_url)
    target_id = None
    if recorded_target_id and await _tab_alive(port, recorded_target_id, origin, evidence):
        target_id = recorded_target_id  # reconnect the ORIGINAL tab (no new tab)
    opened = False
    if target_id is None:
        target_id = transport.open_tab(port, conversation_url)
        opened = True
    tab_info["target_id"] = target_id
    tab_info["opened"] = opened

    tab = transport.BrowserTab(port, target_id, origin)
    async with tab:
        await tab.wait_for_origin()
        adapter = adapter_class(tab, target_url=conversation_url, target_id=target_id)
  # timeout_s=None -> completion-driven (math.inf inside the core); the
  # per-probe CDP budgets still apply. No fixed blind sleep.
        def finish_interaction(journal: SendJournal) -> None:
            identity = {**journal.data["identity"], "port": port, "targetId": target_id}
            journal.update(identity=identity)
            if identity.get("chatId") and not chat_id:
                _lock_conversation(conversation, adapter.site_id, identity["chatId"], evidence)
            interaction.close()

        lc = ChatLifecycle(adapter, evidence=evidence, timeout_s=timeout_s, interval_s=0.4,
                           on_bound=finish_interaction)
        if resume:
  # ② reconcile the original chat by identity; NEVER resends.
            return await lc.recover(prompt=prompt, request_id=request_id)
  # continue 模式的会话身份钉子：期望 chatId 由适配器从记录的会话 URL 解析；
  # 新对话（基址 /app）解析为 None，生命周期层自然跳过该门。
  # Authorized materials reach the lifecycle upload entry; empty keeps
  # the plain call so the attachments=None default stays compatible.
        if attachments:
            return await lc.run(prompt, request_id=request_id,
                                attachments=list(attachments),
                                expected_chat_id=chat_id)
        return await lc.run(prompt, request_id=request_id,
                            expected_chat_id=chat_id)


_SITE_LOCK_TIMEOUT_S = 600.0
# 查询侧对账处于 MCP 同步工具循环内，需短超时防止阻塞宿主工具调用；全新派工仍用 600s/480s
_RECONCILE_LOCK_TIMEOUT_S = 5.0
_RECONCILE_OBSERVE_TIMEOUT_S = 15.0

class _SiteLockTimeout(TimeoutError):
    """区分 site_lock 排队超时与 consult 执行期超时（后者交由 _classify 处理）。"""


def _lock_conversation(stack: ExitStack, site: str, chat_id: str,
                       evidence: EvidenceStore | None = None) -> None:
    key = sha256_text(chat_id)
    path = _data_dir() / "locks" / f"web-{site}-{key}.lock"
    try:
        stack.enter_context(site_lock(path, timeout_s=0))
    except TimeoutError as exc:
        if evidence is not None:
            evidence.log("conversation lock busy: %s" % exc)
        raise _SiteLockTimeout(str(exc)) from exc


@contextmanager
def _site_dispatch_lock(site: str, evidence: EvidenceStore):
    """Serialize page input only, releasing the site after the turn is bound."""
    lock_path = _data_dir() / "locks" / ("web-%s.lock" % site)
    with ExitStack() as lock:
        try:
            lock.enter_context(site_lock(lock_path, timeout_s=_SITE_LOCK_TIMEOUT_S))
        except TimeoutError as exc:
            evidence.log("site interaction lock timeout: %s" % exc)
            raise _SiteLockTimeout(str(exc)) from exc
        yield


async def _recover_no_tab(evidence: EvidenceStore, journal: SendJournal, request_id: str):
    """Cached/terminal recovery with ZERO browser operations. The core's
    _cached_reply / recorded-terminal branches never touch the adapter, so a
    null adapter is honest here (no tab is opened, nothing is resent)."""
    lc = ChatLifecycle(None, evidence=evidence, journal_path=journal.path)
    return await lc.recover(journal, request_id=request_id)


def _record_port(journal_path: Path, port, target_id=None) -> None:
    """Persist the debug port + the tab actually used into the journal identity
    so recover_run reconnects the ORIGINAL tab even when the environment port
    changes or a dead recorded tab was reopened. No journal yet (blocked before
    prepared) -> nothing to record."""
    if port is None and not target_id:
        return
    journal = SendJournal.load(journal_path)
    if journal is None:
        return
    if target_id:
        journal.record_identity(target_id=target_id)
    ident = journal.data.get("identity") or {}
    if port is not None and ident.get("port") != port:
        journal.update(identity={**ident, "port": port})


def _previous_record(run_dir: Path, profile: ExecutionProfile):
    """Recorded targetId from the previous run (continue mode without an explicit
    targetId). Only reused when it matches the EXPLICIT conversation reference —
    we never guess which conversation to continue (⑦)."""
    prev = profile.get("managedPreviousRunId")
    native = profile.get("nativeSessionId")
    if not prev or not native:
        return None
    journal = SendJournal.load(run_dir.parent / str(prev) / "browser" / "journal.json")
    if journal is None:
        return None
    ident = journal.data.get("identity") or {}
    if ident.get("chatUrl") != native:
        return None  # recorded conversation differs from the requested one -> do not reuse
    return ident.get("targetId") or None


# ---------------------------------------------------------------------------
# verbatim prompt integrity (④)
# ---------------------------------------------------------------------------

def _verbatim_error(evidence: EvidenceStore, journal_path: Path, prompt: str):
    """Prove the prompt was persisted byte-exact after a fresh send.

    The persisted prompt may be legitimately augmented by inline attachments,
    so the baseline is the journal's recorded sha of the ACTUAL sent prompt,
    not the original goal; type_prompt already verified the editor readback.
    """
    journal = SendJournal.load(journal_path)
    if journal is None:
        return None  # nothing was persisted (blocked before prepared) — nothing to verify
    recorded = (journal.data.get("prompt") or {}).get("sha256")
    stored = evidence.read_prompt()
    if stored is not None:
        if recorded and sha256_text(stored) != recorded:
            return "E_PROMPT_VERBATIM_MISMATCH"
        return None
    if recorded and recorded != sha256_text(prompt):
        return "E_PROMPT_VERBATIM_MISMATCH"
    return None


# ---------------------------------------------------------------------------
# evidence persistence for non-finished outcomes (⑥)
# ---------------------------------------------------------------------------

def _persist_outcome(evidence: EvidenceStore, result, journal_path: Path) -> None:
    """Ensure evidence.json always records the outcome. The core already writes
    the six artifacts on a finished run; for failed/interrupted/unknown/blocked
    we persist the terminal criteria + identity (sanitized) and any partial
    reply verbatim, so the run is always recoverable/auditable."""
    journal = SendJournal.load(journal_path)
    data = journal.to_dict() if journal is not None else {}
    if result.status != STATUS_FINISHED:
  # Partial reply (verbatim) for a non-finished outcome. Finished runs —
  # fresh OR cached recovery — keep the core's artifacts untouched (a
  # cached result carries no raw_html, so rewriting would erase reply.html).
        if result.reply_text or result.raw_html:
            evidence.write_reply(result.reply_text or "", result.raw_html or "")
  # ⑧ never swallow the cause: record the classified outcome + sanitized
  # error in diagnostics.log for every non-finished run (the core only
  # logs the unknown branch; blocked/failed/interrupted are logged here).
        evidence.log("outcome status=%s error_code=%s error=%s"
                     % (result.status, result.error_code, result.error or ""))
        evidence.write_evidence(build_evidence_payload(
            data, status=result.status, reply_sha256=result.reply_sha256 or "",
            reply_length=len(result.reply_text or ""),
            content_preserved=bool(result.content_preserved),
            terminal=result.site_terminal or {}, identity=result.assistant_message or {}))


# ---------------------------------------------------------------------------
# status mapping (⑤) + tab-close decision (①)
# ---------------------------------------------------------------------------

def _close_decision(status, opened: bool, journal) -> bool:
    """Only close a tab we opened once terminal or proven not sent."""
    if not opened:
        return False
    if status in (STATUS_FINISHED, STATUS_FAILED, STATUS_INTERRUPTED):
        return True  # completed / site-terminal -> release temp tab
    if status == STATUS_OBSERVATION_UNKNOWN:
        return False  # preserve tab + targetId + generation
  # blocked: close only when the journal proves nothing was submitted
    if journal is None or not journal.may_have_sent:
        return True
    return False


def _reply_integrity(text: str | None, *, complete: bool, source: str = "dom") -> dict:
    """构建统一的回复完整性字段。"""
    reply = text if isinstance(text, str) else ""
    if complete:
        return {"reply": reply, "replySource": source, "replyComplete": True,
                "partialReply": False, "streamChars": len(reply)}
    if reply:
        return {"reply": reply, "replySource": source, "replyComplete": False,
                "partialReply": True, "streamChars": len(reply)}
    return {"reply": "", "replySource": "none", "replyComplete": False,
            "partialReply": False, "streamChars": 0}


def _receipt(result, evidence: EvidenceStore, journal_path: Path) -> DispatchReceipt:
    """Map a LifecycleResult to a DispatchReceipt."""
    ident = result.identity or {}
    chat_url = ident.get("chatUrl") or ""
    common = {"native_session_id": chat_url or None,
              "browserEvidenceDir": str(evidence.dir)}
    if getattr(result, "warnings", None):
        common["warnings"] = result.warnings
    status = result.status

    if status == STATUS_FINISHED:
        # Empty extracted text with intact raw HTML (e.g., formula/table/code replies) is valid.
        receipt = {"accepted": True, "dispatchState": COMPLETED, "requestAccepted": True,
                   **_reply_integrity(result.reply_text, complete=True),
                   "contentPreserved": bool(result.content_preserved), **common}
        quota_warning = detect_quota_prompt_reply(result.reply_text)
        if quota_warning is not None:
            receipt["warnings"] = [*(common.get("warnings") or []), {
                "code": "W_QUOTA_PROMPT_REPLY", "message": QUOTA_PROMPT_REPLY_WARNING, **quota_warning,
            }]
            evidence.log("quota-prompt suspected: pattern=%s snippet=%r"
                         % (quota_warning["matchedPattern"], quota_warning["snippet"]))
        return receipt

    if status == STATUS_OBSERVATION_UNKNOWN:
  # incomplete / delivery unknown: remote may still be generating. Keep the
  # tab; the cursor + journal allow a later resume that never resends.
        uncertain = bool(getattr(result, "delivery_uncertain", False))
        code = ("E_DELIVERY_UNCERTAIN" if uncertain
                else (result.error_code or LOCAL_WAIT_UNCONFIRMED))
        receipt = {"accepted": False, "dispatchState": UNKNOWN,
                   "requestAccepted": bool(result.send_state.get("nativeAccepted", False)),
                   **_reply_integrity(result.reply_text, complete=False),
                   "error_code": code,
                   "error": result.error or LOCAL_WAIT_MESSAGE,
                   "diagnostics": str(evidence.path("diagnostics.log")), **common}
        if uncertain:
        # 已发送但本地未能证实：不是站点失败，也绝不是可重派；只允许只读补证。
            receipt.update({"deliveryUncertain": True, "readOnlyRecovery": True,
                            "originalErrorCode": result.error_code or ""})
        return receipt

    if status == STATUS_FAILED:
        return {"accepted": False, "dispatchState": UNKNOWN, "requestAccepted": True,
                **_reply_integrity(result.reply_text, complete=False),
                "error_code": result.error_code or "E_SITE_FAILED",
                "error": result.error or "网页明确报告本轮失败",
                "diagnostics": str(evidence.path("diagnostics.log")), **common}

    if status == STATUS_INTERRUPTED:
  # 取消/中断的已生成内容如实随回执返回（reply 可能是部分文本）；
  # 空文本（未及产出任何内容）不打进回执，交由 journal/evidence 对账。
        return {"accepted": False, "dispatchState": CANCELLED, "requestAccepted": True,
                **_reply_integrity(result.reply_text, complete=False),
                "error_code": result.error_code or "E_GENERATION_INTERRUPTED",
                "error": result.error or "网页生成被明确中断",
                "diagnostics": str(evidence.path("diagnostics.log")), **common}

  # blocked: proven-not-sent -> not_sent (a fresh run may send); otherwise the
  # journal may already have reached the site -> unknown (needs recovery).
    journal = SendJournal.load(journal_path)
    sent = journal is not None and journal.may_have_sent
    if result.resend_allowed or not sent:
        state, accepted_flag = NOT_SENT, False
    else:
        state = UNKNOWN
        accepted_flag = bool(journal.data.get("acceptedAt") or journal.data.get("state") in ("native_accepted", "observing", "observed"))
    return {"accepted": False, "dispatchState": state, "requestAccepted": accepted_flag,
            **_reply_integrity(getattr(result, "reply_text", ""), complete=False),
            "error_code": result.error_code or "E_BROWSER_BLOCKED",
            "error": result.error or "网页咨询被拒绝",
            "diagnostics": str(evidence.path("diagnostics.log")), **common}


def _exception_receipt(
    evidence: EvidenceStore,
    journal_path: Path,
    stage: str,
    exc: Exception,
    *,
    recovered: bool = False,
    include_partial: bool = False,
) -> tuple[str, DispatchReceipt]:
    diag_path = _write_diag(evidence, stage, exc)
    journal = SendJournal.load(journal_path)
    sent = journal is not None and journal.may_have_sent
    partial = evidence.read_reply() if include_partial else None
    extra = _reply_integrity(partial, complete=False) if partial else {}
    if sent:
        accepted_flag = bool(
            journal.data.get("acceptedAt")
            or journal.data.get("state") in ("native_accepted", "observing", "observed")
        )
        receipt: DispatchReceipt = {
            "accepted": False,
            "dispatchState": UNKNOWN,
            "requestAccepted": accepted_flag,
            "error_code": _classify(exc),
            "error": _safe_error(stage, exc),
            "stage": stage,
            "exception": type(exc).__name__,
            "deliveryUncertain": True,
            "readOnlyRecovery": True,
            "diagnostics": diag_path,
            "native_session_id": (journal.data.get("identity") or {}).get("chatUrl"),
            "browserEvidenceDir": str(evidence.dir),
            **extra,
        }
        status = STATUS_OBSERVATION_UNKNOWN
    else:
        receipt = {
            "accepted": False,
            "dispatchState": NOT_SENT,
            "requestAccepted": False,
            "error_code": _classify(exc),
            "error": _safe_error(stage, exc),
            "stage": stage,
            "exception": type(exc).__name__,
            "diagnostics": diag_path,
            "browserEvidenceDir": str(evidence.dir),
            **extra,
        }
        status = STATUS_BLOCKED
    if recovered:
        receipt["recovered"] = True
    return status, receipt


def _cleanup_temp_tab(
    port: int | None,
    tab_info: dict,
    final_status,
    journal_path: Path,
    evidence: EvidenceStore,
) -> None:
    target_id = tab_info.get("target_id")
    if port is not None and target_id and _close_decision(
        final_status, tab_info.get("opened", False), SendJournal.load(journal_path)
    ):
        try:
            transport.close_tab(port, target_id)
            evidence.log("temporary tab %s closed (terminal outcome)" % target_id)
        except (OSError, HTTPException) as exc:
            evidence.log("close_tab failed stage=cleanup error=%s: %s" % (type(exc).__name__, exc))


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------

def _run(adapter_class, url: str, prompt: str, _cwd: Path, run_dir: Path,
         profile: ExecutionProfile, timeout_s: int | None, *, attachments=None) -> DispatchReceipt:
    directory = Path(run_dir)
    with site_lock(directory / "browser" / "observation.lock"):
        return _run_locked(adapter_class, url, prompt, directory, profile, timeout_s,
                           attachments=attachments)


def _run_locked(adapter_class, url: str, prompt: str, run_dir: Path,
                profile: ExecutionProfile, timeout_s: int | None, *, attachments=None) -> DispatchReceipt:
    # Never change or claim to verify the website's chosen model / thinking mode.
    # An explicit non-default request is refused instead of being silently ignored.
    if (profile.get("model") != _MODEL or
            profile.get("effort") not in (None, "", "product_default")):
        return {"accepted": False, "dispatchState": NOT_SENT,
                "error_code": "E_WEB_DEFAULT_ONLY",
                "error": "网页执行者仅使用网页当前设置；不接受模型或思考档参数，请移除后重派（模型与思考档请在网页界面设置）"}

    run_dir = Path(run_dir)
    evidence = EvidenceStore(run_dir)  # ⑥ creates run_dir/browser/
    journal_path = evidence.journal_path
    request_id = run_dir.name
    stage = "init"
    port = None
    tab_info = {"target_id": None, "opened": False}
    final_status = None

    try:
        stage = "debug_port"
        port = transport.debug_port()

        existing = SendJournal.load(journal_path)
        resume = existing is not None and existing.may_have_sent

  # ② terminal/cached journals recover with ZERO browser operations.
        if resume and existing.state in _NO_TAB_STATES:
            stage = "recover_cached"
            evidence.log("cached/terminal recovery state=%s (zero browser ops, no resend)" % existing.state)
            result = asyncio.run(_recover_no_tab(evidence, existing, request_id))
            final_status = result.status
            _persist_outcome(evidence, result, journal_path)
            return _receipt(result, evidence, journal_path)

  # ⑦ resolve mode + recorded conversation/target. Web continuation is
  # order-driven: conversationId arrives as profile nativeSessionId, with
  # an optional explicit targetId (else the previous run's recorded tab).
  # continueFrom/managedSession never apply (reply_only, managed_run=None).
        recorded_target = None
        if resume:
            mode = "resume"
            ident = existing.data.get("identity") or {}
            conversation_url = ident.get("chatUrl") or url
            recorded_target = ident.get("targetId")  # reconnect the ORIGINAL tab
        elif profile.get("nativeSessionId"):
            mode = "continue"
            conversation_url = profile["nativeSessionId"]  # the RECORDED conversationId
            if _origin(conversation_url) != _origin(url):
                return {"accepted": False, "dispatchState": NOT_SENT,
                        "error_code": "E_CONVERSATION_ORIGIN_MISMATCH",
                        "error": "conversationId 与执行者站点不同源，拒绝继续对话（未开 tab、未发送）",
                        "browserEvidenceDir": str(evidence.dir)}
            target = profile.get("targetId")
            if target is not None and target != "":
                if not isinstance(target, str) or not _TARGET_ID_RE.fullmatch(target):
                    return {"accepted": False, "dispatchState": NOT_SENT,
                            "error_code": "E_BAD_TARGET_ID",
                            "error": "targetId 非法（须为 CDP 目标令牌），拒绝继续对话（未开 tab、未发送）",
                            "browserEvidenceDir": str(evidence.dir)}
                recorded_target = target
            else:
                recorded_target = _previous_record(run_dir, profile)
        else:
            mode = "new"
            conversation_url = url  # fresh independent chat
        evidence.log("mode=%s conversation=%s recordedTarget=%s resume=%s"
                     % (mode, conversation_url, recorded_target, resume))

        stage = "consult"
  # 同站排队：同一站点同时只允许一个 run 驱动页面（跨进程文件锁，
  # OS 在持锁进程退出时自动释放）；跨站不受影响。排队超时 → 诚实回执。
        site = getattr(adapter_class, "site_id", "") or "web"
        try:
            result = asyncio.run(_consult(adapter_class, port, conversation_url, recorded_target,
                                          prompt, request_id, evidence, timeout_s, resume, tab_info,
                                          attachments=attachments))
        except _SiteLockTimeout:
  # 只拦截排队超时（锁从未获得 = 确实未开页面、未发送）；consult 执行期
  # 的 TimeoutError 原样穿透，由 _classify → E_BROWSER_TIMEOUT 如实上报。
            result = LifecycleResult(ok=False, status=STATUS_BLOCKED, site=site,
                                     request_id=request_id,
                                     error_code="E_SITE_QUEUE_TIMEOUT",
                                     error="同一站点已有派工在执行，排队 %ds 未获得执行权"
                                           "（未打开页面、未发送）；跨站点派工不受影响，可稍后重试"
                                           % int(_SITE_LOCK_TIMEOUT_S))
        final_status = result.status
  # recovery reconnects by stored port/targetId (the tab actually used)
        _record_port(journal_path, port, tab_info.get("target_id"))

  # ④ verbatim prompt integrity (fresh sends only; resume reads the original).
        if not resume:
            verr = _verbatim_error(evidence, journal_path, prompt)
            if verr:
                evidence.log("prompt verbatim integrity mismatch (sha256/read-back)")
                if result.status == STATUS_FINISHED or result.reply_text:
  # 次要校验失败不得丢弃已观察到的回复：降级为 warning。
                    result = replace(result, warnings=[*result.warnings,
                                                       {"stage": "verbatim",
                                                        "error_code": verr,
                                                        "detail": "prompt 逐字校验失败（结果保留）"}])
                else:
                    final_status = STATUS_FAILED
                    result = replace(result, ok=False, status=STATUS_FAILED, error_code=verr,
                                     error="prompt 逐字校验失败：落盘原文/sha256 与输入不一致")

        stage = "persist_evidence"
        _persist_outcome(evidence, result, journal_path)
        stage = "map_receipt"
        return _receipt(result, evidence, journal_path)

    except Exception as exc:  # ⑧ never `pass`: classify type + stage, sanitize, record path
        try:
            _record_port(journal_path, port, tab_info.get("target_id"))
        except OSError as port_exc:
            evidence.log("record port failed (recovery falls back to env port): %s: %s"
                         % (type(port_exc).__name__, port_exc))
        final_status, receipt = _exception_receipt(
            evidence, journal_path, stage, exc, include_partial=True
        )
        return receipt

    finally:
        _cleanup_temp_tab(port, tab_info, final_status, journal_path, evidence)


def recover_run(run_dir: Path, *, timeout_s=None, reconcile=False) -> DispatchReceipt:
    """Recover a run under the same journal ownership as its original observer."""
    run_dir = Path(run_dir)
    journal_path = run_dir / "browser" / "journal.json"
    if not journal_path.is_file():
        raise RecoverError("E_NO_JOURNAL", "run_dir 无 browser/journal.json")
    lock_timeout = _RECONCILE_LOCK_TIMEOUT_S if reconcile else _SITE_LOCK_TIMEOUT_S
    with ExitStack() as lock:
        try:
            lock.enter_context(site_lock(journal_path.with_name("observation.lock"), timeout_s=lock_timeout))
        except TimeoutError as exc:
            raise RecoverError("E_SITE_QUEUE_TIMEOUT", f"该 run 正由另一进程对账: {run_dir.name}") from exc
        return _recover_locked(run_dir, timeout_s=timeout_s, reconcile=reconcile)


def _recover_locked(run_dir: Path, *, timeout_s, reconcile) -> DispatchReceipt:
    journal_path = run_dir / "browser" / "journal.json"
    journal = SendJournal.load(journal_path)
    if journal is None:
        raise RecoverError("E_NO_JOURNAL",
                           "run_dir 无 browser/journal.json：不是可恢复的网页 run，请核对 run 目录是否正确")
    if journal.data.get("schema") != SCHEMA_JOURNAL:
        raise RecoverError("E_NOT_WEB_RUN",
                           "journal schema 非网页发送意图（%r）：不是可恢复的网页 run"
                           % journal.data.get("schema"))
    site = journal.data.get("site") or (journal.data.get("identity") or {}).get("site") or ""
    adapter_class = SITE_ADAPTERS.get(site)
    evidence = EvidenceStore(run_dir)
    request_id = journal.request_id or run_dir.name
    evidence.log("recover_run state=%s site=%s reconcile=%s (reconcile only, never resend)"
                 % (journal.state, site, reconcile))

    effective_timeout = _RECONCILE_OBSERVE_TIMEOUT_S if reconcile and timeout_s is None else timeout_s
    receipt = _reconcile_run(run_dir, journal, adapter_class, evidence, request_id,
                             effective_timeout)
  # keep the dispatch identity the original receipt carried (never fabricate)
    row = runs_store.get(run_dir.name)
    prior = (runs_store.decode(row["receipt_json"]) if row is not None else None) or {}
    for key in ("backend", "requestedBackend"):
        if key not in receipt and prior.get(key):
            receipt[key] = prior[key]
    if "backend" not in receipt and site:
        receipt["backend"] = site + "_web"
  # The recovered outcome lands atomically in SQLite — never write divergent JSON terminals.
    _settle_recovered(run_dir, receipt)
    return receipt


def _reconcile_run(run_dir: Path, journal: SendJournal, adapter_class,
                   evidence: EvidenceStore, request_id: str, timeout_s) -> DispatchReceipt:
    """Reconciliation body of recover_run: returns the recovered receipt."""
    journal_path = run_dir / "browser" / "journal.json"
    site = journal.data.get("site") or (journal.data.get("identity") or {}).get("site") or ""
    tab_info = {"target_id": None, "opened": False}
    port = None
    final_status = None
    stage = "recover"
    try:
        if journal.state not in RECONCILABLE_STATES:
  # Final-on-disk or proven-not-sent: the core resolves these without
  # touching any adapter — zero browser operations.
            stage = "recover_cached"
            result = asyncio.run(_recover_no_tab(evidence, journal, request_id))
        else:
            if adapter_class is None:
                raise RecoverError("E_RECOVER_UNKNOWN_SITE",
                                   "journal 未记录可识别的站点（%r），无法重连原标签页" % site)
            ident = journal.data.get("identity") or {}
            conversation_url = ident.get("chatUrl") or ""
            if not conversation_url:
  # May have been sent but the conversation was never recorded:
  # honest observation_unknown — nothing resent, nothing fabricated.
                evidence.log("recover_run: no recorded conversation URL; cannot locate the original chat")
                return {"accepted": False, "dispatchState": UNKNOWN,
                        "requestAccepted": bool(journal.data.get("acceptedAt")),
                        "error_code": "E_RECOVER_NO_CONVERSATION",
                        "error": "journal 未记录会话 URL，无法定位原对话；可能已发送，绝不重发",
                        "diagnostics": str(evidence.path("diagnostics.log")),
                        "native_session_id": None, "browserEvidenceDir": str(evidence.dir),
                        "recovered": True}
            stored_port = ident.get("port")
            port = (stored_port if isinstance(stored_port, int) and 1 <= stored_port <= 65535
                    else transport.debug_port())
            stage = "recover_consult"
            try:
                result = asyncio.run(_consult(adapter_class, port, conversation_url,
                                              ident.get("targetId"), None, request_id,
                                              evidence, timeout_s, True, tab_info))
            except _SiteLockTimeout as exc:
                raise RecoverError("E_SITE_QUEUE_TIMEOUT",
                                   "同一会话已有派工在执行；稍后恢复") from exc
            _record_port(journal_path, port, tab_info.get("target_id"))
        final_status = result.status
        stage = "persist_evidence"
        _persist_outcome(evidence, result, journal_path)
        stage = "map_receipt"
        return {**_receipt(result, evidence, journal_path), "recovered": True}

    except RecoverError:
        raise  # precondition failure stays an explicit error (never a receipt)
    except Exception as exc:  # ⑧ classify type + stage, sanitize, record path
        final_status, receipt = _exception_receipt(
            evidence, journal_path, stage, exc, recovered=True
        )
        return receipt

    finally:
        _cleanup_temp_tab(port, tab_info, final_status, journal_path, evidence)


def _settle_recovered(run_dir: Path, receipt: DispatchReceipt) -> None:
    """Atomic settlement in SQLite after recovery."""
    from .run_outcome import RunOutcome
    run_id = run_dir.name
    row = runs_store.get(run_id)
    if row is None:
        return
    chain = runs_store.result_of(row) or {}
    order = runs_store.order_of(row) or chain.get("order") or {"runId": run_id}
    # The previous accepted flag described the old observation. Keep its artifact evidence.
    chain.pop("accepted", None)
    outcome = RunOutcome.settle(receipt, chain, order)
    receipt["runOutcome"] = outcome.document()
    updated = {**chain, "schema": chain.get("schema") or "butler-entry-execution/1",
               "runId": run_id, "receipt": receipt,
               "reply": receipt.get("reply", chain.get("reply")),
               "native_session_id": receipt.get("native_session_id") or chain.get("native_session_id"),
               "recovered": True, "order": order, "accepted": outcome.accepted,
               "status": outcome.status}
    updated["error"] = None if updated["accepted"] else (receipt.get("error_code") or chain.get("error"))
    updated["one_line_report"] = ("网页恢复对账：dispatchState=%s（重连原标签页核实，未重发）"
                                  % receipt.get("dispatchState"))
    latest = runs_store.latest_attempt(run_id)
    if latest is not None and latest["delivery"] != "settled":
        proved_unsent = (
            receipt.get("dispatchState") == NOT_SENT
            and not receipt.get("requestAccepted")
            and not receipt.get("reply")
            and not receipt.get("native_session_id")
        )
        runs_store.record_attempt_return(latest["attempt_id"], receipt, proved_unsent=proved_unsent)
    runs_store.settle_run(
        run_id, updated, attempt_id=latest["attempt_id"] if latest is not None else None,
    )


def _executor(adapter_class, url: str, name: str, *aliases: str) -> Backend:
    return Backend(run=partial(_run, adapter_class, url),
                   discover=_discover_web,
                   required_paths=(), install_paths=(NODE,),
                   default_model=_MODEL, permission_mode="网页文本咨询", display_name=name, aliases=aliases,
                   catalog_policy=CatalogPolicy(cache_tag="web-default-v1"),
                   availability_probe=_availability, reply_only=True, stall_seconds=180)


BACKENDS = {
    "deepseek_web": _executor(deepseek.DeepSeekAdapter, "https://chat.deepseek.com/", "DeepSeek 网页", "DeepSeek网页版"),
    "gemini_web": _executor(gemini.GeminiAdapter, "https://gemini.google.com/app", "Gemini 网页", "Gemini网页版"),
}
