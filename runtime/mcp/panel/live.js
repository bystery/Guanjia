let activeTab = "accounts";
let liveFilter = "all";
let liveItems = [];
let selectedRunId = "";
let activeDetailTab = "output";
let currentDetail = null;
let lastDetailSig = "";
let pendingDetailRender = null;
let goalExpandedRunId = "";
let hostsMoreOpen = false;
let livePollTimer = null;
let livePollBusy = false;
let liveListSeq = 0;
let liveDetailSeq = 0;
let hostsSeq = 0;
let hostsCache = [];
let healthTimer = null;

const settledDetailCache = new Map();
const detailScrollMap = new Map();

const CLOCK_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>';
const CHECK_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m5 12 4.5 4.5L19 7"/></svg>';
const ALERT_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/><path d="M12 9v4M12 17h.01"/></svg>';
const X_CIRCLE_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="m15 9-6 6M9 9l6 6"/></svg>';
const REFRESH_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 11a8 8 0 0 0-14.6-4.6M4 4v5h5M4 13a8 8 0 0 0 14.6 4.6M20 20v-5h-5"/></svg>';
const CHEVRON_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>';
const TERMINAL_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m4 17 6-6-6-6"/><path d="M12 19h8"/></svg>';
const SPARKLES_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9.9 15.5 8.6 19a.6.6 0 0 1-1.1 0l-1.3-3.5a2 2 0 0 0-1.2-1.2L1.5 13a.6.6 0 0 1 0-1.1l3.5-1.3a2 2 0 0 0 1.2-1.2l1.3-3.5a.6.6 0 0 1 1.1 0l1.3 3.5a2 2 0 0 0 1.2 1.2l3.5 1.3a.6.6 0 0 1 0 1.1l-3.5 1.3a2 2 0 0 0-1.2 1.2z"/><path d="M18 14.5 19 17l2.5 1-2.5 1-1 2.5-1-2.5L14.5 18l2.5-1z"/></svg>';
const COPY_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a2 2 0 0 1 2-2h9"/></svg>';
const DOWN_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v12m0 0 5-5m-5 5-5-5"/></svg>';
const EMPTY_TASK_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="5" width="16" height="14" rx="2.5"/><path d="M8 10h8M8 14h5"/></svg>';
const EMPTY_DIFF_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/><path d="M9 13h6M12 10v6"/></svg>';
const EMPTY_HOSTS_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 7V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v3"/><path d="M6 7h12v5a6 6 0 0 1-12 0z"/><path d="M12 18v3"/></svg>';

function emptyStateHtml(text, iconSvg = EMPTY_TASK_SVG) {
  return `<div class="live-empty-state"><span class="icon-box md is-neutral">${iconSvg}</span><span>${esc(text)}</span></div>`;
}

// Single centred card shown in place of the whole split workbench when no task is listed.
function workbenchEmptyHtml(title, hint) {
  return `<div class="live-empty-card"><span class="icon-box md is-neutral live-empty-icon">${EMPTY_TASK_SVG}</span><strong class="live-empty-title">${esc(title)}</strong><span class="live-empty-hint">${esc(hint)}</span></div>`;
}

// Collapses the split workbench (sidebar + detail shell) into one compact container while the list is empty.
function syncWorkbenchEmpty(isEmpty) {
  const view = $("#view-live");
  const box = $("#live-detail");
  if (!view || !box) return false;
  const empty = isEmpty;
  view.classList.toggle("is-empty", empty);
  box.classList.toggle("live-empty-pane", empty);
  return empty;
}

function emptyHostsHtml(text) {
  return `<div class="hosts-empty-card"><div class="empty"><span class="icon-box md is-neutral">${EMPTY_HOSTS_SVG}</span><span>${esc(text)}</span></div></div>`;
}

function setConnDot(ok, title) {
  const dot = $("#conn-dot");
  if (!dot) return;
  dot.className = ok ? "dot conn-dot ready" : "dot conn-dot error";
  const label = title || (ok ? "面板服务在线" : "面板服务离线");
  dot.title = label;
  dot.setAttribute("aria-label", label);
}

let panelProbeToken = "";
let panelWasOffline = false;
let panelPendingReload = false;

function scheduleSafeReload() {
  if (!document.querySelector("dialog[open]")) {
    location.reload();
    return;
  }
  if (!panelPendingReload) {
    panelPendingReload = true;
    showToast("后台面板服务已重启，关闭当前弹窗后将自动刷新", "info");
    document.querySelectorAll("dialog").forEach(d => {
      d.addEventListener("close", () => {
        if (panelPendingReload && !document.querySelector("dialog[open]")) {
          location.reload();
        }
      }, { once: true });
    });
  }
}

async function pingPanelHealth() {
  try {
    const res = await fetch("/health", { cache: "no-store" });
    const ok = res.status === 204;
    if (ok) {
      const probe = res.headers.get("X-Guanjia-Panel-Probe") || "";
      const instanceChanged = Boolean(panelProbeToken && probe && probe !== panelProbeToken);
      const needsInitReload = !initialized && panelWasOffline;
      if (instanceChanged || needsInitReload) {
        scheduleSafeReload();
        return;
      }
      if (probe) panelProbeToken = probe;
      panelWasOffline = false;
    } else {
      panelWasOffline = true;
    }
    setConnDot(ok, ok ? "面板服务在线" : "面板服务异常");
  } catch {
    panelWasOffline = true;
    setConnDot(false, "面板服务离线");
  }
}

function startHealthMonitor() {
  clearInterval(healthTimer);
  void pingPanelHealth();
  healthTimer = setInterval(() => {
    if (!document.hidden) void pingPanelHealth();
  }, 15000);
}

function fmtDuration(sec) {
  const s = Math.max(0, Number(sec) || 0);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60), r = s % 60;
  if (m < 60) return `${m}m${r ? r + "s" : ""}`;
  return `${Math.floor(m / 60)}h${m % 60}m`;
}

function cwdBase(cwd) {
  const parts = String(cwd || "").split(/[\\/]+/).filter(Boolean);
  return parts.at(-1) || String(cwd || "");
}

function shortRunId(id) {
  const s = String(id || "");
  return s.length > 18 ? `${s.slice(0, 14)}…${s.slice(-4)}` : s;
}

function firstLine(text) {
  const line = String(text || "").split(/\r?\n/).map(s => s.trim()).find(Boolean) || "";
  return line || "（无任务描述）";
}

function backendName(id) {
  if (!id) return "待分配";
  return typeof executorLabel === "function" ? executorLabel(id) : id;
}

function runStateInfo(item) {
  if (item.state === "running") {
    return item.stalled
      ? { kind: "warn", text: "疑似卡顿", flag: "卡顿", alert: "warn" }
      : { kind: "live", text: "运行中", flag: "", alert: "" };
  }
  if (item.state === "queued") return { kind: "queued", text: "排队中", flag: "", alert: "warn" };
  if (item.state === "completed" && item.accepted) return { kind: "done", text: "已完成", flag: "", alert: "" };
  if (item.state === "cancelled") return { kind: "muted", text: "已取消", flag: "", alert: "" };
  if (item.errorCode === "E_WORKCOPY_CONFLICT") return { kind: "warn", text: "合回冲突", flag: "冲突", alert: "err" };
  return { kind: "error", text: item.errorCode || item.state || "失败", flag: "失败", alert: "err" };
}

const RUN_STATE_ICON = {
  live: '<i class="dot ready pulse"></i>',
  queued: CLOCK_SVG,
  done: CHECK_SVG,
  muted: "–",
  warn: ALERT_SVG,
  error: X_CIRCLE_SVG,
};

function renderStateIndicator(st) {
  return `<span class="state-ind is-${st.kind} icon-box sm" role="img" aria-label="${esc(st.text)}" title="${esc(st.text)}">${RUN_STATE_ICON[st.kind] ?? ""}</span>`;
}

function isRunLiveItem(item) {
  return Boolean(item && (item.state === "running" || item.state === "queued"));
}

function filteredLiveItems() {
  return liveItems.filter(item => {
    const live = isRunLiveItem(item);
    if (liveFilter === "live") return live;
    if (liveFilter === "done") return !live;
    return true;
  });
}

function updateLiveCount(liveCount) {
  const countEl = $("#tab-live-count");
  if (!countEl || typeof liveCount !== "number") return;
  countEl.textContent = String(liveCount);
  countEl.hidden = liveCount <= 0;
}

