const effortLabels = {
  disabled: "关闭",
  enabled: "开启",
  minimal: "最小",
  low: "低",
  medium: "中",
  high: "高",
  xhigh: "极高",
  ultra: "超强",
  max: "最大",
};

function captureSaveSnapshot() {
  return {
    backend: backend.value,
    allowedModels: [...chosenModels],
    modelOptions: Object.fromEntries(
      chosenModels.filter(id => modelOptions.has(id)).map(id => [id, { ...modelOptions.get(id) }]),
    ),
    access: executorAccess.value,
  };
}

function markSaveState(kind, message) {
  const el = $("#save-state");
  if (!el) return;
  el.hidden = false;
  el.textContent = kind === "saving" ? "保存中…" : kind === "saved" ? "已保存" : kind === "pending" ? "待保存" : (message || "保存失败");
  el.classList.toggle("error", kind === "error");
}

function scheduleAutoSave() {
  const snapshot = captureSaveSnapshot();
  pendingSaves.set(snapshot.backend, snapshot);
  clearTimeout(saveTimer);
  saveTimerBackend = snapshot.backend;
  saveTimer = setTimeout(() => void flushModelSave(snapshot.backend), 280);
  markSaveState("pending");
}

function flushModelSave(product = backend.value) {
  if (product === saveTimerBackend) {
    clearTimeout(saveTimer);
    saveTimer = saveTimerBackend = null;
  }
  saveChain = saveChain.then(async () => {
    const snapshot = pendingSaves.get(product);
    if (!snapshot) return;
    if (product === backend.value) markSaveState("saving");
    try {
      const result = await call("settings", {
        backend: product,
        ...(snapshot.allowedModels.length ? { rankedModels: true, allowedModels: snapshot.allowedModels, modelOptions: snapshot.modelOptions } : {}),
        ...(snapshot.access ? { access: snapshot.access } : {}),
      });
      if (pendingSaves.get(product) === snapshot) pendingSaves.delete(product);
      if (product === backend.value) {
        currentPolicy = result;
        renderModelOrder();
        markSaveState(pendingSaves.has(product) ? "pending" : "saved");
      }
      void refreshReadiness(product);
    } catch (error) {
      if (product === backend.value) markSaveState("error", error.message);
      showToast((error.message || "自动保存失败") + "，更改已保留", "error");
    }
  });
  return saveChain;
}

function offerRate(offer) {
  const now = new Date();
  const clockMinutes = value => {
    const m = /^(\d{1,2}):(\d{2})$/.exec(value);
    return m && Number(m[1]) < 24 && Number(m[2]) < 60 ? Number(m[1]) * 60 + Number(m[2]) : NaN;
  };
  const active = (offer.promotions || []).filter(promo => {
    if (!Number.isFinite(promo.discount?.multiplier)) return false;
    const { validFrom, validUntil, daily, timezone } = promo.schedule || {};
    if (validFrom && !(now >= new Date(validFrom))) return false;
    if (validUntil && !(now < new Date(validUntil))) return false;
    if (!daily) return true;
    try {
      const local = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZone: timezone }).format(now);
      const minute = clockMinutes(local);
      return daily.some(window => {
        const s = clockMinutes(window.start), e = clockMinutes(window.end);
        return s > e ? minute >= s || minute < e : minute >= s && minute < e;
      });
    } catch {
      return false;
    }
  }).sort((a, b) => (b.priority || 0) - (a.priority || 0));
  return active[0]?.discount.multiplier ?? offer.creditMultiplier;
}

function modelLabel(row) {
  const rates = [...new Set((row.offers || []).map(offerRate).filter(rate => typeof rate === "number" && Number.isFinite(rate)))].sort((a, b) => a - b);
  const rate = rates.length > 1 ? `${rates[0]}–${rates.at(-1)}×` : rates.length ? `${rates[0]}×` : "倍率未知";
  return `${row.name || row.id} · ${rate}`;
}

function fillInlineSelects(id, row, effSel, winSel) {
  const efforts = row?.efforts || [];
  effSel.replaceChildren(new Option(efforts.length ? "产品默认" : "由产品管理", ""), ...efforts.map(level => new Option(effortLabels[level] || level, level)));
  effSel.disabled = !efforts.length;
  effSel.value = efforts.includes(modelOptions.get(id)?.effort) ? modelOptions.get(id).effort : "";
  const count = row?.contextWindow || row?.inputTokenLimit;
  const formatted = count ? (Array.isArray(count) ? count : [count]).map(v => v.toLocaleString()).join(" / ") : "";
  const windows = row?.contextWindows || [];
  winSel.disabled = !windows.length;
  winSel.replaceChildren(
    new Option(windows.length ? (formatted ? "产品默认 · " + formatted : "产品默认") : "由产品管理", ""),
    ...windows.map(size => new Option(size.toLocaleString() + " tokens", String(size))),
  );
  winSel.value = windows.includes(modelOptions.get(id)?.contextWindow) ? String(modelOptions.get(id).contextWindow) : "";
}

