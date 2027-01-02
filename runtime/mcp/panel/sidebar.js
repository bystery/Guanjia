function renderReadiness(entries) {
  if (Array.isArray(entries)) readinessRows = entries;
  renderSidebar();
}

function dotToneFor(id) {
  const row = readinessRows.find(r => r.id === id);
  if (!row) return { cls: "", title: "未探测" };
  if (row.state === "ready") return { cls: "ready", title: row.reason || "已就绪" };
  if (row.state === "unverified") return { cls: "warn", title: row.reason || "待核实" };
  if (probed.has(id) || row.state === "blocked") return { cls: "error", title: row.reason || "待处理" };
  return { cls: "", title: "未连接" };
}

function syncRefreshButton() {
  const button = $("#probe-one");
  const busy = refreshing.has(backend.value);
  button.classList.toggle("loading", busy);
  button.disabled = busy;
  button.setAttribute("aria-busy", String(busy));
}

function renderSidebar() {
  if (!webCards) return;
  selectedBackend = backend.value || selectedBackend;
  const groups = { web: [], cli: [] };
  for (const row of executors.values()) {
    const id = row.id, web = Boolean(row.replyOnlyExecutor);
    const dot = dotToneFor(id);
    const allowed = accessState.allowed == null || accessState.allowed.includes(id);
    groups[web ? "web" : "cli"].push(
      `<div class="exec ${id === backend.value ? "active" : ""}" data-id="${esc(id)}">`
      + `<button class="exec-main" data-action="view" data-id="${esc(id)}" title="${esc(dot.title)}"><span>${esc(executorLabel(id))}</span><i class="dot ${dot.cls}"></i></button>`
      + `<button type="button" class="folder-btn" data-action="folder" data-id="${esc(id)}" aria-label="${esc(executorLabel(id))} 安装目录" title="安装目录"><svg viewBox="0 0 24 24"><path d="M3 6h7l2 2h9v11H3z"/></svg></button>`
      + `<input type="checkbox" class="allow-check" data-id="${esc(id)}" aria-label="${esc(executorLabel(id))} 全局启用" ${allowed ? "checked" : ""}></div>`,
    );
  }
  function paintRows(parent, html) {
    const expected = [...executors.values()].filter(row => row.replyOnlyExecutor === (parent === webCards));
    const actual = [...parent.querySelectorAll(":scope > .exec")];
    if (actual.length !== expected.length || actual.some((node, i) => node.dataset.id !== expected[i].id)) {
      parent.innerHTML = html;
      return;
    }
    expected.forEach((row, i) => {
      const line = actual[i];
      line.classList.toggle("active", row.id === backend.value);
      const tone = dotToneFor(row.id);
      const dot = line.querySelector(".dot");
      if (dot) dot.className = `dot ${tone.cls}`.trim();
      const mainBtn = line.querySelector(".exec-main");
      if (mainBtn) mainBtn.title = tone.title;
      const checked = line.querySelector(".allow-check");
      if (checked) checked.checked = accessState.allowed == null || accessState.allowed.includes(row.id);
    });
  }
  paintRows(webCards, groups.web.join(""));
  paintRows(cliCards, groups.cli.join(""));
  $("#selected-name").textContent = executorLabel(backend.value) || "选择执行者";

  const current = readinessRows.find(r => r.id === backend.value);
  const web = Boolean(executors.get(backend.value)?.replyOnlyExecutor);
  const webConnected = web && ["connected_unverified", "send_receive_ready"].includes(current?.tier);
  const statusDot = $("#connection-status");
  const ready = current?.state === "ready";
  statusDot.className = "status-dot" + (ready ? " ready" : webConnected ? " warn" : current?.state === "blocked" ? " error" : "");
  statusDot.setAttribute("aria-label", ready ? "已就绪" : webConnected ? "浏览器已连接，收发待验证" : current?.reason || "未连接");
  statusDot.title = statusDot.getAttribute("aria-label");

  const error = $("#error-bar");
  const cmdBox = $("#web-command-box");
  const cmdText = $("#web-command-text");
  if (web) {
    const hardBlock = current?.tier === "page_blocked" || (current?.state === "blocked" && !current?.tier);
    error.hidden = !hardBlock;
    if (hardBlock) {
      error.innerHTML = `${esc(current?.reason || "")}${current?.userAction ? `<span class="err-action">${esc(current.userAction)}</span>` : ""}`;
    } else {
      error.textContent = "";
    }
    if (!webConnected) {
      $("#web-message").textContent = current?.userAction || current?.reason || "网页执行者沿用站点的模型设置";
    }
    const cmd = !webConnected && current?.command ? String(current.command) : "";
    cmdBox.hidden = !cmd;
    cmdText.textContent = cmd;
  } else {
    cmdBox.hidden = true;
    cmdText.textContent = "";
    const showErr = Boolean(current && current.state !== "ready");
    error.hidden = !showErr;
    if (showErr) {
      error.innerHTML = `${esc(current.reason || "")}${current.userAction ? `<span class="err-action">下一步：${esc(current.userAction)}</span>` : ""}`;
    } else {
      error.textContent = "";
    }
  }
  $("#native-panel").hidden = web;
  $("#web-panel").hidden = !web;
  $("#web-connected").hidden = !webConnected;
  $("#web-disconnected").hidden = webConnected;
  if (web) $("#web-login-state").textContent = ready ? "已验证消息收发" : "已连接 · 消息收发待验证";
  $("#open-config").hidden = web;
  $("#open-config").disabled = web;
  syncRefreshButton();
}