function setTab(tab) {
  activeTab = tab;
  document.querySelectorAll(".nav-tab[data-tab]").forEach(btn => {
    const on = btn.dataset.tab === tab;
    btn.classList.toggle("active", on);
    btn.setAttribute("aria-selected", String(on));
    btn.tabIndex = on ? 0 : -1; /* roving tabindex：鼠标点击与键盘切换保持一致 */
  });
  const accountsLayout = $("#view-accounts");
  const liveView = $("#view-live");
  const hostsView = $("#view-hosts");
  if (accountsLayout) accountsLayout.hidden = tab !== "accounts";
  if (liveView) liveView.hidden = tab !== "live";
  if (hostsView) hostsView.hidden = tab !== "hosts";

  const accountsMeta = $("#accounts-head-meta");
  const hostsMeta = $("#hosts-head-meta");
  if (accountsMeta) accountsMeta.hidden = tab !== "accounts";
  if (hostsMeta) hostsMeta.hidden = tab !== "hosts";

  const pageTitle = $("#page-title");
  if (pageTitle) {
    pageTitle.textContent = tab === "live" ? "任务" : tab === "hosts" ? "宿主" : "连接与账号";
  }
  clearInterval(livePollTimer);
  livePollTimer = null;
  if (tab === "live") {
    void refreshLiveRuns();
    livePollTimer = setInterval(() => {
      if (!document.hidden && activeTab === "live" && !livePollBusy) void refreshLiveRuns(true);
    }, 2500);
  } else if (tab === "hosts") {
    void refreshHosts();
  }
}

function buildLiveItemMarkup(item) {
  const st = runStateInfo(item);
  const metaParts = [backendName(item.backend), cwdBase(item.cwd), item.model].filter(Boolean);
  const timeHtml = `<span class="live-item-time">${esc(fmtDuration(item.elapsedSeconds))}</span>`;
  const flagHtml = st.flag
    ? `<span class="live-flag ${st.alert === "err" ? "err" : "warn"}">${esc(st.flag)}</span>`
    : "";
  const filesHtml = item.changedCount
    ? `<span class="live-item-files">${item.changedCount} 文件</span>`
    : "";
  return {
    st,
    sig: `${st.kind}|${st.flag}|${item.goal || item.runId}|${metaParts.join("·")}|${item.elapsedSeconds}|${item.changedCount || 0}`,
    html: `${renderStateIndicator(st)}`
      + `<span class="live-item-main"><span class="live-item-goal" title="${esc(item.goal || item.runId)}">${esc(item.goal || item.runId)}</span>`
      + `<span class="live-item-meta">${esc(metaParts.join(" · "))}</span></span>`
      + `<span class="live-item-trail">${timeHtml}${flagHtml}${filesHtml}</span>`,
  };
}

function renderLiveList() {
  const list = $("#live-list");
  if (!list) return;
  const filtered = filteredLiveItems();
  updateLiveFilterCounts();
  syncLivePicker();
  if (syncWorkbenchEmpty(liveItems.length === 0)) {
    setLivePickerOpen(false);
    // Zero tasks at all: sidebar is hidden by CSS (.is-empty) and the single empty card lives in #live-detail.
    // A filter with no matches keeps the sidebar so the chips remain reachable.
    list.replaceChildren();
    return;
  }

  const liveGroup = filtered.filter(isRunLiveItem);
  const doneGroup = filtered.filter(i => !isRunLiveItem(i));
  const useGroups = liveFilter === "all" && liveGroup.length > 0 && doneGroup.length > 0;
  const ordered = useGroups ? [...liveGroup, ...doneGroup] : filtered;

  const existingItems = new Map();
  list.querySelectorAll(".live-item[data-run-id]").forEach(el => {
    existingItems.set(el.dataset.runId, el);
  });
  const existingHeaders = new Map();
  list.querySelectorAll(".live-group-label[data-group]").forEach(el => {
    existingHeaders.set(el.dataset.group, el);
  });
  const keepIds = new Set(ordered.map(item => item.runId));
  for (const [id, el] of existingItems) {
    if (!keepIds.has(id)) el.remove();
  }
  if (!useGroups) {
    for (const el of existingHeaders.values()) el.remove();
  }

  const sequence = [];
  if (useGroups) {
    let hLive = existingHeaders.get("live");
    if (!hLive) {
      hLive = document.createElement("div");
      hLive.className = "live-group-label";
      hLive.dataset.group = "live";
      hLive.innerHTML = `<span class="live-group-bar"></span>进行中<span class="live-group-count">${liveGroup.length}</span>`;
    }
    hLive.querySelector(".live-group-count").textContent = String(liveGroup.length);
    sequence.push(hLive);
    for (const item of liveGroup) sequence.push({ item });
    let hDone = existingHeaders.get("done");
    if (!hDone) {
      hDone = document.createElement("div");
      hDone.className = "live-group-label";
      hDone.dataset.group = "done";
      hDone.innerHTML = `<span class="live-group-bar"></span>已结束<span class="live-group-count">${doneGroup.length}</span>`;
    }
    hDone.querySelector(".live-group-count").textContent = String(doneGroup.length);
    sequence.push(hDone);
    for (const item of doneGroup) sequence.push({ item });
  } else {
    for (const item of ordered) sequence.push({ item });
  }

  let anchor = null;
  for (const entry of sequence) {
    let el;
    if (entry.item) {
      const item = entry.item;
      const { st, sig, html } = buildLiveItemMarkup(item);
      el = existingItems.get(item.runId);
      if (!el) {
        el = document.createElement("button");
        el.type = "button";
        el.className = "live-item";
        el.dataset.runId = item.runId;
        el.dataset.sig = sig;
        el.innerHTML = html;
      } else if (el.dataset.sig !== sig) {
        el.dataset.sig = sig;
        el.innerHTML = html;
      }
      el.classList.toggle("active", item.runId === selectedRunId);
      el.classList.toggle("is-done", st.kind === "done" || st.kind === "muted");
      el.classList.toggle("is-alert", st.alert === "err");
    } else {
      el = entry;
    }
    const desiredNext = anchor ? anchor.nextSibling : list.firstChild;
    if (el !== desiredNext) {
      list.insertBefore(el, desiredNext);
    }
    anchor = el;
  }
}

function updateLiveFilterCounts() {
  const counts = { all: liveItems.length, live: 0, done: 0 };
  for (const item of liveItems) counts[isRunLiveItem(item) ? "live" : "done"] += 1;
  document.querySelectorAll(".chip[data-live-filter]").forEach(chip => {
    const countEl = chip.querySelector(".chip-count");
    if (!countEl) return;
    const text = String(counts[chip.dataset.liveFilter] ?? 0);
    if (countEl.textContent !== text) countEl.textContent = text;
  });
}

// Narrow-window task picker: the sidebar collapses into one trigger row that mirrors the current task.
let livePickerOpen = false;

function syncLivePicker() {
  const trigger = $("#live-task-trigger");
  if (!trigger) return;
  const item = liveItems.find(i => i.runId === selectedRunId) || null;
  const st = item ? runStateInfo(item) : null;
  const stateEl = $("#live-task-trigger-state");
  if (stateEl) stateEl.innerHTML = st ? renderStateIndicator(st) : "";
  const nameEl = $("#live-task-trigger-name");
  if (nameEl) nameEl.textContent = item ? (item.goal || item.runId) : (liveItems.length ? "当前筛选下没有任务" : "暂无任务");
  const metaEl = $("#live-task-trigger-meta");
  if (metaEl) metaEl.textContent = item ? [backendName(item.backend), cwdBase(item.cwd), item.model].filter(Boolean).join(" · ") : "";
  trigger.setAttribute("aria-expanded", String(livePickerOpen));
}

function setLivePickerOpen(open) {
  livePickerOpen = open;
  $("#view-live")?.classList.toggle("is-picker-open", open);
  syncLivePicker();
}

function syncLiveFilterChips() {
  document.querySelectorAll(".chip[data-live-filter]").forEach(chip => {
    const on = chip.dataset.liveFilter === liveFilter;
    chip.classList.toggle("active", on);
    chip.setAttribute("aria-pressed", String(on));
  });
}

function formatLiveProgress(progress) {
  if (!progress || typeof progress !== "object") return "";
  const parts = [];
  if (progress.queuePosition != null) parts.push(`排队位次 #${progress.queuePosition}`);
  if (progress.stage) parts.push(String(progress.stage));
  if (progress.requestAccepted === true) parts.push("已受理");
  if (progress.event) parts.push(String(progress.event));
  return parts.join(" · ");
}

function decodeGitQuotedPath(raw) {
  let s = String(raw || "").trim();
  if (s.startsWith('"') && s.endsWith('"') && s.length >= 2) {
    const inner = s.slice(1, -1);
    const bytes = [];
    for (let i = 0; i < inner.length; i++) {
      if (inner[i] === "\\" && i + 1 < inner.length) {
        const oct = /^[0-7]{3}/.exec(inner.slice(i + 1));
        if (oct) {
          bytes.push(parseInt(oct[0], 8));
          i += 3;
          continue;
        }
        const escMap = { n: 10, r: 13, t: 9, b: 8, f: 12, "\\": 92, '"': 34 };
        const next = inner[i + 1];
        if (next in escMap) {
          bytes.push(escMap[next]);
          i += 1;
          continue;
        }
      }
      for (const b of new TextEncoder().encode(inner[i])) bytes.push(b);
    }
    s = new TextDecoder("utf-8", { fatal: false }).decode(new Uint8Array(bytes));
  }
  return s;
}

