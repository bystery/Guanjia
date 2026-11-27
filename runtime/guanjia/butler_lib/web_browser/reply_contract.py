"""Site-neutral reply acceptance (layer 3). A site adapter must supply real
DOM/event facts; this contract never invents them.

Fail-closed association:
  * association proven for THIS turn            -> keep observing;
  * association evidence temporarily disappears -> reset stability, wait for
    re-identification (a None probe / ``association="lost"``);
  * association cannot be established           -> never accept, end incomplete
    (``association="unverified"``, historical parent/key, integrity mismatch).
A historical reply is NEVER used to fill a turn, even when the page shows
non-empty text: the adapter reports the identity triple + association, and this
layer refuses any terminal acceptance that is not provably bound to this turn.

Identity triple: conversation_id + assistant_key +
text_sha256, plus this turn's user_message_id. ``text_sha256`` is the sha256 of
the EXTRACTED reply text (use :func:`reply_text_sha256`), not of raw_html.

Empty-text completion: a pure formula/table/code reply whose
extracted text is empty still completes when raw_html is intact, terminal
evidence is observed and content_preserved is True. text.strip() is never forced
non-empty. Images/charts/canvas are flagged by the extractor as needing separate
capture (content_preserved=False) — they are not pretended complete.
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field

from .identity import sha256_text


class ReplyContractError(RuntimeError):
    pass


# Association states a frame may report. None/"verified" = bound to this turn
# (subject to the parent/prior/triple checks below); "lost"/"unverified" =
# fail-closed (reset stability, never terminal).
_ASSOCIATION_OK = frozenset({None, "verified"})
_ASSOCIATION_FAIL = frozenset({"lost", "unverified"})


def reply_text_sha256(text: str) -> str:
    """Canonical text_sha256 for the identity triple (sha256 of extracted text).

    Thin compatibility wrapper over identity.sha256_text (the single authoritative
    implementation); the strict str gate is this layer's own semantic — adapters
    MUST populate text_sha256 with the extracted reply text, never raw_html.
    """
    if not isinstance(text, str):
        raise ReplyContractError("text_sha256 requires the extracted reply text")
    return sha256_text(text)


@dataclass(frozen=True)
class Binding:
    conversation_id: str
    request_id: str
    user_message_id: str
    prior_reply_ids: frozenset[str] = field(default_factory=frozenset)
  # --- identity triple extension (adapters populate; optional so the
  # existing positional/keyword construction stays compatible) ---
    assistant_key: str | None = None  # expected native assistant node key
    text_sha256: str | None = None  # expected reply text sha (if known)
    prior_assistant_keys: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self):
        if any(not isinstance(value, str) or not value for value in (
            self.conversation_id, self.request_id, self.user_message_id,
        )):
            raise ReplyContractError("bind the conversation and actually accepted user message")


@dataclass(frozen=True)
class ReplyFrame:
    conversation_id: str
    parent_user_id: str
    reply_id: str
    text: str
    raw_html: str
    status: str  # generating / completed / unknown / error / interrupted
    completion_evidence: dict | None = None
    content_preserved: bool = False  # adapter must check the extraction outcome
  # --- identity triple + association extension ---
    assistant_key: str | None = None  # native assistant node key (e.g. data-virtual-list-item-key)
    text_sha256: str | None = None  # sha256 of text (reply_text_sha256); integrity-checked
    association: str | None = None  # None/verified=bound; lost/unverified=fail-closed

    def __post_init__(self):
        if self.association not in _ASSOCIATION_OK | _ASSOCIATION_FAIL:
            raise ReplyContractError(
                "association must be None/'verified'/'lost'/'unverified'")


@dataclass(frozen=True)
class ReplyResult:
    status: str  # completed / incomplete / failed / interrupted
    text: str
    reply_id: str | None
    reason: str
    raw_html: str = ""
  # --- evidence + identity carried back for the backend / EvidenceStore ---
    content_preserved: bool = False
    completion_evidence: dict | None = None
    assistant_key: str | None = None
    text_sha256: str | None = None


async def collect_reply(sample, binding: Binding, *, timeout_s=120, interval_s=0.15,
                        probe_timeout_s=10, stable_samples=2, clock=time.monotonic,
                        sleeper=asyncio.sleep):
    """A sentence pause never completes a turn. sample(remaining_s) is read-only.

    Completion proof must be taken from an actually verified site-specific state,
    not filled with a constant by an adapter. Offline tests verify this contract,
    not the correctness of a website's proof selector.

    Status mapping is explicit (never collapsed to UNKNOWN): completed /
    incomplete / failed / interrupted. ``incomplete`` is the fail-closed outcome
    when association cannot be established or the budget expires; the caller
    (backend) maps it to observation_unknown WITHOUT closing the tab or resending.
    """
    if stable_samples < 2 or timeout_s <= 0 or probe_timeout_s <= 0 or interval_s <= 0:
        raise ValueError("positive budgets/interval and at least two terminal samples required")
    deadline = clock() + timeout_s
    last = None
    current_id = None
    current_key = None
    candidate = None
    stable = 0
    reason = "deadline reached without a confirmed complete reply"
    while (remaining := deadline - clock()) > 0:
        try:
            async with asyncio.timeout(min(probe_timeout_s, remaining)):
                frame = await sample(min(probe_timeout_s, remaining))
        except TimeoutError:
            frame = None
        if frame is None:
  # Association evidence temporarily gone (unreadable probe) -> wait for
  # re-identification. "读不到" != "没变化": never accumulate stability.
            stable, candidate = 0, None
            reason = "association evidence temporarily unavailable; waiting for re-identification"
        elif not isinstance(frame, ReplyFrame):
            raise ReplyContractError("sample must return ReplyFrame or None")
        elif frame.conversation_id != binding.conversation_id:
            raise ReplyContractError("browser conversation changed while collecting")
        elif frame.association in _ASSOCIATION_FAIL:
  # FAIL-CLOSED: association not established. Even a non-empty reply is
  # refused — never fill this turn with historical/unassociated text.
            stable, candidate = 0, None
            reason = ("reply association unverified; refusing historical/non-empty fill"
                      if frame.association == "unverified"
                      else "reply association temporarily lost; waiting for re-identification")
        elif frame.parent_user_id != binding.user_message_id or frame.reply_id in binding.prior_reply_ids:
            stable, candidate = 0, None  # history is never a new reply
            reason = "historical or foreign-parent reply rejected"
        elif binding.prior_assistant_keys and frame.assistant_key in binding.prior_assistant_keys:
            stable, candidate = 0, None  # historical native assistant key
            reason = "historical assistant key rejected"
        elif binding.assistant_key and frame.assistant_key and frame.assistant_key != binding.assistant_key:
            stable, candidate = 0, None  # a different message than this turn bound
            reason = "assistant key does not match this turn's binding"
        elif frame.text_sha256 is not None and frame.text_sha256 != reply_text_sha256(frame.text):
            stable, candidate = 0, None  # integrity: text does not match its declared sha
            reason = "reply text_sha256 integrity mismatch"
        else:
            if not frame.reply_id or not isinstance(frame.text, str) or not isinstance(frame.raw_html, str):
                raise ReplyContractError("invalid reply identity/content")
            if current_id is not None and frame.reply_id != current_id:
                raise ReplyContractError("reply identity changed inside one request")
            if (current_key is not None and frame.assistant_key is not None
                    and frame.assistant_key != current_key):
                raise ReplyContractError("assistant identity changed inside one request")
  # Association is proven for this frame: only a bound frame may become
  # the partial reply carried back on an incomplete outcome.
            reason = "deadline reached without a confirmed complete reply"
            current_id, last = frame.reply_id, frame
            if frame.assistant_key is not None:
                current_key = frame.assistant_key
            if frame.status in {"error", "interrupted"}:
                return ReplyResult("failed" if frame.status == "error" else "interrupted",
                                   frame.text, current_id, frame.status, frame.raw_html,
                                   content_preserved=frame.content_preserved,
                                   completion_evidence=frame.completion_evidence,
                                   assistant_key=frame.assistant_key, text_sha256=frame.text_sha256)
            if frame.status not in {"generating", "completed", "unknown"}:
                raise ReplyContractError("unknown generation status")
            proof = frame.completion_evidence
            terminal = (frame.status == "completed" and frame.content_preserved is True
                        and bool(frame.raw_html.strip()) and isinstance(proof, dict)
                        and proof.get("reply_id") == current_id
                        and proof.get("kind") in {"provider_completion_event", "verified_reply_terminal_state"}
                        and proof.get("observed") is True)
  # Identity triple is part of the stability signature: a key/sha change
  # is a different observation, never a "stable" continuation.
            signature = (frame.text, frame.raw_html,
                         json.dumps(proof, sort_keys=True, ensure_ascii=False),
                         frame.assistant_key, frame.text_sha256)
  # Empty-text completion: terminal already verified raw_html is non-empty
  # and content_preserved is True. The extracted text may legitimately be
  # empty (pure formula/table/code whose plain-text node yields nothing);
  # do NOT force frame.text.strip() non-empty and cancel that completion.
            if terminal:
                stable = stable + 1 if signature == candidate else 1
                candidate = signature
                if stable >= stable_samples:
                    return ReplyResult("completed", frame.text, current_id,
                                       "bound reply with observed terminal evidence", frame.raw_html,
                                       content_preserved=frame.content_preserved,
                                       completion_evidence=proof,
                                       assistant_key=frame.assistant_key, text_sha256=frame.text_sha256)
            else:
                stable, candidate = 0, None
        await sleeper(min(interval_s, max(0, deadline - clock())))
    return ReplyResult("incomplete", last.text if last else "", current_id,
                       reason, last.raw_html if last else "",
                       content_preserved=last.content_preserved if last else False,
                       completion_evidence=last.completion_evidence if last else None,
                       assistant_key=current_key, text_sha256=last.text_sha256 if last else None)
