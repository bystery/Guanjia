function accountState(account) {
  if (account.enabled === false) return "disabled";
  if (account.loginStatus === "authentication_required" ||
      ["validation_required", "banned"].includes(account.quota?.status)) return "invalid";
  if (account.quota?.exhausted === true || (account.exhaustedUntil && Date.parse(account.exhaustedUntil) > Date.now())) return "exhausted";
  if (account.rateLimitedUntil && Date.parse(account.rateLimitedUntil) > Date.now()) return "cooling";
  if (account.available === false) return "cooling";
  return ["observed", "previously_used", "browser_confirmed"].includes(account.loginStatus) ? "active" : "unverified";
}

function accountName(account) {
  if (account.account === "default" && account.nickname === "default") return "本机登录";
  return account.nickname || account.identityName || account.account;
}

function quotaCellText(cell) {
  if (cell?.notApplicable === true) return "不适用";
  const percent = cell?.remainingPercent;
  return typeof percent === "number" && Number.isFinite(percent) ? percent + "%" : "未返回";
}

function groupedQuota(limits) {
  const groups = new Map();
  const ungrouped = [];
  for (const limit of limits) {
    if (!limit.group || !["5h", "weekly"].includes(limit.period)) {
      ungrouped.push(limit);
      continue;
    }
    if (!groups.has(limit.group)) groups.set(limit.group, { label: limit.label || limit.group, cells: new Map() });
    groups.get(limit.group).cells.set(limit.period, limit);
  }
  return [
    ...[...groups.values()].map(({ label, cells }) =>
      label + " · 5 小时 " + quotaCellText(cells.get("5h")) + " · 本周 " + quotaCellText(cells.get("weekly"))),
    ...ungrouped.map(limit => limit.label + " " + quotaCellText(limit)),
  ].join(" · ");
}

function compactQuota(quota, product = backend.value) {
  const form = executors.get(product);
  if (form?.replyOnlyExecutor) return "网页额度暂无可靠数据";
  if (!quota) return "额度未查询";
  if (quota.status !== "observed") {
    const messages = {
      authentication_required: "需登录",
      validation_required: "需验证账号",
      banned: "账号已被封禁",
      no_plan: "无 Coding Plan 套餐",
      identity_mismatch: "账号身份不符",
      identity_unknown: "账号身份未确认",
      unsupported: "暂不支持额度查询",
      unavailable: "查询失败",
      unknown: "额度未知",
    };
    return [messages[quota.status] || "额度未知", diagnosticText(quota)].filter(Boolean).join(" · ");
  }
  if (quota.remainingCredits != null) return quota.remainingCredits + " 积分";
  if (quota.remainingQuota != null) return quota.remainingQuota + " 额度";
  if (quota.planBuckets?.length) {
    return quota.planBuckets.filter(bucket => bucket.remaining != null)
      .map(bucket => [bucket.label, bucket.remaining, bucket.unit].filter(value => value != null && value !== "").join(" "))
      .join(" · ") || "额度未知";
  }
  if (quota.creditBuckets?.length) {
    return quota.creditBuckets.map(bucket => bucket.label + " " + bucket.remainingCredits + " 积分").join(" · ");
  }
  if (quota.limits?.length) {
    if (form?.quotaLayout === "grouped") return groupedQuota(quota.limits);
    return quota.limits.map(limit => limit.label + " " + quotaCellText(limit)).join(" · ");
  }
  return "额度未知";
}

function fmtClock(seconds) {
  const total = Math.max(0, Math.floor(Number(seconds) || 0));
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
}

