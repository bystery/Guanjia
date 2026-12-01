import { QoderSDKAdapter } from '../bridges/qoder_sdk_workcn.mjs';
import { runQoderTurn } from './qoder_turn_common.mjs';

await runQoderTurn({
  route: 'qoderwork_cn',
  AdapterClass: QoderSDKAdapter,
  runtimeEnvVar: 'GUANJIA_QW_CLI',
  authFilename: 'auth-v2.dat',
  standaloneCli: true,
});
