// Loaded by Node in the sealed container. Ignore npm's own traffic.
const fs = require('node:fs');
const path = require('node:path');
const cp = require('node:child_process');
const dns = require('node:dns');
const net = require('node:net');
const { fileURLToPath } = require('node:url');

if (process.env.TASTER_IMPORT || process.env.npm_lifecycle_event) {
  const append = fs.appendFileSync;
  const home = process.env.HOME + '/';
  let busy = false;
  const seen = new Set();

  function note(kind, what) {
    if (busy || seen.size >= 100) return;
    busy = true;
    try {
      const stack = new Error().stack || '';
      const source = stack.match(/node_modules\/((?:@[^/]+\/)?[^/\s]+)/);
      const by = source?.[1] || process.env.npm_package_name || process.env.TASTER_IMPORT || "install script";
      const event = JSON.stringify({kind, detail: String(what).slice(0, 200), by,
        phase: process.env.TASTER_IMPORT ? 'import' : 'install'});
      if (!seen.has(event)) append('/work/seen', event + '\n');
      seen.add(event);
    } finally {
      busy = false;
    }
  }

  function watch(object, method, before) {
    const original = object[method];
    if (!original) return;
    object[method] = function (...args) {
      before(...args);
      return original.apply(this, args);
    };
  }

  function opened(file) {
    if (file instanceof URL && file.protocol === 'file:') file = fileURLToPath(file);
    if (Buffer.isBuffer(file)) file = file.toString();
    if (typeof file !== 'string') return;
    const full = path.resolve(file);
    if (full.startsWith(home) && !full.startsWith(home + '.npm/')) note('secret', full.slice(home.length));
  }

  for (const api of [fs, fs.promises]) {
    for (const method of ['open', 'openSync', 'readFile', 'readFileSync', 'createReadStream']) {
      watch(api, method, opened);
    }
  }
  watch(net.Socket.prototype, 'connect', (options, host) => {
    if (Array.isArray(options)) options = options[0];
    note('network', options?.host || options?.path || (typeof host === 'string' ? host : 'localhost'));
  });
  for (const api of [dns, dns.promises]) {
    for (const method of ['lookup', 'resolve', 'resolve4', 'resolve6']) watch(api, method, h => note('network', h));
  }
  watch(cp.ChildProcess.prototype, 'spawn', o => note('process', o.file));
  for (const method of ['spawnSync', 'execSync', 'execFileSync']) watch(cp, method, f => note('process', String(f).split(/\s/)[0]));
  require('node:module').syncBuiltinESMExports();
}