function buildInlineEditor(id, row) {
  const holder = document.createElement("div");
  holder.className = "inline-opts";
  holder.dataset.id = id;
  const container = document.createElement("div");
  container.className = "inline-fields";
  const effLabel = document.createElement("label");
  effLabel.textContent = "思考档";
  const eff = document.createElement("select");
  eff.className = "input";
  eff.id = "b-inline-effort";
  const winLabel = document.createElement("label");
  winLabel.textContent = "上下文";
  const win = document.createElement("select");
  win.className = "input";
  win.id = "b-inline-window";
  fillInlineSelects(id, row, eff, win);
  container.append(effLabel, eff, winLabel, win);
  holder.append(container);
  const saveInline = () => {
    const options = { ...(eff.value ? { effort: eff.value } : {}), ...(win.value ? { contextWindow: Number(win.value) } : {}) };
    if (Object.keys(options).length) modelOptions.set(id, options);
    else modelOptions.delete(id);
    scheduleAutoSave();
    renderModelOrder();
  };
  eff.addEventListener("change", saveInline);
  win.addEventListener("change", saveInline);
  return holder;
}

let lastModelSnapshot = null;

function renderModelOrder() {
  const byId = new Map(rows.map(row => [row.id, row]));
  model.replaceChildren(new Option("添加模型", ""));
  for (const row of rows) {
    if (row.selectable !== false && !chosenModels.includes(row.id)) model.add(new Option(modelLabel(row), row.id));
  }
  model.disabled = model.options.length < 2;
  const list = $("#model-add-list");
  const addable = [...model.options].filter(opt => opt.value);
  if (addable.length) {
    list.replaceChildren(...addable.map(opt => {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = opt.textContent;
      button.dataset.modelId = opt.value;
      return button;
    }));
  } else {
    const empty = document.createElement("div");
    empty.className = "model-add-empty";
    const emptyAccounts = lastModelSnapshot?.noAccounts || (!accountRows.length && !executors.get(backend.value)?.replyOnlyExecutor);
    empty.textContent = emptyAccounts
      ? "当前暂无账号，请先点击「＋ 新增账号」登录后再点右上角「↻ 刷新」"
      : lastModelSnapshot?.refreshFailed || !rows.length
        ? "暂未获取到可用模型，请点击右上角「↻ 刷新」重试"
        : `当前已发现的全部模型（共 ${rows.length} 个）均已添加`;
    list.replaceChildren(empty);
  }
  modelOrder.replaceChildren();
  chosenModels.forEach((id, index) => {
    const row = byId.get(id);
    const line = document.createElement("li");
    const label = document.createElement("span");
    label.className = "mo-label";
    const rawEffort = modelOptions.get(id)?.effort;
    const effort = rawEffort ? (effortLabels[rawEffort] || rawEffort) : "";
    const windowSize = modelOptions.get(id)?.contextWindow;
    label.textContent = `${index + 1}. ${row ? (row.name || row.id) + (row.selectable === false ? " · 暂不可派工" : "") : id + " · 未发现"}${effort ? " · " + effort : ""}${windowSize ? " · " + Number(windowSize).toLocaleString() : ""}`;
    line.append(label);
    for (const [action, symbol, title, disabled] of [
      ["up", "↑", "上移", index === 0],
      ["down", "↓", "下移", index === chosenModels.length - 1],
      ["settings", "⚙", "设置", !row || row.selectable === false],
      ["remove", "×", "移除", false],
    ]) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = symbol;
      button.title = title;
      button.setAttribute("aria-label", title + " " + (row?.name || id));
      button.dataset.action = action;
      button.dataset.index = index;
      button.disabled = disabled;
      line.append(button);
    }
    if (id === inlineModelId && row && row.selectable !== false) line.append(buildInlineEditor(id, row));
    modelOrder.append(line);
  });
}

function showModelSettings() {
  const draft = pendingSaves.get(backend.value);
  const preferences = draft || currentPolicy?.settings || {};
  const modes = executors.get(backend.value)?.permissionOptions || [];
  executorAccess.closest(".settings-row").hidden = !modes.length;
  executorAccess.replaceChildren(...modes.map(mode => new Option(mode.label, mode.id)));
  executorAccess.value = preferences.access || "full";
  const first = preferences.defaultModel;
  const allowed = preferences.allowedModels;
  const initial = first && (!Array.isArray(allowed) || allowed.includes(first)) ? [first] : [];
  chosenModels = [...new Set([...initial, ...(allowed || [])])];
  modelOptions = new Map(Object.entries(preferences.modelOptions || {}));
  if (draft) markSaveState("pending");
  else $("#save-state").hidden = true;
  renderModelOrder();
}

