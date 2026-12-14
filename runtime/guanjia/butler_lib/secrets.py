"""Secret redaction and diagnostic sanitization."""
from __future__ import annotations

import re

REDACTED = "[REDACTED]"
_SECRET_NAME = (
    r"authorization|auth|(?:set[_-]?)?cookie|(?:x[_-]?)?api[_-]?key|"
    r"(?:(?:access|refresh|id|auth|oauth|security_oauth)[_-]?)?token|"
    r"(?:(?:client|credential|zcode_credential)[_-]?)?secret|"
    r"password|passwd|pwd|credentials?|(?:access|private)[_-]?key|bearer"
)
_SECRET_FIELD_RE = re.compile(
    rf"""(?i)(\b(?:{_SECRET_NAME})\b["']?[ \t]*[:=][ \t]*)"""
    r"""(?:"(?:\\[^\r\n]|[^"\\\r\n])*"|'(?:\\[^\r\n]|[^'\\\r\n])*'|"""
    r"""\[REDACTED\]|(?:bearer|basic)[ \t]+[^\s"',;&}\]]+|(?!\\["'])[^\s"',;&}\]]+)"""
)
_ESCAPED_SECRET_FIELD_RE = re.compile(
    rf"""(?i)(\b(?:{_SECRET_NAME})\b(?:\\["']|["'])?[ \t]*[:=][ \t]*)(\\(["']))(?:(?!\\\3)[^\r\n])*\\\3"""
)
_SECRET_HEADER_RE = re.compile(
    r"""(?im)(^[ \t]*(?:proxy-authorization|authorization|(?:set-)?cookie)[ \t]*:[ \t]*)[^\r\n]+"""
    r"""|(\b(?:proxy-authorization|authorization|(?:set-)?cookie)[ \t]*:[ \t]*)[^\s"'\\][^"'\r\n\\]*"""
)
_SECRET_QUERY_RE = re.compile(
    rf"""(?i)([?&](?:{_SECRET_NAME}|key)=)([^&#\s"'\\]+)"""
)
_SECRET_TOKEN_RE = re.compile(
    r"eyJ[A-Za-z0-9_-]{10,}[.=A-Za-z0-9_-]*|\bsk-[A-Za-z0-9_-]{12,}|"
    r"(?i:\bbearer[ \t]+[A-Za-z0-9._~+/=-]+)"
)
_SENSITIVE_KEY_PARTS = (
    "token", "cookie", "password", "passwd", "secret", "credential",
    "authorization", "api_key", "apikey", "access_key", "private_key",
)


def tail_text(value, limit: int) -> str:
    """Keep the trailing error/output context when truncating to ``limit`` chars."""
    text = str(value or "")
    if limit <= 0 or len(text) <= limit:
        return text
    return ("…" + text[-(limit - 1):]) if limit > 1 else text[-limit:]


def redact(value):
    """Redact free text. Use sanitize_obj for parsed protocol payloads."""
    if not value:
        return value

    def replace_field(match: re.Match) -> str:
        original = match[0][len(match[1]):]
        quote = original[0] if original[0] in ("'", '"') else ""
        return f"{match[1]}{quote}{REDACTED}{quote}"

    text = _ESCAPED_SECRET_FIELD_RE.sub(lambda match: match[1] + match[2] + REDACTED + match[2], str(value))
    text = _SECRET_HEADER_RE.sub(lambda match: (match[1] or match[2]) + REDACTED, text)
    text = _SECRET_QUERY_RE.sub(rf"\g<1>{REDACTED}", text)
    text = _SECRET_FIELD_RE.sub(replace_field, text)
    return _SECRET_TOKEN_RE.sub(REDACTED, text)


def sanitize_obj(obj):
    """Redact structured diagnostics while retaining their JSON shape."""
    if isinstance(obj, dict):
        cleaned = {}
        for key, value in obj.items():
            name = str(key).casefold().replace("-", "_")
            sensitive = name in ("auth", "bearer", "pwd") or any(part in name for part in _SENSITIVE_KEY_PARTS)
            cleaned[key] = REDACTED if sensitive else sanitize_obj(value)
        return cleaned
    if isinstance(obj, (list, tuple)):
        return [sanitize_obj(value) for value in obj]
    return redact(obj) if isinstance(obj, str) else obj
