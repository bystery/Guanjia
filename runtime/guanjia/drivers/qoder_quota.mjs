import { redactSecrets } from '../bridges/native_turn_files.mjs';
import { nativeAuth } from '../bridges/qoder_native_auth.mjs';

// usage 探针（单次，token 显式传入）：先打分桶明细端点，失败退总额兜底端点。
async function probeUsage(openapiBase, token) {
  const warnings = [];
  const fetchUsage = path => fetch(openapiBase + path, {
    headers: { authorization: 'Bearer ' + token },
    signal: AbortSignal.timeout(5000),
    redirect: 'error',
  });
  // Prefer /sash/api/v2/me/usage for per-bucket breakdown; fall back to /api/v3/user/status
  try {
    const detailed = await fetchUsage('/sash/api/v2/me/usage');
    if (!detailed.ok) {
      warnings.push({ stage: 'usage_buckets', reason: 'http', httpStatus: detailed.status });
    } else {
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
      warnings.push({ stage: 'usage_buckets', reason: 'response_format' });
    }
  } catch (error) {
    const reason = error?.name === 'TimeoutError' ? 'timeout' :
      error instanceof SyntaxError ? 'response_format' : 'network';
    warnings.push({ stage: 'usage_buckets', reason, errorType: error?.name });
  }
  let response;
  try {
    response = await fetchUsage('/api/v3/user/status');
  } catch (error) {
    return { status: 'unknown', reason: error?.name === 'TimeoutError' ? 'timeout' : 'network', warnings };
  }
  if (!response.ok) return { status: [401, 403].includes(response.status) ? 'authentication_required' : 'unknown',
    reason: 'http', httpStatus: response.status, warnings };
  let data;
  try {
    data = await response.json();
  } catch (error) {
    if (!(error instanceof SyntaxError)) throw error;
    return { status: 'unknown', reason: 'response_format', stage: 'usage_total', warnings };
  }
  const value = data?.data ?? data;
  const amount = value?.quota;
  if (!Number.isFinite(amount) || amount < 0) return {
    status: 'unknown', reason: 'response_format', stage: 'usage_total', warnings,
  };
  return {
    status: 'observed',
    remainingQuota: amount,
    exhausted: value.isQuotaExceeded === true,
    nextResetAt: typeof value.nextResetAt === 'string' ? value.nextResetAt : null,
    observedAt: new Date().toISOString(),
    warnings,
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
  console.error(redactSecrets(error?.stack || error));
  process.exitCode = 1;
}