function stripDiffPrefix(raw, expectedPrefix = "") {
  const decoded = decodeGitQuotedPath(raw);
  if (expectedPrefix && decoded.startsWith(expectedPrefix)) return decoded.slice(expectedPrefix.length);
  return decoded.replace(/^[ab]\//, "");
}

function parseDiffGitHeader(line) {
  const rest = line.slice(11);
  const readToken = start => {
    let i = start;
    while (i < rest.length && rest[i] === " ") i++;
    if (i >= rest.length) return { token: "", next: i };
    if (rest[i] === '"') {
      let j = i + 1;
      while (j < rest.length) {
        if (rest[j] === "\\" && j + 1 < rest.length) { j += 2; continue; }
        if (rest[j] === '"') { j++; break; }
        j++;
      }
      return { token: rest.slice(i, j), next: j };
    }
    const nextIdx = rest.indexOf(" b/", i);
    if (start === 0 && nextIdx > i) {
      return { token: rest.slice(i, nextIdx), next: nextIdx + 1 };
    }
    return { token: rest.slice(i), next: rest.length };
  };
  const first = readToken(0);
  const second = readToken(first.next);
  return second.token ? stripDiffPrefix(second.token, "b/") : stripDiffPrefix(first.token, "a/");
}

function splitFilePath(relPath) {
  const clean = String(relPath || "").trim();
  const slash = clean.lastIndexOf("/");
  if (slash < 0) return { dir: "", name: clean };
  return { dir: clean.slice(0, slash + 1), name: clean.slice(slash + 1) };
}

function parseUnifiedDiff(text) {
  const rawText = String(text || "").replace(/\r\n/g, "\n").replace(/\n$/, "");
  if (!rawText) return { files: [], preamble: [] };
  const lines = rawText.split("\n");
  const files = [];
  const preamble = [];
  let cur = null;
  let inHunk = false;
  let inBinary = false;
  let oldNo = 0;
  let newNo = 0;

  const startFile = path => {
    cur = { path: path || "", adds: 0, dels: 0, rows: [], renameFrom: "", renameTo: "", isBinary: false, isFragment: false };
    files.push(cur);
    inHunk = false;
    inBinary = false;
    oldNo = 0;
    newNo = 0;
    return cur;
  };

  for (const line of lines) {
    if (line.startsWith("diff --git ")) {
      startFile(parseDiffGitHeader(line));
      continue;
    }
    if (!cur) {
      if (line.startsWith("@@ ")) {
        startFile("片段").isFragment = true;
      } else if (line.startsWith("+++ ")) {
        const rawTarget = decodeGitQuotedPath(line.slice(4).trim());
        const target = rawTarget === "/dev/null" ? "" : stripDiffPrefix(rawTarget, "b/");
        startFile(target || "片段");
        continue;
      } else if (line.startsWith("--- ")) {
        continue;
      } else {
        if (line.trim()) preamble.push(line);
        continue;
      }
    }

    if (inBinary) continue;

    if (!inHunk) {
      if (line.startsWith("rename from ")) {
        cur.renameFrom = decodeGitQuotedPath(line.slice(12));
        continue;
      }
      if (line.startsWith("rename to ")) {
        cur.renameTo = decodeGitQuotedPath(line.slice(10));
        if (cur.renameTo) cur.path = cur.renameTo;
        continue;
      }
      if (line === "GIT binary patch" || (line.startsWith("Binary files ") && line.endsWith(" differ"))) {
        cur.isBinary = true;
        inBinary = true;
        continue;
      }
      if (
        line.startsWith("index ")
        || line.startsWith("old mode ")
        || line.startsWith("new mode ")
        || line.startsWith("new file mode ")
        || line.startsWith("deleted file mode ")
        || line.startsWith("similarity index ")
        || line.startsWith("dissimilarity index ")
        || line.startsWith("copy from ")
        || line.startsWith("copy to ")
        || line.startsWith("--- ")
      ) {
        continue;
      }
      if (line.startsWith("+++ ")) {
        const rawTarget = decodeGitQuotedPath(line.slice(4).trim());
        if (rawTarget && rawTarget !== "/dev/null") cur.path = stripDiffPrefix(rawTarget, "b/");
        continue;
      }
    }

    if (line.startsWith("@@ ")) {
      inHunk = true;
      const m = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)$/.exec(line);
      if (m) {
        oldNo = Number(m[1]);
        newNo = Number(m[2]);
      }
      const ctx = m && m[3] ? m[3].trim() : "";
      const label = m ? `@@ -${m[1]} +${m[2]} @@${ctx ? " " + ctx : ""}` : line;
      cur.rows.push({ kind: "hunk", text: label });
      continue;
    }

    if (!inHunk) continue;

    if (line.startsWith("+")) {
      cur.adds += 1;
      cur.rows.push({ kind: "add", oldNo: "", newNo: newNo ? String(newNo++) : "", sign: "+", code: line.slice(1) });
    } else if (line.startsWith("-")) {
      cur.dels += 1;
      cur.rows.push({ kind: "del", oldNo: oldNo ? String(oldNo++) : "", newNo: "", sign: "-", code: line.slice(1) });
    } else if (line.startsWith("\\ No newline")) {
      cur.rows.push({ kind: "hunk", text: line });
    } else {
      const textCode = line.startsWith(" ") ? line.slice(1) : line;
      cur.rows.push({
        kind: "ctx",
        oldNo: oldNo ? String(oldNo++) : "",
        newNo: newNo ? String(newNo++) : "",
        sign: " ",
        code: textCode,
      });
    }
  }
  return {
    files: files.filter(f => f.rows.length > 0 || f.isBinary || f.renameTo),
    preamble,
  };
}

function renderDiffBlocks(text, { totalFiles = 0, truncated = false } = {}) {
  const { files, preamble } = parseUnifiedDiff(text);
  if (!files.length && !preamble.length) return null;
  let totalAdds = 0;
  let totalDels = 0;
  for (const f of files) {
    totalAdds += f.adds;
    totalDels += f.dels;
  }
  const realFiles = files.filter(f => !f.isFragment);
  const fileCount = totalFiles > 0 ? totalFiles : realFiles.length;
  const countLabel = fileCount > 0
    ? `${fileCount} 个改动文件${truncated ? "（尾部片段）" : ""}`
    : "补丁片段";
  const summaryHtml = files.length
    ? `<div class="diff-summary-row">`
      + `<span class="diff-summary-label">${esc(countLabel)}</span>`
      + `<span class="diff-summary-stats"><span class="diff-stat-add">+${totalAdds}</span><span class="diff-stat-del">-${totalDels}</span></span>`
      + `</div>`
    : "";
  const preambleHtml = preamble.length
    ? `<pre class="diff-stat">${esc(preamble.join("\n"))}</pre>`
    : "";
  const nav = [];
  const cardsHtml = files.map((f, idx) => {
    const fp = splitFilePath(f.path);
    const statParts = [];
    if (f.adds) statParts.push(`<span class="diff-stat-add">+${f.adds}</span>`);
    if (f.dels) statParts.push(`<span class="diff-stat-del">-${f.dels}</span>`);
    if (!f.isFragment) nav.push({ idx, name: fp.name, dir: fp.dir, adds: f.adds, dels: f.dels });
    let bodyHtml = "";
    const renameBanner = (f.renameFrom && f.renameTo && f.renameFrom !== f.renameTo)
      ? `<div class="diff-file-note mono">${esc(f.renameFrom)} → ${esc(f.renameTo)}</div>`
      : "";
    if (f.isBinary) {
      bodyHtml = renameBanner + `<div class="diff-file-note">二进制文件已变更</div>`;
    } else if (f.rows.length) {
      const rowsHtml = f.rows.map(r => {
        if (r.kind === "hunk") return `<div class="diff-row is-hunk">${esc(r.text)}</div>`;
        return `<div class="diff-row is-${r.kind}">`
          + `<span class="diff-ln">${r.oldNo}</span>`
          + `<span class="diff-ln">${r.newNo}</span>`
          + `<span class="diff-sign">${r.sign}</span>`
          + `<span class="diff-code">${esc(r.code) || " "}</span>`
          + `</div>`;
      }).join("");
      bodyHtml = renameBanner + `<div class="diff-table">${rowsHtml}</div>`;
    } else if (renameBanner) {
      bodyHtml = renameBanner;
    }
    const titleHtml = f.isFragment
      ? `<span class="diff-file-dir">截断片段（前序文件头已省略）</span>`
      : `<span class="diff-file-dir">${esc(fp.dir)}</span><span class="diff-file-name">${esc(fp.name)}</span>`;
    return `<div class="diff-file-card" data-file-idx="${idx}">`
      + `<div class="diff-file-head">`
      + `<span class="diff-file-path" title="${esc(f.path)}">${titleHtml}</span>`
      + `<span class="diff-file-stat">${statParts.join("")}</span>`
      + `</div>`
      + bodyHtml
      + `</div>`;
  }).join("");
  const baseCounts = new Map();
  for (const f of nav) baseCounts.set(f.name, (baseCounts.get(f.name) || 0) + 1);
  const pillsHtml = nav.length > 1
    ? `<div class="diff-jump-bar" role="navigation" aria-label="跳转到改动文件">${nav.map(f => {
      const pillLabel = (baseCounts.get(f.name) || 0) > 1 && f.dir ? (f.dir + f.name) : f.name;
      return `<button type="button" class="diff-jump-pill" data-file-idx="${f.idx}" title="${esc(f.dir + f.name)}">`
        + `<span class="diff-jump-name">${esc(pillLabel)}</span>`
        + `<span class="diff-jump-stat"><span class="diff-stat-add">+${f.adds}</span><span class="diff-stat-del">-${f.dels}</span></span>`
        + `</button>`;
    }).join("")}</div>`
    : "";
  return { html: pillsHtml + preambleHtml + summaryHtml + cardsHtml, renderedPaths: new Set(realFiles.map(f => f.path)) };
}

