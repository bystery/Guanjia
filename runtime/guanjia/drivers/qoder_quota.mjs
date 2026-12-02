import { readFileSync } from 'node:fs';
import { join } from 'node:path';

function nativeAuth(directory, runtime, wasmPath) {
  // Use the installed CLI's credential codec. The credential stays in this process.
  const candidates = wasmPath
    ? [readFileSync(wasmPath)]
    : Array.from(readFileSync(runtime, 'utf8').matchAll(/"(AGFzbQ[A-Za-z0-9+/=]{10000,})"/g),
        match => Buffer.from(match[1], 'base64'));
  for (const candidate of candidates) {
    const module = new WebAssembly.Module(candidate);
    if (!WebAssembly.Module.exports(module).some(({name}) => name === 'credential_storage_decrypt')) continue;
    const imports = {};
    for (const {module: namespace, name} of WebAssembly.Module.imports(module)) {
      (imports[namespace] ??= {})[name] = () => { throw new Error('Unsupported credential codec'); };
    }
    const wasm = new WebAssembly.Instance(module, imports).exports;
    const alloc = value => {
      const bytes = Buffer.from(value);
      const pointer = wasm.__wbindgen_export2(bytes.length, 1);
      new Uint8Array(wasm.memory.buffer).set(bytes, pointer);
      return [pointer, bytes.length];
    };
    const storage = join(directory, '.auth');
    const encrypted = readFileSync(join(storage, 'user'), 'utf8').trim();
    const machine = readFileSync(join(storage, 'machine_id'), 'utf8').trim();
    if (!encrypted || machine.length < 16) return null;
    const result = wasm.__wbindgen_add_to_stack_pointer(-16);
    try {
      wasm.credential_storage_decrypt(result, ...alloc(encrypted), ...alloc(machine.slice(0, 16)));
      const memory = new DataView(wasm.memory.buffer);
      if (memory.getInt32(result + 12, true)) return null;
      return JSON.parse(Buffer.from(wasm.memory.buffer, memory.getInt32(result, true),
        memory.getInt32(result + 4, true)).toString());
    } finally {
      wasm.__wbindgen_add_to_stack_pointer(16);
    }
  }
  return null;
}

// usage 探针（单次，token 显式传入）：先打分桶明细端点，失败退总额兜底端点。
async function probeUsage(openapiBase, token) {
  const fetchUsage = path => fetch(openapiBase + path, {
    headers: { authorization: 'Bearer ' + token },
    signal: AbortSignal.timeout(5000),
    redirect: 'error',
  });
  // Prefer /sash/api/v2/me/usage for per-bucket breakdown; fall back to /api/v3/user/status
  try {
    const detailed = await fetchUsage('/sash/api/v2/me/usage');
    if (detailed.ok) {
      const payload = await detailed.json();
      const usage = (payload?.data ?? payload)?.qoderUsage;
      const creditBuckets = [['userQuota', '套餐'], ['addOnQuota', '加量包'], ['orgResourcePackage', '组织资源包']]
        .flatMap(([key, label]) => {
          const bucket = usage?.[key];
          if (!bucket || !Number.isFinite(bucket.remaining) || bucket.remaining < 0
              || !/^credits?$/i.test(bucket.unit)) return [];
          return [{ label, remainingCredits: bucket.remaining }];
        });
      if (creditBuckets.length) return {
        status: 'observed', creditBuckets, exhausted: usage.isQuotaExceeded === true,
        observedAt: new Date().toISOString(),
      };
    }
  } catch {}
  let response;
  try {
    response = await fetchUsage('/api/v3/user/status');
  } catch (error) {
    return { status: 'unknown', reason: error?.name === 'TimeoutError' ? 'timeout' : 'network' };
  }
  if (!response.ok) return { status: [401, 403].includes(response.status) ? 'authentication_required' : 'unknown',
    reason: 'http', httpStatus: response.status };
  const data = await response.json();
  const value = data?.data ?? data;
  const amount = value?.quota;
  if (!Number.isFinite(amount) || amount < 0) return { status: 'unknown', reason: 'response_format' };
  return {
    status: 'observed',
    remainingQuota: amount,
    exhausted: value.isQuotaExceeded === true,
    nextResetAt: typeof value.nextResetAt === 'string' ? value.nextResetAt : null,
    observedAt: new Date().toISOString(),
  };
}

async function quota({ product, nativeProfile, cliRuntime, wasmPath }) {
  if (!nativeProfile) throw new Error('Missing isolated Qoder OAuth profile');
  const openapiBase = product === 'qoder' ? 'https://openapi.qoder.sh' : 'https://openapi.qoder.com.cn';
  const auth = nativeAuth(nativeProfile, cliRuntime, wasmPath);
  const token = auth?.security_oauth_token || auth?.access_token;
  if (!token) return { status: 'identity_unknown', reason: 'credential_missing' };
  return await probeUsage(openapiBase, token);
}

try {
  let input = '';
  for await (const chunk of process.stdin) input += chunk;
  console.log(JSON.stringify(await quota(JSON.parse(input))));
} catch (error) {
  console.error(String(error?.stack || error).replace(/eyJ[A-Za-z0-9_.=-]+/g, '[redacted]'));
  process.exitCode = 1;
}
