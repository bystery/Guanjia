"""Message identity — the anti-stale-reply / anti-cross-turn core.

Site-neutral. The identity of an assistant message is the TRIPLE:

    chatId (extracted from the URL by the SITE adapter's chat_id_from_url)
    + assistantKey (the site's native message-node key)
    + textSha256

Design rules enforced here:
  - user-side node keys are UNSTABLE (React re-render) -> never identity.
    The user side only does "this turn's prompt attribution": full normalized
    text match, or a >=20-char prefix/containment echo (attachment chips),
    with the user index BEFORE the assistant candidate.
  - baseline_len / item counts are NEVER identity (DOM virtualization shrinks
    counts and lengths while history stays). They are diagnostics only.
  - new-vs-old is judged by MESSAGE IDENTITY, not by text hash alone: a new
    legitimate reply with the same content as an old answer (same sha, new
    node key) is NOT rejected.

Snapshot item shape (site adapters produce this via their probes):
    {"key": str, "index": int, "assistant": bool,
     "text": str, "blockText": str (assistant reply text), ...}
Snapshot shape: {"href": str, "items": [...], "stopVisible": int, ...}
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Union

MIN_PREFIX_LEN = 20  # contract: >=20-char prefix/echo, never short-fragment matching

def sha256_text(text: str) -> str:
    """THE authoritative text-sha256 of the web stack (single implementation).

    utf-8 + surrogatepass keeps lone surrogates hashable, never raises; None is
    treated as the empty string. reply_contract.reply_text_sha256 (strict str
    gate) and workflow.short_hash (display truncation) are thin wrappers over
    this function — the algorithm is defined exactly once, here.
    """
    return hashlib.sha256((text or "").encode("utf-8", errors="surrogatepass")).hexdigest()

# File-bytes sha256 is defined once in butler_lib.storage (shared with the
# dispatch stack); re-exported here so the web stack keeps a single import face.
from ..storage import sha256_file  # noqa: E402

def normalize_text(text: str) -> str:
    """Whitespace-collapse for USER attribution matching only.

    Never used for reply identity: reply sha256 is over the verbatim text.
    """
    return " ".join((text or "").split()).strip()

# Gemini user-query 渲染变体会带「你说」类标签前缀并把 prompt 文本重复渲染
# （"你说 <p> <p>"），因此归因匹配须先剥离标签词再做独立词 containment，
# 不能靠长度门槛拦截短 prompt。本谓词与 gemini.py 的 send-confirm coarse
# 谓词是两处独立护栏：确认层靠 panelGrew/倒序取最新/编辑器已清空三重护栏；
# 两层各自成立，互不替代。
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
        """Build from a ReplyFrame (current or extended contract).

        assistant_key/text_sha256 are used when the frame carries them
        (extended reply contract); otherwise reply_id / verbatim-text sha are
        the reliable substitutes. Never fabricates a native key.
        """
        key = getattr(frame, "assistant_key", None) or getattr(frame, "reply_id", "") or ""
        sha = getattr(frame, "text_sha256", None) or sha256_text(getattr(frame, "text", "") or "")
        return cls(chat_id=chat_id or "", assistant_key=str(key), text_sha256=str(sha))

def chat_id_from_url(url: str, extractor: Optional[Callable[[str], Optional[str]]]) -> Optional[str]:
    """chatId comes from the SITE adapter's extractor (no site markers in core).

    Returns None when the adapter has no extractor or the URL carries no chat
    id (e.g. the site home / new-chat page). The caller may then fall back to
    the normalized conversation URL as the conversation identity.
    """
    if extractor is None or not url:
        return None
    try:
        value = extractor(url)
    except Exception:
  # site extractor failure must not crash the core; no chat id is the
  # honest outcome (caller falls back to the conversation URL identity)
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
    """Freeze the PRE-SEND assistant identities (key + sha), never lengths.

    itemCount is kept for diagnostics ONLY and must never drive new-vs-old.
    User keys are deliberately NOT stored: they are unstable, non-identity.
    """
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
    """This-turn prompt attribution for a USER echo (never identity by key).

    Matches: full normalized equality; the echo, after stripping site label
    tokens (你说/You said…), equals the prompt or contains it as a STANDALONE
    space-delimited run (label-prefix / duplicate-render variants: Gemini
    renders the echo as "你说 <p> <p>", so short prompts must still match)；the echo is a
    >=min_prefix-char prefix of the prompt (truncated echo); or the echo
    CONTAINS the full prompt when the prompt itself is >=min_prefix chars.
    Short fragments never match by prefix/containment — the standalone-run
    rule requires the whole segment run to equal the prompt, so a fragment
    like 好 inside 很好 can never match.
    """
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
    """Find THIS turn's user message: the LAST matching non-assistant item.

    Last-match wins so an older turn containing the same prompt text can never
    impersonate this turn. Returns a reference dict (key/index are observation
    aids; the user key is NOT a durable identity).
    """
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
    return match

def pick_assistant(items: List[Dict[str, Any]], baseline: Dict[str, Any],
                   user_ref: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The LAST assistant item that is provably THIS turn's new message.

    Filters: assistant node; index strictly AFTER the attributed user message;
    message identity (key+sha) not frozen in the pre-send baseline. A new node
    key with an old answer's sha is accepted (same-content new reply); a
    baseline key with unchanged sha is history and never accepted. Lengths /
    counts play no role.
    """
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