function detailDiffSummary(detail) {
  if (detail.isLive) {
    const lg = detail.liveGit;
    if (!lg) return { count: 0, hasConflict: false };
    const count = typeof lg.changedCount === "number"
      ? lg.changedCount
      : (lg.status ? lg.status.split(/\r?\n/).filter(Boolean).length : 0);
    return { count, hasConflict: false };
  }
  const ws = detail.workspace;
  const files = ws?.changedFiles || [];
  const hasConflict = Boolean(detail.conflictDiff || ws?.hasConflictDiff || (ws?.conflictFiles && ws.conflictFiles.length));
  return { count: files.length, hasConflict };
}

function renderDetailBody(detail) {
  if (activeDetailTab === "diff") {
    if (detail.diffLoaded === false) {
      return `<div class="live-empty-state is-loading"><span class="dot ready pulse"></span><span>正在读取文件改动…</span></div>`;
    }
    if (detail.isLive) {
      const lg = detail.liveGit;
      if (!lg) return `<div class="empty">只读任务或工作副本尚未就绪</div>`;
      const parts = [];
      if (lg.error) parts.push(`<div class="diff-banner">${esc(lg.error)}</div>`);
      const parsed = lg.diff
        ? renderDiffBlocks(lg.diff, { totalFiles: lg.changedCount || 0, truncated: Boolean(lg.diffTruncated) })
        : null;
      const renderedPaths = parsed ? parsed.renderedPaths : new Set();
      // Only show files from status that are NOT already rendered in the unified diff (e.g. newly created untracked files).
      const statusEntries = (lg.status || "").split(/\r?\n/).map(s => s.trim()).filter(Boolean).map(line => {
        const sp = line.indexOf(" ");
        return sp > 0 ? { code: line.slice(0, sp), path: line.slice(sp + 1).trim() } : { code: "M", path: line };
      }).filter(e => !renderedPaths.has(e.path));
      if (statusEntries.length) {
        parts.push(`<div class="diff-extra-files">${statusEntries.map(e =>
          `<span class="badge badge-off"><b class="diff-extra-code">${esc(e.code)}</b>${esc(e.path)}</span>`
        ).join("")}</div>`);
      }
      if (parsed) {
        parts.push(parsed.html);
        if (lg.diffTruncated) parts.push(`<div class="live-trunc">已截断，仅展示尾部改动</div>`);
      } else if (lg.diffStat) {
        parts.push(`<pre class="diff-stat">${esc(lg.diffStat)}</pre>`);
      }
      if (!parts.length) return emptyStateHtml("尚未产生文件改动", EMPTY_DIFF_SVG);
      return `<div class="diff-stack">${parts.join("")}</div>`;
    }
    const ws = detail.workspace;
    const files = ws?.changedFiles || [];
    const parts = [];
    if (detail.conflictDiff) {
      parts.push(`<div class="diff-banner">合回存在冲突，已保留冲突 diff，未覆盖本地文件</div>`);
    }
    const diffText = detail.conflictDiff || detail.diff || "";
    const truncated = detail.conflictDiff ? detail.conflictDiffTruncated : detail.diffTruncated;
    const parsed = diffText
      ? renderDiffBlocks(diffText, { totalFiles: files.length, truncated: Boolean(truncated) })
      : null;
    const renderedPaths = parsed ? parsed.renderedPaths : new Set();
    const extraFiles = files.filter(f => !renderedPaths.has(f));
    if (extraFiles.length) {
      parts.push(`<div class="diff-extra-files">${extraFiles.map(f => `<span class="badge badge-off">${esc(f)}</span>`).join("")}</div>`);
    }
    if (parsed) {
      parts.push(parsed.html);
      if (truncated) parts.push(`<div class="live-trunc">已截断，仅展示尾部改动</div>`);
    } else if (ws?.taskSummary) {
      parts.push(`<pre class="diff-stat">${esc(ws.taskSummary)}</pre>`);
    }
    if (!parts.length) return emptyStateHtml("无文件改动", EMPTY_DIFF_SVG);
    return `<div class="diff-stack">${parts.join("")}</div>`;
  }

  const parts = [];
  if (detail.reply) {
    parts.push(`<div class="live-terminal"><pre class="live-stream">${esc(detail.reply)}</pre>${detail.replyTruncated ? `<div class="live-trunc">已截断，仅展示尾部输出（共 ${detail.replyChars} 字）</div>` : ""}</div>`);
  } else if (detail.replyReadError) {
    parts.push(`<div class="live-empty-state is-error"><span class="icon-box md is-danger">${X_CIRCLE_SVG}</span><span>读取输出失败：${esc(detail.replyReadError.code || detail.replyReadError.detail || "")}</span></div>`);
  } else {
    const progress = detail.isLive ? formatLiveProgress(detail.progress) : "";
    parts.push(emptyStateHtml(detail.isLive ? (progress || "等待执行者输出…") : "无文本输出"));
  }
  const checks = detail.checks || [];
  if (checks.length) {
    parts.push(`<div class="live-checks-bar">${checks.map(c =>
      `<span class="live-check-item badge ${c.pass ? "badge-ok" : "badge-danger"}" title="${esc(c.detail || "")}"><i>${c.pass ? "✓" : "✗"}</i><span>${esc(c.name || "")}</span></span>`
    ).join("")}</div>`);
  }
  return parts.join("");
}

function hasTextSelectionInside(container) {
  const sel = window.getSelection?.();
  if (!sel || sel.isCollapsed || !sel.toString()) return false;
  const anchor = sel.anchorNode;
  return Boolean(anchor && container.contains(anchor));
}

function computeDetailSig(detail) {
  const diffMeta = detailDiffSummary(detail);
  const bodyKey = activeDetailTab === "diff"
    ? [
      detail.diffLoaded ? "1" : "0",
      detail.liveGit?.status || "",
      detail.liveGit?.diffStat || "",
      detail.liveGit?.diff || "",
      detail.liveGit?.error || "",
      detail.workspace?.taskSummary || "",
      (detail.workspace?.changedFiles || []).join(","),
      detail.diff || "",
      detail.conflictDiff || "",
    ].join("\x1f")
    : [
      detail.replyChars || 0,
      detail.reply || "",
      detail.replyTruncated ? "1" : "0",
      detail.replyReadError?.code || "",
      detail.replyReadError?.detail || "",
      formatLiveProgress(detail.progress),
      (detail.checks || []).map(c => `${c.name}:${c.pass ? 1 : 0}:${c.detail || ""}`).join("\x1e"),
    ].join("\x1f");
  return [
    detail.runId,
    activeDetailTab,
    detail.state,
    detail.isLive ? "1" : "0",
    detail.stalled ? "1" : "0",
    detail.errorCode || "",
    detail.backend || "",
    detail.model || "",
    detail.goal || "",
    diffMeta.count,
    diffMeta.hasConflict ? "1" : "0",
    bodyKey,
  ].join("\x1d");
}

function saveCurrentScroll() {
  const box = $("#live-detail");
  const body = box?.dataset.runId ? detailBodyEl : null;
  if (!body) return;
  if (activeDetailTab === "diff" && box.dataset.diffLoaded === "0") return;
  detailScrollMap.set(`${box.dataset.runId}:${activeDetailTab}`, body.scrollTop);
}

