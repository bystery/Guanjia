// zcode_turn.mjs — ZCode CLI 单轮驱动：node zcode_turn.mjs <cfg.json>
// 经 ZCodeAppServerAdapter 运行于 cfg.dataBaseDir 隔离数据根；父进程在 stdin 转发取消信号。
import { ZCodeAppServerAdapter } from '../bridges/zcode_app_server.mjs';
import { matchesProfileIdentity } from './zcode_quota.mjs';
import { startPlanHost } from './zcode_start_plan.mjs';
import { nativeFileWriter, redactSecrets } from '../bridges/native_turn_files.mjs';
import { readFileSync, existsSync } from 'fs';
import { join } from 'path';
import { createInterface } from 'node:readline';

const cfg = JSON.parse(readFileSync(process.argv[2], 'utf-8'));
const CANCEL = Symbol('cancel');
let signalCancel;
const cancelSignal = new Promise(resolve => { signalCancel = resolve; });
let cancelRequested = false;
const control = createInterface({ input: process.stdin, crlfDelay: Infinity });
control.on('line', line => {
  if (line === 'cancel') {
    cancelRequested = true;
    signalCancel(CANCEL);
  } else console.error('ZCode driver received an unknown control message');
});
function loadCredentialSecret(dataBaseDir) {
  if (!dataBaseDir) return null;
  const secretPath = join(dataBaseDir, '.zcode', 'v2', '.credential-secret');
  if (!existsSync(secretPath)) return null;
  const value = readFileSync(secretPath, 'utf-8').trim();
  return /^[A-Za-z0-9]{32,}$/.test(value) ? value : null;
}

const credentialSecret = loadCredentialSecret(cfg.dataBaseDir);
// 凭据编解码在驱动进程内也会发生（startPlanHost 读原生 token）：本进程同样注入独立 secret。
if (credentialSecret) {
  process.env.ZCODE_CREDENTIAL_SECRET = credentialSecret;
}
const t0 = Date.now();
// 完成驱动：turnTimeoutMs 为 null/缺省 → 无任务级截止，等原生完成事件；
// 仅显式传入时才作局部等待预算，且超时只报 unknown，绝不主动取消原生任务。
const TURN_TIMEOUT_MS = cfg.turnTimeoutMs ?? null;
const NATIVE_STOP_GRACE_MS = 15000;

async function waitForTurn(signals, limitMs) {
  if (limitMs == null) return await Promise.race(signals);
  let timer;
  const deadline = new Promise(resolve => { timer = setTimeout(() => resolve(null), limitMs); });
  try { return await Promise.race([...signals, deadline]); }
  finally { clearTimeout(timer); }
}

