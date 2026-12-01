"""Shared browser consultation workflow skeleton (site-neutral steps only).

Every site adapter performs the same workflow: send -> confirm receipt ->
bind this turn -> poll the bound reply -> judge terminal state -> extract the
full reply. The site-specific parts (DOM selectors, editor insertion, send
click, reply identification, terminal signal, URL-change policy) stay in
different site adapters; this module owns only the site-neutral steps shared
by all site adapters:

  - receipt confirmation polling (confirm_send_receipt);
  - probe/baseline JSON parsing (parse_probe / parse_baseline);
  - turn binding aids (short_hash / pre_reply_ids);
  - completion evidence + reply frame assembly (completion_proof /
    bound_frame / foreign_frame);
  - common adapter state and the readiness/baseline/sampler probe scaffolding
    (SiteAdapterBase).

Design constraints enforced here:
  - The FULL prompt is embedded untruncated wherever it serves as identity
    evidence; nothing in this module alters the text actually sent.
  - A reply is bound to THIS turn's user message (binding carries the parent
    identity); historical replies are never accepted as new — collect_reply
    enforces the parent/prior checks on every frame.
  - Every frame carries the identity triple surface (assistant_key /
    text_sha256) and an explicit association state; a frame whose association
    cannot be proven is fail-closed by collect_reply, never accepted.
  - Terminal evidence must describe an observed site state, never a constant.
  - Receipt is confirmed by observable page effects, not by the CDP ack; an
    unconfirmed send raises CommandTimeout (delivery unknown -> the caller
    records delivery_unknown, it must NOT resend).
"""
from __future__ import annotations

import asyncio
import json
import time

from .cdp_stream import CdpSession, CommandTimeout, ConditionContractError
from .identity import sha256_text
from .reply_contract import Binding, ReplyFrame, reply_text_sha256


def short_hash(text: str, n: int = 12) -> str:
    """Stable prompt fingerprint — an identity AID, never the sole identity basis.

    Display aid only: the first n hex chars of the authoritative text sha256
    (identity.sha256_text — the algorithm is defined once, there).
    """
    return sha256_text(text)[:n]


async def confirm_send_receipt(session: CdpSession, confirm_js: str, *,
                               timeout_s: float = 20.0, interval_s: float = 0.2,
                               clock=time.monotonic) -> dict:
    """Poll the site's receipt probe until it reports recv=True.

    The probe (site-specific) decides what observable DOM state counts as
    receipt; this loop only owns the budget and the failure contract. On
    exhaustion raise CommandTimeout — the send may have reached the page, so
    the caller must record delivery_unknown, NOT resend. `clock` is injected
    by the adapter module so tests can fast-forward the budget.
    """
    deadline = clock() + timeout_s
    confirmed = None
    d: dict = {}
    while clock() < deadline:
        raw = await session.eval_js(confirm_js, read_only=True, timeout_s=15)
        try:
            d = json.loads(raw)
        except json.JSONDecodeError:
            d = {}
        if d.get("recv"):
            confirmed = d
            break
        await asyncio.sleep(interval_s)
    if not confirmed:
        raise CommandTimeout(f"send not confirmed (user message not in DOM): {d}")
    return confirmed


def parse_probe(raw) -> dict | None:
    """Sampler probe result -> dict; None when the page gave no usable JSON."""
    if not isinstance(raw, str):
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def parse_baseline(raw, fallback: dict) -> dict:
    """Parse a pre-send baseline probe. On unreadable JSON keep the site's
    zero-count fallback plus the raw payload for diagnosis."""
    try:
        return json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        return {**fallback, "raw": raw}


def pre_reply_ids(prefix: str, count: int) -> frozenset[str]:
    """Ids of the replies that existed BEFORE this send. collect_reply rejects
    any frame carrying one of these as history, never as this turn's reply."""
    return frozenset(f"{prefix}#{i}@pre" for i in range(count))


def completion_proof(reply_id: str, signal: str, *,
                     observed_pre_terminal: bool | None = None, **extra) -> dict:
    """Terminal evidence describing an OBSERVED site state (never a constant).

    observed_pre_terminal records whether a generating sample was seen before
    the terminal one (audit: False = weaker evidence, e.g. a fast reply).
    Error/interrupt proofs omit it and carry their own extra fields.
    """
    proof = {"reply_id": reply_id, "kind": "verified_reply_terminal_state",
             "observed": True, "signal": signal}
    if observed_pre_terminal is not None:
        proof["observed_pre_terminal"] = observed_pre_terminal
    proof.update(extra)
    return proof


def turn_scoped_key(prefix: str, user_message_id: str) -> str:
    """Reliable NON-NATIVE assistant identity for sites without a stable node key.

    Used only when the site exposes no native message key.
    The key is scoped to THIS turn's accepted user message (recorded at send or
    reconciliation time), stays stable across the whole reply stream, and is
    never a live DOM index. The "derived:" marker keeps it honestly
    distinguishable from a native key; what binds it to this turn is the
    association proof (user-message attribution + reply position) re-verified
    on every sample, not the key string alone.
    """
    return f"derived:{prefix}-turn:{user_message_id}"


