// qoder_sdk_qodercn.mjs — Qoder CN desktop worker adapter over QoderSDKCore.

import { spawn } from 'child_process';
import { existsSync } from 'fs';
import { QoderSDKCore } from './qoder_sdk_core.mjs';

const DEFAULT_CLI = process.execPath + '|' + (process.env.GUANJIA_QCN_RUNTIME || '');

const PROFILE = {
  defaultCli: DEFAULT_CLI,
  authProfile: 'qoder_cn',
  identityLabel: 'Qoder CN',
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