// 权限预检：拒发即结构化错误，不静默继续
const PERMISSION_MODE = cfg.permissionMode || 'yolo'; // yolo=owned 隔离实例，非用户实例
const PERMISSION_MODE_ALLOWED = ['yolo', 'build'];
const ZCODE_SEED_FILES = cfg.seedFiles || ['provider_config.json', 'config.json', 'credentials.json', 'onboarding-record.json'];
function preflight() {
  if (!cfg.dataBaseDir) {
    return { ok: false, reason: 'cfg.dataBaseDir 缺失 —— yolo 仅允许 owned 隔离数据根，拒绝落到用户 ~/.zcode 实例' };
  }
  if (!credentialSecret) {
    return { ok: false, reason: '隔离数据根缺少合法的 .credential-secret：拒绝按本机路径派生凭据密钥',
      errorCode: 'E_ACCOUNT_AUTH_REQUIRED' };
  }
  if (!PERMISSION_MODE_ALLOWED.includes(PERMISSION_MODE)) {
    return { ok: false, reason: `权限档非法：'${PERMISSION_MODE}' 不在允许集 ${JSON.stringify(PERMISSION_MODE_ALLOWED)}` };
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
  route: 'zcode', model: cfg.model, providerId: cfg.providerId,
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
const writeAtomic = nativeFileWriter();
function observe(message = null, state = 'running') {
  writeAtomic(cfg.nativeProgressPath, JSON.stringify({state, nativeSessionId: a?.sessionId || null,
    lastNativeUpdate: message?.method || null, lastNativeEvent: message?.params?.kind || null,
    observedAt: new Date().toISOString()}));
}
try {
  a = new ZCodeAppServerAdapter({
    zcodePath: cfg.zcodePath, electronBin: cfg.electronBin,
    personalProviderConfigFile: cfg.personalProviderConfigFile,
    cwd: cfg.cwd, providerId: cfg.providerId, modelId: cfg.model,
    reasoningLevel: cfg.reasoningLevel || null, permissionMode: PERMISSION_MODE,
    permissionAccess: cfg.permissionAccess || 'accept-edits',
    dataBaseDir: cfg.dataBaseDir,
    credentialSecret: credentialSecret || null,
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

  async function readUsage() {
    try { return await a._request('session/usage', { sessionId: a.sessionId }, 20000); }
    catch (e) { return { error: String((e && e.message) || e) }; }
  }

  // 单次发送，不重发；停止/超时只走原生 stopTurn（session/stop RPC），不 kill 进程。
  if (cancelRequested) {
    out.dispatchState = 'cancelled';
    out.error_code = 'E_CANCELLED_BEFORE_SEND';
    throw new Error('E_CANCELLED_BEFORE_SEND');
  }
  out.dispatchState = 'unknown';
  observe(null, 'sending');
  const extractNativeError = (e) => {
    if (!e || typeof e !== 'object') return null;
    if (e.nativeError && typeof e.nativeError === 'object') return e.nativeError;
    if ('code' in e || 'data' in e || 'providerCode' in e || 'providerBusinessCode' in e) {
      const obj = {};
      for (const k of ['code', 'message', 'data', 'providerCode', 'providerBusinessCode']) {
        if (e[k] !== undefined) obj[k] = e[k];
      }
      if (Object.keys(obj).length) return obj;
    }
    return null;
  };
  const pending = a.sendTurn(cfg.prompt).then(
    (t) => ({ resolved: t }), (e) => ({
      rejected: String((e && e.message) || e), requestAccepted: e?.requestAccepted,
      nativeError: extractNativeError(e),
    }));
  let turn = await waitForTurn([pending, cancelSignal], TURN_TIMEOUT_MS);
  const cancelForwarded = turn === CANCEL;
  out.cancelForwarded = cancelForwarded;
  if (cancelForwarded) {
    observe(null, 'cancel_requested');
    try { out.nativeStop = await a.stopTurn(); }
    catch (error) { out.nativeStop = { stopped: false, error: redactSecrets(error?.stack || error) }; }
    turn = await waitForTurn([pending], NATIVE_STOP_GRACE_MS);
    if (turn === null) out.error_code = 'E_NATIVE_CANCEL_UNVERIFIED';
  } else if (turn === null) {
    // 局部等待预算耗尽（仅显式 turnTimeoutMs 时可能发生）：只报告本次观察未确认，
    // 不主动 stopTurn 取消原生任务；终态保持 unknown，
    // 已交付产物由 accept_order 独立核验，用户仍可继续查询同一 run。
    out.timedOut = true;
    out.error_code = out.error_code || 'E_LOCAL_WAIT_UNCONFIRMED';
  }
  const winner = turn || {};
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
  if (winner.requestAccepted === false) out.requestAccepted = false;
  out.rejected = winner.rejected || null;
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
  if (!cancelForwarded) out.usageAfter = await readUsage();
  out.cost_usd = 'unknown_not_exposed_by_app_server';
} catch (e) {
  out.accepted = false;
  const message = typeof e?.message === 'string' ? e.message : 'ZCode 原生请求失败';
  out.error = redactSecrets(message);
  const nativeError = extractNativeError(e);
  if (nativeError) out.nativeError = nativeError;
  const bizCode = String(nativeError?.providerBusinessCode ?? nativeError?.providerCode ?? nativeError?.code ?? '');
  if (out.dispatchState === 'not_sent') {
    if (bizCode === 'MODEL_NOT_FOUND' || bizCode === 'PROVIDER_NOT_FOUND'
        || /Provider Registry.*不存在.*(?:Model|Provider)/i.test(message)) {
      out.error_code = 'E_ACCOUNT_MODEL_UNAVAILABLE';
    } else if (bizCode === 'EFFORT_UNSUPPORTED'
        || /Reasoning (?:level is required|effort .* is not supported)/i.test(message)) {
      out.error_code = 'E_EFFORT_UNSUPPORTED';
    }
  }
}
out.elapsed_ms = Date.now() - t0;
observe(null, out.dispatchState || (out.accepted ? 'completed' : out.stoppedByStop ? 'cancelled' : 'unknown'));
if (a) {
  const child = a.child;
  if (a.isAlive()) {
    await new Promise((resolve) => {
      const done = () => {
        clearTimeout(deadline);
        child.off('exit', done);
        child.stdin.off('error', done);
        resolve();
      };
      const deadline = setTimeout(done, 4000);
      child.once('exit', done);
      child.stdin.once('error', done);
      child.stdin.end();
    });
  }
  out.teardown = { method: 'stdin end', alive: Boolean(a.isAlive()), pid: child?.pid ?? null };
}
console.log(JSON.stringify(out));
process.exit(out.accepted ? 0 : 1);