async function probeB(target = null) {
  if (!target) return;
  if (refreshing.has(target)) {
    showToast(`${executorLabel(target)} 正在刷新中，请稍候`, "info");
    return;
  }
  const form = executors.get(target);
  const isWeb = Boolean(form?.replyOnlyExecutor);
  const enabledKeys = !isWeb && backend.value === target
    ? accountRows.filter(row => row.enabled !== false).map(row => `${target}/${row.account}`)
    : [];
  for (const key of enabledKeys) testingAccounts.add(key);
  if (enabledKeys.length) renderAccounts();

  refreshing.add(target);
  syncRefreshButton();
  try {
    const quotaTask = isWeb ? Promise.resolve(null) : call("quota-refresh-all", { backend: target });
    const probeTask = call("probe", { apply: true, backend: target }).then(probeResult => {
      for (const info of probeResult.paths || []) bPaths.set(info.key, info);
      return probeResult;
    }).catch(err => ({ _probeError: err }));
    const quotaResult = await quotaTask.catch(err => ({ _error: err }));
    for (const key of enabledKeys) testingAccounts.delete(key);
    if (quotaResult && !quotaResult._error && Array.isArray(quotaResult.accounts) && backend.value === target) {
      accountRows = quotaResult.accounts;
      renderAccounts();
    }
    const probeOut = await probeTask;
    if (probeOut?._probeError) throw probeOut._probeError;
    // Fetch readiness after quota-refresh-all settles so newly skipped/invalid accounts reflect immediately.
    const next = await call("init", { backend: target });
    adoptExecutors(next.executors || []);
    if (next.readiness?.length) {
      readinessRows = [...readinessRows.filter(row => !next.readiness.some(entry => entry.id === row.id)), ...next.readiness];
    }
    probed.add(target);
    renderSidebar();
    await refreshQueue();
    if (backend.value === target) {
      await loadModels(true, true);
    }
    if (quotaResult?._error) {
      showToast(`${executorLabel(target)} 状态已刷新，但部分额度查询失败：${quotaResult._error.message}`, "error");
    } else if (!isWeb && quotaResult?.refreshed) {
      showToast(`${executorLabel(target)} 已刷新（${quotaResult.refreshed} 个账号额度已更新）`);
    } else {
      showToast(`${executorLabel(target)} 状态已刷新`);
    }
  } catch (e) {
    for (const key of enabledKeys) testingAccounts.delete(key);
    if (backend.value === target && enabledKeys.length) renderAccounts();
    showToast(`${executorLabel(target)} 刷新失败：${e.message}`, "error");
  } finally {
    refreshing.delete(target);
    syncRefreshButton();
  }
}

let accessChain = Promise.resolve();
let accessReqSeq = 0;
let accessCommitted = null;
const accessPending = new Map();

