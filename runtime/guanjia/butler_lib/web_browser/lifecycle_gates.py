"""Pure send-acceptance and retry-gate predicates for ChatLifecycle."""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional

from .identity import chat_id_from_url

RECOVERABLE_ATTACHMENT_ERRORS = frozenset({"E_ATTACHMENT_DROPPED", "E_ATTACHMENT_REJECTED"})
OBSERVATION_READBACK_SECONDS = 30.0
DELIVERY_UNCERTAIN = "E_DELIVERY_UNCERTAIN"
SEND_RETRY_MAX_CLICKS = 2
SEND_RETRY_BACKOFF_S = 4.0
SEND_RETRY_ACCEPTANCE_TIMEOUT_S = 12.0

_GENERIC_SITE_TITLES = frozenset({"google gemini", "gemini", "chat deepseek", "deepseek"})
_GENERIC_SITE_TITLE_RE = re.compile(
    r"^(?:chat\s+)?(?:deepseek|google\s+gemini|gemini)(?:\s+[-–—|].*)?$", re.I
)
_GENERIC_NEW_CHAT_TITLES = frozenset(
    {"new chat", "new conversation", "新对话", "新会话", "untitled", "无标题"}
)


def page_effect_ref(
    base: Dict[str, Any], snap: Optional[Dict[str, Any]], prompt_sha: str
) -> Optional[Dict[str, Any]]:
    """Fail-closed page-effect fallback: cleared editor + panel/assistant/uq growth."""
    if not base or not isinstance(snap, dict) or snap.get("editorEmpty") is not True:
        return None
    grew = False
    if "panelCount" in base:
        try:
            grew = int(snap.get("panelCount") or 0) > int(base.get("panelCount") or 0)
        except (TypeError, ValueError):
            grew = False
    elif "asstCount" in base:
        asst = snap.get("asstCount")
        if asst is None:
            asst = sum(1 for it in (snap.get("items") or []) if it.get("assistant"))
        try:
            grew = int(asst or 0) > int(base.get("asstCount") or 0)
        except (TypeError, ValueError):
            grew = False
    if not grew:
        return None
    try:
        uq_cnt = int(snap.get("uqCount") or 0)
    except (TypeError, ValueError):
        uq_cnt = 0
    if "uqCount" in base:
        try:
            base_uq = int(base.get("uqCount") or 0)
        except (TypeError, ValueError):
            return None
        if uq_cnt <= base_uq:
            return None
    return {
        "key": None,
        "index": None,
        "userIndex": uq_cnt - 1 if uq_cnt > 0 else None,
        "textSha256": prompt_sha,
        "via": "page_effect_double_condition",
    }


def is_generic_title(title: str) -> bool:
    """Return True for empty, generic site, or new-chat placeholder titles."""
    t = " ".join(title.split())
    if not t:
        return True
    low = t.lower()
    if low in _GENERIC_SITE_TITLES or _GENERIC_SITE_TITLE_RE.match(t):
        return True
    return low in _GENERIC_NEW_CHAT_TITLES


def title_change_ref(
    base: Dict[str, Any], snap: Optional[Dict[str, Any]], prompt_sha: str
) -> Optional[Dict[str, Any]]:
    """Fail-closed third acceptance signal: real title transition + cleared editor."""
    if not base or not isinstance(snap, dict) or snap.get("editorEmpty") is not True:
        return None
    before, after = base.get("title"), snap.get("title")
    if not isinstance(before, str) or not isinstance(after, str):
        return None
    before, after = before.strip(), after.strip()
    if not after or before == after or is_generic_title(after):
        return None
    return {
        "key": None,
        "index": None,
        "textSha256": prompt_sha,
        "via": "title+editor-cleared",
        "titleBefore": before,
        "titleAfter": after,
    }


