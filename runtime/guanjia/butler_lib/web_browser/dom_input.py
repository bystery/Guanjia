"""Shared input actions for browser adapters.

Native-upload domain lives here too: the accept check, the CDP file delivery
primitives and the new-card increment evidence poll are ONE implementation
shared by every adapter (DeepSeek direct input, Gemini menu-mounted input) —
adapters keep only their site-specific entry steps.
"""
from __future__ import annotations

import asyncio
import json
import mimetypes
import re
import time
from pathlib import Path

from .cdp_stream import CdpSession, CommandTimeout


class AttachmentUploadError(RuntimeError):
    """Upload failed BEFORE any send click (refused type / silent drop / no
    input / too large / transport). The message was provably not submitted.

    Defined here (not in lifecycle) because it is raised by the upload chain
    in the adapters and the shared engine below; lifecycle re-exports it."""

    error_code = "E_ATTACHMENT_FAILED"

    def __init__(self, message: str, *, error_code=None, detail=None):
        super().__init__(message)
        if error_code:
            self.error_code = error_code
        self.detail = dict(detail or {})


def tally(keys) -> dict:
    """Count occurrences per display key. Duplicate files MUST yield duplicate
    expected cards (8 same-name files -> 8 cards; 1 card is not a success) —
    no silent reduction on the expected side."""
    out: dict = {}
    for k in keys:
        out[k] = out.get(k, 0) + 1
    return out


# 附件卡的站点渲染变体很多：旧代码只认 .gem-attachment-text + stem 全等，
# 站点改渲染（全文件名/外层容器/缩略图 alt/长名截断）就会"已上传但 0 卡"的
# 假阴性。广选择器只负责把候选文本收齐，判定边界统一交给 match_chip_counts。
CHIP_TEXT_SELECTORS = (
    '.gem-attachment-text, [data-test-id*="attachment"], [data-test-id*="file"], '
    '[class*="attachment-chip"], [class*="file-chip"], [class*="file-preview"], '
    'uploader-file-preview, mat-chip')
# 图片附件没有文本节点，站点把文件名放在 alt 上（DeepSeek 实测）。
CHIP_IMG_SELECTOR = "img[alt]"
# 历史消息区不是 composer 卡；把正文里的同名文本算成卡会造成假成功。
CHIP_HISTORY_SELECTOR = "[data-virtual-list-item-key]"
# 截断显示至少要保留这么长的前缀才算证据（更短的前缀无法唯一定位）。
CHIP_TRUNC_MIN_PREFIX = 12


def attachment_chip_texts_js(selectors: str = CHIP_TEXT_SELECTORS,
                             exclude_selectors: str = CHIP_HISTORY_SELECTOR) -> str:
    """THE composer attachment-chip text collector (one implementation, every
    adapter). 广选择器 + 图片 alt 两路收集，返回唯一 text 数组。

    只做元素级去重，不做文本级去重：8 个同名文件必须是 8 条 text（文本去重
    会让重复卡静默减量、把增量证据变成假成功）。嵌套命中的父容器被丢弃，
    只保留叶子节点，防一张卡被容器和子节点各计一次。exclude_selectors 内的
    节点（历史消息/回复面板）不是 composer 卡，收集时排除。
    """
    return (
        "(function(){var SEL=" + json.dumps(selectors) + ";"
        "var EXC=" + json.dumps(exclude_selectors) + ";"
        "function excluded(e){try{return !!(e.closest&&e.closest(EXC));}catch(x){return false;}}"
        "function hidden(e){if(e.offsetParent!==null)return false;"
        "var r=e.getBoundingClientRect?e.getBoundingClientRect():null;"
        "return !(r&&r.width>0&&r.height>0);}"
        "var raw=[];var i;"
        "var chips=document.querySelectorAll(SEL);"
        "for(i=0;i<chips.length;i++){raw.push(chips[i]);}"
        "var imgs=document.querySelectorAll(" + json.dumps(CHIP_IMG_SELECTOR) + ");"
        "for(i=0;i<imgs.length;i++){raw.push(imgs[i]);}"
        "var keptE=[];var keptT=[];var seen=new Set();"
        "for(i=0;i<raw.length;i++){var e=raw[i];"
        "if(!e||excluded(e)||hidden(e))continue;"
        "if(seen.has(e))continue;seen.add(e);"
        "var t=(e.tagName==='IMG')?(e.getAttribute('alt')||''):(e.innerText||e.textContent||'');"
        "t=(t||'').replace(/\\s+/g,' ').trim();"
        "if(!t||t.length>300)continue;"
        "keptE.push(e);keptT.push(t);}"
        "var out=[];"
        "for(i=0;i<keptE.length;i++){var nested=false;"
        "for(var j=0;j<keptE.length;j++){"
        "if(j!==i&&keptE[j]!==keptE[i]&&keptE[i].contains&&keptE[i].contains(keptE[j])){nested=true;break;}}"
        "if(nested)continue;"
        "out.push(keptT[i]);}"
        "return JSON.stringify(out);})()")


