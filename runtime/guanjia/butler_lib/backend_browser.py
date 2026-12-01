"""Register the browser consultation executors against the common dispatch contract.

Orchestration is delegated to the unified site-neutral core
(``web_browser.lifecycle.ChatLifecycle``); this module owns tab resolution,
new/continue mode selection, evidence persistence and the DispatchReceipt
mapping. ``recover_run(run_dir)`` is the callable recovery entry for an
existing web run (consumed by the MCP recovery wiring).

Design invariants:

  ① UNKNOWN never closes the tab: only a COMPLETED (or proven-terminal
     failed/interrupted, or proven-not-sent) run releases a TEMPORARY tab we
     opened. observation_unknown keeps tab + targetId + task identity; the
     remote generation is never cancelled. Cleanup is always conditional.
  ② Persistent journal + crash recovery: ``SendJournal`` under run_dir/browser/
     and ``ChatLifecycle.recover`` reconcile the ORIGINAL tab by message identity
     on resume — never resend. ``duplicate_guard`` refuses a second fresh send.
  ③ Reliable identity: the adapter's identity triple (chatId + assistantKey +
     textSha256) is consumed from the lifecycle result and persisted to
     evidence.json — never fabricated here.
  ④ Verbatim prompt: passed unmodified, persisted byte-exact to prompt.txt; its
     sha256/read-back is verified after a fresh send.
  ⑤ Explicit status mapping: completed / incomplete / failed / interrupted are
     each mapped distinctly (never collapsed to a generic UNKNOWN). Empty-text
     completion is honoured via ``content_preserved`` — no text.strip() gate
     may cancel it.
  ⑥ Evidence on disk: ``EvidenceStore(run_dir)`` writes run_dir/browser/
     {journal.json, prompt.txt, reply.html, reply.md, evidence.json,
     diagnostics.log}; metadata sanitized, verbatim artifacts byte-exact.
  ⑦ Two modes — new vs continue: no conversation reference -> a fresh
     independent chat; an order-carried conversationId (+ optional targetId,
     profile nativeSessionId/targetId) -> the RECORDED conversation, reusing
     the recorded tab when still alive. Never guess which to continue.
     Web continuation is NOT a managed CLI session: reply_only=True means
     managed_run=None, so continueFrom/managedSession never apply here.
  ⑧ Complete error diagnostics: no ``except: pass``. Every failure records the
     accurate error type + failure stage + sanitized cause + the diagnostics
     file path, without exposing sensitive page content or swallowing the cause.

Boundary preserved: a web reply is only an OPINION input — final
adoption is decided by the controller's local disk artifacts + test results.
Registration contract: reply_only=True, two sites, default_model="product-default".
"""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import contextmanager
from dataclasses import replace
from functools import partial
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlsplit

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
from .web_browser.journal import (RECONCILABLE_STATES, SCHEMA_JOURNAL, TERMINAL_STATES,
                                  SendJournal, read_json)
from .web_browser.lifecycle import (STATUS_BLOCKED, STATUS_FAILED, STATUS_FINISHED,
                                    STATUS_INTERRUPTED, STATUS_OBSERVATION_UNKNOWN,
                                    ChatLifecycle, LifecycleResult)
from .storage import site_lock, write_json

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
    evidence.log("stage=%s error=%s: %s" % (stage, type(exc).__name__, exc))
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
        lc = ChatLifecycle(adapter, evidence=evidence, timeout_s=timeout_s, interval_s=0.4)
        if resume:
  # ② reconcile the original chat by identity; NEVER resends.
            return await lc.recover(prompt=prompt, request_id=request_id)
  # continue 模式的会话身份钉子：期望 chatId 由适配器从记录的会话 URL 解析；
  # 新对话（基址 /app）解析为 None，生命周期层自然跳过该门。
        expected_chat_id = adapter.chat_id_from_url(conversation_url)
  # Authorized materials reach the lifecycle upload entry; empty keeps
  # the plain call so the attachments=None default stays compatible.
        if attachments:
            return await lc.run(prompt, request_id=request_id,
                                attachments=list(attachments),
                                expected_chat_id=expected_chat_id)
        return await lc.run(prompt, request_id=request_id,
                            expected_chat_id=expected_chat_id)


