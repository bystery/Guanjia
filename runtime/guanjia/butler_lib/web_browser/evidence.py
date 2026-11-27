"""Evidence store — run_dir/browser/ artifacts + sanitization.

Six artifacts per run (no folder sprawl):

    journal.json     send-intent state machine (written by SendJournal)
    prompt.txt       verbatim prompt (byte-exact, newline="" — sha256 stable)
    reply.html       raw reply DOM (verbatim)
    reply.md         extracted reply text (verbatim)
    evidence.json    conversation URL / targetId / send-accept-complete times /
                     terminal criteria / identity triple (sanitized metadata)
    diagnostics.log  append-only sanitized diagnostics

Sanitization policy: Token/Cookie/credentials are NEVER written to
diagnostics.log or evidence.json (key-value redaction, Bearer/sk- keys, URL
query secrets). prompt.txt / reply.md / reply.html are the VERBATIM user
content artifacts — they are stored byte-exact in the local controlled run
directory and are not altered (altering them would break the sha256 integrity
contract). Stdlib only; no network.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, Union

from .journal import atomic_write_json, atomic_write_text

SCHEMA_EVIDENCE = "guanjia-web-evidence/1"

_REDACTED = "[REDACTED]"

# Sensitive key names for structured (dict) redaction. Generic "key"/"id" are
# NOT sensitive: assistantKey / targetId / chatId are identity evidence.
_SENSITIVE_KEY_PARTS = ("token", "cookie", "password", "passwd", "secret",
                        "credential", "authorization", "api_key", "apikey",
                        "access_key", "private_key")

# key=value / key: value inline redaction (logs, free text, URLs). The value
# alternative consumes an optional "Bearer/Basic <token>" scheme so the token
# itself never survives as a trailing word.
_KV_RE = re.compile(
    r"(?i)(\b(?:access[_-]?token|refresh[_-]?token|id[_-]?token|token|set[_-]?cookie|cookie|"
    r"authorization|auth|password|passwd|pwd|client[_-]?secret|secret|api[_-]?key|apikey|"
    r"access[_-]?key|private[_-]?key|credentials?|bearer)\b[\"']?\s*[:=]\s*)"
    r"((?:bearer|basic)\s+[^\s,;&}\]]+|\"[^\"]*\"|'[^']*'|[^\s,;&}\]]+)")
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-+/=]+")
_SK_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}")
_URL_SECRET_RE = re.compile(
    r"(?i)([?&](?:access[_-]?token|token|auth|api[_-]?key|apikey|key|cookie|password|secret|credential)=)"
    r"([^&#\s\"']+)")


def sanitize_text(text: str) -> str:
    """Redact tokens/cookies/credentials from free text (logs, metadata)."""
    if not text:
        return text
    out = _KV_RE.sub(lambda m: m.group(1) + _REDACTED, text)
    out = _BEARER_RE.sub("Bearer " + _REDACTED, out)
    out = _SK_KEY_RE.sub(_REDACTED, out)
    out = _URL_SECRET_RE.sub(lambda m: m.group(1) + _REDACTED, out)
    return out


def _sensitive_key(key: str) -> bool:
    k = str(key).lower().replace("-", "_")
    return any(part in k for part in _SENSITIVE_KEY_PARTS)


def sanitize_obj(obj: Any) -> Any:
    """Recursively redact sensitive fields in JSON-able structures."""
    if isinstance(obj, dict):
        return {k: (_REDACTED if _sensitive_key(k) else sanitize_obj(v)) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [sanitize_obj(v) for v in obj]
    if isinstance(obj, str):
        return sanitize_text(obj)
    return obj


def build_evidence_payload(journal_data: Dict[str, Any], *, status: str,
                           reply_sha256: str = "", reply_length: int = 0,
                           content_preserved: bool = False,
                           terminal: Optional[Dict[str, Any]] = None,
                           identity: Optional[Dict[str, Any]] = None,
                           extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Assemble evidence.json content: conversation URL / targetId / timeline /
    terminal criteria / identity triple. Values come from the OBSERVED journal
    and result — nothing is fabricated."""
    ident = journal_data.get("identity") or {}
    times = {k: journal_data[k] for k in
             ("createdAt", "submittingAt", "clickedAt", "acceptedAt", "observedAt")
             if journal_data.get(k) is not None}
    payload = {
        "schema": SCHEMA_EVIDENCE,
        "requestId": journal_data.get("requestId"),
        "turnId": journal_data.get("turnId"),
        "site": journal_data.get("site"),
        "conversationUrl": ident.get("chatUrl"),
        "targetId": ident.get("targetId"),
        "chatId": ident.get("chatId"),
        "times": times,
        "terminalCriteria": terminal if terminal is not None else (journal_data.get("terminal") or {}),
        "identity": identity or {},
        "promptSha256": (journal_data.get("prompt") or {}).get("sha256"),
        "replySha256": reply_sha256,
        "replyLength": reply_length,
        "contentPreserved": bool(content_preserved),
        "status": status,
        "journalState": journal_data.get("state"),
    }
  # upload evidence rides along only when this turn actually had attachments
    if journal_data.get("attachments"):
        payload["attachments"] = journal_data["attachments"]
    if extra:
        payload.update(extra)
    return payload


