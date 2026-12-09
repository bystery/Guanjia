import { redactSecrets } from './native_turn_files.mjs';
// qoder_sdk_core.mjs — Shared Qoder SDK NDJSON control-protocol core.

import { spawn } from 'child_process';
import { existsSync, appendFileSync, readFileSync } from 'fs';
import { dirname, join } from 'path';
import { fileURLToPath } from 'url';
import { createInterface } from 'node:readline';
import { StringDecoder } from 'string_decoder';

const PRELOAD_PATH = join(dirname(fileURLToPath(import.meta.url)), 'hide_windows_preload.cjs');

const PROFILES = {
  qoder: {
    sdkVersion: '1.1.79', language: 'en', safeSpawnModel: 'Auto',
    env: { QODER_BUSINESS_PRODUCT: 'app', QODER_SCENE: 'app', QODER_SESSION_TYPE: 'app', QODER_CLIENT_TYPE: '10' },
  },
  qoder_cn: { sdkVersion: '1.0.56-alpha.6' },
  qoderwork_cn: { sdkVersion: '1.0.25' },
};

export class QoderSDKCore {
  constructor(config) {
    this.product = config.product;
    const profile = PROFILES[this.product];
    if (!profile) throw new Error(`Unknown Qoder product: ${this.product}`);
    this._profile = profile;
    this.command = config.command;
    if (!Array.isArray(this.command) || this.command.length !== (this.product === 'qoderwork_cn' ? 1 : 2)
        || this.command.some(part => typeof part !== 'string' || !part)) {
      throw new Error('Invalid Qoder CLI command');
    }
    if (typeof config.modelId !== 'string' || !config.modelId.trim()) throw new Error('modelId is required');
    this.modelId = config.modelId;
    // spawn 期模型：profile 可指定安全默认（如 intl 的 Auto）。CLI 启动校验在
    // 目录同步完成前执行，app 专属槽位（免费模型等）此时不可见，直接 --model
    // 会被 "Invalid model" 硬拒；先以商业默认过校验，sendTurn 前再 set_model
    // 切到目标模型（与 GUI 桌面端切模同一控制通道）。未指定 safeSpawnModel 时
    // 直接将目标模型传入 --model。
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
    this._initReceived = false; // system/init arrival — sendTurn waits for this
    this._nonJsonLines = 0;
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
  }

  isAlive() {
    return this._alive && this._child && !this._child.killed;
  }

  // Product seams (defaults = plain CLI executable; Qoder CN overrides)

  _workerError(message, code = 'E_BACKEND_TRANSIENT') {
    const tail = this.stderrTail.trim();
    return Object.assign(new Error(tail ? `${message}\nQoder stderr: ${tail}` : message),
      {code, beforeSend: !this.userSent});
  }

  _logNative(direction, data) {
    if (!this.rawLogPath) return;
    try {
      appendFileSync(this.rawLogPath, `[${direction} ${new Date().toISOString()}] ${redactSecrets(data)}\n`);
    } catch (error) {
      console.error(`Qoder native I/O log unavailable at ${this.rawLogPath}: ${redactSecrets(error?.stack || error)}`);
      this.rawLogPath = null;
    }
  }

  async start() {
    if (this.command.some(part => !existsSync(part))) {
      throw new Error(`Qoder runtime not found: ${this.command.join(' ')}`);
    }
    if (!this.configDir || !existsSync(join(this.configDir, '.auth', 'user'))) {
      throw this._workerError('Missing isolated Qoder OAuth profile', 'E_ACCOUNT_AUTH_REQUIRED');
    }
    const env = {...process.env};
    const overrides = new Set([
      'QODERCN_PERSONAL_ACCESS_TOKEN', 'QODER_PERSONAL_ACCESS_TOKEN', 'QODER_SDK_AUTH_PAYLOAD_FILE',
      'QODER_AGENT_SDK_ENTRYPOINT', 'QODERCLI_SITE', 'QODER_ENV', 'QODER_SITES_ROOT',
      'QODER_NODE_RUNTIME', 'QODER_PLUGIN_ROOT', 'QODER_PLUGIN_DATA', 'QODER_PRODUCT_ID',
      'QODER_AGENT_SDK_DAEMON', 'ELECTRON_RUN_AS_NODE',
    ]);
    if (this.product === 'qoder') {
      overrides.add('HOME');
      overrides.add('USERPROFILE');
    }
    for (const name of Object.keys(env)) {
      if (overrides.has(name.toUpperCase())) delete env[name];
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
    const [executable, ...prefix] = this.command;
    const preload = process.platform === 'win32' && prefix.length > 0 ? ['--require', PRELOAD_PATH] : [];
    const child = spawn(executable, [...preload, ...prefix, ...spawnArgs], {
      windowsHide: true,
      cwd: this.cwd,
      env: {
        ...env, ...this._profile.env,
        QODERCN_CONFIG_DIR: this.configDir, QODER_CONFIG_DIR: this.configDir,
        ...(this.product === 'qoder' ? {HOME: this.configDir, USERPROFILE: this.configDir} : {}),
        QODER_EXPOSE_TOKEN_USAGE: '1',
        QODER_AGENT_SDK_VERSION: this._resolveSdkVersion(),
        QODER_AGENT_SDK_LANGUAGE: this._profile.language || 'zh-CN',
      },
      stdio: ['pipe', 'pipe', 'pipe'],
    });

    // Raw native I/O evidence log (host→CLI and CLI→host NDJSON lines), with
    // device/refresh tokens redacted before anything touches disk.
    if (this.rawLogPath) {
      const origWrite = child.stdin.write.bind(child.stdin);
      child.stdin.write = (data, ...rest) => {
        this._logNative('host->cli', String(data).trimEnd());
        return origWrite(data, ...rest);
      };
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
        resolve({ transportClosed: true, error: `Qoder CLI exited (code=${code})`, request_id: reqId });
      }
      this._pendingControlResolve.clear();
    });

