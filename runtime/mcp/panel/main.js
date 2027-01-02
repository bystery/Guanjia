async function show(result) {
  if (initialized) return;
  if (!Array.isArray(result?.backends)) throw new Error("未收到 Helm 配置。" + reopenHint);
  initialized = true;
  adoptExecutors(result.executors || []);
  accessState.allowed = Array.isArray(result.sessionAllowed) ? result.sessionAllowed : null;
  host.textContent = executorLabel(result.host) || "本机";
  host.title = "当前宿主";
  backend.replaceChildren();
  for (const value of result.backends) backend.add(new Option(executorLabel(value), value));
  try {
    loginJob = (await call("login", { operation: "active" })).job;
  } catch (error) {
    setBanner(error.message, true);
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
  if (typeof refreshLiveRuns === "function") void refreshLiveRuns(true);
  if (typeof refreshHosts === "function") void refreshHosts(true);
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

/* ---------- 滑块通用：translate3d + width，首次定位无动画 ---------- */
function placeThumb(thumb, btn, animate) {
  if (!btn) return;
  thumb.classList.toggle("no-anim", !animate);
  thumb.style.width = btn.offsetWidth + "px";
  thumb.style.transform = `translate3d(${btn.offsetLeft}px, 0, 0)`;
  if (!animate) requestAnimationFrame(() => thumb.classList.remove("no-anim"));
}

/* ---------- 顶栏胶囊导航滑块：与 .nav-tab.active 解耦（MutationObserver） ---------- */
const navEl = $("#top-nav"), navThumb = navEl.querySelector(".nav-thumb");
const navTabs = [...navEl.querySelectorAll(".nav-tab[role='tab']")];
let navAnimated = false;
function moveThumb() {
  placeThumb(navThumb, navEl.querySelector(".nav-tab.active"), navAnimated);
  navAnimated = true;
}
moveThumb();
new MutationObserver(moveThumb).observe(navEl, { subtree: true, attributes: true, attributeFilter: ["class", "hidden"] });
new ResizeObserver(moveThumb).observe(navEl);
window.addEventListener("resize", moveThumb);
if (document.fonts?.ready) document.fonts.ready.then(moveThumb);

/* ---------- 键盘导航（WAI-ARIA Tabs：方向键即切换 + 聚焦，roving tabindex） ---------- */
function activateTab(tab) {
  if (!tab || tab === navEl.querySelector(".nav-tab.active")) return;
  tab.click(); /* 复用 live.js 的 click→setTab 切换链路 */
  navTabs.forEach(btn => btn.tabIndex = btn === tab ? 0 : -1);
  tab.focus({ preventScroll: true });
}
navEl.addEventListener("keydown", event => {
  const current = navTabs.indexOf(event.target);
  if (current < 0) return;
  const last = navTabs.length - 1;
  let target;
  switch (event.key) {
    case "ArrowRight": target = (current + 1) % navTabs.length; break;
    case "ArrowLeft": target = (current - 1 + navTabs.length) % navTabs.length; break;
    case "Home": target = 0; break;
    case "End": target = last; break;
    default: return;
  }
  event.preventDefault();
  activateTab(navTabs[target]);
});

document.addEventListener("visibilitychange", () => {
  if (initialized && !document.hidden) {
    void refreshQueue();
    if (typeof pingPanelHealth === "function") void pingPanelHealth();
  }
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

window.addEventListener("hashchange", () => location.reload());

/* ---------- 无边框桌面窗（复用 AM 单栏顶栏：拖动区 + 最小化/最大化/关闭） ---------- */
if (document.documentElement.classList.contains("is-frameless")) {
  const sendWin = cmd => { location.href = `helm-win://${cmd}`; };
  document.querySelectorAll(".win-btn[data-win-cmd]").forEach(btn => {
    btn.addEventListener("click", () => sendWin(btn.dataset.winCmd));
  });
  const headerEl = document.querySelector(".app-header");
  if (headerEl) {
    headerEl.addEventListener("mousedown", event => {
      if (event.button !== 0) return;
      if (event.target instanceof Element && event.target.closest("button, a, input, select, nav")) return;
      sendWin("drag");
    });
    headerEl.addEventListener("dblclick", event => {
      if (event.target instanceof Element && event.target.closest("button, a, input, select, nav")) return;
      sendWin("maximize");
    });
  }
}

if (typeof startHealthMonitor === "function") startHealthMonitor();
call("init").then(show).catch(error => {
  setBanner(error.message, true);
  if (typeof pingPanelHealth === "function") void pingPanelHealth();
});