// Any deliberate user scroll cancels an in-flight "jump to latest" or pill-click pin.
function cancelJumpLatestOnUserScroll() {
  jumpLatestActive = false;
  diffJumpLockIdx = null;
}

let lastDetailHeadHtml = "";
let segObserver = null;
let segWatched = null;
// Fixed detail nodes kept alive across Output <-> Diff switches for the same run.
let detailHeadEl = null;
let detailBodyEl = null;
// True while "跳到最新" is smooth-scrolling, so a poll repaint resumes to the bottom instead of restoring the old offset.
let jumpLatestActive = false;
// Pinned file index after clicking a diff jump pill; released once the user manually scrolls.
let diffJumpLockIdx = null;

// Keeps the sliding thumb under the active segment. Returns the thumb so the
// caller can keep the instance alive across full pane re-renders.
function layoutSegmentedThumb(seg) {
  if (!seg) return null;
  let thumb = seg.querySelector(".seg-thumb");
  if (!thumb) {
    thumb = document.createElement("span");
    thumb.className = "seg-thumb";
    thumb.setAttribute("aria-hidden", "true");
    seg.prepend(thumb);
  }
  const active = seg.querySelector(".seg-btn.active");
  if (!active) {
    thumb.hidden = true;
    return thumb;
  }
  thumb.hidden = false;
  thumb.style.width = `${active.offsetWidth}px`;
  thumb.style.transform = `translate3d(${active.offsetLeft - seg.clientLeft}px, 0, 0)`;
  return thumb;
}

function watchSegmented(seg) {
  if (!seg) return;
  if (segWatched !== seg) {
    segObserver?.disconnect();
    segObserver = new ResizeObserver(() => layoutSegmentedThumb(seg));
    segObserver.observe(seg);
    segWatched = seg;
  }
  layoutSegmentedThumb(seg);
}

function syncDetailSeg(box) {
  box.querySelectorAll(".seg-btn[data-detail-tab]").forEach(btn => {
    const on = btn.dataset.detailTab === activeDetailTab;
    btn.classList.toggle("active", on);
    btn.setAttribute("aria-selected", String(on));
  });
}

