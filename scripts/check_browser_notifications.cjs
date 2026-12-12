// Synthetic DOM/notification regression check; never grants a browser permission.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('static/notifications.js', 'utf8');

async function scenario() {
  const values = new Map();
  const button = {disabled: false, setAttribute() {}, addEventListener(_, fn) { this.click = fn; }};
  const state = {};
  let tick;
  let events = [];
  let requests = 0;
  const emitted = [];
  class Notification {
    static permission = 'granted';
    static async requestPermission() { return 'granted'; }
    constructor(title, options) { emitted.push({title, ...options}); }
  }
  const context = {
    Notification,
    localStorage: {getItem: k => values.get(k) ?? null, setItem: (k,v) => values.set(k,v), removeItem: k => values.delete(k)},
    document: {hidden: false, getElementById: id => id === 'notifications-toggle' ? button : state, addEventListener() {}},
    window: {Notification, isSecureContext: true, addEventListener() {}},
    setInterval(fn) { tick = fn; return 1; },
    clearInterval() {},
    async fetch(url, options) {
      assert.equal(url, '/system/attention');
      assert.equal(options.credentials, 'same-origin');
      requests++;
      return {ok: true, headers: {get: () => 'application/json'}, json: async () => ({events})};
    },
  };
  vm.runInNewContext(source, context);
  assert.equal(requests, 0, 'notifications must default off');
  events = [{key: 'account:1:authorization', state: 'active', provider: 'Spotify', message: 'Reconnect Spotify.'}];
  await button.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(emitted.length, 0, 'initial opt-in baselines existing history');
  await tick();
  assert.equal(emitted.length, 0, 'retries do not repeat the same notification');
  events = [{key: 'account:1:authorization', state: 'recovered', provider: 'Spotify', message: 'Connection recovered.'}];
  await tick();
  assert.equal(emitted.length, 1);
  await tick();
  assert.equal(emitted.length, 1);
  events.push({key: 'pair:1:safety', state: 'active', provider: 'Sync review', message: 'Open OPS to review the held changes.'});
  await tick();
  assert.equal(emitted.length, 2);
  await button.click();
  const count = requests;
  await tick();
  assert.equal(requests, count, 'disabling stops requests');
  console.log('Browser notifications: off-by-default, baseline, dedup, recovery, review and disable checks passed.');
}
scenario().catch(error => { console.error(error); process.exitCode = 1; });