function renderAccountSkeleton() {
  filterBar.hidden = true;
  accountStatus.textContent = "";
  accountList.innerHTML = `<div class="accounts">${'<div class="skeleton-card"></div>'.repeat(3)}</div>`;
}

async function loadModels(force = false, preserveDrafts = false) {
  const product = backend.value;
  const requestId = ++generation;
  const current = () => requestId === generation && product === backend.value;
  await flushModelSave(product);
  if (!current()) return;
  const form = executors.get(product);
  if (!form) {
    setBanner("");
    return;
  }
  const keepDrafts = preserveDrafts && currentPolicy?.backend === product;
  connectAccount.disabled = true;
  const autoRefreshToggle = $("#auto-refresh-toggle");
  if (autoRefreshToggle) autoRefreshToggle.disabled = true;
  setBanner("");
  modelStatus.textContent = "";
  if (!keepDrafts) {
    currentPolicy = null;
    lastModelSnapshot = null;
    accountRows = [];
    rows = [];
    chosenModels = [];
    modelOptions = new Map();
    inlineModelId = null;
    modelPolicy.hidden = true;
    renderModelOrder();
    if (!form.replyOnlyExecutor) renderAccountSkeleton();
  }
  const policyRequest = call("settings", { backend: product }).then(policy => {
    if (!current()) return;
    showSettings(policy, { preserveModelDraft: keepDrafts });
    modelPolicy.hidden = form.replyOnlyExecutor;
  }, error => {
    if (current()) setBanner(error.message, true);
  });
  if (form.replyOnlyExecutor) {
    await policyRequest;
    return;
  }
  const capabilities = form.catalogCapabilities;
  const readModels = args => call("models", { backend: product, ...args });
  const refreshBtn = $("#refresh-models");
  if (force && refreshBtn) {
    refreshBtn.disabled = true;
    refreshBtn.textContent = "刷新中…";
  }
  try {
    let snapshot = await readModels({ refresh: force, cacheOnly: !force && capabilities.cacheFirst === true });
    await policyRequest;
    if (!current()) return;
    if (snapshot.needsProbe) {
      lastModelSnapshot = snapshot;
      rows = snapshot.models;
      renderModelOrder();
      snapshot = await readModels({});
      if (!current()) return;
    }
    lastModelSnapshot = snapshot;
    rows = snapshot.models;
    renderModelOrder();
    const selectableCount = rows.filter(row => row.selectable !== false).length;
    const diagnostic = [...new Set((snapshot.diagnostics || [])
      .filter(row => row.status !== "no_plan").map(diagnosticText).filter(Boolean))].join(" / ");
    const unavailable = snapshot.noAccounts
      ? "当前暂无账号，请先点击「＋ 新增账号」登录后刷新目录"
      : capabilities.entitlements && !selectableCount
        ? (rows.length ? "账号权益已读取，当前 CLI 无可派工模型" : "当前账号没有可派工的模型")
        : "";
    modelStatus.textContent = snapshot.refreshFailed ? "模型目录刷新失败" : unavailable || diagnostic;
    void refreshReadiness(product);
  } catch (error) {
    if (current()) modelStatus.textContent = error.message;
  } finally {
    if (refreshBtn && backend.value === product) {
      refreshBtn.disabled = false;
      refreshBtn.textContent = "↻ 刷新";
    }
  }
}

backend.addEventListener("change", async () => {
  if (currentPolicy?.backend) await flushModelSave(currentPolicy.backend);
  curFilter = "all";
  renderReadiness();
  await loadModels();
  paintQueue();
});

model.addEventListener("change", () => {
  if (!model.value || chosenModels.includes(model.value)) return;
  chosenModels.push(model.value);
  scheduleAutoSave();
  renderModelOrder();
});

modelOrder.addEventListener("click", event => {
  const button = event.target.closest("button[data-action]");
  if (!button) return;
  const index = Number(button.dataset.index), action = button.dataset.action, id = chosenModels[index];
  if (action === "settings") {
    const row = rows.find(model => model.id === id);
    if (!row) return;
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
  } else {
    const target = index + (action === "up" ? -1 : 1);
    [chosenModels[index], chosenModels[target]] = [chosenModels[target], chosenModels[index]];
  }
  scheduleAutoSave();
  renderModelOrder();
  const target = action === "up" ? index - 1 : action === "down" ? index + 1 : index;
  const line = modelOrder.children[Math.min(target, chosenModels.length - 1)];
  (line?.querySelector(`button[data-action="${action}"]:enabled`) || line?.querySelector("button:enabled") || model).focus();
});

executorAccess.addEventListener("change", scheduleAutoSave);