function applyPendingAccess(baseAllowed) {
  const cur = new Set(baseAllowed == null ? [...executors.keys()] : baseAllowed);
  for (const [id, entry] of accessPending) {
    if (entry.checked) cur.add(id);
    else cur.delete(id);
  }
  return [...cur];
}

for (const target of [webCards, cliCards]) {
  target.addEventListener("click", async e => {
    const item = e.target.closest("button[data-action]");
    if (!item) return;
    const id = item.dataset.id;
    if (item.dataset.action === "view") {
      if (backend.value === id) return;
      await flushModelSave();
      backend.value = id;
      setPage("accounts");
      curFilter = "all";
      renderSidebar();
      const loadStatus = $("#load-indicator");
      loadStatus.hidden = false;
      try {
        await loadModels();
      } finally {
        loadStatus.hidden = true;
      }
      renderSidebar();
      paintQueue();
    } else if (item.dataset.action === "folder") {
      void openExecutorFolder(id, item);
    }
  });
  target.addEventListener("change", e => {
    if (!e.target.matches("input.allow-check")) return;
    const id = e.target.dataset.id;
    const checked = e.target.checked;
    if (accessPending.size === 0) {
      accessCommitted = accessState.allowed == null ? null : [...accessState.allowed];
    }
    const seq = ++accessReqSeq;
    accessPending.set(id, { checked, seq });
    accessState.allowed = applyPendingAccess(accessCommitted);
    renderSidebar();
    accessChain = accessChain.then(async () => {
      if (accessPending.size === 0) return;
      const sent = new Map(accessPending);
      const payload = applyPendingAccess(accessCommitted);
      try {
        const result = await call("session-access", { allowed: payload });
        accessCommitted = Array.isArray(result.sessionAllowed) ? [...result.sessionAllowed] : payload;
        for (const [k, entry] of sent) {
          if (accessPending.get(k)?.seq === entry.seq) accessPending.delete(k);
        }
        accessState.allowed = applyPendingAccess(accessCommitted);
        if (result.readiness) readinessRows = result.readiness;
        renderSidebar();
        void refreshQueue();
      } catch (err) {
        for (const [k, entry] of sent) {
          if (accessPending.get(k)?.seq === entry.seq) accessPending.delete(k);
        }
        accessState.allowed = applyPendingAccess(accessCommitted);
        renderSidebar();
        showToast(err.message, "error");
      }
    });
  });
}

$("#open-config").addEventListener("click", () => { if (!$("#open-config").disabled) setPage("models"); });
$("#model-dialog").addEventListener("close", async () => { $("#model-add-list").hidden = true; await flushModelSave(); $("#open-config").focus({ preventScroll: true }); });
$("#probe-one").addEventListener("click", () => probeB(backend.value));

const addList = $("#model-add-list");
$("#add-model").addEventListener("click", () => {
  renderModelOrder();
  addList.hidden = !addList.hidden;
});
$("#refresh-models")?.addEventListener("click", () => {
  addList.hidden = true;
  void loadModels(true, true);
});
addList.addEventListener("click", e => {
  const item = e.target.closest("button[data-model-id]");
  if (!item) return;
  model.value = item.dataset.modelId;
  model.dispatchEvent(new Event("change"));
  addList.hidden = true;
});

let folderBackend = "";
function closeFolderPanel() {
  folderPanel.hidden = true;
  $("#folder-input-wrap").hidden = true;
}

function folderKey(id) {
  const row = executors.get(id);
  return (row?.installKeys || []).find(key => key !== "GUANJIA_NODE") || "";
}

