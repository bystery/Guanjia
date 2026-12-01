    const $ = selector => document.querySelector(selector);
    const names = Object.create(null);
    const backend = $("#backend");
    const model = $("#model");
    const status = $("#status");
    const modelStatus = $("#model-status");
    const refresh = $("#refresh");
    const executorAccess = $("#executor-access");
    const modelOrder = $("#model-order");
    const accountStatus = $("#account-status");
    const quotaAccount = $("#quota-account");
    const accountDialog = $("#account-dialog");
    const filterBar = $("#filter-bar");
    const host = $("#host");
    const accountList = $("#account-list");
    const nickname = $("#account-nickname");
    const note = $("#account-note");
    const saveAccount = $("#save-account");
    const loginControls = $("#login-controls");
    const loginNickname = $("#login-nickname");
    const addAccount = $("#add-account");
    const loginUrl = $("#login-url");
    const loginLinkActions = $("#login-link-actions");
    const copyLoginUrl = $("#copy-login-url");
    const loginLinkText = $("#login-link-text");
    const checkLogin = $("#check-login");
    const retryLoginSave = $("#retry-login-save");
    const loginExpiry = $("#login-expiry");
    const cancelLogin = $("#cancel-login");
    const loginStatus = $("#login-status");
    const connectAccount = $("#connect-account");
    const loginDialog = $("#login-dialog");
    const loginTitle = $("#login-title");
    const loginProvider = $("#login-provider");
    const closeLogin = $("#close-login");
    const removeAccount = $("#remove-account");
    const modelPolicy = $("#model-policy");
    const isLocal = location.protocol === "http:" && location.hostname === "127.0.0.1";
    const reopenHint = "请从当前会话或 MCP 面板重新打开「管家设置」。";

    window.__GUANJIA_PANEL_KEY__ = "__GUANJIA_PANEL_KEY__";
    const localKey = isLocal ? window.__GUANJIA_PANEL_KEY__ : "";
    const pending = new Map();
    let nextId = 0, generation = 0;
    let rows = [], selection = {}, settings = {}, currentPolicy = null;
    let chosenModels = [], modelOptions = new Map();
    let pendingSave = null, saveTimer = null, saveChain = Promise.resolve();
    let accountRows = [], loginJob = null, initialized = false, curFilter = "all";
    let accountBusy = false, rowFocus = null, accountEditorFocus = null;
    const refreshing = new Set();

    // 队列状态：snapshot() 是唯一事实源
    let queueSnap = null;
    let queueMax = null;                 // 全局并发 MAX（默认 10）
    let queueScaffolds = {};             // {backend: {maxAccountInFlight}}
    let queueAccounts = new Map();       // `${backend}/${account}` -> 账号行
    let queueConfigSeq = 0, queueWriteBusy = false;
    let readinessRows = [], executorRows = [], accessState = {allowed: null};
    const STATUS_LABEL = {active: "正常", exhausted: "用完", cooling: "限流", invalid: "需登录", disabled: "停用", unverified: "待核实"};

    function esc(value) {
      return String(value ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
    }
    function showToast(message, type = "success") {
      const el = document.createElement("div");
      el.className = `toast toast-${type}`;
      el.innerHTML = `<div class="toast-icon"><svg viewBox="0 0 24 24">${type === "error" ? '<path d="m6 6 12 12M6 18 18 6"/>' : '<path d="m4 12 5 5L20 6"/>'}</svg></div><div class="toast-body">${esc(message)}</div>`;
      $("#toast-container").append(el);
      setTimeout(() => { el.classList.add("out"); setTimeout(() => el.remove(), 220); }, type === "error" ? 6000 : 3000);
    }
    function openDialog(dialog) { if (!dialog.open) dialog.showModal(); }
    document.querySelectorAll("[data-close]").forEach(button => button.addEventListener("click", () => document.getElementById(button.dataset.close).close()));
    document.querySelectorAll("dialog").forEach(dialog => dialog.addEventListener("click", event => {
      const rect = dialog.getBoundingClientRect();
      if (event.target === dialog && (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom)) dialog.close();
    }));
    function setPage(page) {
      $("#model-add-list").hidden = true;
      const dialog = $("#model-dialog");
      if (page === "models") { if (!dialog.open) dialog.showModal(); }
      else if (dialog.open) dialog.close();
      renderSidebar();
    }
    function notify(method, params = {}) { window.parent.postMessage({ jsonrpc: "2.0", method, params }, "*"); }
    function request(method, params, timeout = 25000) {
      const id = ++nextId;
      return new Promise((resolve, reject) => {
        const timer = setTimeout(() => { pending.delete(id); reject(new Error("宿主响应超时")); }, timeout);
        pending.set(id, message => { clearTimeout(timer); if (message.error) reject(new Error(message.error.message || "宿主请求失败")); else resolve(message.result); });
        window.parent.postMessage({ jsonrpc: "2.0", id, method, params }, "*");
      });
    }
    function payload(result) {
      if (result?.structuredContent) return result.structuredContent;
      return JSON.parse(result?.content?.find(block => block.type === "text")?.text || "{}");
    }
    let embeddedKey = "";
    async function call(action, name, args = {}) {
      if (isLocal) {
        if (!localKey) throw new Error("面板链接不完整。" + reopenHint);
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), action === "models" ? 45000 : (action === "init" || action === "login") ? 8000 : 25000);
        try {
          const response = await fetch("/api", {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-Guanjia-Key": localKey },
            body: JSON.stringify({ action, args }), signal: controller.signal,
          }).catch(() => { throw new Error("无法连接本机管家。" + reopenHint); });
          const data = await response.json();
          if (!response.ok) throw new Error(data.detail || data.error || "面板请求失败");
          return data;
        } finally { clearTimeout(timer); }
      }
      const result = await request("tools/call", name && !(embeddedKey && action === "settings")
        ? { name, arguments: args }
        : { name: "guanjia_picker_action", arguments: { key: embeddedKey, action, args } },
        action === "models" ? 45000 : args.operation === "copy-link" ? 8000 : undefined);
      const data = payload(result);
      if (result.isError) throw new Error(data.detail || data.error || "面板请求失败");
      return data;
    }

    function captureSaveSnapshot() {
      return { backend: backend.value, allowedModels: [...chosenModels],
        modelOptions: Object.fromEntries(chosenModels.filter(id => modelOptions.has(id)).map(id => [id, { ...modelOptions.get(id) }])),
        access: executorAccess.value };
    }
    function markSaveState(kind, message) {
      const el = $("#save-state"); if (!el) return;
      el.hidden = false;
      el.textContent = kind === "saving" ? "保存中…" : kind === "saved" ? "已保存" : kind === "pending" ? "待保存" : (message || "保存失败");
      el.classList.toggle("error", kind === "error");
    }
    function scheduleAutoSave() {
      pendingSave = captureSaveSnapshot();
      clearTimeout(saveTimer);
      saveTimer = setTimeout(() => void flushModelSave(), 280);
      markSaveState("pending");
    }
    function flushModelSave() {
      clearTimeout(saveTimer); saveTimer = null;
      saveChain = saveChain.then(async () => {
        const snapshot = pendingSave;
        if (!snapshot || !snapshot.backend) return;
        pendingSave = null;
        markSaveState("saving");
        try {
          const result = await call("settings", "guanjia_executor_settings", {
            backend: snapshot.backend,
            ...(snapshot.allowedModels.length ? { rankedModels: true, allowedModels: snapshot.allowedModels, modelOptions: snapshot.modelOptions } : {}),
            ...(snapshot.access ? { access: snapshot.access } : {}) });
          if (snapshot.backend === backend.value) {
            settings = result.settings || settings;
            currentPolicy = result;
            renderModelOrder();
            markSaveState("saved");
          }
        } catch (error) {
          if (!pendingSave) pendingSave = snapshot;
          markSaveState("error", error.message);
          showToast((error.message || "自动保存失败") + "，更改已保留", "error");
        }
      });
      return saveChain;
    }

    const catalogCapabilities = new Map();
    const effortLabels = { disabled: "关闭", enabled: "开启", minimal: "最小", low: "低", medium: "中", high: "高", xhigh: "极高", max: "最大" };

    async function show(result) {
      if (initialized) return;
      if (!Array.isArray(result?.backends)) throw new Error("未收到管家配置。" + reopenHint);
      initialized = true;
      selection = result.selection || {};
      for (const row of result.executors || []) names[row.id] = row.label || row.id;
      host.textContent = names[result.host] || result.host || "本机";
      host.title = "当前宿主";
      if (!isLocal) embeddedKey = result.panelKey || "";
      backend.replaceChildren();
      for (const value of result.backends) backend.add(new Option(names[value] || value, value));
      if (isLocal || embeddedKey) {
        try { loginJob = (await call("login", "", { operation: "active" })).job; }
        catch (error) { status.textContent = error.message; }
      }
      backend.disabled = false;
      backend.value = loginJob?.backend || selection.backend || (result.backends.includes(result.host) ? result.host : "")
        || result.executors?.find(row => row.installed)?.id || result.backends[0] || "";
      showExecutors(result);
      for (const entry of result.readiness || []) if (entry.state === "ready") probed.add(entry.id);
      renderReadiness(result.readiness || []);
      setPage("accounts");
      renderSidebar();
      if (result.queue && Number.isFinite(Number(result.queue.maxConcurrency))) {
        queueMax = result.queue.maxConcurrency;
        paintQueue();
      } else if (result.queueUnavailable && !status.textContent) {
        status.textContent = result.queueUnavailable;
      }
      void refreshQueue();
      if (loginJob) {
        loginControls.hidden = false;
        loginTitle.textContent = names[loginJob.backend] || loginJob.backend;
        loginDialog.showModal();
        await showLogin(loginJob);
      }
      if (backend.value && !currentPolicy) await loadModels();
    }
    function showExecutors(result) {
      for (const product of result.executors || []) {
        names[product.id] = product.label || product.id;
        catalogCapabilities.set(product.id, product.catalogCapabilities || {});
      }
      executorRows = result.executors || [];
      accessState = { allowed: Array.isArray(result.sessionAllowed) ? result.sessionAllowed : null };
    }
    function renderReadiness(entries) { if (Array.isArray(entries)) readinessRows = entries; renderSidebar(); }
    function diagnosticText(row) {
      const reasons = {
        credential_missing: "缺少登录凭据", identity_mismatch: "账号身份不符", authentication: "登录状态未核实",
        credential_expired: "登录已过期", credential_refresh_failed: "凭据续期失败", install: "找不到程序",
        cli: "CLI 执行失败", cli_option: "CLI 参数不兼容", codec: "认证格式不兼容", timeout: "读取超时",
        network: "连接失败", response_format: "返回格式不兼容", empty: "未返回模型", version_unknown: "无法读取产品版本",
      };
      const message = row?.httpStatus ? `HTTP ${row.httpStatus}` : reasons[row?.reason];
      return [message, row?.exitCode ? `退出码 ${row.exitCode}` : "", typeof row?.proxy === "boolean" ? (row.proxy ? "已用代理" : "未用代理") : ""].filter(Boolean).join(" · ");
    }
    function pickAntigravityCell(rows) {
      if (!rows?.length) return null;
      const usable = rows.filter(row => row.notApplicable !== true);
      const numeric = usable.filter(row => row.remainingPercent != null && Number.isFinite(Number(row.remainingPercent)));
      if (numeric.length) return numeric.reduce((l, r) => Number(l.remainingPercent) <= Number(r.remainingPercent) ? l : r);
      return usable.length ? null : { notApplicable: true };
    }
    function antigravityCellText(cell) { return !cell ? "未返回" : cell.notApplicable === true ? "不适用" : `${Number(cell.remainingPercent)}%`; }
    function antigravityCellReset(cell) { return cell && cell.notApplicable !== true && cell.nextResetAt ? ` · 重置 ${new Date(cell.nextResetAt).toLocaleString()}` : ""; }
    function antigravityGroupSegments(limits) {
      const groups = new Map();
      for (const limit of limits) {
        if (!limit.group) continue;
        const name = limit.label || limit.group;
        const group = groups.get(name) || { name, cells: {} };
        groups.set(name, group);
        if (limit.period === "5h" || limit.period === "weekly") (group.cells[limit.period] ||= []).push(limit);
      }
      return [...groups.values()].map(group => ({ name: group.name, fiveHour: pickAntigravityCell(group.cells["5h"]), weekly: pickAntigravityCell(group.cells.weekly) }));
    }
    function antigravityFamilyText(limits) {
      const groups = new Map();
      for (const limit of limits) {
        const family = /claude|gpt/i.test(limit.label) ? "Claude/GPT" : "Gemini";
        const group = groups.get(family) || { legacy: null, fiveHour: null, weekly: null };
        if (limit.period === "5h" || limit.period === "weekly") group[limit.period === "5h" ? "fiveHour" : "weekly"] = limit;
        else { const value = Number(limit.remainingPercent); if (Number.isFinite(value)) group.legacy = Math.min(group.legacy ?? 100, value); }
        groups.set(family, group);
      }
      return [...groups].map(([name, group]) => group.fiveHour || group.weekly
        ? `${name} · 5 小时 ${antigravityCellText(group.fiveHour)} · 本周 ${antigravityCellText(group.weekly)}`
        : group.legacy == null ? "" : `${name} ${group.legacy}%`).filter(Boolean).join(" · ");
    }
    function quotaText(quota) {
      const messages = { identity_unknown: "账号身份未核实", authenticated: "登录已核实，余额未知", unsupported: "此配置未接入余额查询", no_plan: "无 Coding Plan 套餐", authentication_required: "登录已失效", validation_required: "需验证账号", banned: "账号已被封禁", unknown: "余额未知" };
      if (!quota) return "余额尚未查询";
      const stamp = quota.observedAt || quota.checkedAt;
      const time = stamp ? ` · ${new Date(stamp).toLocaleString()}` : "";
      if (quota.status !== "observed") return [messages[quota.status] || messages.unknown, diagnosticText(quota)].filter(Boolean).join(" · ") + time;
      if (quota.plans?.length || quota.planBuckets?.length) {
        return [...(quota.plans || []).map(plan => plan.kind === "daily_card" ? "每日卡" : plan.name),
          ...(quota.planBuckets || []).filter(bucket => bucket.remaining != null).map(bucket => `${bucket.remaining.toLocaleString()} ${bucket.unit}`)].join(" · ") + time;
      }
      if (quota.limits?.length) {
        if (backend.value === "antigravity") {
          const grouped = antigravityGroupSegments(quota.limits);
          if (grouped.length) {
            const loose = antigravityFamilyText(quota.limits.filter(limit => !limit.group));
            return [...grouped.map(group => `${group.name} · 5 小时 ${antigravityCellText(group.fiveHour)}${antigravityCellReset(group.fiveHour)} · 本周 ${antigravityCellText(group.weekly)}${antigravityCellReset(group.weekly)}`), loose].filter(Boolean).join(" · ") + time;
          }
          return quota.limits.map(limit => {
            const period = limit.period === "5h" ? "5 小时" : limit.period === "weekly" ? "本周" : "";
            const value = limit.notApplicable === true ? "不适用" : Number.isFinite(Number(limit.remainingPercent)) ? `${Number(limit.remainingPercent)}%` : "未返回";
            const reset = limit.nextResetAt ? ` · 重置 ${new Date(limit.nextResetAt).toLocaleString()}` : "";
            return `${limit.label}${period ? " · " + period : ""} ${value}${reset}`;
          }).join(" · ") + time;
        }
        return quota.limits.map(limit => `${limit.label} ${limit.remainingPercent}%`).join(" · ") + time;
      }
      if (quota.creditBuckets?.length) return quota.creditBuckets.map(bucket => `${bucket.label} ${bucket.remainingCredits} 积分`).join(" · ") + time;
      const amount = quota.remainingCredits != null ? `${quota.remainingCredits} 积分` : quota.remainingQuota != null ? `${quota.remainingQuota} 剩余额度` : "余额未知";
      const exhausted = quota.exhausted === true ? " · 上游标记额度耗尽" : quota.remainingQuota === 0 && quota.exhausted === false ? " · 上游未标记额度耗尽" : "";
      return amount + exhausted + time + (quota.nextResetAt ? ` · 重置 ${new Date(quota.nextResetAt).toLocaleString()}` : "");
    }
    function chosenAccount() { return accountRows.find(account => account.account === quotaAccount.value); }
    function showAccountEditor() {
      const account = chosenAccount();
      $("#account-editor").hidden = !(isLocal || embeddedKey) || !account;
      saveAccount.hidden = $("#account-editor").hidden;
      removeAccount.hidden = $("#account-editor").hidden || account?.enabled !== false;
      removeAccount.textContent = "移出账号池";
      nickname.value = account?.nickname || "";
      note.value = account?.note || "";
    }
    function offerRate(offer) {
      const now = new Date();
      const clockMinutes = value => { const m = /^(\d{1,2}):(\d{2})$/.exec(value); return m && Number(m[1]) < 24 && Number(m[2]) < 60 ? Number(m[1]) * 60 + Number(m[2]) : NaN; };
      const active = (offer.promotions || []).filter(promo => {
        if (!Number.isFinite(promo.discount?.multiplier)) return false;
        const { validFrom, validUntil, daily, timezone } = promo.schedule || {};
        if (validFrom && !(now >= new Date(validFrom))) return false;
        if (validUntil && !(now < new Date(validUntil))) return false;
        if (!daily) return true;
        try {
          const local = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZone: timezone }).format(now);
          const minute = clockMinutes(local);
          return daily.some(window => { const s = clockMinutes(window.start), e = clockMinutes(window.end); return s > e ? minute >= s || minute < e : minute >= s && minute < e; });
        } catch { return false; }
      }).sort((a, b) => (b.priority || 0) - (a.priority || 0));
      return active[0]?.discount.multiplier ?? offer.creditMultiplier;
    }
    function modelLabel(row) {
      const rates = [...new Set((row.offers || []).map(offerRate).filter(rate => typeof rate === "number" && Number.isFinite(rate)))].sort((a, b) => a - b);
      const rate = rates.length > 1 ? `${rates[0]}–${rates.at(-1)}×` : rates.length ? `${rates[0]}×` : "倍率未知";
      return `${row.name || row.id} · ${rate}`;
    }

    let inlineModelId = null;
    function fillInlineSelects(id, row, effSel, winSel) {
      const efforts = row?.efforts || [];
      effSel.replaceChildren(new Option(efforts.length ? "产品默认" : "由产品管理", ""), ...efforts.map(level => new Option(effortLabels[level] || level, level)));
      effSel.disabled = !efforts.length;
      effSel.value = efforts.includes(modelOptions.get(id)?.effort) ? modelOptions.get(id).effort : "";
      const count = row?.contextWindow || row?.inputTokenLimit;
      const formatted = count ? (Array.isArray(count) ? count : [count]).map(v => v.toLocaleString()).join(" / ") : "";
      const windows = row?.contextWindows || [];
      winSel.disabled = !windows.length;
      winSel.replaceChildren(new Option(windows.length ? (formatted ? "产品默认 · " + formatted : "产品默认") : "由产品管理", ""),
        ...windows.map(size => new Option(size.toLocaleString() + " tokens", String(size))));
      winSel.value = windows.includes(modelOptions.get(id)?.contextWindow) ? String(modelOptions.get(id).contextWindow) : "";
    }
    function buildInlineEditor(id, row) {
      const holder = document.createElement("div");
      holder.className = "inline-opts"; holder.dataset.id = id;
      const container = document.createElement("div"); container.className = "inline-fields";
      const effLabel = document.createElement("label"); effLabel.textContent = "思考档";
      const eff = document.createElement("select"); eff.className = "input"; eff.id = "b-inline-effort";
      const winLabel = document.createElement("label"); winLabel.textContent = "上下文";
      const win = document.createElement("select"); win.className = "input"; win.id = "b-inline-window";
      fillInlineSelects(id, row, eff, win);
      container.append(effLabel, eff, winLabel, win); holder.append(container);
      const saveInline = () => {
        const options = { ...(eff.value ? { effort: eff.value } : {}), ...(win.value ? { contextWindow: Number(win.value) } : {}) };
        if (Object.keys(options).length) modelOptions.set(id, options); else modelOptions.delete(id);
        scheduleAutoSave(); renderModelOrder();
      };
      eff.addEventListener("change", saveInline); win.addEventListener("change", saveInline);
      return holder;
    }
    function renderModelOrder() {
      const byId = new Map(rows.map(row => [row.id, row]));
      model.replaceChildren(new Option("添加模型", ""));
      for (const row of rows) if (!chosenModels.includes(row.id)) model.add(new Option(modelLabel(row), row.id));
      model.disabled = model.options.length < 2;
      const list = $("#model-add-list");
      list.replaceChildren(...[...model.options].filter(opt => opt.value).map(opt => {
        const button = document.createElement("button"); button.type = "button"; button.textContent = opt.textContent; button.dataset.modelId = opt.value; return button;
      }));
      modelOrder.replaceChildren();
      chosenModels.forEach((id, index) => {
        const row = byId.get(id);
        const line = document.createElement("li");
        const label = document.createElement("span"); label.className = "mo-label";
        const effort = effortLabels[modelOptions.get(id)?.effort];
        const windowSize = modelOptions.get(id)?.contextWindow;
        label.textContent = `${index + 1}. ${row ? (row.name || row.id) + (row.selectable === false ? " · 暂不可派工" : "") : id + " · 未发现"}${effort ? " · " + effort : ""}${windowSize ? " · " + Number(windowSize).toLocaleString() : ""}`;
        line.append(label);
        for (const [action, symbol, title, disabled] of [
          ["up", "↑", "上移", index === 0], ["down", "↓", "下移", index === chosenModels.length - 1],
          ["settings", "⚙", "设置", !row || row.selectable === false], ["remove", "×", "移除", false]]) {
          const button = document.createElement("button");
          button.type = "button"; button.textContent = symbol; button.title = title;
          button.setAttribute("aria-label", title + " " + (row?.name || id));
          button.dataset.action = action; button.dataset.index = index; button.disabled = disabled;
          line.append(button);
        }
        if (id === inlineModelId) line.append(buildInlineEditor(id, row));
        modelOrder.append(line);
      });
    }
    function showModelSettings(preferences = settings) {
      if (pendingSave && pendingSave.backend === backend.value) return;
      const modes = currentPolicy?.permissionOptions || [];
      executorAccess.closest(".settings-row").hidden = !modes.length;
      executorAccess.replaceChildren(...modes.map(mode => new Option(mode.label, mode.id)));
      executorAccess.value = preferences.access || "full";
      const isGlobalDefault = selection.backend === backend.value;
      const first = preferences.orderedModels ? preferences.defaultModel : isGlobalDefault ? selection.model : preferences.defaultModel;
      const allowed = preferences.allowedModels;
      const initial = first && (!Array.isArray(allowed) || allowed.includes(first)) ? [first] : [];
      chosenModels = [...new Set([...initial, ...(allowed || [])])];
      modelOptions = new Map(Object.entries(preferences.modelOptions || {}));
      renderModelOrder();
    }

    // ---- 统一步进胶囊：全局 MAX 与单号并发共用同一套读写/校验行为 ----
    function readStepper(rootId) { return Number(document.querySelector(`#${rootId} .step-input`).value); }
    function writeStepper(rootId, value) { document.querySelector(`#${rootId} .step-input`).value = value; }
    function clampStep(value, fallback) {
      const n = Number(value);
      return Number.isFinite(n) && Number.isInteger(n) && n >= 1 ? n : fallback;
    }
    function bindStepper(rootId, defaultValue, onCommit) {
      const root = document.querySelector(`#${rootId}`);
      root.querySelectorAll(".step-btn").forEach(button => button.addEventListener("click", () => {
        const current = clampStep(readStepper(rootId), defaultValue);
        const next = clampStep(current + Number(button.dataset.step), 1);
        writeStepper(rootId, next);
        onCommit(next);
      }));
      root.querySelector(".step-input").addEventListener("change", () => {
        const next = clampStep(readStepper(rootId), defaultValue);
        writeStepper(rootId, next);
        onCommit(next);
      });
    }
    function paintQueue() {
      const globals = $("#global-max-wrap");
      globals.hidden = queueMax == null;
      if (queueMax != null) writeStepper("global-max", queueMax);
      const scaffold = queueScaffolds[backend.value] || {};
      const isBrowserExecutor = executorRows.find(row => row.id === backend.value)?.replyOnlyExecutor === true;
      const wrap = $("#scaffold-max-wrap");
      wrap.hidden = queueMax == null || isBrowserExecutor;
      if (document.activeElement !== $("#scaffold-max .step-input")) {
        writeStepper("scaffold-max", clampStep(scaffold.maxAccountInFlight, 2));
      }
      const stats = $("#pool-stats");
      const active = Number(queueSnap?.activeSlots) || 0;
      const idle = Number(queueSnap?.idleSlots) || 0;
      const queued = Number(queueSnap?.queuedTasks) || 0;
      stats.hidden = queueSnap == null;
      stats.innerHTML = queueSnap == null ? "" :
        `在飞 <b class="num">${active}</b> · 空闲 <b class="num">${idle}</b> · 排队 <b class="num">${queued}</b>`;
    }
    function setQueueDisabled(disabled) {
      for (const id of ["global-max", "scaffold-max"]) {
        const root = document.querySelector(`#${id}`);
        if (!root) continue;
        root.querySelectorAll("button, input").forEach(el => { el.disabled = disabled; });
      }
    }
    function adoptConfig(snap) {
      const config = snap?.config && typeof snap.config === "object" ? snap.config : snap;
      if (!config || typeof config !== "object") return;
      if (Number.isInteger(config.maxConcurrency) && config.maxConcurrency >= 1) queueMax = config.maxConcurrency;
      if (config.scaffolds && typeof config.scaffolds === "object") queueScaffolds = config.scaffolds;
    }
    async function saveMax(value) {
      if (!Number.isInteger(value) || value < 1) { showToast("全局并发必须是 ≥1 的整数", "error"); paintQueue(); return; }
      const seq = ++queueConfigSeq;
      queueWriteBusy = true; setQueueDisabled(true);
      try {
        const result = await call("queue-set-config", "", { patch: { maxConcurrency: value } });
        if (seq === queueConfigSeq) adoptConfig(result);
        showToast("全局并发已保存");
      } catch (error) { showToast(error.message, "error"); }
      finally { queueWriteBusy = false; setQueueDisabled(false); paintQueue(); }
    }
    async function saveScaffold(value) {
      const product = backend.value;
      if (!product) return;
      if (!Number.isInteger(value) || value < 1) { showToast("单号并发必须是 ≥1 的整数", "error"); paintQueue(); return; }
      const seq = ++queueConfigSeq;
      queueWriteBusy = true; setQueueDisabled(true);
      try {
        const result = await call("queue-set-config", "", { patch: { scaffolds: { [product]: { maxAccountInFlight: value } } } });
        if (seq === queueConfigSeq) { adoptConfig(result); renderAccounts(); }
        showToast("单号并发已保存");
      } catch (error) { showToast(error.message, "error"); }
      finally { queueWriteBusy = false; setQueueDisabled(false); paintQueue(); }
    }
    bindStepper("global-max", 10, saveMax);
    bindStepper("scaffold-max", 2, saveScaffold);

    function accountState(account) {
      if (account.enabled === false) return "disabled";
      if (account.loginStatus === "authentication_required" ||
          ["validation_required", "banned"].includes(account.quota?.status)) return "invalid";
      if (account.rateLimitedUntil && Date.parse(account.rateLimitedUntil) > Date.now()) return "cooling";
      if (account.quota?.exhausted === true || (account.exhaustedUntil && Date.parse(account.exhaustedUntil) > Date.now())) return "exhausted";
      return ["observed", "previously_used", "browser_confirmed"].includes(account.loginStatus) ? "active" : "unverified";
    }
    function accountName(account) { return account.account === "default" && account.nickname === "default" ? "本机登录" : account.nickname || account.account; }
    function compactQuota(quota) {
      if (backend.value === "gemini_web") return "Gemini 额度暂无可靠数据";
      if (quota?.status === "validation_required") return "需验证账号";
      if (quota?.status === "banned") return "账号已被封禁";
      if (!quota || quota.status !== "observed") return quota?.status === "authentication_required" ? "需登录" : "额度未查询";
      if (quota.remainingCredits != null) return `${quota.remainingCredits} 积分`;
      if (quota.remainingQuota != null) return `${quota.remainingQuota} 额度`;
      if (quota.planBuckets?.length) return quota.planBuckets.filter(x => x.remaining != null).slice(0, 2).map(x => `${x.label || "Coding Plan"} ${x.remaining} ${x.unit || ""}`).join(" · ") || "额度未知";
      if (quota.creditBuckets?.length) return quota.creditBuckets.slice(0, 2).map(x => `${x.label} ${x.remainingCredits} 积分`).join(" · ");
      if (quota.limits?.length) {
        if (backend.value === "antigravity") {
          const grouped = antigravityGroupSegments(quota.limits);
          if (grouped.length) return [...grouped.map(group => `${group.name} · 5 小时 ${antigravityCellText(group.fiveHour)} · 本周 ${antigravityCellText(group.weekly)}`), antigravityFamilyText(quota.limits.filter(x => !x.group))].filter(Boolean).join(" · ") || "额度未知";
        }
        const selected = chosenModels.length ? chosenModels : settings.allowedModels || [];
        const filtered = quota.limits.filter(x => !/^chat_\d+$/i.test(x.label));
        if (!filtered.length) return "额度未匹配当前模型";
        return filtered.slice(0, 2).map(x => `${x.label} ${x.remainingPercent}%`).join(" · ");
      }
      return "额度未知";
    }
    function fmtClock(seconds) { const total = Math.max(0, Math.floor(Number(seconds) || 0)); return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`; }
    function fmtHm(seconds) { const total = Math.max(0, Math.floor(Number(seconds) || 0)); return `${String(Math.floor(total / 3600)).padStart(2, "0")}:${String(Math.floor(total % 3600 / 60)).padStart(2, "0")}`; }
    function queueBadge(row, account) {
      const disabled = account?.enabled === false || (row && (row.status === "DISABLED" || row.enabled === false));
      if (disabled) return { label: "已停用", tone: "off" };
      if (!row) return null;
      const status = row.status || "ACTIVE";
      const remainS = () => Math.max(0, Math.round((Number(row.untilMs) - Date.now()) / 1000));
      if (status === "SKIPPED_12H") {
        const reason = row.reason || "失败冷却";
        return { label: `跳过中（剩余 ${fmtHm(remainS())} · ${reason}）`, tone: "warn", clear: true, kind: "skip", reason, untilMs: row.untilMs };
      }
      if (status === "BUSY_PAUSE") {
        return { label: `短暂冷却 ${fmtClock(remainS())}`, tone: "warn", clear: true, kind: "breath", untilMs: row.untilMs };
      }
      const slots = [queueScaffolds[row.backend]?.maxAccountInFlight, row.maxAccountInFlight, queueScaffolds[backend.value]?.maxAccountInFlight]
        .find(value => Number.isInteger(Number(value)) && Number(value) >= 1);
      const x = Number(slots) || 2;
      const n = Math.max(0, Number(row.inFlight) || 0);
      return { label: `队列中 ×${x} · 在飞 ${n}/${x}`, tone: "ok", clear: false };
    }
    function rowHtml(account) {
      const name = accountName(account), state = accountState(account);
      const row = queueAccounts.get(`${backend.value}/${account.account}`) || null;
      const badge = queueBadge(row, account);
      const tone = badge ? badge.tone : (state === "active" ? "ok" : state === "invalid" ? "bad" : "off");
      const stateLabel = STATUS_LABEL[state] || "待核实";
      const skipMap = row?.modelSkippedUntil && typeof row.modelSkippedUntil === "object" ? row.modelSkippedUntil : {};
      const validationUrl = account.quota?.validationUrl;
      const verification = /^https:\/\//i.test(validationUrl || "")
        ? ` <a href="${esc(validationUrl)}" target="_blank" rel="noopener noreferrer">打开验证页</a>` : "";
      const skipLines = Object.entries(skipMap)
        .filter(([, epochS]) => Number(epochS) * 1000 > Date.now())
        .map(([modelId, epochS]) => `跳过模型：${esc(modelId)}（剩余 ${fmtClock(Math.max(0, Math.round((Number(epochS) * 1000 - Date.now()) / 1000)))}）`)
        .join("；");
      return `<div class="acct" data-id="${esc(account.account)}">
        <div class="acct-head">
          <div class="acct-identity">
            <div class="acct-name"><span class="name">${esc(name)}</span><i class="dot ${tone === "ok" ? "ready" : tone === "bad" ? "error" : ""}" title="${esc(stateLabel)}"></i>${badge ? `<span class="pill pill-${badge.tone}" title="${esc(badge.label)}"${badge.untilMs ? ` data-until="${badge.untilMs}" data-reason="${esc(badge.reason || "")}" data-kind="${badge.kind || ""}"` : ""}>${esc(badge.label)}</span>` : ""}</div>
            <div class="acct-quota">${esc(compactQuota(account.quota))}${verification}</div>
            ${skipLines ? `<div class="acct-sub"><span class="skip-note">${skipLines}</span></div>` : ""}
          </div>
          <div class="acct-actions">
            <button type="button" class="btn btn-small" data-action="test" title="只读查询余额与登录态，不影响队列">测试</button>
            <button type="button" class="btn btn-small" data-action="reset-skip" title="清空 12h 跳过与失败计数">解除跳过</button>
            <details class="acct-menu"><summary class="icon-btn" title="更多" aria-label="更多">···</summary><div class="acct-menu-panel"><button type="button" data-action="edit">编辑</button><button type="button" data-action="toggle">${account.enabled === false ? "启用" : "停用"}</button>${account.enabled === false ? '<button type="button" data-action="remove">移出账号池</button>' : ""}</div></details>
          </div>
        </div>
      </div>`;
    }
    function focusAccountControl(focus) {
      if (!focus || focus.backend !== backend.value) return false;
      const control = accountList.querySelector(`[data-id="${CSS.escape(focus.account)}"] [data-action="${CSS.escape(focus.action)}"]`);
      if (control && !control.disabled && control.getClientRects().length) control.focus({ preventScroll: true });
      return Boolean(control?.disabled);
    }
    function renderAccounts() {
      const active = document.activeElement;
      const focusFilter = filterBar.contains(active) ? active.dataset.filter : null;
      if (accountList.contains(active) && active.dataset.action) {
        rowFocus = { backend: backend.value, account: active.closest(".acct").dataset.id, action: active.dataset.action };
      } else if (active !== document.body) rowFocus = null;
      const counts = { all: accountRows.length, active: 0, exhausted: 0, cooling: 0, invalid: 0, unverified: 0, disabled: 0 };
      accountRows.forEach(account => counts[accountState(account)]++);
      const attention = counts.invalid + counts.unverified + counts.cooling;
      filterBar.hidden = accountRows.length <= 6;
      filterBar.innerHTML = [["all", "全部", counts.all], ["active", "正常", counts.active], ["exhausted", "用完", counts.exhausted], ["attention", "待处理", attention], ["disabled", "停用", counts.disabled]]
        .map(([key, label, count]) => `<button class="filter-chip${curFilter === key ? " active" : ""}" data-filter="${key}" aria-pressed="${curFilter === key}">${label}<span class="chip-count num">${count}</span></button>`).join("");
      const items = accountRows.filter(account => curFilter === "all" || (curFilter === "attention" ? ["invalid", "unverified", "cooling"].includes(accountState(account)) : accountState(account) === curFilter));
      if (focusFilter) filterBar.querySelector(`[data-filter="${focusFilter}"]`)?.focus();
      if (!items.length) { accountList.innerHTML = `<div class="empty">${accountRows.length ? "无匹配账号" : "暂无账号"}</div>`; rowFocus = null; return; }
      accountList.innerHTML = `<div class="accounts">${items.map(rowHtml).join("")}</div>`;
      if (rowFocus && !focusAccountControl(rowFocus)) {
        if (document.activeElement === document.body) filterBar.querySelector(".active")?.focus({ preventScroll: true });
        rowFocus = null;
      }
    }
    filterBar.addEventListener("click", event => { const chip = event.target.closest("[data-filter]"); if (!chip) return; curFilter = chip.dataset.filter; renderAccounts(); });
    accountList.addEventListener("click", event => {
      const button = event.target.closest("button[data-action]"); if (!button) return;
      const card = button.closest(".acct"); const account = accountRows.find(row => row.account === card?.dataset.id);
      if (!account) return; quotaAccount.value = account.account;
      card.querySelector(".acct-menu")?.removeAttribute("open");
      const action = button.dataset.action;
      if (action === "test") return void testAccount(account);
      if (action === "reset-skip") return void resetSkip(account);
      if (action === "toggle") return void editAccount({ enabled: account.enabled === false });
      if (action === "remove" || action === "edit") { accountEditorFocus = { backend: backend.value, account: account.account, action: "edit" }; showAccountEditor(); openDialog(accountDialog); }
    });
    accountDialog.addEventListener("close", () => { focusAccountControl(accountEditorFocus); accountEditorFocus = null; });
    accountList.addEventListener("change", event => {
      if (event.target.dataset.action !== "toggle") return;
      quotaAccount.value = event.target.closest(".acct").dataset.id;
      editAccount({ enabled: event.target.checked });
    });
    function showSettings(result, { preserveModelDraft = false } = {}) {
      settings = result.settings || {};
      currentPolicy = result;
      const browser = result.replyOnlyExecutor === true;
      $("#native-panel").hidden = browser;
      $("#browser-account").hidden = true;
      if (!preserveModelDraft) showModelSettings();
      const priorAccount = quotaAccount.value;
      quotaAccount.replaceChildren();
      accountRows = result.accounts || [];
      for (const account of accountRows) quotaAccount.add(new Option(accountName(account), account.account));
      if (accountRows.some(account => account.account === priorAccount)) quotaAccount.value = priorAccount;
      accountStatus.textContent = result.quotaLedgerError ? "额度账本损坏" : "";
      accountStatus.classList.toggle("is-error", Boolean(result.quotaLedgerError));
      renderAccounts();
      paintQueue();
      if (!accountDialog.open) showAccountEditor();
      connectAccount.hidden = !(isLocal || embeddedKey) || (!result.browserLogin && !loginJob);
      connectAccount.disabled = false;
      loginControls.hidden = !result.browserLogin && !loginJob;
      showLoginControls(loginJob);
      addAccount.textContent = "生成授权链接";
    }
    async function loadModels(force = false, preserveDrafts = false) {
      await flushModelSave();
      const product = backend.value;
      if (executorRows.find(row => row.id === product)?.replyOnlyExecutor) {
        const request = ++generation;
        rows = []; chosenModels = []; modelPolicy.hidden = true;
        try {
          const policy = await call("settings", "guanjia_executor_settings", { backend: product });
          if (request === generation && backend.value === product) showSettings(policy);
        } catch (error) { if (request === generation && backend.value === product) status.textContent = error.message; }
        return;
      }
      const keepDrafts = preserveDrafts && Boolean(currentPolicy);
      const previousRows = keepDrafts ? rows : [];
      const thisLoad = ++generation;
      connectAccount.disabled = true;
      if (!keepDrafts) {
        model.replaceChildren(new Option("添加模型", ""));
        rows = []; settings = {}; currentPolicy = null;
        $("#native-panel").hidden = true; $("#browser-account").hidden = true;
        chosenModels = []; modelOptions = new Map(); modelPolicy.hidden = true;
      }
      modelStatus.textContent = "";
      model.disabled = refresh.disabled = true;
      if (!backend.value) { status.textContent = ""; refresh.disabled = connectAccount.disabled = false; return; }
      status.textContent = "";
      try {
        const policyRequest = call("settings", "guanjia_executor_settings", { backend: product }).then(policy => {
          if (thisLoad === generation) { showSettings(policy, { preserveModelDraft: keepDrafts }); modelPolicy.hidden = false; status.textContent = ""; }
          return policy;
        }, error => { if (thisLoad === generation && !currentPolicy) status.textContent = error.message; return null; });
        const capabilities = catalogCapabilities.get(product) || {};
        const cacheOnly = !force && capabilities.cacheFirst;
        const readModels = args => call("models", "guanjia_models", { backend: product, ...args }).catch(error => { if (thisLoad === generation) modelStatus.textContent = error.message; return null; });
        let snapshot = await readModels({ refresh: force, ...(cacheOnly ? { cacheOnly: true } : {}) });
        await policyRequest;
        if (thisLoad !== generation) return;
        if (snapshot?.needsProbe) {
          rows = snapshot.models || [];
          if (currentPolicy) renderModelOrder();
          modelStatus.textContent = "";
          snapshot = await readModels({});
          if (thisLoad !== generation) return;
        }
        rows = Array.isArray(snapshot?.models) ? snapshot.models : previousRows;
        const visibleCapabilities = currentPolicy?.catalogCapabilities || capabilities;
        if (currentPolicy) {
          showSettings(currentPolicy, { preserveModelDraft: true });
          if (!keepDrafts) showModelSettings(); else renderModelOrder();
          if (visibleCapabilities.entitlements && snapshot && !snapshot.refreshFailed) {
            chosenModels = chosenModels.filter(id => rows.some(row => row.id === id));
            renderModelOrder();
          }
        }
        if (!snapshot) return;
        const unknown = snapshot.unknownAccounts ? ` · ${snapshot.unknownAccounts} 个账号未核实` : "";
        const stamp = snapshot.observedAt ? ` · 更新于 ${new Date(snapshot.observedAt).toLocaleString()}` : "";
        const selectableCount = rows.filter(row => row.selectable !== false).length;
        const diagnostic = [...new Set((snapshot.diagnostics || []).filter(row => row.status !== "no_plan").map(diagnosticText).filter(Boolean))].join(" / ");
        const unavailable = visibleCapabilities.entitlements && !selectableCount ? (rows.length ? "账号权益已读取，当前 CLI 无可派工模型" : "当前账号没有可派工的模型") : "";
        modelStatus.textContent = snapshot.refreshFailed ? "模型目录刷新失败" : unavailable || diagnostic || "";
        refresh.title = `${snapshot.source} · ${selectableCount} 个可派工模型${unknown}${stamp}`;
      } catch (error) { if (thisLoad === generation) modelStatus.textContent = error.message; }
      finally { if (thisLoad === generation) { modelPolicy.hidden = !currentPolicy; refresh.disabled = false; } }
    }
    backend.addEventListener("change", async () => { await flushModelSave(); curFilter = "all"; renderReadiness(); await loadModels(); paintQueue(); });
    refresh.addEventListener("click", () => loadModels(true, true));
    model.addEventListener("change", () => {
      if (!model.value || chosenModels.includes(model.value)) return;
      chosenModels.push(model.value); scheduleAutoSave(); renderModelOrder();
    });
    modelOrder.addEventListener("click", event => {
      const button = event.target.closest("button[data-action]"); if (!button) return;
      const index = Number(button.dataset.index), action = button.dataset.action, id = chosenModels[index];
      if (action === "settings") {
        const row = rows.find(model => model.id === id); if (!row) return;
        inlineModelId = inlineModelId === id ? null : id;
        renderModelOrder();
        modelOrder.querySelector('.inline-opts #b-inline-effort')?.focus({ preventScroll: true });
        return;
      }
      if (action === "remove") {
        if (chosenModels.length === 1) {
          showToast("至少保留一个可用模型", "error");
          return;
        }
        chosenModels.splice(index, 1);
        modelOptions.delete(id);
      }
      else { const target = index + (action === "up" ? -1 : 1); [chosenModels[index], chosenModels[target]] = [chosenModels[target], chosenModels[index]]; }
      scheduleAutoSave(); renderModelOrder();
      const target = action === "up" ? index - 1 : action === "down" ? index + 1 : index;
      const line = modelOrder.children[Math.min(target, chosenModels.length - 1)];
      (line?.querySelector(`button[data-action="${action}"]:enabled`) || line?.querySelector("button:enabled") || model).focus();
    });
    executorAccess.addEventListener("change", scheduleAutoSave);
    connectAccount.addEventListener("click", () => {
      const product = loginJob?.backend || backend.value;
      loginTitle.textContent = names[product] || "新增账号";
      if (!loginJob) { loginStatus.textContent = ""; loginNickname.value = ""; showLoginControls(null); }
      openDialog(loginDialog);
    });
    closeLogin.addEventListener("click", () => loginDialog.close());
    async function editAccount(changes) {
      const product = backend.value;
      const account = chosenAccount();
      if (!account || accountBusy || backend.disabled) return;
      accountBusy = saveAccount.disabled = backend.disabled = true;
      renderAccounts();
      try {
        await call("account", "", { backend: product, account: account.account, ...changes });
        showSettings(await call("settings", "guanjia_executor_settings", { backend: product }), { preserveModelDraft: true });
        accountDialog.close();
        showToast(changes.operation === "remove" ? "已移出账号池" : "账号设置已保存");
      } catch (error) { showToast(error.message, "error"); }
      finally { accountBusy = saveAccount.disabled = backend.disabled = false; renderAccounts(); }
    }
    saveAccount.addEventListener("click", () => editAccount({ nickname: nickname.value, note: note.value }));
    removeAccount.addEventListener("click", () => {
      if (removeAccount.textContent === "确认移出") editAccount({ operation: "remove" });
      else removeAccount.textContent = "确认移出";
    });

    let loginTimer, loginChecking = false, queuedLoginAction = null;
    function showLoginControls(job) {
      const pending = job?.state === "pending";
      const link = pending && job.loginUrl;
      loginLinkActions.hidden = !link;
      loginLinkText.hidden = !link;
      loginNickname.closest(".field").hidden = Boolean(job);
      const providers = currentPolicy?.loginProviders || [];
      const previousProvider = loginProvider.value;
      loginProvider.replaceChildren(...providers.map(provider => new Option(provider.label, provider.id)));
      if (providers.some(provider => provider.id === previousProvider)) loginProvider.value = previousProvider;
      $("#login-provider-wrap").hidden = Boolean(job) || providers.length < 2;
      addAccount.hidden = Boolean(job);
      addAccount.disabled = Boolean(job) || !currentPolicy?.browserLogin;
      checkLogin.hidden = !job || job.state === "save_failed";
      retryLoginSave.hidden = job?.state !== "save_failed";
      cancelLogin.hidden = !pending;
      loginExpiry.hidden = !pending || !job.expiresAt;
      if (link) {
        const url = new URL(job.loginUrl);
        if (url.protocol !== "https:") throw new Error("授权链接无效");
        loginUrl.href = url.href;
        if (loginLinkText.value !== job.loginUrl) loginLinkText.value = job.loginUrl;
      } else { loginUrl.removeAttribute("href"); loginLinkText.value = ""; }
    }
    setInterval(() => {
      if (loginExpiry.hidden || !loginJob?.expiresAt) return;
      const seconds = Math.max(0, Math.ceil((loginJob.expiresAt - Date.now()) / 1000));
      loginExpiry.textContent = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
    }, 1000);
    function scheduleLoginCheck(delay = 1500) {
      clearTimeout(loginTimer);
      if (loginJob && loginJob.state !== "save_failed") loginTimer = setTimeout(() => checkLoginProgress(), delay);
    }
    async function checkLoginProgress(operation = "status") {
      if (!loginJob) return;
      if (loginChecking) { if (operation !== "status") queuedLoginAction = operation; return; }
      const { id } = loginJob;
      clearTimeout(loginTimer); loginChecking = true;
      try {
        await showLogin(await call("login", "", { operation, id }));
      } catch (error) {
        if (loginJob?.id !== id) return;
        loginStatus.textContent = operation === "retry-save" ? "保存暂时失败，可以重试" : loginJob.state === "connected" ? "已授权，账号列表回读失败" : "查询暂时失败，正在重试";
        scheduleLoginCheck(4000);
      } finally {
        loginChecking = false;
        if (queuedLoginAction) { const next = queuedLoginAction; queuedLoginAction = null; if (loginJob?.id === id) void checkLoginProgress(next); }
      }
    }
    let reloginTarget = null;
    async function showLogin(job) {
      if (loginJob?.id !== job.id) return;
      if (loginJob.state !== "pending" && job.state === "pending") return;
      if (job.state === "lost") {
        loginJob = null; reloginTarget = null;
        showLoginControls(null);
        loginStatus.textContent = "找不到此授权。请先刷新账号列表。";
        return;
      }
      loginJob = job;
      showLoginControls(job);
      if (job.state === "pending") {
        loginStatus.textContent = job.phase === "verifying" ? "正在核验账号…" : job.loginUrl ? "等待授权…" : "正在生成链接…";
        scheduleLoginCheck(); return;
      }
      if (job.state === "save_failed") { loginStatus.textContent = job.error || "账号保存失败"; return; }
      if (job.state === "connected") {
        loginStatus.textContent = "正在确认入池…";
        let account;
        try {
          const policy = await call("settings", "guanjia_executor_settings", { backend: job.backend });
          account = policy.accounts?.find(row => row.account === job.account);
          if (!account) throw new Error("账号未出现在列表");
          if (job.backend === backend.value) {
            curFilter = "all";
            const hasDraft = currentPolicy?.backend === job.backend;
            showSettings(policy, { preserveModelDraft: hasDraft });
          }
          await call("login", "", { operation: "ack", id: job.id });
          loginJob = null; showLoginControls(null); loginStatus.textContent = ""; loginDialog.close();
          showToast(`${accountName(account)} 已添加`);
          if (reloginTarget && reloginTarget.backend === job.backend && reloginTarget.account === job.account) {
            reloginTarget = null;
            void resetSkip({ account: job.account }, job.backend);
          }
          if (job.backend === backend.value) void loadModels(true, true);
        } catch (error) {
          loginStatus.textContent = account ? "账号已入池，正在确认" : "已授权，账号列表回读失败";
          scheduleLoginCheck(4000);
        }
        return;
      }
      const message = ({ failed: job.error || "授权核验失败", expired: job.error || "授权链接已过期", duplicate: "账号已在列表中", cancelled: "登录已取消" })[job.state] || "登录已结束";
      loginStatus.textContent = message;
      try { await call("login", "", { operation: "ack", id: job.id }); }
      catch (error) { scheduleLoginCheck(4000); return; }
      loginJob = null; reloginTarget = null; showLoginControls(null);
      if (!loginDialog.open && job.state !== "cancelled") showToast(message, "error");
    }
    checkLogin.addEventListener("click", () => checkLoginProgress());
    retryLoginSave.addEventListener("click", () => checkLoginProgress("retry-save"));
    copyLoginUrl.addEventListener("click", async () => {
      const job = loginJob, link = loginLinkText.value;
      if (!job || !link || loginLinkText.hidden || copyLoginUrl.disabled) return;
      copyLoginUrl.disabled = true;
      let copied = false;
      try { copied = (await call("login", "", { operation: "copy-link", id: job.id })).copied === true; } catch {} finally { copyLoginUrl.disabled = false; }
      if (job.id !== loginJob?.id || link !== loginLinkText.value || loginLinkText.hidden || !loginDialog.open) return;
      if (copied) showToast("链接已复制");
      else { loginLinkText.focus(); loginLinkText.select(); showToast("链接已选中，按 Ctrl+C / Cmd+C 复制"); }
    });
    loginLinkText.addEventListener("focus", () => loginLinkText.select());
    addAccount.addEventListener("click", async () => {
      if (backend.disabled || loginJob) return;
      addAccount.disabled = backend.disabled = true;
      try {
        const job = await call("login", "", { operation: "start", backend: backend.value, nickname: loginNickname.value, ...(loginProvider.value ? { provider: loginProvider.value } : {}) });
        loginJob = job; await showLogin(job);
      } catch (error) { addAccount.disabled = false; loginStatus.textContent = error.message; }
      finally { backend.disabled = false; }
    });
    cancelLogin.addEventListener("click", () => checkLoginProgress("cancel"));

    // 只读测试：settings 单次即时探测（quotaAccount 触发 adapter.quota）；
    async function testAccount(account) {
      if (accountBusy || backend.disabled) return;
      const product = backend.value;
      accountBusy = backend.disabled = true; renderAccounts();
      try {
        const result = await call("settings", "guanjia_executor_settings", { backend: product, quotaAccount: account.account });
        const observed = result.accounts?.find(item => item.account === account.account);
        const shown = accountRows.find(item => item.account === account.account);
        if (observed && shown) { shown.quota = observed.quota; shown.loginStatus = observed.loginStatus; }
        const connected = Boolean(observed) && (["observed", "previously_used", "browser_confirmed"].includes(observed.loginStatus) || observed.authenticated === true);
        const text = connected ? compactQuota(observed.quota) : observed?.loginStatus === "authentication_required" ? "登录已失效" : "登录状态未核实";
        showToast(text, connected ? "success" : "error");
      } catch (error) { showToast(error.message, "error"); }
      finally { accountBusy = backend.disabled = false; renderAccounts(); }
    }
    // 解除跳过：reset_account 语义，立即清空 12h 跳过与失败计数
    async function resetSkip(account, product = backend.value) {
      if (accountBusy || backend.disabled) return;
      accountBusy = backend.disabled = true; renderAccounts();
      try {
        const result = await call("queue-reset-account", "", { backend: product, account: account.account });
        showToast(result?.ok === false ? (result.reason || "解除跳过未成功") : "已解除跳过并清零失败计数", result?.ok === false ? "error" : "success");
        await refreshQueue();
        await loadModels(true, true);
      } catch (error) { showToast(error.message, "error"); }
      finally { accountBusy = backend.disabled = false; renderAccounts(); }
    }

    // 队列总览：snapshot() 是唯一事实源；写入在飞时只丢弃过期 config 回写
    let queueDeadlineTimer;
    async function refreshQueue() {
      const seq = queueConfigSeq, busy = queueWriteBusy;
      try {
        const snap = await call("queue-snapshot", "", {});
        if (!Array.isArray(snap?.rows)) throw new Error("队列快照无效");
        queueSnap = snap;
        const next = new Map();
        for (const row of snap.rows) {
          if (row && row.account) next.set(`${row.backend}/${row.account}`, row);
        }
        queueAccounts = next;
        if (!busy && seq === queueConfigSeq) adoptConfig(snap);
        clearTimeout(queueDeadlineTimer);
        const now = Date.now();
        const deadlines = snap.rows.flatMap(row => [
          row.untilMs, ...Object.values(row.modelSkippedUntil || {}).map(value => value * 1000),
        ]).filter(value => value > now);
        if (deadlines.length) {
          queueDeadlineTimer = setTimeout(() => {
            if (!document.hidden) void refreshQueue();
          }, Math.min(Math.min(...deadlines) - now + 50, 2_147_483_647));
        }
      } catch (error) {
        console.error("读取队列快照失败", error);
      }
      paintQueue(); renderAccounts();
    }
    document.addEventListener("visibilitychange", () => {
      if (initialized && !document.hidden) void refreshQueue();
    });

    setInterval(() => {
      const pills = document.querySelectorAll('#account-list [data-until]');
      for (const pill of pills) {
        const until = Number(pill.dataset.until);
        const remaining = Number.isFinite(until) ? Math.max(0, Math.round((until - Date.now()) / 1000)) : 0;
        const reason = pill.dataset.reason ? ` · ${pill.dataset.reason}` : "";
        pill.textContent = pill.dataset.kind === "breath"
          ? `短暂冷却 ${fmtClock(remaining)}`
          : `跳过中（剩余 ${fmtHm(remaining)}${reason}）`;
      }
    }, 1000);

    // 执行者侧栏（默认执行者星标已彻底移除）
    const webCards = $("#web-cards"), cliCards = $("#cli-cards");
    let bBusy = false, selectedBackend = "", probed = new Set(), bPaths = new Map();
    function renderSidebar() {
      if (!webCards) return;
      selectedBackend = backend.value || selectedBackend;
      const groups = { web: [], cli: [] };
      for (const row of executorRows) {
        const id = row.id, web = Boolean(row.replyOnlyExecutor);
        const ready = probed.has(id) && readinessRows.some(r => r.id === id && r.state === "ready");
        const allowed = accessState.allowed == null || accessState.allowed.includes(id);
        groups[web ? "web" : "cli"].push(`<div class="exec ${id === backend.value ? "active" : ""}" data-id="${esc(id)}"><button class="exec-main" data-action="view" data-id="${esc(id)}"><span>${esc(names[id] || id)}</span><i class="dot ${ready ? "ready" : ""}"></i></button><button type="button" class="folder-btn" data-action="folder" data-id="${esc(id)}" aria-label="${esc(names[id] || id)} 安装目录" title="安装目录"><svg viewBox="0 0 24 24"><path d="M3 6h7l2 2h9v11H3z"/></svg></button><input type="checkbox" class="allow-check" data-id="${esc(id)}" aria-label="${esc(names[id] || id)} 全局启用" ${allowed ? "checked" : ""}></div>`);
      }
      function paintRows(parent, html) {
        const expected = parent === webCards ? executorRows.filter(x => x.replyOnlyExecutor) : executorRows.filter(x => !x.replyOnlyExecutor);
        const actual = [...parent.querySelectorAll(":scope > .exec")];
        if (actual.length !== expected.length || actual.some((node, i) => node.dataset.id !== expected[i].id)) { parent.innerHTML = html; return; }
        expected.forEach((row, i) => {
          const line = actual[i];
          line.classList.toggle("active", row.id === backend.value);
          const dot = line.querySelector(".dot");
          if (dot) dot.classList.toggle("ready", probed.has(row.id) && readinessRows.some(x => x.id === row.id && x.state === "ready"));
          const checked = line.querySelector(".allow-check");
          if (checked) checked.checked = accessState.allowed == null || accessState.allowed.includes(row.id);
        });
      }
      paintRows(webCards, groups.web.join("")); paintRows(cliCards, groups.cli.join(""));
      $("#selected-name").textContent = names[backend.value] || backend.value || "选择执行者";
      const current = readinessRows.find(r => r.id === backend.value);
      const web = Boolean(executorRows.find(r => r.id === backend.value)?.replyOnlyExecutor);
      const webConnected = web && ["connected_unverified", "send_receive_ready"].includes(current?.tier);
      const statusDot = $("#connection-status");
      const ready = probed.has(backend.value) && current?.state === "ready";
      statusDot.className = "status-dot" + (ready ? " ready" : webConnected ? "" : probed.has(backend.value) ? " error" : "");
      statusDot.setAttribute("aria-label", ready ? "已验证收发" : webConnected ? "浏览器已连接，收发待验证" : probed.has(backend.value) ? "待处理" : "未连接");
      statusDot.title = statusDot.getAttribute("aria-label");
      const error = $("#error-bar");
      if (web) {
        const hardBlock = current?.tier === "page_blocked" || (current?.state === "blocked" && !current?.tier);
        error.hidden = !hardBlock; error.textContent = hardBlock ? current?.reason || "" : "";
        // 未启动调试浏览器时展示可执行引导（调试模式启动专属档案，登录态自动保留），不误导重登。
        if (!webConnected) $("#web-message").textContent = current?.userAction || current?.reason || "网页执行者沿用站点的模型设置";
      } else {
        error.hidden = !probed.has(backend.value) || current?.state === "ready";
        error.textContent = error.hidden ? "" : current?.reason || "";
      }
      $("#native-panel").hidden = web;
      const webPanel = $("#web-panel"); webPanel.hidden = !web;
      $("#web-connected").hidden = !webConnected;
      $("#web-disconnected").hidden = webConnected;
      if (web) $("#web-login-state").textContent = ready ? "已验证消息收发" : "已连接 · 消息收发待验证";
      $("#open-config").hidden = web; $("#open-config").disabled = web;
    }
    async function probeB(target = null) {
      if (bBusy || !target) return;
      bBusy = true;
      const button = $("#probe-one");
      button.classList.add("loading"); button.disabled = true; button.setAttribute("aria-busy", "true");
      try {
        const probeResult = await call("probe", "guanjia_probe", { apply: true, backend: target });
        for (const info of probeResult.paths || []) bPaths.set(info.key, info);
        const next = await call("init", "", { backend: target });
        for (const row of next.executors || []) {
          const known = executorRows.find(entry => entry.id === row.id);
          if (known) Object.assign(known, row); else executorRows.push(row);
          names[row.id] = row.label || names[row.id] || row.id;
        }
        if (next.readiness?.length) readinessRows = [...readinessRows.filter(row => !next.readiness.some(entry => entry.id === row.id)), ...next.readiness];
        probed.add(target); renderSidebar(); void refreshQueue();
        const matching = executorRows.find(x => x.id === target);
        if (matching?.replyOnlyExecutor) {
          const policy = await call("settings", "guanjia_executor_settings", { backend: target });
          if (backend.value === target) showSettings(policy);
        }
      } catch (e) { showToast(e.message, "error"); }
      finally { bBusy = false; button.classList.remove("loading"); button.disabled = false; button.removeAttribute("aria-busy"); }
    }
    for (const target of [webCards, cliCards]) {
      target.addEventListener("click", async e => {
        const item = e.target.closest("button[data-action]"); if (!item) return;
        const id = item.dataset.id;
        if (item.dataset.action === "view") {
          if (backend.value === id) return;
          await flushModelSave();
          backend.value = id; setPage("accounts"); curFilter = "all";
          if (executorRows.find(x => x.id === id)?.replyOnlyExecutor) { rows = []; modelPolicy.hidden = true; }
          renderSidebar();
          const loadStatus = $("#load-indicator"); loadStatus.hidden = false;
          try {
            if (executorRows.find(x => x.id === id)?.replyOnlyExecutor) {
              const policy = await call("settings", "guanjia_executor_settings", { backend: id });
              if (id === backend.value) showSettings(policy);
            } else await loadModels();
          } finally { loadStatus.hidden = true; }
          renderSidebar(); paintQueue();
        } else if (item.dataset.action === "folder") void openExecutorFolder(id, item);
      });
      target.addEventListener("change", async e => {
        if (!e.target.matches("input.allow-check")) return;
        const id = e.target.dataset.id;
        const previous = accessState.allowed == null ? executorRows.map(x => x.id) : [...accessState.allowed];
        const next = e.target.checked ? [...new Set([...previous, id])] : previous.filter(x => x !== id);
        try {
          const result = await call("session-access", "", { allowed: next });
          accessState.allowed = result.sessionAllowed || next; readinessRows = result.readiness || readinessRows; renderSidebar();
        } catch (err) { accessState.allowed = previous; renderSidebar(); showToast(err.message, "error"); }
      });
    }
    $("#open-config").addEventListener("click", () => { if (!$("#open-config").disabled) setPage("models"); });
    $("#model-dialog").addEventListener("close", async () => { await flushModelSave(); $("#open-config").focus({ preventScroll: true }); });
    $("#probe-one").addEventListener("click", () => probeB(backend.value));
    const addList = $("#model-add-list");
    $("#add-model").addEventListener("click", () => { addList.hidden = !addList.hidden; });
    addList.addEventListener("click", e => { const item = e.target.closest("button[data-model-id]"); if (!item) return; model.value = item.dataset.modelId; model.dispatchEvent(new Event("change")); addList.hidden = true; });
    let folderBackend = "";
    const folderPanel = $("#folder-panel");
    function closeFolderPanel() { folderPanel.hidden = true; $("#folder-input-wrap").hidden = true; }
    function folderKey(id) { const row = executorRows.find(entry => entry.id === id); return (row?.installKeys || []).find(key => key !== "GUANJIA_NODE") || ""; }
    async function scanExecutorFolder(id) {
      const key = folderKey(id), label = $("#folder-auto");
      if (!key) { label.textContent = "此执行者无需指定安装目录"; return; }
      label.textContent = "正在查找…";
      const scan = $("#folder-scan"); scan.disabled = true;
      try {
        const result = await call("probe", "guanjia_probe", { apply: false, backend: id });
        for (const row of result.paths || []) bPaths.set(row.key, row);
        if (id !== folderBackend) return;
        const entry = bPaths.get(key);
        label.textContent = entry?.verified ? entry.value : "未发现安装目录";
        $("#folder-input").value = entry?.verified ? entry.value : "";
      } catch (error) { label.textContent = "自动查找失败"; }
      finally { scan.disabled = false; }
    }
    async function openExecutorFolder(id, anchor) {
      folderBackend = id; folderPanel.hidden = false;
      $("#folder-title").textContent = `${names[id] || id} · 安装目录`;
      $("#folder-feedback").hidden = true; $("#folder-input-wrap").hidden = true;
      const itemRect = anchor.getBoundingClientRect();
      const popWidth = Math.min(315, innerWidth - 24);
      const x = itemRect.right + popWidth + 12 <= innerWidth ? itemRect.right + 8 : Math.max(12, itemRect.left - popWidth - 8);
      folderPanel.style.left = Math.max(12, Math.min(innerWidth - popWidth - 12, x)) + "px";
      folderPanel.style.top = Math.max(12, Math.min(innerHeight - 320, itemRect.top - 12)) + "px";
      await scanExecutorFolder(id);
    }
    $("#folder-close").addEventListener("click", closeFolderPanel);
    $("#folder-scan").addEventListener("click", () => void scanExecutorFolder(folderBackend));
    $("#folder-edit").addEventListener("click", () => { $("#folder-input-wrap").hidden = false; $("#folder-input").focus(); });
    $("#folder-cancel").addEventListener("click", () => $("#folder-input-wrap").hidden = true);
    $("#folder-save").addEventListener("click", async () => {
      const key = folderKey(folderBackend), value = $("#folder-input").value.trim();
      const feedback = $("#folder-feedback"); feedback.hidden = true;
      if (!key || !value) { feedback.textContent = "请指定完整路径"; feedback.hidden = false; return; }
      const button = $("#folder-save"); button.disabled = true;
      try { await call("manual-path", "", { overrides: { [key]: value } }); closeFolderPanel(); showToast("安装目录已保存"); }
      catch (error) { feedback.textContent = error.message || "无法保存安装目录"; feedback.hidden = false; }
      finally { button.disabled = false; }
    });
    document.addEventListener("click", event => { if (!folderPanel.hidden && !event.target.closest?.("#folder-panel,.folder-btn")) closeFolderPanel(); });
    document.addEventListener("keydown", event => { if (event.key === "Escape" && !folderPanel.hidden) { closeFolderPanel(); event.stopPropagation(); } });
    $("#browser-start").addEventListener("click", async () => {
      const button = $("#browser-start"), webBackend = backend.value;
      if (!executorRows.some(row => row.id === webBackend && row.replyOnlyExecutor) || button.disabled) return;
      button.disabled = true; button.classList.add("is-opening"); button.setAttribute("aria-busy", "true");
      try {
        const result = await call("browser-start", "", { backend: webBackend });
        showToast(result.connected ? "已在外部浏览器打开" : (result.hint || "已打开浏览器，调试端口尚未就绪"), result.connected ? "info" : "warn");
        if (result.connected && backend.value === webBackend) await probeB(webBackend);
      } catch (err) { showToast(err.message || "无法打开外部浏览器", "error"); }
      finally { button.disabled = false; button.classList.remove("is-opening"); button.removeAttribute("aria-busy"); }
    });

    // 主题切换：localStorage 记忆，按钮位于顶部右侧
    const themeToggle = $("#theme-toggle"), themeLabel = $("#theme-label");
    function paintTheme() {
      const dark = document.documentElement.classList.contains("dark");
      themeLabel.textContent = dark ? "深色" : "浅色";
      themeToggle.setAttribute("aria-pressed", String(dark));
    }
    paintTheme();
    themeToggle.addEventListener("click", () => {
      const dark = document.documentElement.classList.toggle("dark");
      try { localStorage.setItem("guanjia_theme", dark ? "dark" : "light"); } catch (e) { /* 隐私模式：仅本次生效 */ }
      paintTheme();
    });

    window.addEventListener("beforeunload", () => { void flushModelSave(); });
    if (isLocal) {
      window.addEventListener("hashchange", () => location.reload());
      call("init").then(show).catch(error => { status.textContent = error.message; });
    } else if (window.parent === window) {
      status.textContent = reopenHint;
    } else {
      const bootTimer = setTimeout(() => { if (!initialized) status.textContent = "未连接管家。" + reopenHint; }, 7000);
      window.addEventListener("message", event => {
        if (event.source !== window.parent || event.data?.jsonrpc !== "2.0") return;
        const message = event.data;
        const handler = pending.get(message.id);
        if (handler) { pending.delete(message.id); handler(message); }
        else if (message.method === "ui/notifications/tool-result") {
          clearTimeout(bootTimer);
          Promise.resolve().then(() => show(payload(message.params))).catch(error => { status.textContent = error.message; });
        }
      });
      request("ui/initialize", { protocolVersion: "2026-01-26", appInfo: { name: "guanjia-model-picker", version: "__GUANJIA_APP_VERSION__" }, appCapabilities: {} }, 7000).then(() => {
        notify("ui/notifications/initialized");
        const observer = new ResizeObserver(() => notify("ui/notifications/size-changed", { height: document.documentElement.scrollHeight }));
        observer.observe(document.querySelector("main"));
      }).catch(() => { if (!initialized) status.textContent = "未连接管家。" + reopenHint; });
    }
