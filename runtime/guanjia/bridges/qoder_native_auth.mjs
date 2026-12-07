import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';

export function nativeAuth(directory, runtime, wasmPath) {
  // Use the installed CLI's credential codec. The credential stays in this process.
  const codecSource = wasmPath || runtime;
  if (!codecSource) {
    throw Object.assign(new Error('Missing Qoder CLI runtime or WASM path for credential codec'), {
      code: 'E_BACKEND_UNAVAILABLE',
    });
  }
  const candidates = wasmPath
    ? [readFileSync(wasmPath)]
    : Array.from(readFileSync(runtime, 'utf8').matchAll(/"(AGFzbQ[A-Za-z0-9+/=]{10000,})"/g),
        match => Buffer.from(match[1], 'base64'));
  const seenExports = [];
  for (const candidate of candidates) {
    const module = new WebAssembly.Module(candidate);
    const exportNames = new Set(WebAssembly.Module.exports(module).map(({name}) => name));
    if (!exportNames.has('credential_storage_decrypt')) {
      seenExports.push(...exportNames);
      continue;
    }
    const required = ['credential_storage_decrypt', '__wbindgen_export2', '__wbindgen_add_to_stack_pointer', 'memory'];
    const missing = required.filter(name => !exportNames.has(name));
    if (missing.length) {
      throw Object.assign(new Error(
        `Qoder WASM credential codec ABI drift in ${codecSource}: missing exports [${missing.join(', ')}]`
      ), { code: 'E_BACKEND_UNAVAILABLE' });
    }
    const imports = {};
    for (const {module: namespace, name} of WebAssembly.Module.imports(module)) {
      (imports[namespace] ??= {})[name] = () => {
        throw new Error(`Unsupported Qoder credential codec import ${namespace}.${name} in ${codecSource}`);
      };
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
  throw Object.assign(new Error(
    `Installed Qoder CLI does not expose a compatible credential codec `
    + `(source=${codecSource}, candidates=${candidates.length}, `
    + `seenExports=${seenExports.slice(0, 8).join(',') || 'none'})`
  ), {
    code: 'E_BACKEND_UNAVAILABLE',
  });
}

export function authorizeProfile({ nativeConfigDir, cliRuntime, wasmPath, identityDigest }) {
  let auth;
  try {
    auth = nativeAuth(nativeConfigDir, cliRuntime, wasmPath);
  } catch (cause) {
    if (cause?.code === 'E_BACKEND_UNAVAILABLE') throw cause;
    throw Object.assign(new Error(
      `Cannot read the isolated Qoder OAuth profile (${nativeConfigDir}) via ${wasmPath || cliRuntime || 'none'}: `
      + `${cause?.message || cause}`,
      { cause },
    ), {
      code: 'E_QODER_CREDENTIAL_CODEC',
    });
  }
  if (!auth || !(auth.security_oauth_token || auth.access_token)) {
    throw Object.assign(new Error('Missing isolated Qoder OAuth credential'), {
      code: 'E_ACCOUNT_AUTH_REQUIRED',
    });
  }
  const matches = [auth.uid, auth.user_id, auth.id, auth.username, auth.name, auth.user?.id]
    .filter(value => ['string', 'number'].includes(typeof value) && String(value).trim())
    .some(value => createHash('sha256').update(String(value).trim(), 'utf8').digest('hex') === identityDigest);
  if (!matches) {
    throw Object.assign(new Error('Isolated Qoder OAuth identity differs from the selected account'), {
      code: 'E_MANAGED_ACCOUNT_CHANGED',
    });
  }
}
