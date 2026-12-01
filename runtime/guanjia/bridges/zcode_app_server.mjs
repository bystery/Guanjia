// adapters/zcode_app_server.mjs — ZCode app-server protocol adapter
// One app-server process per worker session. Supports multi-turn send on same connection.

import { spawn } from 'child_process';
import { existsSync, readFileSync, realpathSync, appendFileSync, mkdirSync } from 'fs';
import { dirname, join, resolve, relative, isAbsolute, basename } from 'path';
import { StringDecoder } from 'string_decoder';

// Default paths — can be overridden by caller
const DEFAULT_ZCODE_PATH = process.env.GUANJIA_ZCODE_CJS || '';
const DEFAULT_PROVIDER = process.env.GUANJIA_ZCODE_PROVIDER || '';
const DEFAULT_MODEL = 'GLM-5.2-sophnet';

// ── stderr 完整诊断日志 ─────────────────────────────
// 内存只保留有限预览（防无界增长）；完整证据脱敏后逐块追加落盘，
// 预览字段不得替代完整日志。落点优先级：
//   1. config.stderrLogPath —— 显式日志文件路径（可配置）
//   2. config.runDir —— 本轮 run 目录 → <runDir>/zcode-app-server-stderr.log
//   3. env GUANJIA_ZCODE_STDERR_LOG / GUANJIA_ZCODE_STDERR_LOG_DIR
//   4. config.dataBaseDir —— 隔离数据根回落（普通派工即 <run_dir>/owned-zcode-home，
//      日志随本轮 run 目录保存；托管续聊为稳定数据根，跨轮追加不覆盖）。
// 当前 drivers/zcode_turn.mjs 未向适配器传 run 目录参数，故默认走 4；
// 新增 config 键均为可选，适配器公开 API 不变。
const STDERR_LOG_BASENAME = 'zcode-app-server-stderr.log';
const STDERR_PREVIEW_LIMIT = 8192;

function resolveStderrLogPath(config) {
  if (typeof config.stderrLogPath === 'string' && config.stderrLogPath) {
    return resolve(config.stderrLogPath);
  }
  if (typeof config.runDir === 'string' && config.runDir) {
    return join(config.runDir, STDERR_LOG_BASENAME);
  }
  if (process.env.GUANJIA_ZCODE_STDERR_LOG) {
    return resolve(process.env.GUANJIA_ZCODE_STDERR_LOG);
  }
  if (process.env.GUANJIA_ZCODE_STDERR_LOG_DIR) {
    return join(process.env.GUANJIA_ZCODE_STDERR_LOG_DIR, STDERR_LOG_BASENAME);
  }
  if (config.dataBaseDir) return join(config.dataBaseDir, STDERR_LOG_BASENAME);
  return null; // 无任何落点配置：诊断如实报告缺口，不假装已落盘
}

