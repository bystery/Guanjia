"""Gemini chat adapter — site DOM specifics behind the CORE lifecycle protocol.

Site specifics kept here (never flattened into the core): Quill editor
(.ql-editor.textarea), user-query / .markdown-main-panel DOM, stop-button
terminal signal and the /app URL stabilization policy.

Identity: Gemini exposes no verified stable native message
key. The assistant identity is therefore a RELIABLE SUBSTITUTE, never a DOM
index masquerading as a stable id: a native key attribute is used when the
probe finds one, otherwise a turn-scoped derived key anchored to THIS turn's
accepted user message (workflow.turn_scoped_key). What actually binds a reply
to this turn is the association proof, re-verified every sample, and it is
reported explicitly on every frame:
  - user-query matched by FULL prompt text (anchor-full / full / full-stripped
    after removing the site's 「你说」role label) -> verified;
  - anchor + prefix + length only (truncated display) -> unverified
    (fail-closed: collect_reply never accepts it, waits for re-identification);
  - prefix-only candidates -> no binding at all (identity is never guessed).
The four-level identity hierarchy (anchor-full -> full -> anchor -> refuse)
is the send/receive association contract; the FULL prompt is always embedded
untruncated as the identity evidence.

Fine-grained hooks (snapshot/type_prompt/click_send/bind_turn/discover/
terminal) enable the CORE per-phase state machine and
identity-based crash recovery; bind_turn re-attaches observation, never sends.
"""
from __future__ import annotations

import json
import re
import time

from .cdp_stream import CommandTimeout, ConditionContractError
from .dom_input import (AttachmentUploadError, attachment_chip_remove_js,
                        attachment_chip_texts_js, cdp_click, dispatch_file_events,
                        file_input_info_js, match_chip_counts, require_accept_allows,
                        set_input_files, tally, upload_defaults, wait_card_increment)
from .reply_contract import Binding, ReplyFrame
from .reply_extract import extract_reply
from .workflow import (SiteAdapterBase, bound_frame, completion_proof,
                       confirm_send_receipt, foreign_frame, pre_reply_ids,
                       short_hash, turn_scoped_key)


