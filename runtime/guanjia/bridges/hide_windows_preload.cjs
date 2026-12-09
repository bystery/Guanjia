'use strict';

if (process.platform === 'win32') {
  const guard = Symbol.for('guanjia.windowsHidePreload');
  if (!globalThis[guard]) {
    globalThis[guard] = true;
    const cp = require('node:child_process');
    const mod = require('node:module');

    const withHide = (opts) => (
      opts && typeof opts === 'object'
        ? (opts.windowsHide === undefined ? { ...opts, windowsHide: true } : opts)
        : { windowsHide: true }
    );

    const wrapArgsStyle = (orig) => function wrappedSpawn(cmd, argsOrOpts, maybeOpts, maybeCb) {
      if (Array.isArray(argsOrOpts)) {
        if (typeof maybeOpts === 'function') {
          return orig.call(this, cmd, argsOrOpts, { windowsHide: true }, maybeOpts);
        }
        return orig.call(this, cmd, argsOrOpts, withHide(maybeOpts), ...(maybeCb !== undefined ? [maybeCb] : []));
      }
      if (typeof argsOrOpts === 'function') {
        return orig.call(this, cmd, { windowsHide: true }, argsOrOpts);
      }
      return orig.call(this, cmd, withHide(argsOrOpts), ...(maybeOpts !== undefined ? [maybeOpts] : []));
    };

    const wrapExecStyle = (orig) => function wrappedExec(cmd, optsOrCb, maybeCb) {
      if (typeof optsOrCb === 'function') {
        return orig.call(this, cmd, { windowsHide: true }, optsOrCb);
      }
      return orig.call(this, cmd, withHide(optsOrCb), ...(maybeCb !== undefined ? [maybeCb] : []));
    };

    for (const name of ['spawn', 'spawnSync', 'fork', 'execFile', 'execFileSync']) {
      if (typeof cp[name] === 'function') cp[name] = wrapArgsStyle(cp[name]);
    }
    for (const name of ['exec', 'execSync']) {
      if (typeof cp[name] === 'function') cp[name] = wrapExecStyle(cp[name]);
    }
    if (typeof mod.syncBuiltinESMExports === 'function') {
      mod.syncBuiltinESMExports();
    }
  }
}