CHIP_ROOT_SELECTOR = (
    '[class*="attachment-chip"], [class*="file-preview"], [class*="file-chip"], '
    'uploader-file-preview, [data-test-id*="attachment"], [data-test-id*="file"], '
    'images-files-uploader')


def attachment_chip_remove_js(selectors: str = CHIP_TEXT_SELECTORS,
                              exclude_selectors: str = CHIP_HISTORY_SELECTOR) -> str:
    """Click only remove buttons INSIDE a composer attachment-chip root.

    全域按钮扫描会点到侧栏/历史区的「删除会话」；这里复用附件卡的同一组
    选择器与排除区，逐卡在最近的卡容器里找移除按钮。找不到卡片根、卡片
    在排除区、或卡内没有移除按钮时都不点击（fail-closed，由调用方放弃内联）。
    """
    return (
        "(function(){var SEL=" + json.dumps(selectors) + ";"
        "var EXC=" + json.dumps(exclude_selectors) + ";"
        "var ROOT=" + json.dumps(CHIP_ROOT_SELECTOR) + ";"
        "function excluded(e){try{return !!(e.closest&&e.closest(EXC));}catch(x){return false;}}"
        "function hidden(e){if(e.offsetParent!==null)return false;"
        "var r=e.getBoundingClientRect?e.getBoundingClientRect():null;"
        "return !(r&&r.width>0&&r.height>0);}"
        "var raw=[];var i;"
        "var chips=document.querySelectorAll(SEL);"
        "for(i=0;i<chips.length;i++){raw.push(chips[i]);}"
        "var imgs=document.querySelectorAll(" + json.dumps(CHIP_IMG_SELECTOR) + ");"
        "for(i=0;i<imgs.length;i++){raw.push(imgs[i]);}"
        "var clicked=0;var seen=new Set();"
        "for(i=0;i<raw.length;i++){var e=raw[i];"
        "if(!e||excluded(e)||hidden(e))continue;"
        "var root=e.closest?e.closest(ROOT):null;"
        "if(!root||excluded(root))continue;"
        "var btns=root.querySelectorAll('button[aria-label]');"
        "for(var j=0;j<btns.length;j++){var b=btns[j];"
        "var l=(b.getAttribute('aria-label')||'').trim();"
        "if(!/移除|删除|Remove|Delete|close|clear|dismiss/i.test(l))continue;"
        "if(hidden(b)||seen.has(b))continue;"
        "seen.add(b);b.click();clicked++;break;}}"
        "return clicked;})()")


def _is_full_filename(text: str, stem: str) -> bool:
    """text 是 stem + 真实扩展名（扩展段无空白）——附件卡常显示全文件名，
    只认同界，绝不做子串包含（m01 不能算进 m012）。"""
    if not text.startswith(stem + "."):
        return False
    ext = text[len(stem) + 1:]
    return bool(ext) and not any(ch.isspace() for ch in ext)


def _trim_truncation(text: str):
    for mark in ("\u2026", "..."):
        if text.endswith(mark):
            return text[:-len(mark)].strip(), True
    return text, False


