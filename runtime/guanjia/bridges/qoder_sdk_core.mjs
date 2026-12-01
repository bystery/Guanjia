// qoder_sdk_core.mjs — Qoder SDK NDJSON control-protocol execution core (single copy).
//
// Shared by the product adapters qoder_sdk_qodercn.mjs / qoder_sdk_workcn.mjs /
// qoder_sdk_qoder.mjs. Product differences (CLI launch shape, credential store,
// SDK version env, openapi base, language) live in the adapters via a small
// profile + two spawn seams; execution/session/protocol logic is maintained
// ONLY here.
//
// SDK mode (NOT -p, NOT --serve):
//   spawn <CLI> --print --output-format stream-json --input-format stream-json
//   with QODER_AGENT_SDK_ENTRYPOINT=sdk-ts + QODER_SDK_AUTH_PAYLOAD_FILE
//
// Protocol: NDJSON over stdin/stdout
//   Host → CLI: {"type":"control_request","request_id":"...","request":{"subtype":"initialize"}}
//   CLI → Host: {"type":"control_response","response":{"subtype":"success","request_id":"..."}}
//   CLI → Host: {"type":"control_request","request":{"subtype":"fetch_job_token",...}} (reverse callback)
//   Host → CLI: {"type":"control_response","response":{"subtype":"success","request_id":"...","response":{"token":"<dt-...>"}}}
//   Host → CLI: {"type":"user","message":{"role":"user","content":[{"type":"text","text":"<prompt>"}]}}
//   CLI → Host: {"type":"assistant","message":{...}} then {"type":"result",...}
//
// Design constraints (do not regress):
//   - NO task-level deadline. The turn promise settles ONLY on (a) native `result`,
//     (b) explicit stopTurn(), (c) explicit kill(), (d) child exit. Long silence
//     only marks _state='unresponsive' so the daemon can observe "alive but not
//     producing" — never an auto-kill, never a reject.
//   - control_response MUST be matched by request_id against the outstanding
//     control_request before resolving anything; unrelated responses are ignored.
//   - NO heuristic "no-task reply → re-send": side-effecting work (file edits,
//     Bash) already done on the first turn would be replayed. Retry is explicit.
//   - stopTurn() rejects the local pending promise AND kills the child process
//     tree (a live CLI could keep mutating files after a local-only "stop"),
//     returning pid_gone/writes_stopped evidence.
//   - QODER_AGENT_SDK_ENTRYPOINT is the ONLY SDK mode switch (not --bare, not the
//     payload file alone). DO NOT add --bare (rejects user messages:
//     bare_session_control_only).
//   - Payload file {"type":"jobToken","jobTokenProvider":"host","hostTokenCallback":true}
//     is deleted by the CLI after read → write a fresh one per start().
//   - fetch_job_token may arrive multiple times (reason=initial/expiring/unauthorized).
//   - Multi-turn: wait by result SEQUENCE NUMBER, not lastResult (stale prior turn).
//   - No incremental streaming — a whole turn arrives as one assistant block.
//   - result.usage tokens are always 0; only context_usage_ratio is meaningful.
//   - --model must be passed explicitly (default model may be rate-limited on Free).
//   - sendTurn waits for system/init (~10-18s after the handshake, dominated by the
//     session-init hook sequence); a user message sent earlier can be treated as
//     "system context" and answered with "I don't see a task". 25s ceiling covers
//     the observed delay; after it, send anyway (late is better than never).
//
// Auth: the adapter profile names the credential store; decryption lives in
// qoder_auth.mjs (Electron safeStorage v10: DPAPI + AES-256-GCM). Expired device
// tokens refresh via Qoder openapi (native fetch — no shell, no temp file).
//

import { spawn } from 'child_process';
import { existsSync, writeFileSync, rmSync, appendFileSync } from 'fs';
import { join } from 'path';
import { tmpdir } from 'os';
import { isExpired, qoderIdentity, readQoderAuth } from './qoder_auth.mjs';
import { StringDecoder } from 'string_decoder';

// A model *name* is not a price tag. Qoder's per-account catalog
// (catalog-v6) is encrypted, so no multiplier is readable locally and this constant is
// an unverified fallback only — the free-first gate must resolve the model before the
// adapter will run (worker_daemon throws E_MODEL_NOT_RESOLVED otherwise).
const DEFAULT_MODEL = 'qfmodel'; // UNVERIFIED price class: unknown

