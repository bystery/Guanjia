import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { arch, platform, version } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { readCredential } from '../bridges/zcode_credentials.mjs';
import { readDeviceMid, storeIdentityDigest } from './zcode_quota.mjs';

const digest = value => createHash('sha256').update(value).digest('hex');

export function startPlanHost(cfg) {
  const grant = cfg.startPlan;
  if (!grant) return {};
  const family = /^account:(zai|bigmodel)-start-plan$/.exec(cfg.providerId)?.[1];
  const credentials = join(cfg.dataBaseDir, '.zcode', 'v2', 'credentials.json');
  const readToken = () => {
    if (!family || !Number.isFinite(grant.expiresAt) || Date.now() >= grant.expiresAt || !cfg.identityDigest) {
      throw new Error('ZCode Start Plan 账号或权益已变化');
    }
    const store = JSON.parse(readFileSync(credentials, 'utf8'));
    const credentialFamily = readCredential(store['oauth:active_provider']);
    const routeFamily = credentialFamily === 'zai_cn' ? 'zai' : credentialFamily;
    if (routeFamily !== family || storeIdentityDigest(store) !== cfg.identityDigest) {
      throw new Error('ZCode Start Plan 账号平台不匹配');
    }
    const token = readCredential(store.zcodejwttoken);
    if (!token) throw new Error('ZCode Start Plan 缺少原生登录凭据');
    return token;
  };
  const originalToken = digest(readToken());
  const { device, warnings } = readDeviceMid(join(dirname(credentials), 'telemetry-state.json'), grant.deviceStatePath);
  if (warnings.length) console.error(JSON.stringify({ warnings }));
  if (!device || !/^\d+(?:\.\d+){1,3}$/.test(grant.version)) {
    throw new Error('ZCode Start Plan 缺少本机产品版本或设备信息');
  }
  return {
    configureAccount(builtin) {
      const path = resolve(builtin);
      const document = JSON.parse(readFileSync(path, 'utf8'));
      const rules = document.config.providerConfigRules.providerRules;
      const provider = rules.find(row => row.providerId === cfg.providerId);
      const access = provider?.config?.access;
      const knownModel = rules.some(row => {
        const config = row.config;
        return config?.builtinModelIds?.includes(cfg.model) &&
          (row.providerId === cfg.providerId ||
           ([`account:${family}-individual-coding-plan`, `account:${family}-team-coding-plan`].includes(row.providerId) &&
            config.access?.type === 'zhipu-account' && config.access.accountType === family));
      });
      const personal = JSON.parse(readFileSync(cfg.personalProviderConfigFile, 'utf8'));
      const overrides = personal.config?.providerConfigRules?.providerRules || [];
      if (!Number.isInteger(document.revision) || access?.type !== 'zhipu-account' ||
          access.mode !== 'start-plan' || access.accountType !== family ||
          provider.config.api?.type !== 'anthropic-messages' ||
          provider.config.api.baseUrl !== 'https://zcode.z.ai/api/v1/zcode-plan/anthropic' ||
          overrides.some(row => row.providerId === cfg.providerId && (row.config?.api || row.config?.access)) ||
          !knownModel || digest(readToken()) !== originalToken) {
        throw new Error('当前 ZCode CLI 未声明该 Start Plan 原生模型，或配置/登录态已变化');
      }
      return {
        revision: 'guanjia:' + digest(JSON.stringify([cfg.providerId, cfg.model, grant.expiresAt])),
        basedOnZCodeBuiltinRevision: 'zcode-builtin:' + document.revision + ':' + digest(path),
        providers: {[cfg.providerId]: {access: {type: 'zhipu-account', entitled: true}, builtinModelIds: [cfg.model]}},
        states: {[cfg.providerId]: {availability: 'available', entitled: true, current: true}},
      };
    },
    providerRuntimeAuth(params, sessionId) {
      if (params?.reason === 'captcha-retry') {
        return {headersApplied: false, errorMessage: 'ZCode 要求在原生客户端完成验证'};
      }
      if (!sessionId || params?.sessionId !== sessionId || params.providerId !== cfg.providerId ||
          params.modelSelection?.providerId !== cfg.providerId || params.modelSelection?.modelId !== cfg.model ||
          params.accountAccess?.type !== 'zhipu-account' || params.accountAccess.mode !== 'start-plan' ||
          params.accountAccess.accountType !== family) {
        return {headersApplied: false, errorMessage: 'ZCode 原生授权请求与当前会话或模型不匹配'};
      }
      const token = readToken();
      if (digest(token) !== originalToken) return {headersApplied: false, errorMessage: 'ZCode 登录状态已变化'};
      const locale = Intl.DateTimeFormat().resolvedOptions();
      return {headersApplied: true, requestAuth: {apiKey: token, headers: {
        'HTTP-Referer': 'https://zcode.z.ai', 'User-Agent': 'ZCode/' + grant.version,
        'X-ZCode-App-Version': grant.version, 'X-Platform': platform() + '-' + arch(),
        'X-Device-Mid': device, 'X-Client-Language': locale.locale, 'X-Client-Timezone': locale.timeZone,
        'X-Os-Category': platform() === 'win32' ? 'windows' : platform(), 'X-Os-Version': version(),
      }}};
    },
  };
}