def _middle_truncation_splits(text: str):
    """站点对长文件名可能做**中间省略**（实测 Gemini：
    `Guanjia_0....view_brief`），不是只截尾部。

    难点：文件名本身可能以点结尾，与省略号连成 4+ 个点，不能只用
    `find("...")`（会把文件名自己的点算进省略号，前后缀错位）。这里对
    点串里每种"前缀吃掉 k 个点、省略号吃 3 个点"的切法都给出候选，由调用方
    要求唯一边界命中；多种切法指向不同 key 时宁可不归属。"""
    splits = []
    m = re.search(r"\.{3,}", text)
    if m:
        start, end = m.span()
        # k = 前缀额外吃掉的点数；省略号至少还要 3 个点
        for k in range(0, min(3, end - start - 3) + 1):
            prefix = text[:start + k].strip()
            suffix = text[start + k + 3:].strip()
            if prefix and suffix:
                splits.append((prefix, suffix))
    m = re.search("\u2026", text)
    if m:
        prefix = text[:m.start()].strip()
        suffix = text[m.end():].strip()
        if prefix and suffix:
            splits.append((prefix, suffix))
    return splits


def _chip_match_key(text: str, keys: list):
    """一条卡文本只归一个期望 key：全等 > 全文件名 > 中间省略 > 尾部截断，
    每层取最长 key（重叠 stem 时最长者胜，短的绝不抢长的卡）。None = 不归属。"""
    candidates = [text]
    head = text.split(" ", 1)[0]
    if head and head != text:
        # 卡文本常追加大小/移除提示（"a.txt 12 KB"），首段才是文件名
        candidates.append(head)
    for cand in candidates:
        exact = [k for k in keys if cand == k]
        if exact:
            return max(exact, key=len)
    for cand in candidates:
        full = [k for k in keys if _is_full_filename(cand, k)]
        if full:
            return max(full, key=len)
  # 中间省略：前缀+后缀都必须保留足够长度并唯一指向一个期望 key；两个长名
  # 共享同一前后缀、或不同切法指向不同 key 时宁可不归属，绝不把卡算到错的文件。
  # 卡文本可能带体积/移除提示，截断判定必须同时覆盖原始文本与首段文件名。
    for cand in candidates:
        middle_keys = set()
        for prefix, suffix in _middle_truncation_splits(cand):
            if len(prefix) + len(suffix) < CHIP_TRUNC_MIN_PREFIX:
                continue
            matched = [k for k in keys if k.startswith(prefix) and k.endswith(suffix)]
            if len(matched) == 1:
                middle_keys.add(matched[0])
        if len(middle_keys) == 1:
            return next(iter(middle_keys))
    for cand in candidates:
        core, truncated = _trim_truncation(cand)
        if not truncated or len(core) < CHIP_TRUNC_MIN_PREFIX:
            continue
        prefixed = [k for k in keys if k.startswith(core)]
        # 前缀必须唯一指向一个期望 key；两个长名共享前缀时宁可不归属
        if len(prefixed) == 1:
            return prefixed[0]
    return None


def match_chip_counts(texts, stems) -> dict:
    """卡文本 × 期望 key 的唯一边界匹配（纯函数，可离线测试）。

    期望 key 是 Gemini 的文件名 stem / DeepSeek 的全文件名；返回每个 key 的
    卡数，未出现的 key 计 0。所有边界都在这里，适配器不再各自写包含式匹配。
    """
    keys = list(dict.fromkeys(str(s) for s in (stems or []) if s))
    counts = {k: 0 for k in keys}
    for raw in texts or []:
        text = " ".join(str(raw or "").split())
        if not text:
            continue
        key = _chip_match_key(text, keys)
        if key is not None:
            counts[key] += 1
    return counts


def upload_defaults(files, clock, sleeper):
    """Uniform upload-chain prologue: empty-files guard + injectable
    clock/sleeper defaults. Returns (files, clock, sleeper)."""
    if clock is None:
        clock = time.monotonic
    if sleeper is None:
        sleeper = asyncio.sleep
    files = list(files or [])
    if not files:
        raise AttachmentUploadError("no files to upload", error_code="E_ATTACHMENT_INVALID")
    return files, clock, sleeper


def require_accept_allows(accept: str, files, *, strict: bool = True) -> list:
    """THE accept-list gate. Empty accept = the page imposes no constraint.

    strict=True: any file outside the page's live accept list ->
    E_ATTACHMENT_REJECTED (no extension disguise, no silent reduction).
    strict=False: accept 只作提示、绝不预拒——活体清单可能滞后/不全（Gemini
    实测可传 zip），实际投递结果与附件卡才是权威。返回未命中 accept 的文件
    名供调用方记 warning（strict=True 时命中即抛，返回值无意义）。"""
    if not accept:
        return []
    blocked = [f["name"] for f in files if not accept_allows(accept, f["name"])]
    if not blocked:
        return []
    if not strict:
        return blocked
    raise AttachmentUploadError(
        "%s: type not in the page's live accept list" % blocked[0],
        error_code="E_ATTACHMENT_REJECTED",
        detail={"file": blocked[0], "files": blocked[:20], "accept": accept[:200]})


