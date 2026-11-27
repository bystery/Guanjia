"""Persistent send-intent journal — the anti-duplicate-send state machine.

Site-neutral core (schema ``butler-web-send-intent/2``); no site selectors, no
network imports. The journal is the single source of truth for
"may this message already have been sent?":

    prepared -> submitting -> submitted -> native_accepted -> observing -> observed

``submitting`` is persisted BEFORE the send click, so a crash inside the click
window is always reconciled (never blindly resent). Branch states:

    not_sent             proven NOT submitted (page-side evidence); a fresh
                         run may send again.
    observation_unknown  may have been submitted; recovery reconciles by
                         message identity, never resends; carries a cursor.
    failed               the site explicitly failed this turn.
    interrupted          generation was explicitly interrupted.

Every write is atomic (``.tmp`` + ``os.replace``, ``write_text(newline="")``
so CRLF content survives byte-exact for sha256 checks) and immediately
readable back via :meth:`SendJournal.load`.
"""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional, Union

SCHEMA_JOURNAL = "butler-web-send-intent/2"

# Linear happy-path order. "state >= submitting" in the contract means
# may_have_sent() below: every state that is not prepared/not_sent.
LINEAR_STATES = ("prepared", "submitting", "submitted", "native_accepted", "observing", "observed")
BRANCH_STATES = ("not_sent", "observation_unknown", "failed", "interrupted")
TERMINAL_STATES = ("observed", "not_sent", "failed", "interrupted")

# States from which crash recovery must reconcile (never resend).
RECONCILABLE_STATES = frozenset({"submitting", "submitted", "native_accepted", "observing", "observation_unknown"})

# Everything except prepared/not_sent may already have reached the site.
MAY_HAVE_SENT = frozenset(LINEAR_STATES[1:]) | frozenset({"observation_unknown", "failed", "interrupted"})

# Legal transitions. observation_unknown re-enters the linear path ONLY via
# recovery reconciliation (identity-proven), never via a fresh send.
TRANSITIONS: Dict[str, frozenset] = {
    "prepared": frozenset({"submitting", "not_sent"}),
    "submitting": frozenset({"submitted", "not_sent", "observation_unknown", "failed"}),
    "submitted": frozenset({"native_accepted", "observation_unknown", "failed"}),
    "native_accepted": frozenset({"observing", "observation_unknown", "failed"}),
    "observing": frozenset({"observed", "observation_unknown", "failed", "interrupted"}),
    "observation_unknown": frozenset({"native_accepted", "observing", "observed", "failed", "interrupted"}),
    "observed": frozenset(),
    "not_sent": frozenset(),
    "failed": frozenset(),
    "interrupted": frozenset(),
}


class JournalError(RuntimeError):
    """Base journal error; carries a stable error_code for receipts."""

    error_code = "E_JOURNAL"

    def __init__(self, message: str, *, error_code: Optional[str] = None):
        super().__init__(message)
        if error_code:
            self.error_code = error_code


class InvalidTransition(JournalError):
    error_code = "E_INVALID_TRANSITION"


class DuplicateSendError(JournalError):
    error_code = "E_DUPLICATE_SEND"


def may_have_sent(state: Optional[str]) -> bool:
    """True when the message may already have reached the site (state >= submitting)."""
    return state in MAY_HAVE_SENT


def is_terminal(state: Optional[str]) -> bool:
    return state in TERMINAL_STATES


def atomic_write_text(path: Union[str, Path], text: str) -> Path:
    """Atomic, byte-exact text write: random-suffix .tmp + os.replace,
    newline="" (no CRLF translation). 随机后缀：同目录可能并发写同名临时文件
    （固定 ".tmp" 会互相截断/串写），随机名让各写者互不相见。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name("%s.tmp-%s-%s" % (p.name, os.getpid(), uuid.uuid4().hex[:8]))
    try:
        tmp.write_text(text, encoding="utf-8", newline="")
        os.replace(tmp, p)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return p


def atomic_write_json(path: Union[str, Path], obj: Dict[str, Any]) -> Path:
    return atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=1))


def read_json(path: Union[str, Path]) -> Optional[Dict[str, Any]]:
    """Read back a journal/evidence JSON; missing or corrupt -> None (never raises)."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


