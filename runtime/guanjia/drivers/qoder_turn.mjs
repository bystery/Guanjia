import { observeQoder, qoderReceipt } from '../bridges/qoder_observer.mjs';
// qoder_turn.mjs — international Qoder CLI 路线驱动（butler 入口注册表调用）。
// 权限档：permissionMode='bypass_permissions' 仅作用于本驱动自 spawn 的 owned 隔离
// CLI 子进程（非用户实例）；预检 fail-closed，拒发即 E_PREFLIGHT_FAILED，不静默继续。
// 适配器原文复用 bridges/qoder_sdk_qoder.mjs（实际以运行时探针为准；单轮 sendTurn；
// usage tokens 恒 0，产品限制）。权限走 SDK argv 注入，CLI 无产品级弹窗。
// 用法：node qoder_turn.mjs --order '<json>' --receipt <path>
//   order: { cwd, prompt, model?, turnTimeoutMs? }
import { QoderSDKAdapter } from '../bridges/qoder_sdk_qoder.mjs';
import { readFileSync, writeFileSync, mkdirSync, existsSync } from 'fs';
import { join } from 'path';

// 额度拒绝只读取原生 result.error_code，由共享 qoder_observer 归一。

// 停止/异常退出时适配器已累计的流式文本：没有终态正文就回填 reply，
// 确保 configFile 模式的 stdout 仍带出过程中产出，不回执空回复。
function capturePartial(adapter, out) {
  if (!adapter || typeof adapter.getPartialReply !== 'function') return;
  const partial = adapter.getPartialReply() || '';
  if (typeof partial !== 'string' || !partial) return;
  if (!out.reply || out.accepted !== true) {
    out.partialReply = true;
    out.replyComplete = false;
    out.replySource = 'stream';
    out.streamChars = partial.length;
    if (!out.reply) out.reply = partial;
  }
}

const args = (() => {
  const a = process.argv.slice(2);
  if (a.length === 1 && !a[0].startsWith('--')) {
    return { order: JSON.parse(readFileSync(a[0], 'utf-8')), configFile: true };
  }
  const o = {};
  for (let i = 0; i < a.length; i++) {
    if (a[i] === '--order') o.order = JSON.parse(a[++i]);
    else if (a[i] === '--receipt') o.receipt = a[++i];
  }
  return o;
})();

const order = args.order;
const runDir = order.runDir || process.cwd();
mkdirSync(runDir, { recursive: true });
const model = order.model || 'Auto';
const t0 = Date.now();

// ── 权限预检（fail-closed：拒发即结构化错误，不静默继续）──
const PERMISSION_MODE = order.permissionMode || 'bypass_permissions'; // owned 隔离实例既定配方（SDK argv 注入）
const PERMISSION_MODE_ALLOWED = ['bypass_permissions', 'accept_edits'];
const NODE_EXE = order.cliCommand?.[0] || process.execPath;
const RUNTIME_MJS = order.cliCommand?.[1] || process.env.GUANJIA_Q_RUNTIME;
function preflight() {
  if (!PERMISSION_MODE_ALLOWED.includes(PERMISSION_MODE)) {
    return { ok: false, reason: `权限档非法：'${PERMISSION_MODE}' 不在允许集 ${JSON.stringify(PERMISSION_MODE_ALLOWED)}` };
  }
  const missing = [];
  if (!existsSync(NODE_EXE)) missing.push(NODE_EXE);
  if (!RUNTIME_MJS || !existsSync(RUNTIME_MJS)) missing.push(RUNTIME_MJS || 'GUANJIA_Q_RUNTIME');
  const installMissing = missing.length > 0 || (order.cwd && !existsSync(order.cwd));
  // 国际版仅网页 OAuth(qoder.com) 隔离登录：凭据只认 nativeProfile 隔离目录，
  // 桌面快照通道已剥离，无回退分支。
  if (!order.nativeProfile || !order.nativeConfigDir
      || !existsSync(join(order.nativeConfigDir, '.auth', 'user'))) {
    missing.push('isolated web-OAuth account profile');
  }
  if (order.cwd && !existsSync(order.cwd)) missing.push('cwd: ' + order.cwd);
  if (missing.length > 0) return { ok: false, reason: '缺少运行依赖或账号凭据', missing,
    code: installMissing ? 'E_PREFLIGHT_FAILED' : 'E_ACCOUNT_AUTH_REQUIRED' };
  return { ok: true };
}
const pf = preflight();

