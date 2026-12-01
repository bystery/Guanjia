import { observeQoder, qoderReceipt } from '../bridges/qoder_observer.mjs';
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'fs';
import { dirname, join } from 'path';

const PERMISSION_MODES = ['bypass_permissions', 'accept_edits'];

export function capturePartial(adapter, out) {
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

export function classifyTurnError(err, out) {
  const message = String((err && err.message) || err || '');
  if (err?.code === 'E_ACCOUNT_AUTH_REQUIRED') {
    out.error_code = err.code;
    out.dispatchState = 'not_sent';
  } else if (/has no model|set_model error/i.test(message)) {
    out.error_code = 'E_ACCOUNT_MODEL_UNAVAILABLE';
    out.dispatchState = 'not_sent';
  } else if (err?.status === 429 || err?.statusCode === 429 || err?.code === 429 || err?.code === '429') {
    out.error_code = 'E_RATE_LIMITED';
  }
}

function parseTurnArgs(argv) {
  if (argv.length === 1 && !argv[0].startsWith('--')) {
    return { order: JSON.parse(readFileSync(argv[0], 'utf-8')), configFile: true };
  }
  const parsed = {};
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--order') parsed.order = JSON.parse(argv[++i]);
    else if (argv[i] === '--receipt') parsed.receipt = argv[++i];
  }
  return parsed;
}

