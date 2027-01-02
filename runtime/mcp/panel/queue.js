function readStepper(rootId) {
  return Number(document.querySelector(`#${rootId} .step-input`).value);
}

function writeStepper(rootId, value) {
  document.querySelector(`#${rootId} .step-input`).value = value;
}

function clampStep(value, fallback) {
  const n = Number(value);
  return Number.isFinite(n) && Number.isInteger(n) && n >= 1 ? n : fallback;
}

function parseValidStep(raw) {
  const text = String(raw ?? "").trim();
  if (!/^\d+$/.test(text)) return null;
  const n = Number(text);
  return Number.isSafeInteger(n) && n >= 1 ? n : null;
}

function bindStepper(rootId, getCommitted, onCommit) {
  const root = document.querySelector(`#${rootId}`);
  const input = root.querySelector(".step-input");
  root.querySelectorAll(".step-btn").forEach(button => {
    button.addEventListener("click", () => {
      const base = parseValidStep(input.value) ?? getCommitted();
      const next = Math.max(1, base + Number(button.dataset.step));
      if (next === base) return;
      writeStepper(rootId, next);
      onCommit(next);
    });
  });
  input.addEventListener("change", () => {
    const next = parseValidStep(input.value);
    if (next == null) {
      writeStepper(rootId, getCommitted());
      showToast("并发数必须是 ≥1 的整数", "error");
      return;
    }
    writeStepper(rootId, next);
    onCommit(next);
  });
}

function paintQueue() {
  const globals = $("#global-max-wrap");
  globals.hidden = queueMax == null;
  if (queueMax != null && document.activeElement !== $("#global-max .step-input")) {
    writeStepper("global-max", queueMax);
  }
  const scaffold = queueScaffolds[backend.value] || {};
  const isBrowserExecutor = executors.get(backend.value)?.replyOnlyExecutor === true;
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
  if (!Number.isInteger(value) || value < 1) {
    showToast("全局并发必须是 ≥1 的整数", "error");
    paintQueue();
    return;
  }
  const seq = ++queueConfigSeq;
  queueWriteBusy = true;
  setQueueDisabled(true);
  try {
    const result = await call("queue-set-config", { patch: { maxConcurrency: value } });
    if (seq === queueConfigSeq) adoptConfig(result);
    showToast("全局并发已保存");
  } catch (error) {
    showToast(error.message, "error");
  } finally {
    queueWriteBusy = false;
    setQueueDisabled(false);
    paintQueue();
  }
}

async function saveScaffold(value) {
  const product = backend.value;
  if (!product) return;
  if (!Number.isInteger(value) || value < 1) {
    showToast("单号并发必须是 ≥1 的整数", "error");
    paintQueue();
    return;
  }
  const seq = ++queueConfigSeq;
  queueWriteBusy = true;
  setQueueDisabled(true);
  try {
    const result = await call("queue-set-config", { patch: { scaffolds: { [product]: { maxAccountInFlight: value } } } });
    if (seq === queueConfigSeq) {
      adoptConfig(result);
      renderAccounts();
    }
    showToast("单号并发已保存");
  } catch (error) {
    showToast(error.message, "error");
  } finally {
    queueWriteBusy = false;
    setQueueDisabled(false);
    paintQueue();
  }
}

bindStepper("global-max", () => clampStep(queueMax, 10), saveMax);
bindStepper("scaffold-max", () => clampStep(queueScaffolds[backend.value]?.maxAccountInFlight, 2), saveScaffold);

let queueDeadlineTimer;
function adoptQueueSnapshot(snap, updateConfig) {
  if (!Array.isArray(snap?.rows)) throw new Error("队列快照无效");
  queueSnap = snap;
  const next = new Map();
  for (const row of snap.rows) {
    if (row && row.account) next.set(`${row.backend}/${row.account}`, row);
  }
  queueAccounts = next;
  for (const account of accountRows) {
    const row = next.get(`${backend.value}/${account.account}`);
    if (row) account.available = account.enabled !== false && row.admissible !== false && row.status === "ACTIVE";
  }
  if (updateConfig) adoptConfig(snap);
  clearTimeout(queueDeadlineTimer);
  const now = Date.now();
  const deadlines = snap.rows.flatMap(row => [
    row.untilMs,
    ...Object.values(row.modelSkippedUntil || {}).map(value => value * 1000),
  ]).filter(value => value > now);
  if (deadlines.length) {
    queueDeadlineTimer = setTimeout(() => {
      if (!document.hidden) void refreshQueue();
    }, Math.min(Math.min(...deadlines) - now + 50, 2_147_483_647));
  }
}

async function refreshQueue() {
  const seq = queueConfigSeq, busy = queueWriteBusy;
  try {
    const snap = await call("queue-snapshot", {});
    adoptQueueSnapshot(snap, !busy && seq === queueConfigSeq);
  } catch (error) {
    console.error("读取队列快照失败", error);
  }
  paintQueue();
  renderAccounts();
}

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