// Refresh expired device token via Qoder openapi (native fetch: refresh_token
// never lands in a temp file or shell command line). apiBase comes from the
// product adapter profile; absence keeps the historical CN default so existing
// profiles behave byte-identically.
const DEFAULT_API_BASE = 'https://openapi.qoder.com.cn';

async function refreshQoderToken(refreshToken, apiBase) {
  let text;
  try {
    const resp = await fetch(`${apiBase || DEFAULT_API_BASE}/api/v1/deviceToken/refresh`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ refresh_token: refreshToken }),
      signal: AbortSignal.timeout(15000),
    });
    text = await resp.text();
  } catch (err) {
    throw new Error(`Qoder token refresh failed: ${err?.cause?.code || err?.message || err}`);
  }
  let json = null;
  try { json = JSON.parse(text); } catch {}
  if (!json?.device_token) throw new Error(`Qoder token refresh failed: ${text.slice(0, 200)}`);
  return {
    token: json.device_token,
    refreshToken: json.refresh_token,
    expiresAt: json.expires_at,
  };
}

export class QoderSDKCore {
  // profile: { defaultCli, authProfile, identityLabel, sdkVersion, apiBase,
  // language } — supplied by the product adapter; everything else below is
  // product-independent. apiBase: openapi origin for deviceToken refresh
  // (default CN); language: QODER_AGENT_SDK_LANGUAGE value (default zh-CN).
  constructor(config, profile) {
    this._profile = profile;
    this.cliPath = config.cliPath || profile.defaultCli;
    this.modelId = config.modelId || DEFAULT_MODEL;
    // spawn 期模型：profile 可指定安全默认（如 intl 的 Auto）。CLI 启动校验在
    // 目录同步完成前执行，app 专属槽位（免费模型等）此时不可见，直接 --model
    // 会被 "Invalid model" 硬拒；先以商业默认过校验，sendTurn 前再 set_model
    // 切到目标模型（与 GUI 桌面端切模同一控制通道）。未指定 safeSpawnModel 的
    // 产品维持旧行为：目标模型直接进 --model。
    this._spawnModelId = profile.safeSpawnModel || this.modelId;
    this.resumeSessionId = config.resumeSessionId || null;
    this.mcpConfig = config.mcpConfig || null;
    this.configDir = config.configDir || null;
    this.nativeInit = null;
    this.nativeResult = null;
    this.onEvent = config.onEvent;
    this.hasToolUse = false;
    this.hasGeneratedOutput = false;
    this.effortLevel = config.effortLevel || null; // null = product default; CLI flag --reasoning-effort <level>
    this.contextWindow = config.contextWindow || null;
    // bypassPermissions is the *full-access* value, not a permanent
    // constant. A restricted request must reach the CLI flag instead of being quietly
    // upgraded to "skip everything".
    this.permissionAccess = config.permissionAccess
      || (config.permissionProfile && config.permissionProfile.access) || 'full';
    this.permissionProfile = config.permissionProfile || null;
    this.permissionMode = config.permissionMode
      || (this.permissionProfile && this.permissionProfile.permissionMode)
      || (this.permissionAccess === 'restricted' ? 'default' : 'bypass_permissions'); // CLI --help choices
    this.cwd = config.cwd;
    this.rawLogPath = config.rawLogPath || null;
    this.turnIds = [];
    this.currentTurnId = null;
    this._alive = false;
    this._child = null;
    this._sessionId = null;
    this._resultSeq = 0; // wait by result sequence, not lastResult (stale prior turn)
    this._pendingResolve = null;
    this._pendingReject = null;
    this._lineBuffer = '';
    this._decoder = new StringDecoder('utf-8'); // UTF-8 safe chunk processing (multi-byte split across chunks)
    this._payloadFile = null;
    this._nativeProfile = config.nativeProfile === true;
    this._authDir = config.authDir || null;
    this._desktopIdentityDigest = config.desktopIdentityDigest || null;
    this._tokenData = null;
    this._initReceived = false; // system/init arrival — sendTurn waits for this
    this._currentAssistantText = '';
    // Last turn's streamed assistant text, kept across clear/stop/kill so a turn
    // that never produced a result can still hand back what the model wrote.
    this.lastAssistantText = '';

    // Per-request-id pending control map: a control_response resolves ONLY the
    // control_request with the matching request_id, never an unrelated pending.
    this._pendingControlResolve = new Map();

    // Monitoring-only state: 'idle' | 'running' | 'unresponsive' | 'stopping' | 'exited'.
    this._state = 'idle';
    this._lastMsgAt = null;
    // One-shot stop semantics: a fresh child per start(), kept alive across turns
    // within one session; killing the child ends writes immediately.
    this._isLongConnection = false;
  }