export async function runQoderTurn({
  route,
  AdapterClass,
  runtimeEnvVar,
  authFilename = null,
  nativeProfileOnly = false,
  standaloneCli = false,
}) {
  const args = parseTurnArgs(process.argv.slice(2));
  const order = args.order;
  const runDir = order.runDir || (order.rawLogPath ? dirname(order.rawLogPath) : process.cwd());
  mkdirSync(runDir, { recursive: true });
  const model = order.model || 'Auto';
  const t0 = Date.now();
  const permissionMode = order.permissionMode || 'bypass_permissions';
  const nodeExe = order.cliCommand?.[0] || process.execPath;
  const runtimePath = standaloneCli
    ? (order.cliCommand?.[0] || process.env[runtimeEnvVar])
    : (order.cliCommand?.[1] || process.env[runtimeEnvVar]);

  const missing = [];
  if (!PERMISSION_MODES.includes(permissionMode)) {
    return finishPreflightError({
      args, runDir, route, model, permissionMode, order, t0,
      pf: { ok: false, reason: `权限档非法：'${permissionMode}'`, code: 'E_PREFLIGHT_FAILED' },
    });
  }
  if (standaloneCli) {
    if (!runtimePath || !existsSync(runtimePath)) missing.push(runtimePath || runtimeEnvVar);
  } else {
    if (!existsSync(nodeExe)) missing.push(nodeExe);
    if (!runtimePath || !existsSync(runtimePath)) missing.push(runtimePath || runtimeEnvVar);
  }
  const installMissing = missing.length > 0 || (order.cwd && !existsSync(order.cwd));
  if (nativeProfileOnly || order.nativeProfile) {
    if (!order.nativeProfile || !order.nativeConfigDir || !existsSync(join(order.nativeConfigDir, '.auth', 'user'))) {
      missing.push(nativeProfileOnly ? 'isolated web-OAuth account profile' : 'native CLI account profile');
    }
  } else {
    const authDir = order.authDir ? String(order.authDir) : null;
    const auth = authDir && authFilename ? join(authDir, authFilename) : null;
    const localState = authDir ? join(authDir, 'Local State') : null;
    if (!auth || !localState) missing.push('isolated authDir');
    else {
      if (!existsSync(auth)) missing.push(auth);
      if (!existsSync(localState)) missing.push(localState);
    }
  }
  if (order.cwd && !existsSync(order.cwd)) missing.push('cwd: ' + order.cwd);

  if (missing.length > 0) {
    return finishPreflightError({
      args, runDir, route, model, permissionMode, order, t0,
      pf: {
        ok: false,
        reason: '缺少运行依赖或账号凭据',
        missing,
        code: installMissing ? 'E_PREFLIGHT_FAILED' : 'E_ACCOUNT_AUTH_REQUIRED',
      },
    });
  }

  const out = {
    route,
    at: new Date().toISOString(),
    model,
    permissionMode,
    cwd: order.cwd,
    dispatchState: 'not_sent',
    dialogHandling: [{ step: 'cli_no_product_dialog', note: 'CLI 路线无产品级弹窗，权限走 argv 注入' }],
  };
  if (standaloneCli) out.cliPath = runtimePath;

  let adapter = null;
  let exitCode = 1;
  try {
    const rawLogPath = order.rawLogPath || join(runDir, 'native-io.log');
    mkdirSync(dirname(rawLogPath), { recursive: true });
    adapter = new AdapterClass({
      cliPath: standaloneCli ? runtimePath : `${nodeExe}|${runtimePath}`,
      modelId: model,
      cwd: order.cwd,
      onEvent: observeQoder(order.nativeProgressPath),
      resumeSessionId: order.nativeSessionId || null,
      configDir: order.nativeConfigDir || null,
      nativeProfile: order.nativeProfile === true,
      authDir: order.authDir || null,
      desktopIdentityDigest: order.desktopIdentityDigest,
      permissionMode,
      effortLevel: order.effortLevel,
      contextWindow: order.contextWindow,
      rawLogPath,
      turnTimeoutMs: order.turnTimeoutMs ?? null,
    });
    out.start = await adapter.start();
    out.sessionId = adapter._sessionId || null;
    out.dispatchState = 'unknown';
    const turn = await adapter.sendTurn(order.prompt);
    out.native_session_id = adapter._sessionId || out.sessionId || null;
    if (standaloneCli) {
      out.nativeSessionId = out.native_session_id;
      out.sessionIdObserved = out.sessionId;
      out.sessionIdObservedAfter = adapter._sessionId || null;
    }
    out.reply = turn.reply || '';
    Object.assign(out, qoderReceipt(adapter));
    out.turn = { isError: turn.isError, usage: turn.usage, replyFull: turn.reply };
    out.usage = standaloneCli
      ? (turn.usage || null)
      : {
          cost_usd: 'teams_included_quota_credits（非现金）',
          credits: turn.usage && turn.usage.credits !== undefined ? turn.usage.credits : 'unknown',
          tokens: 'result.usage 恒 0（产品限制）',
        };
    out.diagnostics = adapter.getDiagnostics();
    out.diag = out.diagnostics;
    out.ok = standaloneCli ? (turn.accepted === true && !turn.isError) : (!turn.isError && !!(turn.reply || '').trim());
    out.accepted = out.ok;
    if (out.accepted) out.dispatchState = 'completed';
    if (!out.ok) out.error = 'E_TURN_FAILED_OR_EMPTY';
    out.status = out.ok ? 'PASS' : 'FAILED';
    exitCode = out.ok ? 0 : 1;
  } catch (err) {
    out.status = 'FAILED';
    out.error = String((err && err.stack) || (err && err.message) || err).replace(/eyJ[A-Za-z0-9_.=-]+/g, '[redacted]');
    classifyTurnError(err, out);
    if (adapter) {
      try {
        out.diagnostics = adapter.getDiagnostics();
        out.diag = out.diagnostics;
      } catch {}
    }
    out.ok = false;
    out.accepted = false;
    if (adapter) {
      try { out.stop = await adapter.stopTurn(); } catch (stopErr) { out.stopError = String((stopErr && stopErr.message) || stopErr); }
    }
    capturePartial(adapter, out);
  } finally {
    if (adapter) {
      try { out.stop = out.stop || await adapter.stopTurn(); } catch (stopErr) { out.stopError = String((stopErr && stopErr.message) || stopErr); }
    }
    capturePartial(adapter, out);
    if (adapter) Object.assign(out, qoderReceipt(adapter));
    out.elapsed_ms = Date.now() - t0;
    out.totalElapsedMs = out.elapsed_ms;
    if (!args.configFile) writeFileSync(args.receipt || join(runDir, 'receipt.json'), JSON.stringify(out, null, 2));
  }
  console.log(JSON.stringify(args.configFile ? out : { ok: out.ok, accepted: out.accepted, status: out.status, error: out.error || null }));
  process.exit(exitCode);
}

function finishPreflightError({ args, runDir, route, model, permissionMode, order, t0, pf }) {
  const out = {
    route,
    at: new Date().toISOString(),
    model,
    permissionMode,
    cwd: order.cwd,
    dispatchState: 'not_sent',
    status: 'FAILED',
    ok: false,
    accepted: false,
    error: 'E_PREFLIGHT_FAILED',
    error_code: pf.code || 'E_PREFLIGHT_FAILED',
    preflight: pf,
    note: '权限预检未过，已拒发（未启动任何 CLI 进程）；原因与缺失项见 preflight 字段',
    totalElapsedMs: Date.now() - t0,
  };
  if (!args.configFile) writeFileSync(args.receipt || join(runDir, 'receipt.json'), JSON.stringify(out, null, 2));
  console.log(JSON.stringify(args.configFile ? out : { ok: false, accepted: false, status: 'FAILED', error: 'E_PREFLIGHT_FAILED' }));
  process.exit(1);
}