class SendJournal:
    """One send intent, persisted atomically at every state change.

    The raw prompt text is NEVER stored here (only sha256 + length); the
    verbatim prompt lives in the evidence store's prompt.txt.
    """

    def __init__(self, path: Union[str, Path], data: Optional[Dict[str, Any]] = None, *, clock=time.time):
        self.path = Path(path)
        self.data: Dict[str, Any] = data if data is not None else {}
        self._clock = clock

  # -- construction / persistence -------------------------------------

    @classmethod
    def create(cls, path: Union[str, Path], *, request_id: str, prompt_sha256: str,
               prompt_length: int, site: str = "", turn_id: str = "", purpose: str = "",
               identity: Optional[Dict[str, Any]] = None, baseline: Optional[Dict[str, Any]] = None,
               config: Optional[Dict[str, Any]] = None, completion: Optional[Dict[str, Any]] = None,
               clock=time.time) -> "SendJournal":
        """Persist a fresh ``prepared`` intent BEFORE any typing/clicking.

        Refuses to overwrite a journal that may already have been sent
        (E_DUPLICATE_SEND). prepared/not_sent journals may be reused.
        """
        existing = cls.load(path, clock=clock)
        if existing is not None and existing.may_have_sent:
            raise DuplicateSendError(
                "send journal already exists in state %r; use recover() to reconcile, never resend"
                % existing.state)
        data = {
            "schema": SCHEMA_JOURNAL,
            "requestId": request_id,
            "turnId": turn_id,
            "purpose": purpose,
            "site": site,
            "identity": dict(identity or {}),
            "prompt": {"sha256": prompt_sha256, "length": prompt_length},
            "baseline": dict(baseline or {}),
            "config": dict(config or {}),
            "completion": dict(completion or {}),
            "state": "prepared",
            "createdAt": clock(),
            "journalPath": str(path),
        }
        journal = cls(path, data, clock=clock)
        journal.save()
        return journal

    @classmethod
    def load(cls, path: Union[str, Path], *, clock=time.time) -> Optional["SendJournal"]:
        data = read_json(path)
        if data is None or not isinstance(data.get("state"), str):
            return None
        return cls(path, data, clock=clock)

    def save(self) -> None:
        self.data["journalPath"] = str(self.path)
        atomic_write_json(self.path, self.data)

    def to_dict(self) -> Dict[str, Any]:
        return json.loads(json.dumps(self.data, ensure_ascii=False))  # deep copy, JSON-safe

  # -- state machine ---------------------------------------------------

    @property
    def state(self) -> str:
        return self.data.get("state", "")

    @property
    def may_have_sent(self) -> bool:
        return may_have_sent(self.state)

    @property
    def request_id(self) -> str:
        return self.data.get("requestId", "")

    def transition(self, state: str, **fields: Any) -> None:
        """Validate + persist a state change atomically. Illegal -> InvalidTransition."""
        allowed = TRANSITIONS.get(self.state)
        if allowed is None or state not in allowed:
            raise InvalidTransition("illegal journal transition %r -> %r" % (self.state, state))
        self.data["state"] = state
        self.data.update(fields)
        self.data["updatedAt"] = self._clock()
        self.save()

    def update(self, **fields: Any) -> None:
        """Persist non-state fields (cursor / lastError / terminal ...) atomically."""
        self.data.update(fields)
        self.data["updatedAt"] = self._clock()
        self.save()

    def record_identity(self, *, url: Optional[str] = None, chat_id: Optional[str] = None,
                        target_id: Optional[str] = None, user_msg_id: Optional[str] = None,
                        assistant_msg_id: Optional[str] = None) -> None:
        """Record the REAL conversation identity atomically.

        The home -> real-chat navigation must land here (chatUrl/chatId no
        longer stay on the site home). None/empty values never erase a recorded
        identity; message ids merge into the existing user/assistant records.
        """
        fields: Dict[str, Any] = {}
        ident = dict(self.data.get("identity") or {})
        for key, value in (("chatUrl", url), ("chatId", chat_id), ("targetId", target_id)):
            if value and ident.get(key) != value:
                ident[key] = value
        if ident != (self.data.get("identity") or {}):
            fields["identity"] = ident
        if user_msg_id:
            user = dict(self.data.get("userMessage") or {})
            if user.get("key") != user_msg_id:
                user["key"] = user_msg_id
                fields["userMessage"] = user
        if assistant_msg_id:
            assistant = dict(self.data.get("assistantMessage") or {})
            if assistant.get("assistantKey") != assistant_msg_id:
                assistant["assistantKey"] = assistant_msg_id
                fields["assistantMessage"] = assistant
        if fields:
            self.update(**fields)

    def record_attachments(self, evidence: Dict[str, Any]) -> None:
        """Persist the lifecycle's attachment upload evidence atomically.

        Later evidence supplements earlier fields (shallow merge); the raw
        evidence dict is stored verbatim under ``attachments``.
        """
        if not isinstance(evidence, dict):
            raise TypeError("attachment evidence must be a dict")
        merged = dict(self.data.get("attachments") or {})
        merged.update(evidence)
        self.update(attachments=merged)

    def send_state(self) -> Dict[str, Any]:
        """Receipt-facing summary of the send timeline."""
        return {
            "state": self.state,
            "preparedAt": self.data.get("createdAt"),
            "submittingAt": self.data.get("submittingAt"),
            "clickedAt": self.data.get("clickedAt"),
            "acceptedAt": self.data.get("acceptedAt"),
            "observedAt": self.data.get("observedAt"),
            "nativeAccepted": self.state in ("native_accepted", "observing", "observed"),
            "journalPath": str(self.path),
        }


def duplicate_guard(journal: Union[str, Path, SendJournal, None]) -> None:
    """E_DUPLICATE_SEND when a journal exists in a may-have-sent state.

    Accepts a path (loaded from disk) or a SendJournal. None / missing /
    prepared / not_sent pass: those are proven-not-sent and a fresh run may
    send. Recovery reconciliation bypasses this guard on purpose — it never
    sends, it only observes.
    """
    j = SendJournal.load(journal) if isinstance(journal, (str, Path)) else journal
    if j is not None and j.may_have_sent:
        raise DuplicateSendError(
            "send journal already exists in state %r; use recover() to reconcile, never resend"
            % j.state)


__all__ = [
    "SCHEMA_JOURNAL", "LINEAR_STATES", "BRANCH_STATES", "TERMINAL_STATES",
    "RECONCILABLE_STATES", "MAY_HAVE_SENT", "TRANSITIONS",
    "JournalError", "InvalidTransition", "DuplicateSendError",
    "may_have_sent", "is_terminal", "atomic_write_text", "atomic_write_json", "read_json",
    "SendJournal", "duplicate_guard",
]