async function scanExecutorFolder(id, { userTriggered = false } = {}) {
  const key = folderKey(id), label = $("#folder-auto");
  if (!key) {
    label.textContent = "此执行者无需指定安装目录";
    return;
  }
  label.textContent = "正在查找…";
  const scan = $("#folder-scan");
  scan.disabled = true;
  try {
    const result = await call("probe", { apply: true, backend: id });
    for (const row of result.paths || []) bPaths.set(row.key, row);
    if (id !== folderBackend) return;
    const entry = bPaths.get(key);
    label.textContent = entry?.verified ? entry.value : "未发现安装目录";
    if ($("#folder-input-wrap").hidden) {
      $("#folder-input").value = entry?.verified ? entry.value : "";
    }
    if (entry?.verified) {
      probed.add(id);
      await refreshReadiness(id);
      if (userTriggered) showToast(`已检测到 ${executorLabel(id)} 安装路径`);
    } else if (userTriggered) {
      showToast(`未自动找到 ${executorLabel(id)}，请点击「更改目录」手动选择`, "info");
    }
  } catch (err) {
    label.textContent = "自动查找失败";
    if (userTriggered) showToast(err.message || "自动查找失败", "error");
  } finally {
    scan.disabled = false;
  }
}

async function openExecutorFolder(id, anchor) {
  folderBackend = id;
  folderPanel.hidden = false;
  $("#folder-title").textContent = `${executorLabel(id)} · 安装目录`;
  $("#folder-feedback").hidden = true;
  $("#folder-input-wrap").hidden = true;
  const itemRect = anchor.getBoundingClientRect();
  const popWidth = Math.min(315, innerWidth - 24);
  const x = itemRect.right + popWidth + 12 <= innerWidth ? itemRect.right + 8 : Math.max(12, itemRect.left - popWidth - 8);
  folderPanel.style.left = Math.max(12, Math.min(innerWidth - popWidth - 12, x)) + "px";
  folderPanel.style.top = Math.max(12, Math.min(innerHeight - 320, itemRect.top - 12)) + "px";
  await scanExecutorFolder(id);
}

$("#folder-close").addEventListener("click", closeFolderPanel);
$("#folder-scan").addEventListener("click", () => void scanExecutorFolder(folderBackend, { userTriggered: true }));
$("#folder-edit").addEventListener("click", () => { $("#folder-input-wrap").hidden = false; $("#folder-input").focus(); });
$("#folder-cancel").addEventListener("click", () => $("#folder-input-wrap").hidden = true);
$("#folder-save").addEventListener("click", async () => {
  const key = folderKey(folderBackend), value = $("#folder-input").value.trim();
  const feedback = $("#folder-feedback");
  feedback.hidden = true;
  if (!key || !value) {
    feedback.textContent = "请指定完整路径";
    feedback.hidden = false;
    return;
  }
  const button = $("#folder-save");
  button.disabled = true;
  try {
    await call("manual-path", { overrides: { [key]: value } });
    closeFolderPanel();
    showToast("安装目录已保存");
    void probeB(folderBackend);
  } catch (error) {
    feedback.textContent = error.message || "无法保存安装目录";
    feedback.hidden = false;
  } finally {
    button.disabled = false;
  }
});

document.addEventListener("click", event => {
  if (!folderPanel.hidden && !event.target.closest?.("#folder-panel,.folder-btn")) closeFolderPanel();
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && !folderPanel.hidden) {
    closeFolderPanel();
    event.stopPropagation();
  }
});

$("#copy-web-command")?.addEventListener("click", async () => {
  const cmd = $("#web-command-text")?.textContent?.trim();
  if (!cmd) return;
  try {
    await navigator.clipboard.writeText(cmd);
    showToast("启动命令已复制");
  } catch {
    showToast("请手动选中命令文本后 Ctrl+C 复制", "info");
  }
});

$("#browser-start").addEventListener("click", async () => {
  const button = $("#browser-start"), webBackend = backend.value;
  if (!executors.get(webBackend)?.replyOnlyExecutor || button.disabled) return;
  button.disabled = true;
  button.classList.add("is-opening");
  button.setAttribute("aria-busy", "true");
  try {
    const result = await call("browser-start", { backend: webBackend });
    showToast(result.connected ? "已在外部浏览器打开" : (result.hint || "已打开浏览器，调试端口尚未就绪"), result.connected ? "success" : "info");
    if (result.connected && backend.value === webBackend) await probeB(webBackend);
  } catch (err) {
    showToast(err.message || "无法打开外部浏览器", "error");
  } finally {
    button.disabled = false;
    button.classList.remove("is-opening");
    button.removeAttribute("aria-busy");
  }
});