def file_input_info_js(selector: str) -> str:
    """THE constructor for the input[type=file] liveness probe JS
    (found/accept/multiple) — every adapter reads the same shape."""
    return ("(function(){var fi=document.querySelector(" + json.dumps(selector) + ");"
            "if(!fi)return JSON.stringify({found:false});"
            "return JSON.stringify({found:true,accept:String(fi.accept||''),"
            "multiple:!!fi.multiple});})()")


async def wait_card_increment(count_cards, *, baseline: dict, expected: dict,
                              timeout_s: float, interval_s: float = 0.5,
                              clock=None, sleeper=None, texts_fn=None) -> dict:
    """THE new-card increment evidence poll, shared by every native-upload
    adapter. Polls count_cards() until every expected key reaches
    baseline+expected; returns the final counts. Deadline -> E_ATTACHMENT_DROPPED
    with missing/before/after evidence: "delivered but the site never surfaced
    the cards" is the SAME failure for a direct input (DeepSeek) and a
    menu-mounted input (Gemini) — one failure, one code.

    texts_fn (async, optional) supplies the raw chip texts at the deadline so
    the failure carries domTexts: without them a "0 cards" report cannot be
    told apart from a selector blind spot (the exact bug this poll must expose)."""
    if clock is None:
        clock = time.monotonic
    if sleeper is None:
        sleeper = asyncio.sleep
    deadline = clock() + timeout_s
    while True:
        now = await count_cards()
        if all(now.get(k, 0) >= baseline.get(k, 0) + expected[k] for k in expected):
            return now
        remaining = deadline - clock()
        if remaining <= 0:
            missing = sorted(k for k in expected
                             if now.get(k, 0) < baseline.get(k, 0) + expected[k])
            detail = {"missing": missing, "before": baseline, "after": now}
            if texts_fn is not None:
                try:
                    texts = await texts_fn() or []
                except Exception:
                    texts = []
                detail["domTexts"] = [str(t)[:120] for t in list(texts)[:20]]
            raise AttachmentUploadError(
                "uploaded but site never surfaced the expected new cards: " + ", ".join(missing),
                error_code="E_ATTACHMENT_DROPPED", detail=detail)
        await sleeper(min(interval_s, remaining))


def accept_allows(accept: str, name: str) -> bool:
    """Match a filename against a file input's live accept attribute: extension
    tokens directly, MIME tokens via stdlib mimetypes (incl. type/* wildcards).
    An empty accept list allows everything (handled by the caller). Shared by
    every native-upload adapter — the page's live list is the only authority."""
    ext = Path(name).suffix.lower()
    mime = (mimetypes.guess_type(name)[0] or "").lower()
    for token in accept.split(","):
        t = token.strip().lower()
        if not t:
            continue
        if t.startswith("."):
            if t == ext:
                return True
        elif t.endswith("/*"):
            if mime and mime.split("/")[0] == t[:-2]:
                return True
        elif mime and t == mime:
            return True
    return False


async def dom_click(session: CdpSession, selector_js: str, *, timeout_s: float = 10.0) -> bool:
    """Invoke element.click() in JS. Returns true if an element was clicked.

    CDP acks the Runtime.evaluate; the page effect is confirmed separately by the
    caller via a boolean condition (CDP ack != page effect). Used when
    Input.dispatchMouseEvent times out on certain Chrome builds; the effect is
    the same trusted-page click, then verified by condition.

    read_only MUST be False: element.click() is a state-mutating page action
    (fires onClick handlers, opens menus, submits forms). Marking it read-only
    would mis-log the mutation as an observation in audit trails and, on streams
    that route read-only evals through a different code path, could silently drop
    the side effect.
    """
    result = await session.eval_js(
        f"""(function(){{var b={selector_js};if(!b||typeof b.click!=='function')return false;b.click();return true}})()""",
        timeout_s=timeout_s, read_only=False)
    return bool(result)