class GeminiAdapter(SiteAdapterBase):
    """One Gemini chat tab. The shared workflow skeleton lives in workflow.py;
    the identity hierarchy below is Gemini-specific."""

    site_id = "gemini"
  # composer 的「上传和工具」菜单里挂载 images-files-uploader，其动态
  # input[type=file] 的活体 accept 白名单覆盖常见文本/文档类型（.txt/.md/.py/
  # .json/.yaml/.pdf/.docx 等）且 multiple=True——文本类材料走原生上传
  # （菜单→动态 input→DOM.setFileInputFiles→附件卡）。内联是回退通路
  # （站点菜单变体未挂载时）。
    upload_capability = {
        "supported": True,
        "reason": "",
  # 原生上传：经由上传菜单的动态 input（挂载时机由站点控制，见
  # can_upload_natively 探测）。类型与数量约束以页面活体 accept 清单为准，
  # 不在此复写数值；拒收/丢弃由附件卡增量证据如实判定。
        "native_upload": True,
        "cancellable": True,
  # 回退替代传输：文本类授权材料全文随本轮 prompt 内联送达（同一已
  # 验证的 Quill textContent+InputEvent 通路，逐字回读校验照常拦截截断）。
  # 96KB/8 文件是粘贴通路的插件预算（读回可靠性约束），不是站点限制。
        "inline_text": True,
        "inline_text_max_total_bytes": 96 * 1024,
    }
    FILE_INPUT_SELECTOR = 'images-files-uploader input[type="file"]'
  # 站点双渲染：新版本每个回复是 <model-response>，旧版本只有内部
  # .markdown-main-panel。逐个外层取内层正文（没有再退回外层），既不重复
  # 计数，也避免把外层 UI 噪声当成回复正文。
    PANEL_OUTER_SELECTOR = "model-response"
    PANEL_INNER_SELECTOR = ".markdown-main-panel"
  # 消息区（用户回显/回复正文）和侧栏/历史区不是 composer 附件卡，广选择器
  # 收集与清空时都必须排除。
    CHIP_EXCLUDE_SELECTORS = ("user-query, model-response, .markdown-main-panel, "
                              "[data-virtual-list-item-key], nav, aside, header, "
                              "[class*=\"sidebar\"], [class*=\"side-panel\"]")

  # ---- identity ----------------------------------------------------------
    def _panels_query(self) -> str:
        """本回合助手响应节点的唯一选择器构造点（散落的字面量会让三处查询
        在站点改版后各自漂移）。外层与内层不能同时出现在一个 NodeList 里：
        新版 Gemini 的 <model-response> 包含 .markdown-main-panel，直接并联
        会让一个回复被计数两次。"""
        return (
            "(function(){var raw=document.querySelectorAll(%s);var out=[];"
            "if(raw.length){for(var i=0;i<raw.length;i++){"
            "var inners=raw[i].querySelectorAll&&raw[i].querySelectorAll(%s);"
            "out.push(inners&&inners.length===1?inners[0]:raw[i]);}return out;}"
            "return Array.prototype.slice.call(document.querySelectorAll(%s));})()"
            % (json.dumps(self.PANEL_OUTER_SELECTOR),
               json.dumps(self.PANEL_INNER_SELECTOR),
               json.dumps(self.PANEL_INNER_SELECTOR)))

    def chat_id_from_url(self, url: str) -> str | None:
        """chatId = the /app/<id> segment (the /app home / new-chat page -> None)."""
        m = re.search(r"/app/([^/?#]+)", url or "")
        return m.group(1) if m else None

  # ---- page readiness ----
    async def wait_ready(self, *, timeout_s: float = 20.0):
        cond = "(!!document.querySelector('bard-mode-switcher') && !!document.querySelector('.ql-editor.textarea'))"
        return await self._require_ready(cond, timeout_s=timeout_s,
                                         error="Gemini page not ready (no switcher/editor)")

    async def pre_send_baseline(self) -> dict:
  # title 是 lifecycle 第三验收信号（标题变化+编辑器已清空）的点击前基线：
  # 抓取时机在点击前（此时消息尚未发出）。水合期抓到的 title 可能为占位符
  # （空串/"Google Gemini" 站点名/新建态词），随后页面才渲染出真实标题——
  # 判定侧（lifecycle._title_change_ref）有占位符黑名单防护（占位→真实才
  # 成立）；抓取侧只如实回读 document.title，不过滤、不改抓取逻辑。
        probe = ("(function(){var panels=" + self._panels_query() + ";"
                 "var arr=[];var keys=[];"
                 "panels.forEach(function(p){"
                 "arr.push((p.textContent||'').trim().slice(0,40));"
                 "keys.push(p.getAttribute?(p.getAttribute('data-message-id')||p.getAttribute('data-id')||p.getAttribute('id')||''):'');"
                 "});"
                 "var uqs=document.querySelectorAll('user-query');"
                 "return JSON.stringify({url:location.href, panelCount:panels.length, uqCount:uqs.length, "
                 "title:document.title||'', panelPreviews:arr, panelKeys:keys});})()")
        return await self._baseline_probe(probe, {"url": None, "panelCount": 0, "uqCount": 0,
                                                  "title": None,
                                                  "panelPreviews": [], "panelKeys": []})

  # ---- attachments: native upload chain ----
  # 契约与 DeepSeek 适配器完全一致：真文件经 CDP DOM.setFileInputFiles 交给
  # 页面动态挂载的原生 input；「卡可见 ≠ 站点已读 ≠ 已发送」三层证据分离，
  # 本方法只产出第一层。类型校验对页面活体 accept 清单（含
  # .md/.py/.txt/.json/.yaml/.pdf 等），绝不伪装扩展名、绝不静默减量。
    @staticmethod
    def _menu_trigger_js(predicate: str) -> str:
        """「上传和工具」触发器 JS 的唯一构造点。predicate 为真时点击；
        空串=只读状态。返回 {present, expanded} JSON。"""
        return (
            "(function(){var b=[].filter.call("
            "document.querySelectorAll('button[aria-haspopup]'),"
            "function(x){return /上传|工具|upload/i.test(x.getAttribute('aria-label')||'');})[0];"
            "if(!b)throw new Error('upload trigger not found');"
            + ("if(" + predicate + ")b.click();" if predicate else "")
            + "return JSON.stringify({present:true,"
            "expanded:b.getAttribute('aria-expanded')==='true'});})()")

    @staticmethod
    def _menu_state_js(want_open: bool) -> str:
        """菜单状态断言（供 wait_for_condition，必须严格 bool）。
        want_open=True 时同时要求 images-files-uploader 已挂载。"""
        inner = ("!!(b&&b.getAttribute('aria-expanded')==='true'"
                 "&&document.querySelector('images-files-uploader'))" if want_open
                 else "!b||b.getAttribute('aria-expanded')!=='true'")
        return (
            "(function(){var b=[].filter.call("
            "document.querySelectorAll('button[aria-haspopup]'),"
            "function(x){return /上传|工具|upload/i.test(x.getAttribute('aria-label')||'');})[0];"
            "return " + inner + ";})()")

    async def _open_upload_menu(self, *, timeout_s: float = 8.0) -> None:
        """确定性开「上传和工具」菜单：已展开且挂载则直接复用（探测成功后
        留下的展开态被上传直接复用，不做多余 toggle）；否则先收起残留打开态
        （防 toggle 翻转）再展开。站点服务端菜单变体未挂载时 →
        AttachmentUploadError（E_ATTACHMENT_NO_INPUT）。"""
        try:
            already = await self.s.eval_js(self._menu_state_js(True), read_only=True)
            if already is True:
                return
            await self.s.eval_js(
                self._menu_trigger_js("b.getAttribute('aria-expanded')==='true'"),
                read_only=False)
            await self.s.wait_for_condition(self._menu_state_js(False), timeout_s=3.0)
            await self.s.eval_js(
                self._menu_trigger_js("b.getAttribute('aria-expanded')!=='true'"),
                read_only=False)
            await self.s.wait_for_condition(self._menu_state_js(True), timeout_s=timeout_s)
        except ConditionContractError as exc:
            raise AttachmentUploadError(
                "upload menu/uploader did not mount (site menu variant); "
                "native upload entry unavailable this session",
                error_code="E_ATTACHMENT_NO_INPUT") from exc
        except CommandTimeout as exc:
            raise AttachmentUploadError(
                "upload menu interaction timed out", error_code="E_ATTACHMENT_FAILED") from exc

    async def _close_upload_menu_quietly(self) -> None:
        try:
            await self.s.eval_js(
                self._menu_trigger_js("b.getAttribute('aria-expanded')==='true'"),
                read_only=False)
        except Exception:
            pass  # best-effort 收尾；失败不掩盖主错误

    async def _click_file_uploader(self) -> None:
        await self.s.eval_js(
            "(function(){var up=document.querySelector('images-files-uploader');"
            "if(!up)throw new Error('file uploader not mounted');"
            "var t=up.querySelector('[role=\"button\"],button')||up;t.click();return true;})()",
            read_only=False)

    async def _file_input_info(self) -> dict:
        raw = await self.s.eval_js(file_input_info_js(self.FILE_INPUT_SELECTOR))
        return json.loads(raw) if isinstance(raw, str) else {}

    @staticmethod
    def _display_stem(name: str) -> str:
        """附件卡只渲染文件名 stem（attach_test.txt → attach_test，实测）。
        同 stem 的多文件（重名/同名不同扩展名）在卡层不可区分——期望值与
        成功判定都在 stem 维度计数合并（dom_input.tally），杜绝去重后的
        静默减量假成功。"""
        return re.sub(r"\.[^.]*$", "", name) or name

    async def _attachment_chip_texts(self) -> list:
        raw = await self.s.eval_js(
            attachment_chip_texts_js(exclude_selectors=self.CHIP_EXCLUDE_SELECTORS),
            read_only=True, timeout_s=15)
        try:
            d = json.loads(raw) if isinstance(raw, str) else raw
        except json.JSONDecodeError:
            d = None
        return [str(t) for t in d] if isinstance(d, list) else []

    async def _attachment_chip_counts(self, stems: list) -> dict:
        """按 stem 计数 composer 附件卡：文本收集走 dom_input 的广选择器，
        边界判定走共享的 match_chip_counts（全等/全文件名/截断前缀，m01 不会
        误计 m012 的卡）。"""
        return match_chip_counts(await self._attachment_chip_texts(), stems)

    async def clear_attachments(self) -> bool:
        """清空 composer 附件卡（上传失败→正文内联兜底前的唯一放行条件）。
        False = 仍有卡或找不到移除入口；调用方据此放弃内联，绝不在残留卡上
        重复送达同一材料。清空失败本身不作为发送失败。

        只点卡片容器内的移除按钮：全域按钮扫描会误触侧栏/历史的删除操作。"""
        remove_js = attachment_chip_remove_js(
            exclude_selectors=self.CHIP_EXCLUDE_SELECTORS)
        for _ in range(6):
            if not await self._attachment_chip_texts():
                return True
            try:
                clicked = int(await self.s.eval_js(remove_js, read_only=False, timeout_s=10) or 0)
            except (CommandTimeout, ConditionContractError, TypeError, ValueError):
                return False
            if clicked <= 0:
                return False
        return not await self._attachment_chip_texts()

    async def can_upload_natively(self) -> bool:
        """轻探测：菜单能否打开且文件上传项是否挂载（不动 input、不弹
        选择器、不投递文件）。成功时保留展开态——随后的 upload_attachments
        直接复用（_open_upload_menu 对已展开态短路），不做多余 toggle；
        False = 站点菜单变体未挂载，调用方按内联回退决策，此时收起菜单
        恢复干净状态。"""
        try:
            await self._open_upload_menu(timeout_s=6.0)
            return True
        except AttachmentUploadError:
            await self._close_upload_menu_quietly()
            return False

    async def cancel_generation(self) -> bool:
        """点击站点自身的停止按钮（仅生成中可见）。False = 按钮不在
        （已是终态），绝不伪造「已取消」。"""
        stop_js = (
            "(function(){var btns=document.querySelectorAll('button[aria-label]');"
            "for(var i=0;i<btns.length;i++){var l=(btns[i].getAttribute('aria-label')||'').trim();"
            "if(l.indexOf('停止')>=0||l==='Stop'||l==='Stop generating')return btns[i];}"
            "return null;})()")
        return await cdp_click(self.s, stop_js)

    async def upload_attachments(self, files: list, *, timeout_s: float = 60.0,
                                 interval_s: float = 0.5, clock=None, sleeper=None) -> dict:
        """菜单 → 动态 input → CDP setFileInputFiles → 新卡增量证据。
        拦截 file chooser（防 OS 弹窗挂在真实用户屏幕上）；投递后以「stem
        计数较上传前基线递增」为新卡证据（卡层通常只渲染 stem，全文件名/截断
        显示由 dom_input.match_chip_counts 兼容），超时如实失败。默认值/accept
        校验/证据轮询在 dom_input 共享（deepseek 直连 input 与本菜单通路同用
        一份实现），此处只保留 Gemini 菜单通路特有步骤。"""
        files, clock, sleeper = upload_defaults(files, clock, sleeper)
  # 期望计数按 stem 维度（卡层只显示 stem）：8 个同名文件必须出现 8 张卡，
  # 1 张不算成功——与 deepseek 侧 expected 计数契约对齐，绝不静默减量。
        expected = tally(self._display_stem(f["name"]) for f in files)
        stems = sorted(expected)
        baseline = await self._attachment_chip_counts(stems)
        await self.s.send_cdp_wait("Page.setInterceptFileChooserDialog",
                                   {"enabled": True}, timeout_s=10.0)
        try:
            await self._open_upload_menu(timeout_s=8.0)
            await self._click_file_uploader()
            await self.s.wait_for_condition(
                "(function(){return !!document.querySelector('" + self.FILE_INPUT_SELECTOR + "');})()",
                timeout_s=6.0)
            info = await self._file_input_info()
  # accept 只记 warning：页面活体清单会滞后/不全（实测可传 zip），实际投递
  # 结果与附件卡才是权威，绝不按 accept 预拒。
            blocked = require_accept_allows(info.get("accept") or "", files, strict=False)
            if blocked:
                self.log("[upload] accept precheck warning (non-blocking): %s not in %r"
                         % (", ".join(blocked[:5]), (info.get("accept") or "")[:120]))
            r = await set_input_files(self.s, [f["path"] for f in files],
                                      selector=self.FILE_INPUT_SELECTOR)
            if not r["ok"]:
                raise AttachmentUploadError(r["reason"], error_code="E_ATTACHMENT_NO_INPUT")
  # setFileInputFiles 会触发站点即时处理（Angular 可能秒收菜单并移除瞬态
  # input）；change/input 事件补投尽力而为——input 已消失即站点已自行处理，
  # 最终证据只认附件卡增量，这里绝不硬性失败。
            ev = await dispatch_file_events(self.s, selector=self.FILE_INPUT_SELECTOR)

            async def count_cards() -> dict:
                return await self._attachment_chip_counts(stems)

            chips = await wait_card_increment(count_cards, baseline=baseline, expected=expected,
                                              timeout_s=timeout_s, interval_s=interval_s,
                                              clock=clock, sleeper=sleeper,
                                              texts_fn=self._attachment_chip_texts)
            return {"mode": "native_upload", "filesSeen": int(ev.get("filesSeen") or 0),
                    "chips": chips, "chipsBefore": baseline, "expected": expected}
        finally:
            try:
                await self.s.send_cdp_wait("Page.setInterceptFileChooserDialog",
                                           {"enabled": False}, timeout_s=5.0)
            except Exception:
                pass  # 收尾不掩盖主结果

  # ---- fine-grained hooks: discover / snapshot ----------------------------
    async def discover(self) -> dict:
        probe = r"""(function(){
            var editor=document.querySelector('.ql-editor.textarea');
            var send=document.querySelector('button[aria-label="发送"]')||document.querySelector('button[aria-label="Send"]');
            var stop=0;var btns=document.querySelectorAll('button[aria-label]');
            for(var i=0;i<btns.length;i++){var l=(btns[i].getAttribute('aria-label')||'').trim();
                if(l.indexOf('停止')>=0||l==='Stop'||l==='Stop generating'){stop++;}}
            return JSON.stringify({href:location.href, composerFound:!!editor, sendFound:!!send,
                stopVisible:stop});
        })()"""
        return await self._probe_json(probe) or {}

    async def snapshot(self) -> dict:
        """CORE snapshot shape: user-query + panel items interleaved in render
        order (Gemini renders top-to-bottom; rect.top orders the attribution
        view). No native key -> key="" honestly (never a DOM index as id)."""
        probe = ("(function(){"
                 "var uqs=Array.from(document.querySelectorAll('user-query'));"
                 "var panels=Array.from(" + self._panels_query() + ");"
                 "function keyOf(e){return e.getAttribute?(e.getAttribute('data-message-id')||e.getAttribute('data-id')||e.getAttribute('id')||''):'';}"
                 "function top(e){var r=e.getBoundingClientRect?e.getBoundingClientRect():null;return r?r.top:0;}"
                 "var nodes=[];"
                 "uqs.forEach(function(e){nodes.push({e:e,assistant:false});});"
                 "panels.forEach(function(e){nodes.push({e:e,assistant:true});});"
                 "nodes.sort(function(a,b){return top(a.e)-top(b.e);});"
                 "var items=nodes.map(function(n,i){var t=(n.e.textContent||'').trim();"
                 "return {key:keyOf(n.e),index:i,assistant:n.assistant,text:t,blockText:n.assistant?t:''};});"
                 "var stop=0;var btns=document.querySelectorAll('button[aria-label]');"
                 "for(var i=0;i<btns.length;i++){var l=(btns[i].getAttribute('aria-label')||'').trim();"
                 "if(l.indexOf('停止')>=0||l==='Stop'||l==='Stop generating'){stop++;}}"
                 # 编辑器已清空是发送被站点接受的最强页效应之一（编辑框内容被
                 # 站点取走），页效应兜底必须与面板增长同时成立。
                 # title 供 lifecycle 第三验收信号（标题变化+编辑器已清空双条件）
                 # 与点击前基线（pre_send_baseline 同名 title 字段）比较。
                 "var ed=document.querySelector('.ql-editor.textarea');"
                 "var editorEmpty=ed?ed.textContent.trim()==='':null;"
                 "return JSON.stringify({href:location.href,items:items,stopVisible:stop,"
                 "uqCount:uqs.length,panelCount:panels.length,editorEmpty:editorEmpty,"
                 "title:document.title||''});"
                 "})()")
        return await self._probe_json(probe) or {}

    def terminal(self, snapshot: dict) -> dict:
        """Site terminal criteria: no visible stop control. The sampler's
        stop-present-then-absent evidence remains the primary completion proof."""
        stop = int(snapshot.get("stopVisible") or 0)
        return {"href": snapshot.get("href"), "stopVisible": stop, "terminal": stop == 0}

  # ---- fine-grained hooks: type / click / bind -----------------------------
    async def type_prompt(self, prompt: str) -> dict:
        """Set the Quill editor via textContent + InputEvent (Gemini's
        send-button enable check reacts to these input events) and VERIFY
        verbatim: the editor must read back exactly the prompt."""
        actual = await self.s.eval_js(
            f"""(function(){{var e=document.querySelector('.ql-editor.textarea');if(!e)return 'no-editor';"""
            f"""e.focus();e.textContent='';e.dispatchEvent(new InputEvent('input',{{bubbles:true,inputType:'deleteContent'}}));"""
            f"""e.textContent={json.dumps(prompt)};e.dispatchEvent(new InputEvent('input',{{bubbles:true,inputType:'insertText',data:'prompt'}}));"""
            f"""return e.textContent}})()""", timeout_s=15)
        if actual == "no-editor":
            return {"ok": False, "reason": "no-editor"}
        return {"ok": actual == prompt, "length": len(actual or ""), "expected": len(prompt),
                "reason": "" if actual == prompt else "editor content mismatch"}

    async def click_send(self) -> dict:
  # Gemini's Angular controls take real mouse events (cdp_click). The
  # button is only rendered when the editor has content.
  # 可交互性门（点击前页面侧校验）：cdp_click 只证明坐标鼠标事件已投递（传输
  # ack），不证明按钮可交互——按钮被浮层遮挡/禁用（aria-disabled="true"）/
  # 未绑事件时鼠标事件静默打空，这正是历史上"click 已投递但零页效应"的直接
  # 机制。点击前在页面侧校验：可见（rect 宽高>0）∧ 启用（无 disabled 且
  # aria-disabled!=="true"）∧ 在布局中（offsetParent 非 null）；不可交互 →
  # 返回 clicked:False + 具体原因（页面侧"未提交"实证，fail-fast 不吞），
  # 调用方按既有语义落 not_sent / click_refused，绝不投递坐标。
        cond = "(!!document.querySelector('button[aria-label=\"发送\"]')||!!document.querySelector('button[aria-label=\"Send\"]'))"
        got, _ = await self.s.wait_for_condition(cond, timeout_s=8)
        if not got:
            return {"clicked": False, "reason": "send button not rendered after input"}
        check_js = (
            "(function(){"
            "var b=document.querySelector('button[aria-label=\"发送\"]')"
            "||document.querySelector('button[aria-label=\"Send\"]');"
            "if(!b)return JSON.stringify({interactive:false,why:'send button disappeared'});"
            "var r=b.getBoundingClientRect();"
            "var visible=!!(r&&r.width>0&&r.height>0);"
            "var enabled=!!(!b.disabled&&b.getAttribute('aria-disabled')!=='true');"
            "var inLayout=b.offsetParent!==null;"
            "var ok=visible&&enabled&&inLayout;"
            "var why=ok?'':(!visible?'hidden (rect '+(r?r.width+'x'+r.height:'null')+')'"
            ":(!enabled?'disabled ('+(b.disabled?'disabled':'aria-disabled='"
            "+b.getAttribute('aria-disabled'))+')':'not-in-layout (offsetParent null)'));"
            "return JSON.stringify({interactive:ok,why:why,visible:visible,"
            "enabled:enabled,inLayout:inLayout});"
            "})()")
        raw = await self.s.eval_js(check_js, read_only=True)
        chk = {}
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    chk = parsed
            except json.JSONDecodeError:
                chk = {}
        elif isinstance(raw, dict):
            chk = raw
        if not chk.get("interactive"):
  # 校验结果不可读同样拒绝（fail-closed）：没投递任何坐标 = 未提交，如实
  # not_sent；绝不把"没校验到"当成"可点击"。
            why = str(chk.get("why") or "interactivity check unreadable")
            return {"clicked": False, "reason": "send button not interactive: %s" % why,
                    "interactivity": chk}
        sel = 'document.querySelector(\'button[aria-label="发送"]\')||document.querySelector(\'button[aria-label="Send"]\')'
        clicked = await cdp_click(self.s, sel)
        if not clicked:
  # The button WAS rendered and interactive at check time, so cdp_click
  # False means the mouse sequence lost its ack mid-flight (mousePressed
  # may already have landed). Delivery is UNKNOWN — never report not_sent
  # and never double-click; the caller reconciles by identity.
            raise CommandTimeout("Gemini send click delivery unknown; never resending")
        return {"clicked": True, "reason": "cdp mouse sequence delivered"}

    async def bind_turn(self, user_ref: dict, *, prompt: str, request_id: str,
                        baseline: dict | None = None) -> Binding:
        """Re-attach a sampler binding to an OBSERVED user message (fine send
        path + crash recovery). Read-only: NEVER types or clicks. The send-time
        anchor is re-derived by FULL-text reverse search; without a full-text
        match the anchor is -1 and the sampler falls back to full-text-only
        evidence (fail-closed when even that is unavailable)."""
        probe = f"""(function(){{var PROMPT={json.dumps(prompt)};
            var uqs=document.querySelectorAll('user-query');var idx=-1;
            for(var i=uqs.length-1;i>=0;i--){{var t=(uqs[i].textContent||'').trim();
                if(t.indexOf(PROMPT)>=0){{idx=i;break;}}}}
            return JSON.stringify({{url:location.href,uqCount:uqs.length,uqIdx:idx}});
        }})()"""
        d = await self._probe_json(probe) or {}
        baseline = baseline or {}
  # 长 prompt 在 user-query 里可能被站点截断/粘连，文本反查会失败；
  # 此时用 user_ref 的局部下标或 uqCount-1 兜底锚点。绝不写 @i=-1：
  # 采样器会把它当"无锚点"逐轮重试，长文场景下直接变成次生超时。
        uq_count = int(d.get("uqCount") or 0)
        uq_idx = d.get("uqIdx")
        try:
            uq_idx = int(uq_idx)
        except (TypeError, ValueError):
            uq_idx = -1
        if uq_idx < 0:
            fallback = user_ref.get("index") if isinstance(user_ref, dict) else None
            if isinstance(fallback, int) and 0 <= fallback < uq_count:
                uq_idx = fallback
            elif uq_count > 0:
                uq_idx = uq_count - 1
        user_message_id = (f"gemi-uq#{d.get('uqCount', '-')}"
                           f"@i={uq_idx if uq_idx >= 0 else '-'}@fp={short_hash(prompt)}")
        return Binding(
            conversation_id=d.get("url") or self.target_url,
            request_id=request_id,
            user_message_id=user_message_id,
            prior_reply_ids=pre_reply_ids("gemi-panel", baseline.get("panelCount", 0)),
            prior_assistant_keys=frozenset(k for k in (baseline.get("panelKeys") or []) if k),
        )

  # ---- send + confirm receipt (coarse API, backend compatible) ----
    async def send_and_confirm(self, prompt: str, *, request_id: str,
                               baseline: dict | None = None) -> Binding:
        typed = await self.type_prompt(prompt)
        if not typed.get("ok"):
            raise ConditionContractError("Gemini editor not found" if typed.get("reason") == "no-editor"
                                         else "Gemini editor did not receive the full prompt")
        click = await self.click_send()
        if not click.get("clicked"):
            raise ConditionContractError(click.get("reason", "send button not clickable"))
        self.log("[send] send button clicked")
        prompt_fp = short_hash(prompt)
        pre_panels = (baseline or {}).get("panelCount", 0)
  # Receipt requires ALL of: panel count grew, a user-query containing the
  # FULL prompt exists, editor cleared. A same-prompt historical message +
  # cleared editor alone must not confirm a failed send. Reverse search:
  # the newest matching user-query is THIS turn's message; its index is
  # recorded as the send-time anchor (@i=) for the sampler (the 30-char
  # prefix there is only a locating aid, never the sole identity basis).
  # 确认不对 prompt 设长度门槛：站点渲染变体（user-query 文本带「你说」前缀/
  # 重复渲染）会使短 prompt 的确认必然失败，而消息实际已送达。
  # 短 prompt 的防历史误匹配由三重护栏覆盖：panelGrew 证明本轮确有新
  # turn + 倒序搜索取最新匹配 + 编辑器已清空。
  # 层级说明：本谓词管 send-confirm；用户回显「归属」的同类症状由
  # identity.user_message_matches 的标签剥离独立处理——两层各自成立，
  # 互不替代。
  # 注意：本注释块位于 f-string 之外——JS 字符串里的 `#` 行是语法错误。
        confirm_js = f"""(function(){{var PROMPT={json.dumps(prompt)};
            function norm(s){{return (s||'').replace(/\\s+/g,' ').trim();}}
            var PN=norm(PROMPT);
            var panels={self._panels_query()};
            var uq=document.querySelectorAll('user-query');
            var found=false;var uqIdx=-1;
            for(var i=uq.length-1;i>=0;i--){{var t=norm(uq[i].textContent);
                if((t===PN||t.indexOf(PN)>=0)&&t.length>=Math.min(PN.length,5)){{found=true;uqIdx=i;break;}}}}
            var editor=document.querySelector('.ql-editor.textarea');
            var editorEmpty=editor?editor.textContent.trim()==='':true;
            var panelGrew=panels.length>{pre_panels};
            return JSON.stringify({{recv:(found&&editorEmpty&&panelGrew), found:found, editorEmpty:editorEmpty,
                panelGrew:panelGrew, panels:panels.length, prePanels:{pre_panels}, uqCount:uq.length, uqIdx:uqIdx, url:location.href}});
        }})()"""
  # clock comes from this module so tests can fast-forward the budget.
        confirmed = await confirm_send_receipt(self.s, confirm_js, clock=time.monotonic)
  # OBSERVED user association: the user-query whose FULL text contains our
  # prompt (we control the prompt) and the model-response panel bound by
  # DOM position after it. user_message_id records count + send-time anchor
  # index + prompt fingerprint so two long prompts sharing a prefix never
  # cross-bind. Gemini has no verified stable native message key: the
  # reply identity is the turn-scoped substitute + per-sample association
  # proof (see module docstring), never a DOM index as a stable id.
        user_message_id = (f"gemi-uq#{confirmed.get('uqCount','-')}"
                           f"@i={confirmed.get('uqIdx','-')}@fp={prompt_fp}")
        binding = Binding(
            conversation_id=confirmed["url"],
            request_id=request_id,
            user_message_id=user_message_id,
            prior_reply_ids=pre_reply_ids("gemi-panel", pre_panels),
            prior_assistant_keys=frozenset(k for k in ((baseline or {}).get("panelKeys") or []) if k),
        )
        self.log(f"[send] confirmed user_message_id={user_message_id} panels={confirmed.get('panels')}")
        return binding

  # ---- sample the bound reply + terminal evidence ----
    def make_sampler(self, binding: Binding, *, prompt: str):
        prompt_fp = short_hash(prompt)
        adapter = self
  # Send-time anchor index recorded in user_message_id ("@i=<idx>").
  # -1 = no anchor (e.g. bind_turn without a full-text match) -> full-text
  # evidence only.
        anchor_m = re.search(r"@i=(\d+)", binding.user_message_id)
        anchor_idx = int(anchor_m.group(1)) if anchor_m else -1

        async def sample(remaining_s: float) -> ReplyFrame | None:
  # Identity hierarchy (the prefix is a locating aid, never the sole
  # identity basis; two long prompts sharing a prefix must not cross-bind):
  #   1. anchor-full: the send-time recorded index still contains the
  #      FULL prompt — position observed at send + full-text evidence;
  #   2. full: reverse FULL-text search (latest match = current round
  #      when the anchor is stale, e.g. DOM shifted);
  #   3. anchor: recorded index + prefix + length sanity — covers
  #      streaming re-render that truncates the displayed user-query
  #      text; a node at least as long as the full prompt that does NOT
  #      contain it is a different message;
  #   4. otherwise absent: prefix-only candidates (even a single one)
  #      are NOT accepted as identity; ambiguous prefixes never guess.
  # The FULL prompt is embedded untruncated — same criterion as the
  # send confirmation; the actual sent prompt is never altered. Echo
  # matching normalizes whitespace on BOTH sides (CORE user-attribution
  # rule: the DOM echo may be trimmed/re-wrapped during streaming).
  # Reply binding: the first assistant response node (_panels_query) in DOM
  # order AFTER our user-query (never "last panel", which may be a historical
  # or another turn's reply). reply_id carries the bound panel index AND
  # the parent user_message_id so identical prompts across rounds get
  # distinct reply_ids (no prior_reply_id collision).
            prompt_prefix = prompt[:30] if len(prompt) >= 30 else prompt
            prompt_suffix = prompt[-30:] if len(prompt) >= 30 else prompt
            probe = f"""(function(){{var FULL={json.dumps(prompt)};var PREFIX={json.dumps(prompt_prefix)};var SUFFIX={json.dumps(prompt_suffix)};var ANCHOR={anchor_idx};
                function norm(s){{return (s||'').replace(/\\s+/g,' ').trim();}}
                function compact(s){{return norm(s).replace(/\\s+/g,'');}}
                function stripLabel(s){{return norm((s||'').replace(/(?:你说|您说|You said|You\\'ve said)\\s*/g,' '));}}
                var FULLN=norm(FULL);var PREFIXN=norm(PREFIX);var SUFFIXN=norm(SUFFIX);var FULL_STRIP=stripLabel(FULL);
                var FULL_C=compact(FULL);var PREFIX_C=compact(PREFIX);var SUFFIX_C=compact(SUFFIX);
                var panels={self._panels_query()};
                var uqs=document.querySelectorAll('user-query');
                var ourUqIdx=-1;var matchKind='none';
                // 站点会在 user-query 里回显角色标签（你说/您说/You said），
                // 剥离后的全文匹配仍是身份证据（verified），不是弱匹配。
                for(var i=uqs.length-1;i>=0;i--){{
                    // 只允许匹配本轮新增的 user-query（anchor 及之后）；否则
                    // 多轮相同 prompt 会把上一轮的旧消息误绑成本轮。
                    if(ANCHOR>=0&&i<ANCHOR){{continue;}}
                    var ut=stripLabel(uqs[i].textContent);
                    var utC=compact(uqs[i].textContent);
                    if(ut===FULL_STRIP||(FULL_STRIP.length>=10&&ut.indexOf(FULL_STRIP)>=0)){{ourUqIdx=i;matchKind='full-stripped';break;}}
                    if(FULL_C.length>=10&&utC.indexOf(FULL_C)>=0){{ourUqIdx=i;matchKind='full-compact';break;}}
                }}
                if(ANCHOR>=0&&ANCHOR<uqs.length){{var at=norm(uqs[ANCHOR].textContent);
                    if(at.indexOf(FULLN)>=0){{ourUqIdx=ANCHOR;matchKind='anchor-full';}}}}
                if(ourUqIdx<0){{for(var i=uqs.length-1;i>=0;i--){{if(ANCHOR>=0&&i<ANCHOR){{continue;}}
                    var t=norm(uqs[i].textContent);
                    if(t.indexOf(FULLN)>=0){{ourUqIdx=i;matchKind='full';break;}}}}}}
                if(ourUqIdx<0&&ANCHOR>=0&&ANCHOR<uqs.length){{var at2=norm(uqs[ANCHOR].textContent);
                    if(at2.indexOf(PREFIXN)>=0&&(at2.length<FULLN.length||at2.indexOf(FULLN)>=0)){{ourUqIdx=ANCHOR;matchKind='anchor';}}}}
                // 附件卡/预览会把 DOM 回显拉长，完整 prompt 既非全等也非更短；
                // 锚点 + 首尾各 30 字同时命中，才是本轮消息的边界证据。
                if(ourUqIdx<0&&ANCHOR>=0&&ANCHOR<uqs.length){{var at3=compact(uqs[ANCHOR].textContent);
                    if(PREFIX_C&&SUFFIX_C&&at3.indexOf(PREFIX_C)>=0&&at3.lastIndexOf(SUFFIX_C)>=0){{ourUqIdx=ANCHOR;matchKind='anchor-bounds';}}}}
                // 没找到可验证身份的用户消息 = 不绑定（仅前缀不作为身份依据）
                if(ourUqIdx<0){{var cand=0;
                    for(var i=uqs.length-1;i>=0;i--){{var t2=norm(uqs[i].textContent);
                        if(t2.indexOf(PREFIXN)>=0)cand++;}}
                    var why=cand>1?'ambiguous-prefix':(cand===1?'prefix-only-unverified':'no-our-prompt');
                    return JSON.stringify({{absent:true, why:why, prefixCandidates:cand, panelCount:panels.length, url:location.href}});}}
                // Bound panel = 本轮 user-query 之后的第一个助手响应节点（严格拓扑因果顺序）
                var boundNode=null;var boundPanelIdx=-1;
                var uqRect=uqs[ourUqIdx].getBoundingClientRect?uqs[ourUqIdx].getBoundingClientRect():null;
                var uqTop=uqRect?uqRect.top:0;
                for(var i=0;i<panels.length;i++){{
                    // try compareDocumentPosition first (most precise)
                    try {{
                        if(panels[i].compareDocumentPosition && (panels[i].compareDocumentPosition(uqs[ourUqIdx])&Node.DOCUMENT_POSITION_PRECEDING)) {{
                            boundNode=panels[i];boundPanelIdx=i;break;
                        }}
                    }} catch(e) {{ /* compareDocumentPosition unavailable */ }}
                    // fallback: bounding-rect top comparison
                    var pRect=panels[i].getBoundingClientRect?panels[i].getBoundingClientRect():null;
                    if(pRect && uqRect && pRect.top>uqTop) {{ boundNode=panels[i];boundPanelIdx=i;break; }}
                }}
                // final fallback: panel count > user-query index (interleaved layout)
                if(!boundNode && panels.length>ourUqIdx) {{ boundNode=panels[ourUqIdx];boundPanelIdx=ourUqIdx; }}
                if(!boundNode)return JSON.stringify({{absent:true, why:'no-panel-after-our-uq', ourUqIdx:ourUqIdx, panelCount:panels.length, url:location.href}});
                // terminal: stop button present == generating; absent == done
                var stopPresent=false;
                var btns=document.querySelectorAll('button[aria-label]');
                for(var i=0;i<btns.length;i++){{var l=(btns[i].getAttribute('aria-label')||'').trim();
                    if(l.indexOf('停止')>=0||l==='Stop'||l==='Stop generating'){{stopPresent=true;break;}}}}
                var html=boundNode.outerHTML;
                var rawText=(boundNode.textContent||'').trim();
                var panelKey=boundNode.getAttribute?(boundNode.getAttribute('data-message-id')||boundNode.getAttribute('data-id')||boundNode.getAttribute('id')||''):'';
                return JSON.stringify({{absent:false, panelCount:panels.length, boundPanelIdx:boundPanelIdx, ourUqIdx:ourUqIdx,
                    matchKind:matchKind, html:html, rawText:rawText, stopPresent:stopPresent, panelKey:panelKey, parentOk:true, url:location.href}});
            }})()"""
            d = await self._sample_probe(probe, remaining_s)
            if d is None:
                return None
            if d.get("absent"):
                adapter.log(f"[sample] absent why={d.get('why')} ourUqIdx={d.get('ourUqIdx')} "
                            f"panelCount={d.get('panelCount')} prefixCandidates={d.get('prefixCandidates')}")
  # Prefix-only identity is refused, not guessed.
                if d.get("why") in ("ambiguous-prefix", "prefix-only-unverified"):
                    adapter.log(f"[sample] uq identity unverified: why={d.get('why')} "
                                f"prefixCandidates={d.get('prefixCandidates')} (no prefix-only binding)")
                foreign = self._url_frame(binding, d.get("url"), prompt_fp)
                if foreign is not None:
                    return foreign
                return None
            if d.get("matchKind") not in ("full", "anchor-full", "full-stripped",
                                 "full-compact", "anchor-bounds"):
                adapter.log(f"[sample] uq match fallback kind={d.get('matchKind')} idx={d.get('ourUqIdx')}")
            foreign = self._url_frame(binding, d.get("url"), prompt_fp)
            if foreign is not None:
                return foreign
  # FAIL-CLOSED association: only
  # FULL-text evidence (anchor-full / full) proves this turn's binding.
  # The anchor tier (send-time index + prefix + length, truncated
  # display) is a WEAK match: the frame is still reported for cursor /
  # diagnostics, but association="unverified" makes collect_reply reset
  # stability and never accept it — wait for re-identification, and if
  # the association cannot be re-established, end incomplete. A
  # historical/non-empty reply is NEVER used to fill this turn.
            association = "verified" if d.get("matchKind") in (
                "anchor-full", "full", "full-stripped",
                "full-compact", "anchor-bounds") else "unverified"
            bound_panel_idx = d.get("boundPanelIdx", -1)
            reply_id = f"gemi-reply@panel#{bound_panel_idx}@u={binding.user_message_id}@fp={prompt_fp}"
            raw_text = d.get("rawText", "")
  # frame.text is the EXTRACTED text: raw textContent concatenates
  # MathML render + TeX source + fallback spans (triple-form text),
  # which is unreadable. raw_html keeps the original for audit;
  # collect_reply's signature uses the extracted text consistently.
            cleaned_html = _clean_gemini_panel_html(d.get("html", ""))
            extraction = extract_reply(cleaned_html)
            text = extraction.text
            status = "generating"
            evidence = None
            content_preserved = False
            if bool(d.get("stopPresent")):
                adapter._stop_seen_present = True
            elif raw_text and adapter._stop_seen_present:
  # stop button seen present then absent with a non-empty reply = done.
                status = "completed"
                evidence = completion_proof(
                    reply_id, "stop_button_seen_present_then_absent_with_nonempty_reply",
                    observed_pre_terminal=True)
                content_preserved = extraction.content_preserved
            elif raw_text:
  # Fast reply that completed before any sample saw the stop button:
  # mark completed with observed_pre_terminal=False (weaker audit
  # evidence — generation start was not observed). History cannot slip
  # in as this turn's reply: the probe binds ONLY a panel positioned
  # AFTER this turn's user-query (topological causality), collect_reply
  # still requires stable_samples>=2 identical stable samples, and a
  # native panel key frozen in binding.prior_assistant_keys is rejected
  # as history. (frame.parent_user_id equality is tautological here —
  # bound_frame stamps it from this same binding — and prior_reply_ids
  # are "gemi-panel#i@pre" ids that never collide with gemi-reply ids,
  # so neither of those collect_reply checks is Gemini's operative
  # anti-history gate.)
                adapter._first_sample_already_terminal = True
                status = "completed"
                evidence = completion_proof(
                    reply_id, "nonempty_reply_with_no_stop_button_observed",
                    observed_pre_terminal=False)
                content_preserved = extraction.content_preserved
  # Assistant identity: native key attribute when the DOM exposes one;
  # otherwise the turn-scoped derived substitute (stable within this
  # turn, anchored to the accepted user message — never a DOM index).
            assistant_key = d.get("panelKey") or turn_scoped_key("gemi", binding.user_message_id)
            return bound_frame(binding, reply_id, text=text, raw_html=d.get("html", ""),
                               status=status, evidence=evidence,
                               content_preserved=content_preserved,
                               assistant_key=assistant_key, association=association)
        return sample

    def _url_frame(self, binding: Binding, cur_url, prompt_fp: str) -> ReplyFrame | None:
        """Gemini URL policy. The ONLY change accepted as one-time stabilization
        is /app -> /app/<same-base>. A switch to a different conversation (or a
        second change after stabilization) returns a non-terminal foreign frame:
        the binding keeps its original conversation_id (never silently rebind),
        so collect_reply resets stability and ends 'incomplete' rather than
        accepting a foreign reply. Returns None when sampling may continue."""
        if not cur_url or cur_url == binding.conversation_id:
            return None
        base = binding.conversation_id.rstrip('/')
        is_stabilization = (base.endswith('/app') and cur_url.startswith(base + '/')) \
            or (not base.endswith('/app') and cur_url == base)
        if not is_stabilization:
            self.log(f"[sample] real conversation switch detected: {binding.conversation_id} -> {cur_url} (returning non-terminal frame)")
            return foreign_frame(binding, f"gemi-reply@panel#-1@fp={prompt_fp}")
        if not self._url_stabilized:
            self._url_stabilized = True
            self._stabilized_url = cur_url
            self.log(f"[sample] URL stabilized: {binding.conversation_id} -> {cur_url}")
            return None
        if cur_url != self._stabilized_url:
            self.log(f"[sample] second URL change after stabilization: returning non-terminal frame")
            return foreign_frame(binding, f"gemi-reply@panel#-1@fp={prompt_fp}")
        return None


