import { readFileSync } from 'node:fs';
import { createHash, randomUUID } from 'node:crypto';
import { dirname, join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { lookupReasoningTiers } from '../bridges/zcode_app_server.mjs';
import { readCredential } from '../bridges/zcode_credentials.mjs';

function userDigest(identity) {
  const profile = identity?.rawProfile && typeof identity.rawProfile === 'object' ? identity.rawProfile : identity;
  const user = profile?.user_id ?? profile?.id;
  return typeof user === 'string' && user ? createHash('sha256').update(user).digest('hex') : null;
}

function matchesUserIdentity(identity, digest) {
  const actual = userDigest(identity);
  return actual !== null && actual === digest;
}

export function storeIdentityDigest(store) {
  const family = readCredential(store['oauth:active_provider']);
  if (!['bigmodel', 'zai', 'zai_cn'].includes(family)) return null;
  return userDigest(JSON.parse(readCredential(store[`oauth:${family}:user_info`]) || '{}'));
}

export function matchesProfileIdentity(credentials, digest) {
  try {
    const store = JSON.parse(readFileSync(credentials, 'utf8'));
    return Boolean(digest && readCredential(store.zcodejwttoken)) && storeIdentityDigest(store) === digest;
  } catch {
    return false;
  }
}

function teamContext(store, family, account, warnings) {
  const base = family === 'zai' || family === 'zai_cn' ? 'https://api.z.ai' : 'https://bigmodel.cn';
  const prefix = 'project-key-location:v1:';
  const locations = new Map();
  for (const [key, value] of Object.entries(store)) {
    if (!key.startsWith(prefix)) continue;
    try {
      const [origin, region, uid, team, kind] = JSON.parse(decodeURIComponent(key.slice(prefix.length)));
      if (origin !== base || region !== family || uid !== account || kind !== 1 || !team) continue;
      const {organizationId, projectId} = JSON.parse(readCredential(value));
      if ([organizationId, projectId].every(id => typeof id === 'string' && /^[A-Za-z0-9_-]+$/.test(id))
          && team.organizationId === organizationId && team.projectId === projectId) {
        locations.set(JSON.stringify([organizationId, projectId]), {organizationId, projectId});
      }
    } catch (error) {
      warnings.push({ stage: 'team_context', reason: 'response_format', errorType: error?.name });
    }
  }
  if (locations.size > 1) warnings.push({ stage: 'team_context', reason: 'ambiguous_team_context' });
  return locations.size === 1 ? locations.values().next().value : null;
}

function epoch(value) {
  const number = Number(value);
  if (!Number.isFinite(number) || number <= 0) return null;
  const stamp = number < 1e12 ? number * 1000 : number;
  return Number.isFinite(new Date(stamp).getTime()) ? stamp : null;
}

function iso(value) {
  const stamp = epoch(value);
  return stamp == null ? null : new Date(stamp).toISOString();
}

function planBalance(payload, serverDate) {
  const data = payload?.data;
  const server = epoch(data?.server_time) ?? Date.parse(serverDate);
  if (Number(payload?.code) !== 0 || !Array.isArray(data?.plans) ||
      !Array.isArray(data?.balances) || !Number.isFinite(server)) {
    return { status: 'unknown', reason: 'response_format' };
  }
  const plans = data.plans.filter(plan => plan?.status === 'active' &&
    (!plan.ends_at || (epoch(plan.ends_at) ?? 0) > server));
  const active = new Map(plans.flatMap(plan => [plan.user_plan_id, plan.plan_id]
    .filter(value => value != null && value !== '').map(value => [String(value), plan])));
  const planKind = plan => /start[ -]plan/i.test(String(plan.plan_id) + ' ' + String(plan.name))
    ? 'daily_card' : 'subscription';
  const balances = [];
  for (const bucket of data.balances) {
    if (!bucket || typeof bucket !== 'object') continue;
    const planKey = String(bucket.user_plan_id || bucket.plan_id || '');
    if (planKey && !active.has(planKey)) continue;
    const end = bucket.expires_at || bucket.period_end;
    if (end && (epoch(end) ?? 0) <= server) continue;
    const models = Array.isArray(bucket.capabilities) ? [...new Set(bucket.capabilities
      .filter(value => typeof value === 'string' && /^model:[A-Za-z0-9][A-Za-z0-9_.:/-]{0,119}$/.test(value))
      .map(value => value.slice(6)))] : [];
    const remaining = bucket.remaining_units;
    const deadlines = [epoch(end), epoch(active.get(planKey)?.ends_at)].filter(stamp => stamp != null);
    balances.push({ label: String(bucket.show_name || bucket.meter || '额度').slice(0, 120),
      unit: String(bucket.unit_type || '').slice(0, 24),
      remaining: typeof remaining === 'number' && Number.isFinite(remaining) && remaining >= 0 ? remaining : null,
      expiresAt: deadlines.length ? new Date(Math.min(...deadlines)).toISOString() : null,
      models, planId: planKey, ...(active.has(planKey) ? {planKind: planKind(active.get(planKey))} : {}) });
  }
  return { status: plans.length || balances.length ? 'observed' : 'no_plan',
    observedAt: new Date().toISOString(), serverAt: new Date(server).toISOString(),
    plans: plans.map(plan => ({
      id: String(plan.plan_id || ''),
      name: String(plan.name || plan.plan_id || '套餐').slice(0, 120),
      kind: planKind(plan),
      expiresAt: iso(plan.ends_at),
      models: [...new Set(balances.filter(b => b.planId && [plan.plan_id, plan.user_plan_id]
        .map(String).includes(b.planId)).flatMap(b => b.models))],
    })),
    planBuckets: balances.map(({planId, ...bucket}) => bucket),
  };
}

export function readDeviceMid(...paths) {
  const warnings = [];
  for (const path of paths.filter(Boolean)) {
    try {
      const device = JSON.parse(readFileSync(path, 'utf8')).deviceMid;
      if (typeof device === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(device)) return { device, warnings };
      warnings.push({ stage: 'device_state', reason: 'response_format' });
    } catch (error) {
      if (error?.code !== 'ENOENT') warnings.push({
        stage: 'device_state', reason: error instanceof SyntaxError ? 'response_format' : 'read_failed',
        errorType: error?.name, errorCode: error?.code,
      });
    }
  }
  return { device: null, warnings };
}

async function readPlan(store, credentials, identityDigest, version, deviceStatePath, warnings) {
  const token = readCredential(store.zcodejwttoken);
  if (!token) return { status: 'identity_unknown', reason: 'credential_missing' };
  if (identityDigest && storeIdentityDigest(store) !== identityDigest) {
    return { status: 'identity_unknown', reason: 'identity_mismatch' };
  }
  const deviceState = readDeviceMid(join(dirname(credentials), 'telemetry-state.json'), deviceStatePath);
  warnings.push(...deviceState.warnings);
  const { device } = deviceState;
  const response = await fetch('https://zcode.z.ai/api/v1/zcode-plan/billing/balance?app_version=' +
    encodeURIComponent(version), {
    headers: { Authorization: 'Bearer ' + token, 'User-Agent': 'ZCode/' + version,
      'X-ZCode-App-Version': version, 'X-Platform': process.platform, 'X-Client-Language': 'zh-CN',
      'X-Request-Id': randomUUID(), ...(device ? { 'X-Device-Mid': device } : {}) },
    signal: AbortSignal.timeout(6000), redirect: 'error',
  });
  if (response.status === 401 || response.status === 403) {
    return { status: 'authentication_required', reason: 'http', httpStatus: response.status };
  }
  if (!response.ok) return { status: 'unknown', reason: 'http', httpStatus: response.status };
  const payload = await response.json();
  if (Number(payload?.code) === 401) return { status: 'authentication_required', reason: 'http' };
  const family = readCredential(store['oauth:active_provider']);
  return {...planBalance(payload, response.headers.get('date')),
    ...(['bigmodel', 'zai', 'zai_cn'].includes(family) ? {accountFamily: family} : {})};
}

// 团队套餐档案常缺 oauth:${family}:user_info（登录只落了 project key），
// 此时用池内 uid 作身份源，不再追加摘要校验。
function planIdentity(store, family, accountUid, identityDigest) {
  const raw = readCredential(store[`oauth:${family}:user_info`]);
  if (raw) {
    const identity = JSON.parse(raw);
    const account = identity.id ?? identity.user_id;
    if (typeof account !== 'string' || !account) return {reason: 'missing_oauth_user_info'};
    if (identityDigest && !matchesUserIdentity(identity, identityDigest)) return {reason: 'identity_mismatch'};
    return {account};
  }
  if (typeof accountUid !== 'string' || !accountUid) return {reason: 'missing_oauth_user_info'};
  return {account: accountUid};
}

async function quota({ credentials, provider, identityDigest, version, planOnly, deviceStatePath,
                       identityOnly, builtinConfig, accountUid, reusePlan }) {
  const store = JSON.parse(readFileSync(credentials, 'utf8'));
  if (identityOnly) {
    return { identityDigest: readCredential(store.zcodejwttoken) ? storeIdentityDigest(store) : null };
  }
  const warnings = [];
  let plan;
  if (reusePlan && typeof reusePlan === 'object' && typeof reusePlan.status === 'string') {
    plan = reusePlan;
  } else {
    try {
      plan = await readPlan(store, credentials, identityDigest, version, deviceStatePath, warnings);
    } catch (error) {
      plan = { status: 'unknown', reason: error?.name === 'TimeoutError' ? 'timeout' :
        error instanceof SyntaxError ? 'response_format' : 'network', stage: 'plan_balance',
        errorType: error?.name };
    }
  }
  warnings.push(...(plan.warnings || []));
  const observed = result => warnings.length ? { ...result, warnings } : result;
  if (planOnly && plan.status === 'observed' && builtinConfig) {
    const modelIds = new Set(plan.planBuckets.flatMap(bucket => bucket.models));
    plan.modelEfforts = Object.fromEntries([...modelIds].map(modelId => [
      modelId, (lookupReasoningTiers({modelId, builtinConfigFile: builtinConfig})?.values || [])
        .filter(value => typeof value === 'string')
    ]));
  }
  if (planOnly || plan.status === 'observed' || !provider) return observed(plan);
  const match = /^account:(bigmodel|zai|zai_cn)-(individual|team)-coding-plan$/.exec(provider);
  if (!match) return observed(plan);
  if (plan.reason) warnings.push({ stage: 'plan_balance', reason: plan.reason, httpStatus: plan.httpStatus });
  const family = match[1], teamMode = match[2] === 'team';
  const identity = planIdentity(store, family, accountUid, identityDigest);
  if (!identity.account) return observed({ status: 'identity_unknown', reason: identity.reason });
  const account = identity.account;
  const planKey = readCredential(store[`account-provider:coding-plan:${provider}:account:${account}:api-key`]);
  const team = teamMode ? teamContext(store, family, account, warnings) : null;
  // 团队额度必须带团队 organization/project；project-key-location 里没有团队上下文时
  // 用个人 key/组织去问只会得到“不存在 coding plan”，如实报缺材料，不伪造额度。
  if (teamMode && !team) return observed({ status: 'identity_unknown', reason: 'missing_team_context' });
  if (teamMode && !planKey) return observed({ status: 'identity_unknown', reason: 'credential_missing' });
  const token = planKey || readCredential(store[`oauth:${family}:access_token`]);
  if (!token) return observed({ status: 'authentication_required', reason: 'credential_missing' });
  const base = family === 'zai' || family === 'zai_cn' ? 'https://api.z.ai' : 'https://bigmodel.cn';
  let response;
  try {
    response = await fetch(base + '/api/monitor/usage/quota/limit' + (team ? '?type=2' : ''), {
      headers: { Authorization: token, ...(team ? {
        'bigmodel-organization': team.organizationId, 'bigmodel-project': team.projectId,
      } : {}) }, signal: AbortSignal.timeout(6000), redirect: 'error',
    });
  } catch (error) {
    const reason = error?.name === 'TimeoutError' ? 'timeout' : 'network';
    return observed({ status: 'unknown', reason, stage: 'coding_plan', errorType: error?.name });
  }
  if (response.status === 401) return observed({ status: 'authentication_required', reason: 'http', httpStatus: 401 });
  if (!response.ok) return observed({ status: 'unknown', reason: 'http', httpStatus: response.status });
  let data;
  try {
    data = await response.json();
  } catch (error) {
    if (!(error instanceof SyntaxError)) throw error;
    return observed({ status: 'unknown', reason: 'response_format', stage: 'coding_plan' });
  }
  if (data.code === 401) return observed({ status: 'authentication_required' });
  if (data.code === 500 && /(?:当前用户不存在\s*coding\s*plan|no\s*coding\s*plan)/i.test(data.msg || '')) {
    return observed({ status: 'no_plan' });
  }
  if (!planKey || data.success === false || ![0, 200].includes(data.code)
      || !Array.isArray(data.data?.limits)) return observed({ status: 'unknown', reason: 'response_format', stage: 'coding_plan' });
  const limits = data.data.limits.flatMap(row => {
    if (typeof row?.type !== 'string' || typeof row.percentage !== 'number'
        || !Number.isFinite(row.percentage) || row.percentage < 0) return [];
    const stamp = Number(row.nextResetTime);
    const reset = stamp > 0 ? new Date(stamp < 1e12 ? stamp * 1000 : stamp) : null;
    return [{ label: row.type, remainingPercent: Math.max(0, 100 - row.percentage),
      nextResetAt: reset && Number.isFinite(reset.getTime()) ? reset.toISOString() : null }];
  });
  return observed(limits.length ? { status: 'observed', limits, observedAt: new Date().toISOString() }
    : { status: 'unknown', reason: 'response_format', stage: 'coding_plan' });
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) try {
  let input = '';
  for await (const chunk of process.stdin) input += chunk;
  console.log(JSON.stringify(await quota(JSON.parse(input))));
} catch (error) {
  console.log(JSON.stringify({ status: error?.code === 'ENOENT' ? 'identity_unknown' : 'unknown',
    reason: error?.code === 'ENOENT' ? 'credential_missing' : error?.name === 'TimeoutError' ? 'timeout' :
      error instanceof SyntaxError ? 'response_format' : 'probe_failed',
    errorType: error?.name, errorCode: error?.code }));
}
