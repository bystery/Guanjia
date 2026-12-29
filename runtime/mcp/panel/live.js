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
const EMPTY_TASK_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="5" width="16" height="14" rx="2.5"/><path d="M8 10h8M8 14h5"/></svg>';
const EMPTY_DIFF_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/><path d="M9 13h6M12 10v6"/></svg>';

function emptyStateHtml(text, iconSvg = EMPTY_TASK_SVG) {
  return `<div class="live-empty-state">${iconSvg}<span>${esc(text)}</span></div>`;
}

function setConnDot(ok, title) {
  const dot = $("#conn-dot");
  if (!dot) return;
  dot.className = ok ? "dot conn-dot ready" : "dot conn-dot error";
  const label = title || (ok ? "面板服务在线" : "面板服务离线");
  dot.title = label;
  dot.setAttribute("aria-label", label);
}

async function pingPanelHealth() {
  try {
    const res = await fetch("/health", { cache: "no-store" });
    setConnDot(res.status === 204, res.status === 204 ? "面板服务在线" : "面板服务异常");
  } catch {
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

function renderStateIndicator(st) {
  const inner = st.kind === "done" ? "✓"
    : st.kind === "queued" ? CLOCK_SVG
    : st.kind === "muted" ? "–"
    : "";
  return `<span class="state-ind is-${st.kind}" role="img" aria-label="${esc(st.text)}" title="${esc(st.text)}">${inner}</span>`;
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
  const metaParts = [backendName(item.backend), cwdBase(item.cwd)].filter(Boolean);
  const trailHtml = st.flag
    ? `<span class="live-flag ${st.alert === "err" ? "err" : "warn"}">${esc(st.flag)}</span>`
    : `<span class="live-item-time">${esc(fmtDuration(item.elapsedSeconds))}</span>`;
  const filesHtml = item.changedCount
    ? `<span class="live-item-files">${item.changedCount} 文件</span>`
    : (st.flag ? `<span class="live-item-files">${esc(fmtDuration(item.elapsedSeconds))}</span>` : "");
  return {
    st,
    sig: `${st.kind}|${st.flag}|${item.goal || item.runId}|${metaParts.join("·")}|${item.elapsedSeconds}|${item.changedCount || 0}`,
    html: `<div class="live-item-row">${renderStateIndicator(st)}`
      + `<span class="live-item-goal">${esc(item.goal || item.runId)}</span>${trailHtml}</div>`
      + `<div class="live-item-foot"><span class="live-item-meta">${esc(metaParts.join(" · "))}</span>${filesHtml}</div>`,
  };
}

function renderLiveList() {
  const list = $("#live-list");
  if (!list) return;
  const filtered = filteredLiveItems();
  if (!filtered.length) {
    if (!list.querySelector(".empty")) {
      list.innerHTML = `<div class="empty">暂无任务</div>`;
    }
    return;
  }
  const emptyEl = list.querySelector(".empty");
  if (emptyEl) emptyEl.remove();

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
      hLive.textContent = "进行中";
    }
    sequence.push(hLive);
    for (const item of liveGroup) sequence.push({ item });
    let hDone = existingHeaders.get("done");
    if (!hDone) {
      hDone = document.createElement("div");
      hDone.className = "live-group-label";
      hDone.dataset.group = "done";
      hDone.textContent = "已结束";
    }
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

function formatLiveProgress(progress) {
  if (!progress || typeof progress !== "object") return "";
  const parts = [];
  if (progress.queuePosition != null) parts.push(`排队位次 #${progress.queuePosition}`);
  if (progress.stage) parts.push(String(progress.stage));
  if (progress.requestAccepted === true) parts.push("已受理");
  if (progress.event) parts.push(String(progress.event));
  return parts.join(" · ");
}

function decodeGitPath(raw) {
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
  return s.replace(/^[ab]\//, "");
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
  return decodeGitPath(second.token || first.token);
}

function splitFilePath(relPath) {
  const clean = decodeGitPath(relPath);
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
        const target = decodeGitPath(line.slice(4).trim());
        startFile(target && target !== "/dev/null" ? target : "片段");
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
        cur.renameFrom = decodeGitPath(line.slice(12));
        continue;
      }
      if (line.startsWith("rename to ")) {
        cur.renameTo = decodeGitPath(line.slice(10));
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
        const target = decodeGitPath(line.slice(4).trim());
        if (target && target !== "/dev/null") cur.path = target;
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
      + `<span>${esc(countLabel)}</span>`
      + `<span class="diff-summary-stats"><span class="diff-stat-add">+${totalAdds}</span><span class="diff-stat-del">-${totalDels}</span></span>`
      + `</div>`
    : "";
  const preambleHtml = preamble.length
    ? `<pre class="diff-stat">${esc(preamble.join("\n"))}</pre>`
    : "";
  const cardsHtml = files.map(f => {
    const fp = splitFilePath(f.path);
    const statParts = [];
    if (f.adds) statParts.push(`<span class="diff-stat-add">+${f.adds}</span>`);
    if (f.dels) statParts.push(`<span class="diff-stat-del">-${f.dels}</span>`);
    let bodyHtml = "";
    if (f.isBinary) {
      bodyHtml = `<div class="diff-file-note">二进制文件已变更</div>`;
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
      bodyHtml = `<div class="diff-table">${rowsHtml}</div>`;
    } else if (f.renameFrom && f.renameTo) {
      bodyHtml = `<div class="diff-file-note mono">${esc(f.renameFrom)} → ${esc(f.renameTo)}</div>`;
    }
    const titleHtml = f.isFragment
      ? `<span class="diff-file-dir">截断片段（前序文件头已省略）</span>`
      : `<span class="diff-file-dir">${esc(fp.dir)}</span><span class="diff-file-name">${esc(fp.name)}</span>`;
    return `<div class="diff-file-card">`
      + `<div class="diff-file-head">`
      + `<span class="diff-file-path" title="${esc(f.path)}">${titleHtml}</span>`
      + `<span class="diff-file-stat">${statParts.join("")}</span>`
      + `</div>`
      + bodyHtml
      + `</div>`;
  }).join("");
  return { html: preambleHtml + summaryHtml + cardsHtml, renderedPaths: new Set(realFiles.map(f => f.path)) };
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
      return `<div class="empty">正在读取文件改动…</div>`;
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
          `<span><b class="diff-extra-code">${esc(e.code)}</b>${esc(e.path)}</span>`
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
      parts.push(`<div class="diff-extra-files">${extraFiles.map(f => `<span>${esc(f)}</span>`).join("")}</div>`);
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
    parts.push(`<div class="live-empty-state is-error">${EMPTY_TASK_SVG}<span>读取输出失败：${esc(detail.replyReadError.code || detail.replyReadError.detail || "")}</span></div>`);
  } else {
    const progress = detail.isLive ? formatLiveProgress(detail.progress) : "";
    parts.push(emptyStateHtml(detail.isLive ? (progress || "等待执行者输出…") : "无文本输出"));
  }
  const checks = detail.checks || [];
  if (checks.length) {
    parts.push(`<div class="live-checks-bar">${checks.map(c =>
      `<span class="live-check-item ${c.pass ? "ok" : "err"}" title="${esc(c.detail || "")}"><i>${c.pass ? "✓" : "✗"}</i><span>${esc(c.name || "")}</span></span>`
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
  const body = box?.querySelector(".live-body");
  if (!box?.dataset.runId || !body) return;
  if (activeDetailTab === "diff" && box.dataset.diffLoaded === "0") return;
  detailScrollMap.set(`${box.dataset.runId}:${activeDetailTab}`, body.scrollTop);
}

function renderLiveDetail(detail) {
  const box = $("#live-detail");
  if (!box) return;
  currentDetail = detail || null;
  if (!detail) {
    lastDetailSig = "";
    pendingDetailRender = null;
    box.dataset.runId = "";
    box.dataset.diffLoaded = "1";
    box.innerHTML = emptyStateHtml("选择左侧任务查看输出与改动");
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

  const prevWasRealContent = !(activeDetailTab === "diff" && box.dataset.diffLoaded === "0");
  const prevBody = sameRun && sameTab && prevWasRealContent ? box.querySelector(".live-body") : null;
  const prevScrollTop = prevBody ? prevBody.scrollTop : null;
  const wasNearBottom = prevBody ? (prevBody.scrollHeight - prevBody.scrollTop - prevBody.clientHeight < 36) : false;

  const st = runStateInfo(detail);
  const headParts = [backendName(detail.backend), detail.model || ""].filter(Boolean);
  const diffMeta = detailDiffSummary(detail);
  const diffCount = diffMeta.count > 0 ? `<span class="seg-count">${diffMeta.count}</span>` : "";
  const conflictDot = diffMeta.hasConflict ? `<i class="seg-dot" title="合回冲突"></i>` : "";
  const goalOpen = goalExpandedRunId === detail.runId;

  const ctxItems = [
    `<span class="mono" title="${esc(detail.cwd)}">${esc(cwdBase(detail.cwd))}</span>`,
    `<span class="live-head-time mono">${esc(timeText)}</span>`,
    `<span class="mono" title="${esc(detail.runId)}">${esc(shortRunId(detail.runId))}</span>`,
  ];
  if (st.alert === "err") ctxItems.push(`<span class="ctx-alert">${esc(st.text)}</span>`);
  else if (st.alert === "warn") ctxItems.push(`<span class="ctx-warn">${esc(st.text)}</span>`);

  const rawGoal = String(detail.goal || "").trim();
  const goalCollapsible = rawGoal.includes("\n") || rawGoal.length > 90;
  const goalBlock = goalCollapsible
    ? `<details class="live-goal-bar"${goalOpen ? " open" : ""}><summary>${esc(firstLine(rawGoal))}</summary><div class="live-goal-full">${esc(rawGoal)}</div></details>`
    : `<div class="live-goal-single">${esc(rawGoal || "（无任务描述）")}</div>`;

  lastDetailSig = sig;
  box.dataset.runId = detail.runId;
  box.dataset.detailTab = activeDetailTab;
  box.dataset.diffLoaded = detail.diffLoaded === false ? "0" : "1";
  box.innerHTML = `<div class="pane-head">`
    + `<div class="live-head-title-wrap">`
    + `<div class="live-head-title-row">${renderStateIndicator(st)}<h2>${esc(headParts.join(" · "))}</h2></div>`
    + `<div class="live-head-meta">${ctxItems.join('<span class="sep">·</span>')}</div>`
    + `</div>`
    + `<div class="pane-actions">`
    + `<div class="seg-group" role="tablist" aria-label="任务详情视图">`
    + `<button type="button" class="seg-btn${activeDetailTab === "output" ? " active" : ""}" role="tab" aria-selected="${activeDetailTab === "output"}" data-detail-tab="output">输出</button>`
    + `<button type="button" class="seg-btn${activeDetailTab === "diff" ? " active" : ""}" role="tab" aria-selected="${activeDetailTab === "diff"}" data-detail-tab="diff">改动${diffCount}${conflictDot}</button>`
    + `</div>`
    + `<button type="button" class="icon-btn" data-detail-refresh="1" aria-label="刷新任务详情" title="刷新任务详情">`
    + `<svg viewBox="0 0 24 24"><path d="M20 11a8 8 0 0 0-14.6-4.6M4 4v5h5M4 13a8 8 0 0 0 14.6 4.6M20 20v-5h-5"/></svg>`
    + `</button>`
    + `</div></div>`
    + `<div class="rule"></div>`
    + goalBlock
    + `<div class="live-body">${renderDetailBody(detail)}</div>`;

  const nextBody = box.querySelector(".live-body");
  if (nextBody && !(activeDetailTab === "diff" && detail.diffLoaded === false)) {
    const scrollKey = `${detail.runId}:${activeDetailTab}`;
    if (sameRun && sameTab && prevScrollTop !== null) {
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

async function loadRunDetail(runId, { force = false } = {}) {
  const seq = ++liveDetailSeq;
  if (!runId) {
    renderLiveDetail(null);
    return;
  }
  const includeDiff = activeDetailTab === "diff";
  const cacheKey = `${runId}:${includeDiff ? "diff" : "out"}`;
  if (!force) {
    const cached = settledDetailCache.get(cacheKey) || (!includeDiff ? settledDetailCache.get(`${runId}:diff`) : null);
    if (cached) {
      renderLiveDetail(cached);
      return;
    }
  }
  try {
    const detail = await call("run-detail", { runId, includeDiff });
    if (seq !== liveDetailSeq || selectedRunId !== runId || activeTab !== "live") return;
    cacheSettledDetail(runId, includeDiff, detail);
    renderLiveDetail(detail);
  } catch (error) {
    if (seq === liveDetailSeq) showToast(error.message || "读取任务详情失败", "error");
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
    renderLiveList();
    if (activeTab === "live") {
      const selectedItem = liveItems.find(i => i.runId === selectedRunId) || null;
      const transitionedToDone = Boolean(currentDetail && currentDetail.runId === selectedRunId && currentDetail.isLive && selectedItem && !isRunLiveItem(selectedItem));
      if (!selectedRunId) {
        renderLiveDetail(null);
      } else if (!silent || selectionChanged || isRunLiveItem(selectedItem) || transitionedToDone || currentDetail?.runId !== selectedRunId) {
        await loadRunDetail(selectedRunId, { force: !silent || isRunLiveItem(selectedItem) || transitionedToDone });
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

const HOST_GLYPH = {
  qoder_cn: "Q",
  qoder: "Q",
  qoderwork_cn: "QW",
  codex: "Cx",
  antigravity: "Ag",
  claude: "Cl",
  cursor: "Cu",
  zcode: "Zc",
  workbuddy: "Wb",
  trae_cn: "Tr",
  vscode: "VS",
};

function shortConfigFile(pathStr) {
  const parts = String(pathStr || "").split(/[\\/]+/).filter(Boolean);
  if (!parts.length) return "";
  const file = parts.at(-1) || "";
  const parent = parts.length >= 2 ? parts.at(-2) : "";
  if (parent && (parent.startsWith(".") || ["cli", "config", "User"].includes(parent))) {
    return `${parent}/${file}`;
  }
  return file;
}

function renderHostRow(h) {
  const hasErr = Boolean(h.parseError);
  const tileCls = hasErr ? " is-error" : h.active ? " is-active" : "";
  const glyph = HOST_GLYPH[h.id] || String(h.label || "?").slice(0, 2).toUpperCase();
  const rowTitle = hasErr ? `${h.configPath} — ${h.parseError}` : h.configPath;
  let metaHtml = "";
  if (hasErr) {
    metaHtml = `<span class="host-meta is-error"><span class="dot error"></span><span>配置无法解析</span></span>`;
  } else if (h.active) {
    metaHtml = `<span class="host-meta is-active"><span class="dot ready"></span><span>${h.activeCount} 个在线会话</span></span>`;
  } else if (h.enabled) {
    metaHtml = `<span class="host-meta is-warn"><span class="dot warn"></span><span>重载宿主后生效</span></span>`;
  } else {
    metaHtml = `<span class="host-meta mono">${esc(shortConfigFile(h.configPath))}</span>`;
  }
  return `<div class="host-tile${tileCls}" data-host-id="${esc(h.id)}" title="${esc(rowTitle)}">`
    + `<div class="host-tile-left">`
    + `<span class="host-glyph" aria-hidden="true">${esc(glyph)}</span>`
    + `<div class="host-tile-info">`
    + `<span class="host-name">${esc(h.label)}</span>`
    + metaHtml
    + `</div></div>`
    + `<label class="host-switch" aria-label="${esc(h.label)}">`
    + `<input type="checkbox" class="host-toggle-input" data-host-id="${esc(h.id)}" ${h.enabled ? "checked" : ""}>`
    + `<span class="host-switch-track"></span>`
    + `</label>`
    + `</div>`;
}

function renderHosts() {
  const wrap = $("#hosts-list");
  if (!wrap) return;
  if (!hostsCache.length) {
    wrap.innerHTML = `<div class="hosts-empty-card"><div class="empty">未检测到宿主</div></div>`;
    return;
  }
  const primary = hostsCache.filter(h => h.installed || h.enabled || h.configured);
  const others = hostsCache.filter(h => !h.installed && !h.enabled && !h.configured);
  const primaryHtml = primary.length
    ? `<div class="hosts-grid">${primary.map(renderHostRow).join("")}</div>`
    : `<div class="hosts-empty-card"><div class="empty">未检测到已安装的 AI 宿主</div></div>`;
  const othersHtml = others.length
    ? `<details class="hosts-more"${hostsMoreOpen ? " open" : ""}><summary>其他未检测到的宿主（${others.length}）</summary><div class="hosts-more-body"><div class="hosts-grid">${others.map(renderHostRow).join("")}</div></div></details>`
    : "";
  wrap.innerHTML = primaryHtml + othersHtml;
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
    document.querySelectorAll("[data-live-filter]").forEach(c => c.classList.toggle("active", c === chip));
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
    void loadRunDetail(selectedRunId);
  });
}

const liveDetailEl = $("#live-detail");
if (liveDetailEl) {
  liveDetailEl.addEventListener("click", event => {
    const tabBtn = event.target.closest("[data-detail-tab]");
    if (tabBtn && currentDetail) {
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
    }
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
          : `${row?.label || hostId} 已开启，重载宿主后生效`)
        : `${row?.label || hostId} 已断开`;
      showToast(msg);
    } catch (error) {
      showToast(error.message || "切换宿主连接失败", "error");
      await refreshHosts(true);
    }
  });
}

const shortcutBtn = $("#create-shortcut");
if (shortcutBtn) {
  shortcutBtn.addEventListener("click", async () => {
    shortcutBtn.disabled = true;
    try {
      const res = await call("create-shortcut", {});
      showToast(`已发送到桌面：${res.path || "管家面板.lnk"}`);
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
