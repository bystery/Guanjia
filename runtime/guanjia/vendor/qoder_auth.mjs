import { execFileSync } from 'node:child_process';
import { createCipheriv, createDecipheriv, createHash, randomBytes, randomUUID } from 'node:crypto';
import { readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

// Desktop-snapshot credential envelope per product: Electron safeStorage v10
// file name inside authDir (目录一律由账号池条目提供，本模块从不拼宿主路径).
const AUTH_FILES = { qoder_cn: 'auth.v1.dat', qoderwork_cn: 'auth-v2.dat', qoder: 'auth.v1.dat' };

// Device-token refresh endpoint per product (intl Qoder openapi lives on
// qoder.sh); unknown products have no defined endpoint and fail loudly.
const REFRESH_URLS = {
  qoder_cn: 'https://openapi.qoder.com.cn/api/v1/deviceToken/refresh',
  qoderwork_cn: 'https://openapi.qoder.com.cn/api/v1/deviceToken/refresh',
  qoder: 'https://openapi.qoder.sh/api/v1/deviceToken/refresh',
};

function readStore(product, authDir) {
  if (typeof authDir !== 'string' || !authDir.trim()) return null;
  const authFile = AUTH_FILES[product];
  if (!authFile) throw new Error(`Unknown Qoder product credential store: ${product}`);
  const base = authDir;
  try {
    const state = JSON.parse(readFileSync(join(base, 'Local State'), 'utf8'));
    const key = state.os_crypt?.encrypted_key;
    if (typeof key !== 'string' || !/^[A-Za-z0-9+/]+={0,2}$/.test(key)) return null;
    if (Buffer.from(key, 'base64').subarray(0, 5).toString() !== 'DPAPI') return null;
    const file = join(base, authFile);
    const auth = readFileSync(file);
    if (auth.length < 32 || auth.subarray(0, 3).toString() !== 'v10') return null;
    const script = "$ErrorActionPreference = 'Stop'; Add-Type -AssemblyName System.Security; "
      + `$b = [Convert]::FromBase64String('${key}'); `
      + "$d = [Security.Cryptography.ProtectedData]::Unprotect($b[5..($b.Length-1)], $null, 'CurrentUser'); "
      + '[Convert]::ToBase64String($d)';
    const plain = execFileSync('powershell.exe', ['-NoProfile', '-NonInteractive', '-EncodedCommand',
      Buffer.from(script, 'utf16le').toString('base64')], {
      encoding: 'utf8', timeout: 6000, windowsHide: true, stdio: ['ignore', 'pipe', 'ignore'],
    }).trim();
    const cipherKey = Buffer.from(plain, 'base64');
    const decipher = createDecipheriv('aes-256-gcm', cipherKey, auth.subarray(3, 15));
    decipher.setAuthTag(auth.subarray(-16));
    const value = JSON.parse(Buffer.concat([decipher.update(auth.subarray(15, -16)), decipher.final()]).toString());
    return typeof value?.token === 'string' && value.token ? {value, cipherKey, file} : null;
  } catch {
    return null;
  }
}

export function readQoderAuth(product, authDir) {
  return readStore(product, authDir)?.value || null;
}

export function qoderIdentity(value) {
  const id = value?.user?.id;
  return typeof id === 'string' && id.trim() ? createHash('sha256').update(id.trim()).digest('hex') : null;
}

function expiry(value) {
  if (typeof value === 'number') return value < 1e12 ? value * 1000 : value;
  return typeof value === 'string' ? Date.parse(value) : NaN;
}

export function isExpired(value) {
  const until = expiry(value?.expiresAt);
  return Number.isFinite(until) && until <= Date.now();
}

export async function refreshSnapshot(product, value, request = fetch) {
  if (typeof value.refreshToken !== 'string' || !value.refreshToken) return null;
  const refreshUrl = REFRESH_URLS[product];
  if (!refreshUrl) throw new Error(`Unknown Qoder product refresh endpoint: ${product}`);
  const response = await request(refreshUrl, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ refresh_token: value.refreshToken }), redirect: 'error',
    signal: AbortSignal.timeout(8000),
  });
  if ([401, 403].includes(response.status)) return null;
  if (!response.ok) throw new Error('refresh_http');
  const fresh = await response.json();
  if (typeof fresh?.device_token !== 'string' || !fresh.device_token || !(expiry(fresh.expires_at) > Date.now())) {
    throw new Error('refresh_receipt');
  }
  return {...value, token: fresh.device_token, expiresAt: fresh.expires_at,
    refreshToken: typeof fresh.refresh_token === 'string' && fresh.refresh_token ? fresh.refresh_token : value.refreshToken,
    ...(Number.isFinite(expiry(fresh.refresh_token_expires_at)) ? {refreshTokenExpiresAt: fresh.refresh_token_expires_at} : {})};
}

export async function checkDesktopSnapshot(product, authDir, expected, refresh) {
  const store = readStore(product, authDir);
  const identityDigest = qoderIdentity(store?.value);
  if (!identityDigest) return {status: 'authentication_required', reason: 'credential_missing'};
  if (expected && identityDigest !== expected) return {status: 'identity_unknown', reason: 'identity_mismatch'};
  if (!Number.isFinite(expiry(store.value.expiresAt))) return {status: 'unknown', reason: 'response_format'};
  if (isExpired(store.value)) {
    if (!refresh) return {status: 'authentication_required', reason: 'credential_expired'};
    try {
      const updated = await refreshSnapshot(product, store.value);
      if (!updated) return {status: 'authentication_required', reason: 'credential_expired'};
      const iv = randomBytes(12);
      const cipher = createCipheriv('aes-256-gcm', store.cipherKey, iv);
      const encrypted = Buffer.concat([cipher.update(JSON.stringify(updated), 'utf8'), cipher.final()]);
      const temp = `${store.file}.${randomUUID()}.tmp`;
      try {
        writeFileSync(temp, Buffer.concat([Buffer.from('v10'), iv, encrypted, cipher.getAuthTag()]), {mode: 0o600, flag: 'wx'});
        renameSync(temp, store.file);
      } finally {
        rmSync(temp, {force: true});
      }
    } catch {
      return {status: 'unknown', reason: 'credential_refresh_failed'};
    }
  }
  return {status: 'authenticated', identityDigest};
}