def bound_frame(binding: Binding, reply_id: str, *, text: str, raw_html: str,
                status: str = "generating", evidence: dict | None = None,
                content_preserved: bool = False, assistant_key: str | None = None,
                text_sha256: str | None = None, association: str | None = None) -> ReplyFrame:
    """Assemble a frame bound to THIS turn (conversation + parent from binding).

    text is the EXTRACTED reply text; raw_html keeps the original DOM for audit.
    text_sha256 defaults to the canonical sha of the extracted text so every
    frame carries a self-consistent identity triple (collect_reply checks it).
    association: None/"verified" = bound to this turn; "lost"/"unverified" =
    fail-closed (the adapter must set these when the binding evidence weakens).
    """
    return ReplyFrame(conversation_id=binding.conversation_id,
                      parent_user_id=binding.user_message_id,
                      reply_id=reply_id, text=text, raw_html=raw_html,
                      status=status, completion_evidence=evidence,
                      content_preserved=content_preserved,
                      assistant_key=assistant_key,
                      text_sha256=reply_text_sha256(text) if text_sha256 is None else text_sha256,
                      association=association)


def foreign_frame(binding: Binding, reply_id: str) -> ReplyFrame:
    """Non-terminal placeholder for a conversation switch / unverified identity.

    Keeps the ORIGINAL binding conversation (never silently rebind) and empty
    content, and marks association="unverified": collect_reply resets stability
    and ends 'incomplete' instead of accepting a foreign reply as this turn's
    completed answer — even when the foreign page shows non-empty text.
    """
    return bound_frame(binding, reply_id, text="", raw_html="", status="generating",
                       association="unverified")


class SiteAdapterBase:
    """Common adapter state + site-neutral workflow scaffolding.

    Subclasses supply the DOM specifics: readiness condition, baseline probe,
    editor insertion, send click, receipt probe, sampler probe, URL-change
    policy and terminal signal. Shared generation bookkeeping:
      _stop_seen_present          — a generating (pre-terminal) sample was observed;
      _first_sample_already_terminal — audit flag: first sample already terminal;
      _url_stabilized/_stabilized_url — one-time URL stabilization bookkeeping
          (public read access: ``stabilized_url``).

    Fine-grained lifecycle hooks (snapshot/type_prompt/click_send/bind_turn/
    discover/chat_id_from_url/terminal) are implemented per site;
    the helpers below are the only shared scaffolding they use. Recovery
    (bind_turn) re-attaches observation and NEVER sends.
    """

    site_id = ""  # each concrete adapter sets its site identity

    def __init__(self, session: CdpSession, *, target_url: str, target_id: str,
                 verbose: bool = False):
        self.s = session
        self.target_url = target_url
        self.target_id = target_id
        self.verbose = verbose
        self._stop_seen_present = False
        self._first_sample_already_terminal = False
        self._url_stabilized = False
        self._stabilized_url: str | None = None

    @property
    def stabilized_url(self) -> str:
        """发送后稳定化的会话 URL（如 Gemini /app → /app/<chatId>）；未稳定化
        为空串。这是 lifecycle 刷新续聊标识的公开读取口——私有字段
        _stabilized_url 只由本类与子类的采样逻辑写入。"""
        return self._stabilized_url or ""

    def log(self, m):
        if self.verbose:
            print(m)

    async def _require_ready(self, cond: str, *, timeout_s: float, error: str) -> bool:
        got, _ = await self.s.wait_for_condition(cond, timeout_s=timeout_s)
        if not got:
            raise ConditionContractError(error)
        return True

    async def _baseline_probe(self, probe_js: str, fallback: dict) -> dict:
        raw = await self.s.eval_js(probe_js, read_only=True, timeout_s=15)
        return parse_baseline(raw, fallback)

    async def _sample_probe(self, probe_js: str, remaining_s: float) -> dict | None:
        raw = await self.s.eval_js(probe_js, timeout_s=min(remaining_s, 10),
                                   read_only=True, retries=1)
        return parse_probe(raw)

    async def _probe_json(self, probe_js: str, *, timeout_s: float = 15) -> dict | None:
        """Read-only JSON probe for the fine-grained hooks (discover/snapshot/
        bind_turn). Unreadable page -> None (the caller decides fail-closed)."""
        raw = await self.s.eval_js(probe_js, read_only=True, timeout_s=timeout_s)
        return parse_probe(raw)

    async def _href(self) -> str:
        """Observed conversation URL (read-only; binding identity comes from the
        page, never from a cached guess)."""
        href = await self.s.eval_js("location.href", read_only=True, timeout_s=10)
        return href if isinstance(href, str) else ""

    async def _file_input_info(self) -> dict:
        from .dom_input import file_input_info_js

        selector = getattr(self, "FILE_INPUT_SELECTOR", 'input[type="file"]')
        return await self._probe_json(file_input_info_js(selector)) or {}

    async def _attachment_chip_texts(self) -> list:
        from .dom_input import CHIP_HISTORY_SELECTOR, CHIP_TEXT_SELECTORS, attachment_chip_texts_js

        selectors = getattr(self, "CHIP_TEXT_SELECTORS", CHIP_TEXT_SELECTORS)
        exclude = getattr(self, "CHIP_EXCLUDE_SELECTORS", CHIP_HISTORY_SELECTOR)
        raw = await self.s.eval_js(
            attachment_chip_texts_js(selectors, exclude),
            read_only=True,
            timeout_s=15,
        )
        d = parse_probe(raw) if isinstance(raw, str) else raw
        return [str(t) for t in d] if isinstance(d, list) else []

    async def _attachment_chip_counts(self, keys: list[str]) -> dict:
        from .dom_input import match_chip_counts

        return match_chip_counts(await self._attachment_chip_texts(), keys)