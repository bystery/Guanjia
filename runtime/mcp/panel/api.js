const $ = selector => document.querySelector(selector);
const executors = new Map();
const backend = $("#backend");
const model = $("#model");
const status = $("#status");
const modelStatus = $("#model-status");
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
const webCards = $("#web-cards");
const cliCards = $("#cli-cards");
const folderPanel = $("#folder-panel");

const reopenHint = "请从当前会话或 MCP 面板重新打开 Helm。";
window.__GUANJIA_APP_VERSION__ = "__GUANJIA_APP_VERSION__";
window.__GUANJIA_PANEL_KEY__ = "__GUANJIA_PANEL_KEY__";
const localKey = window.__GUANJIA_PANEL_KEY__;

let generation = 0;
let rows = [], currentPolicy = null;
let chosenModels = [], modelOptions = new Map();
const pendingSaves = new Map();
let saveTimer, saveTimerBackend, saveChain = Promise.resolve();
let accountRows = [], loginJob = null, initialized = false, curFilter = "all";
let rowFocus = null, accountEditorFocus = null;
let inlineModelId = null, flashAccountKey = "";
const testingAccounts = new Set();
const busyAccounts = new Set();
const refreshing = new Set();

let queueSnap = null;
let queueMax = null;
let queueScaffolds = {};
let queueAccounts = new Map();
let queueConfigSeq = 0, queueWriteBusy = false;
let readinessRows = [], accessState = { allowed: null };
let selectedBackend = "", probed = new Set(), bPaths = new Map();

const STATUS_LABEL = {
  active: "正常",
  exhausted: "用完",
  cooling: "限流",
  invalid: "需登录",
  disabled: "停用",
  unverified: "待核实",
};

function esc(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function setBanner(message, isError = false) {
  status.textContent = message || "";
  status.classList.toggle("is-error", Boolean(message && isError));
}

const TOAST_ICON = {
  success: '<path d="m5 12 5 5L20 7"/>',
  error: '<path d="m7 7 10 10M7 17 17 7"/>',
  info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/>',
};

function showToast(message, type = "success") {
  const kind = type === "warn" ? "info" : type;
  if (!TOAST_ICON[kind]) throw new Error(`showToast: 未知类型 ${type}`);
  const el = document.createElement("div");
  el.className = `toast toast-${kind}`;
  el.setAttribute("role", kind === "error" ? "alert" : "status");
  el.innerHTML = `<div class="toast-icon" aria-hidden="true"><svg viewBox="0 0 24 24">${TOAST_ICON[kind]}</svg></div><div class="toast-body">${esc(message)}</div>`;
  $("#toast-container").append(el);
  setTimeout(() => {
    el.classList.add("out");
    setTimeout(() => el.remove(), 220);
  }, kind === "error" ? 6000 : 3000);
}

function openDialog(dialog) {
  if (!dialog.open) dialog.showModal();
}

document.querySelectorAll("[data-close]").forEach(button => {
  button.addEventListener("click", () => document.getElementById(button.dataset.close).close());
});
document.querySelectorAll("dialog").forEach(dialog => {
  dialog.addEventListener("click", event => {
    const rect = dialog.getBoundingClientRect();
    if (event.target === dialog && (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom)) {
      dialog.close();
    }
  });
});

function setPage(page) {
  $("#model-add-list").hidden = true;
  const dialog = $("#model-dialog");
  if (page === "models") openDialog(dialog);
  else if (dialog.open) dialog.close();
  renderSidebar();
}

async function call(action, args = {}) {
  const timeout = action === "models" || (action === "init" && !args?.backend)
    ? 95000
    : action === "quota-refresh-all" ? 60000
    : action === "account-refresh-token" ? 45000
    : action === "init" ? 30000
    : action === "login" ? 20000
    : 25000;
  if (!localKey) throw new Error("面板链接不完整。" + reopenHint);
  const controller = new AbortController();
  let timedOut = false;
  const timer = timeout === null ? null : setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeout);
  try {
    let response, data;
    try {
      response = await fetch("/api", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Guanjia-Key": localKey },
        body: JSON.stringify({ action, args }),
        signal: controller.signal,
      });
      data = await response.json();
    } catch (err) {
      if (timedOut) throw new Error("请求超时，请稍后重试");
      if (err instanceof SyntaxError) throw new Error("面板返回了无效响应，请重试");
      throw new Error("无法连接本机 Helm。" + reopenHint);
    }
    if (!response.ok) {
      if (response.status === 403 && typeof pingPanelHealth === "function") {
        void pingPanelHealth();
      }
      throw new Error(data.detail || data.error || "面板请求失败");
    }
    return data;
  } finally {
    clearTimeout(timer);
  }
}

async function refreshReadiness(target = backend.value) {
  if (!target) return;
  try {
    const next = await call("init", { backend: target });
    adoptExecutors(next.executors || []);
    if (next.readiness?.length) {
      readinessRows = [
        ...readinessRows.filter(row => !next.readiness.some(entry => entry.id === row.id)),
        ...next.readiness,
      ];
    }
    if (next.queue) adoptQueueSnapshot(next.queue, false);
    if (typeof renderSidebar === "function") renderSidebar();
    if (typeof paintQueue === "function") paintQueue();
  } catch {
    /* 后台刷新失败不阻断当前编辑 */
  }
}

function adoptExecutors(entries) {
  for (const entry of entries) executors.set(entry.id, entry);
}

function executorLabel(id) {
  return executors.get(id)?.label || id;
}

function diagnosticText(row) {
  const reasons = {
    credential_missing: "缺少登录凭据",
    identity_mismatch: "账号身份不符",
    authentication: "登录状态未核实",
    credential_expired: "登录已过期",
    auto_refresh_disabled: "已关闭自动刷新",
    credential_refresh_failed: "凭据续期失败",
    refresh_in_progress: "凭据正在刷新，请稍后重试",
    auth_write_busy: "认证写入繁忙，请稍后重试",
    install: "找不到程序",
    cli: "CLI 执行失败",
    cli_option: "CLI 参数不兼容",
    codec: "认证格式不兼容",
    timeout: "读取超时",
    network: "连接失败",
    response_format: "返回格式不兼容",
    empty: "未返回模型",
    version_unknown: "无法读取产品版本",
    no_credit_balance: "未返回积分余额",
  };
  const message = row?.httpStatus ? `HTTP ${row.httpStatus}` : (reasons[row?.reason] || row?.reason);
  return [
    message,
    row?.exitCode ? `退出码 ${row.exitCode}` : "",
    typeof row?.proxy === "boolean" ? (row.proxy ? "已用代理" : "未用代理") : "",
  ].filter(Boolean).join(" · ");
}