  isAlive() {
    return this._alive && this._child && !this._child.killed;
  }

  // ── Product seams (defaults = plain CLI executable; Qoder CN overrides) ──

  _checkCliExists() {
    if (!existsSync(this.cliPath)) {
      throw new Error(`Qoder CLI not found at ${this.cliPath}`);
    }
  }

  _spawnCli(sdkArgs, options) {
    return spawn(this.cliPath, sdkArgs, options);
  }

  _readAuthToken() {
    return readQoderAuth(this._profile.authProfile, this._authDir);
  }

  _refreshDeviceToken(refreshToken) {
    return refreshQoderToken(refreshToken, this._profile.apiBase);
  }

  async start() {
    this._checkCliExists();

    if (!this._nativeProfile) {
      // Decrypt auth token（账号池：config.authDir 指定凭据目录副本）
      this._tokenData = this._readAuthToken();
      if (this._desktopIdentityDigest && (qoderIdentity(this._tokenData) !== this._desktopIdentityDigest || isExpired(this._tokenData))) {
        throw Object.assign(new Error(`${this._profile.identityLabel} 桌面快照身份无法确认或凭据已过期`), {code: 'E_ACCOUNT_AUTH_REQUIRED'});
      }
      if (!this._tokenData?.token) {
        throw new Error('Failed to decrypt Qoder auth token from auth-v2.dat');
      }

      // Check token expiry — auto-refresh if expired
      if (this._tokenData.expiresAt) {
        const exp = new Date(this._tokenData.expiresAt).getTime();
        if (!this._desktopIdentityDigest && exp < Date.now()) {
          // Token expired — refresh via openapi
          this._tokenData = await this._refreshDeviceToken(this._tokenData.refreshToken);
          if (!this._tokenData?.token) {
            throw new Error('Qoder token expired and refresh failed');
          }
        }
      }

      // Fresh payload file per start — the CLI deletes it after read.
      this._payloadFile = join(tmpdir(), `qoder-payload-${Date.now()}-${Math.random().toString(36).slice(2, 8)}.json`);
      writeFileSync(this._payloadFile, JSON.stringify({ type: 'jobToken', jobTokenProvider: 'host', hostTokenCallback: true }));
    }
    const env = {...process.env};
    if (this._nativeProfile || this._desktopIdentityDigest) {
      const overrides = new Set(["QODERCN_PERSONAL_ACCESS_TOKEN", "QODER_PERSONAL_ACCESS_TOKEN",
        "QODER_SDK_AUTH_PAYLOAD_FILE", "QODER_AGENT_SDK_ENTRYPOINT"]);
      for (const name of Object.keys(env)) {
        if (overrides.has(name.toUpperCase())) delete env[name];
      }
    }

    // Don't block all tools — the worker needs Read/Write/Bash for real tasks.
    const spawnArgs = [
      '--print',
      '--output-format', 'stream-json',
      '--input-format', 'stream-json',
      '--permission-mode', this.permissionMode,
      '--model', this._spawnModelId,
    ];
    if (this.resumeSessionId) spawnArgs.push('--resume', this.resumeSessionId);
    if (this.mcpConfig) spawnArgs.push('--strict-mcp-config', '--mcp-config', this.mcpConfig);
    if (this.effortLevel) {
      spawnArgs.push('--reasoning-effort', this.effortLevel);
    }
    if (this.contextWindow) spawnArgs.push('--context-window', String(this.contextWindow));
    const child = this._spawnCli(spawnArgs, {
      windowsHide: true,
      cwd: this.cwd,
      env: {
        ...env,
        ...(this.configDir ? {QODERCN_CONFIG_DIR: this.configDir, QODER_CONFIG_DIR: this.configDir} : {}),
        // 对齐 butler_lib/qoder_login.py:31-34（profile_env 隔离口径）：仅国际版
        // 产品（authProfile=='qoder'，与登录路径 product=="qoder" 同一命名）且
        // 隔离 profile 目录在位时注入 HOME=隔离目录 —— 国际版 CLI 在
        // QODER_CONFIG_DIR 缺失分支会回退 os.homedir() 解析 ~/.qoder，HOME 兜底
        // 指向隔离目录防止凭据落回宿主 ~/.qoder。CN 产品（qoder_cn/qoderwork_cn）
        // 登录路径未注入，保持一致同样不注入。
        ...(this.configDir && this._profile.authProfile === 'qoder' ? {HOME: this.configDir} : {}),
        // QODER_AGENT_SDK_ENTRYPOINT 仅用于快照凭据（payload 鉴权）路径：SDK 模式
        // 强制要求 QODER_SDK_AUTH_PAYLOAD_FILE，与隔离档原生鉴权互斥（实测 exit 41
        // "SDK mode requires QODER_SDK_AUTH_PAYLOAD_FILE"），故 nativeProfile 不设。
        // 目标模型的启动校验问题由 safeSpawnModel + set_model 方案解决，不经此开关。
        ...(this._nativeProfile ? {} : {QODER_AGENT_SDK_ENTRYPOINT: 'sdk-ts'}),
        QODER_AGENT_SDK_VERSION: this._profile.sdkVersion,
        QODER_AGENT_SDK_LANGUAGE: this._profile.language || 'zh-CN',
        ...(this._payloadFile ? {QODER_SDK_AUTH_PAYLOAD_FILE: this._payloadFile} : {}),
      },
      stdio: ['pipe', 'pipe', 'pipe'],
    });

    // Raw native I/O evidence log (host→CLI and CLI→host NDJSON lines), with
    // device/refresh tokens redacted before anything touches disk.
    if (this.rawLogPath) {
      const self = this;
      const redactAuth = (data) => {
        let text = String(data);
        for (const secret of [self._tokenData?.token, self._tokenData?.refreshToken]) {
          if (secret) text = text.replaceAll(secret, "[redacted]");
        }
        return text;
      };
      const origWrite = child.stdin.write.bind(child.stdin);
      child.stdin.write = (data, ...rest) => {
        try { appendFileSync(self.rawLogPath, `[host->cli ${new Date().toISOString()}] ${redactAuth(data)}`); } catch {}
        return origWrite(data, ...rest);
      };
      child.stdout.on('data', (chunk) => {
        try { appendFileSync(self.rawLogPath, `[cli->host ${new Date().toISOString()}] ${redactAuth(chunk)}`); } catch {}
      });
      child.stderr.on('data', (chunk) => {
        try { appendFileSync(self.rawLogPath, `[cli-stderr ${new Date().toISOString()}] ${redactAuth(chunk)}`); } catch {}
      });
    }

    this._child = child;
    this._alive = true;
    this._state = 'running';
    this._lastMsgAt = Date.now();

    // An early CLI exit can close stdin before the initialize write settles.
    child.stdin.on('error', () => {});
    child.on('exit', (code) => {
      this._alive = false;
      this._state = 'exited';
      // Keep the streamed assistant text: a dying CLI must not take the partial
      // reply with it (sendTurn's reject would otherwise lose everything written).
      this.lastAssistantText = this._currentAssistantText;
      // Settle any pending turn so sendTurn doesn't hang waiting for a result
      // that will never arrive from a dead CLI. The daemon records this as
      // failed; stopTurn()/kill() pre-empted resolve so this path is a no-op
      // when the stop already settled it.
      if (this._pendingReject) {
        const reject = this._pendingReject;
        this._pendingResolve = null; this._pendingReject = null;
        reject(new Error(`Qoder CLI exited with code ${code}`));
      }
      // Settle any pending initialize handshake too.
      for (const [reqId, resolve] of this._pendingControlResolve.entries()) {
        resolve({ subtype: 'error', error: `Qoder CLI exited (code=${code})`, request_id: reqId });
      }
      this._pendingControlResolve.clear();
    });

    child.stdout.on('data', (chunk) => this._processStdout(chunk));
    // Drain stderr so a chatty CLI cannot block on a full pipe; when rawLogPath
    // is configured its own listener records the redacted stderr evidence.
    child.stderr.on('data', () => {});

    // Initialize handshake: _sendControl returns a sync reqId; the resolver is
    // keyed on it so _handleMessage fires only when THAT control_response
    // arrives (matched by request_id), never on an unrelated CLI callback.
    const initReqId = this._sendControl('initialize', {});
    await new Promise((resolve, reject) => {
      const timeout = setTimeout(() => {
        this._pendingControlResolve.delete(initReqId);
        reject(new Error('Qoder initialize timeout'));
      }, 60000);
      this._pendingControlResolve.set(initReqId, (response) => {
        clearTimeout(timeout);
        if (response?.subtype === 'success') resolve();
        else reject(new Error(`Qoder initialize error: ${JSON.stringify(response)}`));
      });
    });

    return { ready: true, model: this.modelId };
  }

