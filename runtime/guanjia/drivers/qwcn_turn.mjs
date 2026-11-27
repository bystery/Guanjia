import { observeQoder, qoderReceipt } from '../vendor/qoder_observer.mjs';
// qwcn_turn.mjs — QW CN CLI 单轮驱动（薄封装，零协议重造）。
// 权限档：permissionMode='bypass_permissions' 仅作用于本驱动自 spawn 的 owned 隔离
// CLI 子进程（非用户实例）；预检 fail-closed，拒发即 E_PREFLIGHT_FAILED，不静默继续。
// 适配器原文复用 vendor/qoder_sdk_workcn.mjs（qoderclicn.exe SDK NDJSON 协议 +
// auth-v2.dat DPAPI 只读解密，原文未改；实际以运行时探针为准）。
// 约束：--model 必须显式给（Auto 被额度门拒，error_code 118）；bypass_permissions=完全访问。
// 用法：node qwcn_turn.mjs <cfg.json>；cfg = {cwd,prompt,model,rawLogPath,turnTimeoutMs}
// 输出：stdout 一行 JSON 汇总。发送一次，不重发；收尾 stopTurn 只作用于本驱动自己
// spawn 的 CLI 子进程，不触碰任何共享/用户进程。
import { QoderSDKAdapter } from '../vendor/qoder_sdk_workcn.mjs';
import { readFileSync, mkdirSync, existsSync } from 'fs';
import { dirname, join } from 'path';

// 额度拒绝只读取原生 result.error_code，由共享 qoder_observer 归一。

// 停止/异常退出时适配器已累计的流式文本：没有终态正文就回填 reply，
// 确保 stdout 汇总仍带出过程中产出，不回执空回复。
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

const cfg = JSON.parse(readFileSync(process.argv[2], 'utf-8'));
const t0 = Date.now();

// ── 权限预检（fail-closed：拒发即结构化错误，不静默继续）──
const PERMISSION_MODE = cfg.permissionMode || 'bypass_permissions'; // 完全访问（owned 隔离实例，非用户实例）
const PERMISSION_MODE_ALLOWED = ['bypass_permissions', 'accept_edits'];
const CLI_PATH = cfg.cliCommand?.[0] || process.env.GUANJIA_QW_CLI;
function preflight() {
  if (!PERMISSION_MODE_ALLOWED.includes(PERMISSION_MODE)) {
    return { ok: false, reason: `权限档非法：'${PERMISSION_MODE}' 不在允许集 ${JSON.stringify(PERMISSION_MODE_ALLOWED)}` };
  }
  const missing = [];
  if (!CLI_PATH || !existsSync(CLI_PATH)) missing.push(CLI_PATH || 'GUANJIA_QW_CLI');
  const authDir = (cfg && cfg.authDir) ? String(cfg.authDir) : null;
  const auth = authDir ? join(authDir, 'auth-v2.dat') : null;
  const localState = authDir ? join(authDir, 'Local State') : null;
  const installMissing = missing.length > 0 || (cfg.cwd && !existsSync(cfg.cwd));
  if (cfg.nativeProfile) {
    if (!cfg.nativeConfigDir || !existsSync(join(cfg.nativeConfigDir, '.auth', 'user'))) {
      missing.push('native CLI account profile');
    }
  } else {
    if (!auth || !localState) missing.push('isolated authDir');
    else {
      if (!existsSync(auth)) missing.push(auth);
      if (!existsSync(localState)) missing.push(localState);
    }
  }
  if (cfg.cwd && !existsSync(cfg.cwd)) missing.push('cwd: ' + cfg.cwd);
  if (missing.length > 0) return { ok: false, reason: '缺少运行依赖或账号凭据', missing,
    code: installMissing ? 'E_PREFLIGHT_FAILED' : 'E_ACCOUNT_AUTH_REQUIRED' };
  return { ok: true };
}
const pf = preflight();

const out = { route: 'qoderwork_cn_cli', model: cfg.model, cliPath: CLI_PATH, cliVersion: '1.1.26',
  permissionMode: PERMISSION_MODE, dispatchState: 'not_sent' };
if (!pf.ok) {
  out.accepted = false;
  out.error = 'E_PREFLIGHT_FAILED';
  out.error_code = pf.code || out.error;
  out.preflight = pf;
  out.note = '权限预检未过，已拒发（未启动任何 CLI 进程）；原因与缺失项见 preflight 字段';
  console.log(JSON.stringify(out));
  process.exit(1);
}
let adapter = null;
try {
  mkdirSync(dirname(cfg.rawLogPath), { recursive: true });
  adapter = new QoderSDKAdapter({
    cliPath: CLI_PATH,
    modelId: cfg.model,
    cwd: cfg.cwd,
    onEvent: observeQoder(cfg.nativeProgressPath),
    resumeSessionId: cfg.nativeSessionId || null,
    configDir: cfg.nativeConfigDir || null,
    nativeProfile: cfg.nativeProfile === true,
    authDir: cfg.authDir || null, // 账号池凭据目录副本（缺省产品默认）
    desktopIdentityDigest: cfg.desktopIdentityDigest,
    permissionMode: PERMISSION_MODE, // 完全访问
    effortLevel: cfg.effortLevel,
    contextWindow: cfg.contextWindow,
    rawLogPath: cfg.rawLogPath,
    // null=完成驱动：vendor SDK 等原生 result 事件，无任务级截止，不注入固定预算。
    turnTimeoutMs: cfg.turnTimeoutMs ?? null,
  });
  out.start = await adapter.start();
  out.sessionIdObserved = adapter._sessionId || null;
  out.dispatchState = 'unknown';
  const turn = await adapter.sendTurn(cfg.prompt); // 单次发送；不重发
  out.accepted = turn.accepted === true && !turn.isError;
  if (out.accepted) out.dispatchState = 'completed';
  out.reply = turn.reply || '';
  Object.assign(out, qoderReceipt(adapter));
  out.usage = turn.usage || null;
  out.nativeSessionId = adapter._sessionId || null;
  out.native_session_id = adapter._sessionId || null;
  out.sessionIdObservedAfter = adapter._sessionId || null;
  out.diag = adapter.getDiagnostics();
} catch (e) {
  out.accepted = false;
  out.error = String((e && e.message) || e).replace(/eyJ[A-Za-z0-9_.=-]+/g, '[redacted]');
  if (out.dispatchState === 'not_sent' && e?.code === 'E_ACCOUNT_AUTH_REQUIRED') out.error_code = e.code;
  if (adapter) { try { out.diag = adapter.getDiagnostics(); } catch {} }
}
out.elapsed_ms = Date.now() - t0;
if (adapter) Object.assign(out, qoderReceipt(adapter));
if (adapter) {
  try { out.stop = await adapter.stopTurn(); } catch (e) { out.stopError = String((e && e.message) || e); }
}
capturePartial(adapter, out);
console.log(JSON.stringify(out));
process.exit(out.accepted ? 0 : 1);