function prefersReducedMotion() {
  return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

function isNearBottom(body) {
  return body.scrollHeight - body.scrollTop - body.clientHeight < 36;
}

// "跳到最新" only exists for a scrollable Output view whose tail is out of sight.
function syncJumpLatest() {
  const btn = $("#live-jump-latest");
  const body = detailBodyEl;
  if (!btn || !body) return;
  const nearBottom = isNearBottom(body);
  if (nearBottom) jumpLatestActive = false;
  const show = activeDetailTab === "output" && body.scrollHeight > body.clientHeight && !nearBottom;
  btn.classList.toggle("is-visible", show);
  btn.tabIndex = show ? 0 : -1;
  btn.setAttribute("aria-hidden", String(!show));
}

function scrollBodyTo(body, top, { instant = false } = {}) {
  const behavior = instant || prefersReducedMotion() ? "auto" : "smooth";
  body.scrollTo({ top, behavior });
}

// Highlight the pill of the file block currently in view. With `idx` it pins that file (pill click);
// without it, it follows scroll (unless a pill click pin is still active until manual user scroll).
function syncActiveDiffPill(idx) {
  const body = detailBodyEl;
  if (!body) return;
  const pills = body.querySelectorAll(".diff-jump-pill[data-file-idx]");
  if (!pills.length) return;
  let current = idx;
  if (current === undefined) {
    if (diffJumpLockIdx !== null) {
      current = diffJumpLockIdx;
    } else {
      const barH = body.querySelector(".diff-jump-bar")?.getBoundingClientRect().height ?? 0;
      const probe = body.getBoundingClientRect().top + barH + 10;
      for (const card of body.querySelectorAll(".diff-file-card[data-file-idx]")) {
        if (card.getBoundingClientRect().top <= probe) current = Number(card.dataset.fileIdx);
      }
      if (current === undefined) current = Number(pills[0].dataset.fileIdx);
    }
  }
  let activePill = null;
  pills.forEach(p => {
    const on = Number(p.dataset.fileIdx) === current;
    p.classList.toggle("is-active", on);
    if (on) {
      p.setAttribute("aria-current", "true");
      activePill = p;
    } else {
      p.removeAttribute("aria-current");
    }
  });
  if (activePill) {
    activePill.scrollIntoView({ inline: "nearest", block: "nearest" });
  }
}

function renderLiveDetail(detail) {
  const box = $("#live-detail");
  if (!box) return;
  currentDetail = detail || null;
  if (!detail) {
    lastDetailSig = "";
    lastDetailHeadHtml = "";
    pendingDetailRender = null;
    detailHeadEl = null;
    detailBodyEl = null;
    box.dataset.runId = "";
    box.dataset.diffLoaded = "1";
    if (box.classList.contains("live-empty-pane")) {
      box.innerHTML = liveItems.length
        ? workbenchEmptyHtml("当前筛选下没有任务", "切换到「全部」查看进行中或已结束的任务")
        : workbenchEmptyHtml("暂无任务", "在宿主中下发任务后，运行进度、输出与文件改动会在这里实时展示");
    } else {
      box.innerHTML = emptyStateHtml("从任务列表选择一个任务查看输出与改动");
    }
    return;
  }

  const timeText = fmtDuration(detail.elapsedSeconds)
    + (detail.isLive && detail.quietSeconds >= 5 ? ` · 静默 ${fmtDuration(detail.quietSeconds)}` : "");
  const sig = computeDetailSig(detail);
  const sameRun = box.dataset.runId === detail.runId;
  const sameTab = box.dataset.detailTab === activeDetailTab;

  if (sameRun && sameTab && sig === lastDetailSig) {
    pendingDetailRender = null;
    const timeEl = box.querySelector(".live-head-time");
    if (timeEl && timeEl.textContent !== timeText) timeEl.textContent = timeText;
    return;
  }

  // If the user is actively selecting text inside the same run/tab, defer full render until selection clears.
  if (sameRun && sameTab && hasTextSelectionInside(box)) {
    pendingDetailRender = detail;
    const timeEl = box.querySelector(".live-head-time");
    if (timeEl && timeEl.textContent !== timeText) timeEl.textContent = timeText;
    return;
  }
  pendingDetailRender = null;

  const prevBody = sameRun && sameTab && detailBodyEl ? detailBodyEl : null;
  const prevScrollTop = prevBody ? prevBody.scrollTop : null;
  const wasNearBottom = prevBody ? isNearBottom(prevBody) : false;

  const st = runStateInfo(detail);
  const headParts = [backendName(detail.backend), detail.model || ""].filter(Boolean);
  const diffMeta = detailDiffSummary(detail);
  const diffCount = diffMeta.count > 0 ? `<span class="seg-count">${diffMeta.count}</span>` : "";
  const conflictDot = diffMeta.hasConflict ? `<i class="seg-dot" title="合回冲突"></i>` : "";
  const goalOpen = goalExpandedRunId === detail.runId;

  const ctxItems = [
    `<span class="mono" title="${esc(detail.cwd)}">${esc(cwdBase(detail.cwd))}</span>`,
    `<span class="live-head-time mono"></span>`,
    `<span class="mono" title="${esc(detail.runId)}">${esc(shortRunId(detail.runId))}</span>`,
  ];
  if (st.alert === "err") ctxItems.push(`<span class="ctx-alert">${esc(st.text)}</span>`);
  else if (st.alert === "warn") ctxItems.push(`<span class="ctx-warn">${esc(st.text)}</span>`);

  const rawGoal = String(detail.goal || "").trim();
  const goalCollapsible = rawGoal.includes("\n") || rawGoal.length > 90;
  const goalBlock = goalCollapsible
    ? `<details class="live-goal-bar"${goalOpen ? " open" : ""}><summary>${CHEVRON_SVG}<span class="live-goal-summary-text">${esc(firstLine(rawGoal))}</span></summary><div class="live-goal-full">${esc(rawGoal)}</div></details>`
    : `<div class="live-goal-single">${esc(rawGoal || "（无任务描述）")}</div>`;

  // The header never depends on the active tab: segment state is applied by syncDetailSeg, so the
  // header (and its segmented thumb) stays the same DOM node across Output <-> Diff switches and the
  // thumb glides via its CSS transform transition instead of being re-created. The elapsed-time text
  // is written after mounting and never takes part in the identity compare, so a live task whose
  // clock ticks every poll keeps the same header (and thumb) node too.
  const headHtml = `<div class="pane-head">`
    + `<div class="live-head-title-wrap">`
    + `<div class="live-head-title-row">${renderStateIndicator(st)}<h2>${esc(headParts.join(" · "))}</h2></div>`
    + `<div class="live-head-meta">${ctxItems.join('<span class="sep">·</span>')}</div>`
    + `</div>`
    + `<div class="pane-actions">`
    + `<div class="seg" role="tablist" aria-label="任务详情视图">`
    + `<button type="button" class="seg-btn" role="tab" data-detail-tab="output">输出</button>`
    + `<button type="button" class="seg-btn" role="tab" data-detail-tab="diff">改动${diffCount}${conflictDot}</button>`
    + `</div>`
    + `<button type="button" class="btn-icon" data-detail-refresh="1" aria-label="刷新任务详情" title="刷新任务详情">${REFRESH_SVG}</button>`
    + `</div></div>`
    + `<div class="rule"></div>`
    + goalBlock;

  lastDetailSig = sig;
  box.dataset.runId = detail.runId;
  box.dataset.detailTab = activeDetailTab;
  box.dataset.diffLoaded = detail.diffLoaded === false ? "0" : "1";

  const headChanged = !(sameRun && detailHeadEl && headHtml === lastDetailHeadHtml);
  if (headChanged) {
    box.innerHTML = `<div class="live-head">${headHtml}</div>`
      + `<div class="live-body"></div>`
      + `<button type="button" class="live-jump-latest" id="live-jump-latest" aria-label="跳到最新输出">${DOWN_SVG}<span>跳到最新</span></button>`;
    detailHeadEl = box.querySelector(".live-head");
    detailBodyEl = box.querySelector(".live-body");
  }
  detailHeadEl.querySelector(".live-head-time").textContent = timeText;
  // Body pane carries its view as a state class so Output / Diff can be themed independently.
  detailBodyEl.className = `live-body is-${activeDetailTab}`;
  detailBodyEl.innerHTML = renderDetailBody(detail);
  syncDetailSeg(box);
  lastDetailHeadHtml = headHtml;
  const nextBody = detailBodyEl;
  if (!(activeDetailTab === "diff" && detail.diffLoaded === false)) {
    const scrollKey = `${detail.runId}:${activeDetailTab}`;
    // A "jump to latest" in flight (smooth scrolling) survives the repaint and resumes to the new bottom.
    const jumpingToLatest = jumpLatestActive && activeDetailTab === "output";
    if (jumpingToLatest) {
      scrollBodyTo(nextBody, nextBody.scrollHeight);
    } else if (prevScrollTop !== null) {
      if (detail.isLive && activeDetailTab === "output" && wasNearBottom) {
        nextBody.scrollTop = nextBody.scrollHeight;
      } else {
        nextBody.scrollTop = prevScrollTop;
      }
    } else if (detailScrollMap.has(scrollKey)) {
      nextBody.scrollTop = detailScrollMap.get(scrollKey);
    } else if (detail.isLive && activeDetailTab === "output") {
      nextBody.scrollTop = nextBody.scrollHeight;
    }
  }
  watchSegmented(box.querySelector(".seg[role=tablist]"));
  syncJumpLatest();
  if (activeDetailTab === "diff") {
    diffJumpLockIdx = null;
    syncActiveDiffPill();
  }
}

function cacheSettledDetail(runId, includeDiff, detail) {
  if (!detail || detail.isLive) return;
  const key = `${runId}:${includeDiff ? "diff" : "out"}`;
  settledDetailCache.set(key, detail);
  if (settledDetailCache.size > 40) {
    const oldest = settledDetailCache.keys().next().value;
    if (oldest) settledDetailCache.delete(oldest);
  }
}

function showDetailLoading(runId) {
  const box = $("#live-detail");
  currentDetail = null;
  lastDetailSig = "";
  lastDetailHeadHtml = "";
  pendingDetailRender = null;
  detailHeadEl = null;
  detailBodyEl = null;
  if (!box) return;
  box.dataset.runId = runId || "";
  box.dataset.diffLoaded = "0";
  box.innerHTML = `<div class="live-empty-state is-loading"><span class="dot ready pulse"></span><span>正在加载任务详情…</span></div>`;
}

let failedDetailRunId = "";

function showDetailError(runId, message) {
  const box = $("#live-detail");
  const sameErrorShown = failedDetailRunId === (runId || "") && box?.dataset.runId === (runId || "") && Boolean(box?.querySelector("#live-detail-retry"));
  currentDetail = null;
  lastDetailSig = "";
  lastDetailHeadHtml = "";
  pendingDetailRender = null;
  detailHeadEl = null;
  detailBodyEl = null;
  failedDetailRunId = runId || "";
  if (!box || sameErrorShown) return;
  box.dataset.runId = runId || "";
  box.dataset.diffLoaded = "0";
  box.innerHTML = `<div class="live-empty-state"><span>${esc(message || "读取任务详情失败")}</span><button type="button" class="btn btn-small" id="live-detail-retry">重试</button></div>`;
  box.querySelector("#live-detail-retry")?.addEventListener("click", () => {
    failedDetailRunId = "";
    showDetailLoading(runId);
    void loadRunDetail(runId, { force: true });
  });
}

async function loadRunDetail(runId, { force = false, silent = false } = {}) {
  const seq = ++liveDetailSeq;
  if (!runId) {
    failedDetailRunId = "";
    renderLiveDetail(null);
    return;
  }
  const includeDiff = activeDetailTab === "diff";
  const cacheKey = `${runId}:${includeDiff ? "diff" : "out"}`;
  if (!force) {
    const cached = settledDetailCache.get(cacheKey) || (!includeDiff ? settledDetailCache.get(`${runId}:diff`) : null);
    if (cached) {
      failedDetailRunId = "";
      renderLiveDetail(cached);
      return;
    }
  }
  if (currentDetail && currentDetail.runId !== runId) {
    showDetailLoading(runId);
  }
  try {
    const detail = await call("run-detail", { runId, includeDiff });
    if (seq !== liveDetailSeq || selectedRunId !== runId || activeTab !== "live") return;
    failedDetailRunId = "";
    cacheSettledDetail(runId, includeDiff, detail);
    renderLiveDetail(detail);
  } catch (error) {
    if (seq === liveDetailSeq && selectedRunId === runId && activeTab === "live") {
      const msg = error.message || "读取任务详情失败";
      const alreadyFailed = failedDetailRunId === runId;
      if (!currentDetail || currentDetail.runId !== runId) {
        showDetailError(runId, msg);
      }
      if (!silent || !alreadyFailed) showToast(msg, "error");
    }
  }
}

async function refreshLiveRuns(silent = false) {
  const seq = ++liveListSeq;
  livePollBusy = true;
  const refreshBtn = $("#live-refresh");
  if (!silent && refreshBtn) refreshBtn.classList.add("loading");
  try {
    const result = await call("runs-live", {});
    if (seq !== liveListSeq) return;
    liveItems = Array.isArray(result?.items) ? result.items : [];
    updateLiveCount(result?.liveCount ?? 0);
    const filtered = filteredLiveItems();
    let selectionChanged = false;
    if (!selectedRunId && filtered.length) {
      selectedRunId = filtered[0].runId;
      activeDetailTab = "output";
      selectionChanged = true;
    } else if (selectedRunId && !filtered.some(i => i.runId === selectedRunId)) {
      selectedRunId = filtered[0]?.runId || "";
      activeDetailTab = "output";
      selectionChanged = true;
    }
    if (selectionChanged) failedDetailRunId = "";
    renderLiveList();
    if (activeTab === "live") {
      const selectedItem = liveItems.find(i => i.runId === selectedRunId) || null;
      const transitionedToDone = Boolean(currentDetail && currentDetail.runId === selectedRunId && currentDetail.isLive && selectedItem && !isRunLiveItem(selectedItem));
      if (!selectedRunId) {
        renderLiveDetail(null);
      } else if (
        !silent
        || selectionChanged
        || isRunLiveItem(selectedItem)
        || transitionedToDone
        || (currentDetail?.runId !== selectedRunId && failedDetailRunId !== selectedRunId)
      ) {
        await loadRunDetail(selectedRunId, { force: !silent || isRunLiveItem(selectedItem) || transitionedToDone, silent });
      }
    }
  } catch (error) {
    if (!silent) showToast(error.message || "刷新任务失败", "error");
    void pingPanelHealth();
  } finally {
    if (refreshBtn) refreshBtn.classList.remove("loading");
    if (seq === liveListSeq) livePollBusy = false;
  }
}

// Host icon mapping. Text glyphs render as a mono letter block; the rest are inline SVG paths.
const HOST_ICON = {
  qoder_cn: { text: "Q" },
  qoder: { text: "Q" },
  qoderwork_cn: { text: "QW" },
  codex: { svg: TERMINAL_SVG },
  antigravity: { svg: SPARKLES_SVG },
  claude: { text: "Cl" },
  cursor: { text: "Cu" },
  zcode: { text: "Zc" },
  workbuddy: { text: "Wb" },
  trae_cn: { text: "Tr" },
  vscode: { text: "VS" },
};

function hostGlyph(h) {
  const mapped = HOST_ICON[h.id];
  if (mapped?.svg) return { html: mapped.svg, isText: false };
  return { html: esc(mapped?.text || String(h.label || "?").slice(0, 2).toUpperCase()), isText: true };
}

// Concise config path: keep the file plus its parent only when the parent is a meaningful config
// directory (dot-folder or a known name); absolute prefixes are dropped (full path lives in `title`).
const HOST_CONFIG_PARENTS = new Set(["cli", "config", "User", "mcp"]);
function shortConfigFile(pathStr) {
  const parts = String(pathStr || "").split(/[\\/]+/).filter(p => p && p !== "~");
  if (!parts.length) return "";
  const file = parts.at(-1) || "";
  const parent = parts.length >= 2 ? parts.at(-2) : "";
  if (parent && !/^[A-Za-z]:$/.test(parent) && (parent.startsWith(".") || HOST_CONFIG_PARENTS.has(parent))) {
    return `${parent}/${file}`;
  }
  return file;
}

// Single source of truth for a host's display state, keyed off the backend `status` field.
// Keep rows quiet: state badge speaks for itself; full detail stays in hover title.
function hostView(h) {
  const sessions = Number(h.activeCount) || 0;
  if (h.status === "error") return { cls: "is-error", badge: "badge-danger", dot: "error", text: "配置异常", hint: h.parseError || "", title: h.parseError || "" };
  if (h.status === "connected") return { cls: "is-online", badge: "badge-ok", dot: "ready pulse", text: `在线 · ${sessions}`, hint: "", title: `${sessions} 个活跃会话` };
  if (h.status === "configured") return { cls: "is-enabled", badge: "badge-ok", dot: "ready", text: "已开启", hint: "", title: "已开启" };
  return {
    cls: "is-idle",
    badge: "badge-off",
    dot: "",
    text: h.installed ? "未开启" : "未安装",
    hint: "",
    title: h.installed ? "开启后自动写入配置" : "未检测到安装，开启后自动创建配置",
  };
}

function hostTone(h) {
  const v = hostView(h);
  if (v.cls === "is-error") return "danger";
  if (v.cls === "is-online" || v.cls === "is-enabled") return "ok";
  return "neutral";
}

// AM Settings row: icon + name + single short path | status badge / hint | Switch. One row per host path.
function renderHostRow(h) {
  const view = hostView(h);
  const glyph = hostGlyph(h);
  const shortPath = shortConfigFile(h.configPath);
  const glyphHtml = glyph.isText ? `<span class="host-glyph-text">${glyph.html}</span>` : glyph.html;
  const dotHtml = view.dot ? `<span class="dot ${view.dot}"></span>` : "";
  const idAttr = esc(h.id);
  const pathHtml = shortPath
    ? `<span class="host-path mono" title="完整路径：${esc(h.configPath)}">${esc(shortPath)}</span>`
      + `<button type="button" class="host-copy" data-copy-path="${esc(h.configPath)}" aria-label="复制 ${esc(h.label)} 配置完整路径" title="复制完整路径：${esc(h.configPath)}">${COPY_SVG}</button>`
    : "";
  return `<div class="host-row ${view.cls}" data-host-id="${idAttr}" data-status="${esc(h.status)}">`
    + `<div class="host-cell-id">`
    + `<span class="icon-box md is-${hostTone(h)}" aria-hidden="true">${glyphHtml}</span>`
    + `<div class="host-id-text"><span class="host-name">${esc(h.label)}</span></div>`
    + `</div>`
    + `<div class="host-cell-path">${pathHtml}</div>`
    + `<div class="host-cell-state"><span class="badge host-badge ${view.badge}" title="${esc(view.title)}">${dotHtml}${esc(view.text)}</span>`
    + (view.hint ? `<span class="host-hint" title="${esc(view.hint)}">${esc(view.hint)}</span>` : "")
    + `</div>`
    + `<label class="switch host-switch" aria-label="${esc(h.label)}">`
    + `<input type="checkbox" class="host-toggle-input" data-host-id="${idAttr}" ${h.enabled ? "checked" : ""}>`
    + `<span class="switch-track host-switch-track"></span>`
    + `</label>`
    + `</div>`;
}

function hostGroupOf(h) {
  if (h.enabled || h.configured || h.status === "error") return "active";
  return h.installed ? "available" : "undetected";
}

// AM Settings group card: rounded-2xl outer card, title + hairline, rows separated by hairlines.
function hostsSectionHtml(group, title, rows) {
  if (!rows.length) return "";
  return `<section class="hosts-section am-card" data-hosts-group="${group}">`
    + `<div class="hosts-section-head"><span class="hosts-section-title">${title}</span><span class="hosts-section-count">${rows.length}</span></div>`
    + `<div class="hosts-rows">${rows.map(renderHostRow).join("")}</div>`
    + `</section>`;
}

function renderHosts() {
  const wrap = $("#hosts-list");
  if (!wrap) return;
  if (!hostsCache.length) {
    wrap.innerHTML = emptyHostsHtml("未检测到宿主");
    return;
  }
  const groups = { active: [], available: [], undetected: [] };
  for (const h of hostsCache) groups[hostGroupOf(h)].push(h);
  const detectedHtml = hostsSectionHtml("active", "已开启", groups.active)
    + hostsSectionHtml("available", "可接入宿主", groups.available);
  const othersHtml = groups.undetected.length
    ? `<details class="hosts-more"${hostsMoreOpen ? " open" : ""}><summary>${CHEVRON_SVG}<span>未检测到的宿主</span><span class="badge badge-off">${groups.undetected.length}</span></summary><div class="hosts-rows">${groups.undetected.map(renderHostRow).join("")}</div></details>`
    : "";
  wrap.innerHTML = (detectedHtml || emptyHostsHtml("未检测到已安装的 AI 宿主")) + othersHtml;
}

async function refreshHosts(silent = false) {
  const seq = ++hostsSeq;
  const refreshBtn = $("#hosts-refresh");
  if (!silent && refreshBtn) refreshBtn.classList.add("loading");
  try {
    const result = await call("hosts", {});
    if (seq !== hostsSeq) return;
    hostsCache = Array.isArray(result?.hosts) ? result.hosts : [];
    renderHosts();
  } catch (error) {
    if (seq === hostsSeq && !silent) showToast(error.message || "读取宿主列表失败", "error");
    void pingPanelHealth();
  } finally {
    if (refreshBtn) refreshBtn.classList.remove("loading");
  }
}

document.querySelectorAll(".nav-tab[data-tab]").forEach(btn => {
  btn.addEventListener("click", () => setTab(btn.dataset.tab));
});

const liveRefreshBtn = $("#live-refresh");
if (liveRefreshBtn) {
  liveRefreshBtn.addEventListener("click", () => void refreshLiveRuns());
}
const hostsRefreshBtn = $("#hosts-refresh");
if (hostsRefreshBtn) {
  hostsRefreshBtn.addEventListener("click", () => void refreshHosts());
}

document.querySelectorAll("[data-live-filter]").forEach(chip => {
  chip.addEventListener("click", () => {
    liveFilter = chip.dataset.liveFilter;
    syncLiveFilterChips();
    const filtered = filteredLiveItems();
    if (!filtered.some(i => i.runId === selectedRunId)) {
      saveCurrentScroll();
      selectedRunId = filtered[0]?.runId || "";
      activeDetailTab = "output";
      lastDetailSig = "";
      void loadRunDetail(selectedRunId);
    }
    renderLiveList();
  });
});

const liveListEl = $("#live-list");
if (liveListEl) {
  liveListEl.addEventListener("click", event => {
    const btn = event.target.closest(".live-item[data-run-id]");
    if (!btn) return;
    if (selectedRunId !== btn.dataset.runId) {
      saveCurrentScroll();
      selectedRunId = btn.dataset.runId;
      activeDetailTab = "output";
      lastDetailSig = "";
    }
    renderLiveList();
    setLivePickerOpen(false);
    void loadRunDetail(selectedRunId);
  });
}

const liveTaskTrigger = $("#live-task-trigger");
if (liveTaskTrigger) {
  liveTaskTrigger.addEventListener("click", () => setLivePickerOpen(!livePickerOpen));
  document.addEventListener("click", event => {
    if (!livePickerOpen) return;
    const target = event.target instanceof Element ? event.target : null;
    if (target?.closest(".live-sidebar")) return;
    setLivePickerOpen(false);
  }, true);
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && livePickerOpen) setLivePickerOpen(false);
  });
}

