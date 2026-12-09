async function show(result) {
  if (initialized) return;
  if (!Array.isArray(result?.backends)) throw new Error("未收到管家配置。" + reopenHint);
  initialized = true;
  adoptExecutors(result.executors || []);
  accessState.allowed = Array.isArray(result.sessionAllowed) ? result.sessionAllowed : null;
  host.textContent = executorLabel(result.host) || "本机";
  host.title = "当前宿主";
  if (!isLocal) embeddedKey = result.panelKey || "";
  backend.replaceChildren();
  for (const value of result.backends) backend.add(new Option(executorLabel(value), value));
  if (isLocal || embeddedKey) {
    try {
      loginJob = (await call("login", "", { operation: "active" })).job;
    } catch (error) {
      setBanner(error.message, true);
    }
  }
  backend.disabled = false;
  backend.value = loginJob?.backend || (result.backends.includes(result.host) ? result.host : "")
    || result.executors?.find(row => row.installed)?.id || result.backends[0] || "";
  for (const entry of result.readiness || []) if (entry.state === "ready") probed.add(entry.id);
  renderReadiness(result.readiness || []);
  setPage("accounts");
  renderSidebar();
  adoptQueueSnapshot(result.queue, true);
  paintQueue();
  if (loginJob) {
    loginControls.hidden = false;
    loginTitle.textContent = executorLabel(loginJob.backend);
    openDialog(loginDialog);
    await showLogin(loginJob);
  }
  if (backend.value && !currentPolicy) await loadModels();
}

const themeToggle = $("#theme-toggle"), themeLabel = $("#theme-label");
function paintTheme() {
  const dark = document.documentElement.classList.contains("dark");
  themeLabel.textContent = dark ? "深色" : "浅色";
  themeToggle.setAttribute("aria-pressed", String(dark));
}
paintTheme();
themeToggle.addEventListener("click", () => {
  const dark = document.documentElement.classList.toggle("dark");
  try {
    localStorage.setItem("guanjia_theme", dark ? "dark" : "light");
  } catch {
    /* 隐私模式：仅本次生效 */
  }
  paintTheme();
});

document.addEventListener("visibilitychange", () => {
  if (initialized && !document.hidden) void refreshQueue();
});
document.addEventListener("pointerdown", event => {
  const target = event.target instanceof Element ? event.target : null;
  if (!target?.closest(".acct-menu")) closeAccountMenus();
  const addListEl = $("#model-add-list");
  if (addListEl && !addListEl.hidden && !target?.closest("#model-add-list, #add-model")) {
    addListEl.hidden = true;
  }
  if (!folderPanel.hidden && !target?.closest("#folder-panel, .folder-btn")) {
    closeFolderPanel();
  }
});
document.addEventListener("keydown", event => {
  if (event.key !== "Escape") return;
  closeAccountMenus();
  const addListEl = $("#model-add-list");
  if (addListEl) addListEl.hidden = true;
  if (!folderPanel.hidden) closeFolderPanel();
});
window.addEventListener("beforeunload", () => { void flushModelSave(); });

if (isLocal) {
  window.addEventListener("hashchange", () => location.reload());
  call("init").then(show).catch(error => setBanner(error.message, true));
} else if (window.parent === window) {
  setBanner(reopenHint, true);
} else {
  const bootTimer = setTimeout(() => {
    if (!initialized) setBanner("未连接管家。" + reopenHint, true);
  }, 7000);
  window.addEventListener("message", event => {
    if (event.source !== window.parent || event.data?.jsonrpc !== "2.0") return;
    const message = event.data;
    const handler = pending.get(message.id);
    if (handler) {
      pending.delete(message.id);
      handler(message);
    } else if (message.method === "ui/notifications/tool-result") {
      clearTimeout(bootTimer);
      Promise.resolve().then(() => show(payload(message.params))).catch(error => setBanner(error.message, true));
    }
  });
  request("ui/initialize", {
    protocolVersion: "2026-01-26",
    appInfo: { name: "guanjia-model-picker", version: "__GUANJIA_APP_VERSION__" },
    appCapabilities: {},
  }, 7000).then(() => {
    notify("ui/notifications/initialized");
    const observer = new ResizeObserver(() => notify("ui/notifications/size-changed", { height: document.documentElement.scrollHeight }));
    observer.observe(document.querySelector("main"));
  }).catch(() => {
    if (!initialized) setBanner("未连接管家。" + reopenHint, true);
  });
}