  _sendControl(subtype, extra = {}) {
    const reqId = `h-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
    const msg = JSON.stringify({
      type: 'control_request',
      request_id: reqId,
      request: { subtype, ...extra },
    });
    this._child.stdin.write(msg + '\n');
    return reqId;
  }

  // 目录行是否命中目标模型：原生 key（modelId/value）或显示名（displayName，
  // 大小写不敏感——目录 id 与配置口径都可能是显示名，如 HungerG/GLM-5.4）。
  _matchesTarget(model, target) {
    if (model == null || typeof target !== 'string') return false;
    const key = model.modelId ?? model.value;
    const name = model.displayName ?? model.name;
    return key === target
      || (typeof name === 'string' && name.toLowerCase() === target.toLowerCase());
  }

  // 单次控制请求：request_id 匹配的 control_response resolve（成功/失败都算
  // "有回音"，由调用方按 subtype 裁决），超时 reject 并清理解析器。
  _controlOnce(subtype, extra, timeoutMs) {
    const reqId = this._sendControl(subtype, extra || {});
    return new Promise((resolve, reject) => {
      const timeout = setTimeout(() => {
        this._pendingControlResolve.delete(reqId);
        reject(new Error(`Qoder ${subtype} timeout`));
      }, timeoutMs);
      this._pendingControlResolve.set(reqId, (response) => {
        clearTimeout(timeout);
        resolve(response);
      });
    });
  }

  _sendControlResponse(reqId, response) {
    const msg = JSON.stringify({
      type: 'control_response',
      response: {
        subtype: 'success',
        request_id: reqId,
        response,
      },
    });
    this._child.stdin.write(msg + '\n');
  }

  _sendUserMessage(content, attachments) {
    let text = content;
    if (attachments && attachments.length > 0) {
      const attachText = attachments.map(a => `[附件: ${a.path}]`).join('\n');
      text = `${attachText}\n${content}`;
    }
    const msg = JSON.stringify({
      type: 'user',
      message: {
        role: 'user',
        content: [{ type: 'text', text }],
      },
      parent_tool_use_id: null,
    });
    this._child.stdin.write(msg + '\n');
  }

  _processStdout(chunk) {
    // StringDecoder keeps multi-byte UTF-8 characters intact across chunk boundaries.
    this._lineBuffer += this._decoder.write(chunk);
    const lines = this._lineBuffer.split('\n');
    this._lineBuffer = lines.pop() || ''; // keep incomplete last line

    for (const line of lines) {
      const trimmed = line.trim();
      if (!trimmed) continue;
      try {
        const msg = JSON.parse(trimmed);
        this._handleMessage(msg);
      } catch {
        // skip non-JSON lines
      }
    }
  }

  _handleMessage(msg) {
    if (this.onEvent) this.onEvent(msg);
    // 流式监控：每收到一条消息刷新 lastMsgAt（worker 还活着在输出）
    this._lastMsgAt = Date.now();
    // The 1.1.x stream carries session_id on system/result messages, not in the
    // initialize control_response — capture it wherever it appears.
    if (msg.session_id) this._sessionId = msg.session_id;
    if (this._state === 'unresponsive') this._state = 'running';
    // Opt-in NDJSON trace (QODER_DEBUG) for diagnosing init/task-visibility issues.
    if (process.env.QODER_DEBUG) {
      const sub = msg.subtype || msg.response?.subtype || msg.request?.subtype || msg.system?.subtype || '';
      console.error(`[qoder-msg] type=${msg.type} sub=${sub} keys=${Object.keys(msg).join(',')}`);
    }
    // CLI → Host: control_response (answer to our control_request)
    if (msg.type === 'control_response') {
      const subtype = msg.response?.subtype;
      // Match by request_id before resolving any pending control: an unrelated
      // control_response (CLI callback, stale initialize answer) must NEVER
      // resolve the turn promise or another request's handshake.
      const responseReqId = msg.response?.request_id;
      if (responseReqId && this._pendingControlResolve.has(responseReqId)) {
        const resolve = this._pendingControlResolve.get(responseReqId);
        this._pendingControlResolve.delete(responseReqId);
        if (subtype === 'success') {
          if (msg.response?.response?.sessionId) {
            this._sessionId = msg.response.response.sessionId;
          }
          resolve(msg.response);
        } else if (subtype === 'error') {
          resolve(msg.response); // caller decides; initialize's resolve fn treats success
        }
        return;
      }
      // No matching pending request_id → ignore.
      return;
    }

    // CLI → Host: control_request (reverse callback — e.g. fetch_job_token)
    if (msg.type === 'control_request') {
      const subtype = msg.request?.subtype;
      if (subtype === 'fetch_job_token') {
        // Answer with the device token; may be requested multiple times.
        this._sendControlResponse(msg.request_id, { token: this._tokenData.token });
      }
      return;
    }

    // CLI → Host: assistant message
    if (msg.type === 'assistant') {
      if (msg.message?.model && msg.message.model !== '<synthetic>') this.hasGeneratedOutput = true;
      if (msg.message?.content?.some(block => block.type === 'tool_use')) this.hasToolUse = true;
      const content = msg.message?.content;
      if (Array.isArray(content)) {
        for (const block of content) {
          if (block.type === 'text') {
            this._currentAssistantText += block.text;
          }
        }
      }
      return;
    }

    // CLI → Host: result (marks end of a turn)
    if (msg.type === 'result') {
      this.nativeResult = msg;
      this._resultSeq++;
      // Save before clearing so a result without a text body still leaves the
      // streamed reply readable via getPartialReply().
      this.lastAssistantText = this._currentAssistantText;
      if (this._pendingResolve) {
        const resolve = this._pendingResolve;
        const reply = typeof msg.result === 'string' ? msg.result : this._currentAssistantText || '';
        this._currentAssistantText = '';
        this._pendingResolve = null;
        this._pendingReject = null;
        resolve({
          turnId: this.currentTurnId,
          accepted: true,
          reply,
          newMessageCount: 1,
          totalMessageCount: this.turnIds.length,
          isError: msg.is_error || false,
          usage: msg.usage || null,
          contextUsageRatio: msg.usage?.context_usage_ratio || null,
        });
      }
      return;
    }

    // system/init — track arrival so sendTurn can wait for it
    if (msg.type === 'system') {
      if (msg.subtype === 'init' || (msg.system && msg.system.subtype === 'init')) {
        this._initReceived = true;
        this.nativeInit = msg;
      }
      return;
    }
  }

  /**
   * Switch the active model on this adapter.
   * The next sendTurn will use the new modelId (passed as --model argv to the CLI).
   * No process restart needed — Qoder SDK reads --model fresh each invocation.
   * @param {string} modelId
   * @param {object} [opts] - { effortLevel? }
   * @returns {Promise<{ok, oldModel, newModel, reason}>}
   */
  async switchModel(modelId, opts = {}) {
    if (!modelId) return { ok: false, reason: 'modelId required' };
    const oldModel = this.modelId;
    this.modelId = modelId;
    if (opts.effortLevel != null) this.effortLevel = opts.effortLevel;
    return { ok: true, oldModel, newModel: modelId, reason: 'runtime-switch' };
  }

  async sendTurn(content, attachments) {
    if (!this.isAlive()) throw new Error('Qoder adapter is not alive');

    const turnId = `qoder-turn-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    this.turnIds.push(turnId);
    this.currentTurnId = turnId;
    this._currentAssistantText = '';

    // Wait for system/init before sending the user message: the CLI emits it
    // ~10-18s after the initialize handshake (session-init hook sequence); a
    // user message arriving earlier can be treated as "system context" and
    // answered with "I don't see a task" instead of being executed. The 25s
    // ceiling covers the observed delay; after it, send anyway — the risk is
    // accepted because a missing init should be exceedingly rare.
    const initDeadline = Date.now() + 25000;
    const sendTurnStart = Date.now();
    while (!this._initReceived && Date.now() < initDeadline) {
      await new Promise(r => setTimeout(r, 200));
    }
    if (process.env.QODER_DEBUG) {
      console.error(`[qoder-sendTurn] initReceived=${this._initReceived} after ${Date.now() - sendTurnStart}ms wait`);
    }

    // 目标模型 ≠ spawn 模型时，先对齐目录再切换，两步都必须显式成功：
    // 1) get_models（cache→live）把 worker 内存目录同步到当前身份（app 身份下
    //    才含免费槽位），并消除磁盘旧缓存的陈旧视图——启动校验/路由器读的就是
    //    这份内存目录；不预热时 cache-first 会拿陈旧缓存硬判 10404 模型不存在。
    // 2) set_model 切到目标模型（与 GUI 桌面端切模同一控制通道）。
    // 目录非空却无目标模型 → 显式失败（此时派发必被路由器拒绝，不许蒙混发回
    // 合）；目录为空（同步全失败）→ 放行，对齐 worker 的 pass-through 语义，
    // 由服务端最终裁决。
    if (this._spawnModelId !== this.modelId) {
      let models = [];
      for (const strategy of ['cache', 'live']) {
        try {
          const resp = await this._controlOnce('get_models', { fetchStrategy: strategy }, 20000);
          const rows = resp?.subtype === 'success' ? resp.response?.models : null;
          if (Array.isArray(rows) && rows.length) {
            models = rows;
            if (strategy === 'live'
                || models.some(m => this._matchesTarget(m, this.modelId))) break;
          }
        } catch { /* 该档失败降级到下一档；全失败按空目录放行 */ }
      }
      // 配置口径可能是目录 id（显示名）或原生 key（如 hmodel）：以目录行把
      // 两种写法都归一到原生 key —— set_model/推理层只认原生 key，显示名不
      // 归一会在路由器处 10404。
      const row = models.find(m => this._matchesTarget(m, this.modelId));
      if (models.length && !row) {
        throw new Error(`Qoder catalog (${models.length} models, current identity) has no model "${this.modelId}"`);
      }
      const nativeKey = row ? (row.modelId || row.value) : this.modelId;
      const modelResp = await this._controlOnce('set_model', { model: nativeKey }, 30000);
      if (modelResp?.subtype !== 'success') {
        throw new Error(`Qoder set_model error: ${JSON.stringify(modelResp)}`);
      }
      this._spawnModelId = this.modelId;
    }

    // Send user message
    this._sendUserMessage(content, attachments);
    if (process.env.QODER_DEBUG) {
      console.error(`[qoder-sendTurn] user msg sent, content len=${content?.length || 0}`);
    }

    // Wait for the native result (by sequence, not lastResult). No fixed
    // timeout, no stall kill: long silence only marks 'unresponsive' for the
    // daemon; stopTurn/kill are the explicit settles. No automatic re-send —
    // retry is an explicit caller decision (side-effect replay risk).
    return await this._awaitResult();
  }