const liveDetailEl = $("#live-detail");
if (liveDetailEl) {
  liveDetailEl.addEventListener("click", event => {
    // #live-detail itself carries data-detail-tab as state; only the segment buttons may match.
    const tabBtn = event.target.closest(".seg-btn[data-detail-tab]");
    if (tabBtn && currentDetail && currentDetail.runId === selectedRunId) {
      const nextTab = tabBtn.dataset.detailTab;
      if (nextTab !== activeDetailTab) {
        saveCurrentScroll();
        activeDetailTab = nextTab;
        lastDetailSig = "";
        renderLiveDetail(currentDetail);
        if (nextTab === "diff" && currentDetail.diffLoaded === false) {
          void loadRunDetail(currentDetail.runId, { force: currentDetail.isLive });
        }
      }
      return;
    }
    const refBtn = event.target.closest("[data-detail-refresh]");
    if (refBtn && selectedRunId) {
      refBtn.classList.add("loading");
      lastDetailSig = "";
      void loadRunDetail(selectedRunId, { force: true }).finally(() => refBtn.classList.remove("loading"));
      return;
    }
    const jumpBtn = event.target.closest("#live-jump-latest");
    if (jumpBtn && detailBodyEl) {
      jumpLatestActive = true;
      scrollBodyTo(detailBodyEl, detailBodyEl.scrollHeight);
      return;
    }
    const pill = event.target.closest(".diff-jump-pill[data-file-idx]");
    if (pill && detailBodyEl) {
      const idx = Number(pill.dataset.fileIdx);
      const card = detailBodyEl.querySelector(`.diff-file-card[data-file-idx="${idx}"]`);
      if (!card) throw new Error(`diff-jump: 找不到文件块 #${pill.dataset.fileIdx}`);
      // The sticky pill bar overlays the top of .live-body; land the card header just below it.
      const barH = detailBodyEl.querySelector(".diff-jump-bar")?.getBoundingClientRect().height ?? 0;
      const targetTop = Math.max(0, detailBodyEl.scrollTop + card.getBoundingClientRect().top - detailBodyEl.getBoundingClientRect().top - barH - 6);
      const far = Math.abs(targetTop - detailBodyEl.scrollTop) > detailBodyEl.clientHeight * 1.8;
      diffJumpLockIdx = idx;
      syncActiveDiffPill(idx);
      scrollBodyTo(detailBodyEl, targetTop, { instant: far });
    }
  });
  liveDetailEl.addEventListener("scroll", event => {
    if (detailBodyEl && event.target === detailBodyEl) {
      syncJumpLatest();
      syncActiveDiffPill();
    }
  }, true);
  liveDetailEl.addEventListener("wheel", cancelJumpLatestOnUserScroll, { passive: true });
  liveDetailEl.addEventListener("touchmove", cancelJumpLatestOnUserScroll, { passive: true });
  liveDetailEl.addEventListener("pointerdown", event => {
    if (detailBodyEl && event.target === detailBodyEl) cancelJumpLatestOnUserScroll();
  }, { passive: true });
  liveDetailEl.addEventListener("keydown", event => {
    if (["ArrowUp", "PageUp", "ArrowDown", "PageDown", "Home", "End", " "].includes(event.key)) cancelJumpLatestOnUserScroll();
  });
  liveDetailEl.addEventListener("toggle", event => {
    const details = event.target;
    if (details instanceof HTMLDetailsElement && details.classList.contains("live-goal-bar") && currentDetail) {
      goalExpandedRunId = details.open ? currentDetail.runId : "";
    }
  }, true);
  document.addEventListener("selectionchange", () => {
    if (!pendingDetailRender || activeTab !== "live") return;
    if (!hasTextSelectionInside(liveDetailEl)) {
      const next = pendingDetailRender;
      pendingDetailRender = null;
      if (next.runId === selectedRunId) renderLiveDetail(next);
    }
  });
}

