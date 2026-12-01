"""DeepSeek chat adapter — site DOM specifics behind the CORE lifecycle protocol.

Site specifics kept here (never flattened into the core): textarea +
execCommand insert, virtual-list message nodes, action-row terminal signal,
strict conversation-URL identity (any change raises).

Identity triple: chatId from the /a/chat/s/<id> URL marker +
assistantKey = the native [data-virtual-list-item-key] of the reply's message
node + textSha256 of the extracted text. User node keys are UNSTABLE (React
re-render) — they are observation aids only; this turn's user message is
attributed by prompt text (full / >=20-char prefix / chip containment), last
match wins. The coarse send path keeps the positional user association token
(ds-vluser#<idx>@fp=) for backend compatibility; the reply's native key is
read on every sample and history is rejected via prior_assistant_keys.

Fine-grained hooks (snapshot/type_prompt/click_send/bind_turn/discover/
terminal) enable the CORE per-phase state machine and
identity-based crash recovery; bind_turn re-attaches observation, never sends.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .cdp_stream import ConditionContractError
from .dom_input import (AttachmentUploadError, CHIP_HISTORY_SELECTOR, CHIP_TEXT_SELECTORS,
                        attachment_chip_texts_js, dispatch_file_events, dom_click,
                        file_input_info_js, match_chip_counts, require_accept_allows,
                        set_input_files, tally, upload_defaults, wait_card_increment)
from .reply_contract import Binding, ReplyFrame
from .reply_extract import extract_reply
from .workflow import (SiteAdapterBase, bound_frame, completion_proof,
                       confirm_send_receipt, pre_reply_ids, short_hash)

# 站点实测选择器（DeepSeek 的 hashed composer class 会随改版漂移，站点改版
# 后先回真实页面复核再改）。发送与文件入口走 cdp_click / input[type=file]。
SEND_SELECTOR = ".ds-button--primary"
FILE_INPUT_SELECTOR = 'input[type="file"]'
# Observed site refusals: .zip is absent from the
# accept list (picker filters it, 0 cards); .jsonl passes accept but the site
# silently drops it (no card ever renders). Refused up front — the same-byte
# extension-rename bypass would disguise the file type and needs explicit user
# authorization this chain does not have.
KNOWN_REJECTED_EXTENSIONS = frozenset({".zip"})
KNOWN_DROPPED_EXTENSIONS = frozenset({".jsonl"})
# DeepSeek 的类名大量哈希化（.fbb737a4 之类），不能只赌语义 class：附件卡
# 收集沿用"任意叶子文本"的广度，归属边界统一交给共享的 match_chip_counts。
CHIP_TEXT_SELECTORS_WIDE = CHIP_TEXT_SELECTORS + ", div, span, li, p"
# 广选择器必须排除导航/侧栏/回复正文：这些区域的同名文本不是 composer 卡，
# 计入基线或增量会制造假卡/假成功。
CHIP_EXCLUDE_SELECTORS = (CHIP_HISTORY_SELECTOR + ", nav, aside, header, "
                          '[class*="sidebar"], .ds-markdown')

class DeepSeekAdapter(SiteAdapterBase):
    """One DeepSeek chat tab. UI chrome is stripped from a DOM clone inside the
    sampler probe (JS side); the raw html is kept unchanged for audit."""

    site_id = "deepseek"
  # Hidden native input[type=file] verified on the live page;
  # no verified per-file size limit is published, so the core cap applies.
    upload_capability = {"supported": True, "reason": "", "max_file_size": None,
                         "native_upload": True, "cancellable": False}

  # ---- identity ----------------------------------------------------------
    def chat_id_from_url(self, url: str) -> str | None:
        """chatId = the /a/chat/s/<id> segment (home / new-chat page -> None)."""
        marker = "/a/chat/s/"
        u = url or ""
        idx = u.find(marker)
        if idx < 0:
            return None
        rest = u[idx + len(marker):]
        for sep in ("?", "#", "/"):
            rest = rest.split(sep)[0]
        return rest or None

  # ---- send baseline ----
    async def pre_send_baseline(self) -> dict:
        """Conversation identity + pre-send assistant fingerprints AND native
        keys (the keys feed prior_assistant_keys history rejection; previews /
        counts are diagnostics only — never identity)."""
  # title 是 lifecycle 第三验收信号（标题变化+编辑器已清空）的点击前基线：
  # 抓取时机在点击前（此时消息尚未发出）。水合期抓到的 title 可能为占位符
  # （空串/"Chat DeepSeek" 站点名/新建态词），随后页面才渲染出真实标题——
  # 判定侧（lifecycle._title_change_ref）有占位符黑名单防护（占位→真实才
  # 成立）；抓取侧只如实回读 document.title，不过滤、不改抓取逻辑。
        probe = r"""(function(){
            var asst = document.querySelectorAll('.ds-markdown.ds-assistant-message-main-content');
            var arr = []; var keys = [];
            asst.forEach(function(a){
                arr.push((a.textContent||'').slice(0,40));
                var node = a.closest ? a.closest('[data-virtual-list-item-key]') : null;
                keys.push(node ? node.getAttribute('data-virtual-list-item-key') : null);
            });
            return JSON.stringify({url:location.href, asstCount:asst.length, asstPreviews:arr, asstKeys:keys,
                title:document.title||''});
        })()"""
        return await self._baseline_probe(probe, {"url": None, "asstCount": 0,
                                                  "asstPreviews": [], "asstKeys": [],
                                                  "title": None})

    async def wait_ready(self, *, timeout_s=20):
        await self._require_ready("!!document.querySelector('textarea')",
                                  timeout_s=timeout_s, error="DeepSeek editor not ready")

  # ---- fine-grained hooks: discover / snapshot ----------------------------
    async def discover(self) -> dict:
  # 编辑器已清空 + 助手节点新增是"发送被接受"的页效应证据；发送确认的文本
  # 身份匹配失败时，lifecycle 用这对条件兜底（缺一不可）。
        probe = r"""(function(){
            function vis(e){return e.offsetParent !== null;}
            var ta = document.querySelector('textarea');
            var send = document.querySelector('.ds-button--primary');
            var stop = Array.from(document.querySelectorAll('[role="button"],button')).filter(function(e){
                var a=(e.getAttribute('aria-label')||'')+' '+(typeof e.className==='string'?e.className:'');
                return /停止|stop|Stop/.test(a) && vis(e);
            });
            var editorEmpty = ta ? ta.value.trim() === '' : null;
            var asst = document.querySelectorAll('.ds-markdown.ds-assistant-message-main-content');
            return JSON.stringify({href:location.href, composerFound:!!ta, sendFound:!!send,
                sendDisabled:send?send.className.indexOf('disabled')>=0:null,
                stopVisible:stop.length, editorEmpty:editorEmpty, asstCount:asst.length});
        })()"""
        return await self._probe_json(probe) or {}

    async def snapshot(self) -> dict:
        """CORE snapshot shape: native-keyed message items (user + assistant),
        stop/send state. Assistant detection = the item contains the reply
        selector; thinking text is carried separately (never mixed into the
        reply)."""
        probe = r"""(function(){
            function vis(e){return e.offsetParent !== null;}
            var items = [];
            Array.from(document.querySelectorAll('[data-virtual-list-item-key]')).forEach(function(e, i){
                if(!vis(e)) return;
                var md = e.querySelector('.ds-markdown.ds-assistant-message-main-content');
                var think = e.querySelector('.ds-think-content');
                items.push({
                    key: e.getAttribute('data-virtual-list-item-key'),
                    index: i,
                    assistant: !!md,
                    text: (e.innerText||'').trim(),
                    blockText: md ? (md.innerText||'').trim() : '',
                    thinkingText: think ? (think.innerText||'').trim() : ''
                });
            });
            var send = document.querySelector('.ds-button--primary');
            var stop = Array.from(document.querySelectorAll('[role="button"],button')).filter(function(e){
                var a=(e.getAttribute('aria-label')||'')+' '+(typeof e.className==='string'?e.className:'');
                return /停止|stop|Stop/.test(a) && vis(e);
            });
            var ta=document.querySelector('textarea');
            var editorEmpty=ta?ta.value.trim()==='':null;
            var asst=document.querySelectorAll('.ds-markdown.ds-assistant-message-main-content');
            // title 供 lifecycle 第三验收信号（标题变化+编辑器已清空双条件）与
            // 点击前基线（pre_send_baseline 同名 title 字段）比较。
            return JSON.stringify({href:location.href, items:items,
                sendDisabled:send?send.className.indexOf('disabled')>=0:null,
                stopVisible:stop.length, editorEmpty:editorEmpty, asstCount:asst.length,
                title:document.title||''});
        })()"""
        return await self._probe_json(probe) or {}

    def terminal(self, snapshot: dict) -> dict:
        """Site terminal criteria: no visible stop control. The sampler's
        action-row evidence remains the primary completion proof."""
        stop = int(snapshot.get("stopVisible") or 0)
        return {"href": snapshot.get("href"), "stopVisible": stop,
                "sendDisabled": snapshot.get("sendDisabled"), "terminal": stop == 0}

  # ---- attachments: real upload chain (never types/clicks send) ------------
    async def upload_attachments(self, files: list[dict], *, timeout_s: float = 60.0,
                                 interval_s: float = 0.5, clock=None, sleeper=None) -> dict:
        """Native hidden input + DOM.setFileInputFiles + change/input events +
        THIS turn's new-card evidence (basename count INCREMENT over the
        pre-upload baseline — old same-name cards never count).

        Three proofs stay separate: card visible != site read the bytes !=
        message sent. This method only produces the first; the lifecycle
        owns acceptance and reply binding. Refused/dropped types fail honestly
        (no extension disguise, no silent content reduction). Defaults /
        accept gate / evidence poll are shared in dom_input; only DeepSeek-
        specific steps (observed extension refusals, static input, batching)
        remain here.
        """
        files, clock, sleeper = upload_defaults(files, clock, sleeper)
        for f in files:
            ext = Path(f["name"]).suffix.lower()
            if ext in KNOWN_REJECTED_EXTENSIONS:
                raise AttachmentUploadError(
                    "%s: site accept list refuses %s files (observed); not disguised" % (f["name"], ext),
                    error_code="E_ATTACHMENT_REJECTED", detail={"file": f["name"], "extension": ext})
            if ext in KNOWN_DROPPED_EXTENSIONS:
                raise AttachmentUploadError(
                    "%s: site silently discards %s after upload (observed); refusing a fake success"
                    % (f["name"], ext),
                    error_code="E_ATTACHMENT_REJECTED", detail={"file": f["name"], "extension": ext})
        info = await self._file_input_info()
        if not info.get("found"):
            raise AttachmentUploadError("no native input[type=file] on the DeepSeek page",
                                        error_code="E_ATTACHMENT_NO_INPUT")
        require_accept_allows(info.get("accept") or "", files)
        names = sorted({f["name"] for f in files})
        expected = tally(f["name"] for f in files)
        before, _ = await self._attachment_cards(names)
  # one CDP transfer for a multiple input; per-file otherwise (a single
  # input would replace, not accumulate — verified per batch below)
        batches = [files] if (info.get("multiple") or len(files) == 1) else [[f] for f in files]
        for batch in batches:
            r = await set_input_files(self.s, [f["path"] for f in batch], selector=FILE_INPUT_SELECTOR)
            if not r["ok"]:
                code = "E_ATTACHMENT_NO_INPUT" if "not found" in r["reason"] else "E_ATTACHMENT_FAILED"
                raise AttachmentUploadError(r["reason"], error_code=code)
            ev = await dispatch_file_events(self.s, selector=FILE_INPUT_SELECTOR)
            if not ev.get("dispatched"):
                raise AttachmentUploadError("file input vanished before change/input events",
                                            error_code="E_ATTACHMENT_FAILED")

        async def count_cards() -> dict:
            return await self._attachment_chip_counts(names)

        after = await wait_card_increment(count_cards, baseline=before, expected=expected,
                                          timeout_s=timeout_s, interval_s=interval_s,
                                          clock=clock, sleeper=sleeper,
                                          texts_fn=self._attachment_chip_texts)
        _, cards = await self._attachment_cards(names)
        self.log("[upload] new attachment cards verified: %s" % after)
        return {
            "site": self.site_id,
            "input": {"selector": FILE_INPUT_SELECTOR, "accept": info.get("accept") or "",
                      "multiple": bool(info.get("multiple"))},
            "events": ["change", "input"],
            "cardCounts": {"before": before, "after": after},
            "cards": cards,
            "files": [{"name": f["name"], "path": f["path"], "size": f["size"],
                       "mtime_ns": f["mtime_ns"], "newCards": expected[f["name"]]} for f in files],
            "verifiedAt": clock(),
            "note": "new cards visible; not proof the site read the bytes, not proof of send",
        }

    async def _file_input_info(self) -> dict:
        return await self._probe_json(file_input_info_js(FILE_INPUT_SELECTOR)) or {}

    async def _attachment_chip_texts(self) -> list:
        raw = await self.s.eval_js(
            attachment_chip_texts_js(CHIP_TEXT_SELECTORS_WIDE, CHIP_EXCLUDE_SELECTORS),
            read_only=True, timeout_s=15)
        try:
            d = json.loads(raw) if isinstance(raw, str) else raw
        except json.JSONDecodeError:
            d = None
        return [str(t) for t in d] if isinstance(d, list) else []

    async def _attachment_chip_counts(self, names: list[str]) -> dict:
        """按文件名计数 composer 附件卡：文本收集走 dom_input 的广选择器
        （含图片卡 alt），边界判定走共享的 match_chip_counts（全等/全文件名/
        截断前缀），不再用包含式匹配——包含式会把正文提及的同名文本算成卡，
        也会在站点改渲染后漏卡。"""
        return match_chip_counts(await self._attachment_chip_texts(), names)

    async def _attachment_cards(self, names: list[str]) -> tuple[dict, list]:
        """Count this turn's composer attachment cards per basename.

        卡片证据只取 composer 区（历史消息区排除，旧同名卡绝不冒充新卡）；
        图片卡没有文本节点，文件名在 alt 上，由共享文本收集一并带回。
        """
        texts = await self._attachment_chip_texts()
        return match_chip_counts(texts, names), [{"text": t} for t in texts]

  # ---- fine-grained hooks: type / click / bind -----------------------------
    async def type_prompt(self, prompt: str) -> dict:
        """Insert via execCommand (React onChange path) and VERIFY verbatim:
        the editor must read back exactly the prompt (textarea normalizes
        CRLF -> LF; that is the only accepted difference)."""
        actual = await self.s.eval_js(
            f"""(function(){{var t=document.querySelector('textarea');if(!t)return 'no-textarea';"""
            f"""t.focus();t.select();document.execCommand('delete');"""
            f"""document.execCommand('insertText',false,{json.dumps(prompt)});"""
            f"""return document.querySelector('textarea').value}})()""", timeout_s=15)
        if actual == "no-textarea":
            return {"ok": False, "reason": "no-textarea"}
        expected = prompt.replace("\r\n", "\n").replace("\r", "\n")
        return {"ok": actual == expected, "length": len(actual or ""),
                "expected": len(expected),
                "reason": "" if actual == expected else "editor content mismatch"}

    async def click_send(self) -> dict:
        return await self._click_send(SEND_SELECTOR)

    async def _click_send(self, send_button_selector: str) -> dict:
  # dom_click (element.click()) rather than Enter keypress:
  # Input.dispatchKeyEvent keyDown Enter does not reliably trigger DeepSeek's
  # React onKeyDown, and Input.dispatchMouseEvent can time out.
  # clicked=False is page-side proof of NOT submitted (button disabled or
  # absent — no click was delivered); the receipt probe confirms the effect.
        cond = (f"(function(){{var b=document.querySelector({json.dumps(send_button_selector)});"
                f"return !!(b && !((b.getAttribute('class')||'').indexOf('disabled')>=0))}})()")
        got, _ = await self.s.wait_for_condition(cond, timeout_s=8)
        if not got:
            return {"clicked": False, "reason": "send button not enabled after insert"}
        clicked = await dom_click(self.s, f"document.querySelector({json.dumps(send_button_selector)})")
        if not clicked:
            return {"clicked": False, "reason": "send button not clickable"}
        return {"clicked": True, "reason": "dom_click delivered; effect confirmed by receipt probe"}

    async def bind_turn(self, user_ref: dict, *, prompt: str, request_id: str,
                        baseline: dict | None = None) -> Binding:
        """Re-attach a sampler binding to an OBSERVED user message (fine send
        path + crash recovery). Read-only: NEVER types or clicks."""
        href = await self._href()
        baseline = baseline or {}
        user_message_id = f"ds-vluser#{user_ref.get('index', '-')}@fp={short_hash(prompt)}"
        return Binding(
            conversation_id=href,
            request_id=request_id,
            user_message_id=user_message_id,
            prior_reply_ids=pre_reply_ids("ds-asst", baseline.get("asstCount", 0)),
            prior_assistant_keys=frozenset(k for k in (baseline.get("asstKeys") or []) if k),
        )

  # ---- send + confirm receipt (coarse API, backend compatible) ----
    async def send_and_confirm(self, prompt: str, *, request_id: str,
                               send_button_selector: str = SEND_SELECTOR,
                               baseline: dict | None = None) -> Binding:
        """Insert prompt (verbatim-verified), click send, confirm the user
        message landed in the DOM, return a Binding with the observed
        conversation URL and user message association. Unconfirmed receipt
        raises CommandTimeout (delivery unknown — the caller must NOT resend)."""
        typed = await self.type_prompt(prompt)
        if not typed.get("ok"):
            raise ConditionContractError("DeepSeek editor did not receive the full prompt")
        click = await self._click_send(send_button_selector)
        if not click.get("clicked"):
            raise ConditionContractError(click.get("reason", "send button not clickable"))
        self.log("[send] send button clicked via dom_click")
        prompt_fp = short_hash(prompt)
        pre_asst = (baseline or {}).get("asstCount", 0)
  # confirm receipt via OBSERVABLE page effects (not just CDP ack):
  # (a) URL became a chat session /a/chat/s/, (b) textarea cleared, (c) vl visible-items grew
  # to include a user message whose text matches our prompt.
        confirm_js = f"""(function(){{var PROMPT={json.dumps(prompt)};
            function norm(s){{return (s||'').replace(/\\s+/g,' ').trim();}}
            var PN=norm(PROMPT);
            var vl=document.querySelector('.ds-virtual-list-visible-items');
            if(!vl)return JSON.stringify({{recv:false,why:'no-vl'}});
            var kids=vl.children;
            var userFound=false;var userIdx=-1;
            for(var i=0;i<kids.length;i++){{
                var sp=kids[i].querySelector('span');
                var t=kids[i]?norm(kids[i].textContent):'';
                if(t && (t===PN||t.indexOf(PN)===0||PN.indexOf(t)===0||(PN.length>=20&&t.indexOf(PN)>=0)) && t.length>=Math.min(PN.length,5)){{
                    userFound=true;userIdx=i;break;
                }}
            }}
            var ta=document.querySelector('textarea');
            var taEmpty=ta?(ta.value===''):true;
            var urlIsChat=location.href.indexOf('/a/chat/s/')>=0||location.href.indexOf('/a/chat/')>=0;
            return JSON.stringify({{recv:(userFound&&taEmpty),userFound:userFound,userIdx:userIdx,
                taEmpty:taEmpty,urlIsChat:urlIsChat,vlKids:kids.length,url:location.href}});
        }})()"""
  # Unconfirmed send -> CommandTimeout; caller records delivery_unknown, NOT resend.
        confirmed = await confirm_send_receipt(self.s, confirm_js, clock=time.monotonic)
  # OBSERVED user association: the vl child whose text matches the prompt
  # we inserted (we control the prompt text — a real observed
  # correspondence, not a fabricated remote id). The reply's NATIVE
  # identity is the [data-virtual-list-item-key] read on every sample.
        user_message_id = f"ds-vluser#{confirmed.get('userIdx','-')}@fp={prompt_fp}"
        binding = Binding(
            conversation_id=confirmed["url"],
            request_id=request_id,
            user_message_id=user_message_id,
            prior_reply_ids=pre_reply_ids("ds-asst", pre_asst),
            prior_assistant_keys=frozenset(k for k in ((baseline or {}).get("asstKeys") or []) if k),
        )
        self.log(f"[send] confirmed user_message_id={user_message_id} vlKids={confirmed.get('vlKids')}")
        return binding

  # ---- sample the bound reply (read-only) + terminal evidence ----
    def make_sampler(self, binding: Binding, *, prompt: str):
        prompt_fp = short_hash(prompt)
        adapter = self

        async def sample(remaining_s: float) -> ReplyFrame | None:
  # Locate the bound reply RELATIVE to our user message inside the virtual list,
  # not by a global asst count: DeepSeek's virtual list recycles off-screen
  # messages, so a global index is unstable. The bound reply is the first
  # .ds-markdown.ds-assistant-message-main-content that comes AFTER the vl child
  # whose text matches our prompt. parentOk confirms our user message is still in the vl.
            probe = f"""(function(){{var PROMPT={json.dumps(prompt)};
                function norm(s){{return (s||'').replace(/\\s+/g,' ').trim();}}
                var PN=norm(PROMPT);
                function itemKey(el){{
                    if(!el) return '';
                    var k=el.getAttribute?el.getAttribute('data-virtual-list-item-key'):null;
                    if(k) return k;
                    var inner=el.querySelector?el.querySelector('[data-virtual-list-item-key]'):null;
                    return inner?(inner.getAttribute('data-virtual-list-item-key')||''):'';
                }}
                var vl=document.querySelector('.ds-virtual-list-visible-items');
                if(!vl) return JSON.stringify({{absent:true, why:'no-vl', url:location.href}});
                var kids=vl.children;
                var userIdx=-1;
                // Bind the LAST (most recent = current round) user message with our
                // prompt text: repeated prompts must not return a previous round's
                // already-completed reply. Echo matching normalizes whitespace on
                // BOTH sides (same rule as CORE user attribution; the DOM echo may
                // be trimmed/re-wrapped, e.g. a trailing newline).
                for(var i=kids.length-1;i>=0;i--){{
                    var t=norm(kids[i].textContent);
                    if(t && (t===PN||(PN.length>=20&&t.indexOf(PN)>=0))&&t.length>=Math.min(PN.length,5)){{userIdx=i;break;}}
                }}
                if(userIdx<0) return JSON.stringify({{absent:true, why:'user-not-in-vl', vlKids:kids.length, url:location.href}});
                // bound reply = first assistant markdown node at/after userIdx+1 inside the vl
                var boundNode=null;var vlReplyIdx=-1;
                for(var i=userIdx+1;i<kids.length;i++){{
                    var md=kids[i].querySelector('.ds-markdown.ds-assistant-message-main-content');
                    if(md){{boundNode=md;vlReplyIdx=i;break;}}
                }}
                if(!boundNode) return JSON.stringify({{absent:true, why:'no-reply-after-user', userIdx:userIdx, vlKids:kids.length, url:location.href}});
                var msgWrap=boundNode.closest('.ds-message')||boundNode.closest('div');
                // terminal signal: the action row appears AFTER the assistant message's wrapper.
                // DeepSeek renders copy/regenerate/朗读 buttons only when generation finishes.
                // This is a provider-side DOM event, not text-length stability.
                var actionRow=null;
                var sib=msgWrap?msgWrap.nextElementSibling:null;
                for(var i=0;i<3&&sib;i++){{
                    if(sib.querySelector('.ds-button')){{actionRow=sib;break;}}
                    sib=sib.nextElementSibling;
                }}
                var html=boundNode.outerHTML;
                var rawText=(boundNode.textContent||'').trim();
                // Build a cleaned HTML copy for extraction: clone the bound node and remove
                // UI chrome that DeepSeek embeds inside the reply container (code-block banners
                // with copy/download svgs, action buttons, and standalone language-icon svgs).
                // The raw html above keeps the original for audit; cleanedHtml is for extract_reply
                // so UI <svg> icons are not mistaken for uncollectable content loss.
                var clone=boundNode.cloneNode(true);
                clone.querySelectorAll('.ds-button,.md-code-block-banner-wrap,.md-code-block-banner').forEach(function(e){{e.remove();}});
                clone.querySelectorAll('.md-code-block > svg').forEach(function(e){{e.remove();}});
                clone.querySelectorAll('svg').forEach(function(svg){{
                    if(!svg.closest('.katex') && !svg.closest('math')) svg.remove();
                }});
                var cleanedHtml=clone.outerHTML;
                return JSON.stringify({{absent:false, userIdx:userIdx, vlReplyIdx:vlReplyIdx, vlKids:kids.length,
                    html:html, cleanedHtml:cleanedHtml, rawText:rawText, actionRowPresent:!!actionRow,
                    assistantKey:itemKey(kids[vlReplyIdx]), userKey:itemKey(kids[userIdx]),
                    parentOk:true, url:location.href}});
            }})()"""
            d = await self._sample_probe(probe, remaining_s)
            if d is None:
                return None
  # Strict conversation identity: ANY url change (even while the bound
  # reply is absent) means the chat was switched/replaced — raise, never
  # silently continue sampling a foreign conversation.
            if d.get("absent"):
                if d.get("url") and d.get("url") != binding.conversation_id:
                    raise ConditionContractError(
                        f"conversation url changed: {binding.conversation_id} -> {d.get('url')}")
  # Association evidence temporarily gone -> wait for re-identification.
                return None
            if d.get("url") != binding.conversation_id:
                raise ConditionContractError(
                    f"conversation url changed: {binding.conversation_id} -> {d.get('url')}")
            if not d.get("parentOk"):
  # our user prompt no longer in the vl -> parent binding lost
                return None
            reply_id = f"ds-vlreply#{d.get('vlReplyIdx','-')}@user={d.get('userIdx','-')}@fp={prompt_fp}"
  # frame.text is the EXTRACTED text (raw textContent concatenates MathML
  # render + TeX source + fallback spans). Extraction runs on the
  # DOM-cleaned copy (UI chrome stripped in JS: code-block banners,
  # action buttons, non-katex svgs); raw_html keeps the original for
  # audit. extract_reply handles .katex/.math via the annotation TeX source.
            cleaned_html = d.get("cleanedHtml", "") or d.get("html", "")
            extraction = extract_reply(cleaned_html)
            text = extraction.text
            raw_text = d.get("rawText", "")
            status = "generating"
            evidence = None
            content_preserved = False
  # Terminal = action row present (provider renders copy/regenerate/朗读
  # controls only on finish — a DOM signal, not text-length stability)
  # AND a non-empty bound reply located AFTER our user message (so it is
  # this turn's reply, not a stale one). collect_reply still requires 2
  # identical stable samples before declaring completed.
            if bool(d.get("actionRowPresent")) and raw_text:
                if not adapter._stop_seen_present:
                    adapter._first_sample_already_terminal = True
                status = "completed"
                evidence = completion_proof(
                    reply_id, "action_row_present_and_reply_located_after_bound_user_message",
                    observed_pre_terminal=adapter._stop_seen_present)
                content_preserved = extraction.content_preserved
            else:
  # no action row yet -> still generating; record the pre-terminal state
                if raw_text:
                    adapter._stop_seen_present = True
  # Association is proven by this probe: this turn's prompt text located
  # (last match) + the reply node positioned after it. The native
  # assistant key (when the DOM exposes it) joins the identity triple;
  # history rejection happens via binding.prior_assistant_keys.
            return bound_frame(binding, reply_id, text=text, raw_html=d.get("html", ""),
                               status=status, evidence=evidence,
                               content_preserved=content_preserved,
                               assistant_key=d.get("assistantKey") or None,
                               association="verified")
        return sample
