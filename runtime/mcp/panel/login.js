let loginTimer, loginChecking = false, queuedLoginAction = null;

function showLoginControls(job) {
  const pending = job?.state === "pending";
  const link = pending && job.loginUrl;
  loginLinkActions.hidden = !link;
  loginLinkText.hidden = !link;
  loginNickname.closest(".field").hidden = Boolean(job);
  const canConnect = Boolean(isLocal || embeddedKey);
  const form = executors.get(job?.backend || backend.value);
  const providers = form?.loginProviders || [];
  connectAccount.hidden = !canConnect || (!form?.browserLogin && !job);
  loginControls.hidden = !form?.browserLogin && !job;
  const previousProvider = loginProvider.value;
  loginProvider.replaceChildren(...providers.map(provider => new Option(provider.label, provider.id)));
  if (providers.some(provider => provider.id === previousProvider)) loginProvider.value = previousProvider;
  $("#login-provider-wrap").hidden = Boolean(job) || providers.length < 2;
  addAccount.hidden = Boolean(job);
  addAccount.disabled = Boolean(job) || !canConnect || !form?.browserLogin;
  checkLogin.hidden = !job || job.state === "save_failed";
  retryLoginSave.hidden = job?.state !== "save_failed";
  cancelLogin.hidden = !(pending || job?.state === "save_failed");
  loginExpiry.hidden = !pending || !job.expiresAt;
  if (link) {
    const url = new URL(job.loginUrl);
    if (url.protocol !== "https:") throw new Error("授权链接无效");
    loginUrl.href = url.href;
    if (loginLinkText.value !== job.loginUrl) loginLinkText.value = job.loginUrl;
  } else {
    loginUrl.removeAttribute("href");
    loginLinkText.value = "";
  }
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
  if (loginChecking) {
    if (operation !== "status") queuedLoginAction = operation;
    return;
  }
  const { id } = loginJob;
  clearTimeout(loginTimer);
  loginChecking = true;
  try {
    await showLogin(await call("login", "", { operation, id }));
  } catch (error) {
    if (loginJob?.id !== id) return;
    loginStatus.textContent = operation === "retry-save"
      ? "保存暂时失败，可以重试"
      : loginJob.state === "connected" ? "已授权，账号列表回读失败" : "查询暂时失败，正在重试";
    scheduleLoginCheck(4000);
  } finally {
    loginChecking = false;
    if (queuedLoginAction) {
      const next = queuedLoginAction;
      queuedLoginAction = null;
      if (loginJob?.id === id) void checkLoginProgress(next);
    }
  }
}

async function showLogin(job) {
  if (loginJob?.id !== job.id) return;
  if (loginJob.state !== "pending" && job.state === "pending") return;
  if (job.state === "lost") {
    loginJob = null;
    showLoginControls(null);
    loginStatus.textContent = "找不到此授权。请先刷新账号列表。";
    return;
  }
  loginJob = job;
  showLoginControls(job);
  if (job.state === "pending") {
    loginStatus.textContent = job.phase === "verifying" ? "正在核验账号…" : job.loginUrl ? "等待授权…" : "正在生成链接…";
    scheduleLoginCheck();
    return;
  }
  if (job.state === "save_failed") {
    loginStatus.textContent = job.error || "账号保存失败";
    return;
  }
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
      loginJob = null;
      showLoginControls(null);
      loginStatus.textContent = "";
      loginDialog.close();
      showToast(job.reconnected ? `${accountName(account)} 登录凭据已更新` : `${accountName(account)} 已添加`);
      void refreshReadiness(job.backend);
      if (job.backend === backend.value) void loadModels(true, true);
    } catch (error) {
      loginStatus.textContent = account ? "账号已入池，正在确认" : "已授权，账号列表回读失败";
      scheduleLoginCheck(4000);
    }
    return;
  }
  const message = ({ failed: job.error || "授权核验失败", expired: job.error || "授权链接已过期", duplicate: "账号已在列表中", cancelled: "登录已取消" })[job.state] || "登录已结束";
  loginStatus.textContent = message;
  try {
    await call("login", "", { operation: "ack", id: job.id });
  } catch {
    scheduleLoginCheck(4000);
    return;
  }
  loginJob = null;
  showLoginControls(null);
  if (!loginDialog.open && job.state !== "cancelled") showToast(message, "error");
}

function openReloginDialog(account) {
  const product = loginJob?.backend || backend.value;
  loginTitle.textContent = `重新登录 · ${executorLabel(product) || product}`;
  if (!loginJob) {
    loginStatus.textContent = "使用同一账号重新授权后会自动覆盖更新原凭据。";
    loginNickname.value = account?.nickname || "";
    showLoginControls(null);
    const preferredProvider = [account?.nativeAuthFamily, account?.nativeProvider]
      .find(v => v && [...loginProvider.options].some(o => o.value === v));
    if (preferredProvider) {
      loginProvider.value = preferredProvider;
    }
  }
  openDialog(loginDialog);
}

connectAccount.addEventListener("click", () => {
  const product = loginJob?.backend || backend.value;
  loginTitle.textContent = executorLabel(product) || "新增账号";
  if (!loginJob) {
    loginStatus.textContent = "";
    loginNickname.value = "";
    showLoginControls(null);
  }
  openDialog(loginDialog);
});

closeLogin.addEventListener("click", () => loginDialog.close());
checkLogin.addEventListener("click", () => checkLoginProgress());
retryLoginSave.addEventListener("click", () => checkLoginProgress("retry-save"));

copyLoginUrl.addEventListener("click", async () => {
  const job = loginJob, link = loginLinkText.value;
  if (!job || !link || loginLinkText.hidden || copyLoginUrl.disabled) return;
  copyLoginUrl.disabled = true;
  let copied = false;
  try {
    copied = (await call("login", "", { operation: "copy-link", id: job.id })).copied === true;
  } catch {
    copied = false;
  } finally {
    copyLoginUrl.disabled = false;
  }
  if (job.id !== loginJob?.id || link !== loginLinkText.value || loginLinkText.hidden || !loginDialog.open) return;
  if (copied) showToast("链接已复制");
  else {
    loginLinkText.focus();
    loginLinkText.select();
    showToast("链接已选中，按 Ctrl+C / Cmd+C 复制");
  }
});

loginLinkText.addEventListener("focus", () => loginLinkText.select());

addAccount.addEventListener("click", async () => {
  if (loginJob) return;
  addAccount.disabled = true;
  addAccount.classList.add("is-busy");
  try {
    const job = await call("login", "", {
      operation: "start",
      backend: backend.value,
      nickname: loginNickname.value,
      ...(loginProvider.value ? { provider: loginProvider.value } : {}),
    });
    loginJob = job;
    await showLogin(job);
  } catch (error) {
    addAccount.disabled = false;
    loginStatus.textContent = error.message;
  } finally {
    addAccount.classList.remove("is-busy");
  }
});

cancelLogin.addEventListener("click", () => checkLoginProgress("cancel"));