  // Centralised result-wait. NO fixed timeout, NO stall kill. Only
  // _state='unresponsive' on long silence; resolved by (a) result event,
  // (b) stopTurn, (c) kill, (d) child exit.
  _awaitResult() {
    return new Promise((resolve, reject) => {
      this._pendingResolve = resolve;
      this._pendingReject = reject;
      this._lastMsgAt = Date.now();
      const stallChecker = setInterval(() => {
        const idleMs = Date.now() - (this._lastMsgAt || Date.now());
        if (idleMs > 600000 && this._state !== 'unresponsive') {
          this._state = 'unresponsive';
          process.stderr.write(`[qoder] idle ${Math.round(idleMs/1000)}s — monitoring only, NOT killing\n`);
        }
      }, 30000);
      const origResolve = this._pendingResolve;
      this._pendingResolve = (r) => { clearInterval(stallChecker); origResolve(r); };
      const origReject = this._pendingReject;
      this._pendingReject = (e) => { clearInterval(stallChecker); origReject(e); };
    });
  }

  async getSessionMessages() {
    return { sessionId: this._sessionId, turnCount: this.turnIds.length };
  }

  // Streamed assistant text of the current/last turn (never cleared on stop/kill/
  // exit): callers use it as the reply fallback when no native result body exists.
  getPartialReply() {
    return this._currentAssistantText || this.lastAssistantText || '';
  }

