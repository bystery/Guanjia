import { redactSecrets } from '../bridges/native_turn_files.mjs';
import { pathToFileURL } from 'node:url';
import { QoderSDKCore } from '../bridges/qoder_sdk_core.mjs';

const CATALOG_REQUEST_TIMEOUT_MS = 45000;

function requestModels(adapter) {
  const id = adapter._sendControl('get_models', { fetchStrategy: 'live' });
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      adapter._pendingControlResolve.delete(id);
      reject(new Error('catalog_timeout'));
    }, CATALOG_REQUEST_TIMEOUT_MS);
    adapter._pendingControlResolve.set(id, response => {
      clearTimeout(timer);
      if (response?.subtype === 'success' && Array.isArray(response.response?.models)) {
        resolve(response.response.models);
      } else {
        reject(new Error(redactSecrets(JSON.stringify(response))));
      }
    });
  });
}

function modelRows(models) {
  if (!Array.isArray(models)) return [];
  return models.flatMap(model => {
    const key = model?.modelId || model?.value;
    if (typeof key !== 'string' || !key) return [];
    const name = typeof model.displayName === 'string' && model.displayName.trim()
      ? model.displayName.trim() : key;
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
  const adapter = new QoderSDKCore({
    product: config.product, command: config.command, cwd: config.cwd, configDir: config.profile,
    modelId: 'Auto', permissionMode: 'accept_edits',
  });
  try {
    await adapter.start();
    const models = modelRows(await requestModels(adapter));
    return { models, reason: models.length ? null : 'empty' };
  } catch (error) {
    return { models: [], reason: error?.code || error?.name, error: redactSecrets(error?.stack || error) };
  } finally {
    if (adapter._child) await adapter.stopTurn();
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    let input = '';
    for await (const chunk of process.stdin) input += chunk;
    console.log(JSON.stringify(await main(JSON.parse(input))));
  } catch (error) {
    console.error(redactSecrets(error?.stack || error));
    process.exitCode = 1;
  }
}
