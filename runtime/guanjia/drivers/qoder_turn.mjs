import { QoderSDKAdapter } from '../bridges/qoder_sdk_qoder.mjs';
import { runQoderTurn } from './qoder_turn_common.mjs';

await runQoderTurn({
  route: 'qoder',
  AdapterClass: QoderSDKAdapter,
  runtimeEnvVar: 'GUANJIA_Q_RUNTIME',
  nativeProfileOnly: true,
});
