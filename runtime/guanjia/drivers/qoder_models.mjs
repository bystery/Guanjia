import { pathToFileURL } from 'node:url';
import { QoderSDKAdapter as QoderCN } from '../bridges/qoder_sdk_qodercn.mjs';
import { QoderSDKAdapter as QoderWork } from '../bridges/qoder_sdk_workcn.mjs';
import { QoderSDKAdapter as QoderIntl } from '../bridges/qoder_sdk_qoder.mjs';

const ADAPTERS = { qoder_cn: QoderCN, qoderwork_cn: QoderWork, qoder: QoderIntl };

function requestModels(adapter, fetchStrategy, uid) {
  const id = adapter._sendControl('get_models', { fetchStrategy, ...(uid ? { uid } : {}) });
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      adapter._pendingControlResolve.delete(id);
      reject(new Error('catalog_timeout'));
    }, 8000);
    adapter._pendingControlResolve.set(id, response => {
      clearTimeout(timer);
      resolve(response?.subtype === 'success' ? response.response?.models : null);
    });
  });
}

export function modelRows(models) {
  if (!Array.isArray(models)) return [];
  return models.flatMap(model => {
    const key = model?.modelId || model?.value;
    if (typeof key !== 'string' || !key || key.length > 120) return [];
    const name = typeof model.displayName === 'string' && model.displayName.trim()
      ? model.displayName.trim().slice(0, 120) : key;
    const rate = Number.isFinite(model.priceFactor) && model.priceFactor >= 0 ? model.priceFactor : null;
    const efforts = Array.isArray(model.efforts) ? model.efforts.filter(value => typeof value === 'string') : [];
    if (model.supportsDisabled === true && !efforts.includes('disabled')) efforts.push('disabled');
    const contextWindows = Array.isArray(model.availableContextWindows)
      ? model.availableContextWindows.filter(value => Number.isSafeInteger(value) && value > 0) : [];
    // 全量收上游真实目录：isEnabled=false（额度 0）的模型照样可选，只以
    // enabled:false 作为微弱状态提示；selectable 恒 true，禁止从下拉隐藏。
    return [{ id: name, nativeId: key, name, enabled: model.isEnabled !== false, selectable: true, creditMultiplier: rate,
      efforts, contextWindows, ...(Number.isSafeInteger(model.defaultContextWindow) && model.defaultContextWindow > 0
        ? {contextWindow: model.defaultContextWindow} : {}) }];
  });
}

async function main(config) {
  const Adapter = ADAPTERS[config.product];
  if (!Adapter) throw new Error(`Unknown Qoder product: ${config.product}`);
  const adapter = new Adapter({
    cliPath: config.command.join('|'), cwd: config.cwd, configDir: config.profile || config.cwd,
    nativeProfile: Boolean(config.profile), authDir: config.authDir,
    modelId: 'Auto', permissionMode: 'accept_edits',
  });
  try {
    await adapter.start();
    // Bind the catalogue request to the same desktop identity as the SDK's
    // fetch_job_token callback. Warm that identity's native cache before refresh.
    const id = adapter._tokenData?.user?.id;
    const uid = typeof id === 'string' || typeof id === 'number' ? String(id) : null;
    if (uid) await requestModels(adapter, 'cache', uid);
    const models = modelRows(await requestModels(adapter, 'live', uid));
    return { models, reason: models.length ? null : 'empty' };
  } catch (error) {
    if (error?.code === 'E_ACCOUNT_AUTH_REQUIRED') return { models: [], reason: 'authentication' };
    return { models: [], reason: /timeout/i.test(String(error?.message)) ? 'timeout' : 'cli' };
  } finally {
    if (adapter._child) {
      try { await adapter.stopTurn(); } catch {}
    }
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    let input = '';
    for await (const chunk of process.stdin) input += chunk;
    console.log(JSON.stringify(await main(JSON.parse(input))));
  } catch {
    console.log(JSON.stringify({ models: [], reason: 'cli' }));
  }
}
