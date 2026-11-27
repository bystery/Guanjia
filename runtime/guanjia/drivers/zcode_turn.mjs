// zcode_turn.mjs — ZCode CLI 单轮驱动（薄封装，零协议重造）。
// 权限档：permissionMode='yolo' 仅允许在 cfg.dataBaseDir 指定的隔离数据根上运行，
// 非用户实例；预检 fail-closed，拒发即 E_PREFLIGHT_FAILED，绝不读 ~/.zcode/v2。
// 适配器原文复用 vendor/zcode_app_server.mjs（zcode.cjs app-server --stdio，经
// ZCode.exe ELECTRON_RUN_AS_NODE；支持 dataBaseDir 隔离数据根 + provider env 解析，
// 原文未改；实际以运行时探针为准）。
// 约束：隔离数据根自持 provider_config/config/credentials/onboarding-record 四文件
// 与独立 .credential-secret（由 Python 侧确保）；app-server 不暴露 cost_usd（报 unknown）；
// 发送一次不重发；收尾 stdin.end() 优雅退出，不 taskkill 任何进程；超时只走
// 原生 session/stop RPC。
// 用法：node zcode_turn.mjs <cfg.json>
// cfg = {cwd,prompt,model,providerId,dataBaseDir,reasoningLevel,turnTimeoutMs,
//        resumeSessionId?,cancelRequestFile?}
// 托管续聊：resumeSessionId 非空 → start() 走 session/resume（同原生会话跨进程续聊；
// 协议证据=zcode.cjs 内建 schema {sessionId,workspace?}，会话库持久在 ZCODE_DATA_BASE_DIR
// 下，隔离数据根即续聊载体）。停止：cancelRequestFile 指向的文件出现即转发原生
// session/stop（stopTurn），并记录转发/确认证据；停止后终态由原生回执判定，不推测。
import { ZCodeAppServerAdapter } from '../vendor/zcode_app_server.mjs';
import { matchesProfileIdentity } from './zcode_quota.mjs';
import { startPlanHost } from './zcode_start_plan.mjs';
import { readFileSync, existsSync, writeFileSync, renameSync } from 'fs';
import { join } from 'path';

const cfg = JSON.parse(readFileSync(process.argv[2], 'utf-8'));
// 凭据编解码在驱动进程内也会发生（startPlanHost 读原生 token）：本进程同样注入独立 secret。
if (typeof cfg.credentialSecret === 'string' && cfg.credentialSecret) {
  process.env.ZCODE_CREDENTIAL_SECRET = cfg.credentialSecret;
}
const t0 = Date.now();
// 完成驱动：turnTimeoutMs 为 null/缺省 → 无任务级截止，等原生完成事件；
// 仅显式传入时才作局部等待预算，且超时只报 unknown，绝不主动取消原生任务。
const TURN_TIMEOUT_MS = cfg.turnTimeoutMs ?? null;

// ── 权限预检（fail-closed：拒发即结构化错误，不静默继续）──
const PERMISSION_MODE = cfg.permissionMode || 'yolo'; // yolo=owned 隔离实例，非用户实例
const PERMISSION_MODE_ALLOWED = ['yolo', 'build'];
const ZCODE_SEED_FILES = cfg.seedFiles || ['provider_config.json', 'config.json', 'credentials.json', 'onboarding-record.json'];
function preflight() {
  if (!cfg.credentialSecret) {
    return { ok: false, reason: 'ZCODE_CREDENTIAL_SECRET 未注入：拒绝按本机路径派生凭据密钥',
      errorCode: 'E_ACCOUNT_AUTH_REQUIRED' };
  }
  if (!PERMISSION_MODE_ALLOWED.includes(PERMISSION_MODE)) {
    return { ok: false, reason: `权限档非法：'${PERMISSION_MODE}' 不在允许集 ${JSON.stringify(PERMISSION_MODE_ALLOWED)}` };
  }
  if (!cfg.dataBaseDir) {
    return { ok: false, reason: 'cfg.dataBaseDir 缺失 —— yolo 仅允许 owned 隔离数据根，拒绝落到用户 ~/.zcode 实例' };
  }
  const isolatedV2 = join(cfg.dataBaseDir, '.zcode', 'v2');
  const missing = ZCODE_SEED_FILES.filter((f) => !existsSync(join(isolatedV2, f)));
  if (missing.length > 0) {
    return { ok: false, reason: '隔离数据根预播种文件缺失（未播种/播种不完整）', isolatedV2, missing };
  }
  if (cfg.identityDigest && !matchesProfileIdentity(join(isolatedV2, 'credentials.json'), cfg.identityDigest)) {
    return {ok: false, reason: '无法确认当前凭据仍属于已保存的 ZCode 账号',
      errorCode: cfg.resumeSessionId ? 'E_MANAGED_ACCOUNT_CHANGED' : 'E_ACCOUNT_AUTH_REQUIRED'};
  }
  return { ok: true };
}
const pf = preflight();