function fmtHm(seconds) {
  const total = Math.max(0, Math.floor(Number(seconds) || 0));
  return `${String(Math.floor(total / 3600)).padStart(2, "0")}:${String(Math.floor(total % 3600 / 60)).padStart(2, "0")}`;
}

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
  if (row.admissible === false) return { label: row.reason, tone: "off" };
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
  const key = `${backend.value}/${account.account}`;
  const isTesting = testingAccounts.has(key);
  const isBusy = busyAccounts.has(key);
  const row = queueAccounts.get(key) || null;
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
  const quotaText = isTesting
    ? "正在查询额度…"
    : account.quotaErrorMessage
      ? `查询失败：${account.quotaErrorMessage}`
      : compactQuota(account.quota);
  const quotaClass = account.quotaError || account.quotaErrorMessage
    ? " is-error"
    : account.quota?.status === "observed"
      ? " is-ok"
      : "";
  const cardClass = `acct${isTesting ? " is-testing" : ""}${flashAccountKey === key ? " flash-updated" : ""}`;
  const canLogin = Boolean(executors.get(backend.value)?.browserLogin);
  const reloginBtn = canLogin && state === "invalid"
    ? `<button type="button" class="btn btn-small btn-primary" data-action="relogin" title="重新登录并覆盖更新该账号凭据">重新登录</button>`
    : "";
  const reloginMenu = canLogin ? `<button type="button" data-action="relogin">重新登录</button>` : "";
  const isExternalSync = account.externalRefreshOnly === true;
  const acctAutoRefresh = account.autoRefresh !== false;
  const refreshMode = executors.get(backend.value)?.tokenRefreshMode || "cli_managed";
  const isCliManaged = refreshMode === "cli_managed";
  const refreshNowLabel = isExternalSync
    ? "从来源同步 Token"
    : isCliManaged
      ? "核验登录态与额度"
      : "立即刷新 Token";
  const autoRefreshMenu = isExternalSync
    ? ""
    : `<button type="button" data-action="toggle-auto-refresh">${acctAutoRefresh ? "关闭自动刷新" : "开启自动刷新"}</button>`;
  const refreshBadge = isExternalSync
    ? `<span class="pill pill-off" title="外部只读同步，由来源负责刷新">外部只读</span>`
    : (!acctAutoRefresh
      ? `<span class="pill pill-off" title="已关闭该账号自动刷新 Token">手动刷新</span>`
      : (account.effectiveAutoRefresh === false && !isCliManaged
        ? `<span class="pill pill-off" title="受工具总开关限制，当前暂停自动刷新">总开关已关</span>`
        : ""));
  const toggleLabel = account.enabled === false ? "启用" : "停用";
  return `<div class="${cardClass}" data-id="${esc(account.account)}">
    <div class="acct-head">
      <div class="acct-identity">
        <div class="acct-name"><span class="name">${esc(name)}</span><i class="dot ${tone === "ok" ? "ready" : tone === "bad" ? "error" : ""}" title="${esc(stateLabel)}"></i>${badge ? `<span class="pill pill-${badge.tone}" title="${esc(badge.label)}"${badge.untilMs ? ` data-until="${badge.untilMs}" data-reason="${esc(badge.reason || "")}" data-kind="${badge.kind || ""}"` : ""}>${esc(badge.label)}</span>` : ""}${refreshBadge}</div>
        <div class="acct-quota${quotaClass}">${esc(quotaText)}${verification}</div>
        ${skipLines ? `<div class="acct-sub"><span class="skip-note">${skipLines}</span></div>` : ""}
      </div>
      <div class="acct-actions">
        ${reloginBtn}
        <button type="button" class="btn btn-small${isTesting ? " is-busy" : ""}" data-action="test" title="只读查询余额与登录态，不影响队列"${isTesting ? ' aria-busy="true"' : ""}>${isTesting ? "查询中" : "测试"}</button>
        <button type="button" class="btn btn-small${isBusy ? " is-busy" : ""}" data-action="toggle" title="${toggleLabel}该账号"${isBusy ? " disabled" : ""}>${toggleLabel}</button>
        <details class="acct-menu"><summary class="icon-btn" title="更多" aria-label="更多">···</summary><div class="acct-menu-panel"><button type="button" data-action="refresh-token">${refreshNowLabel}</button>${autoRefreshMenu}${reloginMenu}<button type="button" data-action="edit">编辑</button><button type="button" data-action="reset-skip">解除跳过</button>${account.enabled === false ? '<button type="button" data-action="remove">移出账号池</button>' : ""}</div></details>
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
  const openMenuAccount = accountList.querySelector(".acct-menu[open]")?.closest(".acct")?.dataset.id || null;
  const focusFilter = filterBar.contains(active) ? active.dataset.filter : null;
  if (accountList.contains(active) && active.dataset.action) {
    rowFocus = { backend: backend.value, account: active.closest(".acct").dataset.id, action: active.dataset.action };
  } else if (active !== document.body) {
    rowFocus = null;
  }
  const counts = { all: accountRows.length, active: 0, exhausted: 0, cooling: 0, invalid: 0, unverified: 0, disabled: 0 };
  accountRows.forEach(account => counts[accountState(account)]++);
  const attention = counts.invalid + counts.unverified + counts.cooling;
  filterBar.hidden = accountRows.length <= 6;
  filterBar.innerHTML = [["all", "全部", counts.all], ["active", "正常", counts.active], ["exhausted", "用完", counts.exhausted], ["attention", "待处理", attention], ["disabled", "停用", counts.disabled]]
    .map(([key, label, count]) => `<button class="filter-chip${curFilter === key ? " active" : ""}" data-filter="${key}" aria-pressed="${curFilter === key}">${label}<span class="chip-count num">${count}</span></button>`).join("");
  const items = accountRows.filter(account => curFilter === "all" || (curFilter === "attention" ? ["invalid", "unverified", "cooling"].includes(accountState(account)) : accountState(account) === curFilter));
  if (focusFilter) filterBar.querySelector(`[data-filter="${focusFilter}"]`)?.focus();
  if (!items.length) {
    accountList.innerHTML = `<div class="empty">${accountRows.length ? "无匹配账号" : "暂无账号"}</div>`;
    rowFocus = null;
    return;
  }
  accountList.innerHTML = `<div class="accounts">${items.map(rowHtml).join("")}</div>`;
  if (openMenuAccount) {
    const restored = accountList.querySelector(`[data-id="${CSS.escape(openMenuAccount)}"] .acct-menu`);
    if (restored) restored.setAttribute("open", "");
  }
  if (rowFocus && !focusAccountControl(rowFocus)) {
    if (document.activeElement === document.body) filterBar.querySelector(".active")?.focus({ preventScroll: true });
    rowFocus = null;
  }
}

function chosenAccount() {
  return accountRows.find(account => account.account === quotaAccount.value);
}

function showAccountEditor() {
  const account = chosenAccount();
  $("#account-editor").hidden = !account;
  saveAccount.hidden = $("#account-editor").hidden;
  removeAccount.hidden = $("#account-editor").hidden || account?.enabled !== false;
  removeAccount.textContent = "移出账号池";
  nickname.value = account?.nickname || "";
  note.value = account?.note || "";
}

function showSettings(result, { preserveModelDraft = false } = {}) {
  if (result.backend !== backend.value) return;
  currentPolicy = result;
  if (!preserveModelDraft && !executors.get(result.backend)?.replyOnlyExecutor) showModelSettings();
  const priorAccount = quotaAccount.value;
  const previousQuota = new Map(accountRows.map(item => [item.account, {
    quota: item.quota,
    loginStatus: item.loginStatus,
    quotaError: item.quotaError,
    quotaErrorMessage: item.quotaErrorMessage,
  }]));
  quotaAccount.replaceChildren();
  accountRows = (result.accounts || []).map(item => {
    const cached = previousQuota.get(item.account);
    // Only preserve a previously observed healthy quota when the backend didn't reset login state.
    if (
      cached &&
      cached.quota?.status === "observed" &&
      !item.quota &&
      item.enabled !== false &&
      cached.loginStatus === item.loginStatus
    ) {
      return {
        ...item,
        quota: cached.quota,
      };
    }
    return item;
  });
  for (const account of accountRows) quotaAccount.add(new Option(accountName(account), account.account));
  if (accountRows.some(account => account.account === priorAccount)) quotaAccount.value = priorAccount;
  accountStatus.textContent = result.quotaLedgerError ? "额度账本损坏" : "";
  accountStatus.classList.toggle("is-error", Boolean(result.quotaLedgerError));
  const isWeb = Boolean(executors.get(result.backend)?.replyOnlyExecutor);
  const autoRefreshWrap = $("#auto-refresh-wrap");
  const autoRefreshToggle = $("#auto-refresh-toggle");
  if (autoRefreshWrap && autoRefreshToggle) {
    autoRefreshWrap.hidden = isWeb;
    autoRefreshToggle.disabled = false;
    autoRefreshToggle.checked = result.settings?.autoRefreshToken !== false;
    autoRefreshWrap.title = result.tokenRefreshMode === "cli_managed"
      ? "总开关：该工具默认由官方 CLI 自动管理登录态，此开关记录全局刷新策略"
      : "总开关：是否允许该工具自动刷新过期 Token";
  }
  renderAccounts();
  paintQueue();
  if (!accountDialog.open) showAccountEditor();
  connectAccount.disabled = false;
  showLoginControls(loginJob);
}

async function editAccount(changes, targetAccount = null, { fromDialog = false } = {}) {
  const product = backend.value;
  const account = targetAccount || chosenAccount();
  if (!account) return;
  const key = `${product}/${account.account}`;
  if (busyAccounts.has(key)) {
    showToast("该账号操作正在处理中", "info");
    return;
  }
  const dialogTarget = fromDialog && accountDialog.open ? quotaAccount.value : null;
  busyAccounts.add(key);
  if (fromDialog) {
    saveAccount.disabled = true;
    saveAccount.classList.add("is-busy");
    removeAccount.disabled = true;
  }
  renderAccounts();
  try {
    await call("account", { backend: product, account: account.account, ...changes });
    const latest = await call("settings", { backend: product });
    if (backend.value === product) {
      showSettings(latest, { preserveModelDraft: true });
    }
    if (fromDialog && accountDialog.open && dialogTarget === account.account) {
      removeAccount.textContent = "移出账号池";
      accountDialog.close();
    }
    showToast(
      changes.operation === "remove"
        ? "已移出账号池"
        : "enabled" in changes
          ? (changes.enabled ? "账号已启用" : "账号已停用")
          : "autoRefresh" in changes
            ? (changes.autoRefresh ? "已开启该账号自动刷新 Token" : "已关闭该账号自动刷新 Token")
            : "账号设置已保存",
    );
    void refreshQueue();
    void refreshReadiness(product);
  } catch (error) {
    if (fromDialog && changes.operation === "remove") removeAccount.textContent = "移出账号池";
    showToast(error.message, "error");
  } finally {
    busyAccounts.delete(key);
    if (fromDialog) {
      saveAccount.disabled = false;
      saveAccount.classList.remove("is-busy");
      removeAccount.disabled = false;
    }
    if (backend.value === product) renderAccounts();
  }
}

async function testAccount(account) {
  const product = backend.value;
  const key = `${product}/${account.account}`;
  if (testingAccounts.has(key)) {
    showToast("该账号正在查询额度，请稍候", "info");
    return;
  }
  testingAccounts.add(key);
  account.quotaError = false;
  account.quotaErrorMessage = "";
  renderAccounts();
  try {
    const result = await call("quota-test", { backend: product, account: account.account });
    const shown = backend.value === product
      ? accountRows.find(item => item.account === account.account)
      : null;
    const ok = ["observed", "previously_used", "browser_confirmed"].includes(result.loginStatus)
      && result.quota?.status === "observed";
    if (shown) {
      shown.quota = result.quota;
      shown.loginStatus = result.loginStatus;
      shown.quotaError = !ok;
      shown.quotaErrorMessage = "";
      flashAccountKey = key;
      setTimeout(() => { if (flashAccountKey === key) flashAccountKey = ""; }, 1200);
    }
    const text = ok
      ? compactQuota(result.quota, product)
      : result.loginStatus === "authentication_required"
        ? "登录已失效"
        : compactQuota(result.quota, product);
    showToast(`${accountName(account)}：${text}`, ok ? "success" : "error");
    void refreshReadiness(product);
    void refreshQueue().then(renderAccounts);
  } catch (error) {
    if (backend.value === product) {
      const shown = accountRows.find(item => item.account === account.account);
      if (shown) {
        shown.quotaError = true;
        shown.quotaErrorMessage = error.message;
      }
    }
    showToast(`${accountName(account)}：${error.message}`, "error");
  } finally {
    testingAccounts.delete(key);
    if (backend.value === product) renderAccounts();
  }
}

async function resetSkip(account, product = backend.value) {
  const key = `${product}/${account.account}`;
  if (busyAccounts.has(key)) {
    showToast("操作正在处理中，请稍候", "info");
    return;
  }
  busyAccounts.add(key);
  renderAccounts();
  try {
    const result = await call("queue-reset-account", { backend: product, account: account.account });
    showToast(result?.ok === false ? (result.reason || "解除跳过未成功") : "已解除跳过并清零失败计数", result?.ok === false ? "error" : "success");
    await refreshQueue();
    await loadModels(true, true);
  } catch (error) {
    showToast(error.message, "error");
  } finally {
    busyAccounts.delete(key);
    if (backend.value === product) renderAccounts();
  }
}

function closeAccountMenus(except = null) {
  accountList.querySelectorAll(".acct-menu[open]").forEach(menu => {
    if (menu !== except) {
      menu.removeAttribute("open");
      menu.classList.remove("open-up");
    }
  });
}

accountList.addEventListener("toggle", event => {
  const menu = event.target;
  if (!(menu instanceof Element) || !menu.matches(".acct-menu")) return;
  if (!menu.open) {
    menu.classList.remove("open-up");
    return;
  }
  closeAccountMenus(menu);
  menu.classList.remove("open-up");
  const panel = menu.querySelector(".acct-menu-panel");
  const summary = menu.querySelector("summary");
  const wrap = accountList.closest(".account-list-wrap");
  if (panel && summary && wrap) {
    const pRect = panel.getBoundingClientRect();
    const sRect = summary.getBoundingClientRect();
    const wRect = wrap.getBoundingClientRect();
    const spaceAbove = sRect.top - wRect.top - 4;
    if (pRect.bottom > wRect.bottom - 4 && spaceAbove >= pRect.height) {
      menu.classList.add("open-up");
    }
  }
}, true);

filterBar.addEventListener("click", event => {
  const chip = event.target.closest("[data-filter]");
  if (!chip) return;
  curFilter = chip.dataset.filter;
  renderAccounts();
});

async function refreshAccountToken(account) {
  const product = backend.value;
  const key = `${product}/${account.account}`;
  if (busyAccounts.has(key) || testingAccounts.has(key)) {
    showToast("该账号正在处理中，请稍候", "info");
    return;
  }
  busyAccounts.add(key);
  testingAccounts.add(key);
  renderAccounts();
  try {
    const result = await call("account-refresh-token", { backend: product, account: account.account });
    const shown = backend.value === product
      ? accountRows.find(item => item.account === account.account)
      : null;
    if (shown && result.quota) {
      shown.quota = result.quota;
      shown.loginStatus = result.loginStatus || shown.loginStatus;
      shown.quotaError = result.quota.status !== "observed";
      shown.quotaErrorMessage = "";
      flashAccountKey = key;
      setTimeout(() => { if (flashAccountKey === key) flashAccountKey = ""; }, 1200);
    }
    if (result.status && result.status !== "ready") {
      if (shown && result.quota) {
        shown.quota = result.quota;
        shown.loginStatus = result.loginStatus || shown.loginStatus;
        shown.quotaError = true;
        shown.quotaErrorMessage = result.detail || "";
      } else if (shown && result.status === "authentication_required") {
        shown.loginStatus = "authentication_required";
        shown.quotaError = true;
        shown.quotaErrorMessage = result.detail || "需重新登录";
      }
      showToast(`${accountName(account)}：${result.detail || "Token 刷新失败"}`, "error");
    } else if (result.mode === "external_sync") {
      const text = result.syncedFromSource ? "已从来源同步最新 Token" : "已核对外部来源（已是最新）";
      showToast(`${accountName(account)}：${text}`, "success");
    } else if (result.mode === "cli_managed") {
      showToast(`${accountName(account)}：${result.detail || "已核验登录态"}`, "info");
    } else {
      const text = result.refreshed ? "Token 已刷新" : (result.syncedFromSource ? "已同步最新 Token" : "Token 已验证有效");
      showToast(`${accountName(account)}：${text}`, "success");
    }
    void refreshReadiness(product);
    void refreshQueue().then(renderAccounts);
  } catch (error) {
    showToast(`${accountName(account)}：${error.message}`, "error");
  } finally {
    busyAccounts.delete(key);
    testingAccounts.delete(key);
    if (backend.value === product) renderAccounts();
  }
}

$("#auto-refresh-toggle")?.addEventListener("change", async event => {
  const input = event.target;
  const product = backend.value;
  if (!product) return;
  const enabled = Boolean(input.checked);
  input.disabled = true;
  try {
    const result = await call("settings", { backend: product, autoRefreshToken: enabled });
    if (backend.value === product) showSettings(result, { preserveModelDraft: true });
    const cliManaged = result.tokenRefreshMode === "cli_managed";
    showToast(
      cliManaged
        ? "已保存刷新策略（该工具由官方 CLI 管理登录态）"
        : (enabled ? "已开启自动刷新 Token" : "已关闭自动刷新 Token"),
    );
  } catch (error) {
    if (backend.value === product) input.checked = !enabled;
    showToast(error.message, "error");
  } finally {
    if (backend.value === product) input.disabled = false;
  }
});

accountList.addEventListener("click", event => {
  const button = event.target.closest("button[data-action]");
  if (!button) return;
  const card = button.closest(".acct");
  const account = accountRows.find(row => row.account === card?.dataset.id);
  if (!account) return;
  quotaAccount.value = account.account;
  card.querySelector(".acct-menu")?.removeAttribute("open");
  const action = button.dataset.action;
  if (action === "test") return void testAccount(account);
  if (action === "refresh-token") return void refreshAccountToken(account);
  if (action === "toggle-auto-refresh") return void editAccount({ autoRefresh: account.autoRefresh === false }, account);
  if (action === "reset-skip") return void resetSkip(account);
  if (action === "relogin") return void openReloginDialog(account);
  if (action === "toggle") return void editAccount({ enabled: account.enabled === false }, account);
  if (action === "remove" || action === "edit") {
    quotaAccount.value = account.account;
    accountEditorFocus = { backend: backend.value, account: account.account, action: "edit" };
    showAccountEditor();
    openDialog(accountDialog);
  }
});

accountDialog.addEventListener("close", () => {
  focusAccountControl(accountEditorFocus);
  accountEditorFocus = null;
});

saveAccount.addEventListener("click", () => editAccount({ nickname: nickname.value, note: note.value }, chosenAccount(), { fromDialog: true }));
removeAccount.addEventListener("click", () => {
  if (removeAccount.textContent === "确认移出") editAccount({ operation: "remove" }, chosenAccount(), { fromDialog: true });
  else removeAccount.textContent = "确认移出";
});
