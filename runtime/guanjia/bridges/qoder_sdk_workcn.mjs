// qoder_sdk_workcn.mjs — QoderWork CN CLI adapter over QoderSDKCore.

import { QoderSDKCore } from './qoder_sdk_core.mjs';

const DEFAULT_CLI = process.env.GUANJIA_QW_CLI || '';

const PROFILE = {
  defaultCli: DEFAULT_CLI,
  authProfile: 'qoderwork_cn',
  identityLabel: 'QoderWork CN',
  sdkVersion: '1.0.25',
};

export class QoderSDKAdapter extends QoderSDKCore {
  constructor(config) {
    super(config, PROFILE);
  }
}