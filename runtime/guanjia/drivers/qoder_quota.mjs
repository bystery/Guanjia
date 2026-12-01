import { checkDesktopSnapshot, qoderIdentity, readQoderAuth, refreshSnapshot as refreshCredential } from '../bridges/qoder_auth.mjs';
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
  // 端点取舍：/sash/api/v2/me/usage 返回套餐(userQuota)/加量包(addOnQuota)/组织
  // 资源包(orgResourcePackage)三类余额明细 + isQuotaExceeded，是积分桶记账与面板
  // 展示的事实来源；历史上核验过的 /api/v2/quota/usage 亦存在但仅返回总余额、无
  // 分桶，不能替代本端点的记账口径，故保留前者，失败再退 /api/v3/user/status 兜底。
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

async function quota({ product, authDir, nativeProfile, cliRuntime, wasmPath,
                       desktopSnapshotCheck, desktopIdentityDigest, refreshSnapshot }) {
  if (desktopSnapshotCheck) return checkDesktopSnapshot(product, authDir, desktopIdentityDigest, refreshSnapshot);
  // Quota endpoints live on the product openapi origin (intl Qoder: qoder.sh).
  const openapiBase = product === 'qoder' ? 'https://openapi.qoder.sh' : 'https://openapi.qoder.com.cn';
  let auth;
  try {
    auth = nativeProfile ? nativeAuth(nativeProfile, cliRuntime, wasmPath) : readQoderAuth(product, authDir);
  } catch (error) {
    return { status: 'identity_unknown', reason: error?.code === 'ENOENT' ? 'credential_missing' : 'codec' };
  }
  const token = nativeProfile ? auth?.security_oauth_token || auth?.access_token : auth?.token;
  if (!token) return { status: 'identity_unknown', reason: 'credential_missing' };
  if (desktopIdentityDigest && qoderIdentity(auth) !== desktopIdentityDigest) {
    return {status: 'identity_unknown', reason: 'identity_mismatch'};
  }
  const startedAt = Date.now();
  const result = await probeUsage(openapiBase, token);
  if (result.status !== 'authentication_required' || result.httpStatus !== 401) return result;
  // 401 补刷（对齐 bridges/qoder_auth.mjs checkDesktopSnapshot 的既有刷新通道，
  // 端点 /api/v1/deviceToken/refresh）：快照凭据信封（readQoderAuth 解出）自带
  // refreshToken，可复用 refreshSnapshot 刷新后用新 token 重试探测。隔离档 CLI
  // 原生凭据（nativeAuth 解出 security_oauth_token/access_token）经全仓核查无
  // refresh 凭据字段、无既有刷新通道 —— token 过期只能重登，保持现状返回，不凭
  // 空造端点或字段。
  if (nativeProfile || typeof auth?.refreshToken !== 'string' || !auth.refreshToken) return result;
  // 时间预算：上游 _quota_driver 外层窗口 13s（超时按 unknown/timeout fail-closed）。
  // 仅当两个端点都快速返回 401（健康账号 token 恰好过期的典型路径，<3s）才补刷；
  // 首轮探测已耗时较久（端点挂起）则不再补刷，保持现状判定，避免刷新链把窗口
  // 撑爆、把本可判定的 401 误降级成 timeout。
  if (Date.now() - startedAt >= 3000) return result;
  let refreshError;
  try {
    const refreshed = await refreshCredential(product, auth);
    if (refreshed?.token) return await probeUsage(openapiBase, refreshed.token);
    refreshError = 'refresh_rejected'; // refreshSnapshot 对刷新端点 401/403 返回 null
  } catch (error) {
    refreshError = error?.message || 'refresh_failed';
  }
  // 刷新失败不静默吞：保留原 401 判定（status/reason 契约不变，reason 仍是既有
  // 'http' 通道），附加 refreshError 说明刷新失败原因。
  return {...result, refreshError};
}

try {
  let input = '';
  for await (const chunk of process.stdin) input += chunk;
  console.log(JSON.stringify(await quota(JSON.parse(input))));
} catch {
  console.log(JSON.stringify({ status: 'unknown', reason: 'response_format' }));
}
