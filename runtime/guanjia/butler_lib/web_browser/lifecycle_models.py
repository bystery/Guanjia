# -*- coding: utf-8 -*-
"""Data models, status constants, and adapter protocol for browser lifecycle."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Protocol

from .reply_contract import Binding

STATUS_FINISHED = "finished"
STATUS_OBSERVATION_UNKNOWN = "observation_unknown"
STATUS_BLOCKED = "blocked"
STATUS_FAILED = "failed"
STATUS_INTERRUPTED = "interrupted"


class AttachmentUnsupportedError(RuntimeError):
    error_code = "E_ATTACHMENT_UNSUPPORTED"


class LifecycleAdapter(Protocol):
    site_id: str
    target_url: str
    target_id: str

    def chat_id_from_url(self, url: str) -> Optional[str]: ...
    async def wait_ready(self) -> None: ...
    async def pre_send_baseline(self) -> dict: ...
    async def send_and_confirm(self, prompt: str, *, request_id: str, baseline: dict) -> Binding: ...
    def make_sampler(self, binding: Binding, *, prompt: str) -> Callable: ...


@dataclass
class LifecycleResult:
    ok: bool
    status: str
    site: str = ""
    request_id: str = ""
    turn_id: str = ""
    error_code: str = ""
    error: str = ""
    identity: Dict[str, Any] = field(default_factory=dict)
    user_message: Dict[str, Any] = field(default_factory=dict)
    assistant_message: Dict[str, Any] = field(default_factory=dict)
    reply_text: str = ""
    reply_sha256: str = ""
    reply_path: str = ""
    raw_html: str = ""
    content_preserved: bool = False
    completion_evidence: Dict[str, Any] = field(default_factory=dict)
    config: Dict[str, Any] = field(default_factory=dict)
    site_terminal: Dict[str, Any] = field(default_factory=dict)
    observation: Dict[str, Any] = field(default_factory=dict)
    send_state: Dict[str, Any] = field(default_factory=dict)
    attachments: Dict[str, Any] = field(default_factory=dict)
    journal_path: str = ""
    cached: bool = False
    recovered: bool = False
    resend_allowed: bool = False
    delivery_uncertain: bool = False
    warnings: List[Dict[str, Any]] = field(default_factory=list)


class _FrameRecorder:
    def __init__(self, sampler: Callable):
        self._sampler = sampler
        self.last: Any = None
        self.polls = 0

    async def __call__(self, remaining_s: float):
        frame = await self._sampler(remaining_s)
        self.polls += 1
        if frame is not None:
            self.last = frame
        return frame


def _has(adapter: Any, name: str) -> bool:
    return callable(getattr(adapter, name, None))