def _clean_gemini_panel_html(html: str) -> str:
    """Strip Gemini UI chrome from a reply panel HTML for extraction.

    Remove ONLY UI chrome: <button> subtrees (copy/regenerate/share) and svgs
    whose class TOKENS mark them as icon/toolbar/menu/action chrome. Content
    svgs (charts/diagrams, e.g. class 'interaction-plot') and .katex math must
    stay — deleting them would make extract_reply report content_preserved=False
    even though the content is present in the raw HTML. Everything else
    (paragraphs, code, tables, math, content diagrams) is preserved for
    extract_reply to handle.
    """
    out = re.sub(r'<button\b[^>]*>.*?</button>', '', html, flags=re.DOTALL)

    def _is_chrome_svg(match):
        svg = match.group(0)
        cls_match = re.search(r'<svg\b[^>]*\bclass\s*=\s*"([^"]*)"', svg)
        cls = (cls_match.group(1) if cls_match else '').lower()
  # Whole-token match, not substrings: a content svg whose class merely
  # contains a chrome hint (e.g. 'interaction-plot' ~ 'action') must survive.
        tokens = set(cls.replace(',', ' ').split())
        chrome_tokens = {'icon', 'button', 'toolbar', 'menu', 'action',
                         'icon-button', 'copy-button', 'menu-icon',
                         'toolbar-icon', 'action-icon'}
        return '' if tokens & chrome_tokens else svg

    return re.sub(r'<svg\b[^>]*>.*?</svg>', _is_chrome_svg, out, flags=re.DOTALL)