// 脱敏：JWT/base64 token（与 drivers 错误脱敏同口径）、Bearer 值、
// Authorization/Cookie 等凭据头整行值、key=value / key:value 形式的密钥字段。
// 完整日志与内存预览都只存脱敏后文本——不记录未脱敏凭据/Cookie/Token。
function redactStderrSecrets(text) {
  let s = String(text);
  s = s.replace(/eyJ[A-Za-z0-9_.=-]+/g, '[redacted]');
  s = s.replace(/(bearer\s+)[A-Za-z0-9._~+/=-]+/gi, '$1[redacted]');
  s = s.replace(/((?:set-)?cookie|authorization|x-api-key|api-key)(\s*[:=]\s*)[^\r\n]+/gi,
    '$1$2[redacted]');
  s = s.replace(/(["']?(?:api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|auth[_-]?token|token|secret|password|passwd|credential)["']?\s*[:=]\s*)(["']?)[^\s"',;}\]]+/gi,
    '$1$2[redacted]');
  return s;
}

function projectEdit(params, cwd) {
  if (!['Write', 'Edit', 'MultiEdit'].includes(params?.toolName)) return false;
  const target = params?.input?.file_path || params?.input?.filePath || params?.input?.path;
  if (typeof target !== 'string' || !target) return false;
  try {
    let existing = resolve(cwd, target);
    const missing = [];
    while (!existsSync(existing)) {
      if (dirname(existing) === existing) return false;
      missing.unshift(basename(existing)); existing = dirname(existing);
    }
    const resolved = resolve(realpathSync(existing), ...missing);
    const scoped = relative(realpathSync(cwd), resolved);
    return Boolean(scoped) && scoped !== '..' && !scoped.startsWith('../') && !scoped.startsWith('..\\')
      && !isAbsolute(scoped);
  } catch {return false;}
}

/**
 * Provider-config discovery for headless `zcode.cjs app-server` launch.
 *
 * The CLI resolves its builtin provider config relative to the zcode.cjs bundle
 * directory (resources/glm/provider/zcode-builtin.json), which need not exist in
 * a given installation — the file may live one level up at
 * resources/config/provider/zcode-builtin.json. When the CLI cannot locate it,
 * it prints `无法定位 CLI ZCode Built-in Provider Config` to stderr and exits
 * code 1 before startup/storageState reaches phase:"ready".
 *
 * The CLI honours ZCODE_BUILTIN_PROVIDER_CONFIG_FILE +
 * ZCODE_PERSONAL_PROVIDER_CONFIG_FILE and requires BOTH or NEITHER (see zcode.cjs
 * `resolveNodeProviderRuntimePaths`). Discover the real files and pass them
 * through; report discovery failure honestly, never guess around it.
 */
export function resolveZcodeProviderEnv(config = {}, env = process.env) {
  if (env.ZCODE_BUILTIN_PROVIDER_CONFIG_FILE && env.ZCODE_PERSONAL_PROVIDER_CONFIG_FILE) {
    return {
      ZCODE_BUILTIN_PROVIDER_CONFIG_FILE: env.ZCODE_BUILTIN_PROVIDER_CONFIG_FILE,
      ZCODE_PERSONAL_PROVIDER_CONFIG_FILE: config.personalProviderConfigFile || env.ZCODE_PERSONAL_PROVIDER_CONFIG_FILE,
      providerConfigSource: 'inherited from caller environment',
    };
  }
  const zcodePath = config.zcodePath || DEFAULT_ZCODE_PATH;
  if (!zcodePath) {
    return { providerConfigSource: null, providerConfigGap: 'ZCode CLI path is required' };
  }
  const dir = dirname(zcodePath);
  const builtinCandidates = [
    config.builtinProviderConfigFile || null,
    join(dir, '..', 'config', 'provider', 'zcode-builtin.json'),
    join(dir, 'provider', 'zcode-builtin.json'),
  ].filter(Boolean);
  // 个人配置只认隔离账号显式提供的路径；绝不回落读取 ~/.zcode/v2 或 ~/.zcode/cli。
  const personalCandidates = [config.personalProviderConfigFile || null].filter(Boolean);
  const builtin = builtinCandidates.find((p) => existsSync(p)) || null;
  const personal = personalCandidates.find((p) => existsSync(p)) || null;
  if (!builtin || !personal) {
    const looked = Array.from(new Set([...builtinCandidates, ...personalCandidates]))
      .map((p) => String(p).replace(/\\/g, '/')).join(', ');
    return {
      providerConfigSource: null,
      providerConfigGap: `could not locate ${builtin ? '' : 'zcode-builtin.json '}${personal ? '' : 'or provider_config.json'} (looked in: ${looked})`,
    };
  }
  return {
    ZCODE_BUILTIN_PROVIDER_CONFIG_FILE: builtin,
    ZCODE_PERSONAL_PROVIDER_CONFIG_FILE: personal,
    providerConfigSource: `discovered: ${String(builtin).replace(/\\/g, '/')} + ${String(personal).replace(/\\/g, '/')}`,
  };
}

/**
 * Read the reasoningLevel tier list ZCode itself declares for a model.
 * Source of truth = the builtin provider config we already discovered
 * (config.modelRules[].modelMatch → config.optionSpecs.reasoningLevel.values).
 * Returns null when nothing declares tiers — the caller must then report the
 * server's own error rather than invent a tier.
 */
export function lookupReasoningTiers({ modelId, builtinConfigFile } = {}) {
  if (!modelId || !builtinConfigFile || !existsSync(builtinConfigFile)) return null;
  let doc;
  try { doc = JSON.parse(readFileSync(builtinConfigFile, 'utf8')); } catch { return null; }
  const mc = (doc && doc.config && doc.config.modelConfigRules) || null;
  const rules = (mc && Array.isArray(mc.modelRules) && mc.modelRules)
    || (doc && doc.config && Array.isArray(doc.config.modelRules) && doc.config.modelRules)
    || [];
  let found = null;
  for (const rule of rules) {
    const mm = rule && rule.modelMatch;
    if (!mm) continue;
    let hit = false;
    try { hit = new RegExp(mm, 'i').test(modelId); } catch { hit = false; }
    if (!hit) continue;
    const spec = rule.config && rule.config.optionSpecs && rule.config.optionSpecs.reasoningLevel;
    if (spec && Array.isArray(spec.values) && spec.values.length) {
      found = { values: spec.values, matchedRule: mm }; // later (more specific) rules win, like ZCode's own merge order
    }
  }
  return found;
}

/** Cheapest tier first: never silently raise reasoning cost when the caller asked for nothing. */
export function pickCheapestReasoningTier(values) {
  if (!Array.isArray(values) || !values.length) return null;
  const ORDER = ['disabled', 'none', 'off', 'minimal', 'low', 'normal', 'medium', 'enabled', 'high', 'max'];
  const lower = new Map(values.map((v) => [String(v).toLowerCase(), v]));
  for (const name of ORDER) if (lower.has(name)) return lower.get(name);
  return values[0];
}

/**
 * ZCodeAppServerAdapter — manages a single app-server process and one session.
 *
 * Lifecycle:
 *   1. spawn app-server process
 *   2. wait for startup/storageState → ready
 *   3. session/create with workspace + model
 *   4. answer session/requestRuntimePreferences (runtime-materialization)
 *   5. on first send: answer session/requestRuntimePreferences (user-execution)
 *   6. session/send → wait for turn-completed → session/messages → extract reply
 *   7. repeat step 6 for subsequent turns (same process, same session)
 */
export class ZCodeAppServerAdapter {
  constructor(config) {
    this.zcodePath = config.zcodePath || DEFAULT_ZCODE_PATH;
    this.electronBin = config.electronBin || null;
    this.cwd = config.cwd;
    this.providerId = config.providerId || DEFAULT_PROVIDER;
    this.modelId = config.modelId || DEFAULT_MODEL;
    // "product default" means *inject nothing*: null → the protocol payloads omit
    // reasoningLevel entirely, so ZCode's own product default runs. Defaulting to
    // 'max' here would silently raise reasoning cost on every unspecified dispatch.
    this.reasoningLevel = config.reasoningLevel
      && config.reasoningLevel !== 'product_default' ? config.reasoningLevel : null;
    this.reasoningRequested = this.reasoningLevel !== null;
    // The mode must follow the caller's resolved permission profile. `yolo` is the
    // full-access value (also ZCode's own default); a restricted request changes the
    // process-level --mode and disables the headless auto-approval below, so the
    // permission choice is enforced in the process, not just carried in a label.
    this.permissionAccess = config.permissionAccess || 'full';
    this.autoApprovePermissions = config.permissionProfile && typeof config.permissionProfile.autoApprove === 'boolean'
      ? config.permissionProfile.autoApprove
      : (config.autoApprovePermissions !== false && this.permissionAccess === 'full');
    this.permissionProfile = config.permissionProfile || null;
    this.permissionMode = config.permissionMode
      || (this.permissionProfile && this.permissionProfile.permissionMode)
      || (this.autoApprovePermissions ? 'yolo' : 'build');
    // Managed continuation: resume an existing native session instead of
    // session/create. Protocol schema (zcode.cjs bundled): session/resume params =
    // {sessionId (required), workspace {workspacePath, workspaceKey} optional,
    // thoughtLevel optional, ...}.strict; result is the same snapshot shape as
    // create (.session / .settings). The session store persists under
    // ZCODE_DATA_BASE_DIR (.zcode/v2 + sessions), so a stable isolated data root is
    // the resume carrier across processes.
    this.resumeSessionId = config.resumeSessionId || null;
    this.configureAccount = config.configureAccount;
    this.providerRuntimeAuth = config.providerRuntimeAuth;
    this.onEvent = config.onEvent;
    this.resumed = false;
    this.resumeEvidence = null;
    // Owned-session isolation: point the app-server data root at a seeded
    // per-route home (ZCODE_DATA_BASE_DIR recipe).
    this.dataBaseDir = config.dataBaseDir || null;
    this.personalProviderConfigFile = config.personalProviderConfigFile || null;
    this.credentialSecret = config.credentialSecret || null;

    this.child = null;
    this.buffer = '';
    this._decoder = new StringDecoder('utf-8');
    this.pending = new Map();
    this.eventLog = [];
    this.sessionId = null;
    this.turnIds = [];
    this._failedTurnIds = new Set();
    this.currentTurnId = null;
    this._stderr = '';
    // _stderr 只是有限预览；完整脱敏 stderr 追加写入 stderrLogPath。
    this.stderrLogPath = resolveStderrLogPath(config);
    this._stderrBytes = 0;
    this._stderrLogError = null;
    this._stderrLogReady = false;
    this._exited = false;
    this._exitCode = null;
    this._onTurnCompleted = null;
    this._onTurnStarted = null;
    this._onWaitingInput = null;
    // Monitoring-only state: 'idle' | 'running' | 'unresponsive' | 'exited'.
    // _lastTurnEventAt is refreshed by _onData on every event so sendTurn can
    // detect activity and reset the stall timer. _stopped is an explicit stop
    // flag the sendTurn while-loop checks to break out of the wait.
    this._state = 'idle';
    this._lastTurnEventAt = null;
    this._stopped = false;
    // ZCode app-server is a long-connection backend (one process, multi-turn
    // session). stopTurn sends a session/stop RPC (NOT killing the child), so
    // confirmation_type='adapter_stop_request_sent'.
    this._isLongConnection = true;
  }

  isAlive() {
    return this.child && !this._exited && this._state !== 'exited' && this._state !== 'killing';
  }

  // 完整 stderr 日志追加落盘。日志 I/O 失败不得打断协议——如实记录一次，
  // getDiagnostics().stderrLogError 可见；预览仍照常工作。
  _appendStderrLog(text) {
    if (!this.stderrLogPath || !text) return;
    try {
      if (!this._stderrLogReady) {
        mkdirSync(dirname(this.stderrLogPath), { recursive: true });
        this._stderrLogReady = true;
      }
      appendFileSync(this.stderrLogPath, text);
      this._stderrBytes += Buffer.byteLength(text, 'utf-8');
    } catch (e) {
      if (!this._stderrLogError) this._stderrLogError = String((e && e.message) || e);
    }
  }

  async start() {
    if (!existsSync(this.zcodePath)) {
      throw new Error(`ZCode CLI not found at ${this.zcodePath}`);
    }

    // --mode sets the permission mode at process level (yolo = auto-approve all
    // tool calls; without it the app-server has no interactive user to approve
    // permission requests, so Bash/Write get rejected — "Permission request failed").
    // Prefer the Electron runtime (Node v24+) to avoid the Node v22 node:sqlite
    // isTransaction migration mismatch bug.
    const electronBin = this.electronBin || process.env.GUANJIA_ZCODE_ELECTRON || process.env.ZCODE_ELECTRON_BIN || '';
    const useElectron = existsSync(electronBin);
    const execBin = useElectron ? electronBin : (process.env.ZCODE_NODE_BIN || process.execPath);
    // ZCode exits with code 1 ~0.7s after launch when it cannot locate its
    // provider config (see resolveZcodeProviderEnv), so the env has to carry the
    // real paths. We copy process.env either way — never mutate the daemon's own.
    const providerEnv = resolveZcodeProviderEnv({ zcodePath: this.zcodePath,
      personalProviderConfigFile: this.personalProviderConfigFile }, process.env);
    this.providerConfigEvidence = providerEnv.providerConfigSource
      ? { source: providerEnv.providerConfigSource, injected: Boolean(providerEnv.ZCODE_BUILTIN_PROVIDER_CONFIG_FILE) }
      : { source: null, gap: providerEnv.providerConfigGap, injected: false };
    this._builtinProviderConfigFile = providerEnv.ZCODE_BUILTIN_PROVIDER_CONFIG_FILE || null;
    const spawnEnv = { ...process.env, ...(useElectron ? { ELECTRON_RUN_AS_NODE: '1' } : {}) };
    if (this.credentialSecret) spawnEnv.ZCODE_CREDENTIAL_SECRET = this.credentialSecret;
    if (this.configureAccount) spawnEnv.ZCODE_BASE_URL = 'https://zcode.z.ai';
    // Owned-session isolation: point the app-server data root at a seeded
    // per-route home (ZCODE_DATA_BASE_DIR recipe, same env var the managed GUI
    // instances use). config.dataBaseDir must be pre-seeded.
    if (this.dataBaseDir) {
      spawnEnv.ZCODE_DATA_BASE_DIR = this.dataBaseDir;
    }
    if (providerEnv.ZCODE_BUILTIN_PROVIDER_CONFIG_FILE) {
      spawnEnv.ZCODE_BUILTIN_PROVIDER_CONFIG_FILE = providerEnv.ZCODE_BUILTIN_PROVIDER_CONFIG_FILE;
      spawnEnv.ZCODE_PERSONAL_PROVIDER_CONFIG_FILE = providerEnv.ZCODE_PERSONAL_PROVIDER_CONFIG_FILE;
    }
    this.child = spawn(execBin, [this.zcodePath, 'app-server', '--mode', this.permissionMode], {
      windowsHide: true,
      stdio: ['pipe', 'pipe', 'pipe'],
      cwd: this.cwd,
      env: spawnEnv,
    });

    this.child.stdout.on('data', (data) => this._onData(data));
    this.child.stderr.on('data', (data) => {
      // 先脱敏，再分别进入有限预览与完整落盘日志（两者都不存原始凭据）。
      const text = redactStderrSecrets(data.toString());
      this._stderr += text;
      if (this._stderr.length > STDERR_PREVIEW_LIMIT) this._stderr = this._stderr.slice(-STDERR_PREVIEW_LIMIT);
      this._appendStderrLog(text);
    });
    // 追加模式下的轮次分隔标记（托管续聊同一数据根跨轮追加，不覆盖历史证据）。
    this._appendStderrLog(`[zcode-app-server stderr log ${new Date().toISOString()} pid=${this.child.pid}]\n`);
    this.child.on('exit', (code) => {
      this._exited = true;
      this._exitCode = code;
      this._state = 'exited';
      for (const [id, p] of this.pending) {
        clearTimeout(p.timeout);
        p.reject(new Error(`app-server exited (code=${code}) while waiting for ${id}`));
      }
      this.pending.clear();
    });

    // Wait for storageReady. A dead child will never become ready, so the loop
    // checks for exit first: an instant provider-config exit must surface as the
    // real cause, not hide behind a generic 30s timeout.
    const readyDeadline = Date.now() + 30000;
    while (!this._storageReady && Date.now() < readyDeadline && !this._exited) {
      await new Promise(r => setTimeout(r, 200));
    }
    if (!this._storageReady) {
      const prov = this.providerConfigEvidence || {};
      const provText = prov.source ? `provider config: ${prov.source}`
        : `provider config gap: ${prov.gap || 'unknown'}`;
      // 末尾 400 字符只是预览；完整脱敏 stderr 见落盘日志（错误信息给出路径）。
      const logNote = this.stderrLogPath ? `; full stderr log: ${this.stderrLogPath}` : '';
      if (this._exited) {
        throw new Error(`app-server exited (code=${this._exitCode}) before storageReady; `
          + `stderr: ${this._stderr.slice(-400).trim() || '(empty)'}; ${provText}${logNote}`);
      }
      throw new Error(`app-server did not reach storageReady within 30s; `
        + `stderr: ${this._stderr.slice(-400).trim() || '(empty)'}; ${provText}${logNote}`);
    }
    if (this.configureAccount) {
      const snapshot = this.configureAccount(this._builtinProviderConfigFile);
      await this._request('provider/updateAccountConfig', snapshot, 15000);
    }

    // Managed resume path: no session/create, no reasoning-tier negotiation — the
    // existing session already carries its own model/tier. Identity is verified by
    // the echoed sessionId; when the build does not echo it, existence is verified
    // by a session/messages readback. A server-side miss surfaces as an error
    // containing session_not_found — never guessed around.
    if (this.resumeSessionId) {
      let resumeResult;
      try {
        resumeResult = await this._request('session/resume', {
          sessionId: this.resumeSessionId,
          workspace: { workspacePath: this.cwd, workspaceKey: this.cwd },
        }, 90000);
      } catch (e) {
        const msg = String((e && e.message) || JSON.stringify(e) || e);
        throw new Error(`E_NATIVE_SESSION_RESUME_FAILED: ${msg.slice(0, 400)}`);
      }
      this.resumed = true;
      const echoed = resumeResult?.session?.sessionId || null;
      if (echoed && echoed !== this.resumeSessionId) {
        throw new Error(`E_NATIVE_SESSION_RESUME_FAILED: server returned a different `
          + `sessionId (${echoed}) than requested (${this.resumeSessionId})`);
      }
      if (!echoed) {
        try {
          await this._request('session/messages', { sessionId: this.resumeSessionId }, 20000);
        } catch (e) {
          throw new Error(`E_NATIVE_SESSION_RESUME_FAILED: session/messages readback failed `
            + `(${String((e && e.message) || e).slice(0, 200)})`);
        }
      }
      this.sessionId = this.resumeSessionId;
      this._recordSessionConfig(resumeResult);
      if (!this.reasoningLevel) {
        this.reasoningLevel = resumeResult?.session?.model?.options?.reasoningLevel
          || this.actualThoughtLevel || null;
        if (!this.reasoningLevel) {
          const history = await this._request('session/messages', {sessionId: this.sessionId}, 20000);
          for (const message of [...(history?.messages || [])].reverse()) {
            const selection = message.info?.metadata?.inputIntent?.modelSelection;
            if (selection?.modelId === this.modelId && selection?.providerId === this.providerId
              && typeof selection.options?.reasoningLevel === 'string') {
              this.reasoningLevel = selection.options.reasoningLevel;
              this.reasoningInjection = {requested: 'product_default', injected: this.reasoningLevel,
                why: 'preserved from the native session input history'};
              break;
            }
          }
        }
      }
      this.resumeEvidence = {
        requested: this.resumeSessionId,
        echoedSessionId: echoed,
        verified: echoed ? 'session_id_echo' : 'messages_readback',
      };
      this.nativeProjectPath = resumeResult?.session?.workspace?.workspacePath || null;
      return resumeResult;
    }

    // Flash requires a tier. Supply its configured default on the first
    // create and every send. The resume branch above keeps the session's tier.
    const useFlashDefault = !this.reasoningLevel && this.modelId.toLowerCase() === 'glm-5.3-flash';
    if (useFlashDefault) this.reasoningLevel = 'high';

    // Other models retain their native default and the reasoning-tier fallback below.
    let createResult;
    const createPayload = () => ({
      workspace: { workspacePath: this.cwd, workspaceKey: this.cwd },
      model: {
        providerId: this.providerId,
        modelId: this.modelId,
        options: this._modelOptions(),
      },
    });
    try {
      createResult = await this._request('session/create', createPayload(), 90000);
      if (this.reasoningLevel) {
        this.reasoningInjection = {
          requested: this.reasoningRequested ? this.reasoningLevel : 'product_default',
          injected: this.reasoningLevel,
          why: useFlashDefault ? 'Guanjia default for new GLM-5.3-Flash sessions'
            : 'caller asked for this tier explicitly',
        };
      } else {
        this.reasoningInjection = { requested: 'product_default', injected: null,
          why: 'server accepted the session without a reasoning tier' };
      }
    } catch (e) {
      const msg = String((e && e.message) || JSON.stringify(e) || e);
      if (this.reasoningLevel || !/reasoning level is required/i.test(msg)) throw e;
      const tiers = lookupReasoningTiers({
        modelId: this.modelId, builtinConfigFile: this._builtinProviderConfigFile,
      });
      const chosen = tiers ? pickCheapestReasoningTier(tiers.values) : null;
      if (!chosen) {
        throw new Error(`${msg} — could not resolve declared tiers from `
          + `${this._builtinProviderConfigFile || 'no readable builtin provider config'}`);
      }
      this.reasoningLevel = chosen;
      this.reasoningInjection = {
        requested: 'product_default', injected: chosen, availableTiers: tiers.values,
        tierRule: tiers.matchedRule, tierSource: String(this._builtinProviderConfigFile).replace(/\\/g, '/'),
        serverMessage: msg.slice(0, 200),
        why: 'ZCode requires an explicit reasoning tier; cheapest declared tier chosen so the cost is not silently raised',
      };
      createResult = await this._request('session/create', createPayload(), 90000);
    }

    if (createResult?.session?.sessionId) {
      this.sessionId = createResult.session.sessionId;
    }
    this.nativeProjectPath = createResult?.session?.workspace?.workspacePath || null;
    // Read back the actual configuration, model, provider and thinking level from
    // the ZCode app-server (evidence of what really runs, not what we requested).
    this._recordSessionConfig(createResult);
    return createResult;
  }

  _recordSessionConfig(result) {
    const settings = result?.settings;
    const selection = result?.session?.model || settings?.model?.current;
    const thought = settings?.thoughtLevel;
    this.actualModel = selection?.modelId || null;
    this.actualProvider = selection?.providerId || null;
    this.actualThoughtLevel = selection?.options?.reasoningLevel
      || (typeof thought === 'string' ? thought : thought?.current) || null;
    this.actualPermissionMode = settings?.permission?.mode || settings?.mode?.current || result?.session?.mode || null;
    this.actualSettings = settings || null;
  }

  async setPermissionMode() {
    const result = await this._request('session/setMode', {
      sessionId: this.sessionId, mode: this.permissionMode,
    }, 20000);
    this._recordSessionConfig(result);
    return this.actualPermissionMode === this.permissionMode;
  }

  _onData(data) {
    this.buffer += this._decoder.write(data);
    let idx;
    while ((idx = this.buffer.indexOf('\n')) >= 0) {
      const line = this.buffer.slice(0, idx);
      this.buffer = this.buffer.slice(idx + 1);
      const trimmed = line.trim();
      if (!trimmed) continue;
      let msg;
      try { msg = JSON.parse(trimmed); } catch { continue; }
      if (typeof this.onEvent === 'function') this.onEvent(msg);

      // startup/storageState
      if (msg.method === 'startup/storageState') {
        if (msg.params?.phase === 'ready') this._storageReady = true;
        continue;
      }

      // Server→client requests (method + id, no result/error)
      if (msg.method && msg.id && msg.result === undefined && msg.error === undefined) {
        this._handleServerRequest(msg);
        continue;
      }

      // Responses to our requests
      if (msg.id && (msg.result !== undefined || msg.error !== undefined)) {
        const p = this.pending.get(msg.id);
        if (p) {
          clearTimeout(p.timeout);
          this.pending.delete(msg.id);
          if (msg.error) p.reject(msg.error);
          else p.resolve(msg.result);
        }
        continue;
      }

      // Events
      if (msg.method) {
        this.eventLog.push({ method: msg.method, params: msg.params, time: Date.now() });
        // 流式监控：每收到一个事件刷新 lastTurnEventAt（worker 还活着在输出）
        this._lastTurnEventAt = Date.now();

        if (msg.method === 'computer-use/operation-event') {
          const kind = msg.params?.kind;
          const turnId = msg.params?.turnId;
          const eventSessionId = msg.params?.sessionId;
          const isForeignSession = Boolean(eventSessionId && this.sessionId && eventSessionId !== this.sessionId);

          if (!isForeignSession) {
            if (kind === 'turn-started') {
              this.currentTurnId = turnId;
              if (this._onTurnStarted) this._onTurnStarted(turnId);
            } else if (kind === 'turn-completed') {
              this.turnIds.push(turnId);
              if (this._onTurnCompleted) this._onTurnCompleted(turnId);
            } else if (kind === 'turn-failed') {
              this.turnIds.push(turnId);
              this._failedTurnIds.add(turnId);
              if (this._onTurnCompleted) this._onTurnCompleted(turnId, true);
            }
          }
        }

        // Potential waiting_input events
        if (msg.method === 'session/event' && msg.params) {
          const ptype = msg.params.type || msg.params.kind;
          if (ptype === 'permission_request' || ptype === 'ask_user_question' || ptype === 'waiting_input') {
            if (this._onWaitingInput) this._onWaitingInput(msg.params);
          }
        }
      }
    }
  }

  _handleServerRequest(msg) {
    if (msg.method === 'interaction/requestProviderRuntimeHeaders' && this.providerRuntimeAuth) {
      let result;
      try {
        result = this.providerRuntimeAuth(msg.params, this.sessionId);
      } catch {
        result = {headersApplied: false, errorMessage: 'ZCode Start Plan 账号或权益无法重新核验'};
      }
      this._send({id: msg.id, result});
      return;
    }
    if (msg.method === 'session/requestRuntimePreferences') {
      // Extract sessionId from the request params
      if (msg.params?.sessionId && !this.sessionId) {
        this.sessionId = msg.params.sessionId;
      }
      // Answer immediately with runtime preferences
      this._send({
        id: msg.id,
        result: {
          nativeSearchEnhancementsEnabled: true,
          memoryEnabled: false,
          askUserQuestionAutoResolutionEnabled: false,
          modelContextBudgetStrategy: 'preflight-v1',
        },
      });
      return;
    }

    if (msg.method === 'interaction/requestPermission') {
      // app-server mode has no interactive user to approve tool calls.
      // Under the default full-access profile the controller auto-allows every
      // permission request so Bash/Write/etc. don't get rejected.
      // Result schema is STRICT (Zod .strict()): only {decision, reason,
      // modifiedInput, permissionUpdates}. Extra keys (optionId, response)
      // are rejected → treated as deny. decision enum: allow|deny|escalate|modify.
      //
      // When the caller chose restricted / confirm-before-change, auto-allowing
      // here would silently upgrade their choice back to full access. There is no
      // interactive operator in a headless worker, so the honest answer is
      // deny-with-reason (the product then reports what it needs) — never a fake
      // approval and never a pretend "user confirmed".
      const editAllowed = this.permissionAccess === 'accept-edits' && projectEdit(msg.params, this.cwd);
      if (!this.autoApprovePermissions && !editAllowed) {
        this.permissionDenials = (this.permissionDenials || 0) + 1;
        this._send({
          id: msg.id,
          result: {
            decision: 'deny',
            reason: `restricted permission profile (${this.permissionAccess}): headless worker must not auto-approve tool use; needs explicit operator approval`,
          },
        });
        return;
      }
      this._send({
        id: msg.id,
        result: {
          decision: 'allow',
          reason: editAllowed ? 'project file edit authorized by accept-edits profile'
            : 'controller auto-approve (headless worker, full-access profile)',
        },
      });
      return;
    }

    if (msg.method === 'interaction/requestUserInput') {
      // No interactive user in headless mode; return empty so the turn
      // proceeds instead of hanging on a prompt.
      this._send({ id: msg.id, result: { response: '', cancelled: true } });
      return;
    }

    if (msg.method === 'interaction/requestOfficialMcpAuthHeaders') {
      this._send({ id: msg.id, error: { code: -32001, message: 'unsupported' } });
      return;
    }

    // Unknown server request — log it, answer with error
    this._send({ id: msg.id, error: { code: -32601, message: `unknown method: ${msg.method}` } });
  }

  _send(obj) {
    if (this.child && !this._exited) {
      this.child.stdin.write(JSON.stringify(obj) + '\n');
    }
  }

  _request(method, params, timeoutMs = 15000) {
    return new Promise((resolve, reject) => {
      const id = `c-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
      const timeout = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`Request ${method} (id=${id}) timed out after ${timeoutMs}ms`));
      }, timeoutMs);
      this.pending.set(id, { resolve, reject, timeout });
      this._send({ method, id, params });
    });
  }

  /**
   * Build the model `options` payload. When no tier was requested the key is
   * omitted entirely (not `null`, not 'max') so ZCode's own product default is
   * what actually runs — readback then tells us what that was.
   */
  _modelOptions() {
    return this.reasoningLevel ? { reasoningLevel: this.reasoningLevel } : {};
  }

  /**
   * Switch the active model on this adapter.
   * The next sendTurn will use the new modelId in the session/send options.
   * ZCode app-server accepts modelId in options on session/create and per-send;
   * no session restart needed — modelId is read fresh each sendTurn.
   * @param {string} modelId
   * @param {object} [opts] - { reasoningLevel? }
   * @returns {Promise<{ok, oldModel, newModel, reason}>}
   */
  async switchModel(modelId, opts = {}) {
    if (!modelId) return { ok: false, reason: 'modelId required' };
    const oldModel = this.modelId;
    this.modelId = modelId;
    if (opts.reasoningLevel != null && opts.reasoningLevel !== 'product_default') {
      this.reasoningLevel = opts.reasoningLevel;
      this.reasoningRequested = true;
    }
    return { ok: true, oldModel, newModel: modelId, reason: 'runtime-switch' };
  }

  /** Send a message and wait for the turn to complete, then return the assistant reply. */
  async sendTurn(content, attachments) {
    if (!this.sessionId) throw new Error('No active session');
    if (!this.isAlive()) throw new Error('app-server process is not alive');

    // Record the message baseline (count of messages before this turn) so the
    // reply slice only contains this turn's new messages. The baseline must be
    // verified before sending: an unreadable baseline aborts with
    // E_NATIVE_BASELINE_UNVERIFIED rather than guessing a slice offset.
    const baselineResult = await this._request('session/messages', { sessionId: this.sessionId }, 15000);
    if (!Array.isArray(baselineResult?.messages)) throw new Error('E_NATIVE_BASELINE_UNVERIFIED');
    const baselineCount = baselineResult.messages.length;

    // Capture the turn-completed event index BEFORE sending. The server can
    // complete the turn before our session/send RPC ack arrives (race window:
    // turn-completed hits the wire, _onData pushes turnIds, then the send RPC
    // resolves). A baseline taken after the await would already include the new
    // turn, making the while-loop predicate `turnIds.length <= turnIndex`
    // immediately true with the wrong turn. Capturing before the send keeps any
    // turnIds push observable as growth.
    const turnIndexBeforeSend = this.turnIds.length;
    const eventIndexBeforeSend = this.eventLog.length;

    // Send the message
    const sendParams = {
      sessionId: this.sessionId,
      content,
      modelSelection: {
        providerId: this.providerId,
        modelId: this.modelId,
        options: this._modelOptions(),
      },
    };
    if (attachments && attachments.length > 0) {
      sendParams.attachments = attachments;
    }

    const sendResult = await this._request('session/send', sendParams, 15000);
    if (!sendResult.accepted) {
      const error = new Error(`session/send not accepted: ${JSON.stringify(sendResult)}`);
      error.requestAccepted = sendResult.accepted;
      error.nativeError = sendResult.error || sendResult;
      if (sendResult.turnId || this.turnIds.length > turnIndexBeforeSend ||
          this.eventLog.slice(eventIndexBeforeSend).some(event => event.params?.sessionId === this.sessionId
            && (event.params.turnId || String(event.params.kind || '').startsWith('permission.')))) {
        error.requestAccepted = undefined;
      }
      throw error;
    }

    // NO task-level time limits. Long silence only marks _state='unresponsive'
    // (visible in getDiagnostics) so the daemon can observe "alive but not
    // producing events" — it never throws and never kills a healthy long task.
    // The Promise settles only on (a) a natural turn-completed/turn-failed event,
    // (b) child exit (this._exited), (c) an explicit stop flag (this._stopped),
    // or (d) explicit kill (this._state==='exited'). The while-loop must check the
    // exit/stop/kill conditions every iteration, otherwise it hangs forever when
    // the child dies or the caller stops/kills. The turnIndexBeforeSend baseline
    // keeps a turn that completed DURING the send RPC observable (turnIds will
    // have grown above it).
    let lastEventAt = Date.now();
    this._state = 'running';
    this._stopped = false;
    while (sendResult.turnId ? !this.turnIds.slice(turnIndexBeforeSend).includes(sendResult.turnId)
                            : this.turnIds.length <= turnIndexBeforeSend) {
      // Settle immediately on child exit, explicit stop, or kill.
      if (this._exited || this._state === 'exited') {
        throw new Error(`app-server exited (code=${this._exitCode}) before turn completed`);
      }
      if (this._stopped) {
        throw new Error('Turn cancelled by stopTurn');
      }
      // refresh lastEventAt if we received any event since last check
      if (this._lastTurnEventAt && this._lastTurnEventAt > lastEventAt) {
        lastEventAt = this._lastTurnEventAt;
        if (this._state === 'unresponsive') this._state = 'running';
      }
      const idleMs = Date.now() - lastEventAt;
      if (idleMs > 600000) {
        // Monitor only — do NOT throw. Mark unresponsive so the daemon can
        // observe and decide (stopTurn/kill are the explicit exits).
        if (this._state !== 'unresponsive') {
          this._state = 'unresponsive';
          process.stderr.write(`[zcode] idle ${Math.round(idleMs/1000)}s — monitoring only, NOT throwing\n`);
        }
      }
      await new Promise(r => setTimeout(r, 500));
    }

    this._state = 'idle';
    // Trust the turnId returned by session/send — that is the server's explicit
    // association of its completion to OUR send. Do NOT take turnIds[length-1]
    // blindly: a FOREIGN turn-completed event arriving between our send and our
    // check would be the last element and pollute our result. If sendResult.turnId
    // is absent (older servers), fall back to the first NEW turnId past
    // turnIndexBeforeSend that is not in failedTurnIds.
    let completedTurnId = sendResult.turnId || null;
    if (!completedTurnId) {
      const newTurnIds = this.turnIds.slice(turnIndexBeforeSend)
        .filter(id => !this._failedTurnIds.has(id));
      completedTurnId = newTurnIds[0] || this.turnIds[turnIndexBeforeSend] || null;
    }

    const turnFailed = this._failedTurnIds.has(completedTurnId);

    // Fetch messages and extract only new assistant text. Retry WITH catch: a
    // transient session/messages timeout right after a heavy turn must not
    // discard a dispatch whose turn has genuinely completed.
    let msgsResult = null;
    for (let attempt = 0; attempt < 6; attempt++) {
      try {
        msgsResult = await this._request('session/messages', { sessionId: this.sessionId }, 30000);
      } catch (e) {
        msgsResult = null;
        process.stderr.write(`[zcode] session/messages attempt ${attempt + 1} failed: ${String(e && e.message || e)}\n`);
      }
      if (msgsResult?.messages?.length > baselineCount) break;
      await new Promise(r => setTimeout(r, 1500));
    }

    const allMessages = msgsResult?.messages || [];
    const newMessages = allMessages.slice(baselineCount);

    // Native timeline separates tool-call progress and the final assistant
    // response. Match this turn's anchor; do not concatenate progress or a
    // foreign turn into the final reply used by independent acceptance.
    const assistantMessages = newMessages.filter(msg => msg.info?.role === 'assistant'
      && (!msg.info?.anchor?.turnId || msg.info.anchor.turnId === completedTurnId)
      && !msg.info?.synthetic && msg.info?.semantics?.kind !== 'timeline_event');
    const finals = assistantMessages.filter(msg => ['stop', 'end_turn', 'completed'].includes(msg.info?.finish)
      && !(msg.parts || []).some(part => part.type === 'tool'));
    const finalMessage = finals.at(-1) || assistantMessages.filter(msg => !msg.info?.finish
      && !(msg.parts || []).some(part => part.type === 'tool')).at(-1);
    const assistantTexts = (finalMessage?.parts || [])
      .filter(part => part.type === 'text' && !part.synthetic && part.text).map(part => part.text);
    const nativeError = assistantMessages.findLast(message => message.info?.error)?.info.error || null;
    const cancelled = nativeError?.data?.code === 'model_request_cancelled'
      || nativeError?.data?.turnResult === 'cancelled';

    const replyText = assistantTexts.join('\n');
    const replyComplete = Boolean(finalMessage && replyText.length && !turnFailed && !nativeError);
    return {
      turnId: completedTurnId,
      // Surface the native session identity in the turn result: the app-server
      // has held this.sessionId all along (session/create, session/messages,
      // session/stop), and the daemon needs it to persist nativeSessionId for
      // managed continuation. Omitting it would persist nativeSessionId=null.
      conversationId: this.sessionId,
      nativeSessionId: this.sessionId,
      accepted: Boolean(sendResult.accepted && !turnFailed && !nativeError && assistantTexts.length),
      stopReason: cancelled ? 'cancelled' : nativeError || turnFailed ? 'error' : assistantTexts.length ? 'end_turn' : 'unknown',
      nativeError,
      stateRevision: sendResult.stateRevision,
      reply: replyText,
      replyComplete,
      replySource: 'result',
      partialReply: !replyComplete && replyText.length > 0,
      streamChars: replyText.length,
      projectPath: finalMessage?.info?.path?.cwd || null,
      replyEvidence: {messageId: finalMessage?.info?.id || null,
        turnId: finalMessage?.info?.anchor?.turnId || completedTurnId,
        finish: finalMessage?.info?.finish || null, source: 'session/messages'},
      newMessageCount: newMessages.length,
      totalMessageCount: allMessages.length,
      // Report what session/create actually read back (the model/provider that
      // really ran), plus how the process was launched — not the adapter's own
      // requested defaults, which may differ from what the server accepted.
      effectiveConfig: {
        modelId: finalMessage?.info?.model?.modelId || this.actualModel || null,
        providerId: finalMessage?.info?.model?.providerId || this.actualProvider || null,
        reasoningRequested: this.reasoningRequested ? this.reasoningLevel : 'product_default',
        reasoningInjected: this.reasoningLevel || null,
        reasoningInjection: this.reasoningInjection || {
          requested: this.reasoningRequested ? this.reasoningLevel : 'product_default',
          injected: this.reasoningLevel || null,
          why: 'not recorded — session/create evidence missing',
        },
        thoughtLevelReadBack: finalMessage?.info?.model?.options?.reasoningLevel ?? this.actualThoughtLevel ?? null,
        permissionMode: this.actualPermissionMode ?? null,
        permissionRequested: this.permissionMode,
        permissionAccess: this.permissionAccess,
        providerConfig: this.providerConfigEvidence || null,
      },
    };
  }

  async getSessionMessages() {
    if (!this.sessionId) return null;
    return this._request('session/messages', { sessionId: this.sessionId }, 10000);
  }

  async stopTurn() {
    // User-initiated stop is an explicit exit. ZCode is a long-connection backend
    // (one process shared across turns), so stopTurn sends a session/stop RPC
    // rather than killing the child. It does NOT locally reject the pending
    // sendTurn promise: let sendTurn settle from the native terminal event, since
    // a local rejection would only prove that observation stopped, not execution.
    // confirmation_type is 'adapter_stop_request_sent' (a stop request was
    // dispatched; process-tree exit is not verified because the process is shared
    // across turns). raw_facts reflects that no process kill was attempted.
    const child = this.child;
    const pid = child ? child.pid : null;
    const aliveBeforeStop = child ? !child.killed : false;
    let rpcResult = null;
    let rpcFailed = false;
    if (this.sessionId) {
      try {
        rpcResult = await this._request('session/stop', { sessionId: this.sessionId }, 5000);
      } catch {
        rpcResult = null;
        rpcFailed = true;
      }
    } else {
      rpcFailed = true;
    }
    // RPC success requires POSITIVE confirmation, not just absence of failure.
    // {accepted:true} or {} are NOT sufficient — must have success===true or stopped===true.
    const isRpcSuccess = !rpcFailed && rpcResult && !rpcResult.error
      && (rpcResult.success === true || rpcResult.stopped === true);
    const stopped = !!isRpcSuccess;
    const confirmationType = isRpcSuccess
      ? (this._isLongConnection ? 'adapter_stop_request_sent' : 'process_tree_exit_and_writes_stopped')
      : 'stop_unconfirmed';
    return {
      stopped,
      requestAcknowledged: !rpcFailed && rpcResult !== null,
      confirmation_type: confirmationType,
      raw_facts: {
        pid,
        alive_before_stop: aliveBeforeStop,
        terminated_processes: [], // long-connection: we didn't kill the child
        pid_gone: !child ? true : !aliveBeforeStop, // we didn't kill, so pid state is unchanged
        writes_stopped: stopped,
        rpc_result: rpcResult,
        rpc_failed: rpcFailed,
      },
    };
  }

  kill() {
    // Mark state so getDiagnostics reflects the kill.
    this._state = 'exited';
    this._exited = true;
    if (this.child) {
      try { this.child.kill(); } catch {}
    }
  }

  getDiagnostics() {
    return {
      zcodePath: this.zcodePath,
      cwd: this.cwd,
      providerId: this.providerId,
      modelId: this.modelId,
      reasoningLevel: this.reasoningLevel,
      // requested-vs-injected must be auditable: null + reasoningRequested=false means
      // "product default, we sent nothing", which is a different fact than "max".
      reasoningRequested: this.reasoningRequested === true,
      permissionMode: this.permissionMode,
      permissionAccess: this.permissionAccess,
      autoApprovePermissions: this.autoApprovePermissions === true,
      permissionDenials: this.permissionDenials || 0,
      sessionId: this.sessionId,
      turnIds: this.turnIds,
      currentTurnId: this.currentTurnId,
      alive: this.isAlive(),
      state: this._state,
      lastTurnEventAt: this._lastTurnEventAt,
      idleMs: this._lastTurnEventAt ? Date.now() - this._lastTurnEventAt : null,
      exited: this._exited,
      exitCode: this._exitCode,
      eventCount: this.eventLog.length,
      stderrTail: this._stderr.slice(-500),
      // 预览不得替代完整日志——完整脱敏 stderr 以 stderrLogPath 落盘文件为准。
      stderrLogPath: this.stderrLogPath,
      stderrLogBytes: this._stderrBytes,
      stderrPreviewLimit: STDERR_PREVIEW_LIMIT,
      stderrLogError: this._stderrLogError,
    };
  }
}
