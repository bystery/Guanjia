import { redactSecrets } from '../bridges/native_turn_files.mjs';
import { authorizeProfile } from '../bridges/qoder_native_auth.mjs';
import { QoderSDKCore } from '../bridges/qoder_sdk_core.mjs';
import { observeQoder, qoderReceipt } from '../bridges/qoder_observer.mjs';
import { existsSync, mkdirSync, readFileSync } from 'fs';
import { createInterface } from 'node:readline';
import { dirname, join } from 'path';

const PERMISSION_MODES = ['bypass_permissions', 'accept_edits'];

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

function classifyTurnError(err, out) {
  if (['E_ACCOUNT_AUTH_REQUIRED', 'E_ACCOUNT_MODEL_UNAVAILABLE', 'E_MANAGED_ACCOUNT_CHANGED',
       'E_BACKEND_UNAVAILABLE', 'E_QODER_CREDENTIAL_CODEC',
       'E_BACKEND_TRANSIENT'].includes(err?.code)) {
    out.error_code = err.code;
    if (err.beforeSend === true) out.dispatchState = 'not_sent';
  } else if (err?.status === 429 || err?.statusCode === 429 || err?.code === 429 || err?.code === '429') {
    out.error_code = 'E_RATE_LIMITED';
  }
}

async function runQoderTurn(order) {
  const route = order.product;
  const standaloneCli = route === 'qoderwork_cn';
  const runDir = order.runDir;
  mkdirSync(runDir, { recursive: true });
  const model = order.model;
  const t0 = Date.now();
  const permissionMode = order.permissionMode;
  const command = order.cliCommand;
  const runtimePath = command.at(-1);

  const missing = [];
  if (!PERMISSION_MODES.includes(permissionMode)) {
    return finishPreflightError({
      route, model, permissionMode, order, t0,
      pf: { ok: false, reason: `权限档非法：'${permissionMode}'`, code: 'E_PREFLIGHT_FAILED' },
    });
  }
  for (const part of command) {
    if (!existsSync(part)) missing.push(part);
  }
  if (!existsSync(order.cwd)) missing.push('cwd: ' + order.cwd);
  const installMissing = missing.length > 0;
  if (!order.nativeConfigDir || !existsSync(join(order.nativeConfigDir, '.auth', 'user'))) {
    missing.push('isolated Qoder OAuth profile');
  }

  if (missing.length > 0) {
    return finishPreflightError({
      route, model, permissionMode, order, t0,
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
  let cancelRequested = false;
  const control = createInterface({ input: process.stdin, crlfDelay: Infinity });
  control.on('line', line => {
    if (line === 'cancel') {
      cancelRequested = true;
      if (adapter) void adapter.stopTurn().catch(() => {});
    }
  });
  try {
    authorizeProfile(order);
    const rawLogPath = order.rawLogPath || join(runDir, 'native-io.log');
    mkdirSync(dirname(rawLogPath), { recursive: true });
    adapter = new QoderSDKCore({
      product: route, command,
      modelId: model,
      cwd: order.cwd,
      onEvent: observeQoder(order.nativeProgressPath),
      resumeSessionId: order.nativeSessionId || null,
      configDir: order.nativeConfigDir || null,
      permissionMode,
      effortLevel: order.effortLevel,
      contextWindow: order.contextWindow,
      rawLogPath,
      turnTimeoutMs: order.turnTimeoutMs ?? null,
    });
    if (cancelRequested) {
      out.dispatchState = 'cancelled';
      out.error_code = 'E_CANCELLED_BEFORE_SEND';
      out.error = '任务在发送前已取消';
      out.ok = false;
      out.accepted = false;
      out.status = 'FAILED';
      exitCode = 1;
    } else {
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
      if (turn.usage != null) out.usage = turn.usage;
      out.ok = !out.error_code && !turn.isError && turn.accepted === true;
      out.accepted = out.ok;
      if (out.accepted) out.dispatchState = 'completed';
      if (!out.ok && !out.error) out.error = '原生结果未确认成功';
      out.status = out.ok ? 'PASS' : 'FAILED';
      exitCode = out.ok ? 0 : 1;
    }
  } catch (err) {
    out.status = 'FAILED';
    const errorDetail = err?.stack || err?.message || String(err);
    const cause = err?.cause;
    out.error = redactSecrets(cause ? [errorDetail, 'Caused by: ' + (cause.stack || cause)].join('\n') : errorDetail);
    if (cancelRequested) {
      out.dispatchState = 'cancelled';
      out.error_code = 'E_CANCELLED';
    } else {
      classifyTurnError(err, out);
    }
    out.ok = false;
    out.accepted = false;
  } finally {
    control.close();
    if (adapter) {
      try {
        out.diagnostics = adapter.getDiagnostics();
        out.diag = out.diagnostics;
      } catch (error) {
        out.diagnosticsError = redactSecrets(error?.stack || error);
      }
      try { out.stop = await adapter.stopTurn(); }
      catch (error) { out.stopError = redactSecrets(error?.stack || error); }
    }
    capturePartial(adapter, out);
    if (adapter) Object.assign(out, qoderReceipt(adapter));
    out.elapsed_ms = Date.now() - t0;
    out.totalElapsedMs = out.elapsed_ms;
  }
  console.log(JSON.stringify(out));
  process.exit(exitCode);
}

function finishPreflightError({ route, model, permissionMode, order, t0, pf }) {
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
  console.log(JSON.stringify(out));
  process.exit(1);
}

if (process.argv.length !== 3) throw new Error('Usage: qoder_turn.mjs <order.json>');
await runQoderTurn(JSON.parse(readFileSync(process.argv[2], 'utf8')));
