// qoder_sdk_workcn.mjs — QoderWork CN product adapter over the shared SDK core.
//
// Product identity (QoderWork CN 0.9.18): standalone CLI executable
// (qoderclicn.exe, SDK NDJSON protocol), launched directly:
// spawn(cliPath, sdkArgs). Default cliPath comes from GUANJIA_QW_CLI.
// Auth: isolated authDir inside native-accounts.
//
// Execution/session/protocol logic is the single shared copy in qoder_sdk_core.mjs:
// NDJSON control protocol, request_id-matched handshakes, fetch_job_token callbacks,
// result-sequence turn waiting, system/init gating, redacted raw I/O evidence log.
// No task-level deadline: long silence only marks state 'unresponsive' (monitoring,
// never auto-kill); a turn settles on native result / stopTurn / kill / child exit.
// stopTurn kills the whole child tree and returns pid_gone/writes_stopped evidence.

import { QoderSDKCore } from './qoder_sdk_core.mjs';

const DEFAULT_CLI = process.env.GUANJIA_QW_CLI || '';

const PROFILE = {
  defaultCli: DEFAULT_CLI,
  authProfile: 'qoderwork_cn',
  identityLabel: 'QoderWork',
  sdkVersion: '1.0.25',
};

export class QoderSDKAdapter extends QoderSDKCore {
  constructor(config) {
    super(config, PROFILE);
  }
}