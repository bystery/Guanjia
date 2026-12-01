import { QoderSDKAdapter } from '../bridges/qoder_sdk_qodercn.mjs';
import { runQoderTurn } from './qoder_turn_common.mjs';

await runQoderTurn({
  route: 'qoder_cn',
  AdapterClass: QoderSDKAdapter,
  runtimeEnvVar: 'GUANJIA_QCN_RUNTIME',
  authFilename: 'auth.v1.dat',
});
