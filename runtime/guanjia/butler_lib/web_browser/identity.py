"""Site-neutral message identity triple (chatId + assistantKey + textSha256)
and turn-scoped user/assistant message attribution.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional

MIN_PREFIX_LEN = 20  # contract: >=20-char prefix/echo, never short-fragment matching

def sha256_text(text: str) -> str:
    """Canonical utf-8 SHA-256 hex digest for text (tolerates lone surrogates)."""
    return hashlib.sha256((text or "").encode("utf-8", errors="surrogatepass")).hexdigest()


def normalize_text(text: str) -> str:
    """Whitespace-collapsed text for user-echo matching only."""
    return " ".join((text or "").split()).strip()


# Strip UI role prefixes (e.g. Gemini "你说 <p> <p>") before standalone-run matching.
_ECHO_LABEL_RE = re.compile(r"(?:^|\s)(?:你说|您说|You said|You've said)(?:\s|$)")


def _strip_echo_labels(text: str) -> str:
    """剥离用户回显中的站点标签词（循环剥，嵌套标签也归一）。
    仅用于归属匹配；原文/evidence 落盘不动。"""
    prev = None
    while prev != text:
        prev = text
        text = _ECHO_LABEL_RE.sub(" ", text)
    return " ".join(text.split())

@dataclass(frozen=True)
class MessageIdentity:
    """The identity triple: chatId + assistantKey + textSha256."""

    chat_id: str
    assistant_key: str
    text_sha256: str

    def to_dict(self) -> Dict[str, str]:
        return {"chatId": self.chat_id, "assistantKey": self.assistant_key, "textSha256": self.text_sha256}

    def is_new_relative_to(self, baseline: Iterable["MessageIdentity"]) -> bool:
        """New-vs-old by MESSAGE identity: same key+chat+sha = the same (old)
        message; a different node key is a NEW message even when the text sha
        equals an old answer's (same-content legitimate new reply)."""
        return not any(self == b for b in baseline)

    @classmethod
    def from_frame(cls, frame: Any, chat_id: str) -> "MessageIdentity":
        """Build a MessageIdentity from a ReplyFrame using assistant_key or reply_id fallback."""
        key = getattr(frame, "assistant_key", None) or getattr(frame, "reply_id", "") or ""
        sha = getattr(frame, "text_sha256", None) or sha256_text(getattr(frame, "text", "") or "")
        return cls(chat_id=chat_id or "", assistant_key=str(key), text_sha256=str(sha))

def chat_id_from_url(url: str, extractor: Optional[Callable[[str], Optional[str]]]) -> Optional[str]:
    """Extract chatId via the adapter's extractor; returns None when absent or failing."""
    if extractor is None or not url:
        return None
    try:
        value = extractor(url)
    except Exception:
        return None
    if value is None:
        return None
    value = str(value).strip()
    return value or None

def assistant_identity(item: Dict[str, Any], chat_id: Optional[str]) -> MessageIdentity:
    text = item.get("blockText")
    if text is None:
        text = item.get("text") or ""
    return MessageIdentity(chat_id=chat_id or "", assistant_key=str(item.get("key") or ""),
                           text_sha256=sha256_text(text))

def freeze_baseline(items: List[Dict[str, Any]], chat_id: Optional[str], *,
                    chat_url: str = "", captured_at: Optional[float] = None) -> Dict[str, Any]:
    """Freeze pre-send assistant message identities (user keys are unstable and omitted)."""
    assistant = []
    for it in items or []:
        if it.get("assistant"):
            ident = assistant_identity(it, chat_id)
            assistant.append({"key": ident.assistant_key, "sha256": ident.text_sha256})
    return {
        "chatId": chat_id,
        "chatUrl": chat_url,
        "assistant": assistant,
        "itemCount": len(items or []),  # diagnostic only — NOT identity
        "capturedAt": captured_at,
    }

def baseline_identities(baseline: Dict[str, Any]) -> List[MessageIdentity]:
    chat_id = str(baseline.get("chatId") or "")
    return [MessageIdentity(chat_id=chat_id, assistant_key=str(a.get("key") or ""),
                            text_sha256=str(a.get("sha256") or ""))
            for a in baseline.get("assistant", [])]

def user_message_matches(text: str, prompt_norm: str, *, min_prefix: int = MIN_PREFIX_LEN) -> bool:
    """Match a user echo against prompt_norm via full text, stripped standalone run, or >=min_prefix prefix."""
    if not text or not prompt_norm:
        return False
    if text == prompt_norm:
        return True
    stripped = _strip_echo_labels(text)
    if stripped == prompt_norm:
        return True
    if f" {prompt_norm} " in f" {stripped} ":
        return True
    if len(text) >= min_prefix and prompt_norm.startswith(text):
        return True
    if len(prompt_norm) >= min_prefix and prompt_norm in text:
        return True
    return False

def attribute_user_message(items: List[Dict[str, Any]], prompt: str, *,
                           min_prefix: int = MIN_PREFIX_LEN) -> Optional[Dict[str, Any]]:
    """Return the last non-assistant snapshot item matching this turn's prompt."""
    prompt_norm = normalize_text(prompt)
    match = None
    for it in items or []:
        if it.get("assistant"):
            continue
        text = normalize_text(it.get("text") or "")
        if user_message_matches(text, prompt_norm, min_prefix=min_prefix):
            match = {
                "key": it.get("key"),
                "index": it.get("index"),
                "textSha256": sha256_text(it.get("text") or ""),
                "normalizedLength": len(text),
            }
            if type(it.get("userIndex")) is int:
                match["userIndex"] = it["userIndex"]
    return match

def pick_assistant(items: List[Dict[str, Any]], baseline: Dict[str, Any],
                   user_ref: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Pick the last assistant item after user_ref not present in the pre-send baseline."""
    base = {str(a.get("key")): a.get("sha256") for a in baseline.get("assistant", [])}
    user_index = user_ref.get("index")
    user_index = int(user_index) if user_index is not None else -1
    candidates = []
    for it in items or []:
        if not it.get("assistant"):
            continue
        idx = it.get("index")
        if idx is None or int(idx) <= user_index:
            continue
        key = str(it.get("key") or "")
        text = it.get("blockText")
        if text is None:
            text = it.get("text") or ""
        text_sha = sha256_text(text)
        if key not in base or base.get(key) != text_sha:
            candidates.append(it)
    return candidates[-1] if candidates else None

__all__ = [
    "MIN_PREFIX_LEN", "sha256_text", "normalize_text", "MessageIdentity",
    "chat_id_from_url", "assistant_identity", "freeze_baseline", "baseline_identities",
    "user_message_matches", "attribute_user_message", "pick_assistant",
]