const hostsListEl = $("#hosts-list");
if (hostsListEl) {
  hostsListEl.addEventListener("click", async event => {
    const copyBtn = event.target.closest(".host-copy[data-copy-path]");
    if (!copyBtn) return;
    const path = copyBtn.dataset.copyPath;
    try {
      await navigator.clipboard.writeText(path);
      copyBtn.classList.add("is-copied");
      copyBtn.innerHTML = CHECK_SVG;
      setTimeout(() => {
        copyBtn.classList.remove("is-copied");
        copyBtn.innerHTML = COPY_SVG;
      }, 1500);
      showToast(`已复制：${path}`);
    } catch {
      showToast(`无法自动复制，路径：${path}`, "info");
    }
  });
  hostsListEl.addEventListener("toggle", event => {
    const details = event.target;
    if (details instanceof HTMLDetailsElement && details.classList.contains("hosts-more")) {
      hostsMoreOpen = details.open;
    }
  }, true);
  hostsListEl.addEventListener("change", async event => {
    const input = event.target.closest(".host-toggle-input[data-host-id]");
    if (!input) return;
    const hostId = input.dataset.hostId;
    const enabled = input.checked;
    const prevRow = hostsCache.find(h => h.id === hostId);
    const wasUninstalled = Boolean(prevRow && !prevRow.installed);
    input.disabled = true;
    try {
      const result = await call("host-toggle", { hostId, enabled });
      const row = result?.host;
      if (row && row.id) {
        hostsSeq += 1;
        const idx = hostsCache.findIndex(h => h.id === row.id);
        if (idx >= 0) hostsCache[idx] = row;
        else hostsCache.push(row);
        hostsCache.sort((a, b) => {
          const rank = r => (r.active ? 0 : r.enabled ? 1 : r.installed ? 2 : 3);
          return (rank(a) - rank(b)) || String(a.label || "").localeCompare(String(b.label || ""));
        });
      } else if (Array.isArray(result?.hosts)) {
        hostsSeq += 1;
        hostsCache = result.hosts;
      }
      renderHosts();
      const msg = enabled
        ? (wasUninstalled
          ? `${row?.label || hostId} 已创建配置（${row?.configPath || ""}）`
          : `${row?.label || hostId} 已开启`)
        : `${row?.label || hostId} 已关闭`;
      showToast(msg);
    } catch (error) {
      input.checked = !enabled;
      input.disabled = false;
      showToast(error.message || "切换宿主连接失败", "error");
      await refreshHosts(true);
    } finally {
      input.disabled = false;
    }
  });
}

const shortcutBtn = $("#create-shortcut");
if (shortcutBtn) {
  shortcutBtn.addEventListener("click", async () => {
    shortcutBtn.disabled = true;
    try {
      const res = await call("create-shortcut", {});
      showToast(`已发送到桌面：${res.path || "Helm.lnk"}`);
    } catch (error) {
      showToast(error.message || "创建桌面快捷方式失败", "error");
    } finally {
      shortcutBtn.disabled = false;
    }
  });
}

document.addEventListener("keydown", event => {
  if (activeTab !== "live" || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
  const target = event.target instanceof Element ? event.target : null;
  const tag = target?.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || document.querySelector("dialog[open]")) return;
  const isArrow = event.key === "ArrowDown" || event.key === "ArrowUp";
  const isVim = event.key === "j" || event.key === "k";
  if (!isArrow && !isVim) return;
  const inList = Boolean(target?.closest("#live-list"));
  const inDetail = Boolean(target?.closest("#live-detail"));
  // Arrow keys only switch tasks when focus is in the task list; j/k work outside detail & without active selection.
  if (isArrow && !inList) return;
  if (isVim && (inDetail || (liveDetailEl && hasTextSelectionInside(liveDetailEl)))) return;
  const filtered = filteredLiveItems();
  if (!filtered.length) return;
  const liveGroup = filtered.filter(isRunLiveItem);
  const doneGroup = filtered.filter(i => !isRunLiveItem(i));
  const ordered = (liveFilter === "all" && liveGroup.length && doneGroup.length) ? [...liveGroup, ...doneGroup] : filtered;
  const idx = ordered.findIndex(i => i.runId === selectedRunId);
  const delta = (event.key === "ArrowDown" || event.key === "j") ? 1 : -1;
  const nextIdx = idx < 0 ? 0 : Math.max(0, Math.min(ordered.length - 1, idx + delta));
  const next = ordered[nextIdx];
  if (next && next.runId !== selectedRunId) {
    event.preventDefault();
    saveCurrentScroll();
    selectedRunId = next.runId;
    activeDetailTab = "output";
    lastDetailSig = "";
    renderLiveList();
    void loadRunDetail(selectedRunId);
    const btn = $("#live-list")?.querySelector(`.live-item[data-run-id="${CSS.escape(next.runId)}"]`);
    btn?.focus({ preventScroll: true });
    btn?.scrollIntoView({ block: "nearest" });
  }
});
