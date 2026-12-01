// qoder_sdk_qoder.mjs — international Qoder product adapter over the shared SDK core.
//
// Product identity (intl Qoder desktop): no standalone CLI is installed.
// The real CLI/worker is the bundled worker runtime
//   resources/app.asar.unpacked/node_modules/@qoder-ai/qoder-agent-sdk/dist/_worker/qoder-worker-runtime.obf.mjs
// (runtime-info.json: version 1.1.79-hotfix.18, build.site=global,
// productName=qodercli). It runs directly under node v22
// (`node <runtime> --version` => 1.1.79-hotfix.18), so this adapter spawns
// [node, runtimePath, ...sdkArgs] and cliPath has the shape "nodeExe|runtimeMjs"
// (default: bundled node + GUANJIA_Q_RUNTIME).
// Auth: 国际版仅网页 OAuth(qoder.com) 隔离登录 —— 凭据只认 nativeProfile
// 隔离目录里的原生 CLI 档案；桌面快照通道已剥离，本适配器无凭据文件解密分支。
// CLI config root: ~/.qoder (untouched). Openapi base: openapi.qoder.sh;
// SDK language env: en.
//
// Execution/session/protocol logic is the single shared copy in qoder_sdk_core.mjs:
// NDJSON control protocol, request_id-matched handshakes, fetch_job_token callbacks,
// result-sequence turn waiting, system/init gating, redacted raw I/O evidence log.
// No task-level deadline: long silence only marks state 'unresponsive' (monitoring,
// never auto-kill); a turn settles on native result / stopTurn / kill / child exit.
// stopTurn kills the whole child tree and returns pid_gone/writes_stopped evidence.

import { spawn } from 'child_process';
import { existsSync } from 'fs';
import { QoderSDKCore } from './qoder_sdk_core.mjs';

const DEFAULT_CLI = process.execPath + '|' + (process.env.GUANJIA_Q_RUNTIME || '');

const PROFILE = {
  defaultCli: DEFAULT_CLI,
  authProfile: 'qoder',
  identityLabel: 'Qoder',
  sdkVersion: '1.1.79', // intl Qoder 1.1.79-hotfix.18 @qoder-ai/qoder-agent-sdk
  apiBase: 'https://openapi.qoder.sh',
  language: 'en',
  // spawn 期用 Auto 过 CLI 启动模型校验，sendTurn 前经 set_model 切到目标模型：
  // 免费槽位（hmodel 等）只在目录同步完成后可见，spawn 期校验必拒（见 core
  // _spawnModelId 注释）。Auto 在 qoder 任何身份目录里都存在（默认模型槽位）。
  safeSpawnModel: 'Auto',
};

// App 桌面身份 env：worker 的模型目录同步与 --model 启动校验按客户端身份取模型集。
// CLI 默认身份（BUSINESS_PRODUCT=cli/SCENE=assistant）目录只有商业模型；app 身份与
// GUI daemon 同源取数（实测 18 行，含免费槽位 hmodel：priceFactor=0、isFree=true、
// tags=["free"]），`--model hmodel` 才能通过 "Invalid model" 校验真实派发。四个值与
// GUI 桌面进程给 worker 注入的 env 逐字一致（app.asar 实测：clientType=10、
// businessProduct/sessionType/scene 均 "app"）。
const APP_IDENTITY_ENV = {
  QODER_BUSINESS_PRODUCT: 'app',
  QODER_SCENE: 'app',
  QODER_SESSION_TYPE: 'app',
  QODER_CLIENT_TYPE: '10',
};

export class QoderSDKAdapter extends QoderSDKCore {
  constructor(config) {
    super(config, PROFILE);
  }

  // cliPath = "nodeExe|runtimeMjs": both parts must exist (runtime checked first).
  _checkCliExists() {
    const parts = this.cliPath.split('|');
    if (!existsSync(parts[1]) || !existsSync(parts[0])) {
      throw new Error(`Qoder worker runtime or node not found at ${this.cliPath}`);
    }
  }

  // Spawn node with the worker runtime mjs, then the SDK flags (app 身份 env 一并注入).
  _spawnCli(sdkArgs, options) {
    const [nodeExe, runtimeMjs] = this.cliPath.split('|');
    const env = { ...options.env, ...APP_IDENTITY_ENV };
    return spawn(nodeExe, [runtimeMjs, ...sdkArgs], { ...options, env });
  }
}