const out = {
  route: 'zcode_cli', model: cfg.model, providerId: cfg.providerId,
  dataBaseDir: cfg.dataBaseDir, reasoningLevel: cfg.reasoningLevel || null,
  dispatchState: 'not_sent',
  product: 'zcode.cjs app-server --stdio (ZCode.exe ELECTRON_RUN_AS_NODE)',
  permissionMode: PERMISSION_MODE,
  permissionAccess: cfg.permissionAccess || 'accept-edits',
};
if (!pf.ok) {
  out.accepted = false;
  out.error = 'E_PREFLIGHT_FAILED';
  out.dispatchState = 'not_sent';
  out.error_code = pf.errorCode || out.error;
  out.preflight = pf;
  out.note = '权限预检未过，已拒发（未启动任何 CLI 进程）；原因与缺失项见 preflight 字段';
  console.log(JSON.stringify(out));
  process.exit(1);
}
let a = null;
function observe(message = null, state = 'running') {
  if (!cfg.nativeProgressPath) return;
  try {
    const temp = cfg.nativeProgressPath + '.tmp';
    writeFileSync(temp, JSON.stringify({state, nativeSessionId: a?.sessionId || null,
      lastNativeUpdate: message?.method || null, observedAt: new Date().toISOString()}));
    renameSync(temp, cfg.nativeProgressPath);
  } catch {}
}
try {
  a = new ZCodeAppServerAdapter({
    zcodePath: cfg.zcodePath, electronBin: cfg.electronBin,
    personalProviderConfigFile: cfg.personalProviderConfigFile,
    cwd: cfg.cwd, providerId: cfg.providerId, modelId: cfg.model,
    reasoningLevel: cfg.reasoningLevel || null, permissionMode: PERMISSION_MODE,
    permissionAccess: cfg.permissionAccess || 'accept-edits',
    dataBaseDir: cfg.dataBaseDir,
    credentialSecret: cfg.credentialSecret || null,
    runDir: cfg.runDir,
    resumeSessionId: cfg.resumeSessionId || null,
    onEvent: observe,
    ...startPlanHost(cfg),
  });
  await a.start(); // 续聊走 session/resume，新会话走 session/create。
  out.resume = {
    requested: cfg.resumeSessionId || null,
    resumed: Boolean(a.resumed),
    evidence: a.resumeEvidence || null,
  };
  out.nativeSessionId = a.sessionId || null;
  out.native_session_id = a.sessionId || null;
  out.projectPath = a.nativeProjectPath || null;
  if (cfg.cancelRequestFile && existsSync(cfg.cancelRequestFile)) {
    out.dispatchState = 'cancelled';
    out.error_code = 'E_CANCELLED_BEFORE_SEND';
    throw new Error('E_CANCELLED_BEFORE_SEND');
  }
  if (a.actualPermissionMode !== PERMISSION_MODE) {
    out.error_code = 'E_NATIVE_PERMISSION_MISMATCH';
    if (!await a.setPermissionMode()) throw new Error('无法确认 ZCode 已应用本轮权限档');
    out.error_code = null;
  }
  out.effectiveConfig = {
    modelId: a.actualModel || null, providerId: a.actualProvider || null,
    reasoningRequested: a.reasoningRequested ? a.reasoningLevel : 'product_default',
    reasoningInjected: a.reasoningLevel || null,
    reasoningInjection: a.reasoningInjection || null,
    thoughtLevelReadBack: a.actualThoughtLevel ?? null,
    permissionMode: a.actualPermissionMode ?? null, permissionRequested: a.permissionMode,
    providerConfig: a.providerConfigEvidence || null,
  };
  if (a.actualPermissionMode !== PERMISSION_MODE) {
    out.dispatchState = 'not_sent';
    out.error_code = 'E_NATIVE_PERMISSION_MISMATCH';
    throw new Error('原生会话的权限档与本轮请求不一致');
  }
  if (cfg.requireNativeRoute && (a.actualModel !== cfg.model || a.actualProvider !== cfg.providerId)) {
    out.error_code = 'E_ACCOUNT_MODEL_UNAVAILABLE';
    throw new Error('ZCode 未回读所选官方权益的原生模型与供应商');
  }
  if (!cfg.resumeSessionId && ((a.actualModel && a.actualModel !== cfg.model)
      || (a.actualProvider && a.actualProvider !== cfg.providerId))) {
    out.dispatchState = 'not_sent';
    out.error_code = 'E_NATIVE_MODEL_MISMATCH';
    throw new Error('原生会话的模型或提供商与本轮请求不一致');
  }

  async function readUsage() {
    try { return await a._request('session/usage', { sessionId: a.sessionId }, 20000); }
    catch (e) { return { error: String((e && e.message) || e) }; }
  }

  // 单次发送，不重发；停止/超时只走原生 stopTurn（session/stop RPC），不 kill 进程。
  // 停止请求文件（托管停止契约）：出现即转发原生 stop，并记录转发/确认证据。
  out.dispatchState = 'unknown';
  const pending = a.sendTurn(cfg.prompt).then(
    (t) => ({ resolved: t }), (e) => ({
      rejected: String((e && e.message) || e), requestAccepted: e?.requestAccepted,
      nativeError: e?.nativeError,
    }));
  const cancelFile = cfg.cancelRequestFile || null;
  let cancelForwarded = false;
  async function awaitTurn(limitMs) {
    const deadline = limitMs == null ? Infinity : Date.now() + limitMs;
    for (;;) {
      if (cancelFile && !cancelForwarded && existsSync(cancelFile)) {
        out.cancelForwarded = cancelForwarded = true;
        try { out.nativeStop = await a.stopTurn(); }
        catch (e) { out.nativeStop = { stopped: false, error: String((e && e.message) || e) }; }
      }
      const remaining = deadline - Date.now();
      if (remaining <= 0) return null;
      const slice = await Promise.race([
        pending.then((t) => ({ turn: t })),
        new Promise((r) => setTimeout(() => r(null), Math.min(500, remaining))),
      ]);
      if (slice) return slice.turn;
    }
  }
  let t = await awaitTurn(TURN_TIMEOUT_MS);
  if (t === null) {
    // 局部等待预算耗尽（仅显式 turnTimeoutMs 时可能发生）：只报告本次观察未确认，
    // 不主动 stopTurn 取消原生任务；终态保持 unknown，
    // 已交付产物由 accept_order 独立核验，用户仍可继续查询同一 run。
    out.timedOut = true;
    out.error_code = out.error_code || 'E_LOCAL_WAIT_UNCONFIRMED';
  }
  const winner = t || { stillPending: true };
  out.accepted = Boolean(winner.resolved && winner.resolved.accepted);
  if (out.accepted) out.dispatchState = 'completed';
  out.reply = winner.resolved ? (winner.resolved.reply || '') : null;
  out.replyComplete = Boolean(winner.resolved?.replyComplete ?? (out.accepted
    && typeof out.reply === 'string' && out.reply.trim().length > 0));
  out.replySource = winner.resolved?.replySource || (out.accepted ? 'result' : 'none');
  out.partialReply = Boolean(winner.resolved?.partialReply ?? false);
  out.streamChars = Number.isInteger(winner.resolved?.streamChars) ? winner.resolved.streamChars
    : (typeof out.reply === 'string' ? out.reply.length : 0);
  out.projectPath = winner.resolved?.projectPath || out.projectPath || null;
  out.replyEvidence = winner.resolved?.replyEvidence || null;
  if (winner.resolved?.effectiveConfig) out.effectiveConfig = winner.resolved.effectiveConfig;
  out.turnId = winner.resolved ? winner.resolved.turnId : null;
  out.stopReason = winner.resolved?.stopReason || null;
  out.nativeError = winner.resolved?.nativeError || winner.nativeError || null;
  if (out.accepted && ((out.effectiveConfig.modelId && out.effectiveConfig.modelId !== cfg.model)
      || (out.effectiveConfig.providerId && out.effectiveConfig.providerId !== cfg.providerId))) {
    out.accepted = false;
    out.dispatchState = 'unknown';
    out.error_code = 'E_NATIVE_MODEL_MISMATCH';
  }
  if (winner.requestAccepted === false) out.requestAccepted = false;
  out.rejected = winner.rejected || null;
  out.cancelForwarded = Boolean(cancelForwarded);
  // 原生停止确认 = session/stop stopped 证据 + 本轮确已结束且未产出已接受回复。
  // 两者缺一（如停止已确认但轮仍 pending）不判 cancelled——终态留 unknown。
  const turnEnded = Boolean(winner.resolved || winner.rejected);
  out.nativeTerminalEvents = a.eventLog.filter(event =>
    ['turn-completed', 'turn-failed', 'turn-cancelled'].includes(event.params?.kind));
  if (out.stopReason === 'cancelled' && out.nativeTerminalEvents.some(event =>
      event.params?.sessionId === a.sessionId && event.params?.turnId === out.turnId)) {
    out.nativeStop = {...out.nativeStop, stopped: true,
      confirmation_type: 'native_terminal_cancelled', terminalTurnId: out.turnId,
      raw_facts: {...out.nativeStop?.raw_facts, writes_stopped: true, native_terminal_cancelled: true}};
    out.dispatchState = 'cancelled';
    out.error_code = 'E_CANCELLED';
  }
  out.stoppedByStop = Boolean(cancelForwarded && out.nativeStop && out.nativeStop.stopped === true
    && turnEnded && !out.accepted);
  out.usageAfter = await readUsage();
  out.cost_usd = 'unknown_not_exposed_by_app_server';
} catch (e) {
  out.accepted = false;
  const message = typeof e?.message === 'string' ? e.message : 'ZCode 原生请求失败';
  out.error = message.replace(/eyJ[A-Za-z0-9_.=-]+/g, '[redacted]');
  if (typeof e?.code === 'number') out.nativeError = {code: e.code};
  if (out.dispatchState === 'not_sent' && /Provider Registry.*不存在.*(?:Model|Provider)/i.test(message)) {
    out.error_code = 'E_ACCOUNT_MODEL_UNAVAILABLE';
  }
  if (out.dispatchState === 'not_sent' && /Reasoning (?:level is required|effort .* is not supported)/i.test(message)) {
    out.error_code = 'E_EFFORT_UNSUPPORTED';
  }
}
out.elapsed_ms = Date.now() - t0;
observe(null, out.dispatchState || (out.accepted ? 'completed' : out.stoppedByStop ? 'cancelled' : 'unknown'));
if (a) {
  try { a.child.stdin.end(); } catch {} // 优雅退出（常规退出路径），不 taskkill
  await new Promise((r) => setTimeout(r, 4000));
  out.teardown = { method: 'stdin end (regular exit path)', alive: a.isAlive() };
}
console.log(JSON.stringify(out));
process.exit(out.accepted ? 0 : 1);