# 同站排队：全新派工与恢复共用的锁参数与包装。600s 是排队上限
# （契约值，回执文案由它生成，不复写字面量）；OS 在持锁进程退出时自动
# 释放（msvcrt/fcntl 都是进程级），无需陈旧锁清扫。
_SITE_LOCK_TIMEOUT_S = 600.0

# 查询伴生对账（recover_run(reconcile=True)，guanjia_result/guanjia_wait
# 触发）的短预算。MCP stdio 是单线程同步循环：一次对账拿到结果前整个工具
# 循环被阻塞，宿主 30s 工具超时会因一次对账排队/长观察而雪崩。故对账模式
# 把站点锁等待钳到 5s——抢不到锁即抛 E_SITE_QUEUE_TIMEOUT，调用方跳过
# 对账、如实返回当前 unknown（绝不伪造终态），后续查询可幂等重试；观察
# 预算钳到 15s（对照全新派工的 480s 完成驱动观察），观察耗尽后 lifecycle
# 仍有 30s 只读回读窗口（OBSERVATION_READBACK_SECONDS，lifecycle 层常量，
# 本层不动）。对账预算包络 = 5（锁）+ 15（观察）+ 30（回读）= 50s < 60s。
# 全新派工（reconcile=False）完全不受影响：仍走 600s 排队 + 完成驱动观察。
_RECONCILE_LOCK_TIMEOUT_S = 5.0
_RECONCILE_OBSERVE_TIMEOUT_S = 15.0

class _SiteLockTimeout(TimeoutError):
    """仅指 site_lock 排队超时。consult 执行期的内置 TimeoutError
    （asyncio.timeout 的页面/观察超时）不在本层转义，必须保持原样交给
    _classify → E_BROWSER_TIMEOUT——否则页面超时会被误报成
    「排队超时、未发送」的虚假回执。"""

@contextmanager
def _site_dispatch_lock(journal_path: Path, site: str, evidence: EvidenceStore,
                        *, phase: str, lock_timeout_s: float | None = None):
    """同站派工互斥的单一包装（fresh "queue" / recover 共用）：锁路径、
    超时、日志口径单一事实源。只有「锁等待超时」转成 _SiteLockTimeout；
    持锁期间 consult 的任何异常原样穿透。lock_timeout_s=None 用全新派工的
    600s 契约排队上限；对账模式传 _RECONCILE_LOCK_TIMEOUT_S 收短等待。"""
    timeout_s = _SITE_LOCK_TIMEOUT_S if lock_timeout_s is None else lock_timeout_s
    lock_path = journal_path.parents[3] / "locks" / ("web-%s.lock" % site)
    evidence.log("site lock acquire (%s): %s" % (phase, lock_path.name))
    try:
        lock = site_lock(lock_path, timeout_s=timeout_s)
        lock.__enter__()
    except TimeoutError as exc:
        evidence.log("site lock timeout (%s): %s" % (phase, exc))
        raise _SiteLockTimeout("site lock not acquired within %.0fs: %s"
                               % (timeout_s, lock_path)) from exc
    try:
        evidence.log("site lock acquired (%s)" % phase)
        yield
    finally:
        lock.__exit__(None, None, None)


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
    """① Only release a TEMPORARY tab we opened, and only on a real terminal
    outcome. observation_unknown (remote may still be generating) NEVER closes;
    a tab we reconnected (resume/continue, opened=False) is never ours to close."""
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
    """统一回复完整性契约（result_view 白名单字段的单一出口）。

    partialReply 严格布尔、streamChars 严格整数；正文完整（STATUS_FINISHED 且
    DOM 正文/终态证据成立）才 replyComplete=True，中断/截断如实标残缺。"""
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
    """Map a LifecycleResult to a DispatchReceipt. Each terminal state is mapped
    explicitly (⑤); the dispatch vocabulary is completed/not_sent/cancelled/
    unknown, so failed/interrupted are distinguished by error_code + semantics
    (failed = site terminal failure, interrupted = generation cancelled), never
    the 'may still be running' wording used for observation_unknown."""
    ident = result.identity or {}
    chat_url = ident.get("chatUrl") or ""
    common = {"native_session_id": chat_url or None,
              "browserEvidenceDir": str(evidence.dir)}
    if getattr(result, "warnings", None):
        common["warnings"] = result.warnings
    status = result.status

    if status == STATUS_FINISHED:
  # ⑤ empty-text completion: finished already means completed with text OR
  # content_preserved (raw_html intact + terminal evidence). No text.strip()
  # gate here — an empty extracted text with intact HTML is a legitimate
  # completion (pure formula/table/code replies).
        receipt = {"accepted": True, "dispatchState": COMPLETED, "requestAccepted": True,
                   **_reply_integrity(result.reply_text, complete=True),
                   "contentPreserved": bool(result.content_preserved), **common}
  # 网页假完成检出：站点把配额/订阅提示当"回复"返回时，消息确已送达且
  # 站点终态成立 → completed 事实不变（不改 dispatchState，绝不重发的安全线
  # 亦不受影响）；只标注 deliveryUncertain + deliveryUncertainty 并在 warnings
  # 追加中文指引，交主控核对回复全文后再决定换账号/执行者重派，不当成功验收。
        uncertainty = detect_quota_prompt_reply(result.reply_text)
        if uncertainty is not None:
            receipt["deliveryUncertain"] = True
            receipt["deliveryUncertainty"] = uncertainty
            receipt["warnings"] = [*(common.get("warnings") or []),
                                   QUOTA_PROMPT_REPLY_WARNING]
            evidence.log("quota-prompt suspected: pattern=%s snippet=%r"
                         % (uncertainty["matchedPattern"], uncertainty["snippet"]))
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


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------

