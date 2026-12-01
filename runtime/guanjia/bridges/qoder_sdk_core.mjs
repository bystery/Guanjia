// qoder_sdk_core.mjs — Shared Qoder SDK NDJSON control-protocol core.
// Used by qoder_sdk_qodercn.mjs, qoder_sdk_workcn.mjs, and qoder_sdk_qoder.mjs.

import { spawn } from 'child_process';
import { existsSync, writeFileSync, rmSync, appendFileSync } from 'fs';
import { join } from 'path';
import { tmpdir } from 'os';
import { isExpired, qoderIdentity, readQoderAuth } from './qoder_auth.mjs';
import { StringDecoder } from 'string_decoder';

// Refresh expired device tokens via Qoder openapi (defaults to CN origin when omitted).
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
  // profile: { defaultCli, authProfile, identityLabel, sdkVersion,
  // apiBase, language } — supplied by the product adapter; everything else below is
  // product-independent. apiBase: openapi origin for deviceToken refresh
  // (default CN); language: QODER_AGENT_SDK_LANGUAGE value (default zh-CN).
  constructor(config, profile) {
    this._profile = profile;
    this.cliPath = config.cliPath || profile.defaultCli;
    if (typeof config.modelId !== 'string' || !config.modelId.trim()) throw new Error('modelId is required');
    this.modelId = config.modelId;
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
    this.effectiveModel = null;
    this.stderrTail = '';
    this.userSent = false;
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

  _redactAuth(data) {
    let text = String(data).replace(/eyJ[A-Za-z0-9_.=-]+/g, '[redacted]');
    for (const secret of [this._tokenData?.token, this._tokenData?.refreshToken]) {
      if (secret) text = text.replaceAll(secret, '[redacted]');
    }
    return text;
  }

  _workerError(message, code = 'E_BACKEND_TRANSIENT') {
    const tail = this._redactAuth(this.stderrTail).trim();
    return Object.assign(new Error(tail ? `${message}\nQoder stderr: ${tail}` : message),
      {code, beforeSend: !this.userSent});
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
      '--permission-prompt-tool', 'stdio',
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
        // 仅国际版（authProfile=='qoder'）隔离档需要 HOME 重定向，避免 CLI 回退宿主 ~/.qoder
        ...(this.configDir && this._profile.authProfile === 'qoder' ? {HOME: this.configDir} : {}),
        // nativeProfile 原生鉴权与 QODER_AGENT_SDK_ENTRYPOINT 所需的 payload file 互斥（同时设会 exit 41）
        ...(this._nativeProfile ? {} : {QODER_AGENT_SDK_ENTRYPOINT: 'sdk-ts'}),
        QODER_EXPOSE_TOKEN_USAGE: '1',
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
      const origWrite = child.stdin.write.bind(child.stdin);
      child.stdin.write = (data, ...rest) => {
        try { appendFileSync(self.rawLogPath, `[host->cli ${new Date().toISOString()}] ${self._redactAuth(data)}`); } catch {}
        return origWrite(data, ...rest);
      };
      child.stdout.on('data', (chunk) => {
        try { appendFileSync(self.rawLogPath, `[cli->host ${new Date().toISOString()}] ${self._redactAuth(chunk)}`); } catch {}
      });
      child.stderr.on('data', (chunk) => {
        try { appendFileSync(self.rawLogPath, `[cli-stderr ${new Date().toISOString()}] ${self._redactAuth(chunk)}`); } catch {}
      });
    }

    this._child = child;
    this._alive = true;
    this._state = 'running';
    this._lastMsgAt = Date.now();

    // An early CLI exit can close stdin before the initialize write settles.
    child.stdin.on('error', () => {});
    child.on('close', (code) => {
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
        reject(this._workerError(`Qoder CLI exited with code ${code}`));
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
    const stderrDecoder = new StringDecoder('utf-8');
    child.stderr.on('data', chunk => {
      this.stderrTail = (this.stderrTail + stderrDecoder.write(chunk)).slice(-8192);
    });

    // Initialize handshake: _sendControl returns a sync reqId; the resolver is
    // keyed on it so _handleMessage fires only when THAT control_response
    // arrives (matched by request_id), never on an unrelated CLI callback.
    const initReqId = this._sendControl('initialize', {});
    await new Promise((resolve, reject) => {
      const timeout = setTimeout(() => {
        this._pendingControlResolve.delete(initReqId);
        reject(this._workerError('Qoder initialize timeout'));
      }, 60000);
      this._pendingControlResolve.set(initReqId, (response) => {
        clearTimeout(timeout);
        if (response?.subtype === 'success') resolve();
        else reject(this._workerError(`Qoder initialize error: ${this._redactAuth(JSON.stringify(response))}`));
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
  // 大小写不敏感——目录 id 与配置口径都可能是显示名，）。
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
        reject(this._workerError(`Qoder ${subtype} timeout`));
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
      } else if (subtype === 'can_use_tool') {
        // accept_edits auto-approves its authorized tools inside the CLI. Remaining
        // callbacks require interactive approval, which this driver cannot grant.
        const decision = this.permissionMode === 'bypass_permissions'
          ? { behavior: 'allow', updatedInput: msg.request?.input ?? {} }
          : { behavior: 'deny', message: '该工具需要交互审批，当前权限档未授权。' };
        this._sendControlResponse(msg.request_id, decision);
      }
      return;
    }

    // CLI → Host: assistant message
    if (msg.type === 'assistant') {
      if (msg.message?.model && msg.message.model !== '<synthetic>') {
        this.hasGeneratedOutput = true;
        this.effectiveModel = msg.message.model;
      }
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
        if (this.userSent && typeof msg.model === 'string') this.effectiveModel = msg.model;
      }
      return;
    }
  }

  /** Schedule a set_model control request for the next turn. */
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
    this.nativeResult = null;
    this.effectiveModel = null;
    this.hasGeneratedOutput = false;
    this.hasToolUse = false;

    // Wait for system/init (session-init hook takes ~10-18s) so early user prompts aren't treated as context.
    const initDeadline = Date.now() + 25000;
    const sendTurnStart = Date.now();
    while (!this._initReceived && this.isAlive() && Date.now() < initDeadline) {
      await new Promise(r => setTimeout(r, 200));
    }
    if (!this.isAlive()) {
      throw this._workerError('Qoder adapter exited before session/init');
    }
    if (process.env.QODER_DEBUG) {
      console.error(`[qoder-sendTurn] initReceived=${this._initReceived} after ${Date.now() - sendTurnStart}ms wait`);
    }

    // 目标模型与 spawn 模型不同时，先预热 get_models 再调用 set_model 切至目标原生 key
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
        } catch (err) {
          if (process.env.QODER_DEBUG) {
            console.error(`[qoder-get_models] strategy=${strategy} failed: ${err?.message || err}`);
          }
        }
      }
      const row = models.find(m => this._matchesTarget(m, this.modelId));
      if (models.length && !row) {
        throw new Error(`Qoder catalog (${models.length} models, current identity) has no model "${this.modelId}"`);
      }
      const nativeKey = row ? (row.modelId || row.value) : this.modelId;
      const modelResp = await this._controlOnce('set_model', { model: nativeKey }, 30000);
      if (modelResp?.subtype !== 'success') {
        throw this._workerError(`Qoder set_model error: ${this._redactAuth(JSON.stringify(modelResp))}`,
          'E_ACCOUNT_MODEL_UNAVAILABLE');
      }
      this._spawnModelId = this.modelId;
    }

    this._sendUserMessage(content, attachments);
    this.userSent = true;
    if (process.env.QODER_DEBUG) {
      console.error(`[qoder-sendTurn] user msg sent, content len=${content?.length || 0}`);
    }

    return await this._awaitResult();
  }

  // Wait for native result, stopTurn(), kill(), or child exit (long silence only marks 'unresponsive').
  _awaitResult() {
    if (!this.isAlive()) {
      return Promise.reject(this._workerError('Qoder adapter exited before result wait'));
    }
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
    // Reject pending promise, kill child tree, and transition to 'stopping' until process exit.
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
    if (this._payloadFile && existsSync(this._payloadFile)) {
      try { rmSync(this._payloadFile); } catch {}
    }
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