const out = {
  route: 'qoder', at: new Date().toISOString(),
  cliVersion: '1.1.79-hotfix.18', sdkVersionEnv: '1.1.79',
  model, permissionMode: PERMISSION_MODE, cwd: order.cwd, dispatchState: 'not_sent',
  dialogHandling: [{ step: 'cli_no_product_dialog',
    note: 'CLI 路线无产品级弹窗，权限走 bypass_permissions argv 注入' }],
};
let adapter = null;
let exitCode = 1;
if (!pf.ok) {
  out.status = 'FAILED';
  out.ok = false; out.accepted = false;
  out.error = 'E_PREFLIGHT_FAILED';
  out.error_code = pf.code || out.error;
  out.preflight = pf;
  out.note = '权限预检未过，已拒发（未启动任何 CLI 进程）；原因与缺失项见 preflight 字段';
  out.totalElapsedMs = Date.now() - t0;
  if (!args.configFile) writeFileSync(args.receipt || join(runDir, 'receipt.json'), JSON.stringify(out, null, 2));
  console.log(JSON.stringify(args.configFile ? out : { ok: false, accepted: false, status: 'FAILED', error: 'E_PREFLIGHT_FAILED' }));
  process.exit(1);
}
try {
  adapter = new QoderSDKAdapter({
    cliPath: `${NODE_EXE}|${RUNTIME_MJS}`,
    modelId: model,
    cwd: order.cwd,
    onEvent: observeQoder(order.nativeProgressPath),
    resumeSessionId: order.nativeSessionId || null,
    configDir: order.nativeConfigDir || null,
    nativeProfile: order.nativeProfile === true,
    authDir: order.authDir || null,
    permissionMode: PERMISSION_MODE,
    effortLevel: order.effortLevel,
    contextWindow: order.contextWindow,
    rawLogPath: order.rawLogPath || join(runDir, 'native-io.log'),
    // null=完成驱动：协议桥 等原生 result 事件，无任务级截止，不注入固定预算。
    turnTimeoutMs: order.turnTimeoutMs ?? null,
  });
  out.start = await adapter.start();
  out.sessionId = adapter._sessionId;
  out.dispatchState = 'unknown';
  const turn = await adapter.sendTurn(order.prompt);
  out.native_session_id = adapter._sessionId || out.sessionId || null;
  out.reply = turn.reply || '';
  Object.assign(out, qoderReceipt(adapter));
  out.turn = { isError: turn.isError, usage: turn.usage, replyFull: turn.reply };
  out.usage = { cost_usd: 'teams_included_quota_credits（非现金）',
                credits: turn.usage && turn.usage.credits !== undefined ? turn.usage.credits : 'unknown',
                tokens: 'result.usage 恒 0（产品限制）' };
  out.diagnostics = adapter.getDiagnostics();
  out.ok = !turn.isError && !!(turn.reply || '').trim();
  out.accepted = out.ok;
  if (out.accepted) out.dispatchState = 'completed';
  if (!out.ok) out.error = 'E_TURN_FAILED_OR_EMPTY';
  out.status = out.ok ? 'PASS' : 'FAILED';
  exitCode = out.ok ? 0 : 1;
} catch (e) {
  const message = String(e && e.message || e || '');
  out.status = 'FAILED';
  out.error = String(e && e.stack || e).replace(/eyJ[A-Za-z0-9_.=-]+/g, '[redacted]');
  if (e?.code === 'E_ACCOUNT_AUTH_REQUIRED') {
    out.error_code = e.code;
    out.dispatchState = 'not_sent';
  } else if (/has no model|set_model error/i.test(message)) {
    // sendTurn 的目录对齐/切模在发送前失败（SDK core 抛错）：映射为模型不可用，
    // 交上层内层切模型/外层换号，绝不落成 task_failed 直接终止。
    out.error_code = 'E_ACCOUNT_MODEL_UNAVAILABLE';
    out.dispatchState = 'not_sent';
  } else if (e?.status === 429 || e?.statusCode === 429
      || e?.code === 429 || e?.code === '429') {
    out.error_code = 'E_RATE_LIMITED';
  }
  if (adapter) out.diagnostics = adapter.getDiagnostics();
  out.ok = false; out.accepted = false;
  if (adapter) { try { out.stop = await adapter.stopTurn(); } catch {} }
  capturePartial(adapter, out);
} finally {
  if (adapter) { try { out.stop = await adapter.stopTurn(); } catch {} }
  capturePartial(adapter, out);
  if (adapter) Object.assign(out, qoderReceipt(adapter));
  out.totalElapsedMs = Date.now() - t0;
  if (!args.configFile) writeFileSync(args.receipt || join(runDir, 'receipt.json'), JSON.stringify(out, null, 2));
}
console.log(JSON.stringify(args.configFile ? out : { ok: out.ok, accepted: out.accepted, status: out.status, error: out.error || null }));
process.exit(exitCode);
