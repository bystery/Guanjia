// qoder_sdk_qodercn.mjs — Qoder CN product adapter over the shared SDK core.
//
// Product identity (Qoder CN): no standalone qoderclicn.exe is installed.
// The real CLI/worker is the bundled worker runtime
//   resources/app.asar.unpacked/node_modules/@qoder-ai/qoder-cn-agent-sdk/dist/_worker/qoder-worker-runtime.obf.mjs
// so this adapter spawns [node, runtimePath, ...sdkArgs] and cliPath has the shape
// "nodeExe|runtimeMjs" (default: bundled node + GUANJIA_QCN_RUNTIME).
// Auth: isolated authDir inside native-accounts. CLI config root: ~/.qoder-cn (untouched).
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

const DEFAULT_CLI = process.execPath + '|' + (process.env.GUANJIA_QCN_RUNTIME || '');

const PROFILE = {
  defaultCli: DEFAULT_CLI,
  authProfile: 'qoder_cn',
  identityLabel: 'Qoder',
  sdkVersion: '1.0.56-alpha.6',
};

export class QoderSDKAdapter extends QoderSDKCore {
  constructor(config) {
    super(config, PROFILE);
  }

  // cliPath = "nodeExe|runtimeMjs": both parts must exist (runtime checked first).
  _checkCliExists() {
    const parts = this.cliPath.split('|');
    if (!existsSync(parts[1]) || !existsSync(parts[0])) {
      throw new Error(`Qoder CN worker runtime or node not found at ${this.cliPath}`);
    }
  }

  // Spawn node with the worker runtime mjs, then the SDK flags.
  _spawnCli(sdkArgs, options) {
    const [nodeExe, runtimeMjs] = this.cliPath.split('|');
    return spawn(nodeExe, [runtimeMjs, ...sdkArgs], options);
  }
}