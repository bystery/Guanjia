"""Unified chat lifecycle core — site-neutral orchestration.

The core owns the lifecycle; ALL site specifics (selectors, editor insertion,
click mechanics, terminal signals, chat-id URL patterns) stay in the site
adapters behind the protocol below.

Lifecycle:
    discover -> baseline -> prepared journal -> [attachments:
    validate -> manifest persisted -> CDP upload -> THIS turn's new-card
    evidence (uploaded_unsent)] -> type (verbatim verify) -> submitting
    (persisted BEFORE click) -> click -> submitted -> await_acceptance
    (native user-message identity; attachments bound sent) -> native_accepted
    -> observing -> observed (stable + terminal + reply on disk + integrity).

Attachment proofs are kept SEPARATE: a visible attachment card is not
proof the site read the file bytes, and neither is proof the message was sent.
Upload happens strictly BEFORE typing/clicking; a failed/refused/dropped
upload ends not_sent (nothing was submitted). Sites without a native upload
entry report E_ATTACHMENT_UNSUPPORTED with the site reason — never a fake
success, never blocking other sites.

Branches: not_sent (proven not submitted) / observation_unknown (may have
been submitted; cursor kept; remote generation NEVER cancelled, tab NEVER
closed here) / failed (site explicit failure) / interrupted.

Crash recovery: recover(journal, adapter) reconciles the ORIGINAL chat by
message identity when state >= submitting; it continues observation/collection
and NEVER resends. Budget exhausted -> observation_unknown + cursor.

Adapter protocol (compatible with the existing backend_browser consumption):
  required (current SiteAdapterBase API):
    adapter_class(tab, target_url=..., target_id=...)
    await wait_ready()
    await pre_send_baseline() -> dict
    await send_and_confirm(prompt, request_id=..., baseline=...) -> Binding
    make_sampler(binding, prompt=...) -> async sampler(remaining_s) -> ReplyFrame|None
  optional fine-grained hooks (enable the explicit per-phase state machine
  and identity-based recovery; detected via getattr):
    chat_id_from_url(url) -> str|None        (identity triple's chatId)
    await discover() -> dict                 ({"href","composerFound","sendFound","stopVisible",...})
    await snapshot() -> dict                 ({"href","items":[{key,index,assistant,text,blockText}],"stopVisible",...})
    await type_prompt(prompt) -> {"ok": bool,...}   (verbatim editor verification)
    await click_send() -> {"clicked": bool,"reason": str}
    await native_accept(prompt, timeout_s=..., interval_s=...) -> user_ref|None
    terminal(snapshot) -> dict               (site terminal criteria)
    await bind_turn(user_ref, prompt=..., request_id=..., baseline=...) -> Binding
        (re-attach a sampler binding to an OBSERVED user message; used by the
        fine-grained send path and by recovery — recovery never sends)
    await upload_attachments(files, *, timeout_s=..., interval_s=..., clock=...,
        sleeper=...) -> evidence dict
        (site-native upload ONLY: real files to the native file input + page
        events + this turn's new-attachment-card evidence; never types/clicks
        send; raises AttachmentUploadError / AttachmentUnsupportedError.
        Optional class attribute upload_capability={"supported": bool,
        "reason": str, "max_file_size": int|None} declares the site boundary.)

When the fine hooks are absent the core brackets the coarse send_and_confirm
with the journal (submitting BEFORE the call; the returned Binding is the
native-acceptance proof, as the existing adapters confirm the user message in
DOM before returning). Reply acceptance reuses reply_contract.collect_reply;
the core never reimplements streaming stability.

Stdlib only. No network imports: transport/adapter are injected.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from . import attachments as _att
from . import lifecycle_gates as _gates
from .cdp_stream import CommandTimeout, ConditionContractError
from .dom_input import AttachmentUploadError
from .evidence import EvidenceStore, build_evidence_payload
from .identity import (MessageIdentity, attribute_user_message, chat_id_from_url,
                       freeze_baseline, sha256_text)
from .journal import (RECONCILABLE_STATES, DuplicateSendError, SendJournal,
                      duplicate_guard, is_terminal)
from .lifecycle_models import (
    STATUS_BLOCKED, STATUS_FAILED, STATUS_FINISHED, STATUS_INTERRUPTED,
    STATUS_OBSERVATION_UNKNOWN, AttachmentUnsupportedError, LifecycleAdapter,
    LifecycleResult, _FrameRecorder, _has,
)
from .reply_contract import Binding, collect_reply

RECOVERABLE_ATTACHMENT_ERRORS = _gates.RECOVERABLE_ATTACHMENT_ERRORS
OBSERVATION_READBACK_SECONDS = _gates.OBSERVATION_READBACK_SECONDS
DELIVERY_UNCERTAIN = _gates.DELIVERY_UNCERTAIN
SEND_RETRY_MAX_CLICKS = _gates.SEND_RETRY_MAX_CLICKS
SEND_RETRY_BACKOFF_S = _gates.SEND_RETRY_BACKOFF_S
SEND_RETRY_ACCEPTANCE_TIMEOUT_S = _gates.SEND_RETRY_ACCEPTANCE_TIMEOUT_S

_page_effect_ref = _gates.page_effect_ref
_is_generic_title = _gates.is_generic_title
_title_change_ref = _gates.title_change_ref
_gate_round_summary = _gates.gate_round_summary
_gates_summary = _gates.gates_summary
_send_retry_gate_round = _gates.send_retry_gate_round


class ChatLifecycle:
    """One adapter + one journal path + optional evidence store.

    clock/sleeper/collect are injected for deterministic offline tests; the
    defaults are the real wall clock, asyncio.sleep and collect_reply.
    """

    def __init__(self, adapter: Any, *, evidence: Optional[EvidenceStore] = None,
                 journal_path: Union[str, Path, None] = None,
                 clock: Callable[[], float] = time.time,
                 sleeper: Callable[[float], Any] = asyncio.sleep,
                 collect: Optional[Callable] = None,
                 timeout_s: Optional[float] = 180.0, interval_s: float = 0.4,
                 acceptance_timeout_s: float = 20.0, acceptance_interval_s: float = 0.5,
                 stable_samples: int = 2, probe_timeout_s: float = 10.0,
                 attachment_max_bytes: int = 100 * 1024 * 1024,
                 upload_timeout_s: float = 60.0, upload_interval_s: float = 0.5):
        self.adapter = adapter
        self.evidence = evidence
        if journal_path is not None:
            self.journal_path = Path(journal_path)
        elif evidence is not None:
            self.journal_path = evidence.journal_path
        else:
            raise ValueError("journal_path or evidence store is required")
        self._clock = clock
        self._sleeper = sleeper
        self._collect = collect if collect is not None else collect_reply
        self.timeout_s = timeout_s
        self.interval_s = interval_s
        self.acceptance_timeout_s = acceptance_timeout_s
        self.acceptance_interval_s = acceptance_interval_s
        self.stable_samples = stable_samples
        self.probe_timeout_s = probe_timeout_s
  # Local safety cap for attachments; a site adapter may declare a smaller
  # known limit via upload_capability["max_file_size"].
        self.attachment_max_bytes = attachment_max_bytes
        self.upload_timeout_s = upload_timeout_s
        self.upload_interval_s = upload_interval_s

  # -- public entry points ----------------------------------------------

    async def run(self, prompt: str, *, request_id: str, turn_id: str = "",
                  purpose: str = "",
                  resume: bool = False, allow_queue: bool = False,
                  attachments: Optional[List[str]] = None,
                  expected_chat_id: Optional[str] = None) -> LifecycleResult:
        """Fresh send (duplicate-guarded) or resume reconciliation.

        attachments: absolute paths of user-AUTHORIZED materials. The
        authorization decision is made upstream in the dispatch chain; this
        entry never invents or widens the path list. Resume ignores them —
        recovery reconciles the original turn and never re-uploads or resends.
        expected_chat_id: continue-mode conversation pin — refuse to send when
        the landed page is a different conversation (pre-send, nothing typed).
        """
        try:
            if resume:
                return await self._recover(SendJournal.load(self.journal_path, clock=self._clock),
                                           prompt=prompt, request_id=request_id)
            duplicate_guard(self.journal_path)
            return await self._run_fresh(prompt, request_id=request_id, turn_id=turn_id,
                                         purpose=purpose, allow_queue=allow_queue,
                                         attachments=attachments,
                                         expected_chat_id=expected_chat_id)
        except DuplicateSendError as exc:
            return self._result(STATUS_BLOCKED, exc.error_code, str(exc), request_id=request_id)
        except Exception as exc:  # never fabricate success; classify by journal truth
            journal = SendJournal.load(self.journal_path, clock=self._clock)
            if journal is not None and journal.may_have_sent and not is_terminal(journal.state):
                return self._unknown(journal, "E_INTERNAL",
                                     "%s: %s" % (type(exc).__name__, exc), request_id=request_id)
            if isinstance(exc, ConditionContractError):
  # 页面契约未满足（未登录/弹窗/DOM 未就绪）= 页面状态阻挡，不是内部
  # bug：如实 not_sent + 可操作提示，不误导用户"重试内部错误"。
                return self._result(STATUS_BLOCKED, "E_BROWSER_BLOCKED",
                                    "%s: %s" % (type(exc).__name__, exc), request_id=request_id)
            return self._result(STATUS_BLOCKED, "E_INTERNAL",
                                "%s: %s" % (type(exc).__name__, exc), request_id=request_id)

    async def recover(self, journal: Union[SendJournal, str, Path, Dict, None] = None, *,
                      prompt: Optional[str] = None,
                      request_id: Optional[str] = None) -> LifecycleResult:
        """Reconcile an existing journal. NEVER sends (see module recover())."""
        return await self._recover(self._normalize_journal(journal), prompt=prompt, request_id=request_id)

  # -- fresh send ---------------------------------------------------------

    async def _prepare_inline_if_needed(
        self, prompt: str, attachments: Optional[List[str]], *, request_id: str,
    ) -> Tuple[str, Optional[Tuple[str, Dict[str, Any]]], bool, Optional[LifecycleResult]]:
        """Pre-check capability and inline attachments before or after wait_ready."""
        if not attachments:
            return prompt, None, False, None
        cap_err = self._attachment_capability_error(request_id)
        raw_cap = getattr(self.adapter, "upload_capability", None)
        cap = raw_cap if isinstance(raw_cap, dict) else {}
        native_first = bool(cap.get("native_upload")) and _has(self.adapter, "upload_attachments")
        if not native_first:
            inline, inline_err = self._inline_attachments(attachments, request_id=request_id)
            if inline is None:
                return prompt, None, False, (
                    inline_err or cap_err or self._result(
                        STATUS_BLOCKED, "E_ATTACHMENT_UNSUPPORTED",
                        "站点不适用内联传输且未声明原生上传（见 attachments 契约文案）",
                        request_id=request_id))
            return prompt + inline[0], inline, False, None
        return prompt, None, True, None

    async def _run_fresh(self, prompt: str, *, request_id: str, turn_id: str,
                         purpose: str, allow_queue: bool,
                         attachments: Optional[List[str]] = None,
                         expected_chat_id: Optional[str] = None) -> LifecycleResult:
        adapter = self.adapter
        prompt, inline, native_first, pre_err = await self._prepare_inline_if_needed(
            prompt, attachments, request_id=request_id)
        if pre_err is not None:
            return pre_err
        await adapter.wait_ready()
        if native_first:
            mounted = True
            if _has(adapter, "can_upload_natively"):
                try:
                    mounted = await adapter.can_upload_natively()
                except Exception:
                    mounted = False
            if not mounted:
                inline, inline_err = self._inline_attachments(attachments or [], request_id=request_id)
                if inline is None:
                    return inline_err or self._result(
                        STATUS_BLOCKED, "E_ATTACHMENT_UNSUPPORTED",
                        "站点上传入口未挂载且材料不满足内联契约（见 attachments 契约文案）",
                        request_id=request_id)
                prompt = prompt + inline[0]
        identity, disc = await self._discover_identity()
        if expected_chat_id is not None and identity.get("chatId") != expected_chat_id:
            return self._result(
                STATUS_BLOCKED, "E_CHAT_MISMATCH",
                "续聊会话错位：期望会话 %s，页面实际 %s（未输入未上传未发送）；"
                "原会话可能已在站点端删除/过期，请改用全新派工"
                % (expected_chat_id, identity.get("chatId") or "站点首页"),
                request_id=request_id, identity=identity)
        if disc.get("stopVisible") and not allow_queue:
            return self._result(STATUS_BLOCKED, "E_SITE_BUSY",
                                "site is generating; refusing to send a second message",
                                request_id=request_id, identity=identity,
                                site_terminal={"stopVisible": disc.get("stopVisible")})
        files: Optional[List[Dict[str, Any]]] = None
        if attachments and inline is None:
            files, att_err = self._validate_attachments(attachments, request_id=request_id, identity=identity)
            if att_err is not None:
                return att_err
        baseline = await adapter.pre_send_baseline()
        snap = await self._snapshot()
        core_baseline = (freeze_baseline(snap.get("items", []), identity.get("chatId"),
                                         chat_url=identity.get("chatUrl", ""), captured_at=self._clock())
                         if snap is not None else {"assistant": [], "chatId": identity.get("chatId")})
        journal = SendJournal.create(
            self.journal_path, request_id=request_id, turn_id=turn_id, purpose=purpose,
            site=getattr(adapter, "site_id", ""),
            prompt_sha256=sha256_text(prompt), prompt_length=len(prompt),
            identity=identity, baseline={**core_baseline, "adapter": baseline},
            config={}, clock=self._clock)
        self._log(journal, "prepared intent persisted (sha256=%s, len=%d)"
                  % (sha256_text(prompt)[:12], len(prompt)))
        if inline is not None:
            journal.update(attachments={"state": "inline_text", **inline[1]})
            self._log(journal, "attachments delivered inline in prompt text (%d files)" % inline[1]["count"])
        if self.evidence is not None:
            self.evidence.write_prompt(prompt)
        if files:
            journal.update(attachments={"state": "validated", "files": files})
            self._log(journal, "attachment manifest persisted (%d files, size+mtime before upload)" % len(files))
            try:
                up_err = await self._upload_attachments(journal, files, request_id, raise_on_recoverable=True)
            except AttachmentUploadError as exc:
                appendix, fallback_err = await self._inline_after_upload_failure(
                    journal, list(attachments or []), exc, request_id)
                if fallback_err is not None:
                    return fallback_err
                prompt = prompt + appendix
                files = None
                journal.update(prompt={"sha256": sha256_text(prompt), "length": len(prompt)})
                if self.evidence is not None:
                    self.evidence.write_prompt(prompt)
                up_err = None
            if up_err is not None:
                return up_err
        fine = (_has(adapter, "type_prompt") and _has(adapter, "click_send") and snap is not None)
        binding, user_ref, err = await (
            self._send_fine(journal, prompt, request_id, baseline) if fine
            else self._send_coarse(journal, prompt, request_id, baseline))
        if err is not None:
            return err
        if files:
            self._bind_attachments(journal, user_ref or {}, binding)
        self._refresh_chat_identity(journal, binding.conversation_id)
        return await self._observe(journal, binding, prompt, request_id)

    async def _send_fine(self, journal: SendJournal, prompt: str, request_id: str,
                         baseline: dict) -> Tuple[Optional[Binding], Optional[Dict], Optional[LifecycleResult]]:
        adapter = self.adapter
        try:
            typed = await adapter.type_prompt(prompt)
        except Exception as exc:
            journal.transition("not_sent", lastError="E_TYPE_FAILED",
                               typeError="%s: %s" % (type(exc).__name__, exc))
            return None, None, self._result(STATUS_BLOCKED, "E_TYPE_FAILED",
                                            "typing failed before any click: %s" % exc,
                                            request_id=request_id, journal=journal)
        if not typed.get("ok"):
            journal.transition("not_sent", lastError="E_TYPE_FAILED", typeResult=typed)
            return None, None, self._result(STATUS_BLOCKED, "E_TYPE_FAILED",
                                            "editor content mismatch (verbatim verify failed)",
                                            request_id=request_id, journal=journal)

  # CLICK前写 submitting：崩溃窗口只对账，不重发
        journal.transition("submitting", submittingAt=self._clock())
        self._log(journal, "submitting persisted BEFORE click")
        try:
            click = await adapter.click_send()
        except Exception as exc:
            return None, None, self._unknown(journal, "E_SEND_CLICK_UNKNOWN",
                                             "click delivery unknown (%s: %s); never resending"
                                             % (type(exc).__name__, exc), request_id=request_id)
        if not click.get("clicked"):
            journal.transition("not_sent", lastError="E_SEND_CLICK_FAILED", clickResult=click)
            return None, None, self._result(STATUS_BLOCKED, "E_SEND_CLICK_FAILED",
                                            click.get("reason", "click failed (page-side proof: not submitted)"),
                                            request_id=request_id, journal=journal)
        journal.transition("submitted", clickedAt=self._clock(), clickResult=click)
        self._log(journal, "submitted (click confirmed by page)")

        user_ref, accept_err = await self._await_acceptance(journal, prompt)
        if user_ref is None:
            if accept_err is not None and accept_err[0] == "E_CHAT_MISMATCH":
  # 会话切换已被页面证实：补 click 可能把消息发进错误会话，绝不重试。
                return None, None, self._unknown(journal, accept_err[0], accept_err[1],
                                                 request_id=request_id)
  # 确认失败不立即落 unknown：先做"有门补 click"（同一次发送尝试内的确认
  # 重试，journal 停留在 submitted；任一门不满足立即放弃，绝不盲发）。
            user_ref, accept_err, send_evidence = await self._gated_retry_acceptance(
                journal, prompt, carry_err=accept_err)
            if user_ref is None:
                code, message = accept_err or ("E_SEND_UNCONFIRMED",
                                               "no user message identity appeared after click; not resending"
                                               + self._delivery_unknown_note(journal))
                summary = _gate_round_summary(send_evidence.get("rounds") or [])
                if summary:
                    message = ("%s [sendRetry retryCount=%d decision=%s %s]"
                               % (message, send_evidence.get("retryCount", 0),
                                  send_evidence.get("decision", ""), summary))
                return None, None, self._unknown(journal, code, message, request_id=request_id,
                                                 send_evidence=send_evidence)
        journal.transition("native_accepted", acceptedAt=self._clock(), userMessage=user_ref)
        self._log(journal, "native_accepted (this turn's user message observed)")
        if not _has(adapter, "bind_turn"):
            return None, None, self._unknown(journal, "E_BIND_UNSUPPORTED",
                                             "adapter lacks bind_turn; cannot observe without sending",
                                             request_id=request_id)
        binding = await adapter.bind_turn(user_ref, prompt=prompt, request_id=request_id, baseline=baseline)
  # native observed key first; the association token only fills sites
  # without a native user key (record_identity merges into userMessage)
        self._record_identity(journal, user_msg_id=user_ref.get("key") or binding.user_message_id)
        return binding, user_ref, None

    async def _send_coarse(self, journal: SendJournal, prompt: str, request_id: str,
                           baseline: dict) -> Tuple[Optional[Binding], Optional[Dict], Optional[LifecycleResult]]:
        adapter = self.adapter
  # submitting BEFORE send_and_confirm (the click happens inside it)
        journal.transition("submitting", submittingAt=self._clock())
        self._log(journal, "submitting persisted BEFORE send_and_confirm")
        try:
            binding = await adapter.send_and_confirm(prompt, request_id=request_id, baseline=baseline)
        except (CommandTimeout, TimeoutError) as exc:
            return None, None, self._unknown(journal, "E_SEND_UNCONFIRMED",
                                             "send delivery unknown (%s); never resending%s"
                                             % (type(exc).__name__, self._delivery_unknown_note(journal)),
                                             request_id=request_id)
        except Exception as exc:
            if getattr(exc, "not_sent", False) or isinstance(exc, ConditionContractError):
  # Existing adapters raise ConditionContractError only for pre-click
  # page-contract failures (editor mismatch / button not enabled /
  # not clickable) — page-side proof of NOT submitted.
                journal.transition("not_sent", lastError="E_SEND_NOT_SUBMITTED",
                                   sendError="%s: %s" % (type(exc).__name__, exc))
                return None, None, self._result(STATUS_BLOCKED, "E_SEND_NOT_SUBMITTED", str(exc),
                                                request_id=request_id, journal=journal)
            return None, None, self._unknown(journal, "E_SEND_UNCONFIRMED",
                                             "send failed after submitting (%s: %s); delivery unknown, never resending%s"
                                             % (type(exc).__name__, exc, self._delivery_unknown_note(journal)),
                                             request_id=request_id)
        journal.transition("submitted", clickedAt=self._clock())
  # The returned Binding IS the native-acceptance proof: existing adapters
  # confirm this turn's user message in the DOM before returning it.
        user_ref = {"key": binding.user_message_id, "index": None,
                    "textSha256": sha256_text(prompt), "via": "send_and_confirm"}
        journal.transition("native_accepted", acceptedAt=self._clock(), userMessage=user_ref)
        self._log(journal, "submitted + native_accepted via send_and_confirm binding")
        self._record_identity(journal, user_msg_id=binding.user_message_id)
        return binding, user_ref, None

  # -- attachments (upload lifecycle) -------------------------------------

    STATUS_FINISHED = STATUS_FINISHED
    STATUS_BLOCKED = STATUS_BLOCKED
    INLINE_TEXT_MAX_TOTAL_BYTES = _att.INLINE_TEXT_MAX_TOTAL_BYTES
    INLINE_TEXT_MAX_FILES = _att.INLINE_TEXT_MAX_FILES
    _INLINE_TEXT_SUFFIXES = _att.INLINE_TEXT_SUFFIXES

    def _inline_attachments(self, attachments: List[str],
                            *, request_id: str) -> Tuple[Optional[Tuple[str, Dict[str, Any]]],
                                                         Optional[LifecycleResult]]:
        return _att.inline_attachments(self, attachments, request_id=request_id)

    def _attachment_capability_error(self, request_id: str,
                                     identity: Optional[Dict[str, Any]] = None) -> Optional[LifecycleResult]:
        return _att.attachment_capability_error(self, request_id, identity)

    def _validate_attachments(self, attachments: List[str], *, request_id: str,
                              identity: Dict[str, Any]) -> Tuple[Optional[List[Dict[str, Any]]],
                                                                 Optional[LifecycleResult]]:
        return _att.validate_attachments(self, attachments, request_id=request_id, identity=identity)

    async def _upload_attachments(self, journal: SendJournal, files: List[Dict[str, Any]],
                                  request_id: str, *,
                                  raise_on_recoverable: bool = False) -> Optional[LifecycleResult]:
        return await _att.upload_attachments(
            self, journal, files, request_id, raise_on_recoverable=raise_on_recoverable)

    async def _inline_after_upload_failure(
            self, journal: SendJournal, attachments: List[str], exc: AttachmentUploadError,
            request_id: str) -> Tuple[Optional[str], Optional[LifecycleResult]]:
        return await _att.inline_after_upload_failure(self, journal, attachments, exc, request_id)

    def _bind_attachments(self, journal: SendJournal, user_ref: Dict[str, Any],
                          binding: Binding) -> None:
        _att.bind_attachments(self, journal, user_ref, binding)

    def _record_attachments(self, journal: SendJournal, evidence: Dict[str, Any]) -> None:
  # SendJournal.record_attachments is the authority; the update() fallback
  # keeps the same atomic persistence for journals without the method (no
  # second state store).
        fn = getattr(journal, "record_attachments", None)
        if callable(fn):
            fn(evidence)
        else:
            journal.update(attachments=evidence)

    def _record_identity(self, journal: SendJournal, **fields: Any) -> None:
  # SendJournal.record_identity is the authority; the fallback keeps
  # the same identity fields in the journal for journals without the method.
        fields = {k: v for k, v in fields.items() if v is not None}
        if not fields:
            return
        fn = getattr(journal, "record_identity", None)
        if callable(fn):
            fn(**fields)
            return
        ident = dict(journal.data.get("identity") or {})
        for key, target in (("url", "chatUrl"), ("chat_id", "chatId"), ("target_id", "targetId"),
                            ("user_msg_id", "userMsgId"), ("assistant_msg_id", "assistantMsgId")):
            if key in fields:
                ident[target] = fields[key]
        journal.update(identity=ident)

  # -- acceptance / observation -------------------------------------------

    async def _await_acceptance(self, journal: SendJournal,
                                prompt: str, *,
                                timeout_s: Optional[float] = None) -> Tuple[Optional[Dict], Optional[Tuple[str, str]]]:
        adapter = self.adapter
        window = self.acceptance_timeout_s if timeout_s is None else timeout_s
        if _has(adapter, "native_accept"):
            ref = await adapter.native_accept(prompt, timeout_s=window,
                                              interval_s=self.acceptance_interval_s)
            return ref, None
        deadline = self._clock() + window
        while self._clock() < deadline:
            snap = None
            try:
                snap = await self._snapshot()
            except Exception as exc:
  # 探针异常必须就地 fail-closed：继续等 deadline，由上层落
  # observation_unknown；绝不因一次探测失败就重发消息。
                self._log(journal, "acceptance probe error (fail closed): %r" % (exc,))
            if snap is not None:
                mismatch = self._chat_mismatch(journal, snap.get("href"))
                if mismatch:
                    return None, ("E_CHAT_MISMATCH", mismatch)
                ref = attribute_user_message(snap.get("items", []), prompt)
                if ref is not None:
                    ref["observedAt"] = self._clock()
                    return ref, None
  # 文本身份匹配失败（站点截断/加标签/重组 DOM）后，用"编辑器已清空 +
  # 面板/助手节点新增"双条件兜底；单条件或未增长一律不成立。
                base = (journal.data.get("baseline") or {}).get("adapter") or {}
                effect = _page_effect_ref(base, snap, sha256_text(prompt))
                if effect is not None:
                    effect["observedAt"] = self._clock()
                    self._log(journal, "native acceptance via page effect (index=%s)"
                              % (effect["index"],))
                    return effect, None
  # 第三信号兜底（漏认补口）：上两路都未命中时，"会话标题较点击前基线变化
  # 且 编辑器已清空"同时成立才认定送达。标题变化也可能来自无关 UI，双条件缺一
  # 不可，绝不放宽为单条件；旧 journal/旧适配器无 title 字段时本信号自然不成立。
                title_ref = _title_change_ref(base, snap, sha256_text(prompt))
                if title_ref is not None:
                    title_ref["observedAt"] = self._clock()
                    self._log(journal, "native acceptance via title+editor-cleared "
                              "(titleBefore=%r titleAfter=%r)"
                              % (title_ref["titleBefore"], title_ref["titleAfter"]))
                    return title_ref, None
            await self._sleeper(self.acceptance_interval_s)
        return None, None

    def _pre_click_reference(self, journal: SendJournal) -> Dict[str, Any]:
        """补 click 门判定的点击前参照：计数取 pre_send_baseline 基线（首次
        click 之前冻结），会话身份取 journal identity——绝不拿当前页面当参照，
        否则"已生效"会被误判成"未变化"。"""
        base = (journal.data.get("baseline") or {}).get("adapter") or {}
        ident = journal.data.get("identity") or {}
        return {"uqCount": base.get("uqCount"), "panelCount": base.get("panelCount"),
                "chatUrl": ident.get("chatUrl"), "chatId": ident.get("chatId")}

    async def _gated_retry_acceptance(self, journal: SendJournal, prompt: str,
                                      carry_err: Optional[Tuple[str, str]] = None,
                                      ) -> Tuple[Optional[Dict], Optional[Tuple[str, str]], Dict[str, Any]]:
        """确认失败后的"有门补 click"（最多 SEND_RETRY_MAX_CLICKS 次）。仍是
        同一次发送尝试：journal 停留在 submitted，补 click 被接受即继续原生命
        周期；任一门不满足、门快照取不到（fail-closed）或补 click 投递未知，
        都立即放弃并沿原失败路径落账。每轮顺序固定：先退避等待（给首次点击
        一个生效窗口），再取新快照做五重门，门过零延迟立即点击——门判定用的
        计数/编辑器/stop 状态必须反映点击瞬间的页面；若先取快照过门再睡退避，
        睡醒时页面可能已变（首次点击在睡眠期间生效），补点就会打空或打错
        （TOCTOU）。确认窗口缩到 SEND_RETRY_ACCEPTANCE_TIMEOUT_S。
        返回 (user_ref, accept_err, send_evidence)。"""
        ref = self._pre_click_reference(journal)
        rounds: List[Dict[str, Any]] = []
        final_snapshot: Dict[str, Any] = {}
        accepted_ref: Optional[Dict[str, Any]] = None
        accept_err: Optional[Tuple[str, str]] = None
        retry_count = 0
        decision = "retry_exhausted"
        for round_no in range(1, SEND_RETRY_MAX_CLICKS + 1):
  # 先退避再取快照：快照必须代表"即将点击的这一刻"的页面，而不是 4 秒前的
  # 旧状态。顺序绝不能反过来——先门后睡就是 TOCTOU。
            await self._sleeper(SEND_RETRY_BACKOFF_S)
            snap = None
            try:
                snap = await self._snapshot()
            except Exception as exc:
                self._log(journal, "send retry gate round=%d snapshot error (fail closed): %r"
                          % (round_no, exc))
            if not isinstance(snap, dict) or not snap:
                rounds.append({"round": round_no, "allowed": False,
                               "gates": {"snapshot": {"pass": False, "reason": "snapshot-unavailable"}},
                               "snapshot": {}, "summary": "gates[snapshot=unavailable]"})
                decision = "gate_data_unavailable"
                break
            verdict = _send_retry_gate_round(snap, ref, getattr(self.adapter, "chat_id_from_url", None))
            final_snapshot = verdict["snapshot"]
            entry = {"round": round_no, "allowed": bool(verdict["allowed"]),
                     "gates": verdict["gates"], "snapshot": verdict["snapshot"],
                     "summary": _gates_summary(verdict["gates"])}
            rounds.append(entry)
            self._log(journal, "send retry gate round=%d allowed=%s %s"
                      % (round_no, verdict["allowed"], entry["summary"]))
            if not verdict["allowed"]:
                decision = "gate_blocked"
                break
  # 门过零延迟立即点击：这里绝不能再有任何 sleep——门刚看过页面，越快点
  # 越能保证门数据与点击瞬间一致。
            try:
                click = await self.adapter.click_send()
            except Exception as exc:
                entry["click"] = {"error": "%s: %s" % (type(exc).__name__, exc)}
                entry["summary"] += " click=unknown"
                self._log(journal, "retry click round=%d delivery unknown (%s: %s); never clicking again"
                          % (round_no, type(exc).__name__, exc))
                decision = "click_unknown"
                break
            entry["click"] = dict(click) if isinstance(click, dict) else {"clicked": False, "reason": str(click)}
            if not click.get("clicked"):
                entry["summary"] += " click=refused"
                self._log(journal, "retry click round=%d refused by page (%s); stop retrying"
                          % (round_no, click.get("reason", "")))
                decision = "click_refused"
                break
            retry_count = round_no
            entry["summary"] += " click=delivered"
            self._log(journal, "retry click round=%d delivered; re-awaiting acceptance (window=%ss)"
                      % (round_no, SEND_RETRY_ACCEPTANCE_TIMEOUT_S))
            accepted_ref, accept_err = await self._await_acceptance(
                journal, prompt, timeout_s=SEND_RETRY_ACCEPTANCE_TIMEOUT_S)
            if accepted_ref is not None:
                entry["accepted"] = True
                entry["summary"] += " accepted"
                decision = "accepted_on_retry"
                break
            entry["accepted"] = False
            entry["summary"] += " not-accepted"
            if accept_err is not None:
                decision = "chat_mismatch_on_retry"
                break
        evidence = {"retryCount": retry_count, "decision": decision,
                    "maxClicks": SEND_RETRY_MAX_CLICKS,
                    "backoffSeconds": SEND_RETRY_BACKOFF_S,
                    "retryWindowSeconds": SEND_RETRY_ACCEPTANCE_TIMEOUT_S,
                    "reference": ref, "finalSnapshot": final_snapshot, "rounds": rounds}
        journal.update(sendAcceptance=evidence)
        if accepted_ref is not None:
            self._log(journal, "send confirmed via gated retry (retryCount=%d)" % retry_count)
            return accepted_ref, None, evidence
        return None, (accept_err or carry_err), evidence

    async def _observe(self, journal: SendJournal, binding: Binding, prompt: str,
                       request_id: str, *, recovered: bool = False) -> LifecycleResult:
        if journal.state != "observing":  # recovery may re-enter from observing itself
            journal.transition("observing")
        self._log(journal, "observing bound reply (collect_reply)")
        recorder = _FrameRecorder(self.adapter.make_sampler(binding, prompt=prompt))
  # 取消通路：cancel-request.json 由 guanjia_stop 落盘（与 managed 会话
  # 同一协议；run 目录 = journal 上级，journal 位于 <data>/runs/<runId>/browser/）。
  # 采样间隙发现请求 → 点击站点自身的停止按钮 → 站点中断 → 走既有 interrupted
  # 诚实路径。适配器未实现取消（如 deepseek）或点击未命中时绝不置位——
  # 自然完成的 run 保持 completed，绝不被误标成「已取消/部分回复」。
        cancel_path = self.journal_path.parent.parent / "cancel-request.json"
        cancel_clicked = False

        async def sample(remaining_s: float):
  # collect_reply 的采样回调（纯可调用透传）：采样间隙检查取消请求。
            nonlocal cancel_clicked
            if not cancel_clicked and cancel_path.is_file():
                if _has(self.adapter, "cancel_generation"):
                    try:
                        if await self.adapter.cancel_generation():
                            cancel_clicked = True
                    except Exception:
                        pass  # 本轮点击未命中，下一轮采样再判
            return await recorder(remaining_s)

  # 完成驱动 ≠ 无限观察：timeout_s=None 用 480s 本地观察预算（长文生成
  # 常超 3min；这是本地观察窗口，不是任务截止，远端生成与 tab 都不受影响）。
  # 预算耗尽 → observation_unknown，绝不调用 cancel_generation。
        budget = 480.0 if self.timeout_s is None else self.timeout_s
        journal.update(observationBudget={
            "seconds": budget,
            "source": "completion_driven" if self.timeout_s is None else "explicit_timeout"})
        try:
            result = await self._collect(sample, binding, timeout_s=budget,
                                         interval_s=self.interval_s,
                                         probe_timeout_s=self.probe_timeout_s,
                                         stable_samples=self.stable_samples,
                                         clock=self._clock, sleeper=self._sleeper)
        except Exception as exc:
            return self._unknown(journal, "E_OBSERVATION_TRANSPORT",
                                 "observation transport failed (%s: %s); remote generation left running, no resend"
                                 % (type(exc).__name__, exc), request_id=request_id, recorder=recorder,
                                 recovered=recovered)
  # 续聊标识落真实会话：URL 稳定化（如 Gemini /app → /app/<chatId>）
  # 发生在发送后，用适配器的稳定化结果刷新 journal identity，使
  # receipt.native_session_id 指向可直接续聊的具体会话。
        stab = getattr(self.adapter, "stabilized_url", "")
        ident_now = journal.data.get("identity") or {}
        if stab and stab != ident_now.get("chatUrl"):
            new_id = chat_id_from_url(stab, getattr(self.adapter, "chat_id_from_url", None))
            journal.update(identity={**ident_now, "chatUrl": stab,
                                     "chatId": new_id or ident_now.get("chatId")})
        status = getattr(result, "status", "")
        if cancel_clicked and status == "completed":
  # 站点终态由用户取消点击触发：按取消落账（部分内容保留），不冒充完成。
            journal.transition("interrupted", lastError="E_CANCEL_REQUESTED",
                               terminal=self._frame_terminal(recorder))
            return self._result(STATUS_INTERRUPTED, "E_CANCEL_REQUESTED",
                                "用户请求取消：已点击站点停止按钮，保留已生成内容（部分回复）",
                                request_id=request_id, journal=journal, recovered=recovered,
                                reply_text=getattr(result, "text", ""),
                                raw_html=getattr(result, "raw_html", ""),
                                site_terminal=self._frame_terminal(recorder))
        if status == "completed":
            return self._finish(journal, result, recorder, request_id, recovered=recovered)
        if status == "failed":
            journal.transition("failed", lastError="E_SITE_FAILED",
                               terminal=self._frame_terminal(recorder),
                               siteReason=getattr(result, "reason", ""))
            return self._result(STATUS_FAILED, "E_SITE_FAILED", getattr(result, "reason", "site reported failure"),
                                request_id=request_id, journal=journal, recovered=recovered,
                                reply_text=getattr(result, "text", ""), raw_html=getattr(result, "raw_html", ""),
                                site_terminal=self._frame_terminal(recorder))
        if status == "interrupted":
            code = "E_CANCEL_REQUESTED" if cancel_clicked else "E_GENERATION_INTERRUPTED"
            reason = ("用户请求取消：已点击站点停止按钮，保留已生成内容（部分回复）"
                      if cancel_clicked else getattr(result, "reason", "generation interrupted"))
            journal.transition("interrupted", lastError=code,
                               terminal=self._frame_terminal(recorder),
                               siteReason=getattr(result, "reason", ""))
            return self._result(STATUS_INTERRUPTED, code, reason,
                                request_id=request_id, journal=journal, recovered=recovered,
                                reply_text=getattr(result, "text", ""), raw_html=getattr(result, "raw_html", ""),
                                site_terminal=self._frame_terminal(recorder))
  # incomplete: local observation budget exhausted — NOT a site failure.
  # 先做一次只读回读补证（不点取消、不重发）：回答常常恰好在预算边界完成，
  # 直接判 unknown 会把"已生成"误报成失败。回读仍不成立才落 delivery_uncertain。
        readback = await self._readback_after_budget(sample, binding, journal)
        rb_status = getattr(readback, "status", "") if readback is not None else ""
        best_text = getattr(readback, "text", "") if readback is not None else ""
        if len(best_text) < len(getattr(result, "text", "") or ""):
            best_text = getattr(result, "text", "")
        best_html = getattr(readback, "raw_html", "") if readback is not None else ""
        if not best_html:
            best_html = getattr(result, "raw_html", "")
  # 用户取消后不能落 delivery_uncertain（远端已按请求停）；保留已生成内容，
  # 明确按 interrupted 收口。回读只读，绝不再次点击取消。
        if cancel_clicked:
            journal.transition("interrupted", lastError="E_CANCEL_REQUESTED",
                               terminal=self._frame_terminal(recorder))
            return self._result(STATUS_INTERRUPTED, "E_CANCEL_REQUESTED",
                                "用户请求取消：已点击站点停止按钮，保留已生成内容（部分回复）",
                                request_id=request_id, journal=journal, recovered=recovered,
                                reply_text=best_text, raw_html=best_html)
        if rb_status == "completed":
            self._log(journal, "budget-exhausted readback proved completion (len=%d)"
                      % len(getattr(readback, "text", "") or ""))
            return self._finish(journal, readback, recorder, request_id, recovered=recovered)
        if rb_status == "failed":
            journal.transition("failed", lastError="E_SITE_FAILED",
                               terminal=self._frame_terminal(recorder))
            return self._result(STATUS_FAILED, "E_SITE_FAILED",
                                getattr(readback, "reason", "site reported failure"),
                                request_id=request_id, journal=journal, recovered=recovered,
                                reply_text=getattr(readback, "text", ""),
                                raw_html=getattr(readback, "raw_html", ""))
        if rb_status == "interrupted":
            journal.transition("interrupted", lastError="E_GENERATION_INTERRUPTED",
                               terminal=self._frame_terminal(recorder))
            return self._result(STATUS_INTERRUPTED, "E_GENERATION_INTERRUPTED",
                                getattr(readback, "reason", "generation interrupted"),
                                request_id=request_id, journal=journal, recovered=recovered,
                                reply_text=getattr(readback, "text", ""),
                                raw_html=getattr(readback, "raw_html", ""))
        return self._unknown(journal, DELIVERY_UNCERTAIN,
                             "已确认发送，但回复未在本地观察窗内证实；远端生成未取消，绝不重发",
                             request_id=request_id, recorder=recorder, recovered=recovered,
                             reply_text=best_text, raw_html=best_html,
                             delivery_uncertain=True)

    async def _readback_after_budget(self, sample, binding: Binding,
                                     journal: SendJournal) -> Optional[Any]:
        """预算耗尽后的只读补证（不点击取消、不重发、不关闭标签页）。

        复用同一个 collect_reply 与同一个 sampler，只是再给一个短的本地窗口；
        回答已完整时返回 completed，仍不完整时如实返回 incomplete。任何异常
        只记日志并返回 None，由调用方落 observation_unknown + deliveryUncertain。"""
        try:
            result = await self._collect(sample, binding,
                                         timeout_s=OBSERVATION_READBACK_SECONDS,
                                         interval_s=self.interval_s,
                                         probe_timeout_s=self.probe_timeout_s,
                                         stable_samples=self.stable_samples,
                                         clock=self._clock, sleeper=self._sleeper)
        except Exception as exc:
            self._log(journal, "budget-exhausted readback error (fail closed): %r" % (exc,))
            return None
        text = getattr(result, "text", "") or ""
        journal.update(observationReadback={
            "attempted": True,
            "ok": getattr(result, "status", "") == "completed",
            "status": getattr(result, "status", ""),
            "reason": str(getattr(result, "reason", ""))[:200],
            "textLength": len(text),
            "textSha256": sha256_text(text) if text else None,
        })
        return result

    def _finish(self, journal: SendJournal, result: Any, recorder: _FrameRecorder,
                request_id: str, *, recovered: bool = False) -> LifecycleResult:
        text = getattr(result, "text", "") or ""
        raw_html = getattr(result, "raw_html", "") or ""
        reply_sha = sha256_text(text)
        chat_id = journal.data.get("identity", {}).get("chatId") or ""
        frame = recorder.last
        ident = (MessageIdentity.from_frame(frame, chat_id) if frame is not None
                 else MessageIdentity(chat_id, str(getattr(result, "reply_id", "") or ""), reply_sha))
  # extended ReplyResult carries the verified native identity; prefer it
        result_key = getattr(result, "assistant_key", None)
        result_sha = getattr(result, "text_sha256", None)
        if result_key or result_sha:
            ident = MessageIdentity(chat_id, str(result_key or ident.assistant_key),
                                    str(result_sha or ident.text_sha256))
        terminal = (getattr(result, "completion_evidence", None)
                    or (getattr(frame, "completion_evidence", None) if frame is not None else None)
                    or self._frame_terminal(recorder) or {})
        content_preserved = getattr(result, "content_preserved", None)
        if content_preserved is None:
            content_preserved = bool(getattr(frame, "content_preserved", False)) if frame is not None else False
        assistant_message = {**ident.to_dict(), "length": len(text),
                             "replyId": getattr(result, "reply_id", None)}
        reply_path = ""
        observed_at = self._clock()
        if self.evidence is not None:
            md, _html = self.evidence.write_reply(text, raw_html)
            reply_path = str(md)
            if not self.evidence.verify_reply_integrity(reply_sha):
                journal.transition("failed", lastError="E_EVIDENCE_INTEGRITY")
                return self._result(STATUS_FAILED, "E_EVIDENCE_INTEGRITY",
                                    "reply.md sha256 mismatch after write; success not claimed",
                                    request_id=request_id, journal=journal)
            data_for_evidence = journal.to_dict()
            data_for_evidence["observedAt"] = observed_at  # completion time must land in evidence
            self.evidence.write_evidence(build_evidence_payload(
                data_for_evidence, status=STATUS_FINISHED, reply_sha256=reply_sha,
                reply_length=len(text), content_preserved=bool(content_preserved),
                terminal=terminal, identity=ident.to_dict()))
  # journal only claims observed AFTER evidence is persisted + verified
        journal.transition("observed", observedAt=observed_at, assistantMessage=assistant_message,
                           terminal=terminal, replyPath=reply_path, replySha256=reply_sha,
                           contentPreserved=bool(content_preserved))
        self._log(journal, "observed: reply persisted + integrity verified (sha=%s)" % reply_sha[:12])
        self._record_identity(journal, chat_id=chat_id or None,
                              assistant_msg_id=assistant_message.get("assistantKey"))
        return self._result(STATUS_FINISHED, "", "", request_id=request_id, journal=journal,
                            ok=True, recovered=recovered, reply_text=text, reply_sha256=reply_sha,
                            reply_path=reply_path,
                            raw_html=raw_html, content_preserved=bool(content_preserved),
                            completion_evidence=terminal, assistant_message=assistant_message,
                            site_terminal=terminal,
                            observation={"polls": recorder.polls, "cursor": self._cursor(journal, recorder)})

  # -- recovery (NEVER sends) ----------------------------------------------

    def _normalize_journal(self, journal: Union[SendJournal, str, Path, Dict, None]) -> Optional[SendJournal]:
        if journal is None:
            return SendJournal.load(self.journal_path, clock=self._clock)
        if isinstance(journal, SendJournal):
            return journal
        if isinstance(journal, dict):
            return SendJournal(journal.get("journalPath") or self.journal_path, journal, clock=self._clock)
        return SendJournal.load(journal, clock=self._clock)

    async def _recover(self, journal: Optional[SendJournal], *, prompt: Optional[str],
                       request_id: Optional[str]) -> LifecycleResult:
        if journal is None:
            return self._result(STATUS_BLOCKED, "E_NO_JOURNAL",
                                "recover requested but no send journal exists",
                                request_id=request_id or "")
        rid = request_id or journal.request_id
        state = journal.state
        if state == "observed":
            return self._cached_reply(journal, rid)
        if state in ("failed", "interrupted"):
            return self._result(state, journal.data.get("lastError", "E_SITE_FAILED"),
                                "recorded terminal state; nothing resent", request_id=rid,
                                journal=journal, recovered=True, cached=True,
                                site_terminal=journal.data.get("terminal") or {})
        if state == "prepared":
            return self._result(STATUS_BLOCKED, "E_RESUME_NOT_APPLICABLE",
                                "journal state 'prepared' proves nothing was submitted; a fresh run may send",
                                request_id=rid, journal=journal, recovered=True, resend_allowed=True)
        if state == "not_sent":
  # not_sent 是"已证明未提交"的终态，但它的 lastError 才是用户需要看到的
  # 真因（如 E_ATTACHMENT_DROPPED）。恢复只对账，绝不能把原始附件错误覆盖成
  # 泛化的 E_RESUME_NOT_APPLICABLE，让用户误以为只是"不能续跑"。
            original = str(journal.data.get("lastError") or "E_RESUME_NOT_APPLICABLE")
            detail = str(journal.data.get("attachmentError")
                         or "该轮未提交（not_sent）；可重新派工")
            skipped = journal.data.get("inlineFallbackSkipped")
            if skipped:
                detail += "；内联兜底未执行：%s" % skipped
            return self._result(STATUS_BLOCKED, original, detail,
                                request_id=rid, journal=journal, recovered=True, resend_allowed=True)
        if state not in RECONCILABLE_STATES:
            return self._result(STATUS_BLOCKED, "E_RESUME_NOT_APPLICABLE",
                                "journal state %r cannot be reconciled" % state,
                                request_id=rid, journal=journal, recovered=True)

  # state >= submitting: reconcile the ORIGINAL chat by identity, never resend.
        snap = await self._snapshot()
        if snap is not None:
            mismatch = self._chat_mismatch(journal, snap.get("href"))
            if mismatch:
                return self._unknown(journal, "E_CHAT_MISMATCH", mismatch, request_id=rid, recovered=True)
        user_ref = journal.data.get("userMessage")
        if not user_ref and snap is not None:
            if prompt is None and self.evidence is not None:
                prompt = self.evidence.read_prompt()
            if prompt:
                user_ref = attribute_user_message(snap.get("items", []), prompt)
                if user_ref is not None:
                    user_ref = {**user_ref, "reconciled": True, "observedAt": self._clock()}
        if not user_ref:
            return self._unknown(journal, "E_SEND_UNCONFIRMED",
                                 "click may or may not have landed; no user message found; never resending%s"
                                 % self._delivery_unknown_note(journal),
                                 request_id=rid, recovered=True)
        if state in ("submitting", "submitted", "observation_unknown"):
            if journal.state == "submitting":
  # reconciliation PROVES the click landed (user message in DOM)
                journal.transition("submitted", reconciled=True,
                                   submittedAt=journal.data.get("submittedAt") or self._clock())
            journal.transition("native_accepted", acceptedAt=journal.data.get("acceptedAt") or self._clock(),
                               userMessage=user_ref, reconciled=True)
            self._record_identity(journal, user_msg_id=user_ref.get("key"))
            self._log(journal, "recovery reconciled this turn's user message; continuing observation (no resend)")
        if not _has(self.adapter, "bind_turn"):
            return self._unknown(journal, "E_BIND_UNSUPPORTED",
                                 "adapter lacks bind_turn; cannot re-attach observation without sending",
                                 request_id=rid, recovered=True)
        if prompt is None and self.evidence is not None:
            prompt = self.evidence.read_prompt()
        baseline = (journal.data.get("baseline") or {}).get("adapter") or {}
        binding = await self.adapter.bind_turn(user_ref, prompt=prompt or "", request_id=rid, baseline=baseline)
        return await self._observe(journal, binding, prompt or "", rid, recovered=True)

    def _cached_reply(self, journal: SendJournal, rid: str) -> LifecycleResult:
        assistant = journal.data.get("assistantMessage") or {}
        reply_path = journal.data.get("replyPath") or ""
        text = ""
        if reply_path and Path(reply_path).is_file():
            try:
                with Path(reply_path).open("r", encoding="utf-8", newline="") as fh:
                    text = fh.read()
            except OSError:
                text = ""
        elif self.evidence is not None:
            text = self.evidence.read_reply() or ""
        sha = journal.data.get("replySha256") or assistant.get("textSha256") or (sha256_text(text) if text else "")
        return self._result(STATUS_FINISHED, "", "", request_id=rid, journal=journal, ok=True,
                            reply_text=text, reply_sha256=sha, reply_path=reply_path,
                            assistant_message=assistant, site_terminal=journal.data.get("terminal") or {},
                            completion_evidence=journal.data.get("terminal") or {},
                            content_preserved=bool(journal.data.get("contentPreserved", False)),
                            cached=True, recovered=True,
                            observation={"cursor": journal.data.get("cursor") or {}})

  # -- helpers ---------------------------------------------------------------

    async def _discover_identity(self) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        adapter = self.adapter
        href = getattr(adapter, "target_url", "") or ""
        disc: Dict[str, Any] = {}
        if _has(adapter, "discover"):
            disc = await adapter.discover() or {}
            href = disc.get("href") or href
        chat_id = chat_id_from_url(href, getattr(adapter, "chat_id_from_url", None))
        identity = {"site": getattr(adapter, "site_id", ""),
                    "targetId": getattr(adapter, "target_id", ""),
                    "chatUrl": href, "chatId": chat_id}
        return identity, disc

    async def _snapshot(self) -> Optional[Dict[str, Any]]:
        if _has(self.adapter, "snapshot"):
            return await self.adapter.snapshot()
        return None

    def _chat_mismatch(self, journal: SendJournal, href: Optional[str]) -> Optional[str]:
        expected = (journal.data.get("identity") or {}).get("chatId")
        if not expected or not href:
            return None
        current = chat_id_from_url(href, getattr(self.adapter, "chat_id_from_url", None))
        if current is not None and current != expected:
            return ("conversation changed during recovery/acceptance: %r -> %r; never rebinding or resending"
                    % (expected, current))
        return None

    def _refresh_chat_identity(self, journal: SendJournal, conversation_url: str) -> None:
        ident = dict(journal.data.get("identity") or {})
        chat_id = chat_id_from_url(conversation_url, getattr(self.adapter, "chat_id_from_url", None))
        if conversation_url and conversation_url != ident.get("chatUrl"):
            ident["chatUrl"] = conversation_url
        if chat_id and chat_id != ident.get("chatId"):
            ident["chatId"] = chat_id
        journal.update(identity=ident)
  # home -> real conversation jump must update the persisted identity
        self._record_identity(journal, url=ident.get("chatUrl"), chat_id=ident.get("chatId"),
                              target_id=ident.get("targetId"))

    def _frame_terminal(self, recorder: Optional[_FrameRecorder]) -> Dict[str, Any]:
        frame = recorder.last if recorder is not None else None
        evidence = getattr(frame, "completion_evidence", None) if frame is not None else None
        return dict(evidence) if isinstance(evidence, dict) else {}

    def _cursor(self, journal: SendJournal, recorder: Optional[_FrameRecorder] = None) -> Dict[str, Any]:
        baseline = journal.data.get("baseline") or {}
        frame = recorder.last if recorder is not None else None
        text = getattr(frame, "text", "") or "" if frame is not None else ""
        return {
            "baselineAssistantKeys": [a.get("key") for a in baseline.get("assistant", [])],
            "lastAssistantKey": (getattr(frame, "assistant_key", None) or getattr(frame, "reply_id", None)) if frame is not None else None,
            "lastAssistantSha256": sha256_text(text) if frame is not None else None,
            "lastTextLength": len(text),
            "polls": recorder.polls if recorder is not None else 0,
            "lastObservedAt": self._clock(),
        }

    def _mark_unknown(self, journal: SendJournal, code: str, cursor: Dict[str, Any]) -> None:
        if journal.state != "observation_unknown":
            journal.transition("observation_unknown", lastError=code, cursor=cursor)
        else:
            journal.update(lastError=code, cursor=cursor)

    def _delivery_unknown_note(self, journal: SendJournal) -> str:
        """E_SEND_UNCONFIRMED 类 message 的统一尾注（纯信息补充，不改判定与
        "unknown 后永不重发"契约）：会话 URL 取 journal identity.chatUrl，
        未记录时如实写"会话 URL 未知"；救回指引只指向既有只读查询/恢复通路
        （对同一 runId 再查会自动 CDP 补证救回），绝不暗示可重发。"""
        chat_url = str((journal.data.get("identity") or {}).get("chatUrl") or "").strip()
        where = ("会话 URL=%s" % chat_url) if chat_url else "会话 URL 未知"
        return ("（%s；若消息实际已发出，用查询工具对同一 runId 再查会自动 CDP 补证救回；"
                "绝不重发）" % where)

    def _unknown(self, journal: SendJournal, code: str, message: str, *, request_id: str,
                 recorder: Optional[_FrameRecorder] = None, recovered: bool = False,
                 reply_text: str = "", raw_html: str = "",
                 delivery_uncertain: bool = False,
                 send_evidence: Optional[Dict[str, Any]] = None) -> LifecycleResult:
        cursor = self._cursor(journal, recorder)
        self._mark_unknown(journal, code, cursor)
        if delivery_uncertain:
            journal.update(deliveryUncertain=True, budgetCause=code)
        self._log(journal, "observation_unknown (%s); tab/target/generation untouched, no resend" % code)
        return self._result(STATUS_OBSERVATION_UNKNOWN, code, message, request_id=request_id,
                            journal=journal, recovered=recovered, reply_text=reply_text, raw_html=raw_html,
                            observation={"cursor": cursor, "polls": recorder.polls if recorder else 0},
                            site_terminal={**(send_evidence or {}), **self._frame_terminal(recorder)},
                            delivery_uncertain=delivery_uncertain)

    def _log(self, journal: SendJournal, message: str) -> None:
        if self.evidence is not None:
            self.evidence.log("[%s] %s" % (journal.request_id, message))

    def _result(self, status: str, error_code: str, error: str, *, request_id: str,
                journal: Optional[SendJournal] = None, ok: bool = False,
                **extra: Any) -> LifecycleResult:
        ident = extra.pop("identity", None)
        if ident is None:
            ident = (journal.data.get("identity") if journal is not None else None) or {}
        return LifecycleResult(
            ok=ok, status=status, site=getattr(self.adapter, "site_id", ""),
            request_id=request_id, error_code=error_code, error=error,
            turn_id=(journal.data.get("turnId") if journal is not None else "") or "",
            identity=ident,
            user_message=(journal.data.get("userMessage") if journal is not None else None) or {},
            config=(journal.data.get("config") if journal is not None else None) or {},
            send_state=journal.send_state() if journal is not None else {},
            attachments=(journal.data.get("attachments") if journal is not None else None) or {},
            journal_path=str(journal.path) if journal is not None else str(self.journal_path),
            **extra)

async def recover(journal: Union[SendJournal, str, Path, Dict, None], adapter: Any, *,
                  prompt: Optional[str] = None, evidence: Optional[EvidenceStore] = None,
                  journal_path: Union[str, Path, None] = None, request_id: Optional[str] = None,
                  clock: Callable[[], float] = time.time,
                  sleeper: Callable[[float], Any] = asyncio.sleep,
                  collect: Optional[Callable] = None,
                  timeout_s: Optional[float] = 180.0, interval_s: float = 0.4,
                  stable_samples: int = 2, probe_timeout_s: float = 10.0) -> LifecycleResult:
    """Crash recovery entry: reconcile, NEVER resend.

    journal: SendJournal | journal path | journal dict | None (loads journal_path).
    state >= submitting -> verify the ORIGINAL chat + this turn's user message
    by identity; found -> continue observation/collection; missing or budget
    exhausted -> observation_unknown + cursor (remote generation untouched).
    """
    path = journal_path
    if path is None:
        if isinstance(journal, SendJournal):
            path = journal.path
        elif isinstance(journal, dict):
            path = journal.get("journalPath")
        elif isinstance(journal, (str, Path)):
            path = journal
    if path is None and evidence is not None:
        path = evidence.journal_path
    if path is None:
        return LifecycleResult(ok=False, status=STATUS_BLOCKED, error_code="E_NO_JOURNAL",
                               error="recover requires a journal or journal_path")
    lc = ChatLifecycle(adapter, evidence=evidence, journal_path=path, clock=clock, sleeper=sleeper,
                       collect=collect, timeout_s=timeout_s, interval_s=interval_s,
                       stable_samples=stable_samples, probe_timeout_s=probe_timeout_s)
    return await lc.recover(journal, prompt=prompt, request_id=request_id)

__all__ = [
    "STATUS_FINISHED", "STATUS_OBSERVATION_UNKNOWN", "STATUS_BLOCKED", "STATUS_FAILED", "STATUS_INTERRUPTED",
    "AttachmentUnsupportedError", "AttachmentUploadError",
    "LifecycleAdapter", "LifecycleResult", "ChatLifecycle", "recover",
]