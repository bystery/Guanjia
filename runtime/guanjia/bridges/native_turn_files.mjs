import { renameSync, unlinkSync, writeFileSync } from 'node:fs';

const REDACTED = '[REDACTED]';
const secretName = '(?:authorization|auth|(?:set[_-]?)?cookie|(?:x[_-]?)?api[_-]?key|'
  + '(?:(?:access|refresh|id|auth|oauth|security_oauth)[_-]?)?token|'
  + '(?:(?:client|credential|zcode_credential)[_-]?)?secret|'
  + 'password|passwd|pwd|credentials?|(?:access|private)[_-]?key|bearer)';
const secretHeader = /(^[ \t]*(?:proxy-authorization|authorization|(?:set-)?cookie)[ \t]*:[ \t]*)[^\r\n]+|(\b(?:proxy-authorization|authorization|(?:set-)?cookie)[ \t]*:[ \t]*)[^\s"'\\][^"'\r\n\\]*/gim;
const secretQuery = new RegExp(String.raw`([?&](?:${secretName}|key)=)([^&#\s"'\\]+)`, 'gi');
const secretField = new RegExp(String.raw`(\b${secretName}\b["']?[ \t]*[:=][ \t]*)(?:"(?:\\[^\r\n]|[^"\\\r\n])*"|'(?:\\[^\r\n]|[^'\\\r\n])*'|\[REDACTED\]|(?:bearer|basic)[ \t]+[^\s"',;&}\]]+|[^\s"',;&}\]]+)`, 'gi');
const escapedSecretField = new RegExp(String.raw`(\b${secretName}\\["'][ \t]*[:=][ \t]*\\(["']))(?:(?!\\\2)[^\r\n])*\\\2`, 'gi');

export function redactSecrets(text) {
  return String(text)
    .replace(escapedSecretField, (_matched, prefix, quote) => prefix + REDACTED + '\\' + quote)
    .replace(secretHeader, (_matched, linePrefix, inlinePrefix) => (linePrefix || inlinePrefix) + REDACTED)
    .replace(secretQuery, '$1' + REDACTED)
    .replace(secretField, (matched, prefix) => {
      const first = matched[prefix.length];
      const quote = first === '"' || first === "'" ? first : '';
      return prefix + quote + REDACTED + quote;
    })
    .replace(/eyJ[A-Za-z0-9_-]{10,}[.=A-Za-z0-9_-]*|\bsk-[A-Za-z0-9_-]{12,}/g, REDACTED)
    .replace(/\bbearer[ \t]+[A-Za-z0-9._~+/=-]+/gi, REDACTED);
}

export function nativeFileWriter() {
  const reported = new Map();
  return (file, data) => {
    if (!file) return;
    const temporary = file + '.' + process.pid + '.tmp';
    const report = error => {
      const detail = redactSecrets(error?.stack || error);
      if (reported.get(file) !== detail) console.error(`Native evidence write failed for ${file}: ${detail}`);
      reported.set(file, detail);
    };
    try {
      writeFileSync(temporary, data);
      renameSync(temporary, file);
      reported.delete(file);
    } catch (error) {
      report(error);
      try {
        unlinkSync(temporary);
      } catch (cleanupError) {
        if (cleanupError.code !== 'ENOENT') report(cleanupError);
      }
    }
  };
}
