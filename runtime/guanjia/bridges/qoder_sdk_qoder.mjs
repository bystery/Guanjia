// qoder_sdk_qoder.mjs — International Qoder desktop worker adapter over QoderSDKCore.

import { spawn } from 'child_process';
import { existsSync } from 'fs';
import { QoderSDKCore } from './qoder_sdk_core.mjs';

const DEFAULT_CLI = process.execPath + '|' + (process.env.GUANJIA_Q_RUNTIME || '');

const PROFILE = {
  defaultCli: DEFAULT_CLI,
  authProfile: 'qoder',
  identityLabel: 'Qoder',
  sdkVersion: '1.1.79',
  apiBase: 'https://openapi.qoder.sh',
  language: 'en',
  // Spawn with 'Auto' so CLI startup validation passes before free slots (e.g. hmodel) sync via get_models
  safeSpawnModel: 'Auto',
};

// Match GUI worker identity env so free-tier model slots pass startup validation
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