class EvidenceStore:
    """run_dir/browser/ artifact writer. All writes atomic + byte-exact."""

    def __init__(self, run_dir: Union[str, Path], *, clock=time.time):
        self.run_dir = Path(run_dir)
        self.dir = self.run_dir / "browser"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._clock = clock

  # -- paths -----------------------------------------------------------

    @property
    def journal_path(self) -> Path:
        return self.dir / "journal.json"

    def path(self, name: str) -> Path:
        """Artifact path; basename-only (no traversal out of the browser dir)."""
        return self.dir / Path(name).name

  # -- verbatim artifacts (NOT sanitized: byte-exactness is the contract) --

    def write_prompt(self, text: str) -> Path:
        return atomic_write_text(self.path("prompt.txt"), text)

    def read_prompt(self) -> Optional[str]:
        try:
            with self.path("prompt.txt").open("r", encoding="utf-8", newline="") as fh:
                return fh.read()
        except OSError:
            return None

    def write_reply(self, text: str, raw_html: str) -> Tuple[Path, Path]:
        md = atomic_write_text(self.path("reply.md"), text)
        html = atomic_write_text(self.path("reply.html"), raw_html)
        return md, html

    def read_reply(self) -> Optional[str]:
        try:
            with self.path("reply.md").open("r", encoding="utf-8", newline="") as fh:
                return fh.read()
        except OSError:
            return None

    def verify_reply_integrity(self, expected_sha256: str) -> bool:
        """Re-read reply.md from disk and compare sha256 (recoverable audit)."""
        from .identity import sha256_text  # local import: keep module import graph flat
        text = self.read_reply()
        return text is not None and sha256_text(text) == expected_sha256

  # -- sanitized metadata ----------------------------------------------

    def write_evidence(self, payload: Dict[str, Any]) -> Path:
        data = sanitize_obj(dict(payload))
        data.setdefault("schema", SCHEMA_EVIDENCE)
        data["recordedAt"] = self._clock()
        return atomic_write_json(self.path("evidence.json"), data)

    def log(self, message: str) -> None:
        """Append one sanitized diagnostics line (Token/Cookie/credentials never land)."""
        stamp = datetime.fromtimestamp(self._clock(), tz=timezone.utc).isoformat(timespec="milliseconds")
        line = "[%s] %s\n" % (stamp, sanitize_text(str(message)))
        p = self.path("diagnostics.log")
        with open(p, "a", encoding="utf-8", newline="") as f:
            f.write(line)


__all__ = [
    "SCHEMA_EVIDENCE", "sanitize_text", "sanitize_obj",
    "build_evidence_payload", "EvidenceStore",
]