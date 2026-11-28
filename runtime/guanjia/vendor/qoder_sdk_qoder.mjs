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
// Auth: desktop-snapshot source is a safeStorage v10 auth.v1.dat envelope
// (token/refreshToken/expiresAt top-level — same envelope as Qoder CN);
// 目录由账号池条目提供，本适配器从不拼宿主路径。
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

  // Spawn node with the worker runtime mjs, then the SDK flags.
  _spawnCli(sdkArgs, options) {
    const [nodeExe, runtimeMjs] = this.cliPath.split('|');
    return spawn(nodeExe, [runtimeMjs, ...sdkArgs], options);
  }
}