def _run(adapter_class, url: str, prompt: str, _cwd: Path, run_dir: Path,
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
            with _site_dispatch_lock(journal_path, site, evidence, phase="queue"):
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
        diag_path = _write_diag(evidence, stage, exc)
        try:
  # best-effort: keep recovery reconnectable (port + tab actually used)
            _record_port(journal_path, port, tab_info.get("target_id"))
        except OSError as port_exc:
            evidence.log("record port failed (recovery falls back to env port): %s: %s"
                         % (type(port_exc).__name__, port_exc))
        journal = SendJournal.load(journal_path)
        sent = journal is not None and journal.may_have_sent
        terminal = journal is not None and journal.state in TERMINAL_STATES
  # 异常前已落盘的回复随错误一并返回，不丢弃部分成果。
        partial = evidence.read_reply()
        extra = _reply_integrity(partial, complete=False) if partial else {}
        if sent and not terminal:
  # The message may already have reached the site: preserve the tab,
  # never claim not_sent, never resend. A later resume reconciles.
            final_status = STATUS_OBSERVATION_UNKNOWN
            accepted_flag = bool(journal.data.get("acceptedAt") or journal.data.get("state") in ("native_accepted", "observing", "observed"))
            return {"accepted": False, "dispatchState": UNKNOWN, "requestAccepted": accepted_flag,
                    "error_code": _classify(exc), "error": _safe_error(stage, exc),
                    "diagnostics": diag_path,
                    "native_session_id": (journal.data.get("identity") or {}).get("chatUrl"),
                    "browserEvidenceDir": str(evidence.dir), **extra}
        final_status = STATUS_BLOCKED
        return {"accepted": False, "dispatchState": NOT_SENT, "requestAccepted": False,
                "error_code": _classify(exc), "error": _safe_error(stage, exc),
                "diagnostics": diag_path, "browserEvidenceDir": str(evidence.dir), **extra}

    finally:
  # ① conditional cleanup — NOT an unconditional close_tab. Only a temporary
  # tab we opened, and only on a real terminal outcome, is released.
        target_id = tab_info.get("target_id")
        if port is not None and target_id and _close_decision(final_status, tab_info.get("opened", False),
                                                              SendJournal.load(journal_path)):
            try:
                transport.close_tab(port, target_id)
                evidence.log("temporary tab %s closed (terminal outcome)" % target_id)
            except (OSError, HTTPException) as exc:
                evidence.log("close_tab failed stage=cleanup error=%s: %s" % (type(exc).__name__, exc))


def recover_run(run_dir: Path, *, timeout_s=None, reconcile=False) -> DispatchReceipt:
    """Callable crash-recovery entry for an EXISTING web run.

    Reads run_dir/browser/journal.json and reconciles the ORIGINAL conversation
    via ChatLifecycle.recover — state >= submitting is NEVER resent:

      * observed / failed / interrupted / prepared / not_sent: resolved from
        disk with ZERO browser operations (cached reply / recorded terminal /
        proven-not-sent);
      * submitting / submitted / native_accepted / observing / observation_unknown:
        reconnect the tab by the STORED port/targetId (falling back to the
        recorded conversation URL when the tab is gone) and continue observation.

    Returns the normal DispatchReceipt vocabulary (completed / unknown /
    cancelled / not_sent) plus ``recovered=True``. No journal or a non-web run
    raises RecoverError — an explicit error, never a fabricated receipt.
    timeout_s=None is completion-driven (per-probe CDP budgets still apply);
    an exhausted observation budget ends observation_unknown with the remote
    generation untouched. After reconciliation the outcome is settled
    atomically: receipt.json + chain-result.json both derive from
    Orchestrator.public_result, so every public read sees one terminal.

    reconcile=True marks the QUERY-SIDE companion reconciliation triggered by
    guanjia_result/guanjia_wait: the MCP stdio loop is a single-threaded
    synchronous cycle, so a reconcile must never block the tool answer for
    minutes (host 30s tool timeout would collapse). In reconcile mode the
    site-lock wait is clamped to _RECONCILE_LOCK_TIMEOUT_S (5s) — a busy lock
    raises E_SITE_QUEUE_TIMEOUT so the caller SKIPS reconciliation and reports
    the current unknown honestly (never a fabricated terminal; a later query
    retries idempotently) — and the observation budget defaults to
    _RECONCILE_OBSERVE_TIMEOUT_S (15s; an explicit timeout_s still wins).
    Worst-case envelope ≈ 5s lock + 15s observe + 30s readback < 60s. Fresh
    dispatch (reconcile=False) keeps the 600s queue and the completion-driven
    (480s+30s) budget untouched.
    """
    run_dir = Path(run_dir)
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

    if reconcile:
        effective_timeout = timeout_s if timeout_s is not None else _RECONCILE_OBSERVE_TIMEOUT_S
        lock_timeout = _RECONCILE_LOCK_TIMEOUT_S
    else:
        effective_timeout = timeout_s
        lock_timeout = None
    receipt = _reconcile_run(run_dir, journal, adapter_class, evidence, request_id,
                             effective_timeout, lock_timeout_s=lock_timeout)
  # keep the dispatch identity the original receipt carried (never fabricate)
    prior = read_json(run_dir / "receipt.json") or {}
    for key in ("backend", "requestedBackend"):
        if key not in receipt and prior.get(key):
            receipt[key] = prior[key]
    if "backend" not in receipt and site:
        receipt["backend"] = site + "_web"
  # The recovered outcome lands atomically — receipt + chain-result derive
  # from the single authoritative public_result, never two divergent terminals.
    _settle_recovered(run_dir, receipt, evidence)
    return receipt


def _reconcile_run(run_dir: Path, journal: SendJournal, adapter_class,
                   evidence: EvidenceStore, request_id: str, timeout_s,
                   *, lock_timeout_s=None) -> DispatchReceipt:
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
  # 恢复路径与全新派工抢同一站点页面，共用 per-site 锁；对账模式
  # （lock_timeout_s 非 None）把排队等待钳到短预算——锁忙即放弃对账。
            lock_wait = _SITE_LOCK_TIMEOUT_S if lock_timeout_s is None else lock_timeout_s
            site = getattr(adapter_class, "site_id", "") or "web"
            try:
                with _site_dispatch_lock(journal_path, site, evidence, phase="recover",
                                         lock_timeout_s=lock_timeout_s):
                    result = asyncio.run(_consult(adapter_class, port, conversation_url,
                                                  ident.get("targetId"), None, request_id,
                                                  evidence, timeout_s, True, tab_info))
            except _SiteLockTimeout as exc:
                raise RecoverError("E_SITE_QUEUE_TIMEOUT",
                                   "同一站点已有派工在执行，排队 %ds 未获得执行权；稍后恢复"
                                   % int(lock_wait)) from exc
            _record_port(journal_path, port, tab_info.get("target_id"))
        final_status = result.status
        stage = "persist_evidence"
        _persist_outcome(evidence, result, journal_path)
        stage = "map_receipt"
        return {**_receipt(result, evidence, journal_path), "recovered": True}

    except RecoverError:
        raise  # precondition failure stays an explicit error (never a receipt)
    except Exception as exc:  # ⑧ classify type + stage, sanitize, record path
        diag_path = _write_diag(evidence, stage, exc)
        journal = SendJournal.load(journal_path)
        sent = journal is not None and journal.may_have_sent
        terminal = journal is not None and journal.state in TERMINAL_STATES
        if sent and not terminal:
  # The message may already have reached the site: preserve the tab,
  # never claim not_sent, never resend. A later recover reconciles.
            final_status = STATUS_OBSERVATION_UNKNOWN
            accepted_flag = bool(journal.data.get("acceptedAt") or journal.data.get("state") in ("native_accepted", "observing", "observed"))
            return {"accepted": False, "dispatchState": UNKNOWN, "requestAccepted": accepted_flag,
                    "error_code": _classify(exc), "error": _safe_error(stage, exc),
                    "diagnostics": diag_path,
                    "native_session_id": (journal.data.get("identity") or {}).get("chatUrl"),
                    "browserEvidenceDir": str(evidence.dir), "recovered": True}
        final_status = STATUS_BLOCKED
        return {"accepted": False, "dispatchState": NOT_SENT, "requestAccepted": False,
                "error_code": _classify(exc), "error": _safe_error(stage, exc),
                "diagnostics": diag_path, "browserEvidenceDir": str(evidence.dir), "recovered": True}

    finally:
  # ① same conditional cleanup as a normal run: only a TEMPORARY tab we
  # opened (dead-tab fallback) on a real terminal outcome is released;
  # the reconnected ORIGINAL tab is never ours to close.
        target_id = tab_info.get("target_id")
        if port is not None and target_id and _close_decision(final_status, tab_info.get("opened", False),
                                                              SendJournal.load(journal_path)):
            try:
                transport.close_tab(port, target_id)
                evidence.log("temporary tab %s closed (terminal outcome)" % target_id)
            except (OSError, HTTPException) as exc:
                evidence.log("close_tab failed stage=cleanup error=%s: %s" % (type(exc).__name__, exc))


def _settle_recovered(run_dir: Path, receipt: DispatchReceipt, evidence: EvidenceStore) -> None:
    """atomic settlement after recovery: receipt.json and chain-result.json
    must show ONE consistent terminal, derived from Orchestrator.public_result
    (the single authority). Until that method lands, the chain mirrors the
    recovered receipt facts and is flagged publicResultPending — no invented
    terminal, no silent divergence."""
    receipt_path = run_dir / "receipt.json"
    if read_json(receipt_path) != receipt:
        write_json(receipt_path, receipt)
    public = None
    try:
        from .orchestrator import Orchestrator
        orch = Orchestrator({"tasks": []}, run_dir.parent, runs_root=run_dir.parent)
        public = orch.public_result(run_dir.name)
    except Exception as exc:
        evidence.log("public_result unavailable (%s: %s); chain mirrors recovered receipt"
                     % (type(exc).__name__, exc))
    chain_path = run_dir / "chain-result.json"
    chain = read_json(chain_path) or {}
    updated = {**chain, "schema": chain.get("schema") or "butler-entry-execution/1",
               "runId": run_dir.name, "receipt": receipt,
               "reply": receipt.get("reply", chain.get("reply")),
               "native_session_id": receipt.get("native_session_id") or chain.get("native_session_id"),
               "recovered": True}
    order = read_json(run_dir / "order.json") or chain.get("order")
    if order:
        updated["order"] = order
    if isinstance(public, dict):
        updated["accepted"] = bool(public.get("accepted"))
        updated["publicResult"] = public
        if public.get("status"):
            updated["status"] = public["status"]
        updated.pop("publicResultPending", None)
    else:
        updated["accepted"] = bool(receipt.get("accepted"))
        updated["publicResultPending"] = True
    updated["error"] = None if updated["accepted"] else (receipt.get("error_code") or chain.get("error"))
    updated["one_line_report"] = ("网页恢复对账：dispatchState=%s（重连原标签页核实，未重发）"
                                  % receipt.get("dispatchState"))
    if updated != chain:
        write_json(chain_path, updated)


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