def _count_or_none(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _gate_set(
    gates: Dict[str, Dict[str, Any]], name: str, ok: bool, reason: str, observed: Any = None
) -> None:
    gates[name] = {"pass": bool(ok), "reason": str(reason)}
    if observed is not None:
        gates[name]["observed"] = observed


def gates_summary(gates: Dict[str, Dict[str, Any]]) -> str:
    return (
        "gates["
        + ",".join(
            "%s=%s" % (name, ("pass" if g.get("pass") else "fail:%s" % g.get("reason")))
            for name, g in gates.items()
        )
        + "]"
    )


def gate_round_summary(rounds: List[Dict[str, Any]]) -> str:
    return " | ".join(
        "r%s:%s" % (entry.get("round"), entry.get("summary"))
        for entry in rounds
        if entry.get("summary")
    )


def send_retry_gate_round(
    snap: Optional[Dict[str, Any]],
    ref: Dict[str, Any],
    chat_id_fn: Optional[Callable] = None,
) -> Dict[str, Any]:
    """Evaluate the 5 fail-closed retry gates right before a fallback click."""
    if not isinstance(snap, dict) or not snap:
        return {
            "allowed": False,
            "gates": {"snapshot": {"pass": False, "reason": "snapshot-unavailable"}},
            "snapshot": {},
        }
    gates: Dict[str, Dict[str, Any]] = {}
    snap_editor = snap.get("editorEmpty")
    _gate_set(
        gates,
        "editorNonEmpty",
        snap_editor is False,
        "draft-still-present"
        if snap_editor is False
        else ("editor-emptied" if snap_editor is True else "editor-state-unknown"),
        snap_editor,
    )
    snap_uq = _count_or_none(snap.get("uqCount"))
    ref_uq = _count_or_none(ref.get("uqCount"))
    if ref_uq is not None:
        if snap_uq is None:
            _gate_set(gates, "uqUnchanged", False, "uq-count-unreadable", None)
        else:
            _gate_set(
                gates,
                "uqUnchanged",
                snap_uq == ref_uq,
                "unchanged" if snap_uq == ref_uq else "new-user-query",
                snap_uq,
            )
    elif isinstance(snap.get("items"), list) and _count_or_none(ref.get("userCount")) is not None:
        snap_users = sum(1 for item in snap["items"] if isinstance(item, dict) and not item.get("assistant"))
        ref_users = _count_or_none(ref.get("userCount"))
        _gate_set(
            gates,
            "uqUnchanged",
            snap_users == ref_users,
            "unchanged" if snap_users == ref_users else "new-user-query",
            snap_users,
        )
    elif _count_or_none(ref.get("asstCount")) is not None and isinstance(snap.get("items"), list):
        _gate_set(gates, "uqUnchanged", True, "not-tracked", None)
    else:
        _gate_set(gates, "uqUnchanged", False, "pre-click-uq-missing", snap_uq)
    snap_url, ref_url = snap.get("href"), ref.get("chatUrl")
    if not ref_url:
        _gate_set(gates, "chatUnchanged", False, "pre-click-identity-missing", snap_url)
    elif not snap_url:
        _gate_set(gates, "chatUnchanged", False, "href-unreadable", None)
    else:
        snap_chat = chat_id_from_url(snap_url, chat_id_fn)
        ok_chat = snap_url == ref_url and snap_chat == ref.get("chatId")
        _gate_set(
            gates,
            "chatUnchanged",
            ok_chat,
            "unchanged" if ok_chat else "chat-switched",
            {"chatUrl": snap_url, "chatId": snap_chat},
        )
    if _count_or_none(ref.get("panelCount")) is not None:
        snap_panel, ref_panel = _count_or_none(snap.get("panelCount")), _count_or_none(ref.get("panelCount"))
    else:
        snap_panel, ref_panel = _count_or_none(snap.get("asstCount")), _count_or_none(ref.get("asstCount"))
    if ref_panel is None:
        _gate_set(gates, "panelUnchanged", False, "pre-click-panel-missing", snap_panel)
    elif snap_panel is None:
        _gate_set(gates, "panelUnchanged", False, "panel-count-unreadable", None)
    else:
        _gate_set(
            gates,
            "panelUnchanged",
            snap_panel == ref_panel,
            "unchanged" if snap_panel == ref_panel else "panel-count-changed",
            snap_panel,
        )
    snap_stop = _count_or_none(snap.get("stopVisible"))
    if snap_stop is None:
        _gate_set(gates, "stopNotVisible", False, "stop-count-unreadable", None)
    else:
        _gate_set(
            gates,
            "stopNotVisible",
            snap_stop == 0,
            "no-stop-control" if snap_stop == 0 else "stop-visible-generating",
            snap_stop,
        )
    return {
        "allowed": all(g["pass"] for g in gates.values()),
        "gates": gates,
        "snapshot": {
            "editorEmpty": snap_editor,
            "uqCount": snap.get("uqCount"),
            "panelCount": snap.get("panelCount"),
            "chatUrl": snap_url,
            "stopVisible": snap.get("stopVisible"),
            "chatId": chat_id_from_url(snap_url, chat_id_fn) if snap_url else None,
        },
    }
