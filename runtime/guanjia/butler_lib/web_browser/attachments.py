"""Attachment capability check, inline fallback, validation, and upload lifecycle."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .dom_input import AttachmentUploadError
from .journal import SendJournal
from .lifecycle_gates import RECOVERABLE_ATTACHMENT_ERRORS
from .reply_contract import Binding

INLINE_TEXT_MAX_TOTAL_BYTES = 96 * 1024
INLINE_TEXT_MAX_FILES = 8
INLINE_TEXT_SUFFIXES = frozenset(
    ".txt .md .markdown .rst .py .js .mjs .cjs .ts .tsx .jsx .json .jsonc "
    ".yaml .yml .toml .ini .cfg .conf .csv .tsv .html .htm .css .xml .svg "
    ".sh .bash .bat .cmd .ps1 .sql .java .c .h .cpp .hpp .cc .go .rs .rb "
    ".php .kt .swift .log".split()
)


def _has(adapter: Any, name: str) -> bool:
    return callable(getattr(adapter, name, None))


def inline_attachments(
    lc: Any, attachments: List[str], *, request_id: str
) -> Tuple[Optional[Tuple[str, Dict[str, Any]]], Optional[Any]]:
    """Build inline text payload when the site adapter allows inline fallback."""
    cap = getattr(lc.adapter, "upload_capability", None)
    cap = cap if isinstance(cap, dict) else {}
    if cap.get("inline_text") is not True:
        return None, None
    limit = int(cap.get("inline_text_max_total_bytes") or lc.INLINE_TEXT_MAX_TOTAL_BYTES)
    if len(attachments) > lc.INLINE_TEXT_MAX_FILES:
        return None, lc._result(
            lc.STATUS_BLOCKED,
            "E_ATTACHMENT_INLINE_LIMIT",
            "内联材料 %d 个文件，超过上限 %d 个（正文内联限额）；"
            "请合并为 ≤%d 个文本文件后重派"
            % (len(attachments), lc.INLINE_TEXT_MAX_FILES, lc.INLINE_TEXT_MAX_FILES),
            request_id=request_id,
        )
    blocks: List[str] = []
    metas: List[Dict[str, Any]] = []
    total = 0
    for raw in attachments:
        p = Path(str(raw).strip()).expanduser()
        if not p.is_absolute() or not p.is_file():
            return None, lc._result(
                lc.STATUS_BLOCKED,
                "E_ATTACHMENT_NOT_FOUND",
                "内联材料不存在或不是常规文件：%s" % p,
                request_id=request_id,
            )
        if p.suffix.lower() not in lc._INLINE_TEXT_SUFFIXES:
            return None, lc._result(
                lc.STATUS_BLOCKED,
                "E_ATTACHMENT_INVALID",
                "%s 的后缀 %s 不在正文内联纯文本白名单内；文本类材料请改存"
                " .txt/.md/.py 等纯文本后缀后重派" % (p.name, p.suffix or "(无后缀)"),
                request_id=request_id,
            )
        try:
            size = p.stat().st_size
            text = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            return None, lc._result(
                lc.STATUS_BLOCKED,
                "E_ATTACHMENT_INVALID",
                "%s 不可读或不是 UTF-8 文本（%s）" % (p.name, type(exc).__name__),
                request_id=request_id,
            )
        if "\x00" in text:
            return None, lc._result(
                lc.STATUS_BLOCKED,
                "E_ATTACHMENT_INVALID",
                "%s 含 NUL 字节（二进制特征），不作为文本内联" % p.name,
                request_id=request_id,
            )
        total += size
        if total > limit:
            return None, lc._result(
                lc.STATUS_BLOCKED,
                "E_ATTACHMENT_INLINE_LIMIT",
                "内联材料累计 %d 字节，超过预算 %d 字节（%dKB）；"
                "请精简或分轮派工" % (total, limit, limit // 1024),
                request_id=request_id,
            )
        blocks.append("----- 附件材料：%s -----\n%s" % (p.name, text))
        metas.append({"name": p.name, "bytes": size})
    appendix = (
        "\n\n【随本轮消息内联送达的授权材料（当前站点无原生附件上传，"
        "材料全文如下，请直接阅读并据此工作）】\n\n" + "\n\n".join(blocks)
    )
    return (appendix, {"count": len(metas), "totalBytes": total, "files": metas}), None


def attachment_capability_error(
    lc: Any, request_id: str, identity: Optional[Dict[str, Any]] = None
) -> Optional[Any]:
    adapter = lc.adapter
    cap = getattr(adapter, "upload_capability", None)
    cap = cap if isinstance(cap, dict) else {}
    if cap.get("supported") is False or not _has(adapter, "upload_attachments"):
        reason = cap.get("reason") or "adapter exposes no native upload entry (upload_attachments)"
        return lc._result(
            lc.STATUS_BLOCKED,
            "E_ATTACHMENT_UNSUPPORTED",
            "%s: %s（文本类材料可随正文内联送达；二进制/超限材料请改用"
            "支持附件的站点或 CLI 执行者）"
            % (getattr(adapter, "site_id", "site"), reason),
            request_id=request_id,
            identity=identity,
        )
    return None


def validate_attachments(
    lc: Any, attachments: List[str], *, request_id: str, identity: Dict[str, Any]
) -> Tuple[Optional[List[Dict[str, Any]]], Optional[Any]]:
    cap = getattr(lc.adapter, "upload_capability", None)
    cap = cap if isinstance(cap, dict) else {}
    limit = cap.get("max_file_size") or lc.attachment_max_bytes
    files: List[Dict[str, Any]] = []
    for raw in attachments:
        if not isinstance(raw, str) or not raw.strip():
            return None, lc._result(
                lc.STATUS_BLOCKED,
                "E_ATTACHMENT_INVALID",
                "attachment entries must be non-empty path strings",
                request_id=request_id,
                identity=identity,
            )
        p = Path(raw.strip()).expanduser()
        if not p.is_absolute():
            return None, lc._result(
                lc.STATUS_BLOCKED,
                "E_ATTACHMENT_INVALID",
                "attachment path must be absolute: %r" % raw,
                request_id=request_id,
                identity=identity,
            )
        p = p.resolve()
        if not p.is_file():
            return None, lc._result(
                lc.STATUS_BLOCKED,
                "E_ATTACHMENT_NOT_FOUND",
                "attachment missing or not a regular file: %s" % p,
                request_id=request_id,
                identity=identity,
            )
        try:
            st = p.stat()
        except OSError as exc:
            return None, lc._result(
                lc.STATUS_BLOCKED,
                "E_ATTACHMENT_NOT_FOUND",
                "attachment unreadable: %s (%s)" % (p, exc),
                request_id=request_id,
                identity=identity,
            )
        if st.st_size > limit:
            return None, lc._result(
                lc.STATUS_BLOCKED,
                "E_ATTACHMENT_TOO_LARGE",
                "%s is %d bytes, over the %d byte limit; not silently shrunk"
                % (p.name, st.st_size, limit),
                request_id=request_id,
                identity=identity,
            )
        files.append({"path": str(p), "name": p.name, "size": st.st_size, "mtime_ns": st.st_mtime_ns})
    return files, None


async def upload_attachments(
    lc: Any,
    journal: SendJournal,
    files: List[Dict[str, Any]],
    request_id: str,
    *,
    raise_on_recoverable: bool = False,
) -> Optional[Any]:
    from .lifecycle import AttachmentUnsupportedError

    try:
        evidence = await lc.adapter.upload_attachments(
            files,
            timeout_s=lc.upload_timeout_s,
            interval_s=lc.upload_interval_s,
            clock=lc._clock,
            sleeper=lc._sleeper,
        )
    except (AttachmentUnsupportedError, AttachmentUploadError) as exc:
        if (
            raise_on_recoverable
            and isinstance(exc, AttachmentUploadError)
            and exc.error_code in RECOVERABLE_ATTACHMENT_ERRORS
        ):
            lc._log(
                journal,
                "attachment upload failed recoverably (%s); nothing sent yet, caller decides inline fallback"
                % exc.error_code,
            )
            raise
        journal.transition(
            "not_sent",
            lastError=exc.error_code,
            attachmentError=str(exc),
            attachmentDetail=getattr(exc, "detail", {}) or {},
        )
        lc._log(journal, "attachment upload refused (%s); nothing sent" % exc.error_code)
        return lc._result(
            lc.STATUS_BLOCKED, exc.error_code, str(exc), request_id=request_id, journal=journal
        )
    except Exception as exc:
        journal.transition(
            "not_sent",
            lastError="E_ATTACHMENT_FAILED",
            attachmentError="%s: %s" % (type(exc).__name__, exc),
        )
        return lc._result(
            lc.STATUS_BLOCKED,
            "E_ATTACHMENT_FAILED",
            "upload failed before any send click (%s: %s)" % (type(exc).__name__, exc),
            request_id=request_id,
            journal=journal,
        )
    for f in files:
        try:
            st = Path(f["path"]).stat()
            changed = st.st_size != f["size"] or st.st_mtime_ns != f["mtime_ns"]
        except OSError:
            changed = True
        if changed:
            journal.transition(
                "not_sent",
                lastError="E_MATERIAL_HASH_MISMATCH",
                attachmentError="material changed after manifest: %s" % f["name"],
            )
            return lc._result(
                lc.STATUS_BLOCKED,
                "E_MATERIAL_HASH_MISMATCH",
                "attachment %s changed since the pre-upload manifest; refusing to send" % f["name"],
                request_id=request_id,
                journal=journal,
            )
    record = {
        "state": "uploaded_unsent",
        "files": files,
        "upload": dict(evidence or {}),
        "uploadedAt": lc._clock(),
    }
    lc._record_attachments(journal, record)
    lc._log(journal, "attachments uploaded_unsent (new-card evidence; card != read != sent)")
    return None


def _attachment_fallback_refused(
    lc: Any, journal: SendJournal, exc: AttachmentUploadError, request_id: str, reason: str
) -> Any:
    detail = dict(getattr(exc, "detail", None) or {})
    journal.transition(
        "not_sent",
        lastError=exc.error_code,
        attachmentError=str(exc),
        attachmentDetail=detail,
        inlineFallbackSkipped=reason,
    )
    lc._log(
        journal,
        "attachment upload failed (%s); inline fallback skipped: %s" % (exc.error_code, reason),
    )
    return lc._result(
        lc.STATUS_BLOCKED,
        exc.error_code,
        "%s（未内联：%s；请改用支持附件的站点/CLI 执行者，"
        "或把材料改存纯文本、精简体积后重派）" % (str(exc), reason),
        request_id=request_id,
        journal=journal,
    )


async def inline_after_upload_failure(
    lc: Any,
    journal: SendJournal,
    attachments: List[str],
    exc: AttachmentUploadError,
    request_id: str,
) -> Tuple[Optional[str], Optional[Any]]:
    detail = dict(getattr(exc, "detail", None) or {})
    after = detail.get("after")
    residual = True
    if isinstance(after, dict):
        residual = False
        for value in after.values():
            try:
                if int(value or 0) > 0:
                    residual = True
                    break
            except (TypeError, ValueError):
                residual = True
                break
    elif exc.error_code != "E_ATTACHMENT_REJECTED":
        residual = True
    clear = getattr(lc.adapter, "clear_attachments", None)
    cleared = False
    if callable(clear):
        try:
            cleared = bool(await clear())
        except Exception as clear_exc:
            lc._log(journal, "clear_attachments failed: %r" % (clear_exc,))
            cleared = False
    if (residual or callable(clear)) and not cleared:
        return None, _attachment_fallback_refused(
            lc, journal, exc, request_id, "页面仍有残留附件卡，内联会重复送达同一材料"
        )
    inline, _inline_err = lc._inline_attachments(list(attachments or []), request_id=request_id)
    if inline is None:
        return None, _attachment_fallback_refused(
            lc, journal, exc, request_id, "材料不满足正文内联契约（二进制/超限/超文件数）"
        )
    upload_error = {"errorCode": exc.error_code, "error": str(exc)}
    for key in ("missing", "before", "after", "domTexts"):
        if key in detail:
            upload_error[key] = detail[key]
    lc._record_attachments(
        journal, {"state": "inline_text_fallback", **inline[1], "uploadError": upload_error}
    )
    lc._log(
        journal,
        "attachment upload failed (%s) with no residual cards; the same materials go inline in prompt text"
        % exc.error_code,
    )
    return inline[0], None


def bind_attachments(
    lc: Any, journal: SendJournal, user_ref: Dict[str, Any], binding: Binding
) -> None:
    record = dict(journal.data.get("attachments") or {})
    record.update(
        state="sent",
        sendLink="bound_on_native_accept",
        userMessage=dict(user_ref),
        userMessageId=binding.user_message_id,
        sentBoundAt=lc._clock(),
    )
    lc._record_attachments(journal, record)
    lc._log(journal, "attachments bound to native accepted user message (sent)")
