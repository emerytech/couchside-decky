// Exercise the actual Quick Access Menu component with synthetic Decky calls.
const fs = require('node:fs'), vm = require('node:vm'), ts = require('typescript');
const assert = require('node:assert/strict');
const code = ts.transpileModule(fs.readFileSync('src/index.tsx', 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2020 },
}).outputText;
const state = [];
let cursor = 0, tick, expire, mounted = false;
const hooks = {
  useRef: value => state[cursor++] ??= { current: value },
  useState(initial) {
    const index = cursor++;
    if (!(index in state)) state[index] = initial;
    return [state[index], v => { state[index] = typeof v === 'function' ? v(state[index]) : v; }];
  },
  useEffect(fn) { if (!mounted) { mounted = true; fn(); } },
};
const jsx = (type, props) => ({ type, props });
let status = { installed: true, running: true, port: 8787 };
let pairing = { ok: true, port: 8787, pair_url: 'synthetic', token: 'fake-code' };
let restart, polls = 0;
const bridges = {
  status: async () => { ++polls; if (!status) throw Error('offline'); return status; },
  get_pairing: async () => pairing,
  check_update: async () => ({}),
  restart_agent: async () => restart,
};
const api = { callable: name => bridges[name], definePlugin: fn => fn, toaster: { toast() {} } };
const modules = {
  react: hooks, 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment: 'fragment' },
  '@decky/api': api, '@decky/ui': { staticClasses: {}, ButtonItem: 'button' },
  './SteamThemes': { installSteamThemes() {} }, 'qrcode.react': { QRCodeSVG: 'QR' },
};
const out = {};
vm.runInNewContext(code, {
  exports: out, require: name => modules[name] ?? {},
  setInterval: fn => { tick = fn; return 1; }, clearInterval() {},
  setTimeout: fn => { expire = fn; return 1; }, clearTimeout() {},
});
const Content = out.default().content.type;
const render = () => { cursor = 0; return Content(); };
const flush = () => new Promise(resolve => setImmediate(resolve));
const deferred = () => {
  let done;
  const pending = new Promise(resolve => { done = resolve; });
  return { pending, done };
};
const qr = () => JSON.stringify(render()).includes('"type":"QR"');

(async () => {
  render();
  await flush();
  assert.equal(qr(), true);
  const good = pairing;
  const old = deferred();
  pairing = old.pending;
  const stale = tick();
  await flush();
  status = { ...status, running: false };
  await tick();
  assert.equal(qr(), false);
  old.done(good);
  await stale;
  assert.equal(qr(), false, 'a late response cannot revive a stopped QR');
  status = { ...status, running: true };
  pairing = { ...good, port: 8788 };
  await tick();
  assert.equal(qr(), false, 'different service port');
  pairing = good;
  await tick();
  assert.equal(qr(), true);
  const delayed = deferred();
  restart = delayed.pending;
  const action = render().props.children.find(n => n?.props?.title === 'Manage')
    .props.children[0].props.children.props.onClick();
  assert.equal(qr(), false);
  const count = polls;
  await tick();
  assert.equal(polls, count, 'do not poll in the middle of a restart');
  delayed.done({ ok: true });
  await action;
  assert.equal(qr(), true);
  const lost = deferred();
  pairing = lost.pending;
  const waiting = tick();
  await flush();
  expire();
  assert.equal(qr(), false, 'a hung bridge clears the QR before the next poll');
  lost.done(good);
  await waiting;
  assert.equal(qr(), false, 'an expired response cannot restore a stale QR');
  pairing = good;
  await tick();
  assert.equal(qr(), true);
  status = null;
  await tick();
  assert.equal(qr(), false, 'failed poll clears an old code');
  const panel = JSON.stringify(render());
  assert.match(panel, /Waiting for pairing details/);
  assert.doesNotMatch(panel, /fake-code|Install Couchside service/);
  console.log('PASS: QR hidden on stale, stopped, wrong-port, restarting, and failed polls. Fresh pairing restored after restart.');
})().catch(error => { console.error(error); process.exitCode = 1; });