  async stopTurn() {
    // Stop contract: reject the local pending promise AND kill the remote worker
    // tree — a live CLI could keep executing file edits / Bash after a
    // local-only "stop". State goes to 'stopping', NOT 'idle': child.kill()
    // reports signal delivery, not process exit; only the exit event confirms
    // death, so no new task may start while the old process may still be alive.
    // Returns {stopped, confirmation_type, raw_facts} with pid_gone +
    // writes_stopped evidence for the daemon's stop_confirmed receipt.
    const child = this._child;
    const pid = child ? child.pid : null;
    const aliveBeforeStop = child ? !child.killed : false;
    const terminatedProcesses = [];
    if (this._pendingReject) {
      const reject = this._pendingReject;
      this._pendingResolve = null; this._pendingReject = null;
      this.lastAssistantText = this._currentAssistantText;
      reject(new Error('Turn cancelled by stopTurn'));
    }
    this._state = 'stopping';
    if (child) {
      try {
        // Kill the process tree FIRST (before SIGTERM) so descendants are
        // killed while the root is still alive and the tree is intact.
        await this._killProcessTree(pid);
        terminatedProcesses.push({ pid, signal: 'tree-kill' });
        try { child.kill('SIGTERM'); } catch { /* already dead */ }
        // grace 5s for SIGTERM to take effect
        const graceDeadline = Date.now() + 5000;
        while (Date.now() < graceDeadline && !child.killed) {
          try {
            process.kill(pid, 0);
          } catch (e) {
            if (e.code === 'ESRCH') break;
          }
          await new Promise(r => setTimeout(r, 100));
        }
        let stillAlive = false;
        try {
          process.kill(pid, 0);
          stillAlive = true;
        } catch (e) {
          if (e.code !== 'ESRCH') stillAlive = true;
        }
        if (stillAlive) {
          try { child.kill('SIGKILL'); } catch { /* already dead */ }
          terminatedProcesses[0] = { pid, signal: 'SIGKILL' };
        }
      } catch { /* already dead */ }
    }
    // Do NOT mark 'idle' — wait for 'exit' event to confirm stop.
    const pidGone = child ? await this._verifyPidGone(child.pid, 3000) : true;
    const writesStopped = pidGone; // one-shot: 进程死了就停写
    const confirmationType = pidGone
      ? (this._isLongConnection ? 'adapter_stop_request_sent' : 'process_tree_exit_and_writes_stopped')
      : 'stop_unconfirmed';
    return {
      stopped: pidGone,
      confirmation_type: confirmationType,
      raw_facts: {
        pid,
        alive_before_stop: aliveBeforeStop,
        terminated_processes: terminatedProcesses,
        pid_gone: pidGone,
        writes_stopped: writesStopped,
      },
    };
  }

