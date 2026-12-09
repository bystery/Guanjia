import { createHash, randomBytes } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { unlink, writeFile, rename } from 'node:fs/promises';
import { join } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { pathToFileURL } from 'node:url';
import { encodeCredential } from '../bridges/zcode_credentials.mjs';

const api = 'https://zcode.z.ai/api/v1/oauth/';

class LoginError extends Error {
  constructor(stage, reason) {
    super('ZCODE_ZAI_LOGIN=' + stage + ':' + reason);
  }
}

async function request(stage, endpoint, fetcher, headers, body) {
  let response;
  try {
    response = await fetcher(api + endpoint, {
      method: body ? 'POST' : 'GET',
      headers,
      body: body ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(15000),
      redirect: 'error',
    });
  } catch {
    throw new LoginError(stage, 'network');
  }
  if (!response.ok) {
    await response.body?.cancel().catch(() => {});
    throw new LoginError(stage, 'http_' + response.status);
  }
  try {
    const parts = [];
    let size = 0;
    for await (const chunk of response.body) {
      size += chunk.length;
      if (size > 65536) throw new Error('response too large');
      parts.push(chunk);
    }
    const result = JSON.parse(Buffer.concat(parts).toString('utf8'));
    if (Number.isSafeInteger(result?.code) && result.code !== 0) {
      throw new LoginError(stage, 'business_' + result.code);
    }
    if (result?.code !== 0 || !result.data || typeof result.data !== 'object') throw new Error('invalid data');
    return result.data;
  } catch (error) {
    if (error instanceof LoginError) throw error;
    throw new LoginError(stage, 'format');
  }
}

const nonempty = value => typeof value === 'string' && value.trim() !== '';

// nativeModel 取自 CLI 自带 builtin 声明，不猜模型；无声明时如实留空让后端拒发。
function nativeModelFromBuiltin(provider) {
  const file = process.env.ZCODE_BUILTIN_PROVIDER_CONFIG_FILE;
  if (!file || !nonempty(provider)) return null;
  let doc;
  try {
    doc = JSON.parse(readFileSync(file, 'utf8'));
  } catch (error) {
    if (error?.code === 'ENOENT') return null;
    throw error;
  }
  const rules = doc?.config?.providerConfigRules?.providerRules;
  if (!Array.isArray(rules)) return null;
  const target = `account:${provider}-individual-coding-plan`;
  const ids = rules.find(rule => rule.providerId === target)?.config?.builtinModelIds;
  return Array.isArray(ids) && nonempty(ids[0]) ? ids[0] : null;
}

export async function authorize({directory, version, publish, fetcher = fetch, wait = sleep}) {
  const auth = {
    Authorization: 'Bearer ' + randomBytes(32).toString('hex'),
    'User-Agent': 'ZCode/' + version,
    'X-ZCode-App-Version': version,
    'X-Platform': process.platform,
    'Content-Type': 'application/json',
  };
  const init = await request('init', 'cli/init', fetcher, auth, {provider: 'zai'});
  let url;
  try {
    url = new URL(init.authorize_url);
  } catch {
    throw new LoginError('init', 'format');
  }
  if (url.origin !== 'https://chat.z.ai' || url.pathname !== '/api/oauth/authorize'
      || url.username || url.password || !/^[A-Za-z0-9_-]{1,128}$/.test(init.flow_id || '')
      || !Number.isFinite(init.expires_at) || !Number.isFinite(init.poll_interval_sec)
      || init.poll_interval_sec < 1) {
    throw new LoginError('init', 'format');
  }
  const deadline = Math.min(Date.now() + 300000, init.expires_at * 1000);
  if (Date.now() >= deadline) throw new LoginError('poll', 'expired');
  publish(url.href);
  let ready;
  while (Date.now() < deadline) {
    try {
      const result = await request('poll', 'cli/poll/' + init.flow_id, fetcher, auth);
      if (result.status === 'ready' && Date.now() < deadline) {
        ready = result;
        break;
      }
      if (result.status === 'failed' || result.status === 'expired') throw new LoginError('poll', result.status);
      if (result.status !== 'pending') throw new LoginError('poll', 'format');
    } catch (error) {
      if (!/^ZCODE_ZAI_LOGIN=poll:(network|http_(408|429|5\d\d))$/.test(error.message)) throw error;
    }
    await wait(Math.max(0, Math.min(init.poll_interval_sec * 1000, deadline - Date.now())));
  }
  if (!ready) throw new LoginError('poll', 'expired');
  if (!nonempty(ready.token) && nonempty(ready.code) && nonempty(ready.state)) {
    const {'Authorization': _pollToken, ...exchangeHeaders} = auth;
    ready = await request('exchange', 'token', fetcher, exchangeHeaders, {
      provider: 'zai', code: ready.code, state: ready.state, redirect_uri: 'zcode://oauth/callback',
    });
  }
  const access = ready.zai?.access_token ?? ready.zai?.accessToken;
  const id = ready.user?.user_id ?? ready.user?.id;
  if (![ready.token, access, id].every(nonempty)) throw new LoginError('identity', 'format');
  const user = Object.fromEntries(['user_id', 'name', 'email', 'avatar']
    .filter(key => nonempty(ready.user[key])).map(key => [key, ready.user[key].trim()]));
  user.id = id.trim(); // id/user_id 双写：兼容 CLI 与隔离额度核实
  const credentials = {
    'oauth:active_provider': 'zai',
    'oauth:zai:access_token': access.trim(),
    'oauth:zai:user_info': JSON.stringify(user),
    zcodejwttoken: ready.token.trim(),
  };
  const nativeProvider = 'builtin:zai-coding-plan';
  const nativeModel = nativeModelFromBuiltin('zai');
  if (!nativeModel) throw new LoginError('identity', 'model_unavailable');
  const config = {
    schemaVersion: 1,
    nativeProvider,
    nativeModel,
    provider: {[nativeProvider]: {models: {[nativeModel]: {name: nativeModel}}}},
  };
  const files = {
    'credentials.json': JSON.stringify(Object.fromEntries(Object.entries(credentials)
      .map(([name, value]) => [name, encodeCredential(value)]))) + '\n',
    'config.json': JSON.stringify(config) + '\n',
  };
  for (const [name, content] of Object.entries(files)) {
    const target = join(directory, name);
    const temporary = target + '.' + randomBytes(8).toString('hex');
    try {
      await writeFile(temporary, content, {flag: 'wx', mode: 0o600});
      await rename(temporary, target);
    } catch {
      throw new LoginError('profile', 'save_failed');
    } finally {
      await unlink(temporary).catch(() => {});
    }
  }
  return {status: 'authorized', provider: 'zai', nativeProvider, nativeModel,
    identityName: user.name || user.email || user.id,
    identityDigest: createHash('sha256').update(id.trim()).digest('hex')};
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  const [directory, version] = process.argv.slice(2);
  try {
    console.log(JSON.stringify(await authorize({directory, version, publish: url => console.log(url)})));
  } catch (error) {
    console.error(error instanceof LoginError ? error.message : (error?.stack || String(error)));
    process.exitCode = 1;
  }
}