async def set_input_files(session: CdpSession, files: list[str], *,
                          selector: str = 'input[type="file"]', timeout_s: float = 15.0) -> dict:
    """Hand REAL local files to the page's native file input via CDP
    DOM.setFileInputFiles (no type disguise, no content rewrite).

    Returns {"ok","nodeId","reason"}. The CDP ack is NOT page effect: the
    caller must separately verify this turn's NEW attachment cards before
    sending anything.
    """
    doc = await session.send_cdp_wait("DOM.getDocument", {"depth": 0}, timeout_s=timeout_s)
    root = (doc.get("root") or {}).get("nodeId")
    if not root:
        return {"ok": False, "nodeId": None, "reason": "no document root nodeId"}
    qr = await session.send_cdp_wait("DOM.querySelector", {"nodeId": root, "selector": selector},
                                     timeout_s=timeout_s)
    node_id = qr.get("nodeId") or 0
    if not node_id:
        return {"ok": False, "nodeId": None, "reason": "native file input not found: %s" % selector}
    await session.send_cdp_wait("DOM.setFileInputFiles", {"nodeId": node_id, "files": list(files)},
                                timeout_s=timeout_s)
    return {"ok": True, "nodeId": node_id, "reason": ""}


async def dispatch_file_events(session: CdpSession, *, selector: str = 'input[type="file"]',
                               timeout_s: float = 10.0) -> dict:
    """Fire change + input on the file input — React event delegation needs
    BOTH. filesSeen is diagnostic only: React may clear input.files after
    re-render, so the attachment card (not files.length) is the evidence.
    """
    raw = await session.eval_js(
        f"""(function(){{var fi=document.querySelector({json.dumps(selector)});"""
        f"""if(!fi)return JSON.stringify({{dispatched:false,filesSeen:0}});"""
        f"""var n=(fi.files&&fi.files.length)||0;"""
        f"""fi.dispatchEvent(new Event('change',{{bubbles:true,cancelable:true}}));"""
        f"""fi.dispatchEvent(new Event('input',{{bubbles:true,cancelable:true}}));"""
        f"""return JSON.stringify({{dispatched:true,filesSeen:n}})}})()""",
        timeout_s=timeout_s, read_only=False)
    try:
        d = json.loads(raw) if isinstance(raw, str) else {}
    except json.JSONDecodeError:
        d = {}
    return {"dispatched": bool(d.get("dispatched")), "filesSeen": int(d.get("filesSeen") or 0)}


async def cdp_click(session: CdpSession, selector_js: str, *, timeout_s: float = 8.0) -> bool:
    """Mouse-click via Input events; NEVER double-click on ack loss.

    Gemini's Angular menu uses real mouse events; Input.dispatchMouseEvent is preferred
    for menu interactions (hover does not close the menu).

    On CommandTimeout mid-sequence (typically on the mouseReleased ack) the
    mousePressed event may already have been delivered to the page. Falling back
    to dom_click(element.click()) would fire a SECOND click on the same element —
    for a menu toggle that opens-then-closes, for a send button it could send
    twice. Contract: return False (delivery unknown); the caller verifies the
    side effect via a follow-up condition and only then retries with an explicit
    cdp_click. Exactly ONE mouse effect happens per cdp_click call — no silent
    double-click.
    """
    rect = await session.eval_js(
        f"""(function(){{var b={selector_js};if(!b)return 'null';"""
        f"""var r=b.getBoundingClientRect();return JSON.stringify({{x:r.x+r.width/2,y:r.y+r.height/2}})}})()""",
        timeout_s=timeout_s, read_only=True)
    if not rect or rect == 'null':
        return False
    try:
        pos = json.loads(rect)
    except (json.JSONDecodeError, TypeError):
        return False
    x, y = pos['x'], pos['y']
    try:
        await session.send_cdp_wait("Input.dispatchMouseEvent",
                                    {"type": "mouseMoved", "x": x, "y": y}, timeout_s=timeout_s)
        await session.send_cdp_wait("Input.dispatchMouseEvent",
                                    {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1},
                                    timeout_s=timeout_s)
        await session.send_cdp_wait("Input.dispatchMouseEvent",
                                    {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1},
                                    timeout_s=timeout_s)
        return True
    except CommandTimeout:
  # Delivery unknown — mousePressed may already have taken effect. Do NOT
  # fall back to dom_click (that would double-click). The caller verifies
  # the side effect via a follow-up condition before any explicit retry.
        return False