  async _killProcessTree(pid) {
    if (!pid) return;
    if (process.platform === 'win32') {
      try {
        const { execSync } = await import('child_process');
        execSync(`taskkill /PID ${pid} /T /F`, { stdio: 'ignore', windowsHide: true });
      } catch { /* already dead */ }
    } else {
      try {
        process.kill(-pid, 'SIGKILL');
      } catch {
        try { process.kill(pid, 'SIGKILL'); } catch { /* already dead */ }
      }
    }
  }

  // Verify the child process is actually gone via signal 0 (existence probe).
  // true on ESRCH (no such process); false on EPERM (can't verify) or timeout.
  async _verifyPidGone(pid, timeoutMs) {
    if (!pid) return true;
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      try {
        process.kill(pid, 0); // 还活着
      } catch (e) {
        if (e.code === 'ESRCH') return true; // 进程不存在
        if (e.code === 'EPERM') return false; // 权限不足
      }
      await new Promise(r => setTimeout(r, 100));
    }
    return false;
  }

  kill() {
    if (this._pendingReject) {
      const reject = this._pendingReject;
      this._pendingResolve = null; this._pendingReject = null;
      this.lastAssistantText = this._currentAssistantText;
      reject(new Error('Adapter killed'));
    }
    if (this._child) {
      try { this._child.kill(); } catch {}
    }
    // Clean up payload file if it still exists
    if (this._payloadFile && existsSync(this._payloadFile)) {
      try { rmSync(this._payloadFile); } catch {}
    }
    this._alive = false;
    this._state = 'exited';
  }

  getDiagnostics() {
    return {
      cliPath: this.cliPath,
      model: this.modelId,
      alive: this.isAlive(),
      state: this._state,
      lastMsgAt: this._lastMsgAt,
      idleMs: this._lastMsgAt ? Date.now() - this._lastMsgAt : null,
      sessionId: this._sessionId,
      turnIds: this.turnIds,
      resultSeq: this._resultSeq,
      tokenPresent: !!this._tokenData?.token,
      tokenExpiresAt: this._tokenData?.expiresAt || null,
    };
  }
}