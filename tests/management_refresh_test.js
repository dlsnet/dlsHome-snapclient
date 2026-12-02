const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync('components/ui_http_server/html/index.html', 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const elements = new Map();
const element = id => {
  if (!elements.has(id)) elements.set(id, {addEventListener() {}, value: '', hidden: false});
  return elements.get(id);
};
const requests = [];
let active = 0, peak = 0, tick;
const context = vm.createContext({
  document: {getElementById: element},
  sessionStorage: {getItem: () => 'token', setItem() {}},
  setInterval: callback => { tick = callback; },
  fetch: path => {
    if (path !== '/api/status') return Promise.resolve({ok: true, json: async () => ({url: ''})});
    active++;
    peak = Math.max(peak, active);
    return new Promise((resolve, reject) => requests.push({
      resolve() {
        active--;
        resolve({ok: true, json: async () => ({version: 'v', phase: 0, feedChecked: false})});
      },
      reject() { active--; reject(new Error('connection lost')); },
    }));
  },
});
const drain = () => new Promise(resolve => setImmediate(resolve));

(async () => {
  vm.runInContext(script, context);
  vm.runInContext('refreshPlayback = async () => {}; refreshDiagnostics = async () => {}; refreshRgb = async () => {}', context);
  assert.equal(requests.length, 1);
  tick();
  const manual = vm.runInContext('refresh()', context);
  await drain();
  assert.equal(requests.length, 1, 'timer and manual refresh must wait for the current request');
  requests[0].resolve();
  await drain();
  assert.equal(requests.length, 2, 'manual refresh must run after the current request');
  requests[1].resolve();
  await manual;
  tick();
  assert.equal(requests.length, 3);
  requests[2].reject();
  await drain();
  tick();
  assert.equal(requests.length, 4, 'a failed refresh must release the guard');
  requests[3].resolve();
  await drain();
  assert.equal(peak, 1);
  console.log('management refresh serialization: OK');
})().catch(error => { console.error(error); process.exitCode = 1; });