    child.stdout.on('data', (chunk) => this._processStdout(chunk));
    child.stdout.on('end', () => {
      const remainder = this._lineBuffer + this._decoder.end();
      if (remainder) this._logNative('cli->host', remainder);
    });
    const stderr = createInterface({ input: child.stderr, crlfDelay: Infinity });
    stderr.on('line', line => {
      this._logNative('cli-stderr', line);
      this.stderrTail = (this.stderrTail + redactSecrets(line) + '\n').slice(-8192);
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
        else reject(this._workerError(`Qoder initialize error: ${redactSecrets(JSON.stringify(response))}`));
      });
    });

    return { ready: true, model: this.modelId };
  }

  _resolveSdkVersion() {
    const fromEnv = process.env.QODER_AGENT_SDK_VERSION?.trim();
    if (fromEnv) return fromEnv;
    const entry = this.command[this.command.length - 1];
    for (const dir of [dirname(entry), dirname(dirname(entry))]) {
      const pkgPath = join(dir, 'package.json');
      if (!existsSync(pkgPath)) continue;
      try {
        const pkg = JSON.parse(readFileSync(pkgPath, 'utf8'));
        if (typeof pkg?.name === 'string' && /qoder/i.test(pkg.name) && typeof pkg?.version === 'string' && pkg.version.trim()) {
          return pkg.version.trim();
        }
      } catch (err) {
        if (!(err instanceof SyntaxError) && err?.code !== 'ENOENT') throw err;
      }
    }
    return this._profile.sdkVersion;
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
        if (response?.transportClosed) reject(this._workerError(response.error));
        else resolve(response);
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
    this._lineBuffer = lines.pop() || '';

    for (const line of lines) {
      this._logNative('cli->host', line.replace(/\r$/, ''));
      const trimmed = line.trim();
      if (!trimmed) continue;
      let msg;
      try {
        msg = JSON.parse(trimmed);
      } catch (err) {
        if (!(err instanceof SyntaxError)) throw err;
        this._nonJsonLines += 1;
        if (this._nonJsonLines <= 5 || process.env.QODER_DEBUG) {
          console.error(`[qoder-stdout] non-JSON line #${this._nonJsonLines}: ${redactSecrets(trimmed.slice(0, 240))}`);
        }
        continue;
      }
      this._handleMessage(msg);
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
      return;
    }

    if (msg.type === 'control_request') {
      const subtype = msg.request?.subtype;
      if (subtype === 'can_use_tool') {
        // accept_edits auto-approves its authorized tools inside the CLI. Remaining
        // callbacks require interactive approval, which this driver cannot grant.
        const decision = this.permissionMode === 'bypass_permissions'
          ? { behavior: 'allow', updatedInput: msg.request?.input ?? {} }
          : { behavior: 'deny', message: '该工具需要交互审批，当前权限档未授权。' };
        this._sendControlResponse(msg.request_id, decision);
      } else {
        this._sendControlResponse(msg.request_id, { error: `Unsupported Qoder callback: ${subtype}` });
      }
      return;
    }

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

    if (msg.type === 'system') {
      if (msg.subtype === 'init' || (msg.system && msg.system.subtype === 'init')) {
        this._initReceived = true;
        this.nativeInit = msg;
        if (this.userSent && typeof msg.model === 'string') this.effectiveModel = msg.model;
      }
      return;
    }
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
      let lastCatalogErr = null;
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
          lastCatalogErr = err;
          console.error(`[qoder-get_models] strategy=${strategy} failed: ${err?.message || err}`);
        }
      }
      if (!models.length && lastCatalogErr) throw lastCatalogErr;
      const row = models.find(m => this._matchesTarget(m, this.modelId));
      if (models.length && !row) {
        throw this._workerError(
          `Qoder catalog (${models.length} models, current identity) has no model "${this.modelId}"`,
          'E_ACCOUNT_MODEL_UNAVAILABLE');
      }
      const nativeKey = row ? (row.modelId || row.value) : this.modelId;
      const modelResp = await this._controlOnce('set_model', { model: nativeKey }, 30000);
      if (modelResp?.subtype !== 'success') {
        throw this._workerError(`Qoder set_model error: ${redactSecrets(JSON.stringify(modelResp))}`,
          'E_ACCOUNT_MODEL_UNAVAILABLE');
      }
      this._spawnModelId = this.modelId;
    }

    this.userSent = true;
    this._sendUserMessage(content, attachments);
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
      ? 'process_tree_exit_and_writes_stopped'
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
        process.kill(pid, 0);
      } catch (e) {
        if (e.code === 'ESRCH') return true;
        if (e.code === 'EPERM') return false;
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
    if (this._child && !this._child.killed) {
      this._child.kill();
    }
    this._alive = false;
    this._state = 'exited';
  }

  getDiagnostics() {
    return {
      command: this.command,
      model: this.modelId,
      alive: this.isAlive(),
      state: this._state,
      lastMsgAt: this._lastMsgAt,
      idleMs: this._lastMsgAt ? Date.now() - this._lastMsgAt : null,
      sessionId: this._sessionId,
      nonJsonLines: this._nonJsonLines,
      turnIds: this.turnIds,
      resultSeq: this._resultSeq,
    };
  }
}
