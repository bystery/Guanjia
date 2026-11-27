import { createCipheriv, createDecipheriv, createHash, randomBytes } from 'node:crypto';

const prefix = 'enc:v1:';
const cipher = 'aes-256-gcm';

// 只用隔离账号注入的 secret，绝不按本机 home/user 派生（绕开 @napi-rs/keyring 与路径绑定）。
function key() {
  const secret = process.env.ZCODE_CREDENTIAL_SECRET?.trim();
  if (!secret) throw new Error('ZCODE_CREDENTIAL_SECRET 未注入：ZCode 凭据拒绝使用本机路径派生密钥');
  return createHash('sha256').update(secret).digest();
}

export const CREDENTIAL_PREFIX = prefix;

export function readCredential(value) {
  if (typeof value !== 'string' || !value.startsWith(prefix)) return null;
  const parts = value.slice(prefix.length).split('.');
  if (parts.length !== 3) return null;
  const [iv, tag, ciphertext] = parts.map(part => Buffer.from(part, 'base64url'));
  if (iv.length !== 12 || tag.length !== 16) return null;
  const decoder = createDecipheriv(cipher, key(), iv);
  decoder.setAuthTag(tag);
  return Buffer.concat([decoder.update(ciphertext), decoder.final()]).toString('utf8');
}

export function encodeCredential(value) {
  const iv = randomBytes(12);
  const encoder = createCipheriv(cipher, key(), iv);
  const ciphertext = Buffer.concat([encoder.update(value, 'utf8'), encoder.final()]);
  return prefix + [iv, encoder.getAuthTag(), ciphertext].map(part => part.toString('base64url')).join('.